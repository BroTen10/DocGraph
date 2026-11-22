# -*- coding: utf-8 -*-
"""Task E4.1 / C1：无损证据层 10 张表的模型与契约用例。

**这一层只验结构事实与 ORM 守卫**（迁移与 DB 触发器在
``tests/test_evidence_migration.py``）：

1. 10 张表随 ``create_all`` 建（不写 DDL 建表）；列集与 ORM 逐列一致；
2. 租户隔离（``tenant_id`` + ``uq_*_id_tenant``）与**复合**外键（含 ``tenant_id``）；
3. 词表锚点：``FACT_STATUSES`` 集合 == 黄金集 manifest 的 ``fact_status.*``（7 值）；
   ``CANDIDATE_STATUSES`` 是它的 5 值**真子集**；``FACT_TYPES`` / ``SPAN_KINDS`` /
   ``PAGE_RENDER_KINDS`` 与 ``golden_schema`` 一致；
4. **多页多值并存（本任务的验收硬指标）**：1 revision / 2 pages / 1 run ⇒ 2 条候选，
   且 ``pg_index`` 里**不存在**任何 ``(document, field)`` 维度的唯一索引（反向断言）；
5. 不可变族 5 张的 ORM 守卫（UPDATE 永拒 / DELETE 仅维护上下文或归属文档已删）；
   页内容列冻结但状态列可变；canonical 取代链两段式 flush；
6. 兼容投影契约（Q5）：证据族不碰旧投影列、不依赖任何 service、
   ``documents.evidence_projection`` 在 E4.1 **零写入者**。

运行：``backend/.venv/bin/python -m pytest tests/test_evidence_models.py -q``
"""

from __future__ import annotations

import ast
import sys
import uuid
from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
_GOLDEN_DIR = _TEST_DIR / "golden"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR), str(_GOLDEN_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

import golden_schema as gs  # noqa: E402  (黄金集只在测试侧校验生产词表)

# 必须先于任何 app.* 导入：evidence_world 在任何 app.* 之前绑定测试库（安全闸门）。
from evidence_world import (  # noqa: E402
    World,
    digest,
    make_candidate,
    make_canonical,
    make_cell,
    make_document,
    make_full_evidence_graph,
    make_need,
    make_page,
    make_plan,
    make_region,
    make_revision,
    make_rule_set,
    make_run,
    make_span,
    make_version,
    session_for,
    utcnow,
    world,  # noqa: F401  (module 级夹具由 pytest 发现)
)

import pytest  # noqa: E402
from sqlalchemy import insert, select, text  # noqa: E402
from sqlalchemy.exc import DBAPIError, IntegrityError  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.database import engine  # noqa: E402
from app.models import (  # noqa: E402
    CanonicalFact,
    DocumentRevision,
    EvidenceSpan,
    ExtractionNeed,
    ExtractionPlan,
    FactCandidate,
    OcrRun,
)
from app.models import evidence as ev  # noqa: E402
from app.models import rule_lifecycle_guards  # noqa: E402

#: 证据族模块（源码方向守卫的扫描对象）。
_EVIDENCE_SOURCES = (
    _BACKEND_DIR / "app" / "models" / "evidence.py",
    _BACKEND_DIR / "app" / "migrations" / "evidence_v2.py",
)

_MODEL_BY_TABLE = {model.__tablename__: model for model in ev.EVIDENCE_MODELS}


def _insert_content_change(db: Session, table: str, row_id: uuid.UUID) -> None:
    """把指定表某行的**内容列**改掉（走 ORM，触发 ``before_flush`` 守卫）。"""

    model = _MODEL_BY_TABLE[table]
    obj = db.execute(select(model).where(model.id == row_id)).scalars().one()
    if table == "document_revisions":
        obj.mime_type = "application/pdf"
    elif table == "evidence_spans":
        obj.text = "被改过的 span 文本"
    elif table == "table_regions":
        obj.caption = "被改过的表标题"
    elif table == "table_cells":
        obj.text = "被改过的单元文本"
    elif table == "fact_candidates":
        obj.raw_text = "被改过的候选原文"
    else:  # pragma: no cover - 参数化列表只有上面 5 张
        raise AssertionError(table)


# ============================================================================
# ①② 表契约 / 租户隔离 / 词表锚点
# ============================================================================


def test_ten_tables_exist_with_orm_columns(world: World) -> None:
    assert len(ev.EVIDENCE_TABLES) == 10
    assert len(ev.EVIDENCE_MODELS) == 10
    assert {model.__tablename__ for model in ev.EVIDENCE_MODELS} == set(ev.EVIDENCE_TABLES)
    with engine.connect() as conn:
        actual_tables = {
            row[0]
            for row in conn.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = current_schema()"
                )
            )
        }
    assert set(ev.EVIDENCE_TABLES) <= actual_tables
    for model in ev.EVIDENCE_MODELS:
        with engine.connect() as conn:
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
        assert actual_columns == {column.name for column in model.__table__.columns}, (
            model.__tablename__
        )


def test_every_table_has_id_tenant_unique_and_tenant_column(world: World) -> None:
    """``uq_*_id_tenant`` 是复合外键的目标唯一键（PG 要求），10 张表一个不能少。"""

    with engine.connect() as conn:
        names = {
            row[0]
            for row in conn.execute(
                text(
                    "SELECT conname FROM pg_constraint WHERE contype = 'u' "
                    "AND conrelid::regclass::text = ANY(:tables)"
                ),
                {"tables": list(ev.EVIDENCE_TABLES)},
            )
        }
    for table in ev.EVIDENCE_TABLES:
        assert f"uq_{table}_id_tenant" in names, table
        assert "tenant_id" in {c.name for c in _MODEL_BY_TABLE[table].__table__.columns}


