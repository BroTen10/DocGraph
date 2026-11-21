# -*- coding: utf-8 -*-
"""Task E3.1 / C1：``rule_execution_plans`` 模型 / 不可变登记 / 迁移测试（DB 用例）。

覆盖：

1. **表形状**：列名/可空/默认值、无 ``updated_at``（追加型）、4 个幂等索引与
   ``EXECUTION_PLAN_INDEXES`` 的 DDL 对账；
2. **不可变登记**：``APPEND_ONLY_TABLES`` / ``IMMUTABLE_TABLES`` / ``IMMUTABLE_MODELS``
   + ``TRIGGER_SPECS`` 8 → 9（复用既有守卫函数，函数数不变）与"触发器表集合 ==
   不可变表集合 ∪ 版本表"的不变量；
3. **执法**：ORM 守卫拒 UPDATE、DB 触发器独立生效（摘掉 ORM 监听器后 raw SQL 仍被拒）、
   维护上下文可删、被计划引用的修订不可删（NO ACTION 复合外键）；
4. **约束**：``(tenant_id, rule_revision_id, plan_schema_version, compiler_version)``
   唯一、跨租户挂载被拒、租户外键 RESTRICT；
5. **思维链策略**：计划 JSONB 同样递归拒绝思维链键（D8）；
6. **迁移幂等**：重复执行不产生重复索引；模型侧索引名与迁移侧 DDL 一致；
7. **PG jsonb 往返**：``plan.as_row()`` 落库再读回，``plan_hash`` 仍可由哈希字段重算
   （Q7 的"跨 jsonb 往返可重放"），且词表与编译器模块同值。

夹具复用 ``tests/rule_lifecycle_world.py``（module 级 ``world`` = 一次 DROP SCHEMA +
``init_db()``）；每个用例自建规则集 / 身份 / 修订。**不联网、不调 LLM。**

运行：``backend/.venv/bin/python -m pytest tests/test_rule_execution_plan_models.py -q``
（独立脚本入口同样可用：``rule_lifecycle_world`` 在任何 ``app.*`` 导入之前调用
``tests/db_safety.bind_test_database()``，``require_test_database`` 在 DSN 不以 ``_test``
结尾时以退出码 2 拒绝重建 schema。）
"""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

