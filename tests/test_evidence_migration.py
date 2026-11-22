# -*- coding: utf-8 -*-
"""Task E4.1 / C2：证据层迁移 ``evidence_v2`` 的用例（计划 §5 的迁移清单）。

1. 迁移幂等（连跑两次结构不变、触发器不重复）；
2. ``create_all``（S1）与迁移重建（S2）**结构等价**，且只有 S2 带 5 个触发器；
3. ``documents.evidence_projection`` 加列幂等 + 存量行默认 ``{}``；
4. **迁移不动既有 documents**（逐行逐列前后不变）；
5. **迁移不回填任何证据行**（10 张表计数恒 0 —— E4.1 零回填，回填归 E4.4）；
6. DB 触发器**独立**生效（**摘掉 ORM 监听器**后 raw SQL UPDATE ⇒ SQLSTATE 55000）；
7. DELETE 的两种放行：证据维护 GUC / 归属文档已删（级联清理）；
8. 装后自检失败即启动失败；
9. E1.1 的三个不变量（``TRIGGER_SPECS``=9 / 函数 3 个 / ``APPEND_ONLY_TABLES`` 集合）
   一动不动；``init_db`` 注册顺序正确；``evidence_v2`` 不 import ``settings_service``。

运行：``backend/.venv/bin/python -m pytest tests/test_evidence_migration.py -q``
"""

from __future__ import annotations

import sys
from contextlib import contextmanager
from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 必须先于任何 app.* 导入：evidence_world 在任何 app.* 之前绑定测试库（安全闸门）。
from evidence_world import (  # noqa: E402
    World,
    make_document,
    make_full_evidence_graph,
    session_for,
    world,  # noqa: F401  (module 级夹具由 pytest 发现)
)

import pytest  # noqa: E402
from sqlalchemy import event, text  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.database import Base, engine, init_db  # noqa: E402
from app.migrations import evidence_v2 as mig  # noqa: E402
from app.migrations.rule_lifecycle_v2 import (  # noqa: E402
    TRIGGER_FUNCTION_SQL as LC_FUNCTION_SQL,
    TRIGGER_SPECS as LC_TRIGGER_SPECS,
    apply_rule_lifecycle_v2_migration,
    rule_lifecycle_trigger_installed,
)
from app.models import evidence as ev  # noqa: E402
from app.models.rule_lifecycle import APPEND_ONLY_TABLES, IMMUTABLE_TABLES  # noqa: E402

#: 逆依赖序 drop 10 张证据表（同一语句，顺序只为可读性）。
_DROP_EVIDENCE_SQL = "DROP TABLE IF EXISTS " + ", ".join(
    (
        "table_cells",
        "evidence_spans",
        "table_regions",
        "fact_candidates",
        "canonical_facts",
        "extraction_needs",
        "extraction_plans",
        "document_pages",
        "ocr_runs",
        "document_revisions",
    )
)


def _evidence_structure_snapshot(conn) -> dict[str, list[tuple]]:
    """10 张证据表的列 / 约束 / 索引快照（触发器单独断言）。"""

    params = {"tables": list(ev.EVIDENCE_TABLES)}
    columns = [
        tuple(row)
        for row in conn.execute(
            text(
                "SELECT table_name, column_name, data_type, is_nullable, column_default "
                "FROM information_schema.columns WHERE table_name = ANY(:tables) "
                "ORDER BY table_name, column_name"
            ),
            params,
        )
    ]
    constraints = [
        tuple(row)
        for row in conn.execute(
            text(
                "SELECT c.relname, con.conname, con.contype, con.condeferrable, "
                "con.condeferred, pg_get_constraintdef(con.oid) "
                "FROM pg_constraint AS con JOIN pg_class AS c ON c.oid = con.conrelid "
                "WHERE c.relname = ANY(:tables) ORDER BY 1, 2"
            ),
            params,
        )
    ]
    indexes = [
        tuple(row)
        for row in conn.execute(
            text(
                "SELECT tablename, indexname, indexdef FROM pg_indexes "
                "WHERE tablename = ANY(:tables) ORDER BY 1, 2"
            ),
            params,
        )
    ]
    return {"columns": columns, "constraints": constraints, "indexes": indexes}


def _evidence_trigger_names(conn) -> set[str]:
    return {
        row[0]
        for row in conn.execute(
            text(
                "SELECT t.tgname FROM pg_trigger AS t "
                "JOIN pg_class AS c ON c.oid = t.tgrelid "
                "WHERE NOT t.tgisinternal AND c.relname = ANY(:tables)"
            ),
            {"tables": list(ev.EVIDENCE_TABLES)},
        )
    }


