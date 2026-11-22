# -*- coding: utf-8 -*-
"""Task E4.4 验收测试：存量文档证据回填（C1–C3）。

覆盖计划 §5 的数组：

- **C1 纯函数**：内容身份是 scheme 摘要（不是文件字节、文件缺失也稳定）、金样三分页
  （scanned 2 页 / image 1 页 / native·docx·long 回落容器）、拒绝页号有洞或非整数、
  拒绝 layout 块拼接 ≠ 文本、``split_legacy_lines`` 逐字节、内部注解后缀**从生产者 AST 实测**、
  幂等键 ≤64 且对载荷敏感；
- **C2 单文档**：建修订+页+run+span+候选；**不伪造**（bbox 四值/来源/置信度全 NULL、
  文档级置信度不下放、``source_span_ids==[]``）；指纹与 ``persist_spans`` 同式；
  空行不落 span 但参与编号；``__ocr_raw`` 走 ``legacy_filename_override``；
  aliases/source 落 normalization；空值与内部键不造候选、**零 ``CanonicalFact``**；
  ``has_stamp`` 三态；**不调用** ``project_document``；旧列七字段逐字节相等 + 标记列 ``{}``；
  不新增页图；run.stats **没有** ``quality``；``off``/Kill Switch 拒绝且零写入；
  二次纯重放同 run 零新增；字段变更落新 run（只新增候选行）；陈旧 ``running`` 恢复后续跑；
  未知分页 ⇒ ``page_count=0`` + 容器页；可证分页 ⇒ 真实页号；跳过已有修订的文档；
- **C3 批量/CLI**：keyset 两批不重不漏且报游标、跳过已有修订、重跑完全幂等、
  dry-run 只报数不写、``off`` 批次级拒绝、CLI 默认 dry-run/去密/安全拒绝；
- **源码守卫**：旧列名只出现在声明的只读函数里（含属性赋值禁令）、不碰标记列、
  不构造 ``CanonicalFact``、不 import 质量门与旧写路径。

数据与安全：``world`` 夹具独占 ``*_test`` 库（``tests/db_safety`` 闸门）；桩化开关快照，
**不联网、不读真 LLM/OCR、不碰真 Neo4j**。
"""

from __future__ import annotations

import argparse
import ast
import copy
import importlib.util
import json
import os
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import func, select, text

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.normpath(os.path.join(_TEST_DIR, "..", "backend"))
_REPO_ROOT = os.path.normpath(os.path.join(_TEST_DIR, ".."))
for _candidate in (_TEST_DIR, _BACKEND_DIR):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

from db_safety import bind_test_database  # noqa: E402

bind_test_database()  # 必须早于任何 app.* 导入（缺 _test DSN 时退出码 2）

from evidence_world import (  # noqa: E402
    World,
    make_document,
    make_page,
    make_revision,
    make_run,
    session_for,
    world,  # noqa: F401  (module 级夹具由 pytest 发现)
)
from sqlalchemy.orm import Session  # noqa: E402

from app.models import (  # noqa: E402
    CanonicalFact,
    Contract,
    Document,
    DocumentPage,
    DocumentRevision,
    EvidenceSpan,
    FactCandidate,
    OcrRun,
)
from app.models import evidence as ev  # noqa: E402
from app.services import evidence_backfill as bf  # noqa: E402
from app.services import evidence_ingest_service as ingest  # noqa: E402
from app.services import evidence_projection as proj  # noqa: E402

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

FIXTURE_PATH = Path(_TEST_DIR) / "fixtures" / "ocr_legacy_reference.json"
BACKFILL_PATH = Path(_BACKEND_DIR) / "app" / "services" / "evidence_backfill.py"
MODE = "shadow"

_SEVEN_COLUMNS = (
    "ocr_status, has_stamp, ocr_confidence, ocr_text, ocr_layout, extracted_fields, "
    "evidence_projection"
)


# ============================================================================
# 夹具与 helper
# ============================================================================


def _flags(mode: str = MODE, *, kill_switch: bool = False) -> dict:
    """任务启动快照（E0.3 嵌套形态）：模式**只**从这里来。"""

    return {
        "snapshot_version": 1,
        "global": {"kill_switch": bool(kill_switch), "allow_full_on": True},
        "flags": {"evidence.v2_mode": {"effective": mode, "mode": mode}},
    }


@pytest.fixture
def shadow_snapshot(monkeypatch):
    """把"任务启动快照"桩成 shadow（测试绝不依赖全局设置开关）。"""

    def _capture(db, tenant_id, stage, **kwargs):
        return _flags(MODE), "legacy-v1"

    monkeypatch.setattr(bf, "capture_task_context", _capture)
    return _flags(MODE)


def _fixture_cases() -> dict[str, dict]:
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    return {case["case"]: case for case in payload["cases"]}


def _row(case: dict) -> dict:
    return case["documents_row"]


def _new_contract(db: Session, world: World, *, tenant_id: uuid.UUID | None = None) -> Contract:
    contract = Contract(
        tenant_id=tenant_id or world.tenant_a,
        rule_set_id=world.rule_set_a if (tenant_id or world.tenant_a) == world.tenant_a else world.rule_set_b,
        contract_no=f"C-E44-{uuid.uuid4().hex[:8]}",
    )
    db.add(contract)
    db.flush()
    return contract


def _legacy_document(
    db: Session,
    world: World,
    *,
    text_body: str = "",
    fields: dict | None = None,
    layout: dict | None = None,
    confidence: float | None = None,
    has_stamp: bool | None = None,
    file_type: str = "pdf",
    contract_id: uuid.UUID | None = None,
    **kwargs,
) -> Document:
    """建一个"存量"文档（旧列有内容、零 V2 证据行）。"""

    document = make_document(
        db,
        kwargs.pop("tenant_id", world.tenant_a),
        contract_id or world.contract_a,
        file_type=file_type,
        **kwargs,
    )
    document.ocr_text = text_body
    document.ocr_layout = {} if layout is None else layout
    document.extracted_fields = {} if fields is None else fields
    document.ocr_confidence = confidence
    document.has_stamp = has_stamp
    db.flush()
    return document


def _seven(db: Session, document: Document) -> dict:
    """原始 SQL 读七个字段（六个旧列 + 标记列），用于逐字节比对。"""

    return dict(
        db.execute(
            text(f"SELECT {_SEVEN_COLUMNS} FROM documents WHERE id = :id"),
            {"id": str(document.id)},
        ).mappings().one()
    )


def _count(db: Session, stmt) -> int:
    return int(db.execute(stmt).scalar() or 0)


def _evidence_counts(db: Session, document: Document) -> dict[str, int]:
    revisions = select(DocumentRevision.id).where(DocumentRevision.document_id == document.id)
    return {
        "document_revisions": _count(
            db,
            select(func.count()).select_from(DocumentRevision).where(
                DocumentRevision.document_id == document.id
            ),
        ),
        "document_pages": _count(
            db,
            select(func.count()).select_from(DocumentPage).where(
                DocumentPage.revision_id.in_(revisions)
            ),
        ),
        "ocr_runs": _count(
            db,
            select(func.count()).select_from(OcrRun).where(OcrRun.document_id == document.id),
        ),
        "evidence_spans": _count(
            db,
            select(func.count()).select_from(EvidenceSpan).where(
                EvidenceSpan.revision_id.in_(revisions)
            ),
        ),
        "fact_candidates": _count(
            db,
            select(func.count()).select_from(FactCandidate).where(
                FactCandidate.document_id == document.id
            ),
        ),
        "canonical_facts": _count(
            db,
            select(func.count()).select_from(CanonicalFact).where(
                CanonicalFact.document_id == document.id
            ),
        ),
    }


