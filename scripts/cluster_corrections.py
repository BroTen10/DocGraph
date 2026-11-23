#!/usr/bin/env python3
"""Task E7.2 修正知识聚类 CLI（**薄壳**：唯一实现在 ``app.services.knowledge_candidate_service``）。

用法（仓库根目录执行）::

    backend/.venv/bin/python scripts/cluster_corrections.py --tenant-id <uuid> \\
        [--max-clusters 12] [--max-members 24] [--dry-run|--apply]
    backend/.venv/bin/python scripts/cluster_corrections.py --tenant-id <uuid> --list

**默认 dry-run**：只跑阶段一（确定性聚类计划，**零 LLM 调用、零写入**），打印本轮的桶、
指纹组与全部"延后"事实。真正调用 LLM 并写候选行必须显式 ``--apply``。

安全设计（沿用 ``scripts/backfill_evidence.py`` 的纪律）：

- **默认 dry-run**（只报数不写）；写入必须显式 ``--apply``；
- ``DB_RESET_ON_STARTUP=true`` ⇒ 拒绝启动（会重建 schema 的环境绝不跑批）；
- 目标库名不以 ``_test`` 结尾时必须显式 ``--allow-non-test-database``；
- **绝不打印密码**（只打印去密 DSN 与库名）；
- 开关前置：``learning.knowledge_promotion_v2_mode=off`` / Kill Switch / 快照缺失
  ⇒ 拒绝（退出码 2，提示先切 ``shadow``）——**零调用零写入**（fail-closed）；
- ``--retire-knowledge-id`` 是**写操作**（人工否决）：必须显式 ``--apply``，
  与 ``--dry-run`` 组合一律拒绝（"dry-run 却不 dry" 比"少个功能"更糟）；
  它**有意不受实验开关限制**（``off``/Kill Switch 下也要能解困已写候选），
  但仍须过库名 / ``DB_RESET_ON_STARTUP`` / 租户存在 / reason 非空四道闸；
- 本任务**不触碰任何生效面**：唯一写面是 ``status='candidate'`` 的知识行与归属行
  （``--apply`` 时）；``shadow`` 与 ``live`` 在本任务行为相同。

退出码：``0`` 成功；``1`` 有失败簇（零写入，事件仍未被归属、下一轮自然重试）；``2`` 被拒绝。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_BACKEND_DIR = _REPO_ROOT / "backend"
sys.path.insert(0, str(_BACKEND_DIR))
# backend/app/config.py 的 env_file=".env" 相对工作目录解析 ⇒ 先切到 backend/
os.chdir(_BACKEND_DIR)

from sqlalchemy import select  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

from app.config import settings  # noqa: E402
from app.database import SessionLocal, bind_tenant  # noqa: E402
from app.models import Tenant  # noqa: E402
from app.services import correction_clusterer as clusterer  # noqa: E402
from app.services import knowledge_candidate_service as service  # noqa: E402

EXIT_OK = 0
EXIT_FAILURES = 1
EXIT_REFUSED = 2

#: 安全库名后缀（独立脚本只允许显式授权后写非 ``_test`` 库）。
SAFE_DATABASE_SUFFIX = "_test"


def database_name(dsn: str) -> str:
    """DSN 的库名（解析失败时返回空串）。"""

    try:
        return make_url(str(dsn)).database or ""
    except Exception:  # pragma: no cover - 形态异常
        return ""


def redacted_dsn(dsn: str) -> str:
    """去密 DSN（**绝不**打印凭据）。"""

    try:
        url = make_url(str(dsn))
    except Exception:  # pragma: no cover - 形态异常
        return "<unparsable-dsn>"
    if url.password:
        url = url.set(password="***")
    return url.render_as_string(hide_password=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Task E7.2 修正知识聚类（默认 dry-run；写入需 --apply）",
    )
    parser.add_argument("--tenant-id", required=True, type=uuid.UUID, help="目标租户 id")
    parser.add_argument(
        "--max-clusters",
        type=int,
        default=clusterer.DEFAULT_MAX_CLUSTERS_PER_RUN,
        help=f"本次最多处理的桶数（默认 {clusterer.DEFAULT_MAX_CLUSTERS_PER_RUN}；其余延后）",
    )
    parser.add_argument(
        "--max-members",
        type=int,
        default=clusterer.MAX_CLUSTER_MEMBERS,
        help=f"单桶最旧优先窗口大小（默认 {clusterer.MAX_CLUSTER_MEMBERS}；超限延后）",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=True,
        help="只跑阶段一（零 LLM、零写入；默认）",
    )
    mode.add_argument(
        "--apply",
        dest="dry_run",
        action="store_false",
        help="调用 LLM 判同类并写入知识候选与归属行",
    )
    parser.add_argument(
        "--list",
        dest="list_candidates",
        action="store_true",
        help="列出知识候选（只读；不跑聚类）",
    )
    parser.add_argument("--status", default="candidate", help="--list 的状态过滤（默认 candidate）")
    parser.add_argument("--limit", type=int, default=50, help="--list 的返回上限（默认 50）")
    parser.add_argument(
        "--retire-knowledge-id",
        type=uuid.UUID,
        default=None,
        help="人工否决一条知识候选（写操作：需 --apply + --retire-reason）",
    )
    parser.add_argument("--retire-reason", default=None, help="人工否决的原因（逐字入库）")
    parser.add_argument(
        "--allow-non-test-database",
        action="store_true",
        help="显式允许写非 _test 结尾的库（默认拒绝，防误连开发库）",
    )
    return parser


def safety_refusals(
    args: argparse.Namespace,
    *,
    dsn: str,
    db_reset_on_startup: bool,
    mode: str | None = None,
) -> list[str]:
    """安全前置检查（纯函数，便于测试）：返回全部拒绝理由。"""

    refusals: list[str] = []
    if db_reset_on_startup:
        refusals.append("DB_RESET_ON_STARTUP=true：拒绝在会重建 schema 的配置下聚类")
    name = database_name(dsn)
    if not name.endswith(SAFE_DATABASE_SUFFIX) and not args.allow_non_test_database:
        refusals.append(
            f"目标库 {name!r} 不以 {SAFE_DATABASE_SUFFIX} 结尾：确认无误后显式加 "
            "--allow-non-test-database"
        )
    if mode is not None and mode == clusterer.MODE_OFF:
        refusals.append(
            "learning.knowledge_promotion_v2_mode=off（或 Kill Switch / 快照缺失）："
            "拒绝执行（fail-closed），请先把该开关切到 shadow"
        )
    if (
        getattr(args, "retire_knowledge_id", None) is not None
        and getattr(args, "dry_run", True)
    ):
        # ``--dry-run`` 必须**字面为真**：人工否决是写操作，静默写库比"少个功能"更糟
        refusals.append(
            "--retire-knowledge-id 会写库（人工否决）：请显式加 --apply"
            "（--dry-run 下什么都不写）"
        )
    return refusals


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    dsn = settings.sqlalchemy_url
    refusals = safety_refusals(
        args,
        dsn=dsn,
        db_reset_on_startup=bool(settings.db_reset_on_startup),
    )
    if refusals:
        for reason in refusals:
            print(f"拒绝执行：{reason}", file=sys.stderr)
        return EXIT_REFUSED

    db = SessionLocal()
    try:
        tenant = db.execute(
            select(Tenant).where(Tenant.id == args.tenant_id)
        ).scalars().first()
        if tenant is None:
            print(f"拒绝执行：租户不存在 {args.tenant_id}", file=sys.stderr)
            return EXIT_REFUSED
        bind_tenant(db, tenant.id)
        report_head = {
            "database": database_name(dsn),
            "dsn": redacted_dsn(dsn),
            "tenant_id": str(tenant.id),
            "action": "list" if args.list_candidates else ("apply" if not args.dry_run else "dry-run"),
            "max_clusters": args.max_clusters,
            "max_members": args.max_members,
        }
        if args.retire_knowledge_id is not None:
            if not str(args.retire_reason or "").strip():
                print("拒绝执行：--retire-knowledge-id 必须配 --retire-reason", file=sys.stderr)
                return EXIT_REFUSED
            report_head["action"] = "retire"
            print(json.dumps(report_head, ensure_ascii=False))
            row = service.retire_knowledge_candidate(
                db,
                tenant.id,
                args.retire_knowledge_id,
                reason=args.retire_reason,
            )
            if row is None:
                print(f"拒绝执行：知识候选不存在 {args.retire_knowledge_id}", file=sys.stderr)
                return EXIT_REFUSED
            db.commit()
            print(
                json.dumps(
                    {
                        "knowledge_id": str(row.id),
                        "status": row.status,
                        "retire_reason": row.retire_reason,
                        "retired_at": row.retired_at.isoformat() if row.retired_at else None,
                    },
                    ensure_ascii=False,
                )
            )
            return EXIT_OK

        if args.list_candidates:
            print(json.dumps(report_head, ensure_ascii=False))
            rows = service.list_knowledge_candidates(
                db, tenant.id, status=args.status or None, limit=args.limit
            )
            print(json.dumps({"candidates": rows}, ensure_ascii=False, indent=2, default=str))
            return EXIT_OK

        from app.services.settings_service import get_pipeline_flags

        snapshot = get_pipeline_flags(db, tenant.id)
        mode = clusterer.resolve_knowledge_mode(snapshot)
        refusals = safety_refusals(
            args,
            dsn=dsn,
            db_reset_on_startup=False,
            mode=mode,
        )
        if refusals:
            for reason in refusals:
                print(f"拒绝执行：{reason}", file=sys.stderr)
            return EXIT_REFUSED

        report_head["mode"] = mode
        print(json.dumps(report_head, ensure_ascii=False))
        report = service.run_clustering(
            db,
            tenant.id,
            apply=not args.dry_run,
            flags_snapshot=snapshot,
            max_clusters=args.max_clusters,
            max_members=args.max_members,
        )
        if not args.dry_run:
            # 候选行与归属行由本服务写出；提交由入口决定（与 backfill CLI 同口径）
            db.commit()
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2, default=str))
        return EXIT_FAILURES if report.clusters_failed else EXIT_OK
    except Exception as exc:  # 运维问题：干净退出，不吞栈
        db.rollback()
        print(f"聚类失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    finally:
        db.close()


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    raise SystemExit(main())