def _documents_rows() -> list[tuple]:
    """``documents`` 全表逐行快照（列顺序固定 ⇒ 可直接比较）。"""

    with engine.connect() as conn:
        return [
            tuple(row)
            for row in conn.execute(
                text(
                    "SELECT id, tenant_id, contract_id, file_name, file_path, file_type, "
                    "doc_type, is_required, ocr_status, extracted_fields, ocr_confidence, "
                    "has_stamp, ocr_text, ocr_layout, evidence_projection, extracted_at, "
                    "created_at FROM documents ORDER BY id"
                )
            )
        ]


def _raw_error(sql: str, params: dict | None = None) -> DBAPIError:
    """执行 raw SQL 并期望 DB 报错（显式回滚，避免把失败事务留给下一个用例）。"""

    with engine.connect() as conn:
        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(text(sql), params or {})
        conn.rollback()
    return excinfo.value


def _evidence_row_counts() -> dict[str, int]:
    with engine.connect() as conn:
        return {
            table: conn.execute(text(f"SELECT count(*) FROM {table}")).scalar()
            for table in ev.EVIDENCE_TABLES
        }


@contextmanager
def _without_orm_guard():
    """临时摘掉 ORM 监听器（验 DB 触发器独立生效）。"""

    event.remove(Session, "before_flush", ev.EVIDENCE_IMMUTABILITY_HANDLER)
    try:
        yield
    finally:
        ev.register_evidence_guards()


# ============================================================================
# ①② 幂等 / 结构等价 / 触发器
# ============================================================================


def test_init_db_twice_schema_contract(world: World) -> None:
    init_db()
    init_db()

    with engine.connect() as conn:
        for table in ev.EVIDENCE_TABLES:
            model = {m.__tablename__: m for m in ev.EVIDENCE_MODELS}[table]
            actual = {
                row[0]
                for row in conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = :table"
                    ),
                    {"table": table},
                )
            }
            assert actual == {c.name for c in model.__table__.columns}, table
        counts = dict(
            conn.execute(
                text(
                    "SELECT tgname, count(*) FROM pg_trigger "
                    "WHERE NOT tgisinternal AND tgname = ANY(:names) GROUP BY tgname"
                ),
                {"names": [trigger for _t, trigger, _e in mig.TRIGGER_SPECS]},
            ).all()
        )
        assert counts == {trigger: 1 for _t, trigger, _e in mig.TRIGGER_SPECS}
        assert conn.execute(
            text("SELECT count(*) FROM pg_proc WHERE proname = :name"),
            {"name": mig.IMMUTABLE_GUARD_FUNCTION},
        ).scalar() == 1
        # documents 的标记列存在且默认 {}
        default = conn.execute(
            text(
                "SELECT column_default FROM information_schema.columns "
                "WHERE table_name = 'documents' AND column_name = :name"
            ),
            {"name": ev.EVIDENCE_PROJECTION_COLUMN},
        ).scalar()
        assert "{}" in str(default)
        assert conn.execute(
            text("SELECT count(*) FROM documents WHERE evidence_projection IS NULL")
        ).scalar() == 0


def test_migration_schema_snapshot_equals_create_all(world: World) -> None:
    """S1（纯 create_all）== S2（迁移重建）；只有 S2 带 5 个触发器（同一可回滚事务）。"""

    tables = [Base.metadata.tables[name] for name in ev.EVIDENCE_TABLES]

    with engine.connect() as conn:
        trans = conn.begin()
        try:
            # --- S2：drop 10 张表后"只跑迁移" ---
            conn.execute(text(_DROP_EVIDENCE_SQL))
            mig.install_evidence_document_columns(conn)
            mig.ensure_evidence_tables(conn)
            mig.install_evidence_triggers(conn)
            snapshot_s2 = _evidence_structure_snapshot(conn)
            triggers_s2 = _evidence_trigger_names(conn)

            # --- S1：再 drop，纯 create_all（不装触发器） ---
            conn.execute(text(_DROP_EVIDENCE_SQL))
            Base.metadata.create_all(bind=conn, tables=tables)
            snapshot_s1 = _evidence_structure_snapshot(conn)
            triggers_s1 = _evidence_trigger_names(conn)

            assert len(snapshot_s1["columns"]) > 100
            assert len(snapshot_s1["constraints"]) > 50
            assert snapshot_s1 == snapshot_s2
            # Task E4.2 追加：页内容列冻结触发器（``TRIGGER_SPECS`` 仍 5，见下）
            declared = {
                trigger for _t, trigger, _e in mig.ALL_TRIGGER_SPECS
            }
            assert triggers_s1 == set()
            assert triggers_s2 == declared
            assert declared == {t for _t, t, _e in mig.TRIGGER_SPECS} | {
                t for _t, t, _e in mig.PAGE_FREEZE_TRIGGER_SPECS
            }
        finally:
            trans.rollback()

    with engine.connect() as conn:
        assert _evidence_trigger_names(conn) == {
            trigger for _t, trigger, _e in mig.ALL_TRIGGER_SPECS
        }


