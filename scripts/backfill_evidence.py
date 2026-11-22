#!/usr/bin/env python3
"""Task E4.4 存量文档证据回填 CLI（**薄壳**：唯一实现在 ``app.services.evidence_backfill``）。

用法（仓库根目录执行）::

    backend/.venv/bin/python scripts/backfill_evidence.py --contract-id <uuid> [--tenant-id <uuid>] \
        [--batch-size 50] [--limit N] [--after-id <uuid>] [--dry-run|--apply] [--created-by NAME]

安全设计（本仓库发生过两起同类事故：独立脚本误连开发库执行 DROP SCHEMA、测试写进开发 Neo4j）：

- **默认 dry-run**（只报数不写）；真正写入必须显式 ``--apply``；
- ``DB_RESET_ON_STARTUP=true`` ⇒ 拒绝启动；
- 目标库名不以 ``_test`` 结尾时必须显式 ``--allow-non-test-database``
  （防"没导出 TEST_DATABASE_URL 就跑独立脚本"）；
- **绝不打印密码**（只打印去密 DSN 与库名）；
- 开关前置：``evidence.v2_mode=off`` / Kill Switch ⇒ 拒绝（退出码 2，提示先切 shadow；
  回填从不写旧列，shadow 与 live 行为完全相同）；
- ``--include-with-revision`` 只保留开关位，本轮**未实现**（R5：只做存量，登记 E5/E6）。

``--limit`` 是**本次最多处理的文档数**（不做隐式循环）；报告里的 ``next_cursor`` 配
``--after-id`` 续扫下一段（文档级续跑另由 run 状态自愈，与游标无关）。

退出码：``0`` 成功；``1`` 有逐文档失败；``2`` 被拒绝（开关/安全/未实现）。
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
from app.database import SessionLocal  # noqa: E402
from app.models import Contract  # noqa: E402
from app.services import evidence_backfill as backfill  # noqa: E402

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
        description="Task E4.4 存量文档证据回填（默认 dry-run）",
    )
    parser.add_argument("--contract-id", required=True, type=uuid.UUID, help="目标合同 id")
    parser.add_argument("--tenant-id", type=uuid.UUID, default=None, help="校验用租户 id（缺省从合同解析）")
    parser.add_argument("--batch-size", type=int, default=50, help="keyset 批量大小（默认 50）")
    parser.add_argument("--limit", type=int, default=None, help="本次最多处理的文档数（缺省不限）")
    parser.add_argument("--after-id", type=uuid.UUID, default=None, help="keyset 起点（上一次报告的 next_cursor）")
    parser.add_argument("--created-by", default=None, help="写进 DocumentRevision.created_by 的操作者标识")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="dry_run", action="store_true", default=True, help="只报数不写（默认）")
    mode.add_argument("--apply", dest="dry_run", action="store_false", help="真正写入证据表")
    parser.add_argument(
        "--allow-non-test-database",
        action="store_true",
        help="显式允许写非 _test 结尾的库（默认拒绝，防误连开发库）",
    )
    parser.add_argument(
        "--include-with-revision",
        action="store_true",
        help="（保留开关位，本轮未实现）连同已有修订的文档一起回填",
    )
    return parser


def safety_refusals(args: argparse.Namespace, *, dsn: str, db_reset_on_startup: bool) -> list[str]:
    """安全前置检查（纯函数，便于测试）：返回全部拒绝理由。"""

    refusals: list[str] = []
    if db_reset_on_startup:
        refusals.append("DB_RESET_ON_STARTUP=true：拒绝在会重建 schema 的配置下回填")
    name = database_name(dsn)
    if not name.endswith(SAFE_DATABASE_SUFFIX) and not args.allow_non_test_database:
        refusals.append(
            f"目标库 {name!r} 不以 {SAFE_DATABASE_SUFFIX} 结尾：确认无误后显式加 "
            "--allow-non-test-database"
        )
    if args.include_with_revision:
        refusals.append("--include-with-revision 本轮未实现（只做存量，登记 E5/E6）")
    return refusals


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    dsn = settings.sqlalchemy_url
    refusals = safety_refusals(
        args, dsn=dsn, db_reset_on_startup=bool(settings.db_reset_on_startup)
    )
    if refusals:
        for reason in refusals:
            print(f"拒绝执行：{reason}", file=sys.stderr)
        return EXIT_REFUSED
    summary = backfill.BackfillReport()
    db = SessionLocal()
    try:
        contract = db.execute(
            select(Contract).where(Contract.id == args.contract_id)
        ).scalars().first()
        if contract is None:
            print(f"拒绝执行：合同不存在 {args.contract_id}", file=sys.stderr)
            return EXIT_REFUSED
        if args.tenant_id is not None and contract.tenant_id != args.tenant_id:
            print("拒绝执行：--tenant-id 与合同所属租户不一致", file=sys.stderr)
            return EXIT_REFUSED
        print(
            json.dumps(
                {
                    "database": database_name(dsn),
                    "dsn": redacted_dsn(dsn),
                    "tenant_id": str(contract.tenant_id),
                    "contract_id": str(contract.id),
                    "mode": "dry-run" if args.dry_run else "apply",
                    "batch_size": args.batch_size,
                    "limit": args.limit,
                    "after_id": None if args.after_id is None else str(args.after_id),
                },
                ensure_ascii=False,
            )
        )
        # 单次调用：``--limit`` 是**本次最多处理的文档数**（不做隐式循环，
        # 否则 limit 会退化成"每页大小"）；续扫用报告里的 next_cursor 配 --after-id。
        summary = backfill.backfill_contract(
            db,
            tenant_id=contract.tenant_id,
            contract_id=contract.id,
            batch_size=args.batch_size,
            limit=args.limit,
            dry_run=args.dry_run,
            created_by=args.created_by,
            after_id=args.after_id,
        )
        print(json.dumps(summary.as_dict(), ensure_ascii=False, indent=2, default=str))
    except backfill.EvidenceBackfillDisabled as exc:
        db.rollback()
        print(f"拒绝执行：{exc}", file=sys.stderr)
        return EXIT_REFUSED
    except Exception as exc:  # 目标库结构缺失等运维问题：干净退出，不吞栈
        db.rollback()
        print(f"回填失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    finally:
        db.close()
    return EXIT_FAILURES if summary.failed else EXIT_OK


if __name__ == "__main__":  # pragma: no cover - CLI 入口
    raise SystemExit(main())