def _revision_of(db: Session, document: Document) -> DocumentRevision:
    return db.execute(
        select(DocumentRevision).where(DocumentRevision.document_id == document.id)
    ).scalars().one()


def _run_of(db: Session, document: Document) -> OcrRun:
    return db.execute(
        select(OcrRun).where(OcrRun.document_id == document.id)
    ).scalars().one()


def _pages_of(db: Session, revision: DocumentRevision) -> list[DocumentPage]:
    return list(
        db.execute(
            select(DocumentPage)
            .where(DocumentPage.revision_id == revision.id)
            .order_by(DocumentPage.page_no)
        ).scalars()
    )


def _spans_of(db: Session, revision: DocumentRevision) -> list[EvidenceSpan]:
    return list(
        db.execute(
            select(EvidenceSpan)
            .where(EvidenceSpan.revision_id == revision.id)
            .order_by(EvidenceSpan.page_no, EvidenceSpan.ordinal)
        ).scalars()
    )


def _candidates_of(db: Session, document: Document) -> list[FactCandidate]:
    return list(
        db.execute(
            select(FactCandidate)
            .where(FactCandidate.document_id == document.id)
            .order_by(FactCandidate.field_key)
        ).scalars()
    )


# ============================================================================
# C1：纯函数
# ============================================================================


def test_c1_content_hash_is_scheme_digest_not_file_bytes() -> None:
    """内容身份＝旧文本的 scheme 摘要：与文件字节无关、文件缺失也稳定。"""

    expected = ev.sha256_spec(
        {"scheme": bf.LEGACY_PROJECTION_SCHEME, "ocr_text_sha256": ev.sha256_text("甲\n乙")}
    )
    assert bf.legacy_content_hash("甲\n乙") == expected
    assert bf.legacy_content_hash(None) == bf.legacy_content_hash("")
    assert bf.legacy_content_hash("甲\n乙") != bf.legacy_content_hash("甲\n丙")
    # 不是文件字节哈希（16 进制同形但不是 sha256_file 的取值口径）
    assert len(bf.legacy_content_hash("甲")) == 64
    assert bf.legacy_content_hash("甲") != ev.sha256_text("甲")


def test_c1_golden_pagination_three_way() -> None:
    """金样（真实形态）：scanned 2 页 / image 1 页可证；native·docx·long 回落容器。"""

    expected_axis = {
        "scanned_pdf": (bf.PAGE_AXIS_PAGES, 2),
        "image": (bf.PAGE_AXIS_PAGES, 1),
        "native_pdf": (bf.PAGE_AXIS_UNKNOWN, 0),
        "docx": (bf.PAGE_AXIS_UNKNOWN, 0),
        "long_pdf": (bf.PAGE_AXIS_UNKNOWN, 0),
    }
    cases = _fixture_cases()
    for name, (axis, page_count) in expected_axis.items():
        row = _row(cases[name])
        plan = bf.plan_legacy_pages(row["ocr_layout"], row["ocr_text"])
        assert (plan.page_axis, plan.page_count) == (axis, page_count), name
        if axis == bf.PAGE_AXIS_PAGES:
            assert plan.page_numbers == tuple(range(1, page_count + 1))
            joined = "\n".join("\n".join(page.lines) for page in plan.pages)
            assert joined == row["ocr_text"], name
        else:
            assert plan.page_numbers == (bf.CONTAINER_PAGE_NO,)
            assert plan.pages[0].container is True
            assert list(plan.pages[0].lines) == row["ocr_text"].split("\n")


@pytest.mark.parametrize(
    "layout",
    [
        {"pages": [{"page": 1, "lines": [{"text": "a"}]}, {"page": 3, "lines": [{"text": "b"}]}]},
        {"pages": [{"page": 1, "lines": [{"text": "a"}]}, {"page": 1, "lines": [{"text": "b"}]}]},
        {"pages": [{"page": 0, "lines": [{"text": "a"}]}]},
        {"pages": [{"page": "1", "lines": [{"text": "a"}]}]},
        {"pages": [{"page": True, "lines": [{"text": "a"}]}]},
        {"pages": [{"page": 1, "lines": [{"text": 1}]}]},
        {"pages": [{"page": 1, "lines": "a"}]},
        {"pages": []},
        {},
        {"pages": [{"page": 1}]},
        {"lines": [{"text": "a"}]},
        "not-a-mapping",
    ],
)
def test_c1_rejects_page_numbers_with_holes_or_invalid_shape(layout) -> None:
    """形状不合法（页号有洞/非整数/非正/行文本非 str/非 pages 结构）⇒ 一律"未知"。"""

    plan = bf.plan_legacy_pages(layout, "a")
    assert (plan.page_axis, plan.page_count) == (bf.PAGE_AXIS_UNKNOWN, 0)
    assert plan.pages[0].container is True
    assert plan.pages[0].lines == ("a",)


def test_c1_rejects_layout_join_not_equal_text() -> None:
    """拼接逐字节 ≠ 文本 ⇒ 不分页（**不猜**页边界）。"""

    layout = {
        "pages": [
            {"page": 1, "lines": [{"text": "a"}]},
            {"page": 2, "lines": [{"text": "b"}]},
        ]
    }
    assert bf.plan_legacy_pages(layout, "a\nb").page_axis == bf.PAGE_AXIS_PAGES
    for wrong in ("a\nb\n", "a\nc", "a", "a\nb\nc", ""):
        plan = bf.plan_legacy_pages(layout, wrong)
        assert plan.page_axis == bf.PAGE_AXIS_UNKNOWN, wrong
        assert plan.page_count == 0
    # 页内换行：只要字节相等就算可证（行的文本逐字来自 layout）
    inline = {"pages": [{"page": 1, "lines": [{"text": "a\nb"}]}]}
    assert bf.plan_legacy_pages(inline, "a\nb").page_axis == bf.PAGE_AXIS_PAGES


def test_c1_split_legacy_lines_byte_exact() -> None:
    """逐字节切分：不 strip、保留 ``\\r``、保留首尾空行、空文本是一行空串。"""

    assert bf.split_legacy_lines("a\n\nb") == ["a", "", "b"]
    assert bf.split_legacy_lines("a\r\nb") == ["a\r", "b"]
    assert bf.split_legacy_lines("a\n") == ["a", ""]
    assert bf.split_legacy_lines("\na") == ["", "a"]
    assert bf.split_legacy_lines("") == [""]
    assert bf.split_legacy_lines(None) == [""]
    assert bf.split_legacy_lines(" 文本 ") == [" 文本 "]


def test_c1_empty_lines_are_numbered_but_not_stored() -> None:
    """空行参与编号（ordinal 用行下标）但不落 span ⇒ 重跑同序号。"""

    plan = bf.plan_legacy_pages({}, "a\n\nb\n")
    assert plan.pages[0].lines == ("a", "", "b", "")
    specs = bf.legacy_line_spans(plan)
    assert [(spec.ordinal, spec.text) for spec in specs] == [(0, "a"), (2, "b")]


def test_c1_internal_keys_are_not_fields() -> None:
    """内部键（注解后缀 / ``__`` 前缀 / 空键）不是字段；文档类型推断结果不当字段。"""

    for key in (
        "合同号__aliases",
        "合同号__ocr_raw",
        "合同号__source",
        "__inferred_doc_type__",
        "__anything",
        "",
        None,
        3,
    ):
        assert bf.is_internal_field_key(key) is True, key
    for key in ("合同号", "价税合计", "has_stamp", "备注__x"):
        assert bf.is_internal_field_key(key) is False, key
    assert bf.LEGACY_INTERNAL_FIELD_KEYS == (proj.INFERRED_DOC_TYPE_KEY,)


