# -*- coding: utf-8 -*-
"""Task E1.1 模型层测试：租户隔离 / 复合外键 / 不可变守卫 / 思维链策略 / 哈希与 reopen。

对应计划 §8 的用例 1–14（提交 C1 + C2）。共享夹具与建行 helper 在
``tests/rule_lifecycle_world.py``（该文件名不会被 pytest 收集），因此本文件可单独运行：

    pytest tests/test_rule_lifecycle_models.py -q

E1.1 的验收是"仅新增模型，不改变现有规则导入和审查行为"，所以这里只断言
**新表的结构与不变量**，不触碰任何既有服务链路。
"""

from __future__ import annotations

import json
import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    UniqueConstraint,
    event,
    select,
    text,
)
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.database import SessionLocal, engine
from app.models import (
    CandidateRuleRevision,
    RuleCompilationRun,
    RuleCompilationStage,
    RuleFinding,
    RuleGroupRevision,
    RuleGroupRevisionItem,
    RuleRevision,
    RuleSet,
    RuleSetVersion,
    RuleSetVersionItem,
    RuleSourceArtifact,
)
from app.models import rule_lifecycle_guards as guards
from app.models.mixins import TenantOwnedMixin
from app.models.rule_lifecycle import (
    APPEND_ONLY_TABLES,
    FINDING_SEVERITIES,
    FINDING_STATUSES,
    FINDING_TARGET_KINDS,
    FINDING_TYPES,
    GROUP_LOGICS,
    RULE_LIFECYCLE_MODELS,
    RULE_LIFECYCLE_TABLES,
    VERSION_FROZEN_COLUMNS,
)
from app.services.rule_lifecycle_hash import (
    AST_SCHEMA_VERSION,
    MAX_EVIDENCE_ENTRIES,
    FindingSnapshot,
    VersionItemDigest,
    canonical_json,
    compute_finding_fingerprint,
    hash_artifact_bytes,
    hash_canonical_ast,
    hash_group_revision,
    hash_text_block,
    hash_version_content,
    merge_evidence,
    plan_finding_upsert,
)
# E1.2：Finding 的状态变化必须经服务层（本用例的写路径已改用它）
from app.services.rule_lifecycle_service import (
    transition_finding,
    upsert_finding,
    waive_finding,
)
from rule_lifecycle_world import (  # noqa: F401  (world / autouse fixture 由 pytest 发现)
    World,
    digest,
    make_artifact,
    make_candidate,
    make_finding,
    make_full_lifecycle_graph,
    make_group_item,
    make_group_revision,
    make_identity,
    make_resolution,
    make_revision,
    make_run,
    make_stage,
    make_version,
    make_version_item,
    new_rule_set,
    sample_ast,
    session_for,
    utcnow,
    world,
)

# ============================================================================
# 结构 / 租户（计划用例 1–2）
# ============================================================================


def test_lifecycle_models_are_tenant_owned(world: World) -> None:
    assert len(RULE_LIFECYCLE_MODELS) == 12
    assert tuple(model.__tablename__ for model in RULE_LIFECYCLE_MODELS) == RULE_LIFECYCLE_TABLES

    for model in RULE_LIFECYCLE_MODELS:
        table = model.__table__
        assert issubclass(model, TenantOwnedMixin), model.__name__

        tenant_column = table.c.tenant_id
        assert tenant_column.nullable is False, table.name
        # tenant_id 同时出现在各复合外键里，这里只取指向 tenants 的单列外键
        tenant_fks = [
            fk for fk in tenant_column.foreign_keys if fk.target_fullname == "tenants.id"
        ]
        assert len(tenant_fks) == 1, table.name
        assert tenant_fks[0].ondelete == "RESTRICT"

        unique_names = {
            constraint.name
            for constraint in table.constraints
            if isinstance(constraint, UniqueConstraint)
        }
        assert f"uq_{table.name}_id_tenant" in unique_names, table.name

        rule_set_fks = [
            constraint
            for constraint in table.constraints
            if isinstance(constraint, ForeignKeyConstraint)
            and constraint.name == f"fk_{table.name}_rule_set_tenant"
        ]
        assert len(rule_set_fks) == 1, table.name
        rule_set_fk = rule_set_fks[0]
        assert rule_set_fk.ondelete == "CASCADE"
        assert rule_set_fk.deferrable is True
        assert rule_set_fk.initially == "DEFERRED"


def test_lifecycle_tables_have_tenant_unique_and_audit_columns(world: World) -> None:
    assert set(APPEND_ONLY_TABLES) == {
        "rule_source_artifacts",
        "rule_identities",
        "rule_revisions",
        "rule_group_revisions",
        "rule_group_revision_items",
        "rule_compilation_stages",
        # E3.1（Q2）：执行计划行追加型、无 updated_at（表由 create_all 建，
        # 因此不在 RULE_LIFECYCLE_TABLES / RULE_LIFECYCLE_MODELS 里）
        "rule_execution_plans",
    }

    for model in RULE_LIFECYCLE_MODELS:
        table = model.__table__
        assert table.c.created_at.nullable is False, table.name
        assert table.c.created_at.server_default is not None, table.name
        if table.name in APPEND_ONLY_TABLES:
            assert "updated_at" not in table.c, table.name
        else:
            assert table.c.updated_at.nullable is False, table.name
            assert table.c.updated_at.server_default is not None, table.name
            assert table.c.updated_at.onupdate is not None, table.name

    # schema_version 默认值与哈希模块的常量同源
    for model in (RuleRevision, RuleSetVersion):
        default_sql = str(model.__table__.c.schema_version.server_default.arg)
        assert AST_SCHEMA_VERSION in default_sql, model.__name__

    # canonical_ast / content_hash / fingerprint 一律不给默认值
    assert RuleRevision.__table__.c.canonical_ast.server_default is None
    assert RuleRevision.__table__.c.content_hash.server_default is None
    assert RuleSetVersion.__table__.c.content_hash.server_default is None

    # 结构性断言：11 张表**没有**任何思维链列
    forbidden = (
        "reasoning",
        "reasoning_content",
        "thinking",
        "chain_of_thought",
        "cot",
        "scratchpad",
        "raw_response",
        "analysis_trace",
        "messages",
    )
    for model in RULE_LIFECYCLE_MODELS:
        for column in model.__table__.columns:
            assert column.name.lower() not in forbidden, f"{model.__name__}.{column.name}"


