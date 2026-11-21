# -*- coding: utf-8 -*-
"""Task E1.4 / C5：存量规则 → ``legacy_v0`` 版本的**批量入口 + CLI**。

**显式入口**：``init_db()`` 与启动路径**不调用**本模块（Q3）。运维/迁移时按需执行：

```bash
# 预演（零写入）：看每个规则集会产出什么状态
backend/.venv/bin/python -m app.migrations.backfill_rule_versions_v0 --dry-run \
    --tenant <tenant-uuid>

# 正式回填（幂等、可切片、可续跑）
backend/.venv/bin/python -m app.migrations.backfill_rule_versions_v0 \
    --tenant <tenant-uuid> --rule-set <rule-set-uuid>

# 存量内容已变、确认要追加下一版时才用 reconcile
backend/.venv/bin/python -m app.migrations.backfill_rule_versions_v0 --mode reconcile
```

**控制流（Q8）**：每个规则集一个独立会话 / 独立事务；租户级失败不影响其它租户，
规则集级失败只 rollback 本规则集并继续下一个；规则级投影失败只跳过该规则并计数。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import uuid
from collections.abc import Sequence

try:  # 包内导入（``python -m app.migrations.backfill_rule_versions_v0`` / 测试）
    from ..database import SessionLocal, bind_tenant
    from ..models.identity import Tenant
    from ..models.rule_set import RuleSet
    from ..services import rule_version_backfill as backfill
except ImportError:  # pragma: no cover - 直接以脚本运行（python backend/app/migrations/xxx.py）
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from app.database import SessionLocal, bind_tenant
    from app.models.identity import Tenant
    from app.models.rule_set import RuleSet
    from app.services import rule_version_backfill as backfill

logger = logging.getLogger(__name__)

#: ``plan_stale`` 时的有界重试次数（锁内发现计划过期 → 重新规划后再试）。
BACKFILL_PLAN_ATTEMPTS = 3


# ============================================================================
# 切片解析
# ============================================================================


def _resolve_tenants(
    *, tenant_ids: Sequence[uuid.UUID] | None, rule_set_ids: Sequence[uuid.UUID] | None
) -> list[Tenant]:
    """扫描范围内的租户（给了 ``rule_set_ids`` 时收敛到这些规则集的属主租户）。"""

    with SessionLocal() as db:
        stmt = select_tenants()
        if tenant_ids is not None:
            stmt = stmt.where(Tenant.id.in_(list(tenant_ids)))
        tenants = list(db.execute(stmt).scalars().all())
        if rule_set_ids is not None and tenants:
            owner_ids = set(
                db.execute(
                    select_rule_sets().where(RuleSet.id.in_(list(rule_set_ids)))
                )
                .scalars()
                .all()
            )
            tenants = [tenant for tenant in tenants if tenant.id in owner_ids]
    return tenants


def select_tenants():
    from sqlalchemy import select

    return select(Tenant).order_by(Tenant.created_at.asc(), Tenant.id.asc())


def select_rule_sets():
    from sqlalchemy import select

    return select(RuleSet.tenant_id).order_by(RuleSet.created_at.asc(), RuleSet.id.asc())


def _resolve_rule_set_ids(
    *, tenant_id: uuid.UUID, rule_set_ids: Sequence[uuid.UUID] | None
) -> list[uuid.UUID]:
    """某个租户本次要处理的规则集（顺序稳定，便于 ``--limit`` 切片续跑）。"""

    from sqlalchemy import select

    db = SessionLocal()
    try:
        bind_tenant(db, tenant_id)
        stmt = (
            select(RuleSet.id)
            .where(RuleSet.tenant_id == tenant_id)
            .order_by(RuleSet.created_at.asc(), RuleSet.id.asc())
        )
        if rule_set_ids is not None:
            stmt = stmt.where(RuleSet.id.in_(list(rule_set_ids)))
        return list(db.execute(stmt).scalars().all())
    finally:
        db.close()


# ============================================================================
# 单元执行（每规则集一个独立会话 / 独立事务）
# ============================================================================


def _unit_failure(
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    state: str,
    reason_code: str,
    error: str | None = None,
) -> backfill.BackfillUnitResult:
    return backfill.BackfillUnitResult(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        state=state,
        reason_code=reason_code,
        version_id=None,
        version_no=None,
        version_status=None,
        content_hash=None,
        rule_count=0,
        revision_created=0,
        revision_reused=0,
        uncompiled_total=0,
        excluded_disabled=0,
        published_version_id=None,
        projection_failures=(),
        rule_total=0,
        dropped_chain_of_thought_keys=0,
    )


def _dry_run_unit(plan: backfill.BackfillUnitPlan) -> backfill.BackfillUnitResult:
    return backfill.BackfillUnitResult(
        tenant_id=plan.tenant_id,
        rule_set_id=plan.rule_set_id,
        state=plan.state,
        reason_code=plan.reason_code,
        version_id=None,
        version_no=None,
        version_status=None,
        content_hash=plan.expected_content_hash,
        rule_count=len(plan.asts),
        revision_created=0,
        revision_reused=0,
        uncompiled_total=sum(1 for entry in plan.asts if entry.legacy_uncompiled),
        excluded_disabled=plan.excluded_disabled,
        published_version_id=plan.published_version_id,
        projection_failures=plan.projection_failures,
        artifact_id=plan.artifact_id,
        rule_total=plan.rule_total,
        dropped_chain_of_thought_keys=plan.dropped_chain_of_thought_keys,
    )


def _run_unit(
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    mode: str,
    publish: bool,
    allow_ungated: bool,
    dry_run: bool,
    batch_id: uuid.UUID,
    correlation_id: str,
) -> backfill.BackfillUnitResult:
    db = SessionLocal()
    bind_tenant(db, tenant_id)
    try:
        for attempt in range(1, BACKFILL_PLAN_ATTEMPTS + 1):
            plan = backfill.plan_legacy_v0_version(
                db, tenant_id=tenant_id, rule_set_id=rule_set_id
            )
            if dry_run:
                db.rollback()
                return _dry_run_unit(plan)
            result = backfill.apply_legacy_v0_version(
                db,
                plan,
                mode=mode,
                publish=publish,
                allow_ungated=allow_ungated,
                batch_id=batch_id,
                correlation_id=correlation_id,
            )
            if result.state != "plan_stale" or attempt >= BACKFILL_PLAN_ATTEMPTS:
                db.commit()
                return result
            # 计划在锁内已过期：丢弃本轮的 skipped 留痕，重新规划后再试（有界）
            logger.info(
                "规则集 %s 的计划在锁内过期，重新规划（第 %d/%d 次）",
                rule_set_id, attempt, BACKFILL_PLAN_ATTEMPTS,
            )
            db.rollback()
        raise AssertionError("不可达：plan_stale 重试循环必须有返回值")
    except Exception as exc:  # noqa: BLE001 - 规则集级隔离：只影响本规则集
        db.rollback()
        logger.warning(
            "规则集 %s 回填失败（已回滚，继续下一个）：%s", rule_set_id, exc, exc_info=True
        )
        # 失败单元的会话已 rollback（可能整段事务中止）→ 用新会话补指标（Fix 5）
        backfill.emit_failure_metric(
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            reason_code=backfill.BACKFILL_REASON_UNEXPECTED,
            batch_id=batch_id,
            correlation_id=correlation_id,
        )
        return _unit_failure(
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            state="failed",
            reason_code=backfill.BACKFILL_REASON_UNEXPECTED,
            error=str(exc),
        )
    finally:
        db.close()


# ============================================================================
# 批量入口
# ============================================================================


def backfill_legacy_versions(
    *,
    tenant_ids: Sequence[uuid.UUID] | None = None,
    rule_set_ids: Sequence[uuid.UUID] | None = None,
    mode: str = "ensure",
    publish: bool = True,
    allow_ungated: bool = False,
    limit: int | None = None,
    dry_run: bool = False,
) -> backfill.BackfillBatchResult:
    """批量回填（幂等、可切片、可续跑）。

    Args:
        tenant_ids: 只处理这些租户（``None`` = 全部租户）。
        rule_set_ids: 只处理这些规则集（``None`` = 范围内租户的全部规则集）。
        mode: ``ensure``（默认，内容已变只报漂移、零写入）/ ``reconcile``（追加下一版）。
        publish: 是否在"该规则集没有 published 版本"时发布。
        allow_ungated: 显式免门禁发布（写 ``publish.ungated`` 审计）。
        limit: 本次最多处理多少个规则集（切片续跑）。
        dry_run: 只读预演，零写入。
    """

    mode = backfill._check_mode(mode)
    if limit is not None and limit < 1:
        raise ValueError(f"limit 必须是正整数或 None，实际 {limit!r}")
    batch_id = uuid.uuid4()
    correlation_id = f"legacy-backfill-{batch_id.hex}"
    counts = {key: 0 for key in backfill.BACKFILL_COUNT_KEYS}
    units: list[backfill.BackfillUnitResult] = []
    tenants = _resolve_tenants(tenant_ids=tenant_ids, rule_set_ids=rule_set_ids)
    processed = 0
    for tenant in tenants:
        for rule_set_id in _resolve_rule_set_ids(
            tenant_id=tenant.id, rule_set_ids=rule_set_ids
        ):
            if limit is not None and processed >= limit:
                break
            unit = _run_unit(
                tenant_id=tenant.id,
                rule_set_id=rule_set_id,
                mode=mode,
                publish=publish,
                allow_ungated=allow_ungated,
                dry_run=dry_run,
                batch_id=batch_id,
                correlation_id=correlation_id,
            )
            units.append(unit)
            for key, value in unit.counts().items():
                counts[key] = counts.get(key, 0) + int(value)
            processed += 1
        if limit is not None and processed >= limit:
            break
    return backfill.BackfillBatchResult(
        batch_id=batch_id,
        correlation_id=correlation_id,
        tenant_total=len({unit.tenant_id for unit in units}),
        rule_set_total=processed,
        units=tuple(units),
        counts=counts,
        dry_run=dry_run,
    )


# ============================================================================
# CLI
# ============================================================================


def _parse_uuid_list(
    values: Sequence[str] | None, *, flag: str, parser: argparse.ArgumentParser
) -> list[uuid.UUID] | None:
    """解析 UUID 列表；非法值走 ``parser.error``（**退出码 2**，与"有失败单元=1"区分）。"""

    if not values:
        return None
    parsed: list[uuid.UUID] = []
    for value in values:
        try:
            parsed.append(uuid.UUID(str(value)))
        except (ValueError, AttributeError, TypeError):
            parser.error(f"{flag} 不是合法 UUID: {value!r}")
    return parsed


def _positive_int(value: str) -> int:
    """``--limit`` 只接受 >= 1 的整数（否则 argparse 报错退出码 2）。"""

    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"必须是整数，实际 {value!r}") from None
    if parsed < 1:
        raise argparse.ArgumentTypeError(f"必须 >= 1，实际 {parsed}")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backfill_rule_versions_v0",
        description="Task E1.4：为存量规则集回填 legacy_v0 RuleSetVersion（幂等、可切片）。",
    )
    parser.add_argument(
        "--tenant", action="append", default=None, metavar="UUID",
        help="只处理该租户（可重复；缺省 = 全部租户）",
    )
    parser.add_argument(
        "--rule-set", action="append", default=None, metavar="UUID", dest="rule_sets",
        help="只处理该规则集（可重复）",
    )
    parser.add_argument(
        "--limit", type=_positive_int, default=None, help="本次最多处理多少个规则集（>= 1）"
    )
    parser.add_argument("--dry-run", action="store_true", help="只读预演：零写入，只报状态")
    parser.add_argument(
        "--mode", choices=("ensure", "reconcile"), default="ensure",
        help="ensure（默认）= 内容已变只报漂移；reconcile = 追加下一版",
    )
    parser.add_argument(
        "--no-publish", action="store_true", help="只建 draft，不尝试发布",
    )
    parser.add_argument(
        "--allow-ungated", action="store_true",
        help="显式免门禁发布（写 publish.ungated 审计；仅在门禁被影子 Finding 挡住时使用）",
    )
    parser.add_argument("--quiet", action="store_true", help="只输出 JSON 摘要")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 入口：``0`` = 无失败单元，``1`` = 有失败单元。"""

    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if not args.quiet:
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
        )
    result = backfill_legacy_versions(
        tenant_ids=_parse_uuid_list(args.tenant, flag="--tenant", parser=parser),
        rule_set_ids=_parse_uuid_list(args.rule_sets, flag="--rule-set", parser=parser),
        mode=args.mode,
        publish=not args.no_publish,
        allow_ungated=args.allow_ungated,
        limit=args.limit,
        dry_run=args.dry_run,
    )
    print(json.dumps(result.as_dict(), ensure_ascii=False, indent=2))
    return 1 if result.failed_units else 0


if __name__ == "__main__":  # pragma: no cover - 脚本入口
    raise SystemExit(main())