def _measured_subscript_suffixes(path: Path) -> tuple[str, ...]:
    """从生产者 AST 实测"字典键位置"的 f-string 注解后缀（按源码位置排序，不手抄）。"""

    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[tuple[int, int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Subscript) or not isinstance(node.slice, ast.JoinedStr):
            continue
        parts = node.slice.values
        if len(parts) != 2 or not isinstance(parts[0], ast.FormattedValue):
            continue
        tail = parts[1]
        if isinstance(tail, ast.Constant) and isinstance(tail.value, str) and tail.value:
            found.append((node.lineno, node.col_offset, tail.value))
    return tuple(value for _, _, value in sorted(found))


def _measured_subscript_literals(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.slice.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Subscript)
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, str)
        and node.slice.value.startswith("__")
    }


def test_c1_annotation_suffixes_measured_from_producer_ast() -> None:
    """注解后缀/内部键由**生产者源码实测**（不是手抄的常量）。"""

    producer = Path(_BACKEND_DIR) / "app" / "services" / "field_extraction_service.py"
    assert _measured_subscript_suffixes(producer) == bf.LEGACY_FIELD_SUFFIXES
    assert bf.LEGACY_FIELD_SUFFIXES == ("__aliases", "__ocr_raw", "__source")
    measured_internal: set[str] = set()
    for relative in ("app/ocr_client.py", "app/services/ocr_service.py", "app/services/contract_service.py"):
        measured_internal |= _measured_subscript_literals(Path(_BACKEND_DIR) / relative)
    assert measured_internal == set(bf.LEGACY_INTERNAL_FIELD_KEYS)


def test_c1_idempotency_key_within_column_and_payload_sensitive() -> None:
    """幂等键 ≤64 且对"文本/字段/印章"任一变化敏感（E4.2 已因超列宽踩过 DataError）。"""

    document_id = uuid.uuid4()
    base = {"text": "甲\n乙", "fields": {"价税合计": 1.0}, "has_stamp": True}
    key = bf.backfill_idempotency_key(document_id, base)
    assert key.startswith("lbp:") and len(key) == 45 <= bf.IDEMPOTENCY_KEY_MAX_LENGTH
    assert bf.backfill_idempotency_key(uuid.uuid4(), base) != key
    assert bf.backfill_idempotency_key(document_id, {**base, "text": "甲\n丙"}) != key
    assert bf.backfill_idempotency_key(document_id, {**base, "fields": {"价税合计": 2.0}}) != key
    assert bf.backfill_idempotency_key(document_id, {**base, "has_stamp": False}) != key
    # 键序不影响摘要（canonical_json 排序）
    assert bf.fields_digest({"a": 1, "b": 2}) == bf.fields_digest({"b": 2, "a": 1})
    # 注解伴随键的变化也会落新载荷摘要（别名变化不被静默忽略）
    assert bf.fields_digest({"合同号": "X", "合同号__aliases": ["X"]}) != bf.fields_digest(
        {"合同号": "X", "合同号__aliases": ["X", "Y"]}
    )
    assert bf.fields_digest({"__inferred_doc_type__": "发票"}) == bf.fields_digest({})


# ============================================================================
# C2：单文档回填
# ============================================================================


def test_c2_creates_revision_pages_run_spans_candidates(world: World) -> None:
    """四层都落地：修订（legacy_projection）+ 容器页 + done run + span + 文档级候选。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(
            db, world, text_body="第一行\n第二行", fields={"价税合计": 100.0}, has_stamp=True
        )
        outcome = bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        assert outcome.status == bf.STATUS_BACKFILLED and outcome.resumed is False
        assert outcome.pages == 1 and outcome.spans == 2 and outcome.candidates == 2
        revision = _revision_of(db, document)
        assert revision.ingest_source == bf.LEGACY_PROJECTION
        assert revision.content_hash == bf.legacy_content_hash("第一行\n第二行")
        assert revision.page_count == 0  # 没有 layout ⇒ 页轴未知
        assert revision.byte_size is None  # 内容身份不是文件字节 ⇒ 不声明字节数
        page = _pages_of(db, revision)[0]
        assert page.page_no == bf.CONTAINER_PAGE_NO and page.quality.get("container") is True
        assert page.ingest_status == "done" and int(page.attempt_count) >= 1
        run = _run_of(db, document)
        assert run.run_kind == bf.LEGACY_PROJECTION and run.status == "done"
        assert run.idempotency_key == bf.backfill_idempotency_key(
            document.id,
            {"text": "第一行\n第二行", "fields": {"价税合计": 100.0}, "has_stamp": True},
        )
        assert [span.text for span in _spans_of(db, revision)] == ["第一行", "第二行"]
        candidates = _candidates_of(db, document)
        assert [candidate.field_key for candidate in candidates] == ["has_stamp", "价税合计"]
        assert outcome.run_id == run.id and outcome.revision_id == revision.id
    finally:
        db.close()


def test_c2_no_fabricated_geometry_or_confidence(world: World) -> None:
    """**不伪造**：bbox 四值/来源/字段级置信度全 NULL；页尺寸/单位如实留空。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(
            db,
            world,
            text_body="价税合计：CNY 1,000.00",
            fields={"价税合计": 1000.0},
            confidence=0.99,
            has_stamp=True,
        )
        bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        revision = _revision_of(db, document)
        for span in _spans_of(db, revision):
            assert span.bbox_left is None and span.bbox_top is None
            assert span.bbox_right is None and span.bbox_bottom is None
            assert span.bbox_source is None, "未知坐标绝不给来源"
            assert span.confidence is None, "未知置信度绝不下放"
            assert span.coord_space == "absolute"
        for candidate in _candidates_of(db, document):
            assert candidate.confidence is None
            assert candidate.source_span_ids == []
            assert candidate.currency is None and candidate.unit is None
        page = _pages_of(db, revision)[0]
        assert page.width is None and page.height is None
        assert page.render_kind == "text_layer" and page.image_ref is None
        assert page.quality.get("unit") == bf.LEGACY_PAGE_UNIT
    finally:
        db.close()


def test_c2_span_fingerprints_match_persist_spans_formula(world: World) -> None:
    """指纹与 ``persist_spans`` 同式；重复行不同指纹；空行跳过但编号不塌。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(db, world, text_body="重复\n\n重复\n独有")
        bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        revision = _revision_of(db, document)
        spans = _spans_of(db, revision)
        assert [(span.ordinal, span.text) for span in spans] == [
            (0, "重复"),
            (2, "重复"),
            (3, "独有"),
        ]
        for span in spans:
            expected = ev.span_fingerprint(
                revision_id=revision.id,
                page_no=span.page_no,
                kind="line",
                ordinal=span.ordinal,
                text_sha256=ev.sha256_text(span.text),
            )
            assert span.span_fingerprint == expected
            assert span.kind == "line"
        assert len({span.span_fingerprint for span in spans}) == 3
    finally:
        db.close()


def test_c2_candidates_are_document_level_present_legacy_projection(world: World) -> None:
    """候选是文档级（``page_no=None``）、``present``、``legacy_projection``、无 span 引用。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(db, world, text_body="a", fields={"合同号": "X"})
        bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        candidate = _candidates_of(db, document)[0]
        assert candidate.page_no is None and candidate.sheet_name is None
        assert candidate.status == "present" and candidate.origin == bf.LEGACY_PROJECTION
        assert candidate.raw_text == "X" and candidate.normalized_value == "X"
        assert candidate.normalization == {
            "converter": bf.LEGACY_PROJECTION,
            "replayable": True,
        }
        assert candidate.fact_type is None, "类型不猜"
    finally:
        db.close()