# ============================================================================
# 跨租户（计划用例 3–4）
# ============================================================================


def test_cross_tenant_reference_is_rejected(world: World) -> None:
    with session_for(world.tenant_b) as db:
        rule_set_b = new_rule_set(db, world.tenant_b)
        identity_b = make_identity(db, rule_set_b)
        db.commit()
        rule_set_b_id = rule_set_b.id
        identity_b_id = identity_b.id

    # 租户 A 的原始材料不许挂到租户 B 的规则集（复合外键，DEFERRED → 提交时报错）
    with session_for(world.tenant_a) as db:
        db.add(
            RuleSourceArtifact(
                tenant_id=world.tenant_a,
                rule_set_id=rule_set_b_id,
                source_type="upload_file",
                content_hash=digest("cross-tenant-artifact"),
                file_name="越界.xlsx",
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    # 租户 A 的修订不许挂在租户 B 的身份锚上
    with session_for(world.tenant_a) as db:
        rule_set_a = new_rule_set(db, world.tenant_a)
        db.add(
            RuleRevision(
                tenant_id=world.tenant_a,
                rule_set_id=rule_set_a.id,
                rule_identity_id=identity_b_id,
                revision_no=1,
                canonical_ast=sample_ast(),
                content_hash=digest("cross-tenant-revision"),
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()


def test_cross_tenant_rows_are_invisible(world: World) -> None:
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a)
        artifact_a = make_artifact(db, rule_set, content_hash=digest("artifact-tenant-a"))
        db.commit()
        artifact_a_id = artifact_a.id

    with session_for(world.tenant_b) as db:
        rule_set_b = new_rule_set(db, world.tenant_b)
        artifact_b = make_artifact(db, rule_set_b, content_hash=digest("artifact-tenant-b"))
        db.commit()
        artifact_b_id = artifact_b.id

    with session_for(world.tenant_a) as db:
        visible_ids = set(db.execute(select(RuleSourceArtifact.id)).scalars())
        assert artifact_a_id in visible_ids
        assert artifact_b_id not in visible_ids
        assert db.get(RuleSourceArtifact, artifact_b_id) is None

    # 未绑定租户的通道（后台 / 迁移）仍能看到两行：证明"不可见"来自租户过滤
    with SessionLocal() as db:
        all_ids = set(db.execute(select(RuleSourceArtifact.id)).scalars())
        assert {artifact_a_id, artifact_b_id} <= all_ids


# ============================================================================
# 不可变性执法（计划用例 5–6）
# ============================================================================


def test_rule_revision_update_and_delete_are_rejected(world: World) -> None:
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a)
        identity = make_identity(db, rule_set)
        revision = make_revision(db, rule_set, identity)
        group = make_group_revision(db, rule_set, logic="all")
        group_item = make_group_item(db, rule_set, group, revision)
        db.commit()
        revision_id = revision.id
        group_id = group.id
        group_item_id = group_item.id

    # --- ORM 面：UPDATE 修订被拒（维护上下文也一样，见下方断言） ---
    with session_for(world.tenant_a) as db:
        row = db.get(RuleRevision, revision_id)
        assert row is not None
        row.content_hash = digest("orm-tamper")
        with pytest.raises(guards.ImmutableLifecycleError):
            db.flush()
        db.rollback()

    # --- ORM 面：DELETE 组成员被拒 ---
    with session_for(world.tenant_a) as db:
        row = db.get(RuleGroupRevisionItem, group_item_id)
        db.delete(row)
        with pytest.raises(guards.ImmutableLifecycleError):
            db.flush()
        db.rollback()

    # --- raw SQL 面：触发器独立生效（绕过 ORM 也拦得住） ---
    with engine.connect() as conn:
        trans = conn.begin()
        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("UPDATE rule_group_revisions SET logic = 'any' WHERE id = :id"),
                {"id": group_id},
            )
        assert "rule_lifecycle_immutable" in str(excinfo.value)
        trans.rollback()

    with engine.connect() as conn:
        trans = conn.begin()
        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("DELETE FROM rule_revisions WHERE id = :id"), {"id": revision_id}
            )
        assert "rule_lifecycle_immutable" in str(excinfo.value)
        trans.rollback()

    # 修订仍然在（两次拒绝都没有留下副作用）
    with session_for(world.tenant_a) as db:
        row = db.get(RuleRevision, revision_id)
        assert row is not None and row.content_hash != digest("orm-tamper")


