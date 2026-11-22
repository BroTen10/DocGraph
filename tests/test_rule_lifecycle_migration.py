# -*- coding: utf-8 -*-
"""Task E1.1 迁移与触发器测试：幂等 / 结构等价 / 触发器边界 / 维护逃生口 / 约束强制。

对应计划 §8 的用例 15–21（提交 C3）。共享夹具与建行 helper 在
``tests/rule_lifecycle_world.py``，因此本文件可单独运行：

    pytest tests/test_rule_lifecycle_migration.py -q

**结构等价（S1 == S2）的取证方式**：两条路径都在**同一个可回滚事务**里执行
（PG 的 DDL 是事务化的）。这样既能真实地"逆依赖序 drop 后只跑迁移"，又不会污染
module 级夹具的数据与结构；回滚后 12 张表连同数据原样恢复。
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.database import Base, engine, init_db
from app.migrations.rule_lifecycle_v2 import (
    MAINTENANCE_SETTING,
    TRIGGER_FUNCTION_SQL,
    TRIGGER_SPECS,
    apply_rule_lifecycle_v2_migration,
    ensure_rule_lifecycle_tables,
    install_rule_lifecycle_triggers,
    rule_lifecycle_maintenance,
    rule_lifecycle_trigger_installed,
)
from app.migrations.review_version_pin_v1 import install_review_version_pin_foreign_keys
from app.models import (
    RuleCompilationStage,
    RuleRevision,
    RuleSet,
    RuleSetVersion,
    RuleSetVersionItem,
)
from app.models import rule_lifecycle_guards as guards
from app.models.rule_lifecycle import RULE_LIFECYCLE_MODELS, RULE_LIFECYCLE_TABLES
from rule_lifecycle_world import (  # noqa: F401  (world / autouse fixture 由 pytest 发现)
    World,
    make_stage,
    digest,
    make_artifact,
    make_candidate,
    make_finding,
    make_group_item,
    make_group_revision,
    make_identity,
    make_resolution,
    make_revision,
    make_run,
    make_version,
    make_version_item,
    new_rule_set,
    sample_ast,
    session_for,
    utcnow,
    world,
)

_TRIGGER_NAMES = {trigger for _, trigger, _, _ in TRIGGER_SPECS}
#: E3.1：``rule_execution_plans`` 以 NO ACTION DEFERRED 复合外键引用 ``rule_revisions``
#: （计划是不可变事实，不允许悬挂引用），drop 顺序必须**先它后 12 张表**；
#: 触发器断言也把它算进来（``TRIGGER_SPECS`` 9 个）。
_PLAN_TABLE = "rule_execution_plans"
#: E3.2：``rule_graph_projections`` 以 NO ACTION DEFERRED 复合外键引用 ``rule_set_versions``
#: 与 ``rule_sets``（投影行是"版本 × 投影器"的事实，不允许悬挂引用）——它不在 12 张
#: 生命周期表里（表由 create_all 建、无触发器），但 drop 时必须一起带上，否则
#: ``DROP TABLE rule_set_versions`` 会被它的外键挡住。
_PROJECTION_TABLE = "rule_graph_projections"
#: E3.4：``graph_projection_comparisons`` 以 NO ACTION DEFERRED 复合外键引用
#: ``rule_set_versions`` 与 ``rule_sets``（对比结论是"版本 × 投影器"的派生事实，
#: 被引用的版本不允许被删除）——它同样不在 12 张生命周期表里（表由 create_all 建、
#: 无触发器），但 drop 时必须一起带上，否则 ``DROP TABLE rule_set_versions``
#: 会被它的外键挡住（与 E3.2 的 ``rule_graph_projections`` 同类）。
_COMPARISON_TABLE = "graph_projection_comparisons"
#: E3.3：``review_tasks`` 以 NO ACTION DEFERRED 复合外键引用 ``rule_set_versions``
#: （任务固定的版本不允许被删除）与 ``rule_graph_projections``（固定的投影台账行）。
#: ``review_tasks`` 本身不在 12 张生命周期表里、也不参与 S1/S2 结构快照，但它的两个
#: 外键会挡住 ``DROP TABLE``；因此本用例在 drop 前**显式卸下**这两个约束，重建后用
#: 生产迁移入口 ``install_review_version_pin_foreign_keys`` 原样装回。整个过程仍在
#: **同一个可回滚事务**里 ⇒ 回滚后结构与数据原样恢复。
_PIN_FK_NAMES = (
    "fk_review_tasks_rule_set_version_tenant",
    "fk_review_tasks_graph_projection_tenant",
)
_DROP_PIN_FKS_SQL = "ALTER TABLE review_tasks " + ", ".join(
    f"DROP CONSTRAINT IF EXISTS {name}" for name in _PIN_FK_NAMES
)
#: E4.1：证据层里**以 NO ACTION DEFERRED 复合外键引用 ``rule_set_versions``** 的 4 张表
#: （``extraction_plans`` 持版本；``extraction_needs`` → plans；``fact_candidates`` → needs；
#: ``canonical_facts`` → plans/needs）。它们必须与 12 张生命周期表一起 drop，否则
#: ``DROP TABLE rule_set_versions`` 会被外键挡住。**按依赖序**（被引用者在前）排列。
#: 其余 6 张证据表只引用 ``documents`` / ``document_revisions``（本用例不 drop），无需带上。
_EVIDENCE_PLAN_TABLES = (
    "canonical_facts",
    "fact_candidates",
    "extraction_needs",
    "extraction_plans",
)
#: 改动 2/3：drop 顺序里把证据计划表放在 ``rule_set_versions`` 之前（被引用者后 drop）。
_TRIGGER_TABLES = (*RULE_LIFECYCLE_TABLES, _PLAN_TABLE)
_DROP_TABLES_SQL = "DROP TABLE IF EXISTS " + ", ".join(
    (
        *_EVIDENCE_PLAN_TABLES,
        _PLAN_TABLE,
        _COMPARISON_TABLE,
        _PROJECTION_TABLE,
        *reversed(RULE_LIFECYCLE_TABLES),
    )
)
#: 改动 3/3：S1/S2 两条路径 drop 之后都要把**同一组**表建回来（含证据计划表），
#: 否则事务内的结构在比较中途是残缺的，后续任务给生命周期表加指向证据表的引用时会
#: 撞上"表不存在"这种与本用例无关的假失败。
_RESTORE_TABLES = (
    *RULE_LIFECYCLE_TABLES,
    _PLAN_TABLE,
    _PROJECTION_TABLE,
    *_EVIDENCE_PLAN_TABLES,
)



def _structure_snapshot(conn) -> dict[str, list[tuple]]:
    """列 / 约束 / 索引的结构快照（排除触发器，触发器单独断言）。"""

    params = {"tables": list(RULE_LIFECYCLE_TABLES)}
    columns = [
        tuple(row)
        for row in conn.execute(
            text(
                """
                SELECT table_name, column_name, data_type, is_nullable, column_default
                FROM information_schema.columns
                WHERE table_name = ANY(:tables)
                ORDER BY table_name, column_name
                """
            ),
            params,
        )
    ]
    constraints = [
        tuple(row)
        for row in conn.execute(
            text(
                """
                SELECT c.relname, con.conname, con.contype,
                       con.condeferrable, con.condeferred,
                       pg_get_constraintdef(con.oid)
                FROM pg_constraint AS con
                JOIN pg_class AS c ON c.oid = con.conrelid
                WHERE c.relname = ANY(:tables)
                ORDER BY 1, 2
                """
            ),
            params,
        )
    ]
    indexes = [
        tuple(row)
        for row in conn.execute(
            text(
                """
                SELECT tablename, indexname, indexdef
                FROM pg_indexes
                WHERE tablename = ANY(:tables)
                ORDER BY 1, 2
                """
            ),
            params,
        )
    ]
    return {"columns": columns, "constraints": constraints, "indexes": indexes}


def _trigger_names(conn) -> set[str]:
    return {
        row[0]
        for row in conn.execute(
            text(
                """
                SELECT t.tgname
                FROM pg_trigger AS t
                JOIN pg_class AS c ON c.oid = t.tgrelid
                WHERE NOT t.tgisinternal AND c.relname = ANY(:tables)
                """
            ),
            {"tables": list(_TRIGGER_TABLES)},
        )
    }


def _rejected(db, builder) -> str:
    """执行 builder（可能中途 flush）并期望完整性错误；返回错误文本。"""

    with pytest.raises(IntegrityError) as excinfo:
        builder()
        db.commit()
    db.rollback()
    return str(excinfo.value)


# ============================================================================
# 迁移幂等与结构契约（计划用例 15–17）
# ============================================================================


def test_init_db_twice_schema_contract(world: World) -> None:
    init_db()
    init_db()  # 连续两次：create_all + 迁移 + 触发器安装都必须幂等

    with engine.connect() as conn:
        for model in RULE_LIFECYCLE_MODELS:
            orm_columns = {column.name for column in model.__table__.columns}
            actual_columns = {
                row[0]
                for row in conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = :table"
                    ),
                    {"table": model.__tablename__},
                )
            }
            assert actual_columns == orm_columns, model.__tablename__

        for table, trigger, _, _ in TRIGGER_SPECS:
            assert rule_lifecycle_trigger_installed(conn, table, trigger), trigger

        trigger_counts = dict(
            conn.execute(
                text(
                    "SELECT tgname, count(*) FROM pg_trigger "
                    "WHERE NOT tgisinternal AND tgname = ANY(:names) GROUP BY tgname"
                ),
                {"names": sorted(_TRIGGER_NAMES)},
            ).all()
        )
        assert trigger_counts == {trigger: 1 for _, trigger, _, _ in TRIGGER_SPECS}

        function_names = {
            row[0]
            for row in conn.execute(
                text("SELECT proname FROM pg_proc WHERE proname = ANY(:names)"),
                {"names": [name for name, _ in TRIGGER_FUNCTION_SQL]},
            )
        }
        assert function_names == {name for name, _ in TRIGGER_FUNCTION_SQL}

        index_names = {
            row[0]
            for row in conn.execute(
                text("SELECT indexname FROM pg_indexes WHERE tablename = ANY(:tables)"),
                {"tables": list(RULE_LIFECYCLE_TABLES)},
            )
        }
        assert {
            "uq_rule_set_versions_published",
            "uq_rule_set_versions_publishing",
            "uq_rule_identities_rule_no",
            "uq_rule_compilation_runs_idempotency",
            "ix_rule_findings_open_blocking",
        } <= index_names

        constraint_names = {
            row[0]
            for row in conn.execute(
                text(
                    "SELECT con.conname FROM pg_constraint AS con "
                    "JOIN pg_class AS c ON c.oid = con.conrelid "
                    "WHERE c.relname = ANY(:tables)"
                ),
                {"tables": list(RULE_LIFECYCLE_TABLES)},
            )
        }
        assert {
            "uq_rule_findings_identity",
            "ck_rule_findings_severity",
            "ck_finding_resolutions_resolver_type",
            "ck_finding_resolutions_waiver_complete",
            "ck_rule_set_versions_published_at",
            "ck_rule_set_version_items_one_member",
            "ck_rule_group_revisions_threshold",
        } <= constraint_names


def test_migration_schema_snapshot_equals_create_all(world: World) -> None:
    """S1（纯 create_all）== S2（迁移重建），且只有 S2 带 9 个触发器。"""

    tables = [Base.metadata.tables[name] for name in RULE_LIFECYCLE_TABLES]

    with engine.connect() as conn:
        trans = conn.begin()
        try:
            # --- S2：逆依赖序 drop 这 11 张表后"只跑迁移" ---
            conn.execute(text(_DROP_PIN_FKS_SQL))
            conn.execute(text(_DROP_TABLES_SQL))
            ensure_rule_lifecycle_tables(conn)
            # 计划表不属那 12 张表（表由 create_all 建），这里补建后才能装它的触发器；
            # 投影台账同理（无触发器，但要恢复结构让最后的断言成立）；
            # E4.1 的证据计划表被上面的 drop 一并带走，这里同样按恢复清单建回。
            Base.metadata.create_all(
                bind=conn,
                tables=[
                    Base.metadata.tables[_PLAN_TABLE],
                    Base.metadata.tables[_PROJECTION_TABLE],
                    *[
                        Base.metadata.tables[name]
                        for name in _EVIDENCE_PLAN_TABLES
                    ],
                ],
            )
            install_rule_lifecycle_triggers(conn)
            install_review_version_pin_foreign_keys(conn)
            snapshot_s2 = _structure_snapshot(conn)
            triggers_s2 = _trigger_names(conn)

            # --- S1：再 drop，纯 create_all（不装触发器） ---
            conn.execute(text(_DROP_PIN_FKS_SQL))
            conn.execute(text(_DROP_TABLES_SQL))
            Base.metadata.create_all(
                bind=conn,
                tables=[
                    *tables,
                    Base.metadata.tables[_PLAN_TABLE],
                    Base.metadata.tables[_PROJECTION_TABLE],
                    *[
                        Base.metadata.tables[name]
                        for name in _EVIDENCE_PLAN_TABLES
                    ],
                ],
            )
            install_review_version_pin_foreign_keys(conn)
            snapshot_s1 = _structure_snapshot(conn)
            triggers_s1 = _trigger_names(conn)

            assert len(snapshot_s1["columns"]) > 100
            assert len(snapshot_s1["constraints"]) > 50
            assert snapshot_s1 == snapshot_s2
            assert triggers_s1 == set()
            assert triggers_s2 == _TRIGGER_NAMES
        finally:
            trans.rollback()

    # 回滚后结构原样恢复（本用例没有副作用）
    with engine.connect() as conn:
        assert _trigger_names(conn) == _TRIGGER_NAMES
        assert len(_structure_snapshot(conn)["columns"]) > 100


def test_migration_rerun_does_not_duplicate_triggers(world: World) -> None:
    apply_rule_lifecycle_v2_migration(engine)
    apply_rule_lifecycle_v2_migration(engine)

    with engine.connect() as conn:
        counts = dict(
            conn.execute(
                text(
                    "SELECT tgname, count(*) FROM pg_trigger "
                    "WHERE NOT tgisinternal AND tgname = ANY(:names) GROUP BY tgname"
                ),
                {"names": sorted(_TRIGGER_NAMES)},
            ).all()
        )
        assert counts == {trigger: 1 for _, trigger, _, _ in TRIGGER_SPECS}
        for table, trigger, _, _ in TRIGGER_SPECS:
            assert rule_lifecycle_trigger_installed(conn, table, trigger)


# ============================================================================
# 触发器边界（计划用例 18–19）
# ============================================================================


def test_trigger_blocks_revision_mutation(world: World) -> None:
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="trigger-rev")
        identity = make_identity(db, rule_set)
        revision = make_revision(db, rule_set, identity)
        db.commit()
        revision_id = revision.id

    # ① ORM 守卫在岗：直接给可读错误
    with session_for(world.tenant_a) as db:
        row = db.get(RuleRevision, revision_id)
        row.content_hash = digest("orm-tamper")
        with pytest.raises(guards.ImmutableLifecycleError):
            db.flush()
        db.rollback()

    # ② 摘掉 ORM 守卫，证明 DB 触发器独立有效
    event.remove(Session, "before_flush", guards.IMMUTABILITY_HANDLER)
    try:
        assert guards.is_registered() is False

        with session_for(world.tenant_a) as db:
            row = db.get(RuleRevision, revision_id)
            row.content_hash = digest("sql-tamper")
            with pytest.raises(DBAPIError) as excinfo:
                db.commit()
            assert "rule_lifecycle_immutable" in str(excinfo.value)
            db.rollback()

        with engine.connect() as conn:
            trans = conn.begin()
            with pytest.raises(DBAPIError) as excinfo:
                conn.execute(
                    text("DELETE FROM rule_revisions WHERE id = :id"), {"id": revision_id}
                )
            assert "rule_lifecycle_immutable" in str(excinfo.value)
            trans.rollback()
    finally:
        guards.register_rule_lifecycle_guards()
    assert guards.is_registered() is True

    # 行仍在，且内容没有被篡改
    with session_for(world.tenant_a) as db:
        row = db.get(RuleRevision, revision_id)
        assert row is not None
        assert row.content_hash not in (digest("orm-tamper"), digest("sql-tamper"))


def test_trigger_version_boundary(world: World) -> None:
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="trigger-ver")
        identity = make_identity(db, rule_set)
        revision = make_revision(db, rule_set, identity)
        draft = make_version(
            db, rule_set, version_no=1, status="draft", items=[(1, revision, None, True)]
        )
        published = make_version(
            db,
            rule_set,
            version_no=2,
            status="published",
            items=[(1, revision, None, True)],
        )
        db.commit()
        draft_item_id = db.execute(
            select(RuleSetVersionItem.id).where(
                RuleSetVersionItem.rule_set_version_id == draft.id
            )
        ).scalar_one()
        published_item_id = db.execute(
            select(RuleSetVersionItem.id).where(
                RuleSetVersionItem.rule_set_version_id == published.id
            )
        ).scalar_one()
        rule_set_id = rule_set.id
        draft_id, published_id = draft.id, published.id

    # ① draft：版本与成员都可改（ORM）
    with session_for(world.tenant_a) as db:
        version_row = db.get(RuleSetVersion, draft_id)
        version_row.content_hash = digest("draft-mutable")
        item_row = db.get(RuleSetVersionItem, draft_item_id)
        item_row.ordinal = 2
        db.commit()

    # ② published：ORM 冻结（改冻结列）
    with session_for(world.tenant_a) as db:
        version_row = db.get(RuleSetVersion, published_id)
        version_row.content_hash = digest("published-tamper")
        with pytest.raises(guards.ImmutableLifecycleError):
            db.flush()
        db.rollback()

    # ③ published：成员冻结（ORM）
    with session_for(world.tenant_a) as db:
        item_row = db.get(RuleSetVersionItem, published_item_id)
        item_row.ordinal = 9
        with pytest.raises(guards.ImmutableLifecycleError):
            db.flush()
        db.rollback()

    # ④ raw SQL：draft 可改、published 冻结（DB 触发器）
    with engine.connect() as conn:
        trans = conn.begin()
        conn.execute(
            text("UPDATE rule_set_versions SET content_hash = :hash WHERE id = :id"),
            {"hash": digest("draft-sql-ok"), "id": draft_id},
        )
        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("UPDATE rule_set_versions SET content_hash = :hash WHERE id = :id"),
                {"hash": digest("published-sql-bad"), "id": published_id},
            )
        assert "rule_lifecycle_immutable" in str(excinfo.value)
        trans.rollback()

    # ⑤ raw SQL：published 不允许回退状态，也不允许 DELETE
    with engine.connect() as conn:
        trans = conn.begin()
        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("UPDATE rule_set_versions SET status = 'draft' WHERE id = :id"),
                {"id": published_id},
            )
        assert "rule_lifecycle_immutable" in str(excinfo.value)
        trans.rollback()

    with engine.connect() as conn:
        trans = conn.begin()
        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("DELETE FROM rule_set_versions WHERE id = :id"), {"id": published_id}
            )
        assert "rule_lifecycle_immutable" in str(excinfo.value)
        trans.rollback()

    # ⑥ raw SQL：published 版本上的成员不可改、不可删
    with engine.connect() as conn:
        trans = conn.begin()
        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("UPDATE rule_set_version_items SET ordinal = 9 WHERE id = :id"),
                {"id": published_item_id},
            )
        assert "rule_lifecycle_immutable" in str(excinfo.value)
        trans.rollback()

    with engine.connect() as conn:
        trans = conn.begin()
        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("DELETE FROM rule_set_version_items WHERE id = :id"),
                {"id": published_item_id},
            )
        assert "rule_lifecycle_immutable" in str(excinfo.value)
        trans.rollback()

    # ⑦ 唯一的放行路径：status → superseded（DB 层也能成功）
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE rule_set_versions "
                "SET status = 'superseded', superseded_at = now(), updated_at = now() "
                "WHERE id = :id"
            ),
            {"id": published_id},
        )
    with engine.connect() as conn:
        assert conn.execute(
            text("SELECT status FROM rule_set_versions WHERE id = :id"),
            {"id": published_id},
        ).scalar_one() == "superseded"

    # ⑧ superseded 之后依旧冻结
    with engine.connect() as conn:
        trans = conn.begin()
        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("UPDATE rule_set_versions SET label = 'late' WHERE id = :id"),
                {"id": published_id},
            )
        assert "rule_lifecycle_immutable" in str(excinfo.value)
        trans.rollback()

    # ⑨ 部分唯一：同一规则集不能有第二个 published / publishing
    with session_for(world.tenant_a) as db:
        rule_set_row = db.get(RuleSet, rule_set_id)
        make_version(db, rule_set_row, version_no=3, status="published")
        db.commit()
        _rejected(db, lambda: make_version(db, rule_set_row, version_no=4, status="published"))

    with session_for(world.tenant_a) as db:
        rule_set_row = db.get(RuleSet, rule_set_id)
        make_version(db, rule_set_row, version_no=5, status="publishing", published_at=None)
        db.commit()
        _rejected(
            db,
            lambda: make_version(
                db, rule_set_row, version_no=6, status="publishing", published_at=None
            ),
        )

    # ⑩ draft 版本可删（级联带走成员）
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM rule_set_versions WHERE id = :id"), {"id": draft_id})
        assert conn.execute(
            text("SELECT count(*) FROM rule_set_versions WHERE id = :id"), {"id": draft_id}
        ).scalar_one() == 0
        assert conn.execute(
            text("SELECT count(*) FROM rule_set_version_items WHERE id = :id"),
            {"id": draft_item_id},
        ).scalar_one() == 0


def test_publish_requires_supersede_then_publish_two_step(world: World) -> None:
    """D4 发布契约：部分唯一索引不可 DEFERRABLE，必须"先 supersede + flush、再 publish"。

    单次 flush 写两行的成败取决于 SQLAlchemy 的 UPDATE 顺序（按主键升序），这里刻意
    让新版本 PK 小于旧版本以**确定性地**钉住失败模式；同时证明两步法在该顺序下依然成功。
    """

    # 最高位置 1 的旧版本 vs 高 8 位全 0 的新版本：保证 new_id < old_id
    old_id = uuid.UUID(int=(1 << 127) | (uuid.uuid4().int & ((1 << 126) - 1)))
    new_id = uuid.UUID(int=uuid.uuid4().int & ((1 << 120) - 1))
    assert new_id < old_id  # 新版本先被 UPDATE：单次 flush 必撞唯一索引

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="publish-2step")
        make_version(db, rule_set, version_no=1, status="published", id=old_id)
        make_version(db, rule_set, version_no=2, status="draft", id=new_id)
        db.commit()
        rule_set_id = rule_set.id

    # ① 单次 flush：失败模式（E1.2 第一个发布实现最容易踩的坑）
    with session_for(world.tenant_a) as db:
        old_row = db.get(RuleSetVersion, old_id)
        new_row = db.get(RuleSetVersion, new_id)
        old_row.status = "superseded"
        old_row.superseded_at = utcnow()
        new_row.status = "published"
        new_row.published_at = utcnow()
        with pytest.raises(IntegrityError) as excinfo:
            db.commit()
        assert "uq_rule_set_versions_published" in str(excinfo.value)
        db.rollback()

    # ② 两步法：①先 supersede 旧版本并 flush ②再置新版本 published
    with session_for(world.tenant_a) as db:
        old_row = db.get(RuleSetVersion, old_id)
        old_row.status = "superseded"
        old_row.superseded_at = utcnow()
        db.flush()  # ① 腾位

        new_row = db.get(RuleSetVersion, new_id)
        new_row.status = "published"
        new_row.published_at = utcnow()
        db.commit()  # ② 上位

    with engine.connect() as conn:
        statuses = dict(
            conn.execute(
                text(
                    "SELECT id::text, status FROM rule_set_versions "
                    "WHERE rule_set_id = :rule_set_id"
                ),
                {"rule_set_id": rule_set_id},
            ).all()
        )
    assert statuses[str(old_id)] == "superseded"
    assert statuses[str(new_id)] == "published"


def test_publishing_version_is_mutable_but_not_deletable(world: World) -> None:
    """``publishing``：ORM/DB 都允许全列修改，但删除必须拒绝（发布中不可丢行）。"""

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="publishing")
        identity = make_identity(db, rule_set)
        revision = make_revision(db, rule_set, identity)
        other_revision = make_revision(db, rule_set, identity, revision_no=2)
        version = make_version(db, rule_set, version_no=1, status="publishing")
        db.commit()
        version_id, rule_set_id = version.id, rule_set.id

    # ① ORM：全列可改
    with session_for(world.tenant_a) as db:
        row = db.get(RuleSetVersion, version_id)
        row.label = "in flight"
        row.stats = {"source_blocks": 3}
        row.content_hash = digest("publishing-mutable")
        db.commit()

    # ② ORM：删除被拒
    with session_for(world.tenant_a) as db:
        row = db.get(RuleSetVersion, version_id)
        db.delete(row)
        with pytest.raises(guards.ImmutableLifecycleError):
            db.flush()
        db.rollback()

    # ③ raw SQL：删除被拒（触发器）
    with engine.connect() as conn:
        trans = conn.begin()
        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("DELETE FROM rule_set_versions WHERE id = :id"), {"id": version_id}
            )
        assert "rule_lifecycle_immutable" in str(excinfo.value)
        trans.rollback()

    # ④ publishing 仍可追加成员（INSERT 守卫放行 draft/publishing）
    with session_for(world.tenant_a) as db:
        row = db.get(RuleSetVersion, version_id)
        make_version_item(db, rule_set, row, ordinal=1, rule_revision=revision)
        make_version_item(db, rule_set, row, ordinal=2, rule_revision=other_revision)
        db.commit()

    # ⑤ 收尾：publishing → published 是合法一步
    with session_for(world.tenant_a) as db:
        row = db.get(RuleSetVersion, version_id)
        row.status = "published"
        row.published_at = utcnow()
        db.commit()
        assert row.status == "published"


def test_insert_guards_require_draft_and_open_parent(world: World) -> None:
    """INSERT 守卫：版本只能以 draft 建；已发布版本不能被"补插成员"。"""

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="insert-guard")
        identity = make_identity(db, rule_set)
        revision = make_revision(db, rule_set, identity)
        db.commit()
        rule_set_id = rule_set.id
        revision_id = revision.id

    # ① ORM：直插 published 版本被拒
    with session_for(world.tenant_a) as db:
        db.add(
            RuleSetVersion(
                tenant_id=world.tenant_a,
                rule_set_id=rule_set_id,
                version_no=1,
                content_hash=digest("direct-published"),
                status="published",
                published_at=utcnow(),
            )
        )
        with pytest.raises(DBAPIError) as excinfo:
            db.commit()
        assert "rule_lifecycle_immutable" in str(excinfo.value)
        db.rollback()

    # ② raw SQL：publishing / failed / superseded 全部被拒（只有 draft 放行）
    for version_no, status in ((1, "publishing"), (2, "failed"), (3, "superseded")):
        with engine.connect() as conn:
            trans = conn.begin()
            with pytest.raises(DBAPIError) as excinfo:
                conn.execute(
                    text(
                        "INSERT INTO rule_set_versions "
                        "(id, tenant_id, rule_set_id, version_no, content_hash, status, "
                        " published_at) "
                        "VALUES (CAST(:id AS uuid), CAST(:tenant_id AS uuid), "
                        " CAST(:rule_set_id AS uuid), :version_no, :content_hash, :status, "
                        " now())"
                    ),
                    {
                        "id": uuid.uuid4(),
                        "tenant_id": world.tenant_a,
                        "rule_set_id": rule_set_id,
                        "version_no": version_no,
                        "content_hash": digest("direct", status),
                        "status": status,
                    },
                )
            assert "rule_lifecycle_immutable" in str(excinfo.value)
            trans.rollback()

    # ③ 合法路径：draft 直插放行
    with session_for(world.tenant_a) as db:
        draft = make_version(db, rule_set, version_no=10, status="draft")
        make_version_item(db, rule_set, draft, ordinal=1, rule_revision=revision)
        db.commit()
        draft_id = draft.id

    # ④ 已发布版本补插成员：ORM 与 raw SQL 都被拒
    with session_for(world.tenant_a) as db:
        row = db.get(RuleSetVersion, draft_id)
        row.status = "published"
        row.published_at = utcnow()
        db.commit()

    with session_for(world.tenant_a) as db:
        row = db.get(RuleSetVersion, draft_id)
        with pytest.raises(DBAPIError) as excinfo:
            make_version_item(db, rule_set, row, ordinal=2, rule_revision=revision)
        assert "rule_lifecycle_immutable" in str(excinfo.value)
        db.rollback()

    with engine.connect() as conn:
        trans = conn.begin()
        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text(
                    "INSERT INTO rule_set_version_items "
                    "(id, tenant_id, rule_set_id, rule_set_version_id, rule_revision_id, "
                    " ordinal) "
                    "VALUES (CAST(:id AS uuid), CAST(:tenant_id AS uuid), "
                    " CAST(:rule_set_id AS uuid), CAST(:version_id AS uuid), "
                    " CAST(:revision_id AS uuid), 2)"
                ),
                {
                    "id": uuid.uuid4(),
                    "tenant_id": world.tenant_a,
                    "rule_set_id": rule_set_id,
                    "version_id": draft_id,
                    "revision_id": revision_id,
                },
            )
        assert "rule_lifecycle_immutable" in str(excinfo.value)
        trans.rollback()

    # ⑤ 维护上下文：存量回填允许直插 published（E1.4 通道；用独立规则集避免
    #    与 ④ 已发布的版本撞"每规则集唯一 published"）
    with session_for(world.tenant_a) as db:
        legacy_rule_set = new_rule_set(db, world.tenant_a, prefix="legacy-backfill")
        db.commit()
        legacy_rule_set_id = legacy_rule_set.id

    with engine.begin() as conn:
        with rule_lifecycle_maintenance(conn):
            conn.execute(
                text(
                    "INSERT INTO rule_set_versions "
                    "(id, tenant_id, rule_set_id, version_no, content_hash, status, "
                    " published_at, label) "
                    "VALUES (CAST(:id AS uuid), CAST(:tenant_id AS uuid), "
                    " CAST(:rule_set_id AS uuid), 99, :content_hash, 'published', now(), "
                    " 'legacy_v0')"
                ),
                {
                    "id": uuid.uuid4(),
                    "tenant_id": world.tenant_a,
                    "rule_set_id": legacy_rule_set_id,
                    "content_hash": digest("legacy-backfill"),
                },
            )
        assert conn.execute(
            text(
                "SELECT count(*) FROM rule_set_versions "
                "WHERE rule_set_id = :rule_set_id AND label = 'legacy_v0'"
            ),
            {"rule_set_id": legacy_rule_set_id},
        ).scalar_one() == 1


def test_expired_version_status_falls_back_to_database(world: World) -> None:
    """``expire`` 后直接改状态（history 无旧值）时，守卫必须回读数据库判据。"""

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="expired")
        version = make_version(db, rule_set, version_no=1, status="published")
        db.commit()
        version_id = version.id

    # ① expire 后不读取就改状态：守卫回读数据库（published）→ 拒绝
    with session_for(world.tenant_a) as db:
        row = db.get(RuleSetVersion, version_id)
        db.expire(row)
        row.status = "draft"  # 未先访问属性，history.deleted 为空
        with pytest.raises(guards.ImmutableLifecycleError):
            db.flush()
        db.rollback()

    # ② expire 后先触发一次加载，再走合法 supersede：放行
    with session_for(world.tenant_a) as db:
        row = db.get(RuleSetVersion, version_id)
        db.expire(row)
        assert row.status == "published"
        row.status = "superseded"
        row.superseded_at = utcnow()
        db.commit()

    with engine.connect() as conn:
        assert conn.execute(
            text("SELECT status FROM rule_set_versions WHERE id = :id"),
            {"id": version_id},
        ).scalar_one() == "superseded"


# ============================================================================
# 维护逃生口（计划用例 20）
# ============================================================================


def test_maintenance_escape_hatch_is_transaction_scoped(world: World) -> None:
    with session_for(world.tenant_a) as db:
        rule_set_x = new_rule_set(db, world.tenant_a, prefix="maint-x")
        identity_x = make_identity(db, rule_set_x)
        revision_x = make_revision(db, rule_set_x, identity_x)
        version_x = make_version(
            db,
            rule_set_x,
            version_no=1,
            status="published",
            items=[(1, revision_x, None, True)],
        )

        rule_set_y = new_rule_set(db, world.tenant_a, prefix="maint-y")
        identity_y = make_identity(db, rule_set_y)
        revision_y = make_revision(db, rule_set_y, identity_y)
        version_y = make_version(db, rule_set_y, version_no=1, status="published")
        db.commit()
        version_x_id, version_y_id = version_x.id, version_y.id
        revision_x_id, revision_y_id = revision_x.id, revision_y.id

    # ① 维护上下文内：已发布版本可删；上下文退出即复位
    with engine.begin() as conn:
        with rule_lifecycle_maintenance(conn):
            assert conn.execute(
                text(f"SELECT current_setting('{MAINTENANCE_SETTING}', true)")
            ).scalar_one() == "on"
            conn.execute(
                text("DELETE FROM rule_set_versions WHERE id = :id"), {"id": version_y_id}
            )
        assert conn.execute(
            text(f"SELECT current_setting('{MAINTENANCE_SETTING}', true)")
        ).scalar_one() in (None, "off")

    # ② 事务结束后：设置不残留（SET LOCAL 是事务级）；没有上下文时删除仍被拒
    #    注：自定义 GUC 一旦被引用过，回读可能得到占位空串而不是 NULL，
    #    安全不变量是"绝不等于 'on'"（触发器判断的正是 = 'on'）。
    with engine.connect() as conn:
        trans = conn.begin()
        assert conn.execute(
            text(f"SELECT current_setting('{MAINTENANCE_SETTING}', true)")
        ).scalar_one() != "on"
        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("DELETE FROM rule_set_versions WHERE id = :id"), {"id": version_x_id}
            )
        assert "rule_lifecycle_immutable" in str(excinfo.value)
        trans.rollback()

    # ③ 维护上下文**不**放行"修改不可变规则修订"
    with engine.connect() as conn:
        trans = conn.begin()
        with rule_lifecycle_maintenance(conn):
            with pytest.raises(DBAPIError) as excinfo:
                conn.execute(
                    text("UPDATE rule_revisions SET content_hash = :hash WHERE id = :id"),
                    {"hash": digest("maint-tamper"), "id": revision_x_id},
                )
            assert "rule_lifecycle_immutable" in str(excinfo.value)
        trans.rollback()

    # ④ ORM 维护上下文：同样能删已发布版本（并同步 DB 侧 GUC）
    with session_for(world.tenant_a) as db:
        version_row = db.get(RuleSetVersion, version_x_id)
        db.delete(version_row)
        with pytest.raises(guards.ImmutableLifecycleError):
            db.flush()
        db.rollback()

    with session_for(world.tenant_a) as db:
        with guards.rule_lifecycle_maintenance(db):
            version_row = db.get(RuleSetVersion, version_x_id)
            db.delete(version_row)
            db.commit()

    with engine.connect() as conn:
        assert conn.execute(
            text("SELECT count(*) FROM rule_set_versions WHERE id = :id"),
            {"id": version_x_id},
        ).scalar_one() == 0

    # ⑤ 未受维护上下文影响的普通行仍在（级联只带走该版本）
    with engine.connect() as conn:
        assert conn.execute(
            text(
                "SELECT count(*) FROM rule_revisions "
                "WHERE id = CAST(:x AS uuid) OR id = CAST(:y AS uuid)"
            ),
            {"x": revision_x_id, "y": revision_y_id},
        ).scalar_one() == 2


# ============================================================================
# 约束强制（计划用例 21）
# ============================================================================


def test_partial_unique_and_check_constraints_enforced(world: World) -> None:
    # ① 原始材料：同规则集 + 同抽取器版本的内容哈希唯一
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="ck-artifact")
        content_hash = digest("artifact-unique")
        make_artifact(db, rule_set, content_hash=content_hash)
        db.commit()
        _rejected(db, lambda: make_artifact(db, rule_set, content_hash=content_hash))

    # ② 编译运行：idempotency_key 部分唯一（NULL 可重复）
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="ck-run")
        artifact = make_artifact(db, rule_set)
        make_run(db, rule_set, artifact, idempotency_key="same-key")
        db.commit()
        make_run(db, rule_set, artifact, idempotency_key=None)
        make_run(db, rule_set, artifact, idempotency_key=None)
        db.commit()  # 两个 NULL 合法
        _rejected(db, lambda: make_run(db, rule_set, artifact, idempotency_key="same-key"))

    # ③ 候选：(run_id, candidate_no) 唯一 + candidate_no >= 1
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="ck-cand")
        run = make_run(db, rule_set)
        make_candidate(db, rule_set, run, candidate_no=1)
        db.commit()
        _rejected(db, lambda: make_candidate(db, rule_set, run, candidate_no=1))
        _rejected(db, lambda: make_candidate(db, rule_set, run, candidate_no=0))

    # ④ Finding：(tenant, rule_set, fingerprint) 唯一 + severity 词表
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="ck-finding")
        run = make_run(db, rule_set)
        fingerprint = digest("finding-unique")
        make_finding(db, rule_set, run, fingerprint=fingerprint, severity="warning")
        db.commit()
        _rejected(db, lambda: make_finding(db, rule_set, run, fingerprint=fingerprint))
        _rejected(
            db,
            lambda: make_finding(
                db,
                rule_set,
                run,
                fingerprint=digest("finding-severity"),
                severity="critical",
            ),
        )

    # ⑤ Resolution：resolver_type 词表 + waive 必须具备适用范围/理由/操作者
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="ck-resolution")
        run = make_run(db, rule_set)
        finding = make_finding(db, rule_set, run, fingerprint=digest("resolution-finding"))
        db.commit()
        _rejected(
            db,
            lambda: make_resolution(db, rule_set, finding, resolver_type="robot"),
        )
        _rejected(
            db,
            lambda: make_resolution(db, rule_set, finding, action="waive", resolver_type="human"),
        )
        # 完整豁免（适用范围 + 理由 + 操作者）可以落库
        make_resolution(
            db,
            rule_set,
            finding,
            action="waive",
            resolver_type="human",
            resolver_id="user-1",
            applicability={"rule_set_id": str(rule_set.id)},
            rationale={"summary": "LLM 判不了的场景，人工豁免"},
        )
        db.commit()

    # ⑥ 规则身份：rule_key 唯一 + rule_no 部分唯一（NULL 可重复）
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="ck-identity")
        make_identity(db, rule_set, rule_key="rule.dup", rule_no=None)
        make_identity(db, rule_set, rule_key="rule.null-1", rule_no=None)
        db.commit()  # 两个 NULL rule_no 合法
        _rejected(db, lambda: make_identity(db, rule_set, rule_key="rule.dup", rule_no=1))
        make_identity(db, rule_set, rule_key="rule.no-1", rule_no=1)
        db.commit()
        _rejected(db, lambda: make_identity(db, rule_set, rule_key="rule.no-2", rule_no=1))

    # ⑦ 修订：(identity, revision_no) 唯一 + revision_no >= 1
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="ck-revision")
        identity = make_identity(db, rule_set)
        make_revision(db, rule_set, identity, revision_no=1)
        db.commit()
        _rejected(db, lambda: make_revision(db, rule_set, identity, revision_no=1))
        _rejected(db, lambda: make_revision(db, rule_set, identity, revision_no=0))

    # ⑧ 规则组：key+revision 唯一 + logic 词表 + threshold 与 logic 一致
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="ck-group")
        make_group_revision(db, rule_set, group_key="group.dup", revision_no=1, logic="all")
        db.commit()
        _rejected(
            db,
            lambda: make_group_revision(
                db, rule_set, group_key="group.dup", revision_no=1, logic="all"
            ),
        )
        _rejected(
            db,
            lambda: make_group_revision(
                db, rule_set, group_key="group.bad-logic", logic="xor"
            ),
        )
        _rejected(
            db,
            lambda: make_group_revision(
                db, rule_set, group_key="group.bad-threshold", logic="at_least"
            ),
        )
        _rejected(
            db,
            lambda: make_group_revision(
                db, rule_set, group_key="group.bad-threshold-2", logic="all", threshold=2
            ),
        )

    # ⑨ 组成员：ordinal / 成员唯一 + ordinal >= 1
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="ck-group-item")
        group = make_group_revision(db, rule_set, logic="all")
        identity = make_identity(db, rule_set)
        revision = make_revision(db, rule_set, identity)
        make_group_item(db, rule_set, group, revision, ordinal=1)
        db.commit()
        _rejected(db, lambda: make_group_item(db, rule_set, group, revision, ordinal=2))
        other = make_revision(db, rule_set, identity, revision_no=2)
        _rejected(db, lambda: make_group_item(db, rule_set, group, other, ordinal=1))
        _rejected(db, lambda: make_group_item(db, rule_set, group, other, ordinal=0))

    # ⑩ 发布版本：version_no 唯一 / >= 1 / published_at 与状态一致
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="ck-version")
        make_version(db, rule_set, version_no=1, status="draft")
        db.commit()
        _rejected(db, lambda: make_version(db, rule_set, version_no=1, status="draft"))
        _rejected(db, lambda: make_version(db, rule_set, version_no=0, status="draft"))
        # published_at 非空的 CHECK：走合法迁移 draft → published（不带 published_at）
        def _publish_without_timestamp():
            version = make_version(db, rule_set, version_no=2, status="draft")
            version.status = "published"
            db.flush()

        _rejected(db, _publish_without_timestamp)

    # ⑪ 版本成员：ordinal / 成员唯一 + 恰好一个成员引用
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="ck-version-item")
        identity = make_identity(db, rule_set)
        revision = make_revision(db, rule_set, identity)
        group = make_group_revision(db, rule_set, logic="all")
        version = make_version(db, rule_set, version_no=1, status="draft")
        make_version_item(db, rule_set, version, ordinal=1, rule_revision=revision)
        db.commit()
        _rejected(
            db,
            lambda: make_version_item(db, rule_set, version, ordinal=2, rule_revision=revision),
        )
        _rejected(
            db, lambda: make_version_item(db, rule_set, version, ordinal=2, rule_revision=None)
        )
        _rejected(
            db,
            lambda: make_version_item(
                db,
                rule_set,
                version,
                ordinal=2,
                rule_revision=revision,
                group_revision=group,
            ),
        )
        other_revision = make_revision(db, rule_set, identity, revision_no=2)
        make_version_item(db, rule_set, version, ordinal=2, rule_revision=other_revision)
        db.commit()
        # 组引用与规则引用可以并存，但同一版本内不能重复
        make_version_item(db, rule_set, version, ordinal=3, group_revision=group)
        db.commit()
        _rejected(
            db,
            lambda: make_version_item(
                db, rule_set, version, ordinal=4, group_revision=group
            ),
        )
        _rejected(
            db,
            lambda: make_version_item(
                db, rule_set, version, ordinal=4, rule_revision=other_revision
            ),
        )


# ============================================================================
# E2.3：第 12 张表 rule_compilation_stages 的迁移冒烟
# ============================================================================


def test_migration_installs_stage_trigger_and_partial_indexes(world: World) -> None:
    """TRIGGER_SPECS 7 → 8 → 9；阶段表与执行计划表共用同一个不可变触发器函数。"""

    assert len(RULE_LIFECYCLE_TABLES) == 12
    assert len(TRIGGER_SPECS) == 9
    assert (
        "rule_execution_plans",
        "trg_rule_execution_plans_immutable",
        "rule_lifecycle_immutable_guard",
        "UPDATE OR DELETE",
    ) in TRIGGER_SPECS
    assert (
        "rule_compilation_stages",
        "trg_rule_compilation_stages_immutable",
        "rule_lifecycle_immutable_guard",
        "UPDATE OR DELETE",
    ) in TRIGGER_SPECS

    with engine.connect() as conn:
        for table, trigger, _, _ in TRIGGER_SPECS:
            assert rule_lifecycle_trigger_installed(conn, table, trigger), trigger
        index_names = {
            row[0]
            for row in conn.execute(
                text(
                    "SELECT indexname FROM pg_indexes WHERE tablename = :table"
                ),
                {"table": "rule_compilation_stages"},
            )
        }
        assert {
            "uq_rule_compilation_stages_batch",
            "uq_rule_compilation_stages_candidate",
            "ix_rule_compilation_stages_run_id",
            "ix_rule_compilation_stages_stage",
            "ix_rule_compilation_stages_reason_code",
        } <= index_names


def test_trigger_blocks_stage_row_mutation(world: World) -> None:
    """摘掉 ORM 守卫后，raw SQL 的 UPDATE / DELETE 仍被 DB 触发器拦下。"""

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="stage-trigger")
        run = make_run(db, rule_set)
        stage = make_stage(db, rule_set, run, stage="validator", status="ok")
        db.commit()
        stage_id = stage.id

    event.remove(Session, "before_flush", guards.IMMUTABILITY_HANDLER)
    try:
        with engine.connect() as conn:
            trans = conn.begin()
            with pytest.raises(DBAPIError) as excinfo:
                conn.execute(
                    text(
                        "UPDATE rule_compilation_stages SET status = 'failed' WHERE id = :id"
                    ),
                    {"id": stage_id},
                )
            assert "rule_lifecycle_immutable" in str(excinfo.value)
            trans.rollback()

        with engine.connect() as conn:
            trans = conn.begin()
            with pytest.raises(DBAPIError) as excinfo:
                conn.execute(
                    text("DELETE FROM rule_compilation_stages WHERE id = :id"),
                    {"id": stage_id},
                )
            assert "rule_lifecycle_immutable" in str(excinfo.value)
            trans.rollback()
    finally:
        guards.register_rule_lifecycle_guards()
    assert guards.is_registered() is True

    with session_for(world.tenant_a) as db:
        assert db.get(RuleCompilationStage, stage_id) is not None