def test_c2_document_confidence_never_downgraded(world: World) -> None:
    """文档级置信度只进 ``run.stats``（标 ``confidence_scope=document``），绝不落字段级。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(
            db, world, text_body="a", fields={"合同号": "X"}, confidence=0.99, has_stamp=False
        )
        bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        run = _run_of(db, document)
        assert run.stats["document_confidence"] == 0.99
        assert run.stats["confidence_scope"] == "document"
        revision = _revision_of(db, document)
        assert all(span.confidence is None for span in _spans_of(db, revision))
        assert all(candidate.confidence is None for candidate in _candidates_of(db, document))
    finally:
        db.close()


def test_c2_ocr_raw_uses_filename_override_normalization(world: World) -> None:
    """``__ocr_raw``：``raw_text`` 用被覆盖的 OCR 原值，归一化不可重放。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(
            db,
            world,
            fields={
                "合同号": "24HCSP000000999",
                "合同号__ocr_raw": "24HCSP000000123",
                "合同号__source": "filename_override",
            },
        )
        bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        candidate = _candidates_of(db, document)[0]
        assert candidate.field_key == "合同号"
        assert candidate.raw_text == "24HCSP000000123"
        assert candidate.normalized_value == "24HCSP000000999"
        assert candidate.normalization == {
            "converter": bf.LEGACY_OVERRIDE_CONVERTER,
            "replayable": False,
            "source": "filename_override",
        }
    finally:
        db.close()


def test_c2_aliases_land_in_normalization_not_as_field(world: World) -> None:
    """``__aliases`` 落 normalization，**不**当字段、不新增候选。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(
            db,
            world,
            fields={"合同号": "24HCSP000000999", "合同号__aliases": ["24HCSP000000999", "24HCSP000000123"]},
        )
        bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        candidates = _candidates_of(db, document)
        assert [candidate.field_key for candidate in candidates] == ["合同号"]
        assert candidates[0].normalization["aliases"] == ["24HCSP000000999", "24HCSP000000123"]
        run = _run_of(db, document)
        assert run.stats["field_counts"]["internal_keys"] == 1
    finally:
        db.close()


def test_c2_blank_and_internal_keys_make_no_candidates(world: World) -> None:
    """空值/缺键/内部键不造候选；**零 CanonicalFact**；没有 ``absent``/``not_found``。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(
            db,
            world,
            text_body="a",
            fields={
                "空字段": None,
                "空白": "   ",
                "有值": "v",
                "合同号__source": "filename_override",
                proj.INFERRED_DOC_TYPE_KEY: "增值税发票",
            },
        )
        bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        candidates = _candidates_of(db, document)
        assert [candidate.field_key for candidate in candidates] == ["有值"]
        assert all(
            candidate.status not in ("absent", "not_found") for candidate in candidates
        )
        counts = _evidence_counts(db, document)
        assert counts["canonical_facts"] == 0
        run = _run_of(db, document)
        assert run.stats["field_counts"] == {
            "keys": 5,
            "candidate_keys": 1,
            "empty_values": 2,
            "internal_keys": 2,
        }
        assert run.stats["inferred_doc_type"] == "增值税发票"
        assert run.stats["missing_key_semantics"] == bf.LEGACY_MISSING_KEY_SEMANTICS
        assert bf.LEGACY_MISSING_KEY_SEMANTICS == "not_found"
    finally:
        db.close()


@pytest.mark.parametrize(
    "has_stamp, expected_raw, expected_value",
    [(True, "true", True), (False, "false", False)],
)
def test_c2_has_stamp_true_and_false_are_backfilled(
    world: World, has_stamp: bool, expected_raw: str, expected_value: bool
) -> None:
    """``has_stamp`` 是布尔列 ⇒ 类型是已知事实；``False`` 也必须落库。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(db, world, fields={"合同号": "X"}, has_stamp=has_stamp)
        bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        candidate = next(
            item
            for item in _candidates_of(db, document)
            if item.field_key == proj.HAS_STAMP_FIELD_KEY
        )
        assert candidate.raw_text == expected_raw
        assert candidate.normalized_value == expected_value
        assert candidate.fact_type == "boolean"
    finally:
        db.close()


def test_c2_has_stamp_none_makes_no_candidate(world: World) -> None:
    """``has_stamp=None``（不知道）不造候选。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(db, world, fields={"合同号": "X"}, has_stamp=None)
        bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        assert [candidate.field_key for candidate in _candidates_of(db, document)] == ["合同号"]
    finally:
        db.close()


def test_c2_never_calls_project_document(world: World, monkeypatch) -> None:
    """把 ``project_document`` 换成 raise 桩，回填**仍应成功**（证明根本没调用）。"""

    import unittest.mock as mock

    def _boom(*args, **kwargs):
        raise AssertionError("回填不得调用 project_document")

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(
            db, world, text_body="a\nb", fields={"合同号": "X"}, has_stamp=True
        )
        with mock.patch.object(proj, "project_document", _boom), mock.patch.object(
            ingest, "finish_ingest", _boom
        ), mock.patch.object(ingest, "apply_document_ocr_status", _boom), mock.patch.object(
            ingest, "ingest_page_material", _boom
        ):
            outcome = bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        assert outcome.status == bf.STATUS_BACKFILLED
        assert _evidence_counts(db, document)["evidence_spans"] == 2
    finally:
        db.close()


def test_c2_legacy_row_snapshot_unchanged_and_marker_empty(world: World) -> None:
    """④① 旧列七字段逐字节相等 + 标记列保持 ``{}``。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(
            db,
            world,
            text_body="a\n\nb",
            fields={"合同号": "X", "空字段": None},
            layout={"pages": [{"page": 1, "lines": [{"text": "a"}, {"text": "\n"}]}]},
            confidence=0.42,
            has_stamp=False,
        )
        before = _seven(db, document)
        before_snapshot = proj.legacy_row_snapshot(db, document)
        assert before["evidence_projection"] == {}
        bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        db.expire_all()
        after = _seven(db, document)
        after_snapshot = proj.legacy_row_snapshot(db, document)
        for column in before:
            assert json.dumps(before[column], sort_keys=True, default=str) == json.dumps(
                after[column], sort_keys=True, default=str
            ), column
        assert after["evidence_projection"] == {}
        # 与证据族自己的原始 SQL 快照同源比对（六个旧列逐字段相等）
        assert json.dumps(before_snapshot, sort_keys=True, default=str) == json.dumps(
            after_snapshot, sort_keys=True, default=str
        )
    finally:
        db.close()


def test_c2_no_page_images_created(world: World) -> None:
    """回填**不新增页图**（raster 的 CHECK 也不会被伪造绕过）。"""

    db = session_for(world.tenant_a)
    try:
        contract = _new_contract(db, world)
        document = _legacy_document(
            db, world, text_body="a", contract_id=contract.id, file_type="png"
        )
        bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        revision = _revision_of(db, document)
        pages = _pages_of(db, revision)
        assert pages and all(page.image_ref is None for page in pages)
        assert all(page.render_kind == "embedded_image" for page in pages)
        root = ingest.evidence_upload_root()
        image_dir = (
            root / str(world.tenant_a) / str(world.rule_set_a) / str(contract.id)
            / ingest.EVIDENCE_DIRNAME / str(document.id)
        )
        assert not image_dir.exists()
    finally:
        db.close()


def test_c2_run_stats_have_no_quality_and_declare_page_axis(world: World) -> None:
    """⑤⑧ 回填 run 不跑质量门（``stats`` 里没有 ``quality`` 键），但如实标页轴。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(db, world, text_body="a")
        bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        stats = _run_of(db, document).stats
        assert "quality" not in stats
        assert stats["page_axis"] == bf.PAGE_AXIS_UNKNOWN
        assert stats["page_count"] == 0
        assert stats["pages"] == 1 and stats["spans"] == 1
        assert stats["scheme"] == bf.LEGACY_PROJECTION_SCHEME
        assert json.dumps(stats, ensure_ascii=False)  # JSONB 可序列化
    finally:
        db.close()


