# -*- coding: utf-8 -*-
"""Task E3.4 / C1：第 16 张表 ``graph_projection_comparisons`` 的模型与迁移用例。

**这一层只验结构事实**（服务语义在 ``tests/test_graph_projection_compare.py``）：

1. 表随 ``create_all`` 建（不写 DDL 建表）；3 个索引名与迁移**逐字一致**（防两侧漂移）；
2. **复合外键 + ``tenant_id``**（R3：E2.6 曾因单列 FK 撞 ``DependentObjectsStillExist``）：
   ``rule_sets`` CASCADE / ``rule_set_versions`` **NO ACTION DEFERRED**；
3. **不加不可变触发器**（Q2：派生报告允许 upsert）⇒ 不在 ``IMMUTABLE_MODELS`` /
   ``TRIGGER_SPECS`` 的词表里；
4. 唯一键 ``(tenant_id, rule_set_version_id, projector_version)`` 是 DB 兜底：同一版本
   × 同一投影器版本只允许一行（重跑走 upsert）；
5. 跨租户不可见（同一版本 id、不同租户各自一行）；
6. E1.4 回滚引用探测已登记 ``graph_projection_comparisons.rule_set_version_id``。

运行：``backend/.venv/bin/python -m pytest tests/test_graph_projection_compare_models.py -q``
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于**任何** app.* 导入（独立脚本入口缺 _test DSN 时退出码 2）。
from db_safety import bind_test_database  # noqa: E402

bind_test_database()

import pytest  # noqa: E402
from sqlalchemy import inspect, select, text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

from app.database import SessionLocal  # noqa: E402
from app.migrations.graph_projection_comparison_v1 import (  # noqa: E402
    COMPARISON_INDEX_DDL,
    apply_graph_projection_comparison_v1_migration,
    comparison_index_installed,
    install_comparison_indexes,
)
from app.models import (  # noqa: E402
    RuleSet,
    RuleSetVersion,
    GraphProjectionComparison,
)
from app.models import graph_projection_comparison as model_mod  # noqa: E402
from app.models.rule_lifecycle import (  # noqa: E402
    IMMUTABLE_TABLES,
    RULE_LIFECYCLE_TABLES,
)
from app.services import rule_version_backfill as backfill  # noqa: E402

TABLE = "graph_projection_comparisons"


# ============================================================================
# ①② 建表 / 索引对账 / 复合外键
# ============================================================================


def test_table_is_created_by_create_all(migrated_db) -> None:
    inspector = inspect(migrated_db.connection())
    assert inspector.has_table(TABLE)
    assert model_mod.GraphProjectionComparison.__tablename__ == TABLE


def test_index_ddl_matches_between_model_and_migration(migrated_db) -> None:
    """模型 ``COMPARISON_INDEXES`` 与迁移**同一来源、同一组名字**（防漂移）。"""

    assert COMPARISON_INDEX_DDL == model_mod.COMPARISON_INDEXES
    assert len(model_mod.COMPARISON_INDEX_NAMES) == 3
    with migrated_db.connection() as conn:
        install_comparison_indexes(conn)
        for name in model_mod.COMPARISON_INDEX_NAMES:
            assert comparison_index_installed(conn, name), name


def test_migration_is_idempotent(migrated_db) -> None:
    engine = migrated_db.get_bind()
    apply_graph_projection_comparison_v1_migration(engine)
    apply_graph_projection_comparison_v1_migration(engine)
    with engine.connect() as conn:
        assert all(
            comparison_index_installed(conn, name)
            for name in model_mod.COMPARISON_INDEX_NAMES
        )


def test_foreign_keys_are_composite_and_tenant_scoped(migrated_db) -> None:
    """R3：两张被引用表都用**复合** FK（含 ``tenant_id``），且语义正确。"""

    inspector = inspect(migrated_db.connection())
    fks = {fk["name"]: fk for fk in inspector.get_foreign_keys(TABLE)}
    assert "fk_graph_projection_comparisons_rule_set_tenant" in fks
    assert "fk_graph_projection_comparisons_version_tenant" in fks
    rule_set_fk = fks["fk_graph_projection_comparisons_rule_set_tenant"]
    assert rule_set_fk["referred_table"] == "rule_sets"
    assert set(rule_set_fk["constrained_columns"]) == {"rule_set_id", "tenant_id"}
    version_fk = fks["fk_graph_projection_comparisons_version_tenant"]
    assert version_fk["referred_table"] == "rule_set_versions"
    assert set(version_fk["constrained_columns"]) == {"rule_set_version_id", "tenant_id"}

    options = {fk["name"]: fk["options"] for fk in inspector.get_foreign_keys(TABLE)}
    assert options["fk_graph_projection_comparisons_rule_set_tenant"].get("ondelete") == "CASCADE"
    version_options = options["fk_graph_projection_comparisons_version_tenant"]
    # SQLAlchemy 对默认的 NO ACTION 不给 ``ondelete`` 键 ⇒ 以 PG 的约束定义为准
    definitions = dict(
        migrated_db.execute(
            text(
                "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid = CAST(:table AS regclass) AND contype = 'f'"
            ),
            {"table": TABLE},
        ).all()
    )
    version_def = definitions["fk_graph_projection_comparisons_version_tenant"]
    assert "ON DELETE NO ACTION" in version_def or "ON DELETE" not in version_def
    assert "DEFERRABLE INITIALLY DEFERRED" in version_def


def test_referenced_version_cannot_be_deleted(migrated_db) -> None:
    """``NO ACTION`` 复合外键：被对比结论引用的版本不允许被删除（悬挂引用）→ 报错。"""

    tenant_id, rule_set, version = _seed(migrated_db)
    _row(migrated_db, tenant_id=tenant_id, rule_set=rule_set, version=version)
    migrated_db.commit()
    # 复合外键是 ``DEFERRABLE INITIALLY DEFERRED`` ⇒ 违约在 COMMIT 才报；
    # 这里显式转 IMMEDIATE，让"被引用的版本不可删"在 SQL 层立刻失败。
    migrated_db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    with pytest.raises(IntegrityError):
        migrated_db.execute(
            text("DELETE FROM rule_set_versions WHERE id = :vid"), {"vid": str(version.id)}
        )
        migrated_db.flush()
    migrated_db.rollback()


# ============================================================================
# ③ 不可变性：**不进**触发器词表（Q2：派生报告可 upsert）
# ============================================================================


def test_comparison_table_is_not_immutable(migrated_db) -> None:
    assert TABLE not in IMMUTABLE_TABLES
    assert TABLE not in RULE_LIFECYCLE_TABLES
    from app.migrations.rule_lifecycle_v2 import TRIGGER_SPECS

    assert TABLE not in {table for table, _trigger, _fn, _events in TRIGGER_SPECS}
    inspector = inspect(migrated_db.connection())
    triggers = inspector.get_trigger_names(TABLE) if hasattr(inspector, "get_trigger_names") else []
    assert not triggers


def test_upsert_keeps_single_row(migrated_db) -> None:
    """唯一键 ``(tenant_id, rule_set_version_id, projector_version)`` 保证重跑不新建行。"""

    tenant_id, rule_set, version = _seed(migrated_db)
    _row(migrated_db, tenant_id=tenant_id, rule_set=rule_set, version=version, gate_status="blocked")
    migrated_db.commit()
    row = _row(
        migrated_db, tenant_id=tenant_id, rule_set=rule_set, version=version, gate_status="passed"
    )
    # 重跑 = 就地更新（不是新建行）
    row.diff_total = 3
    migrated_db.commit()
    rows = list(
        migrated_db.execute(
            select(GraphProjectionComparison).where(
                GraphProjectionComparison.tenant_id == tenant_id,
                GraphProjectionComparison.rule_set_version_id == version.id,
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].gate_status == "passed"
    assert rows[0].diff_total == 3


def test_duplicate_insert_is_rejected(migrated_db) -> None:
    tenant_id, rule_set, version = _seed(migrated_db)
    _row(migrated_db, tenant_id=tenant_id, rule_set=rule_set, version=version)
    migrated_db.commit()
    with pytest.raises(IntegrityError):
        migrated_db.execute(
            text(
                "INSERT INTO graph_projection_comparisons "
                "(id, tenant_id, rule_set_id, rule_set_version_id, projector_version, "
                " schema_version, graph_id, gate_status, manifest_digest, report_hash, report) "
                "VALUES (:id, :tid, :rsid, :vid, 'rule_graph_projector/1', "
                "'graph_projection_compare/1', 'g', 'passed', 'd', 'h', '{}'::jsonb)"
            ),
            {
                "id": str(uuid.uuid4()),
                "tid": str(tenant_id),
                "rsid": str(rule_set.id),
                "vid": str(version.id),
            },
        )
        migrated_db.flush()


def test_rows_are_isolated_per_tenant(db, two_tenants) -> None:
    """同一版本 id 在不同租户里互不可见（复合 FK + tenant_id 的读侧口径）。"""

    tenant_a, tenant_b = two_tenants
    rule_set_a, version_a = _set_and_version(db, tenant_a.id)
    row_a = _row(db, tenant_id=tenant_a.id, rule_set=rule_set_a, version=version_a)
    db.commit()
    with SessionLocal() as other:
        visible = list(
            other.execute(
                select(GraphProjectionComparison).where(
                    GraphProjectionComparison.tenant_id == tenant_b.id
                )
            )
            .scalars()
            .all()
        )
    assert visible == []
    assert row_a.id is not None


def test_reference_probe_registered() -> None:
    """E1.4 回滚引用探测：已被对比的版本删除时必须干净报 409，而不是撞 FK 变 500。"""

    assert (TABLE, "rule_set_version_id") in backfill.REFERENCE_PROBES


def test_status_vocabulary_is_closed() -> None:
    assert model_mod.COMPARISON_STATUSES == ("passed", "blocked", "insufficient_data")
    assert model_mod.MAX_STORED_DIFFS == 500


# ============================================================================
# 夹具
# ============================================================================


def _set_and_version(db, tenant_id) -> tuple[RuleSet, RuleSetVersion]:
    rule_set = RuleSet(tenant_id=tenant_id, name=f"e34-{uuid.uuid4().hex[:8]}")
    db.add(rule_set)
    db.flush()
    version = RuleSetVersion(
        tenant_id=tenant_id,
        rule_set_id=rule_set.id,
        version_no=1,
        # 触发器：``rule_set_versions`` 只能以 draft 创建（published 只能由 UPDATE 到达）
        status="draft",
        content_hash="c" * 64,
        schema_version="2.0",
        label="e34",
    )
    db.add(version)
    db.flush()
    return rule_set, version


def _seed(db) -> tuple[uuid.UUID, RuleSet, RuleSetVersion]:
    from app.models import Tenant

    tenant = Tenant(name=f"e34-tenant-{uuid.uuid4().hex[:8]}", status="active")
    db.add(tenant)
    db.flush()
    rule_set, version = _set_and_version(db, tenant.id)
    return tenant.id, rule_set, version


def _row(
    db,
    *,
    tenant_id,
    rule_set,
    version,
    gate_status: str = "blocked",
) -> GraphProjectionComparison:
    row = (
        db.execute(
            select(GraphProjectionComparison).where(
                GraphProjectionComparison.tenant_id == tenant_id,
                GraphProjectionComparison.rule_set_version_id == version.id,
                GraphProjectionComparison.projector_version == "rule_graph_projector/1",
            )
        )
        .scalars()
        .first()
    )
    if row is None:
        row = GraphProjectionComparison(
            tenant_id=tenant_id,
            rule_set_id=rule_set.id,
            rule_set_version_id=version.id,
            projector_version="rule_graph_projector/1",
            graph_id="rule_set_version:x",
            gate_status=gate_status,
            manifest_digest="d" * 64,
            report_hash="h" * 64,
            report={},
        )
        db.add(row)
        db.flush()
    else:
        row.gate_status = gate_status
        db.flush()
    return row
