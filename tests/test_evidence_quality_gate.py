# -*- coding: utf-8 -*-
"""Task E4.3 验收测试：基础 OCR 覆盖与质量门（C1–C4）。

覆盖计划 §5 的 A–G 七组：

- **A 契约**：黄金四码的 severity **从 manifest 实测**（不手抄）；未登记码全兜底
  （``info`` + 只计数 + 决策强制等证据）；门模块**零业务词表**（AST，并植入违规验证守卫
  有牙齿）；``normalize_for_compare`` **只用于比较**（span.text 逐字不变）；阈值与 KNOB 同源。
- **B 门①**：缺页 / 图不可解析 / 几何未知；**页数未知不伪造**；DOCX 尺寸 NULL 不算异常；
  黄金介质矩阵零完整性异常。
- **C 门②**：空白页 / 覆盖率相对不足 / 单页跳过 / 几何未知跳过 / 改 KNOB 由绿转红。
- **D 门④**：截断（含文档级归末页）/ 未处理（含单页文档级归该页）/ 不可辨认 / 低置信占比；
  全 NULL 置信度不报；低于 ``min_confidence`` 的 span 不在范围内（记录下界）。
- **E 门③**：**原始目标场景**（本地行 ``备注：共计美元 USD 1,234.50``、VLM 文本无、字段空
  ⇒ ``token_coverage_gap``@1 warning + ``awaiting_evidence``）；分子分母记账；同上下文异值；
  歧义不报；全角/空白变体等价；text_layer 不参与；裸整数不是关键 token；日期缺失；
  ``fact_state`` 只允许 ``not_found``；黄金 USD 用例零页异常。
- **F 门⑤**：两页异值（=黄金）/ 同页多值 / 排除项 / 数值归一不假冲突 /
  canonical ``conflicting``（``decided_by='system'``、两段式取代、payload 逐字段对黄金）。
- **G 决策与接线**：决策优先级；``off`` 档**零调用**且把门 patch 成 raise 仍逐字节相同；
  shadow 只写影子 run；live 冻结 ``gate_version`` 与阈值；门失败只记录不上抛；
  ``recompute`` 刷新 + 留 ``previous_thresholds``；质量码**不产生 rule_findings**；封顶被上报。

数据与安全：纯函数用例用 ``SimpleNamespace`` 桩（无 DB）；落库/接线用例用
``tests/evidence_world.py`` 的 ``world`` 夹具（独占 ``*_test`` 库）+ ``golden_stubs``
（不联网、不碰真 Neo4j）。**安全闸门**：``db_safety.bind_test_database()`` 必须早于任何
``app.*`` 导入（独立脚本入口缺 ``_test`` DSN 时退出码 2）。
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.normpath(os.path.join(_TEST_DIR, "..", "backend"))
_GOLDEN_DIR = os.path.join(_TEST_DIR, "golden")
for _candidate in (_TEST_DIR, _GOLDEN_DIR, _BACKEND_DIR):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于任何 app.* 导入（独立脚本入口缺 _test DSN 时退出码 2）。
from db_safety import bind_test_database  # noqa: E402

bind_test_database()

import golden_schema  # noqa: E402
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

from app.models import Document, OcrTask, SystemSetting  # noqa: E402
from app.models import evidence as ev  # noqa: E402
from app.services import evidence_ingest_service as ingest  # noqa: E402
from app.services import evidence_quality_gate as gate  # noqa: E402
from app.services import ocr_service, ocr_task_service, settings_service  # noqa: E402

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

_GATE_PATH = Path(_BACKEND_DIR) / "app" / "services" / "evidence_quality_gate.py"

#: 门模块禁止 import 的历史人手维护表所在模块（红线 1 / 红线 5）。
_BANNED_IMPORTS = ("doc_normalizer", "graph_review_service", "seed_rules", "file_classifier")

#: 门模块允许的非 ASCII **形态**字符：日历字 + 币符（其余非 ASCII 一律违规）。
_ALLOWED_NON_ASCII = frozenset("年月日") | frozenset("¥￥$€£₩₽₹₪₫฿₺₴₦₱₡₲₸₼₾")

#: 黄金四码（manifest 的 ``expect.quality_anomalies`` 只能出现这四个）。
_GOLDEN_CODES = (
    "truncated_region",
    "unprocessed_region",
    "low_legibility",
    "multi_page_value_conflict",
)


# ============================================================================
# 桩与夹具
# ============================================================================


@pytest.fixture(scope="module")
def workdir(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("e43")
    yield path
    shutil.rmtree(path, ignore_errors=True)


def _stub_page(
    page_no: int,
    *,
    render_kind: str = "raster",
    width: float | None = 595.0,
    height: float | None = 842.0,
    image_ref: str | None = "p1.png",
    ingest_status: str = "done",
    **kwargs,
):
    return SimpleNamespace(
        id=kwargs.pop("id", f"page-{page_no}"),
        page_no=page_no,
        render_kind=render_kind,
        width=width,
        height=height,
        image_ref=image_ref,
        ingest_status=ingest_status,
        error=kwargs.pop("error", None),
        quality=kwargs.pop("quality", {}),
        **kwargs,
    )


def _stub_span(
    page_no: int,
    ordinal: int,
    body: str,
    *,
    bbox: tuple[float, float, float, float] | None = (10.0, 10.0, 60.0, 24.0),
    confidence: float | None = None,
    id: str | None = None,
):
    left, top, right, bottom = bbox if bbox is not None else (None, None, None, None)
    return SimpleNamespace(
        id=id or f"span-{page_no}-{ordinal}",
        page_no=page_no,
        ordinal=ordinal,
        text=body,
        confidence=confidence,
        bbox_left=left,
        bbox_top=top,
        bbox_right=right,
        bbox_bottom=bottom,
    )


def _stub_candidate(
    field_key: str,
    *,
    page_no: int | None = 1,
    status: str = "present",
    body: str = "",
    normalized_value=None,
    currency: str | None = None,
    sheet_name: str | None = None,
    id: str | None = None,
):
    return SimpleNamespace(
        id=id or f"cand-{field_key}-{page_no}",
        field_key=field_key,
        page_no=page_no,
        sheet_name=sheet_name,
        status=status,
        raw_text=body,
        normalized_value=normalized_value,
        currency=currency,
        source_span_ids=[],
    )


def _stub_revision(page_count: int, *, id: str = "rev-1"):
    return SimpleNamespace(id=id, page_count=page_count, revision_no=1)


def _stub_run(*, status: str = "done", stats: dict | None = None):
    return SimpleNamespace(id="run-1", status=status, stats=dict(stats or {}), config={})


def _evaluate(
    *,
    page_count: int,
    pages,
    spans=(),
    candidates=(),
    page_texts=None,
    thresholds=None,
    run=None,
    unreadable_pages=(),
):
    return gate.evaluate_document(
        revision=_stub_revision(page_count),
        run=run or _stub_run(),
        pages=list(pages),
        spans=list(spans),
        candidates=list(candidates),
        page_texts=page_texts,
        thresholds=thresholds,
        unreadable_pages=unreadable_pages,
    )


def _codes(result: gate.QualityGateResult) -> list[tuple[str, int | None]]:
    return [(anomaly.code, anomaly.page) for anomaly in result.anomalies]


def _assert_real_basis(result: gate.QualityGateResult) -> None:
    """每条"缺失类"结论都必须带**真依据**（占位串出现即视为缺陷）。"""

    for anomaly in result.anomalies:
        if gate.QUALITY_DECISION_BY_CODE.get(anomaly.code) != "awaiting_evidence":
            continue
        basis = str(anomaly.detail.get("basis") or "")
        assert basis.strip(), f"{anomaly.code}: basis 为空"
        assert basis != gate.MISSING_BASIS_PLACEHOLDER, f"{anomaly.code}: basis 是占位串"


def _golden_quality_expectations() -> dict[str, list[dict]]:
    """从 manifest **实测**每个 ``kind: evidence`` 用例的 ``quality_anomalies``。"""

    manifest = golden_schema.load_manifest()
    out: dict[str, list[dict]] = {}
    for case in manifest.get("cases") or []:
        if str(case.get("kind")) != "evidence":
            continue
        entries = (case.get("expect") or {}).get("quality_anomalies")
        out[str(case.get("id"))] = [dict(entry) for entry in (entries or [])]
    return out


def _flags(mode: str) -> dict:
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


def _golden_scan_pdf(path: Path, pages: int = 2) -> Path:
    import fitz

    doc = fitz.open()
    for index in range(pages):
        page = doc.new_page(width=595, height=842)
        page.insert_text((48, 106 + index * 14), f"page {index + 1}", fontsize=10)
    doc.save(str(path))
    doc.close()
    return path


def _ingest_live(db, world: World, document, task, *, case: str = "scanned_pdf", **kwargs) -> dict:
    with golden_stubs.patched() as recorder:
        outcome = ocr_task_service.run_evidence_ocr(
            db,
            tenant_id=world.tenant_a,
            doc=document,
            task=task,
            mode=ingest.MODE_LIVE,
            key_fields=list(golden_stubs.FIELD_LIST),
            extra_instructions=None,
            idempotency_key=kwargs.pop("idempotency_key", f"e43:{task.id}"),
            runs_as="test",
            **kwargs,
        )
        outcome["recorder"] = recorder
    db.commit()
    db.refresh(document)
    return outcome


def _latest_run(db, document) -> ev.OcrRun:
    return db.execute(
        select(ev.OcrRun)
        .where(ev.OcrRun.document_id == document.id)
        .order_by(ev.OcrRun.created_at.desc())
    ).scalars().first()


def _quality_stats(db, document) -> dict:
    run = _latest_run(db, document)
    assert run is not None
    payload = (run.stats or {}).get(gate.QUALITY_STATS_KEY)
    assert isinstance(payload, dict), "run.stats 里没有 quality 报告"
    return payload


# ============================================================================
# A 契约：黄金码实测 / 未登记码 / 零业务词表 / 比较侧归一化 / 阈值同源
# ============================================================================


def test_a1_golden_codes_and_severity_are_measured_from_manifest() -> None:
    """① 四码与 severity **从 manifest 实测**（不手抄），且四码全是**页级**。"""

    expectations = _golden_quality_expectations()
    assert {"evidence.docs.media_matrix", "evidence.quality.conflicting", "evidence.quality.low_legibility"} <= set(
        expectations
    )
    measured: dict[str, set[str]] = {}
    entries_total = 0
    for case_id, entries in expectations.items():
        for entry in entries:
            entries_total += 1
            code = str(entry.get("code"))
            severity = str(entry.get("severity"))
            measured.setdefault(code, set()).add(severity)
            assert entry.get("page") is not None, f"{case_id}: 质量码必须是**页级**（page 非空）"
            assert severity in ("warning", "error"), f"{case_id}: 未知 severity {severity!r}"
    assert entries_total >= 4
    assert set(measured) == set(_GOLDEN_CODES), "manifest 的四码集变了 ⇒ 词表必须同步"
    for code, severities in measured.items():
        assert len(severities) == 1, f"{code} 在 manifest 里 severity 不一致: {severities}"
        assert gate.QUALITY_SEVERITY_BY_CODE[code] == severities.pop(), code
    # 词表 / severity / decision 三张表必须**全兜底**覆盖同一组码
    assert set(ev.QUALITY_ANOMALY_CODES) == set(gate.QUALITY_ANOMALY_CODES)
    assert set(gate.QUALITY_SEVERITY_BY_CODE) == set(gate.QUALITY_ANOMALY_CODES)
    assert set(gate.QUALITY_DECISION_BY_CODE) == set(gate.QUALITY_ANOMALY_CODES)
    assert set(ev.QUALITY_DECISIONS) == set(gate.QUALITY_DECISIONS)
    assert set(ev.QUALITY_INCOMPLETE_REASONS) == set(gate.QUALITY_INCOMPLETE_REASONS)


def test_a2_unregistered_code_falls_back_to_info_and_forces_awaiting_evidence() -> None:
    """② 未登记码：``info`` + **不进 anomalies[]** 只计数 + 决策强制等证据（新码零改动生效）。"""

    result = gate.QualityGateResult()
    assert result.decision == "ready"
    recorded = result.record("brand_new_gate_code", page=3, detail={"basis": "新码形状未知"})
    assert recorded is False
    stats = result.as_stats()
    assert stats["anomalies"] == []
    assert stats["metrics"]["unregistered_anomalies"] == {"brand_new_gate_code": 1}
    assert stats["metrics"]["unregistered_count"] == 1
    assert stats["decision"] == "awaiting_evidence", "未登记码绝不报 ready"
    assert result.blocking_codes() == ["brand_new_gate_code"]
    # 已登记码照常进 anomalies[]
    assert result.record("page_missing", page=1, detail={"basis": "缺第 1 页"}) is True
    stats = result.as_stats()
    assert [item["code"] for item in stats["anomalies"]] == ["page_missing"]
    assert stats["anomalies"][0]["severity"] == gate.QUALITY_SEVERITY_BY_CODE["page_missing"]


def _gate_non_ascii_literals(path: Path) -> list[str]:
    """门模块里**非 docstring** 的字符串常量与标识符（守卫的单一实现，可被探针复用）。"""

    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    docstrings.add(id(body[0].value))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docstrings:
                found.append(node.value)
        elif isinstance(node, ast.Name):
            found.append(node.id)
        elif isinstance(node, ast.Attribute):
            found.append(node.attr)
        elif isinstance(node, ast.arg):
            found.append(node.arg)
        elif isinstance(node, ast.keyword) and node.arg:
            found.append(node.arg)
    return found


def _gate_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
            modules.extend(alias.name for alias in node.names)
    return modules


def test_a3_gate_module_has_zero_business_vocabulary_and_no_banned_imports(tmp_path: Path) -> None:
    """③ 门模块零业务词表（AST 自证）+ 零禁用 import；并**植入违规**验证守卫有牙齿。"""

    literals = _gate_non_ascii_literals(_GATE_PATH)
    offenders: dict[str, str] = {}
    for token in literals:
        bad = {char for char in token if ord(char) > 127} - _ALLOWED_NON_ASCII
        if bad:
            offenders[token] = "".join(sorted(bad))
    assert offenders == {}, f"门模块出现业务字面量/非白名单非 ASCII：{offenders}"
    imports = _gate_imports(_GATE_PATH)
    assert [name for name in imports if any(bad in name for bad in _BANNED_IMPORTS)] == []
    # 反向自查：守卫真的抓得住违规（否则"零命中"毫无意义）；探针写 tmp_path，不落仓库
    probe = tmp_path / "_e43_vocab_probe.py"
    probe.write_text(
        "LABEL = '备注栏金额'\n"
        "from app.services import doc_normalizer as dn\n"
        "def pick(field):\n"
        "    return field == '美元'\n",
        encoding="utf-8",
    )
    try:
        probe_literals = _gate_non_ascii_literals(probe)
        probe_bad = {
            token
            for token in probe_literals
            if {char for char in token if ord(char) > 127} - _ALLOWED_NON_ASCII
        }
        assert "备注栏金额" in probe_bad and "美元" in probe_bad
        assert [name for name in _gate_imports(probe) if "doc_normalizer" in name]
    finally:
        probe.unlink(missing_ok=True)


def test_a4_normalize_for_compare_is_for_comparison_only() -> None:
    """④ 比较侧归一化只用于比较：全角/空白变体等价，但 ``span.text`` 逐字不变。"""

    assert gate.normalize_for_compare("ＣＮＹ　１，２３４.５０") == "CNY 1,234.50"
    assert gate.normalize_for_compare("  a \n b  ") == "a b"
    local = "金额：ＣＮＹ　１，２３４.５０"
    remote = "金额：CNY 1,234.50"
    assert gate.normalize_for_compare(local) != local  # 归一化确实改写了文本
    local_tokens = gate.extract_key_tokens(local)
    remote_tokens = gate.extract_key_tokens(remote)
    assert [token.value_key for token in local_tokens] == [
        token.value_key for token in remote_tokens
    ]
    # 证据侧永远逐字：门模块既不构造 EvidenceSpan，也不给任何 .text 赋值
    tree = ast.parse(_GATE_PATH.read_text(encoding="utf-8"))
    assert "EvidenceSpan(" not in _GATE_PATH.read_text(encoding="utf-8")
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                assert not (
                    isinstance(target, ast.Attribute) and target.attr in ("text", "raw_text")
                ), "门模块不得给证据文本赋值"
    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="embedded_image")],
        spans=[_stub_span(1, 0, local, confidence=0.9)],
        page_texts={1: remote},
    )
    assert result.anomalies == [], _codes(result)
    assert result.metrics["tokens_covered"] == 1


def test_a5_threshold_defaults_match_knobs_and_clamp() -> None:
    """⑤ 四个阈值的默认值与 KNOB **同源**；读取端夹取非法值（绝不抛）。"""

    assert gate.DEFAULT_THRESHOLDS == {
        gate.COVERAGE_RATIO_KNOB: 0.25,
        gate.LOW_CONFIDENCE_SPAN_RATIO_KNOB: 0.30,
        gate.LOW_CONFIDENCE_SPAN_MIN_KNOB: 3,
        gate.TOKEN_GAP_MIN_KNOB: 1,
    }
    for key, default in gate.DEFAULT_THRESHOLDS.items():
        meta = settings_service.KNOBS[key]
        assert meta["default"] == default, key
        assert meta["group"] == "证据质量门", key
        assert meta["kind"] == "number", key
        assert meta["description"], key
    loaded = gate.load_thresholds(None, None)
    assert loaded == gate.DEFAULT_THRESHOLDS

    class _Broken:
        def execute(self, *_args, **_kwargs):  # pragma: no cover - 读取即炸
            raise RuntimeError("settings 不可用")

    assert gate.load_thresholds(_Broken(), uuid.uuid4()) == gate.DEFAULT_THRESHOLDS
    # 阈值不进幂等键：门模块里不出现 idempotency 相关标识
    source = _GATE_PATH.read_text(encoding="utf-8")
    assert "idempotency" not in source


# ============================================================================
# B 门①：页数与渲染完整性
# ============================================================================


def test_b1_missing_page_is_reported_with_basis() -> None:
    result = _evaluate(
        page_count=3,
        pages=[_stub_page(1, render_kind="text_layer"), _stub_page(2, render_kind="text_layer")],
        page_texts={1: "x", 2: "y"},
    )
    assert ("page_missing", 3) in _codes(result)
    anomaly = result.anomalies[0]
    assert anomaly.severity == gate.QUALITY_SEVERITY_BY_CODE["page_missing"]
    assert anomaly.detail["basis"]
    assert result.gate_ran is True
    assert result.decision == "awaiting_evidence"
    _assert_real_basis(result)


def test_b2_unknown_page_count_is_not_fabricated() -> None:
    """页数未知 ⇒ 降级为"没查过"（``gate_ran=False``），**绝不**伪造缺页。"""

    result = _evaluate(page_count=0, pages=[_stub_page(1, render_kind="text_layer")])
    assert "page_count_unknown" in result.incomplete_reasons
    assert result.gate_ran is False
    assert result.decision == "awaiting_evidence"
    assert [code for code, _page in _codes(result) if code == "page_missing"] == []


def test_b3_unreadable_render_is_missing_and_marks_gate_incomplete() -> None:
    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="raster")],
        page_texts={1: "x"},
        unreadable_pages={1},
    )
    assert ("render_missing", 1) in _codes(result)
    _assert_real_basis(result)
    assert "image_unreadable" in result.incomplete_reasons
    assert result.gate_ran is False
    assert result.decision == "awaiting_evidence"
    assert result.anomalies[0].detail["basis"]


def test_b4_image_page_without_geometry_is_reported() -> None:
    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="raster", width=None, height=None)],
        page_texts={1: "x"},
    )
    assert ("render_geometry_unknown", 1) in _codes(result)
    assert "image_unreadable" not in result.incomplete_reasons


def test_b5_docx_pages_with_null_size_are_not_anomalies() -> None:
    """DOCX 没有横向几何是**事实**，不是缺陷（绿）。"""

    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="text_layer", width=None, height=None)],
        spans=[_stub_span(1, 0, "订单金额：CNY 128,000.00", bbox=None)],
        page_texts={1: "订单金额：CNY 128,000.00"},
    )
    assert result.anomalies == [], _codes(result)
    assert result.decision == "ready"


def test_b7_embedded_image_without_ref_is_counted_but_not_anomalous() -> None:
    """⑥ `embedded_image` 的 NULL 引用：不当异常，但必须**可观测**（进 metrics）。"""

    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="embedded_image", image_ref=None)],
        page_texts={1: "金额：CNY 1,200.00"},
    )
    assert [code for code, _page in _codes(result) if code == "render_missing"] == []
    assert result.metrics["render_ref_unknown_pages"] == [1]
    assert result.metrics["render_ref_unknown_count"] == 1


def test_b6_golden_media_matrix_has_zero_completeness_anomalies() -> None:
    """黄金介质矩阵（文本 PDF / 扫描 PDF / 图片 / DOCX）零完整性异常。"""

    pages = [
        _stub_page(1, render_kind="text_layer", image_ref=None),
        _stub_page(2, render_kind="raster"),
        _stub_page(3, render_kind="embedded_image"),
        _stub_page(4, render_kind="text_layer", width=None, height=None, image_ref=None),
    ]
    spans = [
        _stub_span(1, 0, "合同金额：CNY 860,000.00", confidence=0.9),
        _stub_span(2, 0, "价税合计：CNY 3,456.00", confidence=0.9),
        _stub_span(3, 0, "金额：CNY 1,200.00", confidence=0.9),
        _stub_span(4, 0, "订单金额：CNY 128,000.00", bbox=None),
    ]
    texts = {
        1: "合同金额：CNY 860,000.00",
        2: "价税合计：CNY 3,456.00",
        3: "金额：CNY 1,200.00",
        4: "订单金额：CNY 128,000.00",
    }
    result = _evaluate(page_count=4, pages=pages, spans=spans, page_texts=texts)
    completeness = [
        code
        for code, _page in _codes(result)
        if code in ("page_missing", "render_missing", "render_geometry_unknown")
    ]
    assert completeness == [], _codes(result)


# ============================================================================
# C 门②：空白区域与文本覆盖
# ============================================================================


def _coverage_doc(*, second_span_box, page_texts=None, thresholds=None):
    pages = [_stub_page(1, render_kind="raster"), _stub_page(2, render_kind="raster")]
    spans = [
        _stub_span(1, 0, "价税合计：CNY 1,000.00", bbox=(10.0, 10.0, 585.0, 300.0)),
        _stub_span(2, 0, "价税合计：CNY 2,000.00", bbox=second_span_box),
    ]
    return _evaluate(
        page_count=2,
        pages=pages,
        spans=spans,
        page_texts=(
            page_texts
            if page_texts is not None
            else {1: "价税合计：CNY 1,000.00", 2: "价税合计：CNY 2,000.00"}
        ),
        thresholds=thresholds,
    )


def test_c1_blank_raster_page_is_reported() -> None:
    pages = [_stub_page(1, render_kind="raster"), _stub_page(2, render_kind="raster")]
    spans = [_stub_span(1, 0, "价税合计：CNY 1,000.00", bbox=(10.0, 10.0, 585.0, 300.0))]
    result = _evaluate(page_count=2, pages=pages, spans=spans, page_texts={1: "a", 2: ""})
    assert ("blank_region", 2) in _codes(result)
    assert result.metrics["coverage_median"] is not None
    assert result.decision == "awaiting_evidence"


def test_c2_single_page_document_skips_coverage_gates() -> None:
    """单页文档没有中位数基线 ⇒ 门② 整体跳过（绿）。"""

    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="raster")],
        page_texts={1: ""},
    )
    assert result.anomalies == [], _codes(result)
    assert result.metrics["coverage_skipped"] is True
    assert result.decision == "ready"


def test_c3_low_coverage_page_is_reported_relative_to_median() -> None:
    result = _coverage_doc(second_span_box=(10.0, 10.0, 20.0, 14.0))
    assert ("text_coverage_gap", 2) in _codes(result)
    anomaly = [item for item in result.anomalies if item.code == "text_coverage_gap"][0]
    assert anomaly.detail["median"] > anomaly.detail["coverage"]
    assert anomaly.detail["basis"]


def test_c4_packing_like_pages_stay_green() -> None:
    """黄金 packing 页（文本层、行很多）比值高于 KNOB ⇒ 绿。"""

    result = _coverage_doc(second_span_box=(10.0, 10.0, 400.0, 240.0))
    assert result.anomalies == [], _codes(result)


def test_c5_geometry_unknown_pages_are_skipped() -> None:
    pages = [
        _stub_page(1, render_kind="raster"),
        _stub_page(2, render_kind="text_layer", width=None, height=None, image_ref=None),
    ]
    spans = [
        _stub_span(1, 0, "价税合计：CNY 1,000.00", bbox=(10.0, 10.0, 585.0, 300.0)),
        _stub_span(2, 0, "价税合计：CNY 2,000.00", bbox=None),
    ]
    result = _evaluate(page_count=2, pages=pages, spans=spans, page_texts={1: "a", 2: "b"})
    assert result.metrics["coverage_pages"] == 1
    assert result.metrics["coverage_skipped"] is True
    assert [code for code, _page in _codes(result) if code == "text_coverage_gap"] == []


def test_c6_knob_flip_turns_green_red() -> None:
    """改 KNOB 由绿转红（阈值真源是设置，不是代码常量）。"""

    kwargs = dict(second_span_box=(10.0, 10.0, 40.0, 30.0))
    green = _coverage_doc(**kwargs)
    assert ("text_coverage_gap", 2) in _codes(green)
    lenient = _coverage_doc(
        **kwargs, thresholds={gate.COVERAGE_RATIO_KNOB: 0.0001}
    )
    assert [code for code, _page in _codes(lenient) if code == "text_coverage_gap"] == []


# ============================================================================
# D 门④：截断 / 未处理 / 不可辨认 / 低置信
# ============================================================================


def test_d1_truncated_candidate_reports_its_page() -> None:
    """= 黄金 ``evidence.docs.media_matrix``：``truncated_region`` @ 第 2 页 warning。"""

    candidates = [
        _stub_candidate(
            "trailing_remark",
            page_no=2,
            status="truncated",
            body="备注：本页以下内容因版面限制未完整显示",
        )
    ]
    result = _evaluate(
        page_count=2,
        pages=[_stub_page(1, render_kind="text_layer"), _stub_page(2, render_kind="text_layer")],
        candidates=candidates,
    )
    assert ("truncated_region", 2) in _codes(result)
    severity = gate.QUALITY_SEVERITY_BY_CODE["truncated_region"]
    assert result.anomalies[0].severity == severity == "warning"
    assert result.decision == "awaiting_evidence"


def test_d2_document_level_truncation_goes_to_last_page() -> None:
    candidates = [_stub_candidate("total_amount", page_no=None, status="truncated", body="备注…")]
    result = _evaluate(
        page_count=3,
        pages=[_stub_page(n, render_kind="text_layer") for n in (1, 2, 3)],
        candidates=candidates,
    )
    assert ("truncated_region", 3) in _codes(result)


def test_d3_failed_or_skipped_page_is_unprocessed() -> None:
    pages = [
        _stub_page(1, render_kind="text_layer"),
        _stub_page(2, render_kind="text_layer", ingest_status="failed", error="no_result"),
    ]
    result = _evaluate(page_count=2, pages=pages)
    assert ("unprocessed_region", 2) in _codes(result)


def test_d4_single_page_document_level_unprocessed_fact_goes_to_that_page() -> None:
    """= 黄金 ``evidence.quality.low_legibility``：文档级 ``unprocessed`` 归该页 warning。"""

    candidates = [
        _stub_candidate("remarks_text", page_no=None, status="unprocessed"),
    ]
    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="raster")],
        candidates=candidates,
        page_texts={1: "价税合计：CNY 6,912.00"},
    )
    assert ("unprocessed_region", 1) in _codes(result)
    assert gate.QUALITY_SEVERITY_BY_CODE["unprocessed_region"] == "warning"
    _assert_real_basis(result)


def test_d5_illegible_candidate_is_error_low_legibility() -> None:
    candidates = [
        _stub_candidate("total_amount", page_no=1, status="illegible", body="价税合计：CNY 6,91?.00"),
        _stub_candidate("finance_signature", page_no=1, status="illegible", body="财务负责人签字：（字迹不清）"),
    ]
    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="raster")],
        candidates=candidates,
        page_texts={1: "价税合计：CNY 6,912.00"},
    )
    assert ("low_legibility", 1) in _codes(result)
    assert gate.QUALITY_SEVERITY_BY_CODE["low_legibility"] == "error"
    _assert_real_basis(result)
    assert result.decision == "awaiting_evidence"


def test_d6_low_confidence_ratio_warns_but_null_confidence_is_silent() -> None:
    low_spans = [
        _stub_span(1, index, "字迹不清的一行" + "x" * index, confidence=0.4)
        for index in range(4)
    ]
    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="raster")],
        spans=low_spans,
        page_texts={1: "x"},
    )
    assert ("low_confidence_region", 1) in _codes(result)
    assert result.anomalies[0].severity == "warning"
    # 全 NULL 置信度：不知道就不判（绿）
    null_spans = [_stub_span(1, index, "字迹不清的一行", confidence=None) for index in range(4)]
    silent = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="raster")],
        spans=null_spans,
        page_texts={1: "x"},
    )
    assert [code for code, _page in _codes(silent) if code == "low_confidence_region"] == []


def test_d7_spans_below_min_confidence_are_out_of_range() -> None:
    """检出下界：低于 ``min_confidence=0.35`` 的行**根本不入库** ⇒ 门④ 看不见（如实登记）。"""

    import inspect

    signature = inspect.signature(ocr_service.extract_layout_spans)
    assert signature.parameters["min_confidence"].default == 0.35
    # 门只能看到**已入库**的 span：页内零 span 时不产出低置信结论
    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="raster")],
        spans=[],
        page_texts={1: "只有一行低于阈值的本地 OCR"},
    )
    assert [code for code, _page in _codes(result) if code == "low_confidence_region"] == []


def test_d8_run_level_truncation_goes_to_last_page() -> None:
    result = _evaluate(
        page_count=2,
        pages=[_stub_page(1, render_kind="text_layer"), _stub_page(2, render_kind="text_layer")],
        run=_stub_run(stats={"prompt_output_truncated": True}),
    )
    assert ("truncated_region", 2) in _codes(result)


# ============================================================================
# E 门③：本地 OCR 与 VLM 的关键 token 差异（含**原始目标场景**）
# ============================================================================


_USD_NOTE_LINE = "备注：共计美元 USD 1,234.50"


def test_e1_target_scenario_local_ocr_saw_it_vlm_did_not() -> None:
    """① 原始目标场景：本地 OCR 看到 ``共计美元 USD 1,234.50``、VLM 文本无、字段空。"""

    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="raster")],
        spans=[_stub_span(1, 0, _USD_NOTE_LINE, confidence=0.91)],
        candidates=[],
        page_texts={1: ""},
    )
    assert ("token_coverage_gap", 1) in _codes(result)
    anomaly = result.anomalies[0]
    assert anomaly.severity == "warning"
    assert anomaly.detail["count"] == 1
    assert anomaly.detail["basis"]
    assert result.decision == "awaiting_evidence", "缺失类结论绝不报 ready"
    assert result.metrics["key_tokens"] == 1
    assert result.metrics["tokens_covered"] == 0
    assert result.metrics["token_gaps"] == 1
    assert [gap.token for gap in result.token_gaps] == ["USD 1,234.50"]
    assert result.token_gaps[0].form == "money"
    assert result.token_gaps[0].fact_state == "not_found"
    assert result.reread_pages() == [1]
    _assert_real_basis(result)


def test_e2_token_gap_records_only_not_found_state() -> None:
    """``token_gaps[].fact_state`` **只允许** ``not_found``（"没查到" ≠ "票面没有"）。"""

    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="raster")],
        spans=[_stub_span(1, 0, _USD_NOTE_LINE)],
        page_texts={1: ""},
    )
    stats = result.as_stats()
    assert stats["token_gaps"], "应当有 token gap"
    assert {item["fact_state"] for item in stats["token_gaps"]} == {"not_found"}
    assert ev.QUALITY_TOKEN_GAP_FACT_STATE == "not_found"
    # 任何"事实状态"字段都不允许是 absent（"票面没有"只能由 E5 裁决，门③ 只能说没查到）
    states = {
        str(item.get("fact_state"))
        for item in stats["token_gaps"]
    } | {str(item.get("status")) for item in stats["conflicts"]}
    assert "absent" not in states
    assert gate.QUALITY_DECISION_BY_CODE["token_coverage_gap"] == "awaiting_evidence"


def test_e3_same_context_different_value_is_a_mismatch() -> None:
    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="raster")],
        spans=[_stub_span(1, 0, "金额：CNY 1,200.00")],
        page_texts={1: "金额：CNY 1,500.00"},
    )
    assert ("token_value_mismatch", 1) in _codes(result)
    assert ("token_coverage_gap", 1) not in _codes(result)
    assert result.metrics["token_mismatches"] == 1
    assert result.token_gaps[0].reason == "mismatch"


def test_e4_ambiguous_context_is_not_reported() -> None:
    """歧义上下文（≥2 候选）⇒ 不报，只计 ``unpaired``。

    构造要点：两次出现被**等长分隔符**包住，左右 6 字符窗口完全相同 ⇒ 真歧义
    （否则就是窗口长度差异造成的假 gap，那是实现缺陷不是本用例要证明的行为）。
    """

    pad = "=" * 10
    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="raster")],
        spans=[_stub_span(1, 0, f"{pad}CNY 1,200.00{pad}")],
        page_texts={1: f"{pad}CNY 1,500.00{pad}\n{pad}CNY 1,800.00{pad}"},
    )
    assert result.anomalies == [], _codes(result)
    assert result.metrics["tokens_unpaired"] == 1
    assert result.metrics["token_gaps"] == 0
    assert result.metrics["token_mismatches"] == 0


def test_e5_fullwidth_and_whitespace_variants_are_equivalent() -> None:
    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="raster")],
        spans=[_stub_span(1, 0, "金额：ＣＮＹ　１，２００.００")],
        page_texts={1: "金额：CNY 1,200.00"},
    )
    assert result.anomalies == [], _codes(result)
    assert result.metrics["tokens_covered"] == 1


def test_e6_text_layer_pages_do_not_participate_in_token_gate() -> None:
    """文本 PDF 两侧是不同提取器 ⇒ 门③ 不参与（绿）。"""

    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="text_layer")],
        spans=[_stub_span(1, 0, _USD_NOTE_LINE)],
        page_texts={1: ""},
    )
    assert result.anomalies == [], _codes(result)
    assert result.metrics["token_pages_evaluated"] == 0
    assert result.metrics["token_pages_skipped_unknown_text"] == 0


def test_e7_bare_integer_is_not_a_key_token() -> None:
    assert gate.extract_key_tokens("合计 1234 元") == []
    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="raster")],
        spans=[_stub_span(1, 0, "合计 1234 元")],
        page_texts={1: ""},
    )
    assert result.anomalies == [], _codes(result)
    assert result.metrics["key_tokens"] == 0


def test_e8_missing_date_token_warns() -> None:
    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="raster")],
        spans=[_stub_span(1, 0, "开票日期：2026年1月5日")],
        page_texts={1: "开票日期：不详"},
    )
    assert ("token_coverage_gap", 1) in _codes(result)
    assert result.token_gaps[0].form == "date"
    assert result.token_gaps[0].value_key == "date:2026-01-05"


def test_e9_vlm_text_missing_means_not_evaluated_and_never_ready() -> None:
    """``page_texts=None``（VLM 逐页原文未知）⇒ 门③ 未评，**绝不**当成缺失、
    也**绝不**回落 ready（"没查过 ≠ 票面没有"）。"""

    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="raster")],
        spans=[_stub_span(1, 0, _USD_NOTE_LINE)],
        page_texts=None,
    )
    assert result.anomalies == [], _codes(result)
    assert result.metrics["token_pages_skipped_unknown_text"] == 1
    assert result.metrics["token_pages_evaluated"] == 0
    assert result.incomplete_reasons == ["token_comparison_not_evaluated"]
    assert result.gate_ran is False
    assert result.decision == "awaiting_evidence"
    # 本地没有关键 token 的页（如纯文本行）不算"没查过"
    quiet = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="raster")],
        spans=[_stub_span(1, 0, "本页没有金额也没有日期")],
        page_texts=None,
    )
    assert quiet.incomplete_reasons == []
    assert quiet.decision == "ready"


def test_e10_golden_usd_note_case_has_zero_page_anomalies() -> None:
    """黄金 ``evidence.invoice.usd_note``（文本层、单页）零页异常（锚点）。"""

    manifest = golden_schema.load_manifest()
    case = golden_schema.case_index(manifest)["evidence.invoice.usd_note"]
    assert (case["expect"].get("quality_anomalies") or []) == []
    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="text_layer")],
        spans=[_stub_span(1, 0, _USD_NOTE_LINE, confidence=0.9)],
        candidates=[
            _stub_candidate("remarks_amount", page_no=1, body=_USD_NOTE_LINE),
        ],
        page_texts={1: _USD_NOTE_LINE},
    )
    assert result.anomalies == [], _codes(result)
    assert result.decision == "ready"


# ============================================================================
# F 门⑤：多页同字段冲突
# ============================================================================


def _conflict_candidates():
    return [
        _stub_candidate(
            "declared_total",
            page_no=1,
            body="申报总价：CNY 120,000.00",
            normalized_value={"amount": 120000.0, "currency": "CNY"},
            currency="CNY",
        ),
        _stub_candidate(
            "declared_total",
            page_no=2,
            body="申报总价（更正后）：CNY 132,000.00",
            normalized_value={"amount": 132000.0, "currency": "CNY"},
            currency="CNY",
        ),
    ]


def test_f1_multi_page_different_values_is_error_on_last_page() -> None:
    """= 黄金 ``evidence.quality.conflicting``：``multi_page_value_conflict`` @ 2 error。"""

    result = _evaluate(
        page_count=2,
        pages=[_stub_page(1, render_kind="text_layer"), _stub_page(2, render_kind="text_layer")],
        candidates=_conflict_candidates(),
    )
    assert ("multi_page_value_conflict", 2) in _codes(result)
    assert gate.QUALITY_SEVERITY_BY_CODE["multi_page_value_conflict"] == "error"
    conflict = result.conflicts[0]
    assert conflict.pages == (1, 2)
    assert conflict.scope == "multi_page"
    assert conflict.page == 2
    assert result.decision == "attention", "冲突不是缺失 ⇒ attention（交 E5.4 定向重读）"
    assert result.gate_ran is True


def test_f2_illegible_and_truncated_candidates_do_not_conflict() -> None:
    candidates = [
        _stub_candidate("total_amount", page_no=1, body="价税合计：CNY 6,91?.00", status="illegible"),
        _stub_candidate("total_amount", page_no=2, body="价税合计：CNY 7,000.00", status="truncated"),
        _stub_candidate("total_amount", page_no=3, body="", status="unprocessed"),
    ]
    result = _evaluate(
        page_count=3,
        pages=[_stub_page(n, render_kind="text_layer") for n in (1, 2, 3)],
        candidates=candidates,
    )
    assert result.conflicts == []
    assert [code for code, _page in _codes(result) if code == "multi_page_value_conflict"] == []


def test_f3_same_page_two_values_is_a_warning() -> None:
    candidates = [
        _stub_candidate("amount", page_no=1, body="金额：CNY 100.00", normalized_value=100.0),
        _stub_candidate("amount", page_no=1, body="金额：CNY 200.00", normalized_value=200.0),
    ]
    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="text_layer")],
        candidates=candidates,
    )
    assert ("same_page_value_conflict", 1) in _codes(result)
    assert gate.QUALITY_SEVERITY_BY_CODE["same_page_value_conflict"] == "warning"
    assert result.conflicts[0].scope == "same_page"


def test_f4_document_level_value_does_not_make_a_multi_page_conflict() -> None:
    candidates = [
        _stub_candidate("amount", page_no=1, body="金额：CNY 100.00", normalized_value=100.0),
        _stub_candidate("amount", page_no=None, body="金额：CNY 200.00", normalized_value=200.0),
    ]
    result = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="text_layer")],
        candidates=candidates,
    )
    assert [code for code, _page in _codes(result) if code == "multi_page_value_conflict"] == []


def test_f5_has_stamp_is_excluded_from_conflicts() -> None:
    candidates = [
        _stub_candidate("has_stamp", page_no=1, body="true", normalized_value=True),
        _stub_candidate("has_stamp", page_no=2, body="false", normalized_value=False),
    ]
    result = _evaluate(
        page_count=2,
        pages=[_stub_page(1, render_kind="text_layer"), _stub_page(2, render_kind="text_layer")],
        candidates=candidates,
    )
    assert result.conflicts == []


def test_f6_numeric_normalization_does_not_fabricate_conflicts() -> None:
    candidates = [
        _stub_candidate(
            "declared_total",
            page_no=1,
            body="申报总价：CNY 120,000.00",
            normalized_value={"amount": 120000.0, "currency": "CNY"},
            currency="CNY",
        ),
        _stub_candidate(
            "declared_total",
            page_no=2,
            body="更正申报总价：CNY 120000",
            normalized_value={"amount": 120000, "currency": "CNY"},
            currency="CNY",
        ),
    ]
    result = _evaluate(
        page_count=2,
        pages=[_stub_page(1, render_kind="text_layer"), _stub_page(2, render_kind="text_layer")],
        candidates=candidates,
    )
    assert result.anomalies == [], _codes(result)
    # 没有 normalized_value 时从原文抽 token 比较：标签不同、金额相同 ⇒ 不冲突
    raw_only = [
        _stub_candidate("amount", page_no=1, body="金额：CNY 100.00"),
        _stub_candidate("amount", page_no=2, body="合计：CNY 100.00"),
    ]
    quiet = _evaluate(
        page_count=2,
        pages=[_stub_page(1, render_kind="text_layer"), _stub_page(2, render_kind="text_layer")],
        candidates=raw_only,
    )
    assert quiet.conflicts == []
    assert gate.comparable_value_key({"amount": 120000.0}) == gate.comparable_value_key(
        {"amount": 120000}
    )


def test_f7_multi_page_conflict_payload_matches_golden_fields() -> None:
    """payload 逐字段对黄金：raw_text 按页序 ``" / "``、page=2、currency=CNY、normalized=NULL。"""

    expectations = _golden_quality_expectations()["evidence.quality.conflicting"]
    assert expectations == [
        {"code": "multi_page_value_conflict", "page": 2, "severity": "error"}
    ]
    result = _evaluate(
        page_count=2,
        pages=[_stub_page(1, render_kind="text_layer"), _stub_page(2, render_kind="text_layer")],
        candidates=_conflict_candidates(),
    )
    conflict = result.conflicts[0]
    assert conflict.values == (
        "申报总价：CNY 120,000.00",
        "申报总价（更正后）：CNY 132,000.00",
    )
    assert " / ".join(conflict.values) == (
        "申报总价：CNY 120,000.00 / 申报总价（更正后）：CNY 132,000.00"
    )
    assert [entry["code"] for entry in result.as_stats()["anomalies"]] == [
        "multi_page_value_conflict"
    ]


def test_e11_unevaluated_token_page_forces_awaiting_evidence() -> None:
    """① 门③ 未评 = 基础数据不全 ⇒ 登记第 6 个 incomplete reason 并强制等证据。"""

    result = _evaluate(
        page_count=2,
        pages=[_stub_page(1, render_kind="raster"), _stub_page(2, render_kind="raster")],
        spans=[
            _stub_span(1, 0, "价税合计：CNY 1,000.00", confidence=0.9),
            _stub_span(2, 0, "价税合计：CNY 2,000.00", confidence=0.9),
        ],
        page_texts=None,
        candidates=[
            _stub_candidate("价税合计", page_no=1, body="1000.0", normalized_value=1000.0),
            _stub_candidate("价税合计", page_no=2, body="2000.0", normalized_value=2000.0),
        ],
    )
    assert "token_comparison_not_evaluated" in gate.QUALITY_INCOMPLETE_REASONS
    assert result.incomplete_reasons == ["token_comparison_not_evaluated"]
    assert result.gate_ran is False
    assert result.decision == "awaiting_evidence"
    assert result.metrics["token_pages_skipped_unknown_text"] == 2
    # 只有**有页原文的页**被跳过；同一门里被评的页照常出结论（这里两页都未评）
    assert [code for code, _page in _codes(result) if code == "token_coverage_gap"] == []


def test_a6_missing_class_basis_is_never_the_placeholder() -> None:
    """⑤ "缺失类必有 basis"必须可被**反证**：占位串出现即缺陷。"""

    result = gate.QualityGateResult()
    result.record("page_missing", page=1, detail={"basis": "revision.page_count=2 but missing page rows [1]"})
    _assert_real_basis(result)
    # 反证有牙齿：真漏了 basis 时兜底占位串会出现，helper 必须报错
    leaky = gate.QualityGateResult()
    leaky.record("page_missing", page=1)
    assert leaky.anomalies[0].detail["basis"] == gate.MISSING_BASIS_PLACEHOLDER
    with pytest.raises(AssertionError):
        _assert_real_basis(leaky)


# ============================================================================
# G 决策 / 落库 / 接线 / 开关（DB 用例）
# ============================================================================


def test_g1_decision_priority() -> None:
    ready = _evaluate(
        page_count=1,
        pages=[_stub_page(1, render_kind="text_layer")],
        page_texts={1: "a"},
    )
    assert ready.decision == "ready" and ready.gate_ran is True
    attention = _evaluate(
        page_count=2,
        pages=[_stub_page(1, render_kind="text_layer"), _stub_page(2, render_kind="text_layer")],
        candidates=_conflict_candidates(),
    )
    assert attention.decision == "attention"
    awaiting = _evaluate(
        page_count=2,
        pages=[_stub_page(1, render_kind="text_layer"), _stub_page(2, render_kind="text_layer")],
        candidates=_conflict_candidates(),
        page_texts={1: "a", 2: "b"},
    )
    # 冲突 + 缺页 ⇒ 取更严重者（等证据）
    awaiting.record("page_missing", page=3, detail={"basis": "x"})
    assert awaiting.decision == "awaiting_evidence"
    assert awaiting.blocking_codes() == ["page_missing"]
    # gate_ran=False 永远优先
    awaiting.incomplete("pages_incomplete")
    assert awaiting.gate_ran is False
    assert awaiting.decision == "awaiting_evidence"


def test_g2_off_mode_never_calls_the_gate_and_stays_byte_identical(
    monkeypatch, world: World, workdir: Path
) -> None:
    """④ 第四道证明：``off`` 档**零调用**（门 patch 成 raise 仍逐字节相同）。"""

    reference = golden_stubs.load_reference()
    calls: list[str] = []

    def _boom(*_args, **_kwargs):
        calls.append("called")
        raise AssertionError("off 档不得调用质量门")

    monkeypatch.setattr(gate, "evaluate_and_record", _boom)
    db = session_for(world.tenant_a)
    try:
        quality_before = db.execute(
            text("SELECT count(*) FROM ocr_runs WHERE stats ? 'quality'")
        ).scalar()
        runs_before = db.execute(text("SELECT count(*) FROM ocr_runs")).scalar()
        fresh = golden_stubs.build_reference(
            db,
            tenant_id=world.tenant_a,
            rule_set_id=world.rule_set_a,
            contract_id=world.contract_a,
            root=workdir / "off-e43",
        )
        runs_after = db.execute(text("SELECT count(*) FROM ocr_runs")).scalar()
        assert calls == [], "off 档一次都不许调用质量门"
        with_quality = db.execute(
            text("SELECT count(*) FROM ocr_runs WHERE stats ? 'quality'")
        ).scalar()
        # **增量断言**（不假设全库只有本用例的 run：先跑 g3 再跑 g2 也必须绿）
        assert with_quality == quality_before, "off 档不得新增任何 quality 报告"
        assert runs_before == runs_after, "off 档不得新增证据 run"
    finally:
        db.close()
    assert fresh["sha256"] == reference["sha256"], "off 档输出与冻结参考不再逐字节相同"


def test_g3_live_run_records_gate_report_and_freezes_thresholds(
    world: World, workdir: Path
) -> None:
    """live 档：``stats.quality`` 落点 + ``run.config['quality_gate']`` 冻结阈值快照。"""

    db = session_for(world.tenant_a)
    try:
        path = _golden_scan_pdf(workdir / "scan_live_e43.pdf", 2)
        document, task = _new_doc_task(
            db, world, path=path, file_type="pdf", flags=_flags("on"), tag="live"
        )
        _ingest_live(db, world, document, task)
        stats = _quality_stats(db, document)
        assert stats["version"] == gate.QUALITY_SCHEMA_VERSION
        assert stats["gate_version"] == gate.GATE_VERSION
        assert stats["gate_ran"] is True
        assert stats["decision"] in ev.QUALITY_DECISIONS
        assert stats["thresholds"] == gate.DEFAULT_THRESHOLDS
        assert isinstance(stats["metrics"], dict) and isinstance(stats["computed_at"], str)
        assert set(stats) >= {
            "version",
            "gate_version",
            "decision",
            "anomalies",
            "conflicts",
            "token_gaps",
            "metrics",
            "thresholds",
            "incomplete_reasons",
            "gate_ran",
            "computed_at",
        }
        run = _latest_run(db, document)
        frozen = (run.config or {})[gate.QUALITY_CONFIG_KEY]
        assert frozen["thresholds"] == gate.DEFAULT_THRESHOLDS
        assert frozen["gate_version"] == gate.GATE_VERSION
        # 两页的 价税合计 / 发票号码 都不同 ⇒ 门⑤ 落 canonical conflicting（发现归 E4.3）
        canonical = {
            row.field_key: row
            for row in db.execute(
                select(ev.CanonicalFact).where(ev.CanonicalFact.document_id == document.id)
            ).scalars()
        }
        assert set(canonical) == {"价税合计", "发票号码"}
        assert stats["conflicts"] and len(stats["conflicts"]) == 2
        fact = canonical["价税合计"]
        assert fact.status == "conflicting"
        assert fact.decided_by == "system"
        assert fact.selected_candidate_id is None
        assert fact.normalized_value is None
        assert fact.slot_key == "价税合计@document"
        assert fact.page_no == 2
        assert fact.raw_text == "1000.0 / 2000.0"
    finally:
        db.close()


def test_g4_shadow_run_writes_only_shadow_stats_and_no_canonical(
    world: World, workdir: Path
) -> None:
    db = session_for(world.tenant_a)
    try:
        path = _golden_scan_pdf(workdir / "scan_shadow_e43.pdf", 2)
        document, task = _new_doc_task(
            db, world, path=path, file_type="pdf", flags=_flags("shadow"), tag="shadow"
        )
        with golden_stubs.patched():
            ocr_task_service.run_shadow_ocr(
                db,
                tenant_id=world.tenant_a,
                doc=document,
                task=task,
                key_fields=list(golden_stubs.FIELD_LIST),
                extra_instructions=None,
                idempotency_key=f"e43-shadow:{task.id}",
            )
        db.commit()
        stats = _quality_stats(db, document)
        assert stats["gate_ran"] is True
        assert stats["conflicts"], "影子 run 的报告里也要看得见冲突"
        assert (
            db.execute(
                select(func.count())
                .select_from(ev.CanonicalFact)
                .where(ev.CanonicalFact.document_id == document.id)
            ).scalar()
            == 0
        ), "shadow 档绝不写 canonical"
    finally:
        db.close()


def test_g5_gate_failure_is_recorded_and_never_raised(
    monkeypatch, world: World, workdir: Path
) -> None:
    db = session_for(world.tenant_a)
    try:
        path = _golden_scan_pdf(workdir / "scan_fail_e43.pdf", 1)
        document, task = _new_doc_task(
            db, world, path=path, file_type="pdf", flags=_flags("on"), tag="fail"
        )
        _ingest_live(db, world, document, task)

        def _explode(**_kwargs):
            raise RuntimeError("门内部炸了")

        monkeypatch.setattr(gate, "evaluate_document", _explode)
        run = _latest_run(db, document)
        stats = gate.evaluate_and_record(
            db,
            document=document,
            run=run,
            mode=ingest.MODE_LIVE,
            page_texts={1: ""},
        )
        assert stats["gate_ran"] is False
        assert stats["incomplete_reasons"] == ["gate_error"]
        assert stats["decision"] == "awaiting_evidence"
        assert stats["metrics"]["error"]
        # 门失败不影响 OCR 结果：文档状态与 run 状态不变
        db.refresh(document)
        assert document.ocr_status == "done"
        assert _latest_run(db, document).status == "done"
    finally:
        db.close()


def test_g6_recompute_refreshes_thresholds_and_keeps_previous(
    world: World, workdir: Path
) -> None:
    db = session_for(world.tenant_a)
    try:
        path = _golden_scan_pdf(workdir / "scan_recompute_e43.pdf", 1)
        document, task = _new_doc_task(
            db, world, path=path, file_type="pdf", flags=_flags("on"), tag="recompute"
        )
        _ingest_live(db, world, document, task)
        run = _latest_run(db, document)
        # 冻结后再改 KNOB：不 recompute 用冻结值，recompute 才刷新
        db.add(
            SystemSetting(
                tenant_id=world.tenant_a,
                key=gate.COVERAGE_RATIO_KNOB,
                value=0.5,
            )
        )
        db.commit()
        frozen = gate.evaluate_and_record(
            db, document=document, run=run, mode=ingest.MODE_LIVE, page_texts={1: ""}
        )
        assert frozen["thresholds"][gate.COVERAGE_RATIO_KNOB] == 0.25
        refreshed = gate.evaluate_and_record(
            db,
            document=document,
            run=run,
            mode=ingest.MODE_LIVE,
            page_texts={1: ""},
            recompute=True,
        )
        assert refreshed["thresholds"][gate.COVERAGE_RATIO_KNOB] == 0.5
        assert refreshed["previous_thresholds"][gate.COVERAGE_RATIO_KNOB] == 0.25
    finally:
        db.close()


def test_g7_quality_codes_do_not_create_rule_findings(world: World, workdir: Path) -> None:
    db = session_for(world.tenant_a)
    try:
        before = db.execute(text("SELECT count(*) FROM rule_findings")).scalar()
        path = _golden_scan_pdf(workdir / "scan_findings_e43.pdf", 2)
        document, task = _new_doc_task(
            db, world, path=path, file_type="pdf", flags=_flags("on"), tag="findings"
        )
        _ingest_live(db, world, document, task)
        stats = _quality_stats(db, document)
        assert stats["anomalies"] or stats["conflicts"], "夹具应当至少产出一条结论"
        after = db.execute(text("SELECT count(*) FROM rule_findings")).scalar()
        assert after == before, "质量码不得写 rule_findings（语义不同源：需 rule_set_id + 编译 run）"
    finally:
        db.close()


def test_g10_shadow_page_candidates_keep_their_own_normalized_values(
    world: World, workdir: Path
) -> None:
    """偏离⑤ 回归：页级候选保留**本页**归一值，门⑤ 在 shadow 档看得见冲突。

    修复前（E4.2 缺陷）：文档级归一值被灌进有页级字段的页 ⇒ page-1 候选的
    ``normalized_value`` 变成末页值 ⇒ 多页异值在证据层消失、门⑤ 在 shadow 档恒为 ``[]``。
    """

    db = session_for(world.tenant_a)
    try:
        path = _golden_scan_pdf(workdir / "scan_shadow_values_e43.pdf", 2)
        document, task = _new_doc_task(
            db, world, path=path, file_type="pdf", flags=_flags("shadow"), tag="shadow-values"
        )
        with golden_stubs.patched():
            ocr_task_service.run_shadow_ocr(
                db,
                tenant_id=world.tenant_a,
                doc=document,
                task=task,
                key_fields=list(golden_stubs.FIELD_LIST),
                extra_instructions=None,
                idempotency_key=f"e43-shadow-values:{task.id}",
            )
        db.commit()
        rows = list(
            db.execute(
                select(ev.FactCandidate).where(ev.FactCandidate.document_id == document.id)
            ).scalars()
        )
        by_key_page = {(row.field_key, int(row.page_no)): row for row in rows}
        # 本页归一值 = 本页看到的值（不再被末页覆盖）
        assert by_key_page[("价税合计", 1)].normalized_value == 1000.0
        assert by_key_page[("价税合计", 2)].normalized_value == 2000.0
        assert by_key_page[("发票号码", 1)].normalized_value == "00123456"
        assert by_key_page[("发票号码", 2)].normalized_value == "00999999"
        assert by_key_page[("价税合计", 1)].raw_text == "1000.0"
        stats = _quality_stats(db, document)
        assert {entry["field_key"] for entry in stats["conflicts"]} == {"价税合计", "发票号码"}
        # anomalies 按 (code, page) 去重（与黄金集同构）：两个分组都落在第 2 页 ⇒ 一条；
        # 每个分组的明细都在 conflicts[] 里（去重次数可观测，绝不静默）
        assert [a["code"] for a in stats["anomalies"]] == ["multi_page_value_conflict"]
        assert stats["anomalies"][0]["page"] == 2
        assert stats["metrics"]["anomalies_deduplicated"] == 1
        assert (
            db.execute(
                select(func.count())
                .select_from(ev.CanonicalFact)
                .where(ev.CanonicalFact.document_id == document.id)
            ).scalar()
            == 0
        ), "shadow 档仍不得写 canonical"
    finally:
        db.close()


def test_g11_recompute_backfills_page_texts_from_projection(
    world: World, workdir: Path
) -> None:
    """① 重算档（不传 ``page_texts``）：从投影**自证回填**逐页原文后正常评估，不落"未评"。"""

    db = session_for(world.tenant_a)
    try:
        path = _golden_scan_pdf(workdir / "scan_backfill_e43.pdf", 2)
        document, task = _new_doc_task(
            db, world, path=path, file_type="pdf", flags=_flags("on"), tag="backfill"
        )
        _ingest_live(db, world, document, task)
        run = _latest_run(db, document)
        refreshed = gate.evaluate_and_record(
            db, document=document, run=run, mode=ingest.MODE_LIVE, page_texts=None
        )
        assert refreshed["metrics"]["page_texts_source"] == "projection"
        assert refreshed["metrics"]["token_pages_evaluated"] == 2
        assert "token_comparison_not_evaluated" not in refreshed["incomplete_reasons"]
        assert refreshed["gate_ran"] is True
        assert refreshed["decision"] != "ready"  # 两页异值仍在 ⇒ attention
        assert refreshed["decision"] == "attention"
    finally:
        db.close()


def test_g13_resume_evaluates_done_pages_from_projection(
    world: World, workdir: Path
) -> None:
    """② 续跑档：本次 run 只重读一页，done 页由投影回填 ⇒ 那些页的 span **被评**（不是"未评"）。"""

    db = session_for(world.tenant_a)
    try:
        path = _golden_scan_pdf(workdir / "scan_resume_e43.pdf", 2)
        document, task = _new_doc_task(
            db, world, path=path, file_type="pdf", flags=_flags("on"), tag="resume"
        )
        _ingest_live(db, world, document, task)
        run = _latest_run(db, document)
        # 模拟续跑：只把**第 2 页**的本次原文交给门（第 1 页是 done 页）
        stats = gate.evaluate_and_record(
            db,
            document=document,
            run=run,
            mode=ingest.MODE_LIVE,
            page_texts={2: golden_stubs.OCR_PAGE_TEXT[1]},
        )
        assert stats["metrics"]["page_texts_source"] == "run+projection"
        assert stats["metrics"]["token_pages_evaluated"] == 2
        assert stats["metrics"]["token_pages_skipped_unknown_text"] == 0
        assert "token_comparison_not_evaluated" not in stats["incomplete_reasons"]
        assert stats["gate_ran"] is True
    finally:
        db.close()


def test_g12_missing_baseline_forces_awaiting_evidence_not_ready(
    world: World, workdir: Path
) -> None:
    """① 回填不到（无投影）⇒ 登记 ``token_comparison_not_evaluated`` 并等证据，**绝不 ready**。"""

    db = session_for(world.tenant_a)
    try:
        document = make_document(
            db, world.tenant_a, world.contract_a, file_type="png", file_name=f"nobase-{uuid.uuid4().hex[:6]}.png"
        )
        revision = make_revision(db, document, page_count=1)
        page = make_page(
            db, revision, page_no=1, render_kind="embedded_image",
            width=600.0, height=400.0, ingest_status="done",
        )
        run = make_run(db, document, revision, status="done")
        make_span(db, revision, page, run=run, ordinal=0, body=_USD_NOTE_LINE, bbox=(10.0, 10.0, 200.0, 40.0))
        db.commit()
        stats = gate.evaluate_and_record(
            db, document=document, revision=revision, run=run, mode="live", page_texts=None
        )
        assert stats["metrics"]["page_texts_source"] == "unknown"
        assert stats["metrics"]["token_pages_skipped_unknown_text"] == 1
        assert stats["incomplete_reasons"] == ["token_comparison_not_evaluated"]
        assert stats["gate_ran"] is False
        assert stats["decision"] == "awaiting_evidence"
        # 本地 token 在、基线没有 ⇒ 不报 gap（没查过 ≠ 缺失），但绝不 ready
        assert stats["anomalies"] == []
        assert stats["token_gaps"] == []
    finally:
        db.close()


def test_g8_anomaly_cap_is_reported_not_silent() -> None:
    result = gate.QualityGateResult()
    for page_no in range(1, gate.MAX_ANOMALIES + 3):
        result.record("page_missing", page=page_no, detail={"basis": f"缺第 {page_no} 页"})
    stats = result.as_stats()
    assert len(stats["anomalies"]) == gate.MAX_ANOMALIES
    assert stats["metrics"]["anomalies_truncated"] is True
    assert stats["metrics"]["anomalies_dropped"] == 2


def test_g9_gate_module_mode_branch_is_registered_in_ast_guard() -> None:
    """模块登记进 AST 守卫：mode 分支**只在**声明入口里。"""

    import re

    literal = re.compile(r"\bMODE_[A-Z_]+\b|['\"](off|shadow|live)['\"]")
    tree = ast.parse(_GATE_PATH.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Compare) and literal.search(ast.unparse(inner)):
                found.add(node.name)
                break
    assert found == {"evaluate_and_record"}, found
    assert gate.QUALITY_DECISIONS == ev.QUALITY_DECISIONS