def test_append_only_and_mutable_split_is_exact() -> None:
    assert len(ev.EVIDENCE_APPEND_ONLY_TABLES) == 5
    assert len(ev.EVIDENCE_MUTABLE_TABLES) == 5
    assert set(ev.EVIDENCE_APPEND_ONLY_TABLES) & set(ev.EVIDENCE_MUTABLE_TABLES) == set()
    assert ev.EVIDENCE_IMMUTABLE_TABLES == ev.EVIDENCE_APPEND_ONLY_TABLES
    assert (
        set(ev.EVIDENCE_APPEND_ONLY_TABLES) | set(ev.EVIDENCE_MUTABLE_TABLES)
        == set(ev.EVIDENCE_TABLES)
    )
    immutable_models = set(ev.EVIDENCE_IMMUTABLE_MODELS)
    assert len(immutable_models) == 5
    assert immutable_models == {
        _MODEL_BY_TABLE[table] for table in ev.EVIDENCE_APPEND_ONLY_TABLES
    }
    # 其余 5 张**不在**不可变族
    for table in ev.EVIDENCE_MUTABLE_TABLES:
        assert _MODEL_BY_TABLE[table] not in immutable_models, table
        assert table not in ev.EVIDENCE_IMMUTABLE_TABLES
    # 绝不并入规则生命周期族的元组（E1.1 的三个不变量由各自的用例钉住，这里只证不混族）
    lifecycle_tables = {
        model.__tablename__ for model in rule_lifecycle_guards.IMMUTABLE_MODELS
    }
    assert lifecycle_tables & set(ev.EVIDENCE_TABLES) == set()
    assert set(rule_lifecycle_guards.IMMUTABLE_MODELS) & set(ev.EVIDENCE_IMMUTABLE_MODELS) == set()
    assert ev.EVIDENCE_IMMUTABLE_MODELS is not rule_lifecycle_guards.IMMUTABLE_MODELS


def test_fact_statuses_match_golden_manifest() -> None:
    """**从 manifest 实测**（不抄写）：``FACT_STATUSES`` 集合 == ``fact_status.*``。"""

    manifest = gs.load_manifest()
    required = [str(key) for key in manifest["coverage"]["required_keys"]]
    golden = {key.split(".", 1)[1] for key in required if key.startswith("fact_status.")}
    assert len(golden) == 7
    assert set(ev.FACT_STATUSES) == golden


def test_candidate_statuses_is_proper_subset_of_fact_statuses() -> None:
    assert len(ev.CANDIDATE_STATUSES) == 5
    assert set(ev.CANDIDATE_STATUSES) < set(ev.FACT_STATUSES)
    assert set(ev.FACT_STATUSES) - set(ev.CANDIDATE_STATUSES) == {"absent", "not_found"}
    assert len(set(ev.CANDIDATE_STATUSES)) == len(ev.CANDIDATE_STATUSES)


def test_vocabulary_matches_golden_schema() -> None:
    assert set(ev.FACT_TYPES) == set(gs.FACT_TYPES)
    assert set(ev.SPAN_KINDS) == set(gs.SPAN_KINDS)
    assert set(ev.PAGE_RENDER_KINDS) == set(gs.PAGE_RENDERS)


def test_run_and_plan_vocabularies_are_closed() -> None:
    assert "human_correction" in ev.RUN_KINDS  # 红线 2：人工修正走新 run
    assert "legacy_projection" in ev.RUN_KINDS
    assert set(ev.RUN_STATUSES) == {
        "pending",
        "running",
        "done",
        "partial",
        "failed",
        "cancelled",
    }
    assert set(ev.PAGE_INGEST_STATUSES) == {
        "pending",
        "running",
        "done",
        "partial",
        "failed",
        "skipped",
    }
    assert set(ev.RISK_LEVELS) == {"low", "medium", "high"}
    assert set(ev.DECIDER_TYPES) == {"llm", "human", "system"}


# ============================================================================
# ③ 多页多值并存（验收硬指标）
# ============================================================================


def test_same_field_multiple_pages_coexist(world: World) -> None:
    """1 revision / 2 pages / 1 run ⇒ 同一字段**两条候选**，谁都不覆盖谁。"""

    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document, page_count=2)
        page1 = make_page(db, revision, page_no=1)
        page2 = make_page(db, revision, page_no=2)
        run = make_run(db, document, revision)

        first = make_candidate(
            db,
            document,
            revision,
            run,
            field_key="申报总价",
            page_no=1,
            body="CNY 120,000.00",
            normalized_value={"amount": 120000.0, "currency": "CNY"},
        )
        # 第 2 页（更正附页）给出不同数值：**必须是新行**，不是覆盖
        second = make_candidate(
            db,
            document,
            revision,
            run,
            field_key="申报总价",
            page_no=2,
            body="CNY 132,000.00",
            normalized_value={"amount": 132000.0, "currency": "CNY"},
        )
        db.commit()

        assert first.id != second.id
        assert first.candidate_fingerprint != second.candidate_fingerprint
        rows = (
            db.execute(
                select(FactCandidate)
                .where(
                    FactCandidate.document_id == document.id,
                    FactCandidate.field_key == "申报总价",
                )
                .order_by(FactCandidate.page_no)
            )
            .scalars()
            .all()
        )
        assert [row.page_no for row in rows] == [1, 2]
        assert [row.raw_text for row in rows] == ["CNY 120,000.00", "CNY 132,000.00"]
        # 同一个 run、同一个字段 ⇒ 两条候选；页 1 / 页 2 的 span 各自留痕
        assert {row.ocr_run_id for row in rows} == {run.id}
        assert len({row.id for row in rows}) == 2
        assert page1.id != page2.id
        assert {row.page_no for row in rows} == {page1.page_no, page2.page_no}


