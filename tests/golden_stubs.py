# -*- coding: utf-8 -*-
"""E4.2 C0：``off`` 档（旧链路）冻结桩与冻结参考构造器。

Task E4.2 的第一条硬约束是 **``evidence.v2_mode=off`` 时逐字节等于改动前**。本模块提供
"固定桩 + 固定输入 + 固定场景"，在 HEAD ``6b01eb0``（改动前）上产出
``tests/fixtures/ocr_legacy_reference.json``；E4.2 落地后由
``tests/test_page_evidence_ingest.py`` 重跑**同一场景**并与冻结值逐键相等比对。

覆盖四条输入路径（拆解 §1）：文本 PDF / 扫描 PDF / PNG·JPG / DOCX。

桩只固定**不可复现的外部输入**——VLM 多模态返回、LLM 字段提取返回、RapidOCR 行坐标、
pdfplumber 文本——**不**替换旧链路自己的编排、多页合并、字段归一与落库代码；这样
"off 逐字节"证明的是 E4.2 没有改动旧链路，而不是"两边都走了同一个桩"。

独立脚本入口与 pytest 共用：本模块在任何 ``app.*`` 导入之前调用
``tests/db_safety.bind_test_database()``（缺 ``_test`` DSN 时退出码 2）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.normpath(os.path.join(_TEST_DIR, "..", "backend"))
for _candidate in (_TEST_DIR, _BACKEND_DIR):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于任何 app.* 导入（独立脚本入口缺 _test DSN 时退出码 2）。
from db_safety import bind_test_database  # noqa: E402

bind_test_database()

from app.models import Document, OcrTask  # noqa: E402
from app.services import ocr_service, ocr_task_service  # noqa: E402

#: 冻结参考的场景版本：桩的输出或场景形状变化时必须 +1（否则"逐键相等"会掩盖变化）。
SCENARIO_VERSION = 2

#: 冻结参考产出时的仓库 HEAD（如实标注"改动前"这一事实）。
REFERENCE_HEAD = "6b01eb0"

#: 固定文档类型（内置类型，字段模板走 ``constants.FIELD_TEMPLATES``）。
DOC_TYPE = "增值税发票"
FIELD_LIST = ["合同号", "发票号码", "价税合计", "开票日期"]

#: 文件名标记：桩按这些标记分派（不依赖文件内容，避免 fitz/PIL 版本漂移）。
MARKER_NATIVE = "native"
MARKER_SCAN = "scan"
MARKER_IMAGE = "receipt"
MARKER_DOCX = "order"
MARKER_LONG = "long"

# ---- 固定外部输入（冻结） ----------------------------------------------------

#: 文本 PDF 的 pdfplumber 文本（桩：文本型 PDF 的读取结果）。
NATIVE_TEXT = (
    "合同号：24HCSP000000123\n"
    "价税合计：CNY 860,000.00\n"
    "开票日期：2026-01-05\n"
    "备注：以上金额以人民币结算。"
)

#: 长文本（> ``PROMPT_WINDOW_LIMIT``）：取证"off 档不做窗口化、与旧路径同调用次数"。
LONG_NATIVE_TEXT = "".join(
    f"第{i:04d}行 金额 {i * 7 % 9973}.00 元 备注 说明文字占位\n" for i in range(1, 700)
)
assert len(LONG_NATIVE_TEXT) > 4000

#: 扫描 PDF 逐页 VLM 返回（页 2 的 发票号码 覆盖页 1 —— 旧链路 `:460-464` 的合并行为）。
OCR_PAGE_TEXT = (
    "发票号码：00123456\n价税合计：CNY 1,000.00",
    "发票号码：00999999\n价税合计：CNY 2,000.00",
)
OCR_PAGE_FIELDS: tuple[dict, ...] = (
    {"发票号码": "00123456", "价税合计": 1000.0, "空白字段": None},
    {"发票号码": "00999999", "价税合计": 2000.0, "空白字段": ""},
)
OCR_PAGE_STAMP: tuple[bool | None, ...] = (True, None)
OCR_PAGE_CONFIDENCE = (0.9, 0.7)

#: 单张图片（PNG）的 VLM 返回。
IMAGE_TEXT = "价税合计：CNY 1,200.00"
IMAGE_FIELDS: dict = {"价税合计": 1200.0, "发票号码": "00000001"}
IMAGE_STAMP: bool | None = True
IMAGE_CONFIDENCE = 0.55

#: LLM 字段提取返回（文本 PDF / DOCX；含空值以覆盖"空值不覆盖"的分支）。
LLM_RESPONSE: dict = {
    "fields": {"合同号": "24HCSP000000999", "开票日期": "2024年7月18日", "空字段": None},
    "has_stamp": False,
    "confidence": 0.66,
}

#: DOCX 段落（真实 python-docx 提取；段落文本不归一，逐字入库）。
DOCX_PARAGRAPHS = ("订单金额：CNY 128,000.00", "供应商：示例供应商", "备注：DOCX 无横向坐标")

#: RapidOCR 行坐标桩（**归一化 0-1**，与 ``ocr_layout_service.extract_layout_lines`` 同形）。
LAYOUT_PAGE_0 = [
    {"text": "发票号码：00123456", "bbox": [0.08, 0.1, 0.42, 0.13]},
    {"text": "价税合计：CNY 1,000.00", "bbox": [0.08, 0.14, 0.5, 0.17]},
]
LAYOUT_PAGE_1 = [
    {"text": "发票号码：00999999", "bbox": [0.08, 0.11, 0.42, 0.14]},
    {"text": "价税合计：CNY 2,000.00", "bbox": [0.08, 0.15, 0.5, 0.18]},
]
LAYOUT_IMAGE = [{"text": "价税合计：CNY 1,200.00", "bbox": [0.1, 0.2, 0.6, 0.24]}]

#: 逐页固定行（索引 = 页序号 - 1）；超出部分由 :func:`_fixed_layout_lines` 公式外推。
LAYOUT_PAGES: tuple[list[dict], ...] = (LAYOUT_PAGE_0, LAYOUT_PAGE_1)

_PAGE_RE = re.compile(r"^page_(\d+)\.png$")


# ============================================================================
# 固定桩
# ============================================================================


def page_payload(index: int) -> dict:
    """第 ``index`` 页（0 基）的固定 OCR 结果；超出冻结页数的页用确定性公式外推。"""

    if 0 <= index < len(OCR_PAGE_TEXT):
        return {
            "success": True,
            "text": OCR_PAGE_TEXT[index],
            "fields": dict(OCR_PAGE_FIELDS[index]),
            "has_stamp": OCR_PAGE_STAMP[index],
            "confidence": OCR_PAGE_CONFIDENCE[index],
        }
    page_no = index + 1
    return {
        "success": True,
        "text": f"第 {page_no} 页：价税合计 CNY {1000 * page_no}.00",
        "fields": {"价税合计": float(1000 * page_no), "页码": page_no},
        "has_stamp": None,
        "confidence": 0.5,
    }


class FixedOcrClient:
    """固定多模态 OCR 桩：按"页序号 / 文件标记"返回固定结果。

    ``fail_indexes``（0 基页序号）用于取证"中间页失败不重编号 / 恢复只重跑未完成页"。
    """

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fail_indexes: set[int] = set()

    def recognize(self, image_path: str, **_kwargs: Any) -> dict:
        base = os.path.basename(str(image_path))
        self.calls.append(base)
        match = _PAGE_RE.match(base)
        if match:
            index = int(match.group(1))
            if index in self.fail_indexes:
                return {"success": False, "error": f"桩：第 {index + 1} 页识别失败"}
            return page_payload(index)
        return {
            "success": True,
            "text": IMAGE_TEXT,
            "fields": dict(IMAGE_FIELDS),
            "has_stamp": IMAGE_STAMP,
            "confidence": IMAGE_CONFIDENCE,
        }


class FixedLlmClient:
    """固定 LLM 桩：``chat_json`` 永远返回同一份 JSON（无网络、无随机性）。"""

    model = "stub-field-extractor-v1"
    base_url = "http://stub.invalid"

    def __init__(self) -> None:
        self.calls = 0
        #: 每次调用的**用户提示词长度**（取证：off 档必须与旧路径同调用次数/同长度）
        self.prompt_chars: list[int] = []

    def chat_json(self, messages: Any = None, **_kwargs: Any) -> dict:
        self.calls += 1
        if isinstance(messages, (list, tuple)):
            for message in messages:
                if isinstance(message, dict) and message.get("role") == "user":
                    self.prompt_chars.append(len(str(message.get("content") or "")))
                    break
        return json.loads(json.dumps(LLM_RESPONSE))


def _fixed_extract_text_pdf(pdf_path: str) -> str:
    """文本 PDF 读取桩：扫描件标记返回空（走扫描路径），长文本标记返回 >4000 字文本。"""

    name = os.path.basename(str(pdf_path))
    if MARKER_SCAN in name:
        return ""
    if MARKER_LONG in name:
        return LONG_NATIVE_TEXT
    return NATIVE_TEXT


def _fixed_layout_lines(image_path: str) -> list[dict]:
    """RapidOCR 坐标桩：按文件名分派固定行（归一化 0-1）。"""

    base = os.path.basename(str(image_path))
    match = _PAGE_RE.match(base)
    if match:
        index = int(match.group(1))
        if index < len(LAYOUT_PAGES):
            return [dict(line) for line in LAYOUT_PAGES[index]]
        top = 0.1 + 0.05 * index
        return [
            {"text": f"第 {index + 1} 页", "bbox": [0.08, top, 0.42, top + 0.03]},
        ]
    return [dict(line) for line in LAYOUT_IMAGE]


def _fixed_extract_layout_lines(image_path: str, _min_confidence: float = 0.35) -> list[dict]:
    return _fixed_layout_lines(image_path)


def _fixed_extract_layout_spans(image_path: str, _min_confidence: float = 0.35) -> list[dict]:
    """绝对像素坐标桩：归一化桩值 × 图片像素尺寸（真实换算路径，可验算）。"""

    from PIL import Image

    with Image.open(image_path) as image:
        width, height = image.size
    spans: list[dict] = []
    for line in _fixed_layout_lines(image_path):
        x1, y1, x2, y2 = line["bbox"]
        spans.append(
            {
                "text": line["text"],
                "bbox": [x1 * width, y1 * height, x2 * width, y2 * height],
                "confidence": 0.9,
            }
        )
    return spans


class Recorder:
    """记录一次场景运行中被桩接到的调用与 ``process_document`` 返回值。"""

    def __init__(self) -> None:
        self.ocr = FixedOcrClient()
        self.llm = FixedLlmClient()
        self.processed: list[dict] = []


@contextmanager
def patched() -> Iterator[Recorder]:
    """安装固定桩；退出时逐项还原（异常路径也还原）。"""

    recorder = Recorder()
    # ``extract_layout_spans`` 是 E4.2 才有的入口：在 HEAD（`6b01eb0`）上不存在，
    # 因此按"存在才还原"处理，让同一份桩模块能在改动前/后两个检出上跑（冻结参考可比）。
    originals = {
        "get_ocr_client": ocr_service.get_ocr_client,
        "get_llm_client": ocr_service.get_llm_client,
        "extract_layout_lines": ocr_service.extract_layout_lines,
        "extract_layout_spans": getattr(ocr_service, "extract_layout_spans", None),
        "_extract_text_pdf": ocr_service._extract_text_pdf,
        "task_process_document": ocr_task_service.process_document,
    }
    real_process_document = ocr_task_service.process_document

    def _record(doc, **kwargs):
        result = real_process_document(doc, **kwargs)
        recorder.processed.append(result)
        return result

    ocr_service.get_ocr_client = lambda: recorder.ocr  # type: ignore[assignment]
    ocr_service.get_llm_client = lambda: recorder.llm  # type: ignore[assignment]
    ocr_service.extract_layout_lines = _fixed_extract_layout_lines  # type: ignore[assignment]
    ocr_service.extract_layout_spans = _fixed_extract_layout_spans  # type: ignore[assignment]
    ocr_service._extract_text_pdf = _fixed_extract_text_pdf  # type: ignore[assignment]
    ocr_task_service.process_document = _record  # type: ignore[assignment]
    try:
        yield recorder
    finally:
        ocr_service.get_ocr_client = originals["get_ocr_client"]  # type: ignore[assignment]
        ocr_service.get_llm_client = originals["get_llm_client"]  # type: ignore[assignment]
        ocr_service.extract_layout_lines = originals["extract_layout_lines"]  # type: ignore[assignment]
        if originals["extract_layout_spans"] is None:
            ocr_service.__dict__.pop("extract_layout_spans", None)
        else:
            ocr_service.extract_layout_spans = originals["extract_layout_spans"]  # type: ignore[assignment]
        ocr_service._extract_text_pdf = originals["_extract_text_pdf"]  # type: ignore[assignment]
        ocr_task_service.process_document = originals["task_process_document"]  # type: ignore[assignment]


# ============================================================================
# 输入文件（运行时确定性生成；二进制不入库）
# ============================================================================


def materialize_inputs(root: Path) -> dict[str, Path]:
    """生成四条输入路径的四个文件，返回 ``case 名 -> 路径``。"""

    import fitz
    from docx import Document as DocxDocument
    from PIL import Image, ImageDraw

    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}

    for case, marker, pages in (
        ("native_pdf", MARKER_NATIVE, 2),
        ("scanned_pdf", MARKER_SCAN, 2),
        ("long_pdf", MARKER_LONG, 1),
    ):
        path = root / f"{marker}_2p.pdf"
        doc = fitz.open()
        for index in range(pages):
            page = doc.new_page(width=595, height=842)
            page.insert_text((48, 106 + index * 14), f"page {index + 1}", fontsize=10)
        doc.save(str(path))
        doc.close()
        paths[case] = path

    image_path = root / f"{MARKER_IMAGE}_image.png"
    image = Image.new("RGB", (600, 400), "white")
    draw = ImageDraw.Draw(image)
    draw.text((60, 80), "amount CNY 1,200.00", fill="black")
    image.save(image_path)
    paths["image"] = image_path

    docx_path = root / f"{MARKER_DOCX}_doc.docx"
    document = DocxDocument()
    for paragraph in DOCX_PARAGRAPHS:
        document.add_paragraph(paragraph)
    document.save(str(docx_path))
    paths["docx"] = docx_path

    return paths


_CASE_META: tuple[tuple[str, str, str], ...] = (
    ("native_pdf", "pdf", MARKER_NATIVE),
    ("scanned_pdf", "pdf", MARKER_SCAN),
    ("long_pdf", "pdf", MARKER_LONG),
    ("image", "png", MARKER_IMAGE),
    ("docx", "docx", MARKER_DOCX),
)


def seed_document(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    contract_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    case: str,
    path: Path,
) -> tuple[Document, OcrTask]:
    """建一行 ``documents`` + 一行 ``ocr_tasks``（不触发后台线程）。"""

    file_type = next(meta[1] for meta in _CASE_META if meta[0] == case)
    document = Document(
        tenant_id=tenant_id,
        contract_id=contract_id,
        file_name=path.name,
        file_path=str(path),
        file_type=file_type,
        doc_type=DOC_TYPE,
        ocr_status="pending",
    )
    db.add(document)
    db.flush()
    task = OcrTask(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        scope="single_doc",
        doc_id=document.id,
        contract_id=contract_id,
        total_count=1,
        stage="准备中",
        status="pending",
        feature_flags_snapshot={},
    )
    db.add(task)
    db.commit()
    return document, task


# ============================================================================
# 运行 / 快照
# ============================================================================

_LEGACY_COLUMNS = (
    "ocr_status",
    "has_stamp",
    "ocr_confidence",
    "ocr_text",
    "ocr_layout",
    "extracted_fields",
)


def legacy_row_snapshot(db: Any, doc_id: uuid.UUID) -> dict:
    """原始 SQL 读取 6 个旧列（逐字节：JSONB 原样，不经 ORM 归一）。"""

    from sqlalchemy import text

    row = db.execute(
        text(
            "SELECT ocr_status, has_stamp, ocr_confidence, ocr_text, ocr_layout, "
            "extracted_fields FROM documents WHERE id = :id"
        ),
        {"id": str(doc_id)},
    ).mappings().one()
    payload: dict[str, Any] = {}
    for column in _LEGACY_COLUMNS:
        value = row[column]
        if isinstance(value, str) and column in ("ocr_layout", "extracted_fields"):
            value = json.loads(value)
        payload[column] = value
    return payload


def run_legacy_ocr(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    document: Document,
    task: OcrTask,
) -> None:
    """直接调同步内核（不起线程），走完整条旧链路：识别 → 归一 → 落库。"""

    ocr_task_service._process_single_doc(
        task.id,
        tenant_id,
        document.id,
        {"field_list": list(FIELD_LIST), "rendered_instructions": None},
    )


#: 场景里的四个 case（顺序固定：冻结 JSON 的键序与断言可复现）。
CASES: tuple[str, ...] = tuple(meta[0] for meta in _CASE_META)


def build_reference(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    contract_id: uuid.UUID,
    root: Path,
) -> dict:
    """跑完全部四个 case，产出冻结参考 payload（**纯 JSON**）。"""

    inputs = materialize_inputs(root)
    cases: list[dict] = []
    for case in CASES:
        document, task = seed_document(
            db,
            tenant_id=tenant_id,
            contract_id=contract_id,
            rule_set_id=rule_set_id,
            case=case,
            path=inputs[case],
        )
        with patched() as recorder:
            run_legacy_ocr(db, tenant_id=tenant_id, document=document, task=task)
            processed = list(recorder.processed)
            llm_calls = recorder.llm.calls
            prompt_chars = list(recorder.llm.prompt_chars)
        db.expire_all()
        row = legacy_row_snapshot(db, document.id)
        cases.append(
            {
                "case": case,
                "file_name": document.file_name,
                "file_type": document.file_type,
                "process_document": processed[0] if processed else None,
                "documents_row": row,
                # 取证：off 档的 LLM 调用次数与提示词长度（窗口化必须门控在 live/shadow）
                "llm_calls": llm_calls,
                "prompt_chars": prompt_chars,
            }
        )
    payload = {
        "scenario_version": SCENARIO_VERSION,
        "captured_at_head": REFERENCE_HEAD,
        "doc_type": DOC_TYPE,
        "field_list": list(FIELD_LIST),
        "cases": cases,
    }
    payload["sha256"] = {
        "documents_row": {
            case["case"]: _sha256_json(case["documents_row"]) for case in cases
        },
        "process_document": {
            case["case"]: _sha256_json(case["process_document"]) for case in cases
        },
        "llm": {
            case["case"]: _sha256_json(
                {"llm_calls": case["llm_calls"], "prompt_chars": case["prompt_chars"]}
            )
            for case in cases
        },
    }
    payload["sha256"]["payload"] = _sha256_json(
        {k: v for k, v in payload.items() if k != "sha256"}
    )
    return payload


def _sha256_json(payload: Any) -> str:
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_reference(path: Path | str | None = None) -> dict:
    """读取冻结参考（默认 ``tests/fixtures/ocr_legacy_reference.json``）。"""

    target = Path(path) if path is not None else reference_path()
    with open(target, encoding="utf-8") as handle:
        return json.load(handle)


def reference_path() -> Path:
    return Path(_TEST_DIR) / "fixtures" / "ocr_legacy_reference.json"


__all__ = [
    "CASES",
    "DOC_TYPE",
    "DOCX_PARAGRAPHS",
    "FIELD_LIST",
    "FixedLlmClient",
    "FixedOcrClient",
    "IMAGE_TEXT",
    "LAYOUT_IMAGE",
    "LAYOUT_PAGE_0",
    "LAYOUT_PAGES",
    "LONG_NATIVE_TEXT",
    "MARKER_LONG",
    "LAYOUT_PAGE_1",
    "LLM_RESPONSE",
    "NATIVE_TEXT",
    "OCR_PAGE_TEXT",
    "REFERENCE_HEAD",
    "Recorder",
    "SCENARIO_VERSION",
    "build_reference",
    "legacy_row_snapshot",
    "load_reference",
    "materialize_inputs",
    "page_payload",
    "patched",
    "reference_path",
    "run_legacy_ocr",
    "seed_document",
]