def test_c2_off_mode_refuses_with_zero_writes(world: World) -> None:
    """⑨ ``off`` 档（含默认设置）拒绝且**零写入**。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(db, world, text_body="a", fields={"合同号": "X"})
        db.commit()
        before = _evidence_counts(db, document)
        with pytest.raises(bf.EvidenceBackfillDisabled):
            bf.backfill_document(db, document, flags_snapshot=_flags("off"))
        # 没给快照 ⇒ 捕获当次启动快照（租户未开 ⇒ off，fail-closed）
        with pytest.raises(bf.EvidenceBackfillDisabled):
            bf.backfill_document(db, document)
        with pytest.raises(bf.EvidenceBackfillDisabled):
            bf.backfill_contract(
                db, tenant_id=world.tenant_a, contract_id=world.contract_a
            )
        db.rollback()
        assert _evidence_counts(db, document) == before
        assert _seven(db, document)["evidence_projection"] == {}
    finally:
        db.close()


def test_c2_kill_switch_refuses(world: World) -> None:
    """Kill Switch 优先于模式（``on`` + kill switch ⇒ 拒绝）。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(db, world, text_body="a")
        before = _evidence_counts(db, document)
        with pytest.raises(bf.EvidenceBackfillDisabled):
            bf.backfill_document(
                db, document, flags_snapshot=_flags("on", kill_switch=True)
            )
        db.rollback()
        assert _evidence_counts(db, document) == before
    finally:
        db.close()


def test_c2_second_replay_same_run_no_new_rows(world: World) -> None:
    """⑤ 二次纯重放：同一条 run、全表行数不变。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(
            db, world, text_body="a\nb", fields={"合同号": "X"}, has_stamp=True
        )
        first = bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        counts = _evidence_counts(db, document)
        db.expire_all()
        second = bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        assert second.status == bf.STATUS_REPLAYED
        assert second.run_id == first.run_id
        assert (second.pages, second.spans, second.candidates) == (0, 0, 0)
        assert _evidence_counts(db, document) == counts
    finally:
        db.close()


def test_c2_field_change_creates_new_run_with_incremental_candidates(world: World) -> None:
    """字段变更（文本不变）⇒ 新 run；旧候选留痕，只**新增**候选行（绝不覆盖）。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(db, world, text_body="a", fields={"合同号": "X"})
        first = bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        before_rows = _evidence_counts(db, document)
        document.extracted_fields = {"合同号": "X", "价税合计": 100.0}
        db.flush()
        second = bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        assert second.status == bf.STATUS_BACKFILLED and second.resumed is False
        assert second.run_id != first.run_id
        runs = list(
            db.execute(select(OcrRun).where(OcrRun.document_id == document.id)).scalars()
        )
        assert {run.status for run in runs} == {"done"} and len(runs) == 2
        # 旧修订复用（文本身份没变）⇒ 不新建修订、不重复 span
        assert _evidence_counts(db, document)["document_revisions"] == 1
        assert _evidence_counts(db, document)["evidence_spans"] == before_rows["evidence_spans"]
        # 新 run 落的是**新载荷**的候选（追加型：旧行一格不动）
        assert _evidence_counts(db, document)["fact_candidates"] == 3
        new_run_candidates = list(
            db.execute(
                select(FactCandidate).where(FactCandidate.ocr_run_id == second.run_id)
            ).scalars()
        )
        assert sorted(item.field_key for item in new_run_candidates) == ["价税合计", "合同号"]
    finally:
        db.close()


def test_c2_stale_running_run_is_reset_and_resumed(world: World) -> None:
    """⑦ 陈旧 ``running``：先置 ``failed`` + 页 ``failed``，同一调用内续跑到 ``done``。

    ``started_at`` 用 ``now()``（会话时区＝本机墙钟）而不是 UTC：``claim_run`` 写的就是本机
    墙钟，本用例因此**能抓住"用 UTC 比较"的时区漂移缺陷**（UTC+8 下 40 分钟前的本机时间
    相对 UTC 是"7 小时 20 分之后"，错误实现会判为未陈旧而跳过）。
    """

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(db, world, text_body="a\nb", fields={"合同号": "X"})
        first = bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        db.execute(
            text(
                "UPDATE ocr_runs SET status='running', finished_at=NULL, "
                "started_at = now() - interval '40 minutes' WHERE id = :id"
            ),
            {"id": str(first.run_id)},
        )
        db.execute(
            text("UPDATE document_pages SET ingest_status='running' WHERE revision_id = :id"),
            {"id": str(first.revision_id)},
        )
        db.commit()
        db.expire_all()
        second = bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        assert second.status == bf.STATUS_BACKFILLED and second.resumed is True
        assert second.run_id == first.run_id and second.spans == 0  # span 已在，幂等跳过
        run = db.get(OcrRun, first.run_id)
        db.refresh(run)
        assert run.status == "done" and run.error is None
        revision = db.get(DocumentRevision, first.revision_id)
        assert all(page.ingest_status == "done" for page in _pages_of(db, revision))
        assert _evidence_counts(db, document)["ocr_runs"] == 1
    finally:
        db.close()


