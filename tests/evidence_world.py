# -*- coding: utf-8 -*-
"""E4.1 证据层测试的共享底座：schema 夹具、World 与建行 helper。

Task E4.1 的测试分两个文件（对应计划 §4 的提交 C1 与 C2）：

- ``tests/test_evidence_models.py``：10 张表契约 / 词表 / 唯一键 / 复合外键 / 租户隔离 /
  ORM 守卫 / **多页多值并存（验收硬指标）** / JSONB 默认值 / 源码方向守卫；
- ``tests/test_evidence_migration.py``：迁移幂等、结构等价、5 触发器边界、维护逃生口、
  加列幂等、**迁移不动既有 documents**、**零回填**、E1.1 drop 顺序、R6 引用探测。

本文件名不符合 ``pytest.ini`` 的 ``python_files``，因此不会被 pytest 收集（与
``tests/rule_lifecycle_world.py`` 同一模式）；两个测试文件直接
``from evidence_world import ...`` 复用同一套建 schema 逻辑，故都可单独运行。

**夹具策略**：``world`` 是 module 级夹具（一次 DROP SCHEMA + ``init_db()``，把几十秒的
建表/迁移开销摊薄）；因此本模块**不使用** conftest 的 ``migrated_db``（它会按用例
DROP SCHEMA）。跨租户用例直接用 ``world.tenant_a/tenant_b``，每个用例自建独立文档，
互不影响。

**安全闸门（必须早于任何 ``app.*`` 导入）**：独立脚本入口若只导出了 ``PG_PASSWORD``
而没有 ``DATABASE_URL``，Settings 会回落到 ``backend/.env`` 的 PG_DB（本地开发库），
随后的 DROP SCHEMA 会直接抹掉开发数据（真实事故）。
"""

from __future__ import annotations

import hashlib
import os
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

import pytest
from sqlalchemy import select, text

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.normpath(os.path.join(_TEST_DIR, "..", "backend"))
for _candidate in (_TEST_DIR, _BACKEND_DIR):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于任何 app.* 导入（独立脚本入口缺 _test DSN 时退出码 2）。
from db_safety import bind_test_database, require_test_database  # noqa: E402

bind_test_database()

from app.database import SessionLocal, bind_tenant, engine, init_db  # noqa: E402
from app.models import (  # noqa: E402
    CanonicalFact,
    Contract,
    Document,
    DocumentPage,
    DocumentRevision,
    EvidenceSpan,
    ExtractionNeed,
    ExtractionPlan,
    FactCandidate,
    OcrRun,
    RuleSet,
    RuleSetVersion,
    TableCell,
    TableRegion,
    Tenant,
)
from app.models import evidence as ev  # noqa: E402
from app.models import evidence as guards  # noqa: E402  (守卫与词表同模块)


#: "调用方没给" 与 "调用方显式给 None" 必须区分（bbox 与 bbox_source 的配对 CHECK 靠它取证）。
UNSET: object = object()


@dataclass(frozen=True)
class World:
    tenant_a: uuid.UUID
    tenant_b: uuid.UUID
    rule_set_a: uuid.UUID
    rule_set_b: uuid.UUID
    contract_a: uuid.UUID
    contract_b: uuid.UUID