def test_draft_version_mutable_published_version_frozen(world: World) -> None:
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a)
        identity = make_identity(db, rule_set)
        revision = make_revision(db, rule_set, identity)
        version = make_version(db, rule_set, version_no=1, status="draft")
        make_version_item(db, rule_set, version, ordinal=1, rule_revision=revision)
        db.commit()
        version_id = version.id

    # draft：全列可改
    with session_for(world.tenant_a) as db:
        row = db.get(RuleSetVersion, version_id)
        row.content_hash = digest("draft-edit")
        row.label = "first draft"
        db.commit()

    # 发布：draft → published（发布事务负责先 supersede 旧版本）
    with session_for(world.tenant_a) as db:
        row = db.get(RuleSetVersion, version_id)
        row.status = "published"
        row.published_at = utcnow()
        row.published_by = "tester"
        db.commit()

    # published：冻结列不可改
    with session_for(world.tenant_a) as db:
        row = db.get(RuleSetVersion, version_id)
        row.content_hash = digest("published-tamper")
        with pytest.raises(guards.ImmutableLifecycleError):
            db.flush()
        db.rollback()

    # published：不允许回退状态（只允许 → superseded）
    with session_for(world.tenant_a) as db:
        row = db.get(RuleSetVersion, version_id)
        row.status = "draft"
        with pytest.raises(guards.ImmutableLifecycleError):
            db.flush()
        db.rollback()

    # 只允许 status → superseded（可同时写 superseded_at）
    with session_for(world.tenant_a) as db:
        row = db.get(RuleSetVersion, version_id)
        row.status = "superseded"
        row.superseded_at = utcnow()
        db.commit()

    # superseded 之后依旧冻结
    with session_for(world.tenant_a) as db:
        row = db.get(RuleSetVersion, version_id)
        row.label = "late edit"
        with pytest.raises(guards.ImmutableLifecycleError):
            db.flush()
        db.rollback()

    # 成员随父版本冻结：已发布版本上的成员不可改、不可删
    with session_for(world.tenant_a) as db:
        item = db.execute(
            select(RuleSetVersionItem).where(
                RuleSetVersionItem.rule_set_version_id == version_id
            )
        ).scalars().one()
        item.ordinal = 7
        with pytest.raises(guards.ImmutableLifecycleError):
            db.flush()
        db.rollback()

    with session_for(world.tenant_a) as db:
        item = db.execute(
            select(RuleSetVersionItem).where(
                RuleSetVersionItem.rule_set_version_id == version_id
            )
        ).scalars().one()
        db.delete(item)
        with pytest.raises(guards.ImmutableLifecycleError):
            db.flush()
        db.rollback()


def test_group_revision_update_and_delete_are_rejected(world: World) -> None:
    """规则组修订与规则修订同级不可变（ORM 两面 + raw SQL 触发器）。"""

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="group-immutable")
        identity = make_identity(db, rule_set)
        revision = make_revision(db, rule_set, identity)
        group = make_group_revision(db, rule_set, logic="all")
        make_group_item(db, rule_set, group, revision)
        db.commit()
        group_id = group.id

    # ORM：改组合逻辑被拒
    with session_for(world.tenant_a) as db:
        row = db.get(RuleGroupRevision, group_id)
        row.logic = "any"
        with pytest.raises(guards.ImmutableLifecycleError):
            db.flush()
        db.rollback()

    # ORM：删除被拒
    with session_for(world.tenant_a) as db:
        row = db.get(RuleGroupRevision, group_id)
        db.delete(row)
        with pytest.raises(guards.ImmutableLifecycleError):
            db.flush()
        db.rollback()

    # raw SQL：触发器独立拦截（无需摘 ORM 守卫，raw SQL 本就绕过它）
    with engine.connect() as conn:
        trans = conn.begin()
        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("DELETE FROM rule_group_revisions WHERE id = :id"), {"id": group_id}
            )
        assert "rule_lifecycle_immutable" in str(excinfo.value)
        trans.rollback()

    with session_for(world.tenant_a) as db:
        assert db.get(RuleGroupRevision, group_id) is not None


# ============================================================================
# 哈希（计划用例 7–9）
# ============================================================================


def test_same_ast_same_hash(world: World) -> None:
    ast = sample_ast()
    baseline = hash_canonical_ast(ast)

    # JSON 往返不改变哈希
    assert hash_canonical_ast(json.loads(json.dumps(ast))) == baseline
    # 不参与哈希的字段（出处 / 原子 ID）变化不影响哈希
    assert (
        hash_canonical_ast(
            sample_ast(
                atomic_id="atomic.other",
                source_refs=[{"block": "b9", "text_sha256": digest("other")}],
                provenance={"origin": "somewhere-else"},
            )
        )
        == baseline
    )
    # None / 空容器被丢弃：省略与显式空值同哈希
    assert hash_canonical_ast(sample_ast(at_least_n=None, condition=[], exceptions=[])) == baseline

    # PG jsonb 的数字回读（5.0 → 5.0、0.50 → 0.5、1e2 → 100）不改变哈希
    with engine.begin() as conn:
        for value in (5.0, 0.50, 1e2, 0, -0.0, 0.01):
            roundtripped = conn.execute(
                text("SELECT CAST(:payload AS jsonb)"),
                {"payload": json.dumps({"tolerance": {"type": "relative", "value": value}})},
            ).scalar()
            assert hash_canonical_ast(sample_ast(tolerance=roundtripped["tolerance"])) == (
                hash_canonical_ast(sample_ast(tolerance={"type": "relative", "value": value}))
            ), value

    # 原始材料与文本块哈希：文本块与黄金集同源
    assert hash_artifact_bytes(b"abc") == hash_artifact_bytes(b"abc") != hash_artifact_bytes(b"abd")
    golden_dir = Path(__file__).resolve().parent / "golden"
    if str(golden_dir) not in sys.path:
        sys.path.insert(0, str(golden_dir))
    import golden_schema  # noqa: E402

    sample_text = "第一条  合同金额  \r\n第二条\r\n\r\n"
    assert hash_text_block(sample_text) == golden_schema.sha256_text(
        golden_schema.canonical_text(sample_text)
    )