def test_no_document_field_unique_index_anywhere(world: World) -> None:
    """**反向断言**：整个 schema 里不存在任何 ``(document, field)`` 维度的唯一索引。

    判据：唯一索引的列集（去掉 ``tenant_id``）恰好是 ``{document_id, field_key}``
    ——例如 ``UNIQUE (document_id, field_key)`` / ``(tenant_id, document_id, field_key)``。
    这种索引一旦存在，"同一字段多页多值并存"立刻退化成"最后一个值覆盖"。
    """

    sql = text(
        """
        SELECT c.relname AS table_name, i.relname AS index_name,
               array_agg(a.attname ORDER BY a.attname) AS columns
        FROM pg_index AS ix
        JOIN pg_class AS c ON c.oid = ix.indrelid
        JOIN pg_class AS i ON i.oid = ix.indexrelid
        JOIN pg_namespace AS n ON n.oid = c.relnamespace
        JOIN pg_attribute AS a ON a.attrelid = c.oid AND a.attnum = ANY(ix.indkey)
        WHERE n.nspname = current_schema() AND ix.indisunique AND c.relkind = 'r'
        GROUP BY 1, 2
        """
    )
    with engine.connect() as conn:
        rows = [tuple(row) for row in conn.execute(sql)]
    assert rows, "应至少存在若干唯一索引（含 10 张表的 uq_*_id_tenant）"
    dimension = {"tenant_id", "document_id", "field_key"}
    offenders = [
        (table, index, sorted(columns))
        for table, index, columns in rows
        if set(columns) <= dimension and {"document_id", "field_key"} <= set(columns)
    ]
    assert offenders == [], f"存在 (document, field) 维度唯一索引：{offenders}"

    # 正例：fact_candidates 的唯一键是 (tenant, run, fingerprint)——与字段维度无关
    unique_on_candidates = {
        index: set(columns)
        for table, index, columns in rows
        if table == "fact_candidates"
    }
    assert unique_on_candidates["uq_fact_candidates_run_fingerprint"] == {
        "tenant_id",
        "ocr_run_id",
        "candidate_fingerprint",
    }


def test_cross_run_reread_adds_rows_instead_of_overwriting(world: World) -> None:
    """换引擎 / 定向重读＝**新 run + 新候选**（旧证据一律留痕）。"""

    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document)
        page = make_page(db, revision, page_no=1)
        first_run = make_run(db, document, revision)
        make_candidate(db, document, revision, first_run, page_no=1, body="CNY 1.00")
        db.commit()
        second_run = make_run(
            db, document, revision, run_kind="targeted_reread", parent_run_id=first_run.id
        )
        make_candidate(db, document, revision, second_run, page_no=1, body="CNY 1.00")
        db.commit()

        rows = (
            db.execute(
                select(FactCandidate).where(FactCandidate.document_id == document.id)
            )
            .scalars()
            .all()
        )
        assert len(rows) == 2  # 同一字段同一页同一值，但**不同 run** ⇒ 两行
        assert {row.ocr_run_id for row in rows} == {first_run.id, second_run.id}
        assert second_run.parent_run_id == first_run.id
        assert page.id  # 页不变


def test_candidate_fingerprint_idempotent_within_run(world: World) -> None:
    """同一 run 内同指纹 ⇒ 唯一键拒绝重复（重放走命中，不是新行）。"""

    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document)
        run = make_run(db, document, revision)
        make_candidate(db, document, revision, run, page_no=1, body="CNY 5.00")
        db.commit()
        with pytest.raises(IntegrityError):
            make_candidate(db, document, revision, run, page_no=1, body="CNY 5.00")
        db.rollback()


# ============================================================================
# ④ 约束强制（CHECK / 唯一 / 复合外键 / 租户）
# ============================================================================


def test_check_constraints_reject_bad_vocabulary(world: World) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document)
        page = make_page(db, revision)
        run = make_run(db, document, revision)
        db.commit()
        bad_cases = (
            lambda: make_run(
                db, document, revision, run_kind="telepathy", status="done"
            ),
            lambda: make_run(
                db, document, revision, run_kind="scanned_ocr", status="sleeping"
            ),
            lambda: make_candidate(
                db, document, revision, run, status="absent", page_no=1, body="x"
            ),
            lambda: make_span(db, revision, page, run=run, kind="paragraph"),
            lambda: make_cell(db, make_region(db, revision, page), row_span=0),
            lambda: make_canonical(db, document, status="maybe"),
            lambda: make_need(
                db,
                make_plan(db, make_version(db, make_rule_set(db, world.tenant_a))),
                risk_level="urgent",
            ),
            lambda: make_need(
                db,
                make_plan(db, make_version(db, make_rule_set(db, world.tenant_a))),
                status="almost",
            ),
            lambda: make_plan(
                db,
                make_version(db, make_rule_set(db, world.tenant_a)),
                status="finished",
            ),
        )
        for builder in bad_cases:
            with pytest.raises(IntegrityError):
                builder()
            db.rollback()


def test_page_kind_and_render_kind_constraints(world: World) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document)
        # sheet 必须有 sheet_name
        with pytest.raises(IntegrityError):
            make_page(db, revision, page_no=1, page_kind="sheet")
        db.rollback()
        # page 不得带 sheet_name
        with pytest.raises(IntegrityError):
            make_page(db, revision, page_no=2, page_kind="page", sheet_name="Sheet1")
        db.rollback()
        # raster 必须有 image_ref
        with pytest.raises(IntegrityError):
            make_page(db, revision, page_no=3, render_kind="raster")
        db.rollback()
        ok = make_page(db, revision, page_no=4, render_kind="raster", image_ref="/tmp/p4.png")
        assert ok.render_kind == "raster"