@pytest.fixture(scope="module")
def world() -> World:
    """本模块独占 *_test 库：重建 schema 一次并准备两租户 + 规则集 + 合同。"""

    require_test_database(engine)  # 库名不以 _test 结尾一律拒绝重建（数据事故防护）
    engine.dispose()
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()
    init_db()

    with SessionLocal() as db:
        tenant_a = Tenant(name="证据租户 A", status="active")
        tenant_b = Tenant(name="证据租户 B", status="active")
        db.add_all([tenant_a, tenant_b])
        db.flush()

        rule_set_a = RuleSet(tenant_id=tenant_a.id, name=f"evidence-a-{uuid.uuid4().hex[:8]}")
        rule_set_b = RuleSet(tenant_id=tenant_b.id, name=f"evidence-b-{uuid.uuid4().hex[:8]}")
        db.add_all([rule_set_a, rule_set_b])
        db.flush()

        contract_a = Contract(
            tenant_id=tenant_a.id, rule_set_id=rule_set_a.id, contract_no=f"C-A-{uuid.uuid4().hex[:8]}"
        )
        contract_b = Contract(
            tenant_id=tenant_b.id, rule_set_id=rule_set_b.id, contract_no=f"C-B-{uuid.uuid4().hex[:8]}"
        )
        db.add_all([contract_a, contract_b])
        db.commit()
        return World(
            tenant_a=tenant_a.id,
            tenant_b=tenant_b.id,
            rule_set_a=rule_set_a.id,
            rule_set_b=rule_set_b.id,
            contract_a=contract_a.id,
            contract_b=contract_b.id,
        )