def test_c2_fresh_running_run_is_not_stolen(world: World) -> None:
    """未超时的 ``running`` claim 不抢跑（跳过、零写入）。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(db, world, text_body="a")
        first = bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        db.execute(
            text("UPDATE ocr_runs SET status='running', finished_at=NULL WHERE id = :id"),
            {"id": str(first.run_id)},
        )
        db.commit()
        db.expire_all()
        counts = _evidence_counts(db, document)
        outcome = bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        assert outcome.status == bf.STATUS_SKIPPED
        assert outcome.reason == bf.SKIP_RUN_IN_PROGRESS
        assert _evidence_counts(db, document) == counts
    finally:
        db.close()


def test_c2_provable_pagination_uses_real_page_numbers(world: World) -> None:
    """③ 可证分页（金样 scanned 2 页）⇒ 真实页号、真实 ``page_count``。"""

    row = _row(_fixture_cases()["scanned_pdf"])
    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(
            db,
            world,
            text_body=row["ocr_text"],
            fields=row["extracted_fields"],
            layout=row["ocr_layout"],
            confidence=row["ocr_confidence"],
            has_stamp=row["has_stamp"],
        )
        outcome = bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        assert (outcome.page_axis, outcome.page_count) == (bf.PAGE_AXIS_PAGES, 2)
        revision = _revision_of(db, document)
        assert revision.page_count == 2
        pages = _pages_of(db, revision)
        assert [page.page_no for page in pages] == [1, 2]
        assert all(page.quality.get("container") in (None, False) for page in pages)
        spans = _spans_of(db, revision)
        assert [span.page_no for span in spans] == [1, 1, 2, 2]
        assert all(span.bbox_left is None and span.bbox_source is None for span in spans)
    finally:
        db.close()


def test_c2_unknown_pagination_uses_container_page(world: World) -> None:
    """③ 不可证分页（long_pdf 700 行）⇒ ``page_count=0`` + 容器页 + ``page_axis=unknown``。"""

    row = _row(_fixture_cases()["long_pdf"])
    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(
            db,
            world,
            text_body=row["ocr_text"],
            fields=row["extracted_fields"],
            layout=row["ocr_layout"],
            has_stamp=row["has_stamp"],
        )
        outcome = bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        assert (outcome.page_axis, outcome.page_count) == (bf.PAGE_AXIS_UNKNOWN, 0)
        revision = _revision_of(db, document)
        assert revision.page_count == 0
        pages = _pages_of(db, revision)
        assert len(pages) == 1 and pages[0].page_no == bf.CONTAINER_PAGE_NO
        assert pages[0].quality.get("container") is True
        spans = _spans_of(db, revision)
        expected_lines = [
            index for index, body in enumerate(row["ocr_text"].split("\n")) if body
        ]
        assert len(spans) == 699, "700 行里有 1 行空行：不落 span 但参与编号"
        assert all(span.text for span in spans)
        assert [span.ordinal for span in spans] == expected_lines
        assert _run_of(db, document).stats["page_axis"] == bf.PAGE_AXIS_UNKNOWN
    finally:
        db.close()


def test_c2_skips_document_that_already_has_revision(world: World) -> None:
    """R5：本轮只做存量 ⇒ 已有修订（非回填）的文档跳过、零写入。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(db, world, text_body="a", fields={"合同号": "X"})
        make_revision(db, document, page_count=1)
        db.commit()
        before = _evidence_counts(db, document)
        outcome = bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        assert outcome.status == bf.STATUS_SKIPPED
        assert outcome.reason == bf.SKIP_ALREADY_HAS_REVISION
        assert _evidence_counts(db, document) == before
    finally:
        db.close()


def test_c2_same_text_two_documents_are_independent(world: World) -> None:
    """同文本两文档互不干扰（各自修订/run）；同文档重跑复用修订。"""

    db = session_for(world.tenant_a)
    try:
        first = _legacy_document(db, world, text_body="相同文本", fields={"合同号": "X"})
        second = _legacy_document(db, world, text_body="相同文本", fields={"合同号": "X"})
        outcome_a = bf.backfill_document(db, first, flags_snapshot=_flags(MODE))
        outcome_b = bf.backfill_document(db, second, flags_snapshot=_flags(MODE))
        db.commit()
        assert outcome_a.revision_id != outcome_b.revision_id
        assert outcome_a.run_id != outcome_b.run_id
        # 文件都不存在（默认 /tmp 路径）：文本身份稳定 ⇒ 两文档修订的内容身份相同
        assert _revision_of(db, first).content_hash == _revision_of(db, second).content_hash
        assert _revision_of(db, first).byte_size is None
        assert _evidence_counts(db, first)["evidence_spans"] == 1
        assert _evidence_counts(db, second)["evidence_spans"] == 1
        replay = bf.backfill_document(db, first, flags_snapshot=_flags(MODE))
        db.commit()
        assert replay.status == bf.STATUS_REPLAYED and replay.revision_id == outcome_a.revision_id
    finally:
        db.close()