def test_canonical_json_preserves_long_numeric_precision(world: World) -> None:
    """29 位以上有效数字不得被 decimal context 精度静默舍入（否则不同数字同哈希）。"""

    big_a = 123456789012345678901234567890123456789
    big_b = 123456789012345678901234567890123456780
    assert canonical_json({"v": big_a}) != canonical_json({"v": big_b})
    assert canonical_json({"v": 10**40}) != canonical_json({"v": 10**40 + 1})
    assert canonical_json({"v": Decimal(big_a)}) != canonical_json({"v": Decimal(big_b)})
    assert hash_canonical_ast(sample_ast(tolerance={"value": big_a})) != (
        hash_canonical_ast(sample_ast(tolerance={"value": big_b}))
    )

    # 长小数（>28 位）同样不得丢位
    long_fraction = "0." + "1" * 40
    assert canonical_json({"v": Decimal(long_fraction)}) == f'{{"v":"{long_fraction}"}}'
    assert canonical_json({"v": Decimal(long_fraction + "2")}) != canonical_json(
        {"v": Decimal(long_fraction + "3")}
    )

    # 原有归一化行为不变：同值不同写法仍同串
    for value in (5, 5.0, Decimal("5.0"), Decimal("5.00"), Decimal("5E+0")):
        assert canonical_json({"v": value}) == '{"v":"5"}', value
    assert canonical_json({"v": 1e2}) == '{"v":"100"}'
    assert canonical_json({"v": 0}) == '{"v":"0"}'
    assert canonical_json({"v": -0.0}) == '{"v":"0"}'
    assert canonical_json({"v": Decimal("-0.000")}) == '{"v":"0"}'
    assert canonical_json({"v": 0.50}) == '{"v":"0.5"}'
    assert canonical_json({"v": Decimal("100.00")}) == '{"v":"100"}'
    # 与 PG jsonb 回读一致（5.0 / 0.50 / 1e2 / -0.0）
    with engine.begin() as conn:
        for value in (5.0, 0.50, 1e2, -0.0):
            roundtripped = conn.execute(
                text("SELECT CAST(:payload AS jsonb)"),
                {"payload": json.dumps({"v": value})},
            ).scalar()
            assert canonical_json(roundtripped) == canonical_json({"v": value})


def test_ast_hash_is_field_sensitive_and_rejects_unknown_keys(world: World) -> None:
    ast = sample_ast()
    baseline = hash_canonical_ast(ast)

    # 参与哈希的字段：任何语义变化都必须换哈希
    assert hash_canonical_ast(sample_ast(operator="ge")) != baseline
    assert hash_canonical_ast(sample_ast(statement=ast["statement"] + "。")) != baseline
    assert hash_canonical_ast(sample_ast(schema_version="2.1")) != baseline
    assert hash_canonical_ast(sample_ast(intents=["齐套性"])) != baseline
    assert hash_canonical_ast(sample_ast(legacy_uncompiled=True)) != baseline

    # D9：白名单外的顶层键直接 ValueError（强制"字段增删敏感"）
    with pytest.raises(ValueError) as excinfo:
        hash_canonical_ast(sample_ast(brand_new_field=1))
    assert "brand_new_field" in str(excinfo.value)

    with pytest.raises(TypeError):
        hash_canonical_ast(["not", "a", "mapping"])  # type: ignore[arg-type]

    # 数字规范化：非有限浮点 / 不支持类型都显式报错，且带路径
    with pytest.raises(ValueError):
        canonical_json({"v": float("nan")})
    with pytest.raises(ValueError):
        canonical_json({"v": float("inf")})
    with pytest.raises(TypeError) as excinfo:
        canonical_json({"a": [{"b": {1, 2}}]})
    assert "$.a[0].b" in str(excinfo.value)


def test_version_hash_order_semantics(world: World) -> None:
    items = [
        VersionItemDigest(ordinal=1, enabled=True, kind="rule", content_hash="a" * 64),
        VersionItemDigest(ordinal=3, enabled=True, kind="rule", content_hash="b" * 64),
    ]
    compact = [
        VersionItemDigest(ordinal=1, enabled=True, kind="rule", content_hash="a" * 64),
        VersionItemDigest(ordinal=2, enabled=True, kind="rule", content_hash="b" * 64),
    ]
    # D5：ordinal 空洞被紧凑重编号消除；输入顺序不影响结果
    assert hash_version_content(items) == hash_version_content(compact)
    assert hash_version_content(items) == hash_version_content(list(reversed(items)))
    # enabled / kind / content_hash / schema_version 都参与
    assert hash_version_content(items) != hash_version_content(
        [items[0], VersionItemDigest(3, False, "rule", "b" * 64)]
    )
    assert hash_version_content(items) != hash_version_content(
        [items[0], VersionItemDigest(3, True, "group", "b" * 64)]
    )
    assert hash_version_content(items) != hash_version_content(
        [items[0], VersionItemDigest(3, True, "rule", "c" * 64)]
    )
    assert hash_version_content(items) != hash_version_content(items, schema_version="2.1")
    # 重复 ordinal 是调用错误
    with pytest.raises(ValueError):
        hash_version_content([items[0], VersionItemDigest(1, True, "rule", "d" * 64)])

    # 规则组：成员顺序/重复不影响；logic + threshold 参与；group_key 不参与
    members = ["a" * 64, "b" * 64]
    assert hash_group_revision(logic="all", threshold=None, member_hashes=members) == (
        hash_group_revision(logic="all", threshold=None, member_hashes=list(reversed(members)) + members[:1])
    )
    assert hash_group_revision(logic="all", threshold=None, member_hashes=members) != (
        hash_group_revision(logic="any", threshold=None, member_hashes=members)
    )
    assert hash_group_revision(logic="at_least", threshold=1, member_hashes=members) != (
        hash_group_revision(logic="at_least", threshold=2, member_hashes=members)
    )
    with pytest.raises(ValueError):
        hash_group_revision(logic="all", threshold=2, member_hashes=members)
    with pytest.raises(ValueError):
        hash_group_revision(logic="at_least", threshold=None, member_hashes=members)
    assert set(GROUP_LOGICS) == {"all", "any", "at_least"}


# ============================================================================
# Finding 指纹与 reopen（计划用例 10–11）
# ============================================================================