def test_bbox_is_all_or_none_and_ordered(world: World) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document)
        page = make_page(db, revision)
        run = make_run(db, document, revision)
        db.commit()
        # 只有左边界 ⇒ 拒
        with pytest.raises(IntegrityError):
            make_span(
                db,
                revision,
                page,
                run=run,
                ordinal=1,
                body="半截 bbox",
                bbox=(1.0, None, None, None),
                bbox_source="rapidocr",
            )
        db.rollback()
        # bbox 与来源必须同 NULL / 同非 NULL
        with pytest.raises(IntegrityError):
            make_span(
                db,
                revision,
                page,
                run=run,
                ordinal=2,
                body="有 bbox 没来源",
                bbox=(1.0, 2.0, 3.0, 4.0),
                bbox_source=None,
            )
        db.rollback()
        # left < right 必须成立
        with pytest.raises(IntegrityError):
            make_span(
                db,
                revision,
                page,
                run=run,
                ordinal=3,
                body="反向 bbox",
                bbox=(5.0, 2.0, 1.0, 4.0),
                bbox_source="rapidocr",
            )
        db.rollback()
        # 旧文档没有坐标 ⇒ 全 NULL（**不伪造**）
        no_bbox = make_span(db, revision, page, run=run, ordinal=4, body="无坐标行")
        assert no_bbox.bbox_left is None and no_bbox.bbox_source is None


def test_page_unique_per_revision(world: World) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document)
        make_page(db, revision, page_no=1)
        db.commit()
        with pytest.raises(IntegrityError):
            make_page(db, revision, page_no=1)
        db.rollback()


def test_span_fingerprint_unique(world: World) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document)
        page = make_page(db, revision)
        run = make_run(db, document, revision)
        make_span(db, revision, page, run=run, ordinal=0, body="同一行")
        db.commit()
        with pytest.raises(IntegrityError):
            make_span(db, revision, page, run=run, ordinal=0, body="同一行")
        db.rollback()


def test_cross_tenant_reference_is_rejected(world: World) -> None:
    """复合外键含 ``tenant_id``：租户 B 的文档不能挂到租户 A 的修订上。"""

    with session_for(world.tenant_a) as db_a:
        document_a = make_document(db_a, world.tenant_a, world.contract_a)
        revision_a = make_revision(db_a, document_a)
        db_a.commit()
        revision_a_id = revision_a.id

    with session_for(world.tenant_b) as db:
        db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        # 租户 B 的 tenant_id + 租户 A 的 revision_id ⇒ 复合外键 (revision_id, tenant_id)
        # 找不到匹配 ⇒ 拒（单列 FK 会漏掉这种跨租户挂靠）
        with pytest.raises(IntegrityError):
            db.execute(
                text(
                    "INSERT INTO document_pages (id, tenant_id, revision_id, page_no, "
                    "page_kind, rotation, coord_space, render_kind, quality, "
                    "ingest_status, attempt_count, created_at, updated_at) "
                    "VALUES (gen_random_uuid(), :tenant, :revision, 99, 'page', 0, "
                    "'absolute', 'text_layer', '{}'::jsonb, 'pending', 0, now(), now())"
                ),
                {"tenant": str(world.tenant_b), "revision": str(revision_a_id)},
            )
            db.flush()
        db.rollback()


def test_tenant_isolation_on_queries(world: World) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document)
        db.commit()
        revision_id = revision.id
    with session_for(world.tenant_b) as db:
        assert db.execute(
            select(DocumentRevision).where(DocumentRevision.id == revision_id)
        ).scalars().first() is None


def test_jsonb_defaults_are_empty_object_or_array(world: World) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document)
        page = make_page(db, revision)
        run = make_run(db, document, revision)
        plan = make_plan(db, make_version(db, make_rule_set(db, world.tenant_a)))
        need = make_need(db, plan)
        candidate = make_candidate(db, document, revision, run, need=need)
        fact = make_canonical(db, document)
        db.commit()
        row = db.execute(
            text(
                "SELECT evidence_projection FROM documents WHERE id = :id"
            ),
            {"id": str(document.id)},
        ).scalar()
        assert row == {}
        assert page.quality == {} and run.stats == {} and plan.requirements == []
        assert candidate.source_span_ids == [] and candidate.normalization == {}
        assert fact.supporting_candidate_ids == [] and fact.source_span_ids == []
        assert run.page_scope == []
        assert need.ref_rule_ids == []


# ============================================================================
# ⑤ canonical_facts：选一留多 / active 槽唯一 / 取代链两段式
# ============================================================================


def test_canonical_selects_one_and_keeps_all_candidates(world: World) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document, page_count=2)
        page1 = make_page(db, revision, page_no=1)
        make_page(db, revision, page_no=2)
        run = make_run(db, document, revision)
        first = make_candidate(db, document, revision, run, page_no=1, body="CNY 1.00")
        second = make_candidate(db, document, revision, run, page_no=2, body="CNY 2.00")
        fact = make_canonical(
            db,
            document,
            field_key="申报总价",
            status="conflicting",
            selected=None,
            supporting_candidate_ids=[str(first.id), str(second.id)],
            source_span_ids=[],
            decided_by="llm",
        )
        db.commit()
        # 选中为 NULL（conflicting 不投影选中值，R9）；两条候选都还在
        assert fact.selected_candidate_id is None
        assert len(fact.supporting_candidate_ids) == 2
        assert (
            len(
                db.execute(
                    select(FactCandidate).where(
                        FactCandidate.document_id == document.id
                    )
                )
                .scalars()
                .all()
            )
            == 2
        )
        assert page1.id


def test_canonical_active_slot_is_unique(world: World) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        make_canonical(db, document, field_key="价税合计", slot_key="价税合计@document")
        db.commit()
        with pytest.raises(IntegrityError):
            make_canonical(db, document, field_key="价税合计", slot_key="价税合计@document")
        db.rollback()
        # 另一个文档的同一槽位互不影响
        other = make_document(db, world.tenant_a, world.contract_a)
        make_canonical(
            db, other, field_key="价税合计", slot_key="价税合计@document", status="absent"
        )
        db.commit()