def test_migration_rerun_does_not_duplicate_triggers(world: World) -> None:
    mig.apply_evidence_v2_migration(engine)
    mig.apply_evidence_v2_migration(engine)
    with engine.connect() as conn:
        for table, trigger, _events in mig.TRIGGER_SPECS:
            assert mig.evidence_trigger_installed(conn, table, trigger)
        total = conn.execute(
            text(
                "SELECT count(*) FROM pg_trigger WHERE NOT tgisinternal "
                "AND tgname = ANY(:names)"
            ),
            {"names": [trigger for _t, trigger, _e in mig.TRIGGER_SPECS]},
        ).scalar()
    assert total == len(mig.TRIGGER_SPECS)


def test_migration_selfcheck_raises_when_trigger_missing(world: World, monkeypatch) -> None:
    """装后自检失败 ⇒ ``RuntimeError``（**启动失败**，不是留一行日志）。"""

    with engine.begin() as conn:
        for table, trigger, _events in mig.TRIGGER_SPECS:
            conn.execute(text(f"DROP TRIGGER IF EXISTS {trigger} ON {table}"))
    monkeypatch.setattr(mig, "install_evidence_triggers", lambda _conn: None)
    try:
        with pytest.raises(RuntimeError) as excinfo:
            mig.apply_evidence_v2_migration(engine)
        message = str(excinfo.value)
        assert "trg_table_cells_immutable" in message and "缺触发器" in message
    finally:
        monkeypatch.undo()
        mig.apply_evidence_v2_migration(engine)  # 自愈：把 5 个触发器装回来

    with engine.connect() as conn:
        for table, trigger, _events in mig.TRIGGER_SPECS:
            assert mig.evidence_trigger_installed(conn, table, trigger)


def test_migration_never_silently_passes_with_missing_table(
    world: World, monkeypatch
) -> None:
    """表缺失时迁移同样**失败即启动失败**（不是继续跑完留个半残 schema）。"""

    monkeypatch.setattr(mig, "ensure_evidence_tables", lambda _engine: None)
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS table_cells"))
    try:
        with pytest.raises(Exception) as excinfo:
            mig.apply_evidence_v2_migration(engine)
        assert "table_cells" in str(excinfo.value)
    finally:
        monkeypatch.undo()
        mig.apply_evidence_v2_migration(engine)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT to_regclass('table_cells')")).scalar()


# ============================================================================
# ③④⑤ 加列幂等 / 不动既有 documents / 零回填
# ============================================================================


def test_migration_does_not_touch_existing_documents(world: World) -> None:
    """**逐行逐列不变**：迁移只加列，绝不改既有文档行。"""

    with session_for(world.tenant_a) as db:
        document = make_document(
            db,
            world.tenant_a,
            world.contract_a,
            extracted_fields={"价税合计": "CNY 120,000.00"},
            ocr_text="价税合计：CNY 120,000.00",
            ocr_layout={"version": 1, "pages": [{"page": 1, "lines": []}]},
            ocr_confidence=0.91,
        )
        db.commit()
        document_id = document.id

    before = _documents_rows()
    assert any(row[0] == document_id for row in before)

    mig.apply_evidence_v2_migration(engine)
    mig.apply_evidence_v2_migration(engine)
    init_db()

    assert _documents_rows() == before
    # 新列在存量行上就是 {}（不是 NULL，也不是伪造的投影结果）
    with engine.connect() as conn:
        assert conn.execute(
            text("SELECT evidence_projection FROM documents WHERE id = :id"),
            {"id": str(document_id)},
        ).scalar() == {}