def test_finding_fingerprint_is_stable_across_runs(world: World) -> None:
    kwargs = {
        "finding_type": "conflict",
        "reason_code": "boundary_overlap",
        "target_kind": "candidate",
        "target_ref": digest("candidate-ast"),
    }
    first = compute_finding_fingerprint(**kwargs)
    # 跨运行 / 跨时间稳定（函数不读时钟、不读 run_id / tenant_id）
    assert compute_finding_fingerprint(**kwargs) == first
    assert len(first) == 64

    # 判别子参与，且"排序后拼接"的约定使双方顺序无关
    pair = "|".join(sorted([digest("left"), digest("right")]))
    flipped = "|".join(sorted([digest("right"), digest("left")]))
    assert compute_finding_fingerprint(**kwargs, discriminator=pair) == (
        compute_finding_fingerprint(**kwargs, discriminator=flipped)
    )
    assert compute_finding_fingerprint(**kwargs, discriminator=pair) != first

    # 类型 / 原因码 / 目标种类 / 目标引用任一变化都换指纹
    assert compute_finding_fingerprint(**{**kwargs, "finding_type": "duplicate"}) != first
    assert compute_finding_fingerprint(**{**kwargs, "reason_code": "redundant"}) != first
    assert compute_finding_fingerprint(**{**kwargs, "target_kind": "group"}) != first
    assert compute_finding_fingerprint(**{**kwargs, "target_ref": digest("other")}) != first

    with pytest.raises(ValueError):
        compute_finding_fingerprint(**{**kwargs, "reason_code": ""})


def _snapshot_from_row(row: RuleFinding) -> FindingSnapshot:
    return FindingSnapshot(
        fingerprint=row.fingerprint,
        finding_type=row.type,
        reason_code=row.reason_code,
        target_kind=row.target_kind,
        target_ref=row.target_ref,
        run_id=row.run_id,
        rule_set_id=row.rule_set_id,
        severity=row.severity,
        blocking=row.blocking,
        status=row.status,
        proposals=tuple(row.proposals or ()),
        recommended_action=row.recommended_action,
        impact=dict(row.impact or {}),
        cluster_key=row.cluster_key,
        confidence_gap=row.confidence_gap,
        evidence=tuple(row.evidence or ()),
        id=row.id,
        first_seen_run_id=row.first_seen_run_id,
        reopen_count=row.reopen_count,
        attempt_count=row.attempt_count,
        resolved_at=row.resolved_at,
        created_at=row.created_at,
    )


def test_finding_refind_reopens_instead_of_inserting(world: World) -> None:
    """再检出同一问题 → reopen 同一行，而不是新增。

    E1.2 起本用例改用**真实写路径** ``rule_lifecycle_service.upsert_finding``（删除了
    测试内的 ``_apply_plan``）：断言逐条保留，只是从"计划器的 updates 字典"改成
    "服务结果 + 数据库行"——因为状态变化现在必须经过服务层（E1.2 的验收要求）。
    """

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a)
        run1 = make_run(db, rule_set)
        candidate = make_candidate(db, rule_set, run1)
        fingerprint = compute_finding_fingerprint(
            finding_type="conflict",
            reason_code="boundary_overlap",
            target_kind="candidate",
            target_ref=candidate.fingerprint,
        )
        evidence1 = [
            {"kind": "conflict_pair", "ref": {"text_sha256": digest("pair-1")}, "detail": "边界重叠"}
        ]
        incoming1 = FindingSnapshot(
            fingerprint=fingerprint,
            finding_type="conflict",
            reason_code="boundary_overlap",
            target_kind="candidate",
            target_ref=candidate.fingerprint,
            run_id=run1.id,
            rule_set_id=rule_set.id,
            severity="warning",
            blocking=True,
            evidence=tuple(evidence1),
        )
        created = upsert_finding(db, tenant_id=world.tenant_a, incoming=incoming1)
        assert created.action == "create"
        assert created.status == "open"
        assert created.reopened is False
        db.commit()
        rule_set_id = rule_set.id

        rows = db.execute(
            select(RuleFinding).where(RuleFinding.fingerprint == fingerprint)
        ).scalars().all()
        assert len(rows) == 1
        finding_id = rows[0].id
        first_seen_run_id = rows[0].first_seen_run_id == run1.id
        assert first_seen_run_id
        created_at = rows[0].created_at
        assert created_at is not None

        # 人工/LLM 处置为"已验证解决"（状态变化同样经服务层）
        transition_finding(
            db,
            tenant_id=world.tenant_a,
            finding_id=finding_id,
            target_status="verified_resolved",
            reason_code="verification_passed",
        )
        db.commit()

    # 再次检出（新运行）→ reopen 同一行，而不是新增
    with session_for(world.tenant_a) as db:
        run2 = make_run(db, rule_set)
        row = db.get(RuleFinding, finding_id)
        evidence2 = [
            {"kind": "conflict_pair", "ref": {"text_sha256": digest("pair-1")}, "detail": "边界重叠"},
            {"kind": "source_span", "ref": {"text_sha256": digest("span-2")}, "detail": "原文证据"},
        ]
        incoming2 = FindingSnapshot(
            fingerprint=fingerprint,
            finding_type="conflict",
            reason_code="boundary_overlap",
            target_kind="candidate",
            target_ref=row.target_ref,
            run_id=run2.id,
            rule_set_id=rule_set_id,
            severity="error",
            blocking=True,
            proposals=({"proposal_id": "p1", "kind": "ast_patch", "patch": {}},),
            recommended_action="ast_patch",
            impact={"risk_level": "high", "bulkable": False},
            cluster_key="cluster-1",
            confidence_gap=0.18,
            evidence=tuple(evidence2),
        )
        reopened = upsert_finding(db, tenant_id=world.tenant_a, incoming=incoming2)
        assert reopened.action == "reopen"
        assert reopened.reopened is True
        assert reopened.reopen_count == 1
        db.commit()

        # 保留 id / first_seen_run_id / created_at；刷新其它语义列
        row = db.get(RuleFinding, finding_id)
        assert row.id == finding_id
        assert row.created_at == created_at
        assert row.run_id == run2.id
        assert row.first_seen_run_id == run1.id
        assert row.reopen_count == 1
        assert row.status == "open"
        assert row.resolved_at is None
        assert row.attempt_count == 0
        assert row.severity == "error"
        assert row.cluster_key == "cluster-1"
        assert row.confidence_gap == 0.18
        assert row.proposals[0]["proposal_id"] == "p1"
        assert row.impact == {"risk_level": "high", "bulkable": False}
        assert len(row.evidence) == 2  # 重复证据被去重

        # 同一问题仍然存在（已 open）→ touch：只更新 run_id/last_seen_at，不涨 reopen_count
        run3 = make_run(db, rule_set)
        incoming3 = FindingSnapshot(
            fingerprint=fingerprint,
            finding_type="conflict",
            reason_code="boundary_overlap",
            target_kind="candidate",
            target_ref=row.target_ref,
            run_id=run3.id,
            rule_set_id=rule_set_id,
            evidence=tuple(evidence2),
        )
        touched = upsert_finding(db, tenant_id=world.tenant_a, incoming=incoming3)
        assert touched.action == "touch"
        assert touched.reopened is False
        db.commit()
        row = db.get(RuleFinding, finding_id)
        assert row.reopen_count == 1 and row.run_id == run3.id
        assert row.status == "open"
        assert len(row.evidence) == 2  # 去重后仍是两条（同一问题的新证据没有被丢掉）

        # 被豁免的问题再出现 → waiver_applies（豁免经真实四要素写路径授权）
        waive_finding(
            db,
            tenant_id=world.tenant_a,
            finding_id=finding_id,
            rationale={"summary": "该冲突属于历史遗留编号规则，本期确认不影响执行"},
            applicability={
                "scope": "finding_type",
                "rule_set_id": str(rule_set_id),
                "finding_type": "conflict",
                "expires_at": (utcnow() + timedelta(days=1)).isoformat(),
            },
            resolver_type="llm",
            resolver_id="llm:critic-v2",
        )
        db.commit()
        run4 = make_run(db, rule_set)
        incoming4 = FindingSnapshot(
            fingerprint=fingerprint,
            finding_type="conflict",
            reason_code="boundary_overlap",
            target_kind="candidate",
            target_ref=row.target_ref,
            run_id=run4.id,
            rule_set_id=rule_set_id,
        )
        applies = upsert_finding(db, tenant_id=world.tenant_a, incoming=incoming4)
        assert applies.action == "waiver_applies"
        assert applies.waiver_resolution_id is not None
        db.commit()
        row = db.get(RuleFinding, finding_id)
        assert row.status == "waived" and row.reopen_count == 1

        # 指纹不一致是调用错误（计划器的纯函数契约，唯一约束按指纹去重）
        with pytest.raises(ValueError):
            plan_finding_upsert(
                _snapshot_from_row(row),
                FindingSnapshot(
                    fingerprint=digest("other-fingerprint"),
                    finding_type="conflict",
                    reason_code="boundary_overlap",
                    target_kind="candidate",
                    target_ref=row.target_ref,
                    run_id=run4.id,
                    rule_set_id=rule_set_id,
                ),
            )

    # 证据去重 + 只保留最近 MAX_EVIDENCE_ENTRIES 条
    entries = [
        {"kind": "source_span", "ref": {"text_sha256": digest("ev", index)}} for index in range(25)
    ]
    merged = merge_evidence(entries[:20], entries[20:] + [entries[0]])
    assert len(merged) == MAX_EVIDENCE_ENTRIES == 20
    # 重复出现的 entries[0] 仍保留（内容不变），尾部是最新的
    assert merged[-1] == entries[0]


