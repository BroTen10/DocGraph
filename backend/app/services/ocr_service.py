"""OCR 与文本提取服务。

策略：
- 文本型 PDF：pdfplumber 直接提取文本（不调 OCR）+ PyMuPDF 原生行坐标（证据层用）
- 扫描型 PDF：用 PyMuPDF 把每页渲染成图片，逐页调 DeepSeek 多模态模型
- 图片（PNG/JPG）：直接调 DeepSeek 多模态模型
- DOCX：python-docx 提取段落文本（**无横向几何 ⇒ 不伪造 bbox**）
- 提取结果统一为 {text, has_stamp, fields, confidence, success}

Task E4.2（Q4/Q5/Q7）：新增"页材质"采集（``collect_materials=True`` 时才启用 ⇒
``off`` 档**零新增开销、逐字节等于重构前**）：

- :func:`iter_pdf_page_images`：逐页渲染（生成器；与旧 ``_pdf_pages_to_images`` 同矩阵同编码，
  **字节相同**，旧入口保留为 ``list(...)`` 包装）；
- :func:`read_native_pages`：文本 PDF 的**原生**行级 bbox（``fitz.get_text("dict")``，PDF 点）；
- :func:`iter_render_pages` / :func:`read_image_page` / :func:`read_docx_page`：其余三种页材质；
- ``process_document(..., page_scope=[...])``：**只跑指定页**（断点续跑的入口）。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Optional

from ..constants import FIELD_TEMPLATES
from ..llm_client import LLMError, get_llm_client
from ..models import Document
from ..ocr_client import get_ocr_client
from .evidence_ingest_service import PageMaterial
from .ocr_layout_service import (
    extract_layout_lines,
    extract_layout_spans,
    image_size,
    scale_spans,
    spans_to_normalized_lines,
)
from .settings_service import get_prompt

logger = logging.getLogger(__name__)

#: 扫描页渲染 DPI（与重构前一致：坐标换算 ``px * 72 / dpi`` 依赖它）。
PDF_RENDER_DPI = 200

#: 字段提取的文本窗口（Q7⑤）：**Token 不是约束，砍智能才是红线**——
#: 长文本切成有重叠的多窗口逐窗抽取，绝不 ``text[:4000]`` 静默截断。
PROMPT_WINDOW_LIMIT = 4000
PROMPT_WINDOW_OVERLAP = 200


class PageCheckpointError(RuntimeError):
    """页级 checkpoint 落库失败（回调抛错）。

    这类错误**必须**传出 ``process_document``：吞掉它会让"页没存下来"伪装成"识别成功"。
    """


#: 页材质单位（写进 ``document_pages.quality.unit``）。
UNIT_PDF_POINTS = "pdf_points"
UNIT_IMAGE_PIXELS = "image_pixels"
UNIT_NONE = "none"


def resolve_field_template(
    db,
    tenant_id: uuid.UUID | None,
    doc_type: str,
) -> list[str]:
    """字段模板解析（批次 10 Phase B）：DocumentType.key_fields 优先（动态注册/规则导入预填），
    constants.FIELD_TEMPLATES 兜底。未注册类型返回空（走自由提取兜底）。"""
    try:
        from sqlalchemy import select
        from ..models import DocumentType
        dt = db.execute(
            select(DocumentType).where(
                DocumentType.tenant_id == tenant_id,
                DocumentType.name == doc_type,
            )
        ).scalars().first()
        if dt is not None and dt.key_fields:
            return list(dt.key_fields)
    except Exception:
        logger.warning("解析字段模板失败，回退 constants: %s", doc_type, exc_info=True)
    return FIELD_TEMPLATES.get(doc_type, [])


# ============ 一期：OCR 增强点（类型专属指令 + 备注类补充字段） ============

# 生效范围：默认使用类型增强点；base = 仅基础字段模板（用于对比重跑/排查）
OCR_PROFILE_TYPE = "type"
OCR_PROFILE_BASE = "base"


def compose_field_list(base_fields: list[str], extra_fields: list[str]) -> list[str]:
    """合并字段清单：基础字段在前，补充字段去重后追加，保持原顺序。"""
    out: list[str] = []
    for name in list(base_fields or []) + list(extra_fields or []):
        name = str(name).strip()
        if name and name not in out:
            out.append(name)
    return out


def resolve_ocr_profile(
    db,
    tenant_id: uuid.UUID | None,
    doc_type: str,
    profile: str = OCR_PROFILE_TYPE,
) -> dict:
    """解析某文档类型本次生效的 OCR 增强点。

    profile="type"（默认）：基础字段 + 该类型的备注类补充字段 + 专属指令；
    profile="base"：仅基础字段模板，忽略增强点（未配置增强点时两者等价）。

    Returns:
        {"profile", "base_fields", "extra_fields", "instructions", "field_list"}
    """
    base_fields = list(resolve_field_template(db, tenant_id, doc_type) or [])
    extra_fields: list[str] = []
    instructions: str | None = None

    if profile != OCR_PROFILE_BASE and db is not None:
        try:
            from sqlalchemy import select
            from ..models import DocumentType

            dt = db.execute(
                select(DocumentType).where(
                    DocumentType.tenant_id == tenant_id,
                    DocumentType.name == doc_type,
                )
            ).scalars().first()
            if dt is not None:
                extra_fields = [
                    str(f).strip() for f in (dt.ocr_extra_fields or []) if str(f).strip()
                ]
                raw = (dt.ocr_extract_instructions or "").strip()
                instructions = raw or None
        except Exception:
            logger.warning("解析 OCR 增强点失败（按基础模板处理）: %s", doc_type, exc_info=True)

    return {
        "profile": OCR_PROFILE_BASE if profile == OCR_PROFILE_BASE else OCR_PROFILE_TYPE,
        "base_fields": base_fields,
        "extra_fields": extra_fields,
        "instructions": instructions,
        "field_list": compose_field_list(base_fields, extra_fields),
    }


def render_extra_instructions(
    db,
    tenant_id: uuid.UUID | None,
    doc_type: str,
    profile: dict,
) -> str | None:
    """把类型专属指令套进可配置的包装模板；无指令时返回 None（不注入）。"""
    raw = (profile or {}).get("instructions")
    if not raw:
        return None
    tpl = get_prompt(db, tenant_id, "ocr.image.extra_instructions")
    try:
        return tpl.format(doc_type=doc_type, extra_instructions=raw)
    except (KeyError, IndexError, ValueError):
        # 模板被改坏时不阻断识别，退回指令正文
        logger.warning("OCR 增强点包装模板占位符异常，已退回指令正文")
        return str(raw)


def build_applied_config(profile: str, profiles_by_type: dict[str, dict]) -> dict:
    """生成 OCR 任务生效快照（FR-5），供追溯「这次识别用了哪版增强点」。"""
    return {
        "profile": OCR_PROFILE_BASE if profile == OCR_PROFILE_BASE else OCR_PROFILE_TYPE,
        "doc_types": {
            name: {
                "base_fields": list(p.get("base_fields") or []),
                "extra_fields": list(p.get("extra_fields") or []),
                "instructions": p.get("instructions"),
                "field_list": list(p.get("field_list") or []),
            }
            for name, p in (profiles_by_type or {}).items()
        },
    }


# ============ 文本提取（逐字节与重构前一致） ============


def _extract_text_pdf_pages(pdf_path: str) -> list[tuple[int, str]]:
    """逐页提取文本：``[(page_no, text)]``，**空页不跳过**（页号不许漂移）。"""
    import pdfplumber

    pages: list[tuple[int, str]] = []
    with pdfplumber.open(pdf_path) as pdf:
        for index, page in enumerate(pdf.pages, start=1):
            pages.append((index, page.extract_text() or ""))
    return pages


def _extract_text_pdf(pdf_path: str) -> str:
    """文本型 PDF 直接提取文本（跳空页后 ``\\n`` 拼接；与重构前逐字节一致）。"""
    return "\n".join(text for _no, text in _extract_text_pdf_pages(pdf_path) if text.strip())


def _is_scanned_pdf(pdf_path: str, min_chars: int = 50) -> bool:
    """判断 PDF 是否为扫描件（文本提取几乎为空）。"""
    try:
        text = _extract_text_pdf(pdf_path)
        return len(text.strip()) < min_chars
    except Exception:
        return True  # 提取失败按扫描件处理


def join_page_texts(pairs: Iterable[tuple[int, str]]) -> tuple[str, list[dict]]:
    """把 ``[(page_no, text)]`` 拼成 ``(全文, 页→字符区间)``（页间一个 ``\n``）。

    区间描述的就是返回的全文：``ranges[-1]["end"] == len(text)``，空页是零宽区间。
    """

    parts: list[str] = []
    ranges: list[dict] = []
    cursor = 0
    for page_no, page_text in pairs:
        payload = page_text or ""
        start = cursor
        if payload:
            parts.append(payload)
            cursor += len(payload) + 1  # +1 = 页间换行
        ranges.append({"page": int(page_no), "start": start, "end": start + len(payload)})
    return "\n".join(parts), ranges


def is_scanned_pdf(pdf_path: str, min_chars: int = 50) -> bool:
    """公开判据（``_is_scanned_pdf`` 的别名）：扫描件 ⇒ 走渲染 + 多模态。"""
    return _is_scanned_pdf(pdf_path, min_chars)


def classify_ingest(file_type: str, path: str) -> tuple[str, str]:
    """``(ingest_source, run_kind)``：一次判定，写进修订与 run（都用冻结词表）。

    文本 PDF / DOCX ⇒ ``native_text``（原生文本层，无 OCR）；扫描 PDF ⇒ ``render``；
    PNG/JPG ⇒ ``local_ocr``；后两者合并为 run_kind ``scanned_ocr``（Q9：**不新增枚举值**）。
    """

    if file_type == "pdf":
        if _is_scanned_pdf(path):
            return "render", "scanned_ocr"
        return "native_text", "native_text"
    if file_type in ("png", "jpg", "jpeg"):
        return "local_ocr", "scanned_ocr"
    return "native_text", "native_text"


def iter_pdf_page_images(pdf_path: str, dpi: int = PDF_RENDER_DPI) -> Iterator[bytes]:
    """把 PDF 每页渲染成 PNG 字节流（逐页产出，不再一次性全进内存）。

    与重构前的 ``_pdf_pages_to_images`` **同一矩阵、同一编码** ⇒ 逐页字节相同。
    """
    import fitz  # PyMuPDF

    doc = fitz.open(pdf_path)
    try:
        for page in doc:
            mat = fitz.Matrix(dpi / 72, dpi / 72)
            pix = page.get_pixmap(matrix=mat)
            yield pix.tobytes("png")
    finally:
        doc.close()


def _pdf_pages_to_images(pdf_path: str, dpi: int = PDF_RENDER_DPI) -> list[bytes]:
    """旧入口（保留：既有调用方与 off 档继续用），字节与 :func:`iter_pdf_page_images` 相同。"""
    return list(iter_pdf_page_images(pdf_path, dpi))


def _extract_docx(docx_path: str) -> str:
    """从 DOCX 提取文本。"""
    from docx import Document as DocxDocument

    doc = DocxDocument(docx_path)
    return "\n".join(p.text for p in doc.paragraphs if p.text.strip())


# ============ 页材质（E4.2：四条输入路径各自的页与坐标系） ============


def read_native_pages(
    pdf_path: str, page_scope: Iterable[int] | None = None
) -> list[PageMaterial]:
    """文本 PDF：**原生**文本层行级 bbox（PDF 点，绝对坐标；不存图、不伪造）。

    空页照样产出（``lines=[]``）：页号与 PDF 页序一一对应，绝不因"没文本"漂移。
    ``page_scope`` 给出时**只读这些页**（未完成页恢复：done 页不重读）。
    """
    import fitz

    scope = None if page_scope is None else {int(no) for no in page_scope}
    materials: list[PageMaterial] = []
    doc = fitz.open(pdf_path)
    try:
        for index, page in enumerate(doc, start=1):
            if scope is not None and index not in scope:
                continue
            rect = page.rect
            lines: list[dict] = []
            try:
                blocks = page.get_text("dict").get("blocks", [])
            except Exception:  # pragma: no cover - 损坏页
                blocks = []
            for block in blocks:
                if block.get("type") != 0:  # 0 = 文本块
                    continue
                for line in block.get("lines", []):
                    text = "".join(str(span.get("text") or "") for span in line.get("spans", []))
                    if not text.strip():
                        continue
                    bbox = line.get("bbox")
                    box = (
                        [float(value) for value in bbox]
                        if isinstance(bbox, (list, tuple)) and len(bbox) == 4
                        else None
                    )
                    lines.append(
                        {"text": text, "bbox": box, "bbox_source": "native_pdf" if box else None}
                    )
            materials.append(
                PageMaterial(
                    page_no=index,
                    render_kind="text_layer",
                    coord_space="absolute",
                    unit=UNIT_PDF_POINTS,
                    width=float(rect.width),
                    height=float(rect.height),
                    rotation=int(page.rotation or 0),
                    lines=lines,
                    quality={"unit": UNIT_PDF_POINTS, "text_layer": True},
                )
            )
    finally:
        doc.close()
    return materials


def iter_render_pages(
    pdf_path: str, dpi: int = PDF_RENDER_DPI, page_scope: Iterable[int] | None = None
) -> Iterator[PageMaterial]:
    """扫描 PDF：逐页渲染为 PNG（落盘由调用方决定）+ 页尺寸（PDF 点）+ 像素尺寸。

    ``render_kind='raster'``、``unit='pdf_points'``：span 存 **PDF 点**（px × 72/dpi，
    与黄金集容差 8.0 内一致），像素尺寸记在 ``quality`` 里便于回溯。

    ``page_scope`` 给出时**只渲染这些页**（scope 判定在 ``get_pixmap`` **之前**：
    恢复时 done 页既不重读也不重渲染）。
    """
    import fitz

    scope = None if page_scope is None else {int(no) for no in page_scope}
    doc = fitz.open(pdf_path)
    try:
        for index, page in enumerate(doc, start=1):
            if scope is not None and index not in scope:
                continue
            rect = page.rect
            mat = fitz.Matrix(dpi / 72, dpi / 72)
            pix = page.get_pixmap(matrix=mat)
            materials = PageMaterial(
                page_no=index,
                render_kind="raster",
                coord_space="absolute",
                unit=UNIT_PDF_POINTS,
                width=float(rect.width),
                height=float(rect.height),
                rotation=int(page.rotation or 0),
                image_bytes=pix.tobytes("png"),
                quality={
                    "unit": UNIT_PDF_POINTS,
                    "dpi": int(dpi),
                    "pixel_width": int(pix.width),
                    "pixel_height": int(pix.height),
                },
            )
            yield materials
    finally:
        doc.close()


def read_image_page(image_path: str) -> PageMaterial:
    """PNG/JPG：单页 ``embedded_image``（引用原文件，不复制），坐标是**像素**。"""

    size = image_size(image_path)
    width, height = size if size is not None else (None, None)
    spans = extract_layout_spans(image_path)
    return PageMaterial(
        page_no=1,
        render_kind="embedded_image",
        coord_space="absolute",
        unit=UNIT_IMAGE_PIXELS,
        width=float(width) if width else None,
        height=float(height) if height else None,
        lines=[
            {
                "text": span["text"],
                "bbox": list(span["bbox"]),
                "bbox_source": "rapidocr",
                "confidence": span.get("confidence"),
            }
            for span in spans
        ],
        quality={"unit": UNIT_IMAGE_PIXELS},
    )


def read_docx_page(docx_path: str) -> PageMaterial:
    """DOCX：单页 ``text_layer``，**没有横向几何** ⇒ bbox 与页尺寸全 NULL（不伪造）。"""

    from docx import Document as DocxDocument

    doc = DocxDocument(docx_path)
    lines = [
        {"text": paragraph.text, "bbox": None, "bbox_source": None}
        for paragraph in doc.paragraphs
        if paragraph.text.strip()
    ]
    return PageMaterial(
        page_no=1,
        render_kind="text_layer",
        coord_space="absolute",
        unit=UNIT_NONE,
        width=None,
        height=None,
        lines=lines,
        quality={"unit": UNIT_NONE},
    )


def _build_layout(pages: list[list[dict]]) -> dict:
    """把逐页文本行坐标包装为统一的 OCR layout 结构（旧链路契约，version=1）。"""
    return {
        "version": 1,
        "pages": [
            {"page": index + 1, "lines": lines}
            for index, lines in enumerate(pages)
            if lines
        ],
    }


def _has_extracted_fields(fields: dict | None) -> bool:
    """判断是否包含除内部推断类型以外的真实字段值。"""
    if not fields:
        return False
    return any(
        key != "__inferred_doc_type__" and value not in (None, "")
        for key, value in fields.items()
    )


def _ensure_fields(
    result: dict,
    doc_type: str,
    field_template: list[str],
    db=None,
    extra_instructions: str | None = None,
    tenant_id: uuid.UUID | None = None,
    *,
    allow_windowing: bool = False,
) -> dict:
    """多模态返回文字但漏掉字段时，用已识别文本再走一次字段提取。"""
    if not result.get("success") or _has_extracted_fields(result.get("fields")):
        return result
    text = str(result.get("text") or "").strip()
    if not text:
        return result

    fallback = _llm_extract_fields_from_text(
        text,
        doc_type,
        field_template,
        db=db,
        extra_instructions=extra_instructions,
        tenant_id=tenant_id,
        allow_windowing=allow_windowing,
    )
    if _has_extracted_fields(fallback.get("fields")):
        result["fields"] = fallback.get("fields") or {}
        if result.get("has_stamp") is None:
            result["has_stamp"] = fallback.get("has_stamp")
        if not result.get("confidence"):
            result["confidence"] = fallback.get("confidence", 0.0)
        if fallback.get("truncated"):
            result["truncated"] = True
            result["windows"] = fallback.get("windows")
        logger.info("多模态 OCR 未返回字段，已从识别文本补提字段: %s", doc_type)
    return result


def iter_prompt_windows(
    text: str,
    limit: int = PROMPT_WINDOW_LIMIT,
    overlap: int = PROMPT_WINDOW_OVERLAP,
) -> Iterator[tuple[int, int, str]]:
    """把长文本切成**有重叠**的窗口，逐窗抽取（``(start, end, chunk)``）。

    短文本（``len <= limit``）恰好一个窗口 ⇒ 与重构前**逐字节同一条提示词**。
    """

    if limit <= 0:
        raise ValueError("limit 必须为正")
    if overlap < 0 or overlap >= limit:
        raise ValueError("overlap 必须满足 0 <= overlap < limit")
    payload = text or ""
    if len(payload) <= limit:
        yield 0, len(payload), payload
        return
    start = 0
    while start < len(payload):
        end = min(start + limit, len(payload))
        yield start, end, payload[start:end]
        if end >= len(payload):
            break
        start = end - overlap


def _merge_window_fields(target: dict, incoming: dict) -> None:
    """窗口合并：先见到的非空值优先，空值绝不覆盖已有值。"""

    for key, value in (incoming or {}).items():
        if value is None or (isinstance(value, str) and not value.strip()):
            if key not in target:
                target[key] = value
            continue
        if key not in target or target.get(key) in (None, ""):
            target[key] = value


def _llm_extract_fields_from_text(
    text: str,
    doc_type: str,
    field_template: list[str],
    db=None,
    extra_instructions: str | None = None,
    tenant_id: uuid.UUID | None = None,
    *,
    allow_windowing: bool = False,
) -> dict:
    """对文本型 PDF/DOCX，调用 LLM 提取结构化字段。

    有 field_template 时按模板提取；
    无 field_template 时让模型推断文档类型 + 自由提取结构化字段。

    ``allow_windowing``（Q7⑤ 门控）：**只有 live / shadow 档**才切成有重叠的多窗口；
    ``off`` 档与重构前**逐字节一致**（单次调用 + ``text[:4000]``，调用次数也相同）。

    返回 {fields: {...}, has_stamp: bool|null, confidence: float, truncated: bool, windows: int}
    """
    if not text.strip():
        return {
            "fields": {},
            "has_stamp": None,
            "confidence": 0.0,
            "truncated": False,
            "windows": 0,
        }

    llm = get_llm_client()

    if not field_template:
        # 自由提取模式：无预定义字段模板
        system_prompt = get_prompt(db, tenant_id, "ocr.text.system_free")
        user_template = get_prompt(db, tenant_id, "ocr.text.user_free")
        render = lambda chunk: user_template.format(text=chunk)  # noqa: E731
    else:
        system_prompt = get_prompt(db, tenant_id, "ocr.text.system_template")
        user_template = get_prompt(db, tenant_id, "ocr.text.user_template")
        render = lambda chunk: user_template.format(  # noqa: E731
            doc_type=doc_type,
            field_list=", ".join(field_template),
            text=chunk,
        )

    merged: dict = {}
    has_stamp: Optional[bool] = None
    confidences: list[float] = []
    failed_windows: list[int] = []
    windows = 0
    inferred_doc_type: str | None = None
    if allow_windowing:
        chunks = list(iter_prompt_windows(text))
    else:
        # off 档旧行为：单窗口、``text[:4000]`` 静默截断（与重构前逐字节/同调用次数）
        chunks = [(0, min(len(text), PROMPT_WINDOW_LIMIT), text[:PROMPT_WINDOW_LIMIT])]
    for index, (_start, _end, chunk) in enumerate(chunks):
        windows += 1
        user_prompt = render(chunk)
        if extra_instructions and str(extra_instructions).strip():
            user_prompt = f"{user_prompt}\n{str(extra_instructions).strip()}"
        try:
            resp = llm.chat_json(
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=0.1,
                max_tokens=4096,
                disable_thinking=True,
            )
        except LLMError as e:
            logger.warning("LLM 字段提取失败 [%s] 窗口 %d: %s", doc_type, index, e)
            failed_windows.append(index)
            continue
        _merge_window_fields(merged, resp.get("fields", {}) or {})
        inferred_doc_type = inferred_doc_type or (resp.get("inferred_doc_type") or None)
        if resp.get("has_stamp") is True:
            has_stamp = True
        elif resp.get("has_stamp") is False and has_stamp is not True:
            has_stamp = False
        try:
            confidences.append(float(resp.get("confidence", 0.0)))
        except (TypeError, ValueError):  # pragma: no cover - 模型返回脏值
            pass
    if inferred_doc_type:
        merged["__inferred_doc_type__"] = inferred_doc_type
    return {
        "fields": merged,
        "has_stamp": has_stamp,
        "confidence": max(confidences) if confidences else 0.0,
        # 有窗口失败 ⇒ 抽取不完整：**不静默截断**，如实标记（页/文档落到 partial）
        "truncated": bool(failed_windows),
        "failed_windows": failed_windows,
        "windows": windows,
    }


# ============ 入口 ============


def _scoped(page_scope: list[int] | None) -> set[int] | None:
    """``None`` = 整篇；显式列表（含空表）= 只处理这些页（空表 ⇒ 一页都不处理）。"""

    return None if page_scope is None else {int(no) for no in page_scope}


def _emit_material(
    material: PageMaterial,
    on_page: Callable[[PageMaterial], None] | None,
) -> None:
    """逐页回调（页级 checkpoint 的落点）；未提供回调时什么都不做。"""

    if on_page is not None:
        try:
            on_page(material)
        except Exception as exc:
            logger.error("页素材回调失败（页 %s）", material.page_no, exc_info=True)
            raise PageCheckpointError(
                f"页 {material.page_no} checkpoint 落库失败: {exc}"
            ) from exc


def process_document(
    doc: Document,
    key_fields: list[str] | None = None,
    db=None,
    extra_instructions: str | None = None,
    tenant_id: uuid.UUID | None = None,
    *,
    collect_materials: bool = False,
    page_scope: list[int] | None = None,
    on_page: Callable[[PageMaterial], None] | None = None,
    legacy_layout: bool = True,
    windowed_text: bool = False,
) -> dict:
    """处理单个文档：根据类型选择 OCR 或文本提取。

    ``collect_materials=True`` 时额外返回 ``page_materials``（逐页素材：页材质 + 行坐标 +
    本页字段），``page_scope`` 限定只处理哪些页（断点续跑：只重跑未完成页），
    ``on_page`` 每处理完一页回调一次。三个参数默认关闭 ⇒ ``off`` 档旧链路逐字节不变。

    Returns:
        {
            "success": bool,
            "text": str,
            "has_stamp": bool | None,
            "fields": dict,
            "confidence": float,
            "error": str (仅失败时),
            "page_materials": list[dict] (仅 collect_materials=True)
        }
    """
    path = Path(doc.file_path)
    if not path.exists():
        return {"success": False, "error": f"文件不存在: {doc.file_path}"}

    field_template = key_fields if key_fields is not None else FIELD_TEMPLATES.get(doc.doc_type, [])
    wants_pages = bool(collect_materials or on_page is not None)

    try:
        if doc.file_type == "pdf":
            if _is_scanned_pdf(str(path)):
                # 扫描型 PDF：逐页 OCR
                return _ocr_scanned_pdf(
                    str(path), doc.doc_type, field_template, db=db,
                    extra_instructions=extra_instructions,
                    tenant_id=tenant_id,
                    collect_materials=collect_materials,
                    page_scope=page_scope,
                    on_page=on_page,
                    windowed_text=windowed_text,
                )
            else:
                # 文本型 PDF：直接提取 + LLM 字段提取（行坐标走原生文本层）
                text = _extract_text_pdf(str(path))
                ext = _llm_extract_fields_from_text(
                    text, doc.doc_type, field_template, db=db,
                    extra_instructions=extra_instructions,
                    tenant_id=tenant_id,
                    allow_windowing=windowed_text,
                )
                result = {
                    "success": True,
                    "text": text,
                    "has_stamp": ext["has_stamp"],
                    "fields": ext["fields"],
                    "confidence": ext["confidence"],
                }
                if ext.get("truncated"):
                    # 只在**真的发生**窗口失败时加键：短文本的结果字典与重构前逐字节一致
                    result["truncated"] = True
                    result["windows"] = ext.get("windows")
                if wants_pages:
                    scope = _scoped(page_scope)
                    materials = read_native_pages(str(path), page_scope=page_scope)
                    page_text = dict(_extract_text_pdf_pages(str(path)))
                    for material in materials:
                        material.text = page_text.get(material.page_no, "") or ""
                        _emit_material(material, on_page)
                    selected = [
                        material
                        for material in materials
                        if scope is None or material.page_no in scope
                    ]
                    result["page_materials"] = [
                        _page_material_payload(material) for material in selected
                    ]
                    joined, ranges = join_page_texts(
                        [(material.page_no, material.text) for material in selected]
                    )
                    if joined:
                        result["text_page_ranges"] = ranges
                return result
        elif doc.file_type in ("png", "jpg"):
            result = _ensure_fields(
                _ocr_image(
                    str(path), doc.doc_type, field_template, db=db,
                    extra_instructions=extra_instructions,
                    tenant_id=tenant_id,
                    build_layout=legacy_layout,
                ),
                doc.doc_type,
                field_template,
                db=db,
                extra_instructions=extra_instructions,
                tenant_id=tenant_id,
                allow_windowing=windowed_text,
            )
            if wants_pages:
                material = read_image_page(str(path))
                material.text = str(result.get("text") or "")
                material.fields = dict(result.get("fields") or {})
                material.has_stamp = result.get("has_stamp")
                material.confidence = result.get("confidence")
                material.low_confidence_fields = list(
                    result.get("low_confidence_fields") or []
                )
                _emit_material(material, on_page)
                result["page_materials"] = [_page_material_payload(material)]
                result["text_page_ranges"] = [{"page": 1, "start": 0, "end": len(material.text)}]
            return result
        elif doc.file_type == "docx":
            text = _extract_docx(str(path))
            ext = _llm_extract_fields_from_text(
                text, doc.doc_type, field_template, db=db,
                extra_instructions=extra_instructions,
                tenant_id=tenant_id,
                allow_windowing=windowed_text,
            )
            result = {
                "success": True,
                "text": text,
                "has_stamp": ext["has_stamp"],
                "fields": ext["fields"],
                "confidence": ext["confidence"],
            }
            if ext.get("truncated"):
                result["truncated"] = True
                result["windows"] = ext.get("windows")
            if wants_pages:
                material = read_docx_page(str(path))
                material.text = text
                material.fields = dict(ext.get("fields") or {})
                material.has_stamp = ext.get("has_stamp")
                material.confidence = ext.get("confidence")
                _emit_material(material, on_page)
                result["page_materials"] = [_page_material_payload(material)]
                result["text_page_ranges"] = [{"page": 1, "start": 0, "end": len(text)}]
            return result
        else:
            return {"success": False, "error": f"不支持的文件类型: {doc.file_type}"}
    except PageCheckpointError:
        raise  # 页 checkpoint 失败必须让调用方看见（shadow 档据此记 shadow failure）
    except Exception as e:
        logger.error("处理文档 %s 失败: %s", doc.file_name, e, exc_info=True)
        return {"success": False, "error": f"处理失败: {e}"}


def _ocr_image(
    image_path: str,
    doc_type: str,
    field_template: list[str],
    db=None,
    extra_instructions: str | None = None,
    tenant_id: uuid.UUID | None = None,
    *,
    build_layout: bool = True,
) -> dict:
    """对单张图片调用 DeepSeek 多模态模型 OCR。"""
    ocr = get_ocr_client()
    result = ocr.recognize(
        image_path,
        doc_type_hint=doc_type,
        field_template=field_template,
        system_prompt=get_prompt(db, tenant_id, "ocr.image.system"),
        fields_hint=get_prompt(db, tenant_id, "ocr.image.fields_hint"),
        infer_hint=get_prompt(db, tenant_id, "ocr.image.infer_hint"),
        infer_hint_free=get_prompt(db, tenant_id, "ocr.image.infer_hint_free"),
        extra_instructions=extra_instructions,
    )
    if result.get("success") and build_layout:
        result["layout"] = _build_layout([extract_layout_lines(image_path)])
    return result


def _page_material_payload(material: PageMaterial) -> dict:
    """``PageMaterial`` → 纯 dict（``page_materials`` 的传输形态）。"""

    return dict(material.__dict__)


def _line_spans_px(image_path: str) -> list[dict]:
    """RapidOCR 行（绝对像素，含来源与置信度）。"""

    return [
        {
            "text": span.get("text") or "",
            "bbox": list(span.get("bbox") or []),
            "bbox_source": "rapidocr",
            "confidence": span.get("confidence"),
        }
        for span in extract_layout_spans(image_path)
    ]


def _ocr_scanned_pdf(
    pdf_path: str,
    doc_type: str,
    field_template: list[str],
    db=None,
    extra_instructions: str | None = None,
    tenant_id: uuid.UUID | None = None,
    *,
    collect_materials: bool = False,
    page_scope: list[int] | None = None,
    on_page: Callable[[PageMaterial], None] | None = None,
    windowed_text: bool = False,
) -> dict:
    """扫描型 PDF：逐页转图片 OCR，合并结果。

    ``collect_materials=True``：逐页素材（含渲染图字节，供证据层落盘），span 存 **PDF 点**；
    否则沿用旧链路（一次性渲染 + 归一化 layout，逐字节不变）。
    """
    import tempfile

    ocr = get_ocr_client()
    scope = _scoped(page_scope)
    if collect_materials:
        page_iter: Iterator[tuple[int, bytes, PageMaterial]] = (
            (material.page_no, material.image_bytes or b"", material)
            for material in iter_render_pages(pdf_path, page_scope=page_scope)
        )
    else:
        page_iter = (
            (index + 1, payload, None)
            for index, payload in enumerate(_pdf_pages_to_images(pdf_path))
        )

    all_text: list[str] = []
    page_text_pairs: list[tuple[int, str]] = []
    page_layouts: list[list[dict]] = []
    merged_fields: dict = {}
    has_stamp_any: Optional[bool] = None
    confidences: list[float] = []
    success_pages = 0
    processed_pages = 0
    materials: list[PageMaterial] = []
    wants_pages = bool(collect_materials or on_page is not None)

    with tempfile.TemporaryDirectory() as tmp:
        for page_no, page_bytes, spec in page_iter:
            if scope is not None and page_no not in scope:
                continue
            processed_pages += 1
            tmp_img = Path(tmp) / f"page_{page_no - 1}.png"
            tmp_img.write_bytes(page_bytes)
            r = ocr.recognize(
                str(tmp_img),
                doc_type_hint=doc_type,
                field_template=field_template,
                system_prompt=get_prompt(db, tenant_id, "ocr.image.system"),
                fields_hint=get_prompt(db, tenant_id, "ocr.image.fields_hint"),
                infer_hint=get_prompt(db, tenant_id, "ocr.image.infer_hint"),
                infer_hint_free=get_prompt(db, tenant_id, "ocr.image.infer_hint_free"),
                extra_instructions=extra_instructions,
            )
            if r.get("success"):
                success_pages += 1
                all_text.append(r.get("text", ""))
                page_text_pairs.append((page_no, str(r.get("text") or "")))
                if spec is None:
                    page_layouts.append(extract_layout_lines(str(tmp_img)))
                else:
                    spans_px = _line_spans_px(str(tmp_img))
                    pixel = (spec.quality or {}).get("pixel_width"), (spec.quality or {}).get(
                        "pixel_height"
                    )
                    if all(pixel):
                        page_layouts.append(
                            spans_to_normalized_lines(spans_px, float(pixel[0]), float(pixel[1]))
                        )
                    dpi = float((spec.quality or {}).get("dpi") or PDF_RENDER_DPI)
                    spec.lines = (
                        scale_spans(spans_px, 72.0 / dpi)
                        if spec.unit == UNIT_PDF_POINTS
                        else spans_px
                    )
                    for line, span in zip(spec.lines, spans_px):
                        line["bbox_source"] = span.get("bbox_source")
                        line["confidence"] = span.get("confidence")
                    spec.status = "done"
                    spec.error = None
                # 多页合并：跳过空值，避免某页未识别出的 null 覆盖其他页已提取的值
                for k, v in (r.get("fields", {}) or {}).items():
                    if v is None or v == "":
                        continue
                    merged_fields[k] = v
                if r.get("has_stamp") is True:
                    has_stamp_any = True
                elif r.get("has_stamp") is False and has_stamp_any is not True:
                    has_stamp_any = False
                confidences.append(float(r.get("confidence", 0.0)))
            elif spec is not None:
                spec.status = "failed"
                spec.error = str(r.get("error") or "OCR 失败")
            if spec is not None:
                spec.text = str(r.get("text") or "")
                spec.fields = dict(r.get("fields") or {})
                spec.has_stamp = r.get("has_stamp")
                spec.confidence = r.get("confidence")
                spec.low_confidence_fields = list(r.get("low_confidence_fields") or [])
                materials.append(spec)
            if wants_pages and spec is not None:
                _emit_material(spec, on_page)

    if success_pages == 0:
        payload: dict = {"success": False, "error": "扫描 PDF 所有页面 OCR 均失败"}
        if collect_materials:
            payload["page_materials"] = [_page_material_payload(item) for item in materials]
        return payload
    if processed_pages == 0:
        payload = {
            "success": True,
            "text": "",
            "has_stamp": None,
            "fields": {},
            "confidence": 0.0,
            "layout": _build_layout([]),
            "text_page_ranges": [],
        }
        if collect_materials:
            payload["page_materials"] = []
        return payload

    avg_conf = sum(confidences) / len(confidences) if confidences else 0.0
    before = dict(merged_fields)
    # ``_join`` 与 ``"\n".join(all_text)`` 同源同序 ⇒ 全文逐字节相同，且拿到页→字符区间
    joined_text, text_ranges = join_page_texts(page_text_pairs)
    result = _ensure_fields({
        "success": True,
        "text": joined_text,
        "has_stamp": has_stamp_any,
        "fields": merged_fields,
        "confidence": avg_conf,
        "layout": _build_layout(page_layouts),
    }, doc_type, field_template, db=db, extra_instructions=extra_instructions,
        tenant_id=tenant_id, allow_windowing=windowed_text)
    if wants_pages:
        # 只有证据链路才带页→字符区间（off 档结果字典与重构前逐字节一致）
        result["text_page_ranges"] = text_ranges
    if collect_materials:
        if dict(result.get("fields") or {}) != before:
            # ``_ensure_fields`` 补提的是**文档级**字段（不是某一页看到的）⇒
            # 逐页字段清空、整包走 page_no=None 的候选，绝不把文档级值塞给某一页。
            for material in materials:
                material.fields = {}
            result["document_fields"] = dict(result.get("fields") or {})
        result["page_materials"] = [_page_material_payload(item) for item in materials]
    return result