def test_c2_no_content_document_is_skipped_without_revision(world: World) -> None:
    """无内容文档不建空修订（留"没查过"）。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(db, world, text_body="", fields={}, has_stamp=None)
        outcome = bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        assert outcome.status == bf.STATUS_SKIPPED and outcome.reason == bf.SKIP_NO_CONTENT
        assert _evidence_counts(db, document) == {
            "document_revisions": 0,
            "document_pages": 0,
            "ocr_runs": 0,
            "evidence_spans": 0,
            "fact_candidates": 0,
            "canonical_facts": 0,
        }
        # 空白行不算内容（与 persist_spans 的"空串不落"同式）
        blank = _legacy_document(db, world, text_body="\n\n", fields={"空": " "})
        blank_outcome = bf.backfill_document(db, blank, flags_snapshot=_flags(MODE))
        db.commit()
        assert blank_outcome.reason == bf.SKIP_NO_CONTENT
    finally:
        db.close()


def test_c2_r6_ensure_revision_default_path_unchanged(world: World, tmp_path: Path) -> None:
    """R6：``ensure_revision`` 默认路径**逐字不变**（``sha256_file`` 命中复用），新参数是加性。"""

    db = session_for(world.tenant_a)
    try:
        payload = tmp_path / "real.pdf"
        payload.write_bytes(b"%PDF-1.4 legacy bytes")
        document = make_document(db, world.tenant_a, world.contract_a, file_path=str(payload))
        first = ingest.ensure_revision(db, document, ingest_source="local_ocr", page_count=2)
        second = ingest.ensure_revision(db, document, ingest_source="local_ocr", page_count=2)
        assert first.id == second.id
        assert first.content_hash == ingest.sha256_file(payload)
        assert first.byte_size == os.path.getsize(payload)
        assert first.page_count == 2 and first.mime_type == "pdf"
        explicit = ingest.ensure_revision(
            db,
            document,
            ingest_source=bf.LEGACY_PROJECTION,
            content_hash=bf.legacy_content_hash("文本身份"),
        )
        assert explicit.id != first.id
        assert explicit.content_hash == bf.legacy_content_hash("文本身份")
        assert explicit.byte_size is None and explicit.page_count == 0
        with pytest.raises(ValueError):
            ingest.ensure_revision(
                db, document, ingest_source="local_ocr", content_hash="not-a-hash"
            )
        db.commit()
    finally:
        db.close()


def test_c2_persist_candidates_additive_params_default_unchanged(world: World) -> None:
    """两个加性参数默认 ``None`` ⇒ 归一化/类型逐字现状（不传就等于旧行为）。"""

    import inspect

    signature = inspect.signature(ingest.persist_candidates)
    assert signature.parameters["normalization_by_key"].default is None
    assert signature.parameters["fact_type_by_key"].default is None
    assert inspect.signature(ingest.ensure_revision).parameters["content_hash"].default is None
    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(db, world, text_body="a", fields={"合同号": "X"})
        revision = make_revision(db, document)
        page = make_page(db, revision)
        run = make_run(db, document, revision)
        created = ingest.persist_candidates(
            db,
            document=document,
            revision=revision,
            run=run,
            fields_by_page={1: {"合同号": "X"}},
        )
        db.commit()
        assert len(created) == 1
        assert created[0].normalization == {
            "converter": "llm_field_extract",
            "replayable": True,
        }
        assert created[0].fact_type is None and created[0].confidence is None
        assert page.page_no == 1
    finally:
        db.close()


# ============================================================================
# C3：批量、续跑与 CLI
# ============================================================================


def test_c3_keyset_two_batches_no_overlap_no_gap(world: World) -> None:
    """keyset：内部分批不重不漏；``after_id`` 是排他的（无 OFFSET 漂移）。"""

    db = session_for(world.tenant_a)
    try:
        contract = _new_contract(db, world)
        documents = [
            _legacy_document(db, world, text_body=f"行{index}", contract_id=contract.id)
            for index in range(3)
        ]
        db.commit()
        expected = sorted(document.id for document in documents)
        # batch_size=2 < 3：生成器内部翻两页，序列必须不重不漏
        all_rows = list(
            bf.iter_backfill_targets(
                db, tenant_id=world.tenant_a, contract_id=contract.id, batch_size=2
            )
        )
        assert [document.id for document in all_rows] == expected
        tail = list(
            bf.iter_backfill_targets(
                db,
                tenant_id=world.tenant_a,
                contract_id=contract.id,
                after_id=expected[0],
                batch_size=2,
            )
        )
        assert [document.id for document in tail] == expected[1:]
        assert {document.id for document in tail} == set(expected[1:])
    finally:
        db.close()


def test_c3_iter_skips_documents_with_revision(world: World) -> None:
    """``include_with_revision=False``：已有修订的文档不进目标集合。"""

    db = session_for(world.tenant_a)
    try:
        contract = _new_contract(db, world)
        fresh = _legacy_document(db, world, text_body="a", contract_id=contract.id)
        with_revision = _legacy_document(db, world, text_body="b", contract_id=contract.id)
        make_revision(db, with_revision)
        db.commit()
        rows = list(
            bf.iter_backfill_targets(
                db, tenant_id=world.tenant_a, contract_id=contract.id, batch_size=50
            )
        )
        assert [document.id for document in rows] == [fresh.id]
        included = list(
            bf.iter_backfill_targets(
                db,
                tenant_id=world.tenant_a,
                contract_id=contract.id,
                batch_size=50,
                include_with_revision=True,
            )
        )
        assert len(included) == 2
    finally:
        db.close()


def test_c3_batch_backfills_contract_and_replays_idempotently(
    world: World, shadow_snapshot
) -> None:
    """批量：三文档全部回填；重跑完全幂等（replayed、行数不变）。"""

    db = session_for(world.tenant_a)
    try:
        contract = _new_contract(db, world)
        documents = [
            _legacy_document(
                db,
                world,
                text_body=f"第一行 {index}\n第二行",
                fields={"合同号": f"X{index}"},
                contract_id=contract.id,
                has_stamp=bool(index % 2),
            )
            for index in range(3)
        ]
        db.commit()
        report = bf.backfill_contract(
            db, tenant_id=world.tenant_a, contract_id=contract.id, batch_size=2, limit=2
        )
        assert report.documents_seen == 2 and report.backfilled == 2
        assert report.next_cursor is not None, "limit 截断必须报游标"
        rest = bf.backfill_contract(
            db,
            tenant_id=world.tenant_a,
            contract_id=contract.id,
            batch_size=2,
            after_id=report.next_cursor,
        )
        assert rest.backfilled == 1 and rest.next_cursor is None
        counts = {document.id: _evidence_counts(db, document) for document in documents}
        assert all(item["ocr_runs"] == 1 and item["evidence_spans"] == 2 for item in counts.values())
        # 重跑：已有修订的文档被 keyset 过滤（R5 只做存量）⇒ 零目标、零写入
        replay = bf.backfill_contract(db, tenant_id=world.tenant_a, contract_id=contract.id)
        assert replay.documents_seen == 0 and replay.backfilled == 0 and replay.replayed == 0
        assert replay.skipped == {} and (replay.pages, replay.spans, replay.candidates) == (0, 0, 0)
        assert {document.id: _evidence_counts(db, document) for document in documents} == counts
        # 单文档路径重放：同一 run 命中 ⇒ replayed（零写入）
        direct = bf.backfill_document(db, documents[0], flags_snapshot=_flags(MODE))
        assert direct.status == bf.STATUS_REPLAYED
        assert {document.id: _evidence_counts(db, document) for document in documents} == counts
        # 租户隔离：租户 B 一行证据都没有（用**未绑定**会话扫全库，避免自动租户条件掩盖）
        other_db = session_for()
        try:
            other = other_db.execute(
                select(func.count()).select_from(DocumentRevision).where(
                    DocumentRevision.tenant_id == world.tenant_b
                )
            ).scalar()
        finally:
            other_db.close()
        assert int(other or 0) == 0
    finally:
        db.close()


def test_c3_dry_run_reports_numbers_without_writing(world: World, shadow_snapshot) -> None:
    """dry-run 只报数不写（零修订/零 run/零 span/零候选），且报告计数是"计划"。"""

    db = session_for(world.tenant_a)
    try:
        contract = _new_contract(db, world)
        document = _legacy_document(
            db,
            world,
            text_body="a\nb",
            fields={"合同号": "X"},
            layout={"pages": [{"page": 1, "lines": [{"text": "a"}, {"text": "b"}]}]},
            contract_id=contract.id,
        )
        db.commit()
        before = _evidence_counts(db, document)
        report = bf.backfill_contract(
            db, tenant_id=world.tenant_a, contract_id=contract.id, dry_run=True
        )
        assert report.documents_seen == 1 and report.backfilled == 0
        assert report.skipped == {bf.SKIP_DRY_RUN: 1} and report.applied is False
        assert (report.pages, report.spans, report.candidates) == (1, 2, 1)
        db.commit()
        assert _evidence_counts(db, document) == before
        assert _seven(db, document)["evidence_projection"] == {}
    finally:
        db.close()


def test_c3_batch_off_mode_refuses_before_iterating(world: World, monkeypatch) -> None:
    """批次级 fail-closed：``off`` 时不进入逐文档循环。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(db, world, text_body="a")
        db.commit()
        called = []
        original = bf.backfill_document

        def _spy(*args, **kwargs):
            called.append(1)
            return original(*args, **kwargs)

        monkeypatch.setattr(bf, "backfill_document", _spy)
        monkeypatch.setattr(bf, "capture_task_context", lambda *args, **kwargs: (_flags("off"), "legacy-v1"))
        with pytest.raises(bf.EvidenceBackfillDisabled):
            bf.backfill_contract(db, tenant_id=world.tenant_a, contract_id=world.contract_a)
        assert called == []
        assert _evidence_counts(db, document)["ocr_runs"] == 0
    finally:
        db.close()