def test_canonical_supersede_requires_two_phase_flush(world: World) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        old = make_canonical(db, document, field_key="价税合计", status="present")
        db.commit()

        # ① 同一次 UPDATE 里"改内容 + 标记取代"⇒ ORM 守卫拒绝（内容列冻结）
        successor_id = uuid.uuid4()
        old.raw_text = "CNY 999.00"
        old.superseded_by_fact_id = successor_id
        old.superseded_at = utcnow()
        with pytest.raises(ev.EvidenceImmutableError):
            db.flush()
        db.rollback()

        # ② 两段式：先 mark superseded 并 flush（腾位），再 insert 新的 active 行
        old = db.execute(
            select(CanonicalFact).where(CanonicalFact.document_id == document.id)
        ).scalars().one()
        successor_id = uuid.uuid4()
        old.superseded_by_fact_id = successor_id
        old.superseded_at = utcnow()
        db.flush()  # ① 先腾位（部分唯一索引立刻放行）
        db.add(
            CanonicalFact(
                id=successor_id,
                tenant_id=world.tenant_a,
                document_id=document.id,
                field_key="价税合计",
                slot_key="价税合计@document",
                status="present",
                raw_text="CNY 132,000.00",
                decided_by="human",
            )
        )
        db.commit()  # ② 再上位（延迟外键到 COMMIT 才校验，此时后继行已存在）

        active = (
            db.execute(
                select(CanonicalFact).where(
                    CanonicalFact.document_id == document.id,
                    CanonicalFact.superseded_by_fact_id.is_(None),
                )
            )
            .scalars()
            .all()
        )
        assert len(active) == 1 and active[0].id == successor_id
        assert len(
            db.execute(
                select(CanonicalFact).where(CanonicalFact.document_id == document.id)
            )
            .scalars()
            .all()
        ) == 2  # 历史链留痕


def test_canonical_superseded_row_is_frozen(world: World) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        old = make_canonical(db, document, field_key="价税合计", status="present")
        successor_id = uuid.uuid4()
        old.superseded_by_fact_id = successor_id
        old.superseded_at = utcnow()
        db.flush()
        db.add(
            CanonicalFact(
                id=successor_id,
                tenant_id=world.tenant_a,
                document_id=document.id,
                field_key="价税合计",
                slot_key="价税合计@document",
                status="present",
                decided_by="llm",
            )
        )
        db.commit()

        row = db.execute(
            select(CanonicalFact).where(CanonicalFact.id == old.id)
        ).scalars().one()
        row.raw_text = "被无痕改写"
        with pytest.raises(ev.EvidenceImmutableError):
            db.flush()
        db.rollback()


def test_deleting_plan_nulls_candidate_need_but_keeps_row(world: World) -> None:
    """删 plan ⇒ 需求随之删除 ⇒ 候选 ``need_id`` 置 NULL，**候选行存活**。"""

    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document)
        run = make_run(db, document, revision)
        version = make_version(db, make_rule_set(db, world.tenant_a))
        plan = make_plan(db, version)
        need = make_need(db, plan)
        candidate = make_candidate(db, document, revision, run, need=need)
        db.commit()
        candidate_id, plan_id = candidate.id, plan.id

        # 计划/需求是可变状态机（无触发器、无 ORM 冻结）⇒ 普通删除路径即可
        db.execute(
            text("DELETE FROM extraction_plans WHERE id = :id"), {"id": str(plan_id)}
        )
        db.commit()

    # 换新会话读：``need_id`` 由外键的 SET NULL 动作在 DB 侧清除，ORM 里的旧对象不会自动刷新
    with session_for(world.tenant_a) as db:
        row = db.execute(
            select(FactCandidate).where(FactCandidate.id == candidate_id)
        ).scalars().one()
        assert row.need_id is None and row.raw_text
        assert db.execute(
            select(ExtractionNeed).where(ExtractionNeed.plan_id == plan_id)
        ).scalars().first() is None


def test_cross_tenant_version_cannot_back_a_plan(world: World) -> None:
    with session_for(world.tenant_a) as db:
        version_b = (
            db.execute(
                text(
                    "SELECT id FROM rule_set_versions WHERE tenant_id = :t LIMIT 1"
                ),
                {"t": str(world.tenant_b)},
            ).scalar()
        )
        if version_b is None:
            with session_for(world.tenant_b) as db_b:
                version_b = make_version(db_b, make_rule_set(db_b, world.tenant_b)).id
                db_b.commit()
        db.commit()
        db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        with pytest.raises(IntegrityError):
            db.add(
                ExtractionPlan(
                    tenant_id=world.tenant_a,
                    rule_set_version_id=version_b,
                    schema_version="1.0",
                    planner_version="evidence_planner/1",
                )
            )
            db.flush()
        db.rollback()


# ============================================================================
# ⑥ 不可变族：ORM 守卫（DB 触发器在迁移用例里独立取证）
# ============================================================================


@pytest.mark.parametrize("table", ev.EVIDENCE_APPEND_ONLY_TABLES)
def test_orm_guard_rejects_update_on_append_only(world: World, table: str) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        graph = make_full_evidence_graph(db, document)
        db.commit()
        _insert_content_change(db, table, graph[table])
        with pytest.raises(ev.EvidenceImmutableError):
            db.flush()
        db.rollback()


@pytest.mark.parametrize("table", ev.EVIDENCE_APPEND_ONLY_TABLES)
def test_orm_guard_rejects_delete_while_document_alive(world: World, table: str) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        graph = make_full_evidence_graph(db, document)
        db.commit()
        if table == "fact_candidates":
            # 候选被 canonical 引用 ⇒ 先清引用再验"文档仍在 ⇒ 拒删"
            db.execute(
                text("DELETE FROM canonical_facts WHERE selected_candidate_id = :id"),
                {"id": str(graph[table])},
            )
        obj = db.execute(
            select(_MODEL_BY_TABLE[table]).where(
                _MODEL_BY_TABLE[table].id == graph[table]
            )
        ).scalars().one()
        db.delete(obj)
        with pytest.raises(ev.EvidenceImmutableError):
            db.flush()
        db.rollback()


