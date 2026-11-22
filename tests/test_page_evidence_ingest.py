# -*- coding: utf-8 -*-
"""Task E4.2 验收测试：页级基础证据采集（C0–C3）。

覆盖计划 §4 的 A–H 八组：

- **A 介质**：四条输入路径的页材质与坐标系（数据驱动读 ``tests/golden/manifest.yaml``
  的 ``expect.pages``，**不写死期望**；文本 PDF 原生 bbox 与页尺寸）；
- **B 一致性**：``off`` 逐字节（冻结参考 + 零 V2 行 + V2 入口 patch 成 raise 仍绿 +
  AST 无 mode 分支）；中间页失败页号不重编号；读侧展平 ``pages[].lines``；
  低置信落候选且不编造 confidence；长文本窗口化不静默截断；
- **C checkpoint**：状态机穷举（``done ⇔ 全页 done ∧ run done``）；恢复只重跑未完成页；
  span/候选幂等；reconcile 后 run/页 failed 且文档非 done；
- **D run**：engine/model/params/flags 与 ``prompt_snapshot`` 形状契约；幂等键命中既有行；
- **E 回滚**：``shadow`` 失败保留旧结果 + 记 failure；``live`` 失败绝不 done；
- **F 投影**：只有 ``present``/``truncated`` 写值；``ocr_text`` 页序拼接 + ``text_page_ranges``；
  layout 0-1 反算一致；drift 只读；新模块的旧列名与依赖方向守卫；
- **G 红线 2**：人工修正发新 run + 新候选 + 删除键落 ``absent`` 裁决 + 投影反映；
- **H 触发器**：摘掉 ORM 守卫后 raw SQL 改内容列报 55000、改状态列放行。

数据与安全：桩化 OCR/LLM（``tests/golden_stubs.py``），**不读 ``tests/golden/.generated/``、
不联网、不碰真 Neo4j**；``world`` 夹具独占 ``*_test`` 库（``tests/db_safety`` 闸门）。
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select, text

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.normpath(os.path.join(_TEST_DIR, "..", "backend"))
_GOLDEN_DIR = os.path.join(_TEST_DIR, "golden")
for _candidate in (_TEST_DIR, _GOLDEN_DIR, _BACKEND_DIR):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

from db_safety import bind_test_database  # noqa: E402

bind_test_database()

import golden_schema  # noqa: E402  (manifest 的唯一加载器)
import golden_stubs  # noqa: E402
from evidence_world import (  # noqa: E402
    World,
    make_canonical,
    make_candidate,
    make_document,
    make_page,
    make_revision,
    make_run,
    make_span,
    session_for,
    world,  # noqa: F401  (module 级夹具由 pytest 发现)
)
from sqlalchemy.exc import DBAPIError  # noqa: E402

from app.database import engine  # noqa: E402
from app.models import Document, OcrTask  # noqa: E402
from app.models import evidence as ev  # noqa: E402
from app.services import contract_service, evidence_projection as proj  # noqa: E402
from app.services import evidence_ingest_service as ingest  # noqa: E402
from app.services import ocr_service, ocr_task_service, review_evidence  # noqa: E402

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

_MANIFEST_PATH = Path(_TEST_DIR) / "golden" / "manifest.yaml"

#: 介质 → 页材质映射（写侧声明；测试从 manifest 逐条核对，**不写死期望**）。
RENDER_BY_MEDIA = {
    ("application/pdf", "native_text"): "text_layer",
    ("application/pdf", "scanned_image"): "raster",
    ("image/png", "image"): "embedded_image",
    (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "docx",
    ): "text_layer",
    (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "docx_table",
    ): "text_layer",
    (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "xlsx",
    ): "text_layer",
}

#: 四种受支持介质的桩输入 → 期望页材质/坐标系/单位（与 manifest 的 expect.pages 同口径）。
MATERIAL_CASES = {
    "native_pdf": ("text_layer", "absolute", "pdf_points"),
    "long_pdf": ("text_layer", "absolute", "pdf_points"),
    "scanned_pdf": ("raster", "absolute", "pdf_points"),
    "image": ("embedded_image", "absolute", "image_pixels"),
    "docx": ("text_layer", "absolute", "none"),
}


@pytest.fixture(scope="module")
def workdir(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("e42")
    yield path
    shutil.rmtree(path, ignore_errors=True)


def _flags(mode: str) -> dict:
    """任务启动快照（E0.3 嵌套形态）：模式**只**从这里来。"""

    return {
        "snapshot_version": 1,
        "global": {"kill_switch": False, "allow_full_on": True},
        "flags": {"evidence.v2_mode": {"effective": mode, "mode": mode}},
    }


def _new_doc_task(db, world: World, *, path: Path, file_type: str, flags: dict, tag: str):
    document = make_document(
        db,
        world.tenant_a,
        world.contract_a,
        file_name=path.name,
        file_path=str(path),
        file_type=file_type,
        doc_type=golden_stubs.DOC_TYPE,
        ocr_status="pending",
    )
    task = OcrTask(
        tenant_id=world.tenant_a,
        rule_set_id=world.rule_set_a,
        scope="single_doc",
        doc_id=document.id,
        contract_id=world.contract_a,
        total_count=1,
        stage="测试",
        status="pending",
        feature_flags_snapshot=flags,
    )
    db.add(task)
    db.commit()
    return document, task


def _inputs(workdir: Path) -> dict[str, Path]:
    return golden_stubs.materialize_inputs(workdir)


_FILE_TYPE = {
    "native_pdf": "pdf",
    "scanned_pdf": "pdf",
    "long_pdf": "pdf",
    "image": "png",
    "docx": "docx",
}


def _ingest_live(db, world: World, document, task, *, mode="live", case="scanned_pdf", **kwargs) -> dict:
    with golden_stubs.patched() as recorder:
        outcome = ocr_task_service.run_evidence_ocr(
            db,
            tenant_id=world.tenant_a,
            doc=document,
            task=task,
            mode=ingest.MODE_LIVE if mode == "live" else ingest.MODE_SHADOW,
            key_fields=list(golden_stubs.FIELD_LIST),
            extra_instructions=None,
            idempotency_key=kwargs.pop("idempotency_key", f"test:{task.id}"),
            runs_as="test",
            **kwargs,
        )
        outcome["recorder"] = recorder
    db.commit()
    db.refresh(document)
    return outcome


def _pages(db, revision_id) -> list[ev.DocumentPage]:
    return list(
        db.execute(
            select(ev.DocumentPage)
            .where(ev.DocumentPage.revision_id == revision_id)
            .order_by(ev.DocumentPage.page_no)
        ).scalars()
    )


def _make_pdf(path: Path, pages: int, *, marker: str) -> Path:
    import fitz

    doc = fitz.open()
    for index in range(pages):
        page = doc.new_page(width=595, height=842)
        page.insert_text((48, 106 + index * 14), f"page {index + 1}", fontsize=10)
    doc.save(str(path))
    doc.close()
    return path


# ============================================================================
# A 介质：四条输入路径的页材质与坐标系
# ============================================================================


def test_a1_page_render_mapping_matches_golden_manifest() -> None:
    """㊵ 页材质映射与黄金集 ``expect.pages`` **逐条一致**（数据驱动，不写死期望）。"""

    manifest = golden_schema.load_manifest()
    evidence_cases = [case for case in manifest["cases"] if case.get("kind") == "evidence"]
    assert len(evidence_cases) >= 4
    checked = 0
    for case in evidence_cases:
        sources = {source["id"]: source for source in case.get("sources") or []}
        for expected in (case.get("expect") or {}).get("pages") or []:
            source = sources[expected["source"]]
            key = (source["media_type"], source.get("render"))
            assert key in RENDER_BY_MEDIA, f"缺映射声明: {key}"
            assert RENDER_BY_MEDIA[key] == expected["expected"], (case["id"], expected)
            checked += 1
    assert checked >= 10


def test_a2_material_cases_produce_declared_materials(world: World, workdir: Path) -> None:
    """㊶ 四条输入路径的实际页材质/坐标系/单位与声明一致（含页尺寸与原生 bbox）。"""

    inputs = _inputs(workdir)
    db = session_for(world.tenant_a)
    try:
        for case, path in inputs.items():
            document, task = _new_doc_task(
                db, world, path=path, file_type=_FILE_TYPE[case],
                flags=_flags("on"), tag=case,
            )
            outcome = _ingest_live(db, world, document, task, case=case)
            pages = _pages(db, outcome["ctx"].revision.id)
            render, coord, unit = MATERIAL_CASES[case]
            assert pages, case
            for page in pages:
                assert page.render_kind == render, (case, page.page_no, page.render_kind)
                assert page.coord_space == coord
                assert (page.quality or {}).get("unit") == unit
            assert document.ocr_status == "done"
            spans = list(
                db.execute(
                    select(ev.EvidenceSpan)
                    .where(ev.EvidenceSpan.revision_id == outcome["ctx"].revision.id)
                    .order_by(ev.EvidenceSpan.page_no, ev.EvidenceSpan.ordinal)
                ).scalars()
            )
            if case == "docx":
                # 不伪造：DOCX 没有横向几何 ⇒ bbox 四列与来源全 NULL、不进 layout
                assert spans and all(span.bbox_left is None for span in spans)
                assert all(span.bbox_source is None for span in spans)
                assert document.ocr_layout["pages"] == []
                assert pages[0].width is None and pages[0].height is None
            elif case in ("native_pdf", "long_pdf"):
                assert pages[0].width == 595.0 and pages[0].height == 842.0
                assert all(span.bbox_source == "native_pdf" for span in spans)
                assert all(span.bbox_left is not None for span in spans)
            else:
                assert all(span.bbox_source == "rapidocr" for span in spans)
                assert all(span.bbox_left is not None for span in spans)
            if case == "image":
                # embedded_image 引用**原文件**：文件不在 upload_root 内 ⇒ 如实 NULL
                assert pages[0].image_ref is None
            if case == "scanned_pdf":
                # raster 页必须落图，且 image_ref 是**相对**路径（绝不存绝对路径）
                assert all(page.image_ref and not page.image_ref.startswith("/") for page in pages)
            # spans 单位与页声明一致：PDF 点 ⇒ bbox 落在页尺寸内；像素 ⇒ 落在像素尺寸内
            width = pages[0].width or 0
            if width:
                assert all(0 <= span.bbox_left < span.bbox_right <= width + 1 for span in spans)
    finally:
        db.close()


def test_a3_native_pdf_lines_are_byte_exact_and_positioned(world: World) -> None:
    """㊷ 原生文本层：行文本**逐字相等**、bbox 与独立探针一致（不靠桩、不读 .generated）。"""

    import fitz

    path = Path(_TEST_DIR) / "_e42_native_probe.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    target = "合同金额：CNY 860,000.00"
    page.insert_text((48, 116), target, fontname="china-ss", fontsize=12)
    doc.save(str(path))
    doc.close()
    try:
        materials = ocr_service.read_native_pages(str(path))
        assert len(materials) == 1
        material = materials[0]
        assert material.render_kind == "text_layer"
        assert material.coord_space == "absolute"
        assert material.unit == "pdf_points"
        assert (material.width, material.height) == (595.0, 842.0)
        line = next(item for item in material.lines if item["text"] == target)
        # 独立探针：同一份 PDF 用 fitz 自己取一次行框，必须完全一致（同源同义）
        with fitz.open(str(path)) as probe:
            dict_lines = [
                (''.join(s["text"] for s in ln["spans"]), list(ln["bbox"]))
                for block in probe[0].get_text("dict")["blocks"]
                if block.get("type") == 0
                for ln in block["lines"]
            ]
        assert (target, line["bbox"]) in [(t, b) for t, b in dict_lines]
        assert line["bbox"][0] == pytest.approx(48.0, abs=1.0)
        assert line["bbox"][3] == pytest.approx(116.0, abs=6.0)
        assert line["bbox_source"] == "native_pdf"
    finally:
        path.unlink(missing_ok=True)


# ============================================================================
# B 一致性：off 逐字节 / 页号不漂移 / 读侧结构 / 低置信 / 长文本
# ============================================================================


def test_b1_off_matches_frozen_reference_byte_for_byte(world: World, workdir: Path) -> None:
    """㊸ ``off`` 四道证明之一二：冻结 reference 逐键相等 + 零 V2 行 + 无页图目录。"""

    reference = golden_stubs.load_reference()
    evidence_dirs_before = {
        path for path in (Path(_BACKEND_DIR) / "uploads").rglob("_evidence")
    }
    with engine.connect() as conn:
        counts_before = {
            table: conn.execute(text(f"SELECT count(*) FROM {table}")).scalar()
            for table in ev.EVIDENCE_TABLES
        }
        markers_before = conn.execute(
            text("SELECT count(*) FROM documents WHERE evidence_projection <> '{}'::jsonb")
        ).scalar()
    db = session_for(world.tenant_a)
    try:
        fresh = golden_stubs.build_reference(
            db,
            tenant_id=world.tenant_a,
            rule_set_id=world.rule_set_a,
            contract_id=world.contract_a,
            root=workdir / "off",
        )
    finally:
        db.close()
    assert reference["scenario_version"] == golden_stubs.SCENARIO_VERSION
    assert reference["sha256"] == fresh["sha256"], "off 档输出与冻结参考不再逐字节相同"
    for want, got in zip(reference["cases"], fresh["cases"]):
        assert want["case"] == got["case"]
        assert want["documents_row"] == got["documents_row"], want["case"]
        assert want["process_document"] == got["process_document"], want["case"]
        # off 档连"LLM 调用次数 / 提示词长度"都必须与旧路径相同（窗口化必须门控）
        assert want["llm_calls"] == got["llm_calls"], want["case"]
        assert want["prompt_chars"] == got["prompt_chars"], want["case"]
    with engine.connect() as conn:
        for table in ev.EVIDENCE_TABLES:
            # off 这一次运行**不新增任何 V2 行**（本模块其它用例的 live 行不算它的账）
            assert (
                conn.execute(text(f"SELECT count(*) FROM {table}")).scalar()
                == counts_before[table]
            ), table
        assert (
            conn.execute(
                text("SELECT count(*) FROM documents WHERE evidence_projection <> '{}'::jsonb")
            ).scalar()
            == markers_before
        )
    evidence_dirs_after = {
        path for path in (Path(_BACKEND_DIR) / "uploads").rglob("_evidence")
    }
    assert evidence_dirs_after == evidence_dirs_before, "off 档不应新增任何页图目录"


def test_b2_off_never_reaches_v2_entry(monkeypatch, world: World, workdir: Path) -> None:
    """㊹ ``off`` 第四道证明：把 V2 入口 patch 成 raise，off 档**仍然全绿**。"""

    def _boom(*_args, **_kwargs):
        raise AssertionError("off 档不得调用证据采集入口")

    monkeypatch.setattr(ingest, "begin_ingest", _boom)
    monkeypatch.setattr(ingest, "ingest_after_legacy", _boom)
    db = session_for(world.tenant_a)
    try:
        fresh = golden_stubs.build_reference(
            db,
            tenant_id=world.tenant_a,
            rule_set_id=world.rule_set_a,
            contract_id=world.contract_a,
            root=workdir / "off2",
        )
    finally:
        db.close()
    assert fresh["sha256"] == golden_stubs.load_reference()["sha256"]


#: 允许出现 mode 分支的**声明入口**（文件 → 函数）。其余函数出现 mode 比较即违规。
MODE_BRANCH_ALLOWED: dict[str, set[str]] = {
    "evidence_ingest_service.py": {
        "resolve_evidence_mode",
        "begin_ingest",
        "ingest_after_legacy",
        "finish_ingest",
        "record_human_correction",
        "reconcile_evidence_state",
    },
    "evidence_projection.py": {"build_marker"},
    "ocr_task_service.py": {
        "_process_batch",
        "_process_single_doc",
        "run_evidence_ocr",
        "mark_evidence_failed",
        "start_ocr_for_contract",
    },
    # E5.2：检索接线点（`off` 档连 LLM client 都不取 ⇒ 需要一次显式 mode 判断）
    "review_service.py": {"ocr_stage_for_doc", "_retrieve_evidence_for_task"},
    "contract_service.py": {"update_doc_ocr_fields"},
    # E4.3：质量门跟随 evidence.v2_mode（唯一 mode 分支在落库入口里）
    "evidence_quality_gate.py": {"evaluate_and_record"},
    # E5.1：计划器跟随 review.evidence_plan_v2_mode（分支只在声明入口里：解析 + 编译）
    "evidence_planner.py": {"resolve_planner_mode", "plan_for_review_task"},
    # E5.2：检索器复用**同一个** mode 键（分支只在两个入口函数里：单 need 检索 + 任务级）
    "evidence_retriever.py": {"retrieve_for_need", "retrieve_for_task"},
    # E5.2：区域重读是纯几何 + 单次 VLM 读点，**一个 mode 分支都没有**
    "targeted_vision_reader.py": set(),
    # E5.3：判定证据包的 V2 档（同一个既有 mode 键；分支只在解析与判定入口里）
    "review_evidence.py": {
        "resolve_bundle_mode",
        "_declared_bundle_mode",
        "mode_is_v2",
        "mode_is_shadow",
    },
    "review_judge.py": {"run_unified_judgement"},
    # E5.4：缺口闭环跟随 review.evidence_plan_v2_mode（分支只在入口与三个 mode 判定助手里）
    "evidence_gap_resolver.py": {
        "resolve_gaps",
        "resolve_mode",
        "is_off_mode",
        "is_shadow_mode",
        "is_live_mode",
    },
}

#: mode 形态（E5.3 扩面：``BUNDLE_MODE_*`` 常量与 ``mode_is_v2()`` 判定助手同样算分支）
_MODE_LITERAL_RE = re.compile(
    r"\bMODE_[A-Z_]+\b|\bBUNDLE_MODE_[A-Z_]+\b|['\"](off|shadow|live|canary|on)['\"]"
    r"|mode_is_(?:v2|shadow)\s*\("
)


def _mode_branch_functions(path: Path) -> set[str]:
    """函数名集合：函数体内出现 mode 比较（**裸名与属性访问形态都抓**）。

    用 ``ast.unparse(Compare)`` 判定 ⇒ ``mode == MODE_OFF``、``mode == evidence.MODE_OFF``、
    ``mode == "off"`` 三种写法一视同仁（旧版只认裸名/字面量，属性访问是漏检洞）。
    """

    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Compare) and _MODE_LITERAL_RE.search(ast.unparse(inner)):
                found.add(node.name)
                break
    return found


def test_b3_off_path_has_no_mode_branch_outside_declared_entry() -> None:
    """㊺ ``off`` 第三道证明（AST）：mode 分支只出现在**声明的入口函数**里。

    覆盖 9 个文件（含本次出事的 ``ocr_task_service`` / ``review_service``，以及 E5.1/E5.2
    新增的计划器与检索器），且识别属性访问形态（``evidence.MODE_OFF``）——这正是旧守卫的漏洞。
    """

    for name, allowed in MODE_BRANCH_ALLOWED.items():
        path = Path(_BACKEND_DIR) / "app" / "services" / name
        offenders = _mode_branch_functions(path) - allowed
        assert offenders == set(), f"{name}: 未声明的 mode 分支函数 {sorted(offenders)}"
    # 反向自查：守卫真的看得见属性访问形态（否则"全过"毫无意义）
    sample = Path(_TEST_DIR) / "_e42_mode_probe.py"
    sample.write_text(
        "def leak(mode):\n"
        "    if mode == evidence.MODE_OFF:\n"
        "        return 1\n"
        "    return 0\n"
        "def literal(mode):\n"
        "    if mode == 'shadow':\n"
        "        return 1\n"
        "    return 0\n",
        encoding="utf-8",
    )
    try:
        assert _mode_branch_functions(sample) == {"leak", "literal"}
    finally:
        sample.unlink(missing_ok=True)


def test_b4_middle_page_failure_does_not_renumber(world: World, workdir: Path) -> None:
    """㊻ 中间页失败：页号按 PDF 页序，**绝不重编号**。"""

    path = _make_pdf(workdir / "scan_3p.pdf", 3, marker=golden_stubs.MARKER_SCAN)
    db = session_for(world.tenant_a)
    try:
        document, task = _new_doc_task(db, world, path=path, file_type="pdf", flags=_flags("on"), tag="p3")
        with golden_stubs.patched() as recorder:
            recorder.ocr.fail_indexes = {1}
            outcome = ocr_task_service.run_evidence_ocr(
                db, tenant_id=world.tenant_a, doc=document, task=task, mode=ingest.MODE_LIVE,
                key_fields=list(golden_stubs.FIELD_LIST), extra_instructions=None,
                idempotency_key=f"test:{task.id}", runs_as="test",
            )
        db.commit()
        pages = _pages(db, outcome["ctx"].revision.id)
        assert [(page.page_no, page.ingest_status) for page in pages] == [
            (1, "done"),
            (2, "failed"),
            (3, "done"),
        ]
        assert pages[1].error and "桩" in pages[1].error
        db.refresh(document)
        # 有 done 页但未全 done ⇒ partial（**绝不 done**）
        assert document.ocr_status == "partial"
    finally:
        db.close()


def test_b5_read_side_flattens_pages_lines_and_tolerates_legacy_top_level() -> None:
    """㊼ 读侧不再恒空：展平 ``pages[].lines`` 并补 ``page``；容忍历史顶层 ``lines``。"""

    layout = {
        "version": 1,
        "pages": [
            {"page": 1, "lines": [{"text": "价税合计：CNY 1,200.00", "bbox": [0.1, 0.2, 0.6, 0.24]}]},
            {"page": 2, "lines": [{"text": "备注：无", "bbox": [0.1, 0.3, 0.3, 0.34]}]},
        ],
    }
    doc = SimpleNamespace(ocr_layout=layout)
    lines = review_evidence._layout_lines(doc)
    assert [line["page"] for line in lines] == [1, 2]
    fact = {"key": "价税合计", "value": "CNY 1,200.00"}
    raw, line_no, bbox, page_no = review_evidence._match_span(
        ["价税合计：CNY 1,200.00", "备注：无"], lines, fact["key"], fact["value"]
    )
    assert raw == "价税合计：CNY 1,200.00"
    assert line_no == 1 and page_no == 1
    assert bbox == [0.1, 0.2, 0.6, 0.24]
    legacy = SimpleNamespace(ocr_layout={"lines": [{"text": "旧结构行"}]})
    assert [line["text"] for line in review_evidence._layout_lines(legacy)] == ["旧结构行"]
    assert review_evidence._layout_lines(SimpleNamespace(ocr_layout={})) == []


def test_b6_low_confidence_flag_never_fabricates_confidence(world: World, workdir: Path) -> None:
    """㊽ 低置信字段落候选（``normalization.flags``）但 **confidence 恒 NULL**。"""

    path = workdir / "scan_2p.pdf"
    _make_pdf(path, 2, marker=golden_stubs.MARKER_SCAN)
    original = golden_stubs.FixedOcrClient.recognize

    def _with_flag(self, image_path, **kwargs):
        payload = original(self, image_path, **kwargs)
        if payload.get("success"):
            payload["low_confidence_fields"] = ["价税合计"]
        return payload

    db = session_for(world.tenant_a)
    try:
        document, task = _new_doc_task(db, world, path=path, file_type="pdf", flags=_flags("on"), tag="low")
        import unittest.mock as mock

        with golden_stubs.patched(), mock.patch.object(
            golden_stubs.FixedOcrClient, "recognize", _with_flag
        ):
            outcome = ocr_task_service.run_evidence_ocr(
                db, tenant_id=world.tenant_a, doc=document, task=task, mode=ingest.MODE_LIVE,
                key_fields=list(golden_stubs.FIELD_LIST), extra_instructions=None,
                idempotency_key=f"test:{task.id}", runs_as="test",
            )
        db.commit()
        candidates = list(
            db.execute(
                select(ev.FactCandidate).where(ev.FactCandidate.ocr_run_id == outcome["ctx"].run.id)
            ).scalars()
        )
        assert candidates
        assert all(candidate.confidence is None for candidate in candidates)
        flagged = [c for c in candidates if c.field_key == "价税合计"]
        assert flagged and all(
            "low_confidence" in (c.normalization or {}).get("flags", []) for c in flagged
        )
    finally:
        db.close()


def test_b7_long_text_is_windowed_not_silently_truncated() -> None:
    """㊾ 长文本窗口化：窗口有重叠、覆盖全文；窗口失败 ⇒ ``truncated`` 而非静默丢弃。"""

    text = "".join(f"第{i}行 金额 {i} 元\n" for i in range(1, 1200))
    assert len(text) > ocr_service.PROMPT_WINDOW_LIMIT
    windows = list(ocr_service.iter_prompt_windows(text))
    assert len(windows) > 1
    assert windows[0][0] == 0 and windows[-1][1] == len(text)
    for (start, end, chunk), (next_start, _next_end, _next_chunk) in zip(windows, windows[1:]):
        assert next_start < end, "窗口必须重叠（不丢边界语义）"
        assert chunk == text[start:end]
    short = "很短的文本"
    assert list(ocr_service.iter_prompt_windows(short)) == [(0, len(short), short)]

    class _FailingLlm:
        model = "stub"
        calls = 0

        def chat_json(self, messages=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                from app.llm_client import LLMError

                raise LLMError("stub 窗口失败")
            return {"fields": {"金额": "1234.50"}, "has_stamp": None, "confidence": 0.5}

    import unittest.mock as mock

    failing = _FailingLlm()
    with mock.patch.object(ocr_service, "get_llm_client", lambda: failing), mock.patch.object(
        ocr_service, "get_prompt", lambda db, tenant, key: "{text} {doc_type} {field_list}"
    ):
        result = ocr_service._llm_extract_fields_from_text(
            text, "增值税发票", ["金额"], allow_windowing=True
        )
    assert result["truncated"] is True
    assert result["failed_windows"] == [0]
    assert result["windows"] == len(windows)
    assert result["fields"]["金额"] == "1234.50"


def test_b8_truncated_extraction_makes_run_partial_and_document_not_done(
    world: World, workdir: Path
) -> None:
    """㊿ 抽取不完整 ⇒ run ``partial``、文档**不得 done**、stats 留 ``prompt_output_truncated``。"""

    path = _inputs(workdir)["native_pdf"]
    db = session_for(world.tenant_a)
    try:
        document, task = _new_doc_task(db, world, path=path, file_type="pdf", flags=_flags("on"), tag="trunc")
        original = ocr_service._llm_extract_fields_from_text

        def _truncated(*args, **kwargs):
            payload = original(*args, **kwargs)
            payload["truncated"] = True
            payload["failed_windows"] = [1]
            payload["windows"] = 2
            return payload

        import unittest.mock as mock

        with mock.patch.object(ocr_service, "_llm_extract_fields_from_text", _truncated):
            outcome = _ingest_live(db, world, document, task, case="native_pdf")
        assert outcome["ctx"].run.status == "partial"
        assert outcome["ctx"].run.stats.get("prompt_output_truncated") is True
        db.refresh(document)
        assert document.ocr_status != "done"
    finally:
        db.close()


def test_b9_off_long_text_keeps_single_call_and_truncated_prompt(world: World, workdir: Path) -> None:
    """㊾b ``off`` 档 >4000 字：**单次** LLM 调用 + ``text[:4000]``（与旧路径同次数同长度）。

    冻结参考里 ``long_pdf`` 记录的就是 HEAD 上的旧行为（1 次调用 / 4000 字提示词）；
    本用例再对"当前 off"做同口径断言，防止窗口化漏门控到 off。
    """

    reference = {case["case"]: case for case in golden_stubs.load_reference()["cases"]}
    frozen = reference["long_pdf"]
    assert frozen["llm_calls"] == 1
    path = _inputs(workdir)["long_pdf"]
    db = session_for(world.tenant_a)
    try:
        document, task = _new_doc_task(db, world, path=path, file_type="pdf", flags=_flags("off"), tag="longoff")
        with golden_stubs.patched() as recorder:
            ocr_task_service._process_single_doc(
                task.id, world.tenant_a, document.id,
                {"field_list": list(golden_stubs.FIELD_LIST), "rendered_instructions": None},
            )
        assert recorder.llm.calls == 1, "off 档不得窗口化（必须与旧路径同调用次数）"
        assert recorder.llm.prompt_chars == frozen["prompt_chars"]
        # 提示词 = 模板 + text[:4000]：长度相差恰好 len(全文) - 4000
        assert len(golden_stubs.LONG_NATIVE_TEXT) > 4000
        assert recorder.llm.prompt_chars[0] == frozen["prompt_chars"][0]
        db.expire_all()
        fresh = db.get(Document, document.id)
        assert fresh.ocr_text == golden_stubs.LONG_NATIVE_TEXT  # ocr_text 仍存全文
    finally:
        db.close()


def test_b10_live_ocr_text_is_run_original_not_span_rebuild(world: World, workdir: Path) -> None:
    """⑤⓪b live ``ocr_text`` == 运行原文；``text_page_ranges`` 覆盖全文（含 VLM 独有文本）。

    场景：OCR 桩每页给两行，而 layout（本地行坐标）每页只给一行 ⇒ span 重建必然丢行。
    投影必须写**原文**，区间必须覆盖到被 span 丢掉的那些字符。
    """

    path = workdir / "scan_2p_text.pdf"
    _make_pdf(path, 2, marker=golden_stubs.MARKER_SCAN)
    db = session_for(world.tenant_a)
    try:
        document, task = _new_doc_task(db, world, path=path, file_type="pdf", flags=_flags("on"), tag="livetext")

        def _first_line_only(image_path, _min_confidence=0.35):
            return [golden_stubs._fixed_extract_layout_spans(image_path)[0]]

        import unittest.mock as mock

        with golden_stubs.patched(), mock.patch.object(
            ocr_service, "extract_layout_spans", _first_line_only
        ):
            outcome = ocr_task_service.run_evidence_ocr(
                db, tenant_id=world.tenant_a, doc=document, task=task, mode=ingest.MODE_LIVE,
                key_fields=list(golden_stubs.FIELD_LIST), extra_instructions=None,
                idempotency_key=f"test:{task.id}", runs_as="test",
            )
        db.commit()
        db.refresh(document)
        run_text = outcome["result"]["text"]
        assert run_text == "\n".join(golden_stubs.OCR_PAGE_TEXT)
        assert document.ocr_text == run_text, "live ocr_text 必须是 run 原文，不是 span 重建"
        # span 只有每页一行（重建会短），但原文完整 ⇒ 证明"无损"
        spans = list(
            db.execute(
                select(ev.EvidenceSpan).where(ev.EvidenceSpan.revision_id == outcome["ctx"].revision.id)
            ).scalars()
        )
        rebuilt = "\n\n".join(
            "\n".join(span.text for span in sorted(spans, key=lambda item: item.ordinal) if span.page_no == page_no)
            for page_no in (1, 2)
        )
        assert len(document.ocr_text) > len(rebuilt)
        ranges = document.evidence_projection["text_page_ranges"]
        assert ranges[-1]["end"] == len(document.ocr_text)
        for page_no, expected in zip((1, 2), golden_stubs.OCR_PAGE_TEXT):
            entry = next(item for item in ranges if item["page"] == page_no)
            assert document.ocr_text[entry["start"] : entry["end"]] == expected
    finally:
        db.close()


# ============================================================================
# C checkpoint：状态机 / 恢复 / 幂等 / reconcile
# ============================================================================


@pytest.mark.parametrize("run_status", list(ev.RUN_STATUSES))
@pytest.mark.parametrize("page_status", list(ev.PAGE_INGEST_STATUSES))
def test_c1_done_iff_every_page_done_and_run_done(page_status: str, run_status: str) -> None:
    """⑤① 穷举（页状态 × run 状态）：``done ⇔ 全页 done ∧ run done``。"""

    pages = [SimpleNamespace(ingest_status=page_status)]
    run = SimpleNamespace(status=run_status)
    status = ingest.compute_document_ocr_status(pages, run)
    assert status in ("pending", "done", "partial", "failed")
    assert (status == "done") == (page_status == "done" and run_status == "done")


@pytest.mark.parametrize("first", list(ev.PAGE_INGEST_STATUSES))
@pytest.mark.parametrize("second", list(ev.PAGE_INGEST_STATUSES))
def test_c2_two_page_combinations(first: str, second: str) -> None:
    """⑤② 两页组合穷举：只要有一页不是 done，文档就**不得 done**。"""

    pages = [
        SimpleNamespace(ingest_status=first),
        SimpleNamespace(ingest_status=second),
    ]
    run = SimpleNamespace(status="done")
    status = ingest.compute_document_ocr_status(pages, run)
    assert (status == "done") == (first == "done" and second == "done")
    assert ingest.compute_document_ocr_status([], run) == "pending"
    assert ingest.compute_document_ocr_status(pages, None) == "pending"


def test_c3_resume_only_reruns_unfinished_pages(world: World, workdir: Path) -> None:
    """⑤③ 恢复只重跑未完成页（桩记录页号）：done 页**不重读不重跑**。"""

    path = _make_pdf(workdir / "scan_3p_resume.pdf", 3, marker=golden_stubs.MARKER_SCAN)
    db = session_for(world.tenant_a)
    try:
        document, task = _new_doc_task(db, world, path=path, file_type="pdf", flags=_flags("on"), tag="resume")
        with golden_stubs.patched() as recorder:
            recorder.ocr.fail_indexes = {1}
            ocr_task_service.run_evidence_ocr(
                db, tenant_id=world.tenant_a, doc=document, task=task, mode=ingest.MODE_LIVE,
                key_fields=list(golden_stubs.FIELD_LIST), extra_instructions=None,
                idempotency_key=f"test:{task.id}", runs_as="test",
            )
            first_calls = list(recorder.ocr.calls)
        db.commit()
        assert first_calls == ["page_0.png", "page_1.png", "page_2.png"]
        db.refresh(document)
        assert document.ocr_status == "partial"
        run = db.execute(
            select(ev.OcrRun)
            .where(ev.OcrRun.document_id == document.id)
            .order_by(ev.OcrRun.created_at.desc())
            .limit(1)
        ).scalars().one()
        revision_id = run.revision_id
        assert ingest.resumable_page_numbers(
            db, db.get(ev.DocumentRevision, revision_id), expected_page_count=3
        ) == [2]

        # 第二次任务（新幂等键 = 新 run）：只应渲染第 2 页
        document2 = db.get(Document, document.id)
        task2 = OcrTask(
            tenant_id=world.tenant_a, rule_set_id=world.rule_set_a, scope="single_doc",
            doc_id=document.id, contract_id=world.contract_a, total_count=1, stage="恢复",
            status="pending", feature_flags_snapshot=_flags("on"),
        )
        db.add(task2)
        db.commit()
        with golden_stubs.patched() as recorder:
            outcome = ocr_task_service.run_evidence_ocr(
                db, tenant_id=world.tenant_a, doc=document2, task=task2, mode=ingest.MODE_LIVE,
                key_fields=list(golden_stubs.FIELD_LIST), extra_instructions=None,
                idempotency_key=f"test:{task2.id}", runs_as="test",
            )
            second_calls = list(recorder.ocr.calls)
        db.commit()
        assert second_calls == ["page_1.png"], "恢复只应重跑未完成页（OCR/LLM 层面）"
        # 渲染也必须按 scope：done 页既不重读也不重渲染（scope 判定在 get_pixmap 之前）
        rendered = [
            material.page_no
            for material in ocr_service.iter_render_pages(str(path), page_scope=[2])
        ]
        assert rendered == [2]
        native_scoped = [
            material.page_no
            for material in ocr_service.read_native_pages(
                str(_inputs(workdir)["native_pdf"]), page_scope=[2]
            )
        ]
        assert native_scoped == [2]
        assert outcome["ctx"].run.page_scope == [2]
        assert outcome["ctx"].run.parent_run_id == run.id
        assert outcome["ctx"].run.attempt >= 2
        pages = _pages(db, revision_id)
        assert [page.ingest_status for page in pages] == ["done", "done", "done"]
        db.refresh(document2)
        assert document2.ocr_status == "done"
    finally:
        db.close()


def test_c4_span_and_candidate_upsert_is_idempotent(world: World, workdir: Path) -> None:
    """⑤④ 指纹幂等：同一 run 重放不会产生重复 span / 候选行。"""

    path = workdir / "scan_2p_idem.pdf"
    _make_pdf(path, 2, marker=golden_stubs.MARKER_SCAN)
    db = session_for(world.tenant_a)
    try:
        document, task = _new_doc_task(db, world, path=path, file_type="pdf", flags=_flags("on"), tag="idem")
        outcome = _ingest_live(db, world, document, task, case="scanned_pdf")
        revision = outcome["ctx"].revision
        run = outcome["ctx"].run
        before = (
            len(list(db.execute(select(ev.EvidenceSpan).where(ev.EvidenceSpan.revision_id == revision.id)).scalars())),
            len(list(db.execute(select(ev.FactCandidate).where(ev.FactCandidate.ocr_run_id == run.id)).scalars())),
        )
        materials = [
            ingest.material_from_dict(item)
            for item in list(outcome["result"]["page_materials"])
        ]
        for _ in range(2):
            for material in materials:
                ingest.ingest_page_material(db, outcome["ctx"], material)
            db.commit()
        after = (
            len(list(db.execute(select(ev.EvidenceSpan).where(ev.EvidenceSpan.revision_id == revision.id)).scalars())),
            len(list(db.execute(select(ev.FactCandidate).where(ev.FactCandidate.ocr_run_id == run.id)).scalars())),
        )
        assert before == after
    finally:
        db.close()


def test_c5_reconcile_fails_run_and_running_pages_and_document_not_done(
    world: World, workdir: Path
) -> None:
    """⑤⑤ reconcile：run 与 running 页置 failed，live 档文档状态被重算（**不会停在 done**）。"""

    path = workdir / "scan_2p_reconcile.pdf"
    _make_pdf(path, 2, marker=golden_stubs.MARKER_SCAN)
    db = session_for(world.tenant_a)
    try:
        document, task = _new_doc_task(db, world, path=path, file_type="pdf", flags=_flags("on"), tag="rec")
        document.ocr_status = "done"  # 伪造"停在 done"，验证 reconcile 会纠正
        db.commit()
        with golden_stubs.patched():
            outcome = ocr_task_service.run_evidence_ocr(
                db, tenant_id=world.tenant_a, doc=document, task=task, mode=ingest.MODE_LIVE,
                key_fields=list(golden_stubs.FIELD_LIST), extra_instructions=None,
                idempotency_key=ingest.task_run_key("ocr-task", task.id), runs_as="test",
            )
        db.commit()
        run = outcome["ctx"].run
        page = _pages(db, run.revision_id)[0]
        # 人工把 run / 页推回"进行中"，模拟进程被杀
        run.status = "running"
        run.finished_at = None
        ingest.mark_page(db, page, "running")
        task.status = "running"
        db.commit()

        swept = ocr_task_service.reconcile_stale_tasks(db, tenant_id=world.tenant_a, force_all=True)
        assert swept >= 1
        db.refresh(run)
        db.refresh(page)
        db.refresh(document)
        assert run.status == "failed"
        assert page.ingest_status == "failed" and page.error == ingest.PAGE_ERROR_INTERRUPTED
        assert document.ocr_status != "done"
    finally:
        db.close()


def test_c6_expected_page_count_blocks_done() -> None:
    """⑤⑥b 缺页行 ⇒ **不得 done**（应有页数 > 已落库页行数时显式拒绝）。"""

    done_page = SimpleNamespace(ingest_status="done")
    run = SimpleNamespace(status="done")
    assert ingest.compute_document_ocr_status([done_page], run, 1) == "done"
    # 应有 3 页却只有 1 行页记录（其余页还没跑到 / 落库失败）⇒ 不是完成
    assert ingest.compute_document_ocr_status([done_page], run, 3) == "partial"
    assert ingest.compute_document_ocr_status([done_page], run, None) == "done"
    assert ingest.compute_document_ocr_status([], run, 3) == "pending"


def test_c7_attempt_count_counts_first_processing_and_resume(world: World, workdir: Path) -> None:
    """⑤⑦b ``attempt_count`` ＝"该页被处理的次数（含首次）"；done 页恢复时不变。"""

    path = _make_pdf(workdir / "scan_3p_attempt.pdf", 3, marker=golden_stubs.MARKER_SCAN)
    db = session_for(world.tenant_a)
    try:
        document, task = _new_doc_task(db, world, path=path, file_type="pdf", flags=_flags("on"), tag="attempt")
        with golden_stubs.patched() as recorder:
            recorder.ocr.fail_indexes = {1}
            outcome = ocr_task_service.run_evidence_ocr(
                db, tenant_id=world.tenant_a, doc=document, task=task, mode=ingest.MODE_LIVE,
                key_fields=list(golden_stubs.FIELD_LIST), extra_instructions=None,
                idempotency_key=f"test:{task.id}", runs_as="test",
            )
        db.commit()
        pages = {page.page_no: page for page in _pages(db, outcome["ctx"].revision.id)}
        assert {no: page.attempt_count for no, page in pages.items()} == {1: 1, 2: 1, 3: 1}
        task2 = OcrTask(
            tenant_id=world.tenant_a, rule_set_id=world.rule_set_a, scope="single_doc",
            doc_id=document.id, contract_id=world.contract_a, total_count=1, stage="恢复",
            status="pending", feature_flags_snapshot=_flags("on"),
        )
        db.add(task2)
        db.commit()
        with golden_stubs.patched():
            ocr_task_service.run_evidence_ocr(
                db, tenant_id=world.tenant_a, doc=document, task=task2, mode=ingest.MODE_LIVE,
                key_fields=list(golden_stubs.FIELD_LIST), extra_instructions=None,
                idempotency_key=f"test:{task2.id}", runs_as="test",
            )
        db.commit()
        db.expire_all()
        resumed = {page.page_no: page for page in _pages(db, outcome["ctx"].revision.id)}
        # done 页（1、3）不被重新 claim；只有失败页 2 计到第二次
        assert {no: page.attempt_count for no, page in resumed.items()} == {1: 1, 2: 2, 3: 1}
    finally:
        db.close()


# ============================================================================
# D run 的填写规则
# ============================================================================


def test_d1_run_fields_and_prompt_snapshot_shape(world: World, workdir: Path) -> None:
    """⑤⑥ ``OcrRun`` 填引擎/模型/参数/开关快照；``prompt_snapshot`` 形状契约（无正文、无伪版本）。"""

    path = _inputs(workdir)["scanned_pdf"]
    db = session_for(world.tenant_a)
    try:
        document, task = _new_doc_task(db, world, path=path, file_type="pdf", flags=_flags("on"), tag="run")
        outcome = _ingest_live(db, world, document, task, case="scanned_pdf")
        run = outcome["ctx"].run
        assert run.run_kind in ev.RUN_KINDS
        assert run.engine
        assert run.config.get("dpi") == 200
        assert run.feature_flags_snapshot["flags"]["evidence.v2_mode"]["effective"] == "on"
        assert run.status == "done" and run.page_scope == [1, 2]
        assert run.attempt == 1
        snapshot = run.prompt_snapshot
        assert set(snapshot) == {"prompt_keys", "rendered_sha256", "resolved_version"}
        assert len(snapshot["rendered_sha256"]) == 64
        assert snapshot["prompt_keys"] == list(ingest.prompt_keys_for("pdf"))
        assert all(isinstance(key, str) and key.startswith("ocr.") for key in snapshot["prompt_keys"])
        # 不存正文：序列化后不得出现任何提示词正文片段
        blob = json.dumps(snapshot, ensure_ascii=False)
        assert "{{" not in blob and "text}" not in blob
        from app.prompt_templates import PROMPT_TEMPLATES

        for key in snapshot["prompt_keys"]:
            body = str(PROMPT_TEMPLATES.get(key, ""))[:24]
            if body.strip():
                assert body not in blob
        # model 拿不到就如实 NULL（不伪造）
        assert run.model_name is None or isinstance(run.model_name, str)
    finally:
        db.close()


def test_d2_idempotency_key_hits_existing_row(world: World) -> None:
    """⑤⑦ 幂等键命中既有 run（重放不是新证据行）。"""

    db = session_for(world.tenant_a)
    try:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document)
        first = ingest.claim_run(
            db, document=document, revision=revision, run_kind="scanned_ocr",
            page_scope=[1], idempotency_key="same-key",
        )
        second = ingest.claim_run(
            db, document=document, revision=revision, run_kind="scanned_ocr",
            page_scope=[1], idempotency_key="same-key",
        )
        assert first.id == second.id
        assert ingest.latest_run(db, revision).id == first.id
    finally:
        db.close()


# ============================================================================
# E 回滚：shadow 失败保留旧结果 / live 失败绝不 done
# ============================================================================


def test_e1_shadow_failure_keeps_legacy_and_records_failure(world: World, workdir: Path) -> None:
    """⑤⑧ shadow 档 V2 写失败：旧结果**逐字节不动** + 标记列记 shadow failure。"""

    path = workdir / "scan_2p_shadow.pdf"
    _make_pdf(path, 2, marker=golden_stubs.MARKER_SCAN)
    db = session_for(world.tenant_a)
    try:
        document, task = _new_doc_task(db, world, path=path, file_type="pdf", flags=_flags("shadow"), tag="shadow")
        import unittest.mock as mock

        with golden_stubs.patched(), mock.patch.object(
            ingest, "persist_spans", side_effect=RuntimeError("桩：影子写入失败")
        ):
            ocr_task_service._process_single_doc(
                task.id, world.tenant_a, document.id,
                {"field_list": list(golden_stubs.FIELD_LIST), "rendered_instructions": None},
            )
        db.expire_all()
        fresh = db.get(Document, document.id)
        row = golden_stubs.legacy_row_snapshot(db, document.id)
        # 官方结果 = 旧链路（与冻结参考同形状：这一份不是参考里的四类输入，只断言"非空且未被打断"）
        assert row["ocr_status"] == "done"
        assert row["extracted_fields"] == {"价税合计": 2000.0, "发票号码": "00999999"}
        assert row["ocr_layout"]["pages"]
        marker = fresh.evidence_projection
        assert marker.get("status") == proj.PROJECTION_STATUS_SHADOW_FAILED
        assert marker.get("shadow_failures")
        assert "影子写入失败" in marker["shadow_failures"][-1]["error"]
        # V2 影子数据整批回滚：不留半截 span，run 也被标成 failed（不是永远 running）
        revision = proj.current_revision(db, document)
        assert revision is not None
        assert (
            db.execute(select(ev.EvidenceSpan).where(ev.EvidenceSpan.revision_id == revision.id)).scalars().first()
            is None
        )
        shadow_run = ingest.latest_run(db, revision)
        assert shadow_run is not None and shadow_run.status == "failed"
    finally:
        db.close()


def test_e2_live_failure_never_marks_done(world: World, workdir: Path) -> None:
    """⑤⑨ live 档写入失败：run/页置 failed，文档**绝不 done**。"""

    path = workdir / "scan_2p_livefail.pdf"
    _make_pdf(path, 2, marker=golden_stubs.MARKER_SCAN)
    db = session_for(world.tenant_a)
    try:
        document, task = _new_doc_task(db, world, path=path, file_type="pdf", flags=_flags("on"), tag="livefail")
        import unittest.mock as mock

        with golden_stubs.patched(), mock.patch.object(
            ingest, "persist_spans", side_effect=RuntimeError("桩：live 写入失败")
        ):
            ocr_task_service._process_single_doc(
                task.id, world.tenant_a, document.id,
                {"field_list": list(golden_stubs.FIELD_LIST), "rendered_instructions": None},
            )
        db.expire_all()
        fresh = db.get(Document, document.id)
        assert fresh.ocr_status != "done"
        revision = proj.current_revision(db, fresh)
        assert revision is not None
        run = ingest.latest_run(db, revision)
        assert run is not None and run.status == "failed"
        assert all(page.ingest_status != "running" for page in _pages(db, revision.id))
    finally:
        db.close()


def test_e3_shadow_batch_runs_ocr_and_writes_legacy(world: World, workdir: Path) -> None:
    """⑤⑧b **shadow 档批量 OCR**必须真的跑（回归）：识别 → 旧列 → 影子证据。"""

    path = workdir / "scan_2p_shadowbatch.pdf"
    _make_pdf(path, 2, marker=golden_stubs.MARKER_SCAN)
    db = session_for(world.tenant_a)
    try:
        document, task = _new_doc_task(db, world, path=path, file_type="pdf", flags=_flags("shadow"), tag="shadowbatch")
        with golden_stubs.patched() as recorder:
            ocr_task_service._process_batch(
                task.id, world.tenant_a, [document.id],
                {str(document.id): {"field_list": list(golden_stubs.FIELD_LIST), "rendered_instructions": None}},
            )
            calls = list(recorder.ocr.calls)
        assert calls == ["page_0.png", "page_1.png"], "shadow 批量必须真的跑 OCR"
        db.expire_all()
        fresh = db.get(Document, document.id)
        row = proj.legacy_row_snapshot(db, fresh)
        assert row["ocr_status"] == "done" and row["extracted_fields"] == {
            "价税合计": 2000.0, "发票号码": "00999999",
        }
        assert fresh.evidence_projection.get("status") == proj.PROJECTION_STATUS_SHADOW
        task_row = db.get(OcrTask, task.id)
        assert task_row.success_count == 1 and task_row.status == "completed"
        # 影子档的另一半：证据层也真的写了（span 落库），但页面状态机不改官方状态
        revision = proj.current_revision(db, fresh)
        assert revision is not None
        assert db.execute(
            select(ev.EvidenceSpan).where(ev.EvidenceSpan.revision_id == revision.id)
        ).scalars().first() is not None
    finally:
        db.close()


def test_e3b_live_batch_runs_ocr_per_document(world: World, workdir: Path) -> None:
    """⑤⑧c **live 档批量 OCR**：每篇文档一条 run（幂等键必须放得进 varchar(64)）。"""

    path = workdir / "scan_2p_livebatch.pdf"
    _make_pdf(path, 2, marker=golden_stubs.MARKER_SCAN)
    db = session_for(world.tenant_a)
    try:
        document, task = _new_doc_task(db, world, path=path, file_type="pdf", flags=_flags("on"), tag="livebatch")
        with golden_stubs.patched() as recorder:
            ocr_task_service._process_batch(
                task.id, world.tenant_a, [document.id],
                {str(document.id): {"field_list": list(golden_stubs.FIELD_LIST), "rendered_instructions": None}},
            )
            calls = list(recorder.ocr.calls)
        assert calls == ["page_0.png", "page_1.png"], "live 批量必须真的跑 OCR"
        db.expire_all()
        fresh = db.get(Document, document.id)
        assert fresh.ocr_status == "done"
        revision = proj.current_revision(db, fresh)
        runs = list(
            db.execute(select(ev.OcrRun).where(ev.OcrRun.revision_id == revision.id)).scalars()
        )
        assert len(runs) == 1 and runs[0].status == "done"
        assert len(runs[0].idempotency_key or "") <= 64
        task_row = db.get(OcrTask, task.id)
        assert task_row.success_count == 1 and task_row.status == "completed"
    finally:
        db.close()


def test_e4_shadow_review_stage_runs_ocr_and_survives_shadow_failure(world: World, workdir: Path) -> None:
    """⑤⑨b **shadow 档审查链路 OCR**必须真的跑；影子失败只落标记，旧结果不动。"""

    from app.models import ReviewTask
    from app.services import review_service

    path = workdir / "scan_2p_shadowreview.pdf"
    _make_pdf(path, 2, marker=golden_stubs.MARKER_SCAN)
    db = session_for(world.tenant_a)
    try:
        document, _task = _new_doc_task(db, world, path=path, file_type="pdf", flags=_flags("shadow"), tag="shadowreview")
        review_task = ReviewTask(
            tenant_id=world.tenant_a,
            contract_id=world.contract_a,
            status="running",
            feature_flags_snapshot=_flags("shadow"),
        )
        db.add(review_task)
        db.commit()
        import unittest.mock as mock

        with golden_stubs.patched() as recorder, mock.patch.object(
            ingest, "persist_spans", side_effect=RuntimeError("桩：影子写入失败")
        ):
            review_service.ocr_stage_for_doc(
                db, world.tenant_a, review_task, document,
                evidence_mode=ingest.MODE_SHADOW, index=0, total=1,
            )
            calls = list(recorder.ocr.calls)
        assert calls == ["page_0.png", "page_1.png"], "shadow 审查链路必须真的跑 OCR"
        db.expire_all()
        fresh = db.get(Document, document.id)
        row = proj.legacy_row_snapshot(db, fresh)
        # 旧结果（官方事实）由旧链路写且未被影子失败回改
        assert row["ocr_status"] == "done"
        assert row["extracted_fields"] == {"价税合计": 2000.0, "发票号码": "00999999"}
        marker = fresh.evidence_projection
        assert marker.get("status") == proj.PROJECTION_STATUS_SHADOW_FAILED
        assert "影子写入失败" in marker["shadow_failures"][-1]["error"]
    finally:
        db.close()


# ============================================================================
# F 投影：三条守卫 + 只写 present/truncated + 文本/坐标
# ============================================================================


def _projection_fixture(db, document):
    revision = make_revision(db, document)
    page = make_page(db, revision, page_no=1, width=595.0, height=842.0)
    run = make_run(db, document, revision)
    span = make_span(
        db, revision, page, run=run, ordinal=0,
        body="申报总价：CNY 120,000.00", bbox=(48.0, 106.0, 257.0, 119.2),
    )
    return revision, page, run, span


def test_f1_only_present_and_truncated_write_values(world: World) -> None:
    """⑥⓪ 投影：``conflicting`` 等**不写值也不写状态标记**；``absent`` 删键；``truncated`` 写原文。"""

    db = session_for(world.tenant_a)
    try:
        document = make_document(db, world.tenant_a, world.contract_a)
        _revision, _page, run, _span = _projection_fixture(db, document)
        candidates = [
            make_candidate(db, document, _revision, run, field_key=key, body=key, status="present")
            for key in ("present_key", "truncated_key", "conflicting_key", "illegible_key", "unprocessed_key", "absent_key")
        ]
        facts = [
            make_canonical(db, document, field_key="present_key", slot_key="present_key@document",
                           status="present", selected=candidates[0], raw_text="A", normalized_value=1),
            make_canonical(db, document, field_key="truncated_key", slot_key="truncated_key@document",
                           status="truncated", raw_text="原文片段…", normalized_value=None),
            make_canonical(db, document, field_key="conflicting_key", slot_key="conflicting_key@document",
                           status="conflicting", raw_text="120000 / 132000", normalized_value=132000),
            make_canonical(db, document, field_key="illegible_key", slot_key="illegible_key@document",
                           status="illegible", raw_text="6,91?.00"),
            make_canonical(db, document, field_key="unprocessed_key", slot_key="unprocessed_key@document",
                           status="unprocessed"),
            make_canonical(db, document, field_key="absent_key", slot_key="absent_key@document",
                           status="absent"),
        ]
        assert len(facts) == 6
        payload = proj.build_projection(
            pages=[_page], spans=[_span], canonical_facts=facts,
            run_fields={"present_key": 1, "absent_key": "旧值", "untouched_key": "保留"},
        )
        fields = payload["fields"]
        assert fields["present_key"] == 1
        assert fields["truncated_key"] == "原文片段…"
        assert "absent_key" not in fields
        assert fields["untouched_key"] == "保留"
        for key in ("conflicting_key", "illegible_key", "unprocessed_key", "absent_key"):
            assert key not in fields, key
        # 不写状态标记（R9：前端会把 extracted_fields 整表回传）
        for value in fields.values():
            assert value not in ("conflicting", "illegible", "unprocessed", "not_found")
        assert payload["text"] == "申报总价：CNY 120,000.00"
        assert payload["text_page_ranges"] == [{"page": 1, "start": 0, "end": 19}]
        line = payload["layout"]["pages"][0]["lines"][0]
        left, top, right, bottom = line["bbox"]
        assert 0 <= left < right <= 1 and 0 <= top < bottom <= 1
        assert left == pytest.approx(48.0 / 595.0, abs=1e-6)
        assert bottom == pytest.approx(119.2 / 842.0, abs=1e-6)
        assert payload["layout"]["version"] == 2
    finally:
        db.close()


def test_f2_projection_writes_columns_and_marker(world: World) -> None:
    """⑥① ``project_document`` 落旧列 + 标记列；``__inferred_doc_type__`` 来自 run stats。"""

    db = session_for(world.tenant_a)
    try:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision, _page, run, _span = _projection_fixture(db, document)
        run.stats = {"inferred_doc_type": "出口报关单"}
        db.flush()
        proj.project_document(
            db, document, run=run, run_fields={"申报总价": 120000.0}, replace_fields=True
        )
        db.commit()
        db.refresh(document)
        assert document.extracted_fields["申报总价"] == 120000.0
        assert document.extracted_fields["__inferred_doc_type__"] == "出口报关单"
        assert document.ocr_text == "申报总价：CNY 120,000.00"
        assert document.ocr_layout["pages"][0]["page"] == 1
        marker = document.evidence_projection
        assert marker["status"] == proj.PROJECTION_STATUS_PROJECTED
        assert marker["version"] == proj.PROJECTION_VERSION
        assert marker["run_id"] == str(run.id)
        assert marker["text_page_ranges"] == [{"page": 1, "start": 0, "end": 19}]
        assert "text" not in marker and "正文" not in json.dumps(marker, ensure_ascii=False)
    finally:
        db.close()


def test_f3_drift_detector_reports_and_never_writes(world: World) -> None:
    """⑥② drift 只 SELECT 只报告：两次原始 SQL 快照逐字节相等 + AST 无写调用。"""

    db = session_for(world.tenant_a)
    try:
        document = make_document(db, world.tenant_a, world.contract_a)
        _revision, _page, run, _span = _projection_fixture(db, document)
        make_canonical(
            db, document, field_key="申报总价", slot_key="申报总价@document",
            status="present", raw_text="132000", normalized_value=132000.0,
        )
        proj.project_document(db, document, run=run, run_fields={"申报总价": 120000.0}, replace_fields=True)
        db.commit()
        before = proj.legacy_row_snapshot(db, document)
        reports = proj.detect_projection_drift(db, document)
        assert reports == [] or all("code" in item for item in reports)
        after = proj.legacy_row_snapshot(db, document)
        assert json.dumps(before, sort_keys=True, default=str) == json.dumps(
            after, sort_keys=True, default=str
        )
        # key_normalized 是 info 不是错误（已登记的第二写者：启动期键归一）
        document.doc_type = "出口报关单"
        document.extracted_fields = {"报关金额": 1.0}
        db.flush()
        codes = {item["code"]: item["severity"] for item in proj.detect_projection_drift(db, document)}
        assert proj.PROJECTION_DRIFT_KEY_NORMALIZED in codes
        assert codes[proj.PROJECTION_DRIFT_KEY_NORMALIZED] == "info"
        db.rollback()
    finally:
        db.close()


def _function_names_with_token(path: Path, tokens: tuple[str, ...]) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    skip_docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    skip_docstrings.add(id(body[0].value))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            local: list[str] = []
            for inner in ast.walk(node):
                hit = None
                if isinstance(inner, ast.Name):
                    hit = inner.id
                elif isinstance(inner, ast.Attribute):
                    hit = inner.attr
                elif isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                    if id(inner) not in skip_docstrings:
                        hit = inner.value
                if hit and any(token in hit for token in tokens):
                    local.append(node.name)
                    break
            if local:
                found.add(node.name)
    return found


def test_f4_legacy_column_names_confined_to_declared_functions() -> None:
    """⑥③ 守卫②：旧列名只允许出现在声明的 3 个函数里；ingest 模块**一个都不许有**。"""

    tokens = ev.LEGACY_PROJECTION_FORBIDDEN_NAMES
    projection_path = Path(_BACKEND_DIR) / "app" / "services" / "evidence_projection.py"
    allowed = set(proj.LEGACY_PROJECTION_ALLOWED_FUNCTIONS)
    offenders = _function_names_with_token(projection_path, tokens) - allowed
    assert offenders == set(), offenders
    assert set(proj.LEGACY_PROJECTION_ALLOWED_FUNCTIONS) == {
        "project_document",
        "previous_page_texts",
        "legacy_row_snapshot",
        "detect_projection_drift",
        # E4.3 门③ 的比较基线回填（只读；marker 自证相符才回填）
        "recover_page_texts",
    }
    # 声明的只读函数可以读旧列，但**写**只允许 project_document 一个
    writers = set()
    tree = ast.parse(projection_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for inner in ast.walk(node):
            target = None
            if isinstance(inner, ast.Assign) and isinstance(inner.targets[0], ast.Attribute):
                target = inner.targets[0].attr
            if target in tokens:
                writers.add(node.name)
    assert writers == {"project_document"}, writers
    ingest_path = Path(_BACKEND_DIR) / "app" / "services" / "evidence_ingest_service.py"
    assert _function_names_with_token(ingest_path, tokens) == set()
    # E4.3 质量门同样**一个旧列名都不许有**（它只读证据表 + run 的逐页原文）
    gate_path = Path(_BACKEND_DIR) / "app" / "services" / "evidence_quality_gate.py"
    assert _function_names_with_token(gate_path, tokens) == set()
    # 守卫①（依赖方向）：两个新模块不得 import 旧写路径
    banned = ("ocr_task_service", "ocr_service", "review_service", "contract_service", "database")
    for path in (projection_path, ingest_path):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        modules: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.append(node.module)
        assert not [name for name in modules if any(bad in name for bad in banned)], path.name


def test_f5_drift_detector_has_no_write_calls() -> None:
    """⑥④ 守卫③（AST）：``detect_projection_drift`` 里没有任何写调用。"""

    tree = ast.parse(
        (Path(_BACKEND_DIR) / "app" / "services" / "evidence_projection.py").read_text(encoding="utf-8")
    )
    writes = {"add", "add_all", "delete", "flush", "commit", "rollback", "begin", "begin_nested"}
    target = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "detect_projection_drift"
    )
    offenders = [
        inner.func.attr
        for inner in ast.walk(target)
        if isinstance(inner, ast.Call)
        and isinstance(inner.func, ast.Attribute)
        and inner.func.attr in writes
    ]
    assert offenders == []
    # 只允许 SELECT：所有 db.execute 的实参都是 select(...) / text(...) 且 text 里只有 SELECT
    for inner in ast.walk(target):
        if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute) and inner.func.attr == "execute":
            assert inner.args, "execute 必须有实参"
            source = ast.unparse(inner.args[0])
            assert source.startswith("select(") or "SELECT" in source.upper(), source
            assert "UPDATE" not in source.upper() and "DELETE" not in source.upper()


#: ``documents.ocr_status`` 允许的写入者（文件 → 函数）。
OCR_STATUS_WRITERS: dict[str, set[str]] = {
    # live 档唯一写点（状态机判定）
    "evidence_ingest_service.py": {"apply_document_ocr_status"},
    # 旧链路写点（off/shadow 官方结果）与失败分支（live 除外，见 mark_evidence_failed）
    "ocr_task_service.py": {"_write_legacy_result", "_process_single_doc", "_process_batch"},
    # 审查链路的旧写点（off 档）
    "review_service.py": {"ocr_stage_for_doc"},
    "contract_service.py": set(),
    # E5.1：规划器只写 extraction_plans / extraction_needs / rule_findings，
    # **不碰** documents.ocr_status（登记为"零写点"⇒ 将来真去写就会变红）
    "evidence_planner.py": set(),
    # E4.3 质量门**永远不写** ocr_status（只写 run.stats 与 canonical conflicting）
    "evidence_quality_gate.py": set(),
    # E5.2：检索器与区域重读**都不写** documents.ocr_status（登记为"零写点"⇒ 将来真去写就变红）
    "evidence_retriever.py": set(),
    "targeted_vision_reader.py": set(),
}


def _ocr_status_writer_functions(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    writers: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for inner in ast.walk(node):
            if (
                isinstance(inner, ast.Assign)
                and isinstance(inner.targets[0], ast.Attribute)
                and inner.targets[0].attr == ingest.DOCUMENTS_STATUS_COLUMN
            ):
                writers.add(node.name)
            if (
                isinstance(inner, ast.Call)
                and isinstance(inner.func, ast.Name)
                and inner.func.id == "setattr"
                and len(inner.args) >= 2
                and (
                    (
                        isinstance(inner.args[1], ast.Constant)
                        and inner.args[1].value == ingest.DOCUMENTS_STATUS_COLUMN
                    )
                    or (
                        isinstance(inner.args[1], ast.Name)
                        and inner.args[1].id == "DOCUMENTS_STATUS_COLUMN"
                    )
                )
            ):
                writers.add(node.name)
    return writers


def test_f6_ingest_status_writers_are_exactly_declared() -> None:
    """⑥⑤ ``ocr_status`` 的写入者**恰好**是声明的那些（live 档唯一写点 + 旧链路写点）。

    扫描面覆盖 ``ocr_task_service`` / ``review_service``（本次出事的两个文件）以及
    E5.1/E5.2 的新模块，不是只看一处——否则"live 档唯一写点"只是局部事实。
    """

    for name, allowed in OCR_STATUS_WRITERS.items():
        path = Path(_BACKEND_DIR) / "app" / "services" / name
        assert _ocr_status_writer_functions(path) == allowed, name


# ============================================================================
# G 红线 2：人工修正沉淀
# ============================================================================


def _prepare_ocr_document(db, world: World, workdir: Path, tag: str):
    path = workdir / f"scan_2p_{tag}.pdf"
    _make_pdf(path, 2, marker=golden_stubs.MARKER_SCAN)
    document, task = _new_doc_task(db, world, path=path, file_type="pdf", flags=_flags("on"), tag=tag)
    _ingest_live(db, world, document, task, case="scanned_pdf")
    return document


def test_g1_human_correction_emits_new_run_candidates_and_projection(
    world: World, workdir: Path, monkeypatch
) -> None:
    """⑥⑥ 人工修正：新 ``human_correction`` run + 新候选 + 两段式取代 + 投影反映修正。"""

    db = session_for(world.tenant_a)
    try:
        document = _prepare_ocr_document(db, world, workdir, "corr")
        before_candidates = list(
            db.execute(select(ev.FactCandidate).where(ev.FactCandidate.document_id == document.id)).scalars()
        )
        assert before_candidates
        monkeypatch.setattr(
            contract_service, "capture_task_context", lambda *a, **k: (_flags("on"), "test")
        )
        contract_service.update_doc_ocr_fields(
            db,
            world.tenant_a,
            document.id,
            {"价税合计": "3,456.00", "发票号码": "00999999"},
            has_stamp=True,
            update_has_stamp=True,
        )
        db.expire_all()
        # 同一类修正出现第二次 ⇒ 必须能看出"取代链"（旧裁决留痕、不 UPDATE）
        contract_service.update_doc_ocr_fields(
            db, world.tenant_a, document.id, {"价税合计": "3,500.00", "发票号码": "00999999"}
        )
        db.expire_all()
        document = db.get(Document, document.id)
        runs = list(
            db.execute(
                select(ev.OcrRun).where(ev.OcrRun.document_id == document.id).order_by(ev.OcrRun.created_at)
            ).scalars()
        )
        correction_runs = [run for run in runs if run.run_kind == "human_correction"]
        assert len(correction_runs) == 2  # 两次修正 = 两条 run（不是覆盖）
        run = correction_runs[-1]
        new_candidates = list(
            db.execute(
                select(ev.FactCandidate).where(ev.FactCandidate.ocr_run_id == run.id)
            ).scalars()
        )
        assert {candidate.field_key for candidate in new_candidates} >= {"价税合计", "发票号码"}
        assert all(candidate.origin == "human_correction" for candidate in new_candidates)
        # 旧候选全部留痕（追加型，一行都没少）
        still_there = list(
            db.execute(select(ev.FactCandidate).where(ev.FactCandidate.document_id == document.id)).scalars()
        )
        assert len(still_there) > len(before_candidates) + len(new_candidates)
        assert {candidate.id for candidate in before_candidates} <= {c.id for c in still_there}
        # canonical：新 active 值 + 旧行被取代（superseded_by 不为空）
        facts = list(
            db.execute(
                select(ev.CanonicalFact).where(ev.CanonicalFact.document_id == document.id)
            ).scalars()
        )
        active = {fact.field_key: fact for fact in facts if fact.superseded_by_fact_id is None}
        superseded = [fact for fact in facts if fact.superseded_by_fact_id is not None]
        assert active["价税合计"].normalized_value == 3500.0
        assert active["has_stamp"].normalized_value is True
        assert superseded, "第二次修正必须留下被取代的旧裁决"
        assert all(fact.superseded_at is not None for fact in superseded)
        # 投影反映修正
        assert document.extracted_fields["价税合计"] == 3500.0
        assert document.has_stamp is True
    finally:
        db.close()


def test_g2_deleted_key_becomes_absent_and_disappears_from_projection(
    world: World, workdir: Path, monkeypatch
) -> None:
    """⑥⑦ 删除键 ⇒ ``absent`` 裁决（候选词表没有 absent）且投影里**消失**。"""

    db = session_for(world.tenant_a)
    try:
        document = _prepare_ocr_document(db, world, workdir, "del")
        assert "发票号码" in (document.extracted_fields or {})
        monkeypatch.setattr(
            contract_service, "capture_task_context", lambda *a, **k: (_flags("on"), "test")
        )
        contract_service.update_doc_ocr_fields(
            db, world.tenant_a, document.id, {"价税合计": 2000.0}
        )
        db.expire_all()
        document = db.get(Document, document.id)
        assert "发票号码" not in (document.extracted_fields or {})
        absent = list(
            db.execute(
                select(ev.CanonicalFact).where(
                    ev.CanonicalFact.document_id == document.id,
                    ev.CanonicalFact.field_key == "发票号码",
                    ev.CanonicalFact.status == "absent",
                )
            ).scalars()
        )
        assert absent
        # 候选词表里没有 absent（删除只能落裁决）
        assert "absent" not in ev.CANDIDATE_STATUSES
    finally:
        db.close()


def test_g3_shadow_correction_writes_candidates_only(world: World, workdir: Path, monkeypatch) -> None:
    """⑥⑧ shadow 档人工修正：只写候选，旧字段不动（官方结果零副作用）。

    E4.3 起，**live 档质量门**会把"同一字段多页异值"落成 canonical ``conflicting``
    （门⑤ 的正式产出，本夹具的两页价税合计确实不同）⇒ 本用例的判据收紧为
    "**影子修正这一跑新增 0 条裁决**"，而不是"文档没有任何裁决"。
    """

    db = session_for(world.tenant_a)
    try:
        document = _prepare_ocr_document(db, world, workdir, "shadowcorr")
        before_fields = dict(document.extracted_fields or {})
        before_canonical = {
            row.id
            for row in db.execute(
                select(ev.CanonicalFact).where(ev.CanonicalFact.document_id == document.id)
            ).scalars()
        }
        monkeypatch.setattr(
            contract_service, "capture_task_context", lambda *a, **k: (_flags("shadow"), "test")
        )
        contract_service.update_doc_ocr_fields(
            db, world.tenant_a, document.id, {"价税合计": 999.0}
        )
        db.expire_all()
        document = db.get(Document, document.id)
        assert dict(document.extracted_fields or {}) == before_fields
        run = db.execute(
            select(ev.OcrRun).where(ev.OcrRun.run_kind == "human_correction").order_by(ev.OcrRun.created_at.desc())
        ).scalars().first()
        assert run is not None and run.status == "done"
        after_canonical = {
            row.id
            for row in db.execute(
                select(ev.CanonicalFact).where(ev.CanonicalFact.document_id == document.id)
            ).scalars()
        }
        assert after_canonical == before_canonical, "影子修正不得新增任何裁决"
    finally:
        db.close()


# ============================================================================
# H 触发器：页内容列冻结（DB 层，摘掉 ORM 守卫后独立生效）
# ============================================================================


def test_h1_page_content_frozen_but_status_mutable_in_db(world: World) -> None:
    """⑥⑨ 摘掉 ORM 守卫后 raw SQL 改 ``width`` 报 55000、改 ``ingest_status`` 放行。"""

    db = session_for(world.tenant_a)
    try:
        document = make_document(db, world.tenant_a, world.contract_a)
        revision = make_revision(db, document)
        page = make_page(db, revision, page_no=1, width=595.0, height=842.0)
        db.commit()
        page_id = str(page.id)
    finally:
        db.close()

    from sqlalchemy.orm import Session as _Session

    event.remove(_Session, "before_flush", ev.EVIDENCE_IMMUTABILITY_HANDLER)
    try:
        with engine.connect() as conn:
            with pytest.raises(DBAPIError) as excinfo:
                conn.execute(
                    text("UPDATE document_pages SET width = 600 WHERE id = :id"), {"id": page_id}
                )
            assert "55000" in str(excinfo.value.orig) or "内容列冻结" in str(excinfo.value.orig)
            conn.rollback()
        with engine.connect() as conn:
            conn.execute(
                text(
                    "UPDATE document_pages SET ingest_status = 'partial', attempt_count = 2, "
                    "error = 'raw' WHERE id = :id"
                ),
                {"id": page_id},
            )
            conn.commit()
            status = conn.execute(
                text("SELECT ingest_status, attempt_count FROM document_pages WHERE id = :id"),
                {"id": page_id},
            ).one()
            assert status[0] == "partial" and status[1] == 2
    finally:
        ev.register_evidence_guards()


def test_h2_migration_installs_six_triggers_and_keeps_five_specs() -> None:
    """⑥⑳ ``TRIGGER_SPECS`` 保持 5；页冻结触发器**单独**声明，装后自检覆盖 6 个。"""

    from app.migrations import evidence_v2 as mig

    assert len(mig.TRIGGER_SPECS) == 5
    assert len(mig.PAGE_FREEZE_TRIGGER_SPECS) == 1
    assert len(mig.ALL_TRIGGER_SPECS) == 6
    assert mig.PAGE_FREEZE_STATUS_COLUMNS == ev.PAGE_MUTABLE_COLUMNS_ON_INGEST
    mig.apply_evidence_v2_migration(engine)
    with engine.connect() as conn:
        for table, trigger, _events in mig.ALL_TRIGGER_SPECS:
            assert mig.evidence_trigger_installed(conn, table, trigger), trigger