# ============================================================================
# 思维链策略（计划用例 12）
# ============================================================================


def test_jsonb_cannot_store_chain_of_thought(world: World) -> None:
    bad_payloads = [
        {"schema_version": "2.0", "statement": "x", "provenance": {"reasoning": "先想很久"}},
        {"schema_version": "2.0", "statement": "x", "condition": [{"nested": {"Chain_Of_Thought": "..."}}]},
        {"schema_version": "2.0", "statement": "x", "exceptions": [[{"thinking": "..."}]]},
        {"schema_version": "2.0", "statement": "x", "metadata": {"COT": "..."}},
        {"schema_version": "2.0", "statement": "x", "provenance": {"step": {"internal_monologue": "..."}}},
    ]

    for index, payload in enumerate(bad_payloads):
        db = session_for(world.tenant_a)
        try:
            rule_set = new_rule_set(db, world.tenant_a, prefix=f"cot-{index}")
            run = make_run(db, rule_set)
            db.add(
                CandidateRuleRevision(
                    tenant_id=rule_set.tenant_id,
                    rule_set_id=rule_set.id,
                    run_id=run.id,
                    candidate_no=1,
                    canonical_ast=payload,
                    fingerprint=digest("cot", index),
                )
            )
            with pytest.raises(guards.ChainOfThoughtPayloadError):
                db.commit()
        finally:
            db.rollback()
            db.close()

    # D8 明确不含 analysis：结构化分析不误伤；结构化 rationale/evidence 正常入库
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="cot-ok")
        run = make_run(db, rule_set)
        candidate = make_candidate(
            db,
            rule_set,
            run,
            ast=sample_ast(provenance={"analysis": "结构化分析结论", "declared_scenario": "trade"}),
        )
        finding = make_finding(
            db,
            rule_set,
            run,
            candidate_id=candidate.id,
            evidence=[{"kind": "ast_diff", "ref": {"text_sha256": digest("ok")}, "detail": "结构化证据"}],
            proposals=[{"proposal_id": "p1", "kind": "ast_patch", "patch": {"operator": "le"}}],
        )
        make_resolution(
            db,
            rule_set,
            finding,
            rationale={"summary": "结构化理由", "decided_by": "llm"},
        )
        db.commit()
        assert candidate.id is not None and finding.id is not None