def test_maintenance_context_allows_delete(world: World) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        graph = make_full_evidence_graph(db, document)
        db.commit()
        span = db.execute(
            select(EvidenceSpan).where(EvidenceSpan.id == graph["evidence_spans"])
        ).scalars().one()
        with ev.evidence_maintenance(db):
            db.delete(span)
            db.flush()
        db.commit()
        assert db.execute(
            select(EvidenceSpan).where(EvidenceSpan.id == graph["evidence_spans"])
        ).scalars().first() is None


def test_page_content_columns_frozen_but_status_mutable(world: World) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document)
        page = make_page(db, revision, page_no=1, width=595.0, height=842.0)
        db.commit()

        # 状态列（E4.2 的页级 checkpoint）可改
        page.ingest_status = "running"
        page.attempt_count = 1
        page.started_at = utcnow()
        db.flush()
        page.ingest_status = "done"
        page.finished_at = utcnow()
        db.commit()
        assert page.ingest_status == "done"

        # 内容列冻结
        page.width = 1000.0
        with pytest.raises(ev.EvidenceImmutableError):
            db.flush()
        db.rollback()


def test_deleting_document_cascades_all_evidence(world: World) -> None:
    """删 Document ⇒ 10 张证据表随级联清理干净（不可变触发器放行级联路径）。"""

    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        graph = make_full_evidence_graph(db, document)
        db.commit()
        document_id = document.id
        db.execute(text("DELETE FROM documents WHERE id = :id"), {"id": str(document_id)})
        db.commit()
        with engine.connect() as conn:
            for table in ev.EVIDENCE_TABLES:
                if table == "extraction_plans":
                    continue  # 计划不挂在文档上（挂规则集版本），不在级联路径内
                if table == "extraction_needs":
                    continue
                count = conn.execute(
                    text(f"SELECT count(*) FROM {table} WHERE id = :id"),
                    {"id": str(graph[table])},
                ).scalar()
                assert count == 0, table
        # 计划/需求（按规则集版本）不受文档删除影响
        with session_for(world.tenant_a) as db2:
            assert db2.execute(
                select(ExtractionPlan).where(ExtractionPlan.id == graph["extraction_plans"])
            ).scalars().first() is not None


def test_referenced_run_cannot_be_deleted_while_candidate_alive(world: World) -> None:
    """候选的 run 溯源是 NOT NULL 复合外键 ⇒ 被候选引用的 run 删不掉（证据不丢溯源）。"""

    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document)
        run = make_run(db, document, revision)
        make_candidate(db, document, revision, run, page_no=1, body="CNY 7.00")
        db.commit()
        # 候选的 run 溯源**没有** SET NULL 单列外键（只有复合 NO ACTION DEFERRED）
        single_fks = {
            fk.parent.name
            for fk in FactCandidate.__table__.foreign_keys
            if len(fk.constraint.columns) == 1
        }
        assert "ocr_run_id" not in single_fks  # 只有 need_id 可被清指针
        assert single_fks == {"tenant_id", "need_id"}  # tenant_id 来自 TenantOwnedMixin

        db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        with pytest.raises(IntegrityError):
            db.execute(text("DELETE FROM ocr_runs WHERE id = :id"), {"id": str(run.id)})
            db.flush()
        db.rollback()


def test_parent_run_chain_survives_parent_deletion(world: World) -> None:
    """重试链：删父运行 ⇒ 子运行 ``parent_run_id`` 置 NULL 但行存活（同 E2.3 先例）。"""

    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document)
        first = make_run(db, document, revision, status="failed")
        child = make_run(
            db,
            document,
            revision,
            run_kind="targeted_reread",
            parent_run_id=first.id,
            status="done",
        )
        db.commit()
        child_id = child.id
        db.execute(text("DELETE FROM ocr_runs WHERE id = :id"), {"id": str(first.id)})
        db.commit()

    with session_for(world.tenant_a) as db:
        row = db.execute(select(OcrRun).where(OcrRun.id == child_id)).scalars().one()
        assert row.parent_run_id is None and row.status == "done"


def test_ocr_run_idempotency_key_partial_unique(world: World) -> None:
    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document)
        make_run(db, document, revision, idempotency_key="ocr-doc-1")
        module = sys.modules[OcrRun.__module__]
        assert module is ev
        db.commit()
        with pytest.raises(IntegrityError):
            make_run(db, document, revision, idempotency_key="ocr-doc-1")
        db.rollback()
        # NULL 幂等键不受部分唯一索引约束（多行允许）
        make_run(db, document, revision, idempotency_key=None)
        make_run(db, document, revision, idempotency_key=None)
        db.commit()


def test_extraction_plan_partial_unique_per_task(world: World) -> None:
    with session_for(world.tenant_a) as db:
        version = make_version(db, make_rule_set(db, world.tenant_a))
        task_id = _seed_review_task(db, world)
        make_plan(db, version, review_task_id=task_id)
        db.commit()
        with pytest.raises(IntegrityError):
            make_plan(db, version, review_task_id=task_id)
        db.rollback()
        # review_task_id 为 NULL 时不受部分唯一约束（可多份）
        make_plan(db, version, review_task_id=None)
        make_plan(db, version, review_task_id=None)
        db.commit()


def _seed_review_task(db: Session, world: World) -> uuid.UUID:
    """造一个真实 ``review_tasks`` 行（走生产列，不靠 ALTER 造未来态）。"""

    from app.models import ReviewTask

    task = ReviewTask(
        tenant_id=world.tenant_a,
        contract_id=world.contract_a,
        status="pending",
    )
    db.add(task)
    db.flush()
    return task.id


# ============================================================================
# ⑦ 兼容投影契约（Q5 三条守卫在 E4.1 的落地部分）
# ============================================================================


def _exempt_declaration_nodes(tree: ast.AST, name: str) -> set[int]:
    """``NAME = (...,"literal",...)`` 里那些字符串字面量的 node id（冻结清单自身）。"""

    exempt: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target.id]
            value = node.value
        else:
            continue
        if name not in targets or value is None:
            continue
        for inner in ast.walk(value):
            if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                exempt.add(id(inner))
    return exempt