def test_migration_does_not_backfill_any_evidence_row(world: World) -> None:
    """**硬断言**：E4.1 零回填 —— 旧投影数据摆在那里，迁移也**一个证据行都不造**。

    （回填需要事实语义，属 E4.4：现在做只会造出伪造坐标与伪造字段级置信度。）
    """

    with session_for(world.tenant_a) as db:
        document = make_document(
            db,
            world.tenant_a,
            world.contract_a,
            extracted_fields={"价税合计": "CNY 6,912.00", "__inferred_doc_type__": "增值税发票"},
            ocr_text="价税合计：CNY 6,912.00\n备注：共计美元 USD 1,234.50",
            ocr_layout={
                "version": 1,
                "pages": [{"page": 1, "lines": [{"text": "价税合计", "bbox": [1, 2, 3, 4]}]}],
            },
            ocr_confidence=0.88,
        )
        db.commit()
        document_id = document.id

    before = _evidence_row_counts()
    mig.apply_evidence_v2_migration(engine)
    init_db()
    assert _evidence_row_counts() == before
    # 反证：旧投影数据确实非空（否则"零回填"是空话）
    with engine.connect() as conn:
        legacy = conn.execute(
            text(
                "SELECT extracted_fields, ocr_text, ocr_layout, ocr_confidence "
                "FROM documents WHERE id = :id"
            ),
            {"id": str(document_id)},
        ).one()
    assert legacy[0] and legacy[1] and legacy[2] and legacy[3] is not None


def test_evidence_document_column_is_idempotent(world: World) -> None:
    with engine.begin() as conn:
        mig.install_evidence_document_columns(conn)
        mig.install_evidence_document_columns(conn)
        assert mig.evidence_column_installed(conn, ev.EVIDENCE_PROJECTION_COLUMN)


# ============================================================================
# ⑥⑦ DB 触发器独立生效（摘掉 ORM 监听器）
# ============================================================================


@pytest.mark.parametrize("table", ev.EVIDENCE_APPEND_ONLY_TABLES)
def test_db_trigger_rejects_update_without_orm(world: World, table: str) -> None:
    """**摘掉 ORM 监听器**后 raw SQL UPDATE ⇒ SQLSTATE ``55000``（DB 层兜底）。"""

    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        graph = make_full_evidence_graph(db, document)
        db.commit()
        row_id = graph[table]

    with _without_orm_guard():
        err = _raw_error(
            f"UPDATE {table} SET tenant_id = tenant_id WHERE id = :id",
            {"id": str(row_id)},
        )
    assert getattr(err.orig, "pgcode", None) == "55000", err.orig
    assert "evidence_immutable" in str(err.orig)


@pytest.mark.parametrize("table", ev.EVIDENCE_APPEND_ONLY_TABLES)
def test_db_trigger_rejects_delete_without_orm(world: World, table: str) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        graph = make_full_evidence_graph(db, document)
        db.commit()
        row_id = graph[table]

    with _without_orm_guard():
        err = _raw_error(f"DELETE FROM {table} WHERE id = :id", {"id": str(row_id)})
    assert getattr(err.orig, "pgcode", None) == "55000", err.orig


def test_db_maintenance_guc_allows_delete(world: World) -> None:
    """维护 GUC（``SET LOCAL app.evidence_maintenance='on'``）是唯一的手工放行口。"""

    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        graph = make_full_evidence_graph(db, document)
        db.commit()

    with _without_orm_guard():
        with engine.begin() as conn:
            with mig.evidence_maintenance(conn):
                conn.execute(
                    text("DELETE FROM evidence_spans WHERE id = :id"),
                    {"id": str(graph["evidence_spans"])},
                )
        with engine.connect() as conn:
            assert conn.execute(
                text("SELECT count(*) FROM evidence_spans WHERE id = :id"),
                {"id": str(graph["evidence_spans"])},
            ).scalar() == 0


def test_db_trigger_allows_cascade_from_document_delete(world: World) -> None:
    """归属文档已删 ⇒ 触发器放行（级联清理路径；**不需要** pg_trigger_depth 兜底）。"""

    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        graph = make_full_evidence_graph(db, document)
        db.commit()
        document_id = document.id

    with _without_orm_guard():
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM documents WHERE id = :id"), {"id": str(document_id)}
            )
        with engine.connect() as conn:
            for table in (
                "document_revisions",
                "document_pages",
                "ocr_runs",
                "evidence_spans",
                "table_regions",
                "table_cells",
                "fact_candidates",
                "canonical_facts",
            ):
                assert conn.execute(
                    text(f"SELECT count(*) FROM {table} WHERE id = :id"),
                    {"id": str(graph[table])},
                ).scalar() == 0, table