def test_chain_of_thought_key_variants_are_rejected(world: World) -> None:
    """键名归一化（NFKC + 去非字母数字 + casefold）让写法变体无法绕过黑名单。"""

    variants = [
        {"chainOfThought": "..."},
        {"chain-of-thought": "..."},
        {"Chain_Of_Thought": "..."},
        {"ｃｏｔ": "..."},  # 全角
        {"scratch pad": "..."},
        {"Reasoning Trace": "..."},
        {"thinkingProcess": "..."},
        {"hidden.reasoning": "..."},
        {"Internal Monologue": "..."},
    ]
    for index, payload in enumerate(variants):
        db = session_for(world.tenant_a)
        try:
            rule_set = new_rule_set(db, world.tenant_a, prefix=f"cot-variant-{index}")
            run = make_run(db, rule_set)
            db.add(
                CandidateRuleRevision(
                    tenant_id=rule_set.tenant_id,
                    rule_set_id=rule_set.id,
                    run_id=run.id,
                    candidate_no=1,
                    canonical_ast={"schema_version": "2.0", "statement": "x", **payload},
                    fingerprint=digest("cot-variant", index),
                )
            )
            with pytest.raises(guards.ChainOfThoughtPayloadError):
                db.commit()
        finally:
            db.rollback()
            db.close()

    # 归一化函数：去分隔符 / 大小写 / 全角
    assert guards.normalize_key("Chain-Of_Thought") == "chainofthought"
    assert guards.normalize_key("ｃｏｔ") == "cot"
    assert guards.normalize_key("scratch pad") == "scratchpad"
    # D8：analysis 不列入；reasoning_tokens 这类正当统计键也不误伤
    assert guards.is_chain_of_thought_key("analysis") is False
    assert guards.is_chain_of_thought_key("reasoning_tokens") is False
    assert guards.is_chain_of_thought_key("reasoning") is True
    assert guards.is_chain_of_thought_key("ReasoningTrace") is True


# ============================================================================
# 词表与级联（计划用例 13–14）
# ============================================================================


def test_finding_vocabulary_matches_golden_schema(world: World) -> None:
    golden_dir = Path(__file__).resolve().parent / "golden"
    if str(golden_dir) not in sys.path:
        sys.path.insert(0, str(golden_dir))
    import golden_schema  # noqa: E402

    assert FINDING_TYPES == golden_schema.FINDING_TYPES
    assert len(FINDING_TYPES) == 15
    assert FINDING_SEVERITIES == golden_schema.SEVERITIES == ("error", "warning", "info")
    # 词表自身不得有重复项
    for vocabulary in (
        FINDING_TYPES,
        FINDING_SEVERITIES,
        FINDING_STATUSES,
        FINDING_TARGET_KINDS,
        GROUP_LOGICS,
    ):
        assert len(set(vocabulary)) == len(vocabulary), vocabulary
    # 发布后冻结的语义列：11 个（计划 §4 的点名集）
    assert len(VERSION_FROZEN_COLUMNS) == 11


