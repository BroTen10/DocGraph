#!/usr/bin/env python3
"""Task E7.3 修正知识评测 / 晋升 / 人工批准 CLI（**薄壳**：唯一实现在
``app.services.knowledge_evaluator`` 与 ``app.services.knowledge_promotion``）。

用法（仓库根目录执行）::

    backend/.venv/bin/python scripts/promote_knowledge.py --tenant-id <uuid> \\
        [--max-knowledge 12] [--max-monitored 12] [--dry-run|--apply]
    backend/.venv/bin/python scripts/promote_knowledge.py --tenant-id <uuid> --list
    backend/.venv/bin/python scripts/promote_knowledge.py --tenant-id <uuid> --apply \\
        --approve-knowledge-id <uuid> --approved-by <user-uuid> --approve-reason "…"

**默认 dry-run**：只报数（候选 / 重复 / 已生效行计数），**零 LLM 调用、零写入**。
真正调用 LLM 写 ``evaluation`` 并推进状态必须显式 ``--apply``。

安全设计（沿用 ``scripts/cluster_corrections.py`` / ``scripts/backfill_evidence.py`` 的纪律）：

- **默认 dry-run**（只报数不写）；写入必须显式 ``--apply``；
- ``DB_RESET_ON_STARTUP=true`` ⇒ 拒绝启动（会重建 schema 的环境绝不跑批）；
- 目标库名不以 ``_test`` 结尾时必须显式 ``--allow-non-test-database``；
- **绝不打印密码**（只打印去密 DSN 与库名）；
- 开关前置：``learning.knowledge_promotion_v2_mode=off`` / Kill Switch / 快照缺失
  ⇒ 拒绝（退出码 2，提示先切 ``shadow``）——**零调用零写入**（fail-closed）；
- ``--approve-knowledge-id`` 是**写操作**（人工批准）：必须显式 ``--apply``，
  与 ``--dry-run`` 组合一律拒绝（"dry-run 却不 dry" 比"少个功能"更糟）；
  ``--approved-by`` 必须是**存在的** ``user_accounts.id``（绝不编造审批人），
  ``--approve-reason`` 必须非空；该入口**有意不受实验开关限制**（``off`` 下也要能批准
  已评测到 ``validated`` 的知识），但仍须过库名 / ``DB_RESET_ON_STARTUP`` / 租户存在三道闸；
- 本任务**不触碰任何生效面**：唯一写面是 ``correction_knowledge`` 的
  ``evaluation``/``promoted_at``/``promoted_by``/``rule_set_version_id`` 四列与 ``status``
  状态机流转（``--apply`` 时）+ ``audit_logs`` 的晋升审计 + ``refactor_metric_events``。

退出码：``0`` 成功；``1`` 有失败件（如复评判 ``worsened`` ⇒ 置 ``ineffective``）；``2`` 被拒绝。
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
from app.models import Tenant, UserAccount  # noqa: E402
from app.services import correction_clusterer as clusterer  # noqa: E402
from app.services import knowledge_candidate_service as candidates  # noqa: E402
from app.services import knowledge_promotion as promotion  # noqa: E402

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
        description="Task E7.3 修正知识评测与晋升（默认 dry-run；写入需 --apply）",
    )
    parser.add_argument("--tenant-id", required=True, type=uuid.UUID, help="目标租户 id")
    parser.add_argument(
        "--max-knowledge",
        type=int,
        default=promotion.DEFAULT_MAX_KNOWLEDGE_PER_RUN,
        help=f"本轮最多评测的候选行数（默认 {promotion.DEFAULT_MAX_KNOWLEDGE_PER_RUN}；最旧优先）",
    )
    parser.add_argument(
        "--max-monitored",
        type=int,
        default=promotion.DEFAULT_MAX_MONITORED_PER_RUN,
        help=f"本轮最多扫描的已生效行数（默认 {promotion.DEFAULT_MAX_MONITORED_PER_RUN}）",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=True,
        help="只报数（零 LLM、零写入；默认）",
    )
    mode.add_argument(
        "--apply",
        dest="dry_run",
        action="store_false",
        help="调用 LLM 评测并写 evaluation / 推进状态（⚠️ 写操作）",
    )
    parser.add_argument(
        "--list",
        dest="list_candidates",
        action="store_true",
        help="列出知识行（只读；不跑评测）",
    )
    parser.add_argument(
        "--status", default="candidate", help="--list 的状态过滤（默认 candidate）"
    )
    parser.add_argument("--limit", type=int, default=50, help="--list 的返回上限（默认 50）")
    parser.add_argument(
        "--approve-knowledge-id",
        type=uuid.UUID,
        default=None,
        help="人工批准一条已评测到 validated 的高风险知识（写操作：需 --apply）",
    )
    parser.add_argument(
        "--approved-by",
        type=uuid.UUID,
        default=None,
        help="审批人的 user_accounts.id（必须存在；绝不编造）",
    )
    parser.add_argument("--approve-reason", default=None, help="批准理由（逐字入库）")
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
        refusals.append("DB_RESET_ON_STARTUP=true：拒绝在会重建 schema 的配置下评测/晋升")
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
    if getattr(args, "approve_knowledge_id", None) is not None and getattr(
        args, "dry_run", True
    ):
        # ``--dry-run`` 必须**字面为真**：人工批准是写操作，静默写库比"少个功能"更糟
        refusals.append(
            "--approve-knowledge-id 会写库（人工批准）：请显式加 --apply"
            "（--dry-run 下什么都不写）"
        )
    return refusals


def _resolve_approver(db, args: argparse.Namespace) -> tuple[uuid.UUID | None, str | None]:
    """解析并校验审批人（必须存在；理由必须非空）。"""

    if args.approved_by is None:
        return None, "--approve-knowledge-id 必须配 --approved-by（user_accounts.id）"
    approver = (
        db.execute(select(UserAccount).where(UserAccount.id == args.approved_by))
        .scalars()
        .first()
    )
    if approver is None:
        return None, f"审批人不存在：{args.approved_by}"
    if not str(args.approve_reason or "").strip():
        return None, "--approve-knowledge-id 必须配非空 --approve-reason"
    return approver.id, None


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
        tenant = (
            db.execute(select(Tenant).where(Tenant.id == args.tenant_id)).scalars().first()
        )
        if tenant is None:
            print(f"拒绝执行：租户不存在 {args.tenant_id}", file=sys.stderr)
            return EXIT_REFUSED
        bind_tenant(db, tenant.id)
        action = "list" if args.list_candidates else (
            "approve" if args.approve_knowledge_id is not None
            else ("apply" if not args.dry_run else "dry-run")
        )
        report_head = {
            "database": database_name(dsn),
            "dsn": redacted_dsn(dsn),
            "tenant_id": str(tenant.id),
            "action": action,
            "max_knowledge": args.max_knowledge,
            "max_monitored": args.max_monitored,
        }

        # ---- 人工批准（写操作；有意不受实验开关限制） ----
        if args.approve_knowledge_id is not None:
            approver_id, problem = _resolve_approver(db, args)
            if problem is not None:
                print(f"拒绝执行：{problem}", file=sys.stderr)
                return EXIT_REFUSED
            assert approver_id is not None
            print(json.dumps(report_head, ensure_ascii=False))
            try:
                row = promotion.approve_knowledge(
                    db,
                    tenant.id,
                    args.approve_knowledge_id,
                    approved_by=approver_id,
                    reason=args.approve_reason,
                )
            except ValueError as exc:
                db.rollback()
                print(f"拒绝执行：{exc}", file=sys.stderr)
                return EXIT_REFUSED
            if row is None:
                db.rollback()
                print(
                    f"拒绝执行：知识行不存在 {args.approve_knowledge_id}", file=sys.stderr
                )
                return EXIT_REFUSED
            db.commit()
            print(
                json.dumps(
                    {
                        "knowledge_id": str(row.id),
                        "status": row.status,
                        "promoted_by": str(row.promoted_by) if row.promoted_by else None,
                        "promoted_at": row.promoted_at.isoformat()
                        if row.promoted_at
                        else None,
                    },
                    ensure_ascii=False,
                )
            )
            return EXIT_OK

        # ---- 只读列表 ----
        if args.list_candidates:
            print(json.dumps(report_head, ensure_ascii=False))
            rows = candidates.list_knowledge_candidates(
                db, tenant.id, status=args.status or None, limit=args.limit
            )
            print(json.dumps({"knowledge": rows}, ensure_ascii=False, indent=2, default=str))
            return EXIT_OK

        # ---- 评测 / 晋升（受实验开关约束） ----
        from app.services.settings_service import get_pipeline_flags

        snapshot = get_pipeline_flags(db, tenant.id)
        mode = clusterer.resolve_knowledge_mode(snapshot)
        refusals = safety_refusals(
            args, dsn=dsn, db_reset_on_startup=False, mode=mode
        )
        if refusals:
            for reason in refusals:
                print(f"拒绝执行：{reason}", file=sys.stderr)
            return EXIT_REFUSED

        report_head["mode"] = mode
        print(json.dumps(report_head, ensure_ascii=False))
        report = promotion.run_promotion(
            db,
            tenant.id,
            apply=not args.dry_run,
            flags_snapshot=snapshot,
            max_knowledge=args.max_knowledge,
            max_monitored=args.max_monitored,
        )
        if not args.dry_run:
            # ``evaluation``/状态/审计/指标由服务写出；提交由入口决定（与既有 CLI 同口径）
            db.commit()
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2, default=str))
        return EXIT_FAILURES if report.ineffective else EXIT_OK
    except Exception as exc:  # 运维问题：干净退出，不吞栈
        db.rollback()
        print(f"评测/晋升失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    finally:
        db.close()


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    raise SystemExit(main())