def _module_tokens(path: Path, *, exempt: frozenset[str] = frozenset()) -> list[str]:
    """AST 里的标识符 / 属性名 / 形参 / 关键字 / 非 docstring 字符串字面量。

    注释与 docstring 不算（它们说的是历史背景，不是运行时引用）；
    ``exempt`` 里的赋值语句内部字符串不算（"不得出现"的冻结清单自身必须能写下这些名字）。
    """

    tree = ast.parse(path.read_text(encoding="utf-8"))
    skip: set[int] = set()
    for name in exempt:
        skip |= _exempt_declaration_nodes(tree, name)
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    docstrings.add(id(body[0].value))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            found.append(node.id)
        elif isinstance(node, ast.Attribute):
            found.append(node.attr)
        elif isinstance(node, ast.arg):
            found.append(node.arg)
        elif isinstance(node, ast.keyword) and node.arg:
            found.append(node.arg)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docstrings and id(node) not in skip:
                found.append(node.value)
    return found


def test_evidence_layer_source_does_not_reference_legacy_projection_columns() -> None:
    """守卫②（E4.1 可强制部分）：证据族源码里**不得出现**旧投影列名。

    E5.3 会把同一扫描扩到 V2 读路径（``services/evidence_*`` / ``review_evidence``）；
    这里先把它钉在**已经存在**的模块上——冻结清单本身允许声明这些名字。
    """

    forbidden = ev.LEGACY_PROJECTION_FORBIDDEN_NAMES
    assert forbidden == ("extracted_fields", "ocr_text", "ocr_layout", "ocr_confidence")
    for path in _EVIDENCE_SOURCES:
        tokens = _module_tokens(
            path, exempt=frozenset({"LEGACY_PROJECTION_FORBIDDEN_NAMES"})
        )
        for token in tokens:
            for name in forbidden:
                assert name not in token, f"{path.name}: 命中旧投影列名 {name!r} in {token!r}"


def test_evidence_layer_imports_no_service_module() -> None:
    """守卫①（依赖方向）：证据模型层**不得**依赖任何 ``app.services``（含旧写路径）。"""

    for path in _EVIDENCE_SOURCES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        modules: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.append(node.module)
        offenders = [name for name in modules if "services" in name or "settings_service" in name]
        assert offenders == [], f"{path.name} 依赖了 service 模块：{offenders}"


def test_projection_marker_has_exactly_one_declared_writer() -> None:
    """守卫③（E4.1 写"零写入者"，E4.2 收紧为"**唯一**声明的写入者"）。

    E4.1 的原始断言是"标记列没有任何写入者"（写入者归 E4.2）。E4.2 落地后本用例
    **升级而不是删除**：声明模块必须存在，且全仓源码里只有"模型定义 / 迁移加列 /
    契约常量 / 投影模块"四处能提到该列；旧列名的函数级收口由
    ``tests/test_page_evidence_ingest.py::test_f4_legacy_column_names_confined_to_declared_functions``
    独立强制（投影模块内部也只有声明的 3 个函数能碰旧列）。
    """

    assert ev.EVIDENCE_PROJECTION_COLUMN == "evidence_projection"
    assert ev.EVIDENCE_PROJECTION_WRITER_MODULE == "app.services.evidence_projection"
    assert ev.EVIDENCE_PROJECTION_WRITER_TASK == "E4.2"
    assert (_BACKEND_DIR / "app" / "services" / "evidence_projection.py").exists()
    # 已登记的第二写者（启动期键归一）与差异码
    assert ev.REGISTERED_PROJECTION_WRITERS == (
        ("app.database._migrate_canonical_types", "doc_normalizer.normalize_extracted_keys"),
    )
    assert ev.PROJECTION_DRIFT_KEY_NORMALIZED == "key_normalized"
    # 全仓源码扫描：只有模型定义 / 迁移加列 / 契约常量 / 投影模块可以提到该列
    allowed = {
        "models/evidence.py",
        "models/document.py",
        "migrations/evidence_v2.py",
        "services/evidence_projection.py",
    }
    hits: set[str] = set()
    for path in (_BACKEND_DIR / "app").rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        if ev.EVIDENCE_PROJECTION_COLUMN in _module_tokens(
            path, exempt=frozenset({"EVIDENCE_PROJECTION_COLUMN"})
        ):
            hits.add(path.relative_to(_BACKEND_DIR / "app").as_posix())
    assert hits <= allowed, f"出现未登记的投影列写入者/引用者：{sorted(hits - allowed)}"


def test_document_brief_has_no_new_dto_field() -> None:
    """**E4.1 零 DTO 变更**：兼容投影标记列不进任何对外 schema。"""

    from app.schemas import contract as contract_schema

    assert "evidence_projection" not in contract_schema.DocumentBrief.model_fields
    source = (_BACKEND_DIR / "app" / "schemas" / "contract.py").read_text(encoding="utf-8")
    assert ev.EVIDENCE_PROJECTION_COLUMN not in source


def test_evidence_guard_registration_is_idempotent() -> None:
    from sqlalchemy import event

    from app.models.evidence import EVIDENCE_IMMUTABILITY_HANDLER

    ev.register_evidence_guards()
    ev.register_evidence_guards()
    assert event.contains(Session, "before_flush", EVIDENCE_IMMUTABILITY_HANDLER)
    assert ev.is_registered()
    # 与规则生命周期族互不影响：两族守卫同时在岗
    assert rule_lifecycle_guards.is_registered()
    assert ev.EVIDENCE_MAINTENANCE_SETTING != rule_lifecycle_guards._DB_MAINTENANCE_SETTING


def test_maintenance_guc_names_are_distinct() -> None:
    from app.migrations import evidence_v2

    assert evidence_v2.MAINTENANCE_SETTING == ev.EVIDENCE_MAINTENANCE_SETTING
    assert evidence_v2.MAINTENANCE_SETTING == "app.evidence_maintenance"
    assert evidence_v2.IMMUTABLE_GUARD_FUNCTION == "evidence_immutable_guard"
    assert len(evidence_v2.TRIGGER_SPECS) == 5
    assert {table for table, _t, _e in evidence_v2.TRIGGER_SPECS} == set(
        ev.EVIDENCE_IMMUTABLE_TABLES
    )