def _load_cli():
    path = Path(_REPO_ROOT) / "scripts" / "backfill_evidence.py"
    spec = importlib.util.spec_from_file_location("backfill_evidence_cli", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_c3_cli_defaults_to_dry_run_and_redacts_password() -> None:
    """CLI：默认 dry-run、密码脱敏、`--apply` 才写、保留位拒绝。"""

    cli = _load_cli()
    args = cli.build_parser().parse_args(["--contract-id", str(uuid.uuid4())])
    assert args.dry_run is True and args.batch_size == 50 and args.limit is None
    applied = cli.build_parser().parse_args(["--contract-id", str(uuid.uuid4()), "--apply"])
    assert applied.dry_run is False
    assert "***" in cli.redacted_dsn("postgresql+psycopg2://postgres:secret@localhost:5432/doc_review")
    assert "secret" not in cli.redacted_dsn(
        "postgresql+psycopg2://postgres:secret@localhost:5432/doc_review"
    )
    assert cli.database_name("postgresql+psycopg2://postgres:secret@localhost:5432/doc_review") == "doc_review"


@pytest.mark.parametrize(
    "dsn, allow, reset, expect_refusal",
    [
        ("postgresql+psycopg2://postgres:pw@localhost:5432/doc_review", False, False, True),
        ("postgresql+psycopg2://postgres:pw@localhost:5432/doc_review", True, False, False),
        ("postgresql+psycopg2://postgres:pw@localhost:5432/doc_review_test", False, False, False),
        ("postgresql+psycopg2://postgres:pw@localhost:5432/doc_review_test", False, True, True),
    ],
)
def test_c3_cli_safety_refusals(dsn: str, allow: bool, reset: bool, expect_refusal: bool) -> None:
    """安全前置：非 ``_test`` 库必须显式授权；``DB_RESET_ON_STARTUP=true`` 一律拒绝。"""

    cli = _load_cli()
    args = argparse.Namespace(allow_non_test_database=allow, include_with_revision=False)
    refusals = cli.safety_refusals(args, dsn=dsn, db_reset_on_startup=reset)
    assert bool(refusals) is expect_refusal
    reserved = argparse.Namespace(allow_non_test_database=True, include_with_revision=True)
    assert cli.safety_refusals(
        reserved, dsn="postgresql+psycopg2://postgres:pw@localhost:5432/x_test",
        db_reset_on_startup=False,
    )


def test_c3_cli_dry_run_end_to_end(world: World, shadow_snapshot, capsys) -> None:
    """CLI 端到端（进程内）：dry-run 输出报告且零写入。"""

    db = session_for(world.tenant_a)
    try:
        contract = _new_contract(db, world)
        document = _legacy_document(
            db, world, text_body="a", fields={"合同号": "X"}, contract_id=contract.id
        )
        db.commit()
        before = _evidence_counts(db, document)
        target = str(contract.id)
        document_id = document.id
    finally:
        db.close()
    cli = _load_cli()
    code = cli.main(["--contract-id", target, "--batch-size", "5"])
    output = capsys.readouterr()
    assert code == cli.EXIT_OK
    assert "dry-run" in output.out
    # 报告 JSON 是最后一段缩进输出（前面还有一行配置摘要）
    start = output.out.index('{\n  "documents_seen"')
    report = json.loads(output.out[start:])
    assert report["documents_seen"] == 1 and report["applied"] is False
    assert report["skipped"] == {bf.SKIP_DRY_RUN: 1}
    db = session_for(world.tenant_a)
    try:
        document = db.get(Document, document_id)
        assert _evidence_counts(db, document) == before
    finally:
        db.close()


# ============================================================================
# 源码守卫（机械证明）
# ============================================================================


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def _names_with_token(tree: ast.AST, tokens: tuple[str, ...]) -> set[str]:
    """含旧列名（**精确**标识符/属性/字符串常量）的函数名集合。

    精确匹配是必须的：Q2 规定的内容身份 spec 键 ``ocr_text_sha256`` 含 ``ocr_text`` 子串，
    子串扫描会把 ``legacy_content_hash`` 误判成"读了旧列"。
    """

    skip = _docstring_ids(tree)
    wanted = set(tokens)
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for inner in ast.walk(node):
            hit = None
            if isinstance(inner, ast.Name):
                hit = inner.id
            elif isinstance(inner, ast.Attribute):
                hit = inner.attr
            elif isinstance(inner, (ast.arg, ast.keyword)):
                hit = inner.arg
            elif isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                if id(inner) not in skip:
                    hit = inner.value
            if hit in wanted:
                found.add(node.name)
                break
    return found


def _word_occurrences(source: str, token: str) -> int:
    """整词出现次数（``\\b`` 边界 ⇒ ``ocr_text`` 不匹配 ``ocr_text_sha256``）。"""

    import re

    return len(re.findall(rf"\b{re.escape(token)}\b", source))


def test_guard_legacy_column_names_only_in_reader_function() -> None:
    """① 旧列名只出现在 ``_legacy_payload_of``（含注释文本），且模块内**没有**属性赋值。"""

    source = BACKFILL_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    target = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_legacy_payload_of"
    )
    lines = source.splitlines()
    segment = "\n".join(lines[target.lineno - 1 : target.end_lineno])
    for token in ev.LEGACY_PROJECTION_FORBIDDEN_NAMES:
        assert _word_occurrences(source, token) == _word_occurrences(segment, token) > 0, token
    assert bf.LEGACY_BACKFILL_READER_FUNCTIONS == ("_legacy_payload_of",)
    assert _names_with_token(tree, ev.LEGACY_PROJECTION_FORBIDDEN_NAMES) <= set(
        bf.LEGACY_BACKFILL_READER_FUNCTIONS
    )
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for item in targets:
                if isinstance(item, ast.Attribute):
                    assert item.attr not in ev.LEGACY_PROJECTION_FORBIDDEN_NAMES, ast.dump(item)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id != "setattr", "回填不得用 setattr 绕守卫"


def test_guard_never_touches_marker_or_canonical_fact() -> None:
    """④ 不碰标记列、不构造 ``CanonicalFact``、不调用 ``project_document``、不 import 质量门。"""

    source = BACKFILL_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)
    skip = _docstring_ids(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            assert node.attr != ev.EVIDENCE_PROJECTION_COLUMN
            assert node.attr != "project_document"
        if isinstance(node, ast.Name):
            assert node.id not in {"CanonicalFact", "project_document"}
    constants = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip
    ]
    assert ev.EVIDENCE_PROJECTION_COLUMN not in constants
    assert "quality" not in constants
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    banned = (
        "ocr_task_service",
        "ocr_service",
        "review_service",
        "contract_service",
        "evidence_quality_gate",
        "database",
    )
    assert not [name for name in modules if any(bad in name for bad in banned)], modules


def test_guard_zero_canonical_facts_and_schema_vocabularies_agree(world: World) -> None:
    """运行时：回填后全租户零 ``CanonicalFact``；三个词表都含 ``legacy_projection``。"""

    db = session_for(world.tenant_a)
    try:
        document = _legacy_document(
            db, world, text_body="a", fields={"合同号": "X"}, has_stamp=True
        )
        bf.backfill_document(db, document, flags_snapshot=_flags(MODE))
        db.commit()
        assert _evidence_counts(db, document)["canonical_facts"] == 0
        assert bf.LEGACY_PROJECTION in ev.RUN_KINDS
        assert bf.LEGACY_PROJECTION in ev.REVISION_INGEST_SOURCES
        assert bf.LEGACY_PROJECTION in ev.CANDIDATE_ORIGINS
        assert proj.HAS_STAMP_FIELD_KEY in bf.legacy_candidates(
            {"fields": {}, "has_stamp": True}
        )[0].field_key
    finally:
        db.close()


def test_guard_module_does_not_write_sql_outside_select() -> None:
    """回填模块的 SQL 只有 ``select``（没有任何 update/delete/insert 文本）。"""

    source = BACKFILL_PATH.read_text(encoding="utf-8").upper()
    for forbidden in ("UPDATE ", "DELETE ", "INSERT ", "DROP ", "TRUNCATE "):
        assert forbidden not in source, forbidden
    tree = ast.parse(BACKFILL_PATH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {"delete", "update", "execute_ddl"}


def test_guard_public_api_matches_plan() -> None:
    """入口清单与计划一致（防后续静默改名/删减）。"""

    for name in (
        "BackfillReport",
        "backfill_document",
        "iter_backfill_targets",
        "backfill_contract",
        "plan_legacy_pages",
        "legacy_line_spans",
        "legacy_candidates",
        "legacy_content_hash",
        "fields_digest",
        "is_internal_field_key",
        "split_legacy_lines",
        "backfill_idempotency_key",
        "_legacy_payload_of",
    ):
        assert hasattr(bf, name), name
    assert bf.EvidenceBackfillDisabled.__mro__[1] is RuntimeError
    assert copy.deepcopy(bf.LEGACY_BACKFILL_READER_FUNCTIONS) == ("_legacy_payload_of",)