@pytest.fixture(autouse=True)
def _guards_registered():
    """每个用例前后都保证 ORM 守卫在岗（有用例会临时 event.remove 验证 DB 触发器）。"""

    guards.register_evidence_guards()
    yield
    guards.register_evidence_guards()


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def digest(*parts: object) -> str:
    return hashlib.sha256("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()


def session_for(tenant_id: uuid.UUID | None = None):
    """新会话；给定租户时绑定租户（ORM 查询自动加租户条件）。"""

    db = SessionLocal()
    if tenant_id is not None:
        bind_tenant(db, tenant_id)
    return db


# ============================================================================
# 建行 helper（只 flush，不 commit；由用例决定事务边界）
# ============================================================================


def make_rule_set(db, tenant_id: uuid.UUID, *, prefix: str = "ev") -> RuleSet:
    rule_set = RuleSet(tenant_id=tenant_id, name=f"{prefix}-{uuid.uuid4().hex[:12]}")
    db.add(rule_set)
    db.flush()
    return rule_set


def make_version(db, rule_set: RuleSet, *, version_no: int = 1, **kwargs) -> RuleSetVersion:
    """建一个 **draft** 版本（INSERT 守卫只允许 draft；本层不做状态迁移）。"""

    version = RuleSetVersion(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        version_no=version_no,
        content_hash=kwargs.pop("content_hash", digest("version", uuid.uuid4().hex)),
        status="draft",
        **kwargs,
    )
    db.add(version)
    db.flush()
    return version


def make_document(db, tenant_id: uuid.UUID, contract_id: uuid.UUID, **kwargs) -> Document:
    document = Document(
        tenant_id=tenant_id,
        contract_id=contract_id,
        file_name=kwargs.pop("file_name", f"doc-{uuid.uuid4().hex[:8]}.pdf"),
        file_path=kwargs.pop("file_path", f"/tmp/{uuid.uuid4().hex[:8]}.pdf"),
        file_type=kwargs.pop("file_type", "pdf"),
        **kwargs,
    )
    db.add(document)
    db.flush()
    return document


def make_revision(
    db,
    document: Document,
    *,
    revision_no: int = 1,
    content_hash: str | None = None,
    page_count: int = 0,
    **kwargs,
) -> DocumentRevision:
    revision = DocumentRevision(
        tenant_id=document.tenant_id,
        document_id=document.id,
        revision_no=revision_no,
        content_hash=content_hash or digest("revision", uuid.uuid4().hex),
        page_count=page_count,
        **kwargs,
    )
    db.add(revision)
    db.flush()
    return revision


def make_page(
    db,
    revision: DocumentRevision,
    *,
    page_no: int = 1,
    page_kind: str = "page",
    sheet_name: str | None = None,
    render_kind: str = "text_layer",
    image_ref: str | None = None,
    **kwargs,
) -> DocumentPage:
    page = DocumentPage(
        tenant_id=revision.tenant_id,
        revision_id=revision.id,
        page_no=page_no,
        page_kind=page_kind,
        sheet_name=sheet_name,
        render_kind=render_kind,
        image_ref=image_ref,
        **kwargs,
    )
    db.add(page)
    db.flush()
    return page


def make_run(
    db,
    document: Document,
    revision: DocumentRevision,
    *,
    run_kind: str = "scanned_ocr",
    status: str = "done",
    **kwargs,
) -> OcrRun:
    run = OcrRun(
        tenant_id=document.tenant_id,
        document_id=document.id,
        revision_id=revision.id,
        run_kind=run_kind,
        status=status,
        **kwargs,
    )
    db.add(run)
    db.flush()
    return run


def make_span(
    db,
    revision: DocumentRevision,
    page: DocumentPage,
    *,
    run: OcrRun | None = None,
    kind: str = "line",
    ordinal: int = 0,
    body: str = "申报总价 CNY 120,000.00",
    bbox: tuple[float, float, float, float] | None = None,
    bbox_source: object = UNSET,
    **kwargs,
) -> EvidenceSpan:
    if bbox_source is UNSET:
        bbox_source = "rapidocr" if bbox is not None else None
    left, top, right, bottom = bbox if bbox is not None else (None, None, None, None)
    span = EvidenceSpan(
        tenant_id=revision.tenant_id,
        revision_id=revision.id,
        page_id=page.id,
        page_no=page.page_no,
        ocr_run_id=run.id if run is not None else None,
        kind=kind,
        ordinal=ordinal,
        text=body,
        text_sha256=ev.sha256_text(body),
        bbox_left=left,
        bbox_top=top,
        bbox_right=right,
        bbox_bottom=bottom,
        bbox_source=bbox_source,
        span_fingerprint=ev.span_fingerprint(
            revision_id=revision.id,
            page_no=page.page_no,
            kind=kind,
            ordinal=ordinal,
            text_sha256=ev.sha256_text(body),
        ),
        **kwargs,
    )
    db.add(span)
    db.flush()
    return span


def make_region(
    db,
    revision: DocumentRevision,
    page: DocumentPage,
    *,
    run: OcrRun | None = None,
    row_count: int = 2,
    col_count: int = 2,
    sheet_name: str | None = None,
    page_kind: str | None = None,
    **kwargs,
) -> TableRegion:
    region = TableRegion(
        tenant_id=revision.tenant_id,
        revision_id=revision.id,
        page_id=page.id,
        page_no=page.page_no,
        ocr_run_id=run.id if run is not None else None,
        page_kind=page_kind or page.page_kind,
        sheet_name=sheet_name if sheet_name is not None else page.sheet_name,
        row_count=row_count,
        col_count=col_count,
        region_fingerprint=ev.region_fingerprint(
            revision_id=revision.id,
            page_no=page.page_no,
            row_count=row_count,
            col_count=col_count,
            sheet_name=sheet_name if sheet_name is not None else page.sheet_name,
        ),
        **kwargs,
    )
    db.add(region)
    db.flush()
    return region


def make_cell(
    db,
    region: TableRegion,
    *,
    row_index: int = 0,
    col_index: int = 0,
    row_span: int = 1,
    col_span: int = 1,
    body: str = "价税合计",
    **kwargs,
) -> TableCell:
    cell = TableCell(
        tenant_id=region.tenant_id,
        region_id=region.id,
        row_index=row_index,
        col_index=col_index,
        row_span=row_span,
        col_span=col_span,
        text=body,
        text_sha256=ev.sha256_text(body),
        **kwargs,
    )
    db.add(cell)
    db.flush()
    return cell


def make_plan(
    db,
    version: RuleSetVersion,
    *,
    review_task_id: uuid.UUID | None = None,
    schema_version: str = "1.0",
    planner_version: str = "evidence_planner/1",
    **kwargs,
) -> ExtractionPlan:
    plan = ExtractionPlan(
        tenant_id=version.tenant_id,
        rule_set_version_id=version.id,
        review_task_id=review_task_id,
        schema_version=schema_version,
        planner_version=planner_version,
        **kwargs,
    )
    db.add(plan)
    db.flush()
    return plan


def make_need(
    db, plan: ExtractionPlan, *, need_key: str | None = None, **kwargs
) -> ExtractionNeed:
    need = ExtractionNeed(
        tenant_id=plan.tenant_id,
        plan_id=plan.id,
        need_key=need_key or f"need.{uuid.uuid4().hex[:10]}",
        semantic_query=kwargs.pop("semantic_query", "找出该单据的价税合计金额与币种"),
        **kwargs,
    )
    db.add(need)
    db.flush()
    return need


def make_candidate(
    db,
    document: Document,
    revision: DocumentRevision,
    run: OcrRun,
    *,
    field_key: str = "价税合计",
    page_no: int | None = 1,
    sheet_name: str | None = None,
    body: str = "CNY 120,000.00",
    normalized_value=None,
    status: str = "present",
    need: ExtractionNeed | None = None,
    **kwargs,
) -> FactCandidate:
    candidate = FactCandidate(
        tenant_id=document.tenant_id,
        document_id=document.id,
        revision_id=revision.id,
        ocr_run_id=run.id,
        need_id=need.id if need is not None else None,
        field_key=field_key,
        raw_text=body,
        normalized_value=normalized_value,
        status=status,
        page_no=page_no,
        sheet_name=sheet_name,
        origin=kwargs.pop("origin", "llm_field_extract"),
        candidate_fingerprint=kwargs.pop(
            "candidate_fingerprint",
            ev.candidate_fingerprint(
                field_key=field_key,
                page_no=page_no,
                sheet_name=sheet_name,
                raw_text=body,
                normalized_value=normalized_value,
                status=status,
            ),
        ),
        **kwargs,
    )
    db.add(candidate)
    db.flush()
    return candidate


def make_canonical(
    db,
    document: Document,
    *,
    field_key: str = "价税合计",
    slot_key: str | None = None,
    status: str = "present",
    selected: FactCandidate | None = None,
    **kwargs,
) -> CanonicalFact:
    fact = CanonicalFact(
        tenant_id=document.tenant_id,
        document_id=document.id,
        field_key=field_key,
        slot_key=slot_key or f"{field_key}@document",
        status=status,
        selected_candidate_id=selected.id if selected is not None else None,
        raw_text=kwargs.pop("raw_text", selected.raw_text if selected is not None else None),
        normalized_value=kwargs.pop(
            "normalized_value", selected.normalized_value if selected is not None else None
        ),
        **kwargs,
    )
    db.add(fact)
    db.flush()
    return fact


def make_full_evidence_graph(db, document: Document) -> dict[str, uuid.UUID]:
    """把 10 张证据表全部填一行，返回 ``表名 -> 行 id``（供级联清理用例复用）。"""

    revision = make_revision(db, document, page_count=2)
    page1 = make_page(db, revision, page_no=1)
    page2 = make_page(db, revision, page_no=2)
    run = make_run(db, document, revision)
    span = make_span(db, revision, page1, run=run, bbox=(10.0, 20.0, 110.0, 36.0))
    region = make_region(db, revision, page1, run=run)
    cell = make_cell(db, region)
    # 每次一份**新**规则集：``(rule_set_id, version_no)`` 唯一，复用会让用例互相污染
    version = make_version(db, make_rule_set(db, document.tenant_id, prefix="graph"))
    plan = make_plan(db, version)
    need = make_need(db, plan)
    candidate = make_candidate(db, document, revision, run, need=need)
    fact = make_canonical(db, document, selected=candidate, plan_id=plan.id, need_id=need.id)
    return {
        "document_revisions": revision.id,
        "document_pages": page1.id,
        "ocr_runs": run.id,
        "evidence_spans": span.id,
        "table_regions": region.id,
        "table_cells": cell.id,
        "extraction_plans": plan.id,
        "extraction_needs": need.id,
        "fact_candidates": candidate.id,
        "canonical_facts": fact.id,
        "_page2": page2.id,
        "_version": version.id,
    }