import pytest
from sqlalchemy import (
    ForeignKeyConstraint,
    UniqueConstraint,
    event,
    select,
    text,
)
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.database import engine
from app.migrations.rule_execution_plan_v1 import (
    EXECUTION_PLAN_INDEX_DDL,
    apply_rule_execution_plan_v1_migration,
    execution_plan_index_installed,
    install_execution_plan_indexes,
)
from app.migrations.rule_lifecycle_v2 import (
    IMMUTABLE_GUARD_FUNCTION,
    TRIGGER_FUNCTION_SQL,
    TRIGGER_SPECS,
)
from app.models import RuleExecutionPlan
from app.models import rule_lifecycle_guards as guards
from app.models.execution_plan import (
    COMPILER_VERSION,
    EXECUTION_PLAN_INDEXES,
    EXECUTION_PLAN_INDEX_NAMES,
    PLAN_SCHEMA_VERSION,
    PLAN_STATUSES,
    PLAN_STATUS_MAX_LENGTH,
)
from app.models.mixins import TenantOwnedMixin
from app.models.rule_lifecycle import APPEND_ONLY_TABLES, IMMUTABLE_TABLES
from app.rule_ir import canonical_json
from app.services import rule_execution_compiler as comp
from rule_lifecycle_world import (  # noqa: F401  (world / autouse 夹具由 pytest 发现)
    World,
    digest,
    make_identity,
    make_revision,
    new_rule_set,
    session_for,
    world,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"


# ============================================================================
# 工具
# ============================================================================


def make_plan(db, rule_set, revision, **kwargs) -> RuleExecutionPlan:
    """建一条计划行（默认填满非空列；只 flush，事务边界由用例决定）。"""

    plan = kwargs.pop("plan", {"plan_schema_version": PLAN_SCHEMA_VERSION, "status": "compiled"})
    row = RuleExecutionPlan(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        rule_revision_id=revision.id,
        rule_key=kwargs.pop("rule_key", f"rule.{uuid.uuid4().hex[:8]}"),
        content_hash=kwargs.pop("content_hash", revision.content_hash),
        plan_hash=kwargs.pop("plan_hash", digest("plan", uuid.uuid4().hex)),
        status=kwargs.pop("status", "compiled"),
        planner=kwargs.pop("planner", "planner.deterministic.v1"),
        root_primitive=kwargs.pop("root_primitive", "le"),
        node_count=kwargs.pop("node_count", 1),
        plan=plan,
        **kwargs,
    )
    db.add(row)
    db.flush()
    return row


def fixture_revision(db, tenant_id, *, prefix: str = "plan"):
    rule_set = new_rule_set(db, tenant_id, prefix=prefix)
    identity = make_identity(db, rule_set)
    revision = make_revision(db, rule_set, identity)
    return rule_set, revision


# ============================================================================
# ① 表形状
# ============================================================================


def test_plan_table_shape(world: World) -> None:
    table = RuleExecutionPlan.__table__
    assert table.name == "rule_execution_plans"
    assert issubclass(RuleExecutionPlan, TenantOwnedMixin)

    expected = (
        "id",
        "rule_set_id",
        "rule_revision_id",
        "rule_key",
        "atomic_id",
        "plan_schema_version",
        "compiler_version",
        "content_hash",
        "plan_hash",
        "status",
        "planner",
        "root_primitive",
        "primitive_histogram",
        "node_count",
        "plan",
        "compat",
        "findings",
        "created_by",
        "created_at",
        "tenant_id",
    )
    assert tuple(column.name for column in table.columns) == expected
    # 追加型：没有 updated_at（APPEND_ONLY_TABLES 的判据）
    assert "updated_at" not in table.c
    assert table.c.atomic_id.nullable is True
    assert table.c.root_primitive.nullable is True
    for name in ("plan", "content_hash", "plan_hash", "status", "planner", "rule_key"):
        assert table.c[name].nullable is False, name
    assert table.c.status.type.length == PLAN_STATUS_MAX_LENGTH >= len("downgraded_semantic")
    assert str(table.c.plan_schema_version.server_default.arg) == f"'{PLAN_SCHEMA_VERSION}'"
    assert str(table.c.compiler_version.server_default.arg) == f"'{COMPILER_VERSION}'"
    assert table.c.created_at.server_default is not None
    assert table.c.plan.server_default is None  # 计划体必须显式写入
    assert str(table.c.primitive_histogram.server_default.arg) == "'{}'::jsonb"
    assert str(table.c.findings.server_default.arg) == "'[]'::jsonb"
    assert {
        constraint.name
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    } >= {"uq_rule_execution_plans_id_tenant"}
    assert {index.name for index in table.indexes} >= set(EXECUTION_PLAN_INDEX_NAMES)


def test_plan_table_foreign_keys(world: World) -> None:
    table = RuleExecutionPlan.__table__
    rule_set_fk = next(
        constraint
        for constraint in table.constraints
        if isinstance(constraint, ForeignKeyConstraint)
        and constraint.name == "fk_rule_execution_plans_rule_set_tenant"
    )
    assert rule_set_fk.ondelete == "CASCADE"
    assert rule_set_fk.deferrable is True and rule_set_fk.initially == "DEFERRED"

    revision_fk = next(
        constraint
        for constraint in table.constraints
        if isinstance(constraint, ForeignKeyConstraint)
        and constraint.name == "fk_rule_execution_plans_revision_tenant"
    )
    assert revision_fk.ondelete == "NO ACTION"
    assert revision_fk.deferrable is True and revision_fk.initially == "DEFERRED"
    assert [element.target_fullname for element in revision_fk.elements] == [
        "rule_revisions.id",
        "rule_revisions.tenant_id",
    ]

    tenant_fks = [fk for fk in table.c.tenant_id.foreign_keys if fk.target_fullname == "tenants.id"]
    assert len(tenant_fks) == 1 and tenant_fks[0].ondelete == "RESTRICT"


def test_plan_statuses_and_constants_match_compiler_module() -> None:
    """词表与编译器模块同源（同一批演进，防止"表能存、编译器不产"的漂移）。"""

    assert tuple(PLAN_STATUSES) == tuple(comp.EXECUTION_STATUSES)
    assert PLAN_SCHEMA_VERSION == comp.PLAN_SCHEMA_VERSION
    assert COMPILER_VERSION == comp.COMPILER_VERSION
    assert RuleExecutionPlan.__table__.c.status.type.length == PLAN_STATUS_MAX_LENGTH


# ============================================================================
# ② 不可变登记 + 迁移索引
# ============================================================================


def test_plan_table_is_registered_immutable() -> None:
    assert "rule_execution_plans" in APPEND_ONLY_TABLES
    assert "rule_execution_plans" in IMMUTABLE_TABLES
    assert RuleExecutionPlan in guards.IMMUTABLE_MODELS
    assert RuleExecutionPlan in guards._GUARDED_MODEL_SET  # noqa: SLF001 - 登记对象就是它

    assert len(TRIGGER_SPECS) == 9
    assert len(TRIGGER_FUNCTION_SQL) == 3  # 复用既有守卫函数：函数数不变
    assert (
        "rule_execution_plans",
        "trg_rule_execution_plans_immutable",
        IMMUTABLE_GUARD_FUNCTION,
        "UPDATE OR DELETE",
    ) in TRIGGER_SPECS
    # 不变量：触发器覆盖的表 == 不可变表 ∪ 版本表
    assert {table for table, _t, _f, _e in TRIGGER_SPECS} == set(IMMUTABLE_TABLES) | {
        "rule_set_versions",
        "rule_set_version_items",
    }


def test_plan_index_ddl_matches_model_indexes() -> None:
    by_name = {index.name: index for index in RuleExecutionPlan.__table__.indexes}
    assert set(EXECUTION_PLAN_INDEX_NAMES) <= set(by_name)
    assert tuple(name for name, _ddl in EXECUTION_PLAN_INDEX_DDL) == EXECUTION_PLAN_INDEX_NAMES
    for name, ddl in EXECUTION_PLAN_INDEXES:
        index = by_name[name]
        assert "rule_execution_plans" in ddl
        for column in index.columns:
            assert column.name in ddl, (name, column.name)
        assert ("UNIQUE" in ddl) == bool(index.unique)
    assert by_name["uq_rule_execution_plans_revision_version"].unique is True


def test_plan_migration_is_idempotent(world: World) -> None:
    apply_rule_execution_plan_v1_migration(engine)
    apply_rule_execution_plan_v1_migration(engine)

    with engine.connect() as conn:
        trans = conn.begin()
        try:
            install_execution_plan_indexes(conn)
            counts = dict(
                conn.execute(
                    text(
                        "SELECT indexname, count(*) FROM pg_indexes "
                        "WHERE tablename = 'rule_execution_plans' AND indexname = ANY(:names) "
                        "GROUP BY indexname"
                    ),
                    {"names": list(EXECUTION_PLAN_INDEX_NAMES)},
                ).all()
            )
            assert counts == {name: 1 for name in EXECUTION_PLAN_INDEX_NAMES}
            for name in EXECUTION_PLAN_INDEX_NAMES:
                assert execution_plan_index_installed(conn, name)
        finally:
            trans.rollback()


# ============================================================================
# ③ 执法：ORM 守卫 / DB 触发器 / 维护上下文 / 修订外键
# ============================================================================


def test_orm_guard_rejects_plan_update(world: World) -> None:
    with session_for(world.tenant_a) as db:
        rule_set, revision = fixture_revision(db, world.tenant_a)
        row = make_plan(db, rule_set, revision)
        db.commit()
        plan_id = row.id

    with session_for(world.tenant_a) as db:
        loaded = db.get(RuleExecutionPlan, plan_id)
        loaded.status = "non_executable"
        with pytest.raises(guards.ImmutableLifecycleError):
            db.flush()
        db.rollback()

    with session_for(world.tenant_a) as db:
        loaded = db.get(RuleExecutionPlan, plan_id)
        assert loaded is not None and loaded.status == "compiled"


def test_db_trigger_blocks_plan_mutation(world: World) -> None:
    with session_for(world.tenant_a) as db:
        rule_set, revision = fixture_revision(db, world.tenant_a, prefix="plan-trigger")
        row = make_plan(db, rule_set, revision)
        db.commit()
        plan_id = row.id

    event.remove(Session, "before_flush", guards.IMMUTABILITY_HANDLER)
    try:
        assert guards.is_registered() is False
        with engine.connect() as conn:
            trans = conn.begin()
            with pytest.raises(DBAPIError) as excinfo:
                conn.execute(
                    text("UPDATE rule_execution_plans SET status = 'failed' WHERE id = :id"),
                    {"id": plan_id},
                )
            assert "rule_lifecycle_immutable" in str(excinfo.value)
            trans.rollback()

        with engine.connect() as conn:
            trans = conn.begin()
            with pytest.raises(DBAPIError) as excinfo:
                conn.execute(
                    text("DELETE FROM rule_execution_plans WHERE id = :id"), {"id": plan_id}
                )
            assert "rule_lifecycle_immutable" in str(excinfo.value)
            trans.rollback()
    finally:
        guards.register_rule_lifecycle_guards()
    assert guards.is_registered() is True


def test_maintenance_context_allows_plan_delete(world: World) -> None:
    """事务级逃生口：维护上下文内删除放行（E1.4 回滚/清理的唯一通道）。"""

    with session_for(world.tenant_a) as db:
        rule_set, revision = fixture_revision(db, world.tenant_a, prefix="plan-maint")
        row = make_plan(db, rule_set, revision)
        db.commit()
        plan_id = row.id

    with engine.connect() as conn:
        trans = conn.begin()
        try:
            conn.execute(text("SET LOCAL app.rule_lifecycle_maintenance = 'on'"))
            conn.execute(text("DELETE FROM rule_execution_plans WHERE id = :id"), {"id": plan_id})
        finally:
            trans.rollback()

    with session_for(world.tenant_a) as db:
        assert db.get(RuleExecutionPlan, plan_id) is not None


def test_revision_with_plan_cannot_be_deleted(world: World) -> None:
    """被计划引用的修订不可删（复合外键 NO ACTION DEFERRED；提交时才校验）。"""

    with session_for(world.tenant_a) as db:
        rule_set, revision = fixture_revision(db, world.tenant_a, prefix="plan-fk")
        make_plan(db, rule_set, revision)
        db.commit()
        revision_id = revision.id

    with engine.connect() as conn:
        trans = conn.begin()
        try:
            conn.execute(text("SET LOCAL app.rule_lifecycle_maintenance = 'on'"))
            conn.execute(text("DELETE FROM rule_revisions WHERE id = :id"), {"id": revision_id})
            with pytest.raises(IntegrityError) as excinfo:
                trans.commit()
            assert "fk_rule_execution_plans_revision_tenant" in str(excinfo.value)
        finally:
            trans.rollback()

    with session_for(world.tenant_a) as db:
        assert db.get(__import__("app.models", fromlist=["RuleRevision"]).RuleRevision, revision_id)


# ============================================================================
# ④ 约束
# ============================================================================


def test_revision_version_uniqueness_is_enforced(world: World) -> None:
    with session_for(world.tenant_a) as db:
        rule_set, revision = fixture_revision(db, world.tenant_a, prefix="plan-unique")
        make_plan(db, rule_set, revision)
        with pytest.raises(IntegrityError):
            make_plan(db, rule_set, revision)
        db.rollback()


def test_same_revision_can_have_another_compiler_version(world: World) -> None:
    with session_for(world.tenant_a) as db:
        rule_set, revision = fixture_revision(db, world.tenant_a, prefix="plan-versioned")
        first = make_plan(db, rule_set, revision)
        second = make_plan(db, rule_set, revision, compiler_version="rule_execution_compiler/2")
        db.commit()
        assert first.id != second.id
        assert {first.compiler_version, second.compiler_version} == {
            "rule_execution_compiler/1",
            "rule_execution_compiler/2",
        }


def test_cross_tenant_plan_is_rejected(world: World) -> None:
    with session_for(world.tenant_b) as db:
        rule_set_b, revision_b = fixture_revision(db, world.tenant_b, prefix="plan-tenant-b")
        db.commit()
        revision_b_id = revision_b.id

    with session_for(world.tenant_a) as db:
        rule_set_a = new_rule_set(db, world.tenant_a, prefix="plan-tenant-a")
        db.add(
            RuleExecutionPlan(
                tenant_id=world.tenant_a,
                rule_set_id=rule_set_a.id,
                rule_revision_id=revision_b_id,
                rule_key="rule.cross-tenant",
                content_hash=digest("cross"),
                plan_hash=digest("cross-plan"),
                status="compiled",
                planner="planner.deterministic.v1",
                plan={"plan_schema_version": PLAN_SCHEMA_VERSION},
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()


# ============================================================================
# ⑤ 思维链策略（D8）
# ============================================================================


def test_plan_payload_rejects_chain_of_thought_keys(world: World) -> None:
    with session_for(world.tenant_a) as db:
        rule_set, revision = fixture_revision(db, world.tenant_a, prefix="plan-cot")
        with pytest.raises(guards.ChainOfThoughtPayloadError):
            make_plan(
                db,
                rule_set,
                revision,
                plan={"status": "compiled", "root": {"chain_of_thought": "hidden"}},
            )
        db.rollback()


def test_plan_payload_accepts_structured_plan(world: World) -> None:
    plan = comp.compile_execution_plan(
        {
            "schema_version": "2.0",
            "statement": "alpha document field must satisfy beta condition",
            "subject": {"object_type": "alpha_doc", "field": "alpha_field"},
            "object": {"object_type": "beta_doc", "field": "beta_field"},
            "obligation": "compare",
            "operator": "le",
            "execution_hint": "deterministic",
        }
    )
    with session_for(world.tenant_a) as db:
        rule_set, revision = fixture_revision(db, world.tenant_a, prefix="plan-structured")
        row = make_plan(db, rule_set, revision, **{
            key: value for key, value in plan.as_row().items() if key != "content_hash"
        })
        db.commit()
        assert row.plan["status"] == "compiled"
        assert row.findings == []


# ============================================================================
# ⑥ PG jsonb 往返：plan_hash 可重算
# ============================================================================


def test_plan_hash_survives_jsonb_round_trip(world: World) -> None:
    plan = comp.compile_execution_plan(
        {
            "schema_version": "2.0",
            "statement": "alpha amount must not exceed beta amount by more than five percent",
            "subject": {"object_type": "alpha_doc", "field": "alpha_amount"},
            "object": {"object_type": "beta_doc", "field": "beta_amount"},
            "obligation": "compare",
            "operator": "within_tolerance",
            "currency": "CNY",
            "tolerance": {"type": "relative", "value": 0.05},
            "execution_hint": "deterministic",
        }
    )
    assert plan.plan_hash == comp.plan_hash(plan)

    with session_for(world.tenant_a) as db:
        rule_set, revision = fixture_revision(db, world.tenant_a, prefix="plan-roundtrip")
        row = make_plan(db, rule_set, revision, **{
            key: value for key, value in plan.as_row().items() if key != "content_hash"
        })
        db.commit()
        plan_id = row.id

    with session_for(world.tenant_a) as db:
        loaded = db.get(RuleExecutionPlan, plan_id)
        stored = loaded.plan
        # 从库里读回的哈希字段重算 plan_hash ⇒ 与编译器算出的逐字节一致
        hashed = {key: stored[key] for key in comp.PLAN_HASHED_FIELDS}
        recomputed = hashlib.sha256(canonical_json(hashed).encode("utf-8")).hexdigest()
        assert recomputed == plan.plan_hash
        assert stored["tolerance"]["percent"] == 5
        assert loaded.compat["legacy_expressible"] is True
        assert loaded.node_count == plan.node_count
        assert loaded.primitive_histogram == plan.primitive_histogram()
        assert loaded.root_primitive == plan.root_primitive
        assert loaded.status == plan.status and loaded.planner == plan.planner