def test_rule_lifecycle_guc_does_not_open_evidence_guard(world: World) -> None:
    """两族逃生口**互不通用**（证据清理不能顺带放开规则生命周期，反之亦然）。"""

    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        graph = make_full_evidence_graph(db, document)
        db.commit()

    with _without_orm_guard(), engine.connect() as conn:
        conn.execute(text("SET LOCAL app.rule_lifecycle_maintenance = 'on'"))
        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(
                text("DELETE FROM evidence_spans WHERE id = :id"),
                {"id": str(graph["evidence_spans"])},
            )
        assert "evidence_immutable" in str(excinfo.value.orig)
        conn.rollback()


# ============================================================================
# ⑧ 既有不变量与注册顺序
# ============================================================================


def test_e1_1_invariants_are_untouched(world: World) -> None:
    """E1.1 的三个不变量一动不动（证据族用自己的元组与函数）。"""

    assert len(LC_TRIGGER_SPECS) == 9
    assert len(LC_FUNCTION_SQL) == 3
    assert set(APPEND_ONLY_TABLES) == {
        "rule_source_artifacts",
        "rule_identities",
        "rule_revisions",
        "rule_group_revisions",
        "rule_group_revision_items",
        "rule_compilation_stages",
        "rule_execution_plans",
    }
    assert set(IMMUTABLE_TABLES) == {
        "rule_revisions",
        "rule_group_revisions",
        "rule_group_revision_items",
        "rule_compilation_stages",
        "rule_execution_plans",
    }
    assert set(ev.EVIDENCE_TABLES) & set(APPEND_ONLY_TABLES) == set()
    assert mig.IMMUTABLE_GUARD_FUNCTION not in {name for name, _sql in LC_FUNCTION_SQL}
    assert mig.MAINTENANCE_SETTING != "app.rule_lifecycle_maintenance"


def test_e1_1_migration_is_still_green(world: World) -> None:
    apply_rule_lifecycle_v2_migration(engine)
    with engine.connect() as conn:
        missing = [
            trigger
            for table, trigger, _fn, _events in LC_TRIGGER_SPECS
            if not rule_lifecycle_trigger_installed(conn, table, trigger)
        ]
    assert missing == []


def test_evidence_plan_tables_do_not_block_lifecycle_drop(world: World) -> None:
    """证据计划表被 drop 清单带上后，``DROP TABLE rule_set_versions`` 不再被外键挡住。

    这条用例是 E1.1 ``test_migration_schema_snapshot_equals_create_all`` 的同源取证：
    只要 ``extraction_plans`` 还在，drop ``rule_set_versions`` 必然失败。
    """

    without_evidence_plans = (
        "DROP TABLE IF EXISTS rule_graph_projections, graph_projection_comparisons, "
        "rule_set_version_items, rule_set_versions"
    )
    with_evidence_plans = (
        "DROP TABLE IF EXISTS canonical_facts, fact_candidates, extraction_needs, "
        "extraction_plans, rule_graph_projections, graph_projection_comparisons, "
        "rule_set_version_items, rule_set_versions"
    )
    # review_tasks 的两个复合外键分别挂在 rule_set_versions / rule_graph_projections 上，
    # 不卸下来就 drop 不掉后者（与 E1.1 用例的 ``_DROP_PIN_FKS_SQL`` 同因同形）。
    unpin = (
        "ALTER TABLE review_tasks DROP CONSTRAINT IF EXISTS "
        "fk_review_tasks_rule_set_version_tenant, "
        "DROP CONSTRAINT IF EXISTS fk_review_tasks_graph_projection_tenant"
    )

    # ① 对照组：把其它引用者都摘掉，只留 4 张证据计划表 ⇒ ``DROP TABLE rule_set_versions``
    #    仍然被挡（这就是 E1.1 用例必须带上它们的证据）。
    with engine.connect() as conn:
        conn.execute(text(unpin))
        with pytest.raises(DBAPIError) as excinfo:
            conn.execute(text(without_evidence_plans))
        assert "extraction_plans" in str(excinfo.value.orig) or "depend" in str(
            excinfo.value.orig
        )
        conn.rollback()

    # ② 实验组：带上 4 张证据计划表 ⇒ 同一条 drop 顺利通过。
    with engine.connect() as conn:
        conn.execute(text(unpin))
        conn.execute(text(with_evidence_plans))
        conn.rollback()

    with engine.connect() as conn:
        assert conn.execute(text("SELECT to_regclass('extraction_plans')")).scalar()