def test_evidence_v2_migration_imports_no_settings_service() -> None:
    """P8：迁移模块**不得** import ``settings_service``（零新开关、MODE_KEYS 仍 10）。"""

    tree = ast.parse(
        (_BACKEND_DIR / "app" / "migrations" / "evidence_v2.py").read_text(
            encoding="utf-8"
        )
    )
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert not [name for name in imported if "settings_service" in name], imported
    # 零新开关：MODE_KEYS 仍 10（evidence.v2_mode 早已存在，E4.1 不动）
    from app.services.settings_service import MODE_KEYS

    assert len(MODE_KEYS) == 10
    assert "evidence.v2_mode" in MODE_KEYS


def test_insert_orm_path_is_allowed_for_all_ten_tables(world: World) -> None:
    """ORM 守卫只拦"改/删"，INSERT 一律放行（否则 E4.2 无法写入）——这里一次性确认。"""

    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        graph = make_full_evidence_graph(db, document)
        db.commit()
        assert len(graph) == 12
        with engine.connect() as conn:
            for table in ev.EVIDENCE_TABLES:
                assert (
                    conn.execute(
                        text(f"SELECT count(*) FROM {table} WHERE id = :id"),
                        {"id": str(graph[table])},
                    ).scalar()
                    == 1
                ), table


def test_raw_insert_jsonb_defaults_apply(world: World) -> None:
    """raw SQL 省略 JSONB 列时服务端默认值生效（旧写入路径零影响）。"""

    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        db.commit()
        db.execute(
            insert(DocumentRevision).values(
                id=uuid.uuid4(),
                tenant_id=world.tenant_a,
                document_id=document.id,
                revision_no=7,
                content_hash=digest("raw", uuid.uuid4().hex),
            )
        )
        db.commit()
        row = db.execute(
            text(
                "SELECT page_count, ingest_source FROM document_revisions "
                "WHERE document_id = :id AND revision_no = 7"
            ),
            {"id": str(document.id)},
        ).one()
        assert tuple(row) == (0, "legacy_projection")


def test_page_render_kind_covers_golden_expectations(world: World) -> None:
    """黄金集 ``expect.pages[].render`` 用到的页渲染形态都在词表内（覆盖检查）。"""

    manifest = gs.load_manifest()
    renders: set[str] = set()
    for case in manifest.get("cases") or []:
        for page in case.get("expect", {}).get("pages") or []:
            if isinstance(page, dict) and page.get("render"):
                renders.add(str(page["render"]))
    if renders:  # pragma: no cover - 黄金集尚未冻结页级预期时不下断言
        assert renders <= set(ev.PAGE_RENDER_KINDS), renders


def test_bbox_source_vocabulary_is_closed() -> None:
    assert set(ev.BBOX_SOURCES) == {
        "rapidocr",
        "native_pdf",
        "table_grid",
        "vlm_estimate",
        "docx_shape",
    }
    assert set(ev.COORD_SPACES) == {"absolute", "normalized"}
    assert set(ev.PAGE_KINDS) == {"page", "sheet"}


def test_dbapi_error_code_for_trigger_is_55000(world: World) -> None:
    """（迁移用例里也会验）触发器报的是 ``55000`` —— 不是 FK/唯一键的 23xxx。"""

    from sqlalchemy import event as sa_event

    from app.models.evidence import EVIDENCE_IMMUTABILITY_HANDLER

    sa_event.remove(Session, "before_flush", EVIDENCE_IMMUTABILITY_HANDLER)
    try:
        with session_for(world.tenant_a) as db:
            document = make_document(db, world.tenant_a, world.contract_a)
            revision = make_revision(db, document)
            db.commit()
            with pytest.raises(DBAPIError) as excinfo:
                db.execute(
                    text("UPDATE document_revisions SET mime_type = 'x' WHERE id = :id"),
                    {"id": str(revision.id)},
                )
            # psycopg2 的 ``pgcode`` 就是 SQLSTATE：55000 = object_not_in_prerequisite_state
            assert getattr(excinfo.value.orig, "pgcode", None) == "55000", excinfo.value.orig
            assert "evidence_immutable" in str(excinfo.value.orig)
            db.rollback()
    finally:
        ev.register_evidence_guards()


def test_page_delete_guard_uses_revision_chain(world: World) -> None:
    """页的 DELETE 归 ORM 守卫（可变族不装 DB 触发器）：父修订在 ⇒ 拒删。"""

    with session_for(world.tenant_a) as db:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document)
        page = make_page(db, revision, page_no=1)
        db.commit()
        db.delete(page)
        with pytest.raises(ev.EvidenceImmutableError):
            db.flush()
        db.rollback()


def test_canonical_fact_slot_key_resolves_null_inequality(world: World) -> None:
    """``slot_key`` NOT NULL 才能让 active 部分唯一真生效（唯一索引里 NULL 互不相等）。"""

    columns = {c.name: c for c in CanonicalFact.__table__.columns}
    assert columns["slot_key"].nullable is False
    assert columns["status"].nullable is False
    assert columns["superseded_by_fact_id"].nullable is True
    # ``selected_candidate_id`` 只挂复合 NO ACTION DEFERRED（无 SET NULL 的单列 FK）
    fk_names = {fk.name for fk in CanonicalFact.__table__.foreign_key_constraints}
    assert "fk_canonical_facts_selected_candidate_tenant" in fk_names
    single_fks = {
        fk.parent.name
        for fk in CanonicalFact.__table__.foreign_keys
        if len(fk.constraint.columns) == 1
    }
    assert "selected_candidate_id" not in single_fks
    assert "superseded_by_fact_id" not in single_fks