def test_rule_set_delete_cascades_all_lifecycle_rows(world: World) -> None:
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="cascade")
        row_ids = make_full_lifecycle_graph(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id
    assert set(row_ids) == set(RULE_LIFECYCLE_TABLES)
    assert len(set(row_ids.values())) == 12

    # 邻居规则集（另一租户）不受影响
    with session_for(world.tenant_b) as db:
        neighbor = new_rule_set(db, world.tenant_b, prefix="neighbor")
        neighbor_ids = make_full_lifecycle_graph(db, neighbor)
        db.commit()
        neighbor_rule_set_id = neighbor.id

    with session_for(world.tenant_a) as db:
        rule_set = db.get(RuleSet, rule_set_id)
        db.delete(rule_set)
        db.commit()

    with engine.connect() as conn:
        for table in RULE_LIFECYCLE_TABLES:
            remaining = conn.execute(
                text(f"SELECT count(*) FROM {table} WHERE rule_set_id = :rule_set_id"),
                {"rule_set_id": rule_set_id},
            ).scalar_one()
            assert remaining == 0, table
            neighbor_remaining = conn.execute(
                text(f"SELECT count(*) FROM {table} WHERE rule_set_id = :rule_set_id"),
                {"rule_set_id": neighbor_rule_set_id},
            ).scalar_one()
            assert neighbor_remaining == 1, table
        assert conn.execute(
            text("SELECT count(*) FROM rule_revisions WHERE id = :id"),
            {"id": neighbor_ids["rule_revisions"]},
        ).scalar_one() == 1


# ============================================================================
# E2.3 第 12 张表：rule_compilation_stages（阶段记录，追加型 / 永不 UPDATE）
# ============================================================================


def test_compilation_stages_table_structure(world: World) -> None:
    """列 / 复合外键 / CHECK / 两个部分唯一索引（结构单一来源在 ORM）。"""

    table = RuleCompilationStage.__table__
    assert table.name == "rule_compilation_stages"
    assert set(table.c.keys()) == {
        "id",
        "tenant_id",
        "rule_set_id",
        "run_id",
        "candidate_id",
        "stage",
        "attempt",
        "status",
        "reason_code",
        "input_digest",
        "output_digest",
        "payload",
        "model_snapshot",
        "prompt_snapshot",
        "llm_calls",
        "duration_ms",
        "created_at",
    }
    assert "updated_at" not in table.c  # 追加型：单次写入即终态（Q1 / R2）

    # 复合外键：rule_sets / run / candidate 全部 CASCADE + DEFERRED
    fks = {
        constraint.name: constraint
        for constraint in table.constraints
        if isinstance(constraint, ForeignKeyConstraint)
    }
    for name, target in (
        ("fk_rule_compilation_stages_rule_set_tenant", "rule_sets"),
        ("fk_rule_compilation_stages_run_tenant", "rule_compilation_runs"),
        ("fk_rule_compilation_stages_candidate_tenant", "candidate_rule_revisions"),
    ):
        constraint = fks[name]
        assert constraint.ondelete == "CASCADE", name
        assert constraint.deferrable is True, name
        assert constraint.initially == "DEFERRED", name
        assert target in next(iter(constraint.elements)).target_fullname, name

    checks = {
        constraint.name
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    }
    assert checks == {
        "ck_rule_compilation_stages_attempt",
        "ck_rule_compilation_stages_llm_calls",
        "ck_rule_compilation_stages_duration_ms",
    }
    # 不给 stage / status 加 CHECK：E2.4–E2.6 会继续新增阶段与状态
    check_texts = " ".join(
        str(constraint.sqltext)
        for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    )
    assert "stage" not in check_texts
    assert "status" not in check_texts

    indexes = {index.name: index for index in table.indexes if isinstance(index, Index)}
    assert {
        "uq_rule_compilation_stages_batch",
        "uq_rule_compilation_stages_candidate",
        "ix_rule_compilation_stages_run_id",
        "ix_rule_compilation_stages_stage",
        "ix_rule_compilation_stages_reason_code",
    } <= set(indexes)
    batch = indexes["uq_rule_compilation_stages_batch"]
    assert batch.unique is True
    assert "candidate_id IS NULL" in str(batch.dialect_options["postgresql"]["where"])
    candidate = indexes["uq_rule_compilation_stages_candidate"]
    assert candidate.unique is True
    assert "candidate_id IS NOT NULL" in str(
        candidate.dialect_options["postgresql"]["where"]
    )

    # 列宽 / 可空性
    assert table.c.stage.type.length == 32
    assert table.c.status.type.length == 16
    assert table.c.reason_code.type.length == 48
    assert table.c.input_digest.type.length == 64
    assert table.c.output_digest.nullable is True
    assert table.c.candidate_id.nullable is True
    assert table.c.payload.server_default is not None
    assert table.c.attempt.server_default is not None


def test_compilation_stage_partial_unique_indexes_enforced(world: World) -> None:
    """阶段级幂等的 DB 兜底：批级与候选级各一条部分唯一索引。"""

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="stages-unique")
        run = make_run(db, rule_set)
        first = make_candidate(db, rule_set, run, candidate_no=1)
        second = make_candidate(db, rule_set, run, candidate_no=2)
        make_stage(db, rule_set, run, stage="parser", attempt=1)
        # ① 批级重复 (run, stage, attempt) + candidate_id IS NULL
        db.add(
            RuleCompilationStage(
                tenant_id=world.tenant_a,
                rule_set_id=rule_set.id,
                run_id=run.id,
                stage="parser",
                attempt=1,
                status="ok",
                input_digest=digest("dup-batch"),
            )
        )
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="stages-unique-2")
        run = make_run(db, rule_set)
        first = make_candidate(db, rule_set, run, candidate_no=1)
        second = make_candidate(db, rule_set, run, candidate_no=2)
        make_stage(
            db, rule_set, run, stage="validator", attempt=1, candidate_id=first.id
        )
        # ② 候选级重复 (run, stage, attempt, candidate_id)
        db.add(
            RuleCompilationStage(
                tenant_id=world.tenant_a,
                rule_set_id=rule_set.id,
                run_id=run.id,
                candidate_id=first.id,
                stage="validator",
                attempt=1,
                status="ok",
                input_digest=digest("dup-candidate"),
            )
        )
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="stages-unique-3")
        run = make_run(db, rule_set)
        first = make_candidate(db, rule_set, run, candidate_no=1)
        second = make_candidate(db, rule_set, run, candidate_no=2)
        make_stage(db, rule_set, run, stage="critic", attempt=1, candidate_id=first.id)
        # 不同候选 + 不同 attempt + 批级行可以并存
        make_stage(db, rule_set, run, stage="critic", attempt=1, candidate_id=second.id)
        make_stage(db, rule_set, run, stage="critic", attempt=1)
        make_stage(db, rule_set, run, stage="critic", attempt=2, candidate_id=first.id)
        db.commit()
        rows = db.execute(
            select(RuleCompilationStage).where(RuleCompilationStage.run_id == run.id)
        ).scalars().all()
        assert len(rows) == 4


def test_compilation_stage_orm_guard_rejects_update(world: World) -> None:
    """阶段行永不 UPDATE（ORM 守卫给出可读错误）。"""

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="stages-immutable")
        run = make_run(db, rule_set)
        stage = make_stage(db, rule_set, run, stage="validator", status="ok")
        db.commit()
        stage_id = stage.id

    with session_for(world.tenant_a) as db:
        row = db.get(RuleCompilationStage, stage_id)
        row.reason_code = "late_write"
        with pytest.raises(guards.ImmutableLifecycleError):
            db.flush()
        db.rollback()

    with session_for(world.tenant_a) as db:
        row = db.get(RuleCompilationStage, stage_id)
        assert row is not None and row.reason_code is None


def test_compilation_stage_rejects_chain_of_thought_payload(world: World) -> None:
    """阶段载荷同样受"不保存隐藏思维链"约束（D8）。"""

    from app.models.rule_lifecycle_guards import ChainOfThoughtPayloadError

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="stages-cot")
        run = make_run(db, rule_set)
        db.add(
            RuleCompilationStage(
                tenant_id=world.tenant_a,
                rule_set_id=rule_set.id,
                run_id=run.id,
                stage="parser",
                attempt=1,
                status="ok",
                input_digest=digest("cot"),
                payload={"nested": [{"chain_of_thought": "隐藏推理"}]},
            )
        )
        with pytest.raises(ChainOfThoughtPayloadError):
            db.flush()
        db.rollback()


def test_compilation_stage_cross_tenant_reference_is_rejected(world: World) -> None:
    """跨租户挂阶段行必须被复合外键拒绝（与其它 11 张表同一口径）。"""

    with session_for(world.tenant_b) as db:
        rule_set_b = new_rule_set(db, world.tenant_b, prefix="stages-tenant-b")
        run_b = make_run(db, rule_set_b)
        db.commit()
        rule_set_b_id = rule_set_b.id
        run_b_id = run_b.id

    with session_for(world.tenant_a) as db:
        db.add(
            RuleCompilationStage(
                tenant_id=world.tenant_a,
                rule_set_id=rule_set_b_id,
                run_id=run_b_id,
                stage="parser",
                attempt=1,
                status="ok",
                input_digest=digest("cross-tenant-stage"),
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