def test_init_db_registers_evidence_migration_after_create_all() -> None:
    """接线：``init_db`` 里 create_all → … → 双图对比索引 → **证据层 v2**。"""

    source = (_BACKEND_DIR / "app" / "database.py").read_text(encoding="utf-8")
    create_all_at = source.index("Base.metadata.create_all(bind=engine)")
    evidence_at = source.index("apply_evidence_v2_migration(engine)")
    comparison_at = source.index("apply_graph_projection_comparison_v1_migration(engine)")
    assert create_all_at < comparison_at < evidence_at
    # 模型导入清单里有 evidence（否则 create_all 建不出这 10 张表）
    assert "evidence,       # noqa: F401" in source


def test_evidence_v2_migration_has_no_settings_dependency() -> None:
    import ast

    tree = ast.parse(
        (_BACKEND_DIR / "app" / "migrations" / "evidence_v2.py").read_text(
            encoding="utf-8"
        )
    )
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    assert not [name for name in modules if "settings" in name]
    from app.services.settings_service import MODE_KEYS

    assert len(MODE_KEYS) == 10
    from app.services.refactor_metrics import DEFAULT_PIPELINE_FLAGS

    assert DEFAULT_PIPELINE_FLAGS["evidence.v2_mode"] == "off"


def test_document_evidence_projection_default_is_empty_object(world: World) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        db.commit()
        assert document.evidence_projection == {}
        document_id = document.id
    with engine.connect() as conn:
        assert conn.execute(
            text("SELECT evidence_projection FROM documents WHERE id = :id"),
            {"id": str(document_id)},
        ).scalar() == {}


def test_uuid_column_types_survive_migration(world: World) -> None:
    """列类型抽查：迁移重建后 UUID / JSONB 列没有被降级成 text。"""

    with engine.connect() as conn:
        types = dict(
            conn.execute(
                text(
                    "SELECT table_name || '.' || column_name, data_type "
                    "FROM information_schema.columns WHERE table_name = ANY(:tables) "
                    "AND column_name IN ('id', 'tenant_id', 'quality', 'page_scope', "
                    "'prompt_snapshot')"
                ),
                {"tables": list(ev.EVIDENCE_TABLES)},
            ).all()
        )
    assert types["document_revisions.id"] == "uuid"
    assert types["document_pages.quality"] == "jsonb"
    assert types["ocr_runs.page_scope"] == "jsonb"
    assert types["ocr_runs.prompt_snapshot"] == "jsonb"


def test_evidence_trigger_specs_are_unique() -> None:
    names = [trigger for _t, trigger, _e in mig.TRIGGER_SPECS]
    assert len(names) == len(set(names)) == 5
    assert {table for table, _t, _e in mig.TRIGGER_SPECS} == set(
        ev.EVIDENCE_IMMUTABLE_TABLES
    )
    assert all(events == "UPDATE OR DELETE" for _t, _t2, events in mig.TRIGGER_SPECS)


def test_migration_creates_indexes_expected_by_models(world: World) -> None:
    """模型 ``Index``（含部分唯一索引）随建表落地（迁移不另写索引 DDL）。"""

    with engine.connect() as conn:
        names = {
            row[0]
            for row in conn.execute(
                text(
                    "SELECT indexname FROM pg_indexes WHERE tablename = ANY(:tables)"
                ),
                {"tables": list(ev.EVIDENCE_TABLES)},
            )
        }
    assert {
        "uq_fact_candidates_run_fingerprint",
        "uq_canonical_facts_active_slot",
        "uq_evidence_spans_fingerprint",
        "uq_table_cells_grid",
        "uq_extraction_needs_key",
        "uq_extraction_plans_task_planner",
        "uq_ocr_runs_idempotency",
        "uq_document_revisions_content",
        "uq_document_pages_page_no",
    } <= names


def test_evidence_tables_are_not_in_lifecycle_model_registry() -> None:
    from app.models.rule_lifecycle import RULE_LIFECYCLE_TABLES

    assert set(ev.EVIDENCE_TABLES) & set(RULE_LIFECYCLE_TABLES) == set()
    assert len(RULE_LIFECYCLE_TABLES) == 12
