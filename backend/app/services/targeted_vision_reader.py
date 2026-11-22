# -*- coding: utf-8 -*-
"""Task E5.2：⑤ 高分辨率区域重读的**几何与多模态通道**（领域中立，零业务词表）。

本模块只做三件事，全部可单测：

1. **区域几何**：外扩 margin、纵向间隙合并、面积与条数上限收敛（收敛必须记账，由调用方
   落 ``regions_truncated``）、把 VLM 的 ``bbox_hint``（裁剪图像素）映射回**页坐标**。
   本模块**不认识单位词表**：页单位 → 像素的换算因子（``pdf_points`` 时 ``dpi/72``、
   ``image_pixels`` 时 1.0）由调用方以 ``scale`` 传入——几何是几何，词表是词表。
2. **裁剪**：页图优先（``evidence_ingest_service.resolve_evidence_image_ref`` → PIL crop）；
   没有页图才回落到 :func:`render_page_region`（pymupdf ``get_pixmap(matrix, clip=Rect)``，
   本仓库**唯一**带 clip 的渲染入口；``ocr_service.iter_render_pages`` 无 clip，
   不得为"顺手"去改它）。
3. **VLM 调用**：:func:`read_region` 是**唯一**的多模态读点，返回**逐字转写**与 ``bbox_hint``。
   provider 错误**记码不抛**；"找到了却不给逐字文本"按无效输出处理（**绝不编造值**）。

**本模块不写任何证据行**：不碰 session / 不建 run / 不落 span。写路径在
``evidence_retriever``（新 span 的 ``bbox_source='vlm_estimate'``；没有 hint ⇒ bbox 全 NULL）。
"""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Mapping, Sequence

from ..prompt_templates import get_prompt_default
from . import evidence_ingest_service as ingest

logger = logging.getLogger(__name__)

# ============================================================================
# 结构常量（不是阈值；零业务词表）
# ============================================================================

#: 定向重读的渲染 dpi（"高分辨率"的那个高；``iter_render_pages`` 默认 200 看不清小字）。
REGION_DPI: Final[int] = 300

#: 区域重读的两个提示词键（``COMPILER_PROMPT_KEYS`` 不动：那是编译器自己的 12 键）。
REGION_PROMPT_KEYS: Final[tuple[str, str]] = (
    "evidence_retriever.region.system",
    "evidence_retriever.region.user",
)
REGION_SYSTEM_KEY: Final[str] = REGION_PROMPT_KEYS[0]
REGION_USER_KEY: Final[str] = REGION_PROMPT_KEYS[1]

#: VLM 出参的**闭键**（多一个键整段不可用 ⇒ 不落任何证据）。
REGION_RESPONSE_KEYS: Final[tuple[str, ...]] = ("found", "text", "bbox_hint")

#: VLM 调用失败的**错误码闭集**（记进 run stats / escalation，绝不抛给审查管线）。
REGION_ERROR_CODES: Final[tuple[str, ...]] = (
    "llm_unavailable",
    "llm_invalid_response",
    "image_unavailable",
    "region_render_failed",
)

#: 单次区域读的最大输出 token（区域小，不需要比整页 OCR 更长）。
VLM_MAX_TOKENS: Final[int] = 4096

#: 裁剪一律输出 PNG 的 data URL mime。
MIME_PNG: Final[str] = "image/png"


# ============================================================================
# 纯几何
# ============================================================================


@dataclass(frozen=True)
class Box:
    """一个矩形（left, top, right, bottom），单位与来源一致。"""

    left: float
    top: float
    right: float
    bottom: float

    @property
    def width(self) -> float:
        return max(0.0, self.right - self.left)

    @property
    def height(self) -> float:
        return max(0.0, self.bottom - self.top)

    @property
    def area(self) -> float:
        return self.width * self.height

    @property
    def empty(self) -> bool:
        return self.width <= 0 or self.height <= 0

    def as_list(self) -> list[float]:
        return [self.left, self.top, self.right, self.bottom]


def _is_finite(number: float) -> bool:
    return number == number and number not in (float("inf"), float("-inf"))


def box_of(value: Any) -> Box | None:
    """``[l, t, r, b]`` → :class:`Box`；形状不对 / 非有限数 / 空框 ⇒ ``None``。"""

    if isinstance(value, (list, tuple)) and len(value) == 4:
        try:
            numbers = [float(item) for item in value]
        except (TypeError, ValueError):
            return None
        if any(not _is_finite(number) for number in numbers):
            return None
        box = Box(*numbers)
        return None if box.empty else box
    return None


def expand_box(
    box: Box,
    *,
    margin_ratio: float,
    page_width: float | None = None,
    page_height: float | None = None,
) -> Box:
    """按**自身尺寸比例**外扩并夹回页内（页尺寸未知 ⇒ 只外扩不夹取，绝不猜边界）。"""

    margin_x = box.width * float(margin_ratio)
    margin_y = box.height * float(margin_ratio)
    left = max(0.0, box.left - margin_x)
    top = max(0.0, box.top - margin_y)
    right = box.right + margin_x
    bottom = box.bottom + margin_y
    if page_width is not None:
        right = min(float(page_width), right)
    if page_height is not None:
        bottom = min(float(page_height), bottom)
    return Box(left, top, right, bottom)


def scale_box(box: Box, scale: float) -> Box:
    """按比例缩放（页单位 → 页图像素用）。"""

    return Box(box.left * scale, box.top * scale, box.right * scale, box.bottom * scale)


def unscale_box(box: Box, scale: float) -> Box:
    """:func:`scale_box` 的逆（``scale<=0`` ⇒ 原样返回，调用方已按 unknown_unit 记账）。"""

    if scale <= 0:
        return box
    return Box(box.left / scale, box.top / scale, box.right / scale, box.bottom / scale)


def clamp_box(
    box: Box, *, width: float | None = None, height: float | None = None
) -> Box:
    """夹回 ``[0, width] × [0, height]``（缺省不夹该轴）。"""

    left = max(0.0, box.left)
    top = max(0.0, box.top)
    right = box.right if width is None else min(float(width), box.right)
    bottom = box.bottom if height is None else min(float(height), box.bottom)
    return Box(left, top, right, bottom)


def merge_boxes_by_gap(boxes: Sequence[Box], *, gap: float) -> tuple[list[Box], int]:
    """按 y 排序后合并"纵向间隙 ≤ ``gap``"的相邻区域，返回 ``(区域, 合并次数)``。

    只做"同一栏内的行合并"这一件事：排序键 ``(top, left)``，间隙 = 前块 ``bottom`` 到
    后块 ``top``；重叠（间隙为负）也算 0 距离 ⇒ 必合并。
    """

    ordered = sorted(
        (box for box in boxes if not box.empty), key=lambda item: (item.top, item.left)
    )
    merged: list[Box] = []
    merges = 0
    for box in ordered:
        if merged and (box.top - merged[-1].bottom) <= gap:
            previous = merged.pop()
            merged.append(
                Box(
                    min(previous.left, box.left),
                    min(previous.top, box.top),
                    max(previous.right, box.right),
                    max(previous.bottom, box.bottom),
                )
            )
            merges += 1
        else:
            merged.append(box)
    return merged, merges


def union_box(boxes: Sequence[Box]) -> Box | None:
    values = [box for box in boxes if not box.empty]
    if not values:
        return None
    return Box(
        min(box.left for box in values),
        min(box.top for box in values),
        max(box.right for box in values),
        max(box.bottom for box in values),
    )


@dataclass(frozen=True)
class RegionPlan:
    """一页上的最终区域计划（**已记收敛**，绝不静默丢东西）。"""

    page_no: int
    regions: tuple[Box, ...]
    anchors: tuple[Box, ...] = ()
    truncated: int = 0
    merges: int = 0
    area_ratio: float = 0.0
    notes: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "page": int(self.page_no),
            "regions": [box.as_list() for box in self.regions],
            "truncated": int(self.truncated),
            "merges": int(self.merges),
            "area_ratio": round(float(self.area_ratio), 6),
            "notes": list(self.notes),
        }


def converge_regions(
    page_no: int,
    boxes: Sequence[Box],
    *,
    anchors: Sequence[Box] = (),
    page_area: float | None = None,
    max_regions: int,
    max_area_ratio: float,
) -> RegionPlan:
    """条数/面积超限 ⇒ **收敛到含锚点的最小区域**，丢弃量记进 ``truncated`` 与 ``notes``。"""

    notes: list[str] = []
    candidates = [box for box in boxes if not box.empty]
    anchor_list = [box for box in anchors if not box.empty]
    truncated_total = 0
    if len(candidates) > max_regions:

        def rank(item: Box) -> tuple[int, float, float]:
            hit = any(
                item.left <= anchor.right
                and anchor.left <= item.right
                and item.top <= anchor.bottom
                and anchor.top <= item.bottom
                for anchor in anchor_list
            )
            return (0 if hit else 1, -item.area, item.top)

        candidates.sort(key=rank)
        truncated_total += len(candidates) - max_regions
        candidates = candidates[:max_regions]
        notes.append("regions_truncated")
    if page_area and page_area > 0 and candidates:
        union = union_box(candidates)
        if union is not None and union.area > max_area_ratio * float(page_area):
            # 收敛到"含锚点的最小区域"：锚点框并集（没有锚点 ⇒ 无从收敛，如实留原框）
            minimal = union_box(anchor_list) if anchor_list else union
            if minimal is not None and minimal.area < union.area:
                candidates = [minimal]
                truncated_total += 1
                notes.append("area_converged")
    plan_area = sum(box.area for box in candidates)
    total_area = float(page_area) if page_area else 0.0
    return RegionPlan(
        page_no=int(page_no),
        regions=tuple(candidates),
        anchors=tuple(anchor_list),
        truncated=truncated_total,
        merges=0,
        area_ratio=(plan_area / total_area) if total_area > 0 else 0.0,
        notes=tuple(notes),
    )


# ============================================================================
# 裁剪（页图优先 → PDF clip 兜底）
# ============================================================================


@dataclass(frozen=True)
class RenderedRegion:
    """一次区域裁剪的结果（几何事实完整；不写库）。"""

    page_no: int
    image_bytes: bytes
    pixel_width: int
    pixel_height: int
    #: 裁剪框在**页坐标**里的位置（``bbox_hint`` 回写的基准）
    clip: Box
    #: 页单位 → 像素的换算因子（``pdf_points`` ⇒ ``dpi/72``；``image_pixels`` ⇒ 1.0）
    scale: float = 1.0
    dpi: int = REGION_DPI
    page_width: float | None = None
    page_height: float | None = None
    coord_space: str = "absolute"
    #: ``page_image``（页图裁剪） / ``pdf_clip``（PDF 按 dpi+clip 渲染）
    source: str = ""

    @property
    def pixel_area(self) -> int:
        return int(self.pixel_width) * int(self.pixel_height)


def page_image_path(page: Any) -> Path | None:
    """页行 → 页图绝对路径；没有 ``image_ref`` / 解析失败 / 文件不在 ⇒ ``None``（不猜）。"""

    ref = getattr(page, "image_ref", None)
    if not ref:
        return None
    try:
        path = ingest.resolve_evidence_image_ref(ref)
    except Exception:  # noqa: BLE001 - 非法引用不阻断重读（回落 PDF 渲染 / geometry_unavailable）
        logger.warning("页图引用不可解析: %r", ref)
        return None
    return path if path.exists() else None


def crop_page_image(
    path: str | Path,
    box: Box,
    *,
    scale: float = 1.0,
    page_width: float | None = None,
    page_height: float | None = None,
) -> tuple[bytes, int, int, Box] | None:
    """按页坐标框裁剪页图（PIL）；返回 ``(png, 像素宽, 像素高, 实际裁剪框)``。

    框先按 ``scale`` 换成像素再夹回图内；越界/不可读 ⇒ ``None``。
    """

    try:
        from PIL import Image  # noqa: PLC0415 - 只在真裁剪时导入
    except Exception:  # pragma: no cover - Pillow 缺失（部署环境必有）
        return None
    try:
        pixel_box = scale_box(box, scale)
        with Image.open(str(path)) as image:
            width, height = image.size
            clamped = clamp_box(pixel_box, width=width, height=height)
            if clamped.empty:
                return None
            crop = image.crop(
                (int(clamped.left), int(clamped.top), int(clamped.right), int(clamped.bottom))
            )
            if crop.width <= 0 or crop.height <= 0:
                return None
            import io  # noqa: PLC0415

            buffer = io.BytesIO()
            crop.save(buffer, format="PNG")
            del page_width, page_height  # 夹取按真实图尺寸（页尺寸字段可能缺）
            return (
                buffer.getvalue(),
                int(crop.width),
                int(crop.height),
                unscale_box(clamped, scale),
            )
    except Exception as exc:  # noqa: BLE001 - 读图失败只记日志（调用方转 geometry_unavailable）
        logger.warning("页图裁剪失败 %s: %s", path, exc)
        return None


def render_page_region(
    pdf_path: str | Path,
    page_no: int,
    bbox: Any,
    *,
    dpi: int = REGION_DPI,
) -> RenderedRegion | None:
    """PDF 按 ``dpi`` + ``clip`` 渲染**指定区域**（``bbox`` 是**页坐标**，即 PDF 点）。

    ``bbox`` 接受 ``[l, t, r, b]`` 或 :class:`Box`（调用方常持有 ``Box`` ⇒ 不做二次转换，
    照 :func:`map_hint_to_page` 的同一写法）。页不存在 / 框为空 / 渲染失败 ⇒ ``None``
    （调用方记 ``geometry_unavailable``）。
    """

    box = bbox if isinstance(bbox, Box) else box_of(bbox)
    if box is None:
        return None
    try:
        import fitz  # noqa: PLC0415 - 延迟导入：纯函数用例不需要 pymupdf
    except Exception:  # pragma: no cover - pymupdf 缺失（部署环境必有）
        return None
    document = fitz.open(str(pdf_path))
    try:
        if int(page_no) < 1 or int(page_no) > int(document.page_count):
            return None
        page = document[int(page_no) - 1]
        page_rect = page.rect
        rect = fitz.Rect(*box.as_list()) & page_rect
        if rect.is_empty or rect.width <= 0 or rect.height <= 0:
            return None
        matrix = fitz.Matrix(float(dpi) / 72.0, float(dpi) / 72.0)
        pixmap = page.get_pixmap(matrix=matrix, clip=rect)
        if pixmap.width <= 0 or pixmap.height <= 0:
            return None
        return RenderedRegion(
            page_no=int(page_no),
            image_bytes=pixmap.tobytes("png"),
            pixel_width=int(pixmap.width),
            pixel_height=int(pixmap.height),
            clip=Box(float(rect.x0), float(rect.y0), float(rect.x1), float(rect.y1)),
            scale=float(dpi) / 72.0,
            dpi=int(dpi),
            page_width=float(page_rect.width),
            page_height=float(page_rect.height),
            source="pdf_clip",
        )
    except Exception as exc:  # noqa: BLE001 - 渲染失败不抛（定向重读是加性能力）
        logger.warning("PDF 区域渲染失败 %s p%s: %s", pdf_path, page_no, exc)
        return None
    finally:
        document.close()


def map_hint_to_page(hint: Any, region: RenderedRegion) -> Box | None:
    """VLM 的 ``bbox_hint``（**裁剪图像素**）→ **页坐标**。

    越界 / 形状不对 ⇒ ``None`` ⇒ 写 span 时 bbox **全 NULL**（``bbox_source`` 也 NULL）：
    绝不把模型的估计当成实测坐标去伪造成"定位到了"。
    """

    box = hint if isinstance(hint, Box) else box_of(hint)
    if box is None or region.pixel_width <= 0 or region.pixel_height <= 0:
        return None
    left = max(0.0, min(float(region.pixel_width), box.left))
    top = max(0.0, min(float(region.pixel_height), box.top))
    right = max(0.0, min(float(region.pixel_width), box.right))
    bottom = max(0.0, min(float(region.pixel_height), box.bottom))
    if right - left <= 0 or bottom - top <= 0:
        return None
    scale_x = region.clip.width / float(region.pixel_width)
    scale_y = region.clip.height / float(region.pixel_height)
    return Box(
        region.clip.left + left * scale_x,
        region.clip.top + top * scale_y,
        region.clip.left + right * scale_x,
        region.clip.top + bottom * scale_y,
    )


# ============================================================================
# VLM 读点（唯一；记码不抛）
# ============================================================================


@dataclass
class RegionReadResult:
    """一次区域 VLM 读的结果（证据文本 + 成本事实 + 错误码）。"""

    found: bool = False
    text: str = ""
    bbox_hint: Box | None = None
    error_code: str | None = None
    prompt_chars: int = 0
    response_chars: int = 0
    vlm_calls: int = 0
    images: int = 0
    image_pixels: int = 0
    notes: list[str] = field(default_factory=list)

    def as_stats(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "found": bool(self.found),
            "vlm_calls": int(self.vlm_calls),
            "images": int(self.images),
            "image_pixels": int(self.image_pixels),
            "prompt_chars": int(self.prompt_chars),
            "response_chars": int(self.response_chars),
        }
        if self.error_code:
            payload["error_code"] = self.error_code
        if self.notes:
            payload["notes"] = list(self.notes)
        return payload


def _prompts_of(prompts: Mapping[str, str] | None) -> dict[str, str]:
    values = {key: get_prompt_default(key) for key in REGION_PROMPT_KEYS}
    for key, value in (prompts or {}).items():
        if key in values and isinstance(value, str) and value.strip():
            values[key] = value
    return values


class _SafeFormat(dict):
    """缺占位符渲染为空串（租户模板可能少写/多写占位符，但不得因此中断重读）。"""

    def __missing__(self, key: str) -> str:
        return ""


def _render(template: str, values: Mapping[str, Any]) -> str:
    try:
        return template.format_map(_SafeFormat(values))
    except Exception:  # noqa: BLE001 - 模板非法时原样返回
        return template


def read_region(
    llm: Any,
    *,
    need: Any,
    region: RenderedRegion,
    prompts: Mapping[str, str] | None = None,
    max_tokens: int = VLM_MAX_TOKENS,
) -> RegionReadResult:
    """对一个已裁剪区域调用一次 VLM，返回**逐字转写**（不落库、不改写任何既有 span）。

    出参闭键 ``found/text/bbox_hint``：多一个键整段不可用（``llm_invalid_response``）；
    ``found=false`` 是**合法**结论（这一小块没有目标信息），不是错误。
    """

    result = RegionReadResult(images=1, image_pixels=region.pixel_area, vlm_calls=1)
    if llm is None:
        result.error_code = "llm_unavailable"
        return result
    scope = getattr(need, "object_scope", None)
    fields = []
    if isinstance(scope, Mapping):
        fields = [str(name) for name in (scope.get("fields") or [])]
    values = {
        "need_key": str(getattr(need, "need_key", "") or ""),
        "semantic_query": str(getattr(need, "semantic_query", "") or ""),
        "fields": ", ".join(fields),
        "page": int(region.page_no),
    }
    rendered = _prompts_of(prompts)
    messages = [
        {"role": "system", "content": rendered[REGION_SYSTEM_KEY]},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": _render(rendered[REGION_USER_KEY], values)},
                {"type": "image_url", "image_url": {"url": _data_url(region.image_bytes)}},
            ],
        },
    ]
    result.prompt_chars = sum(
        len(str(message.get("content"))) for message in messages if isinstance(message, dict)
    )
    try:
        payload = llm.chat_json(messages=messages, temperature=0.0, max_tokens=max_tokens)
    except Exception as exc:  # noqa: BLE001 - provider 错误只记码（绝不抛给审查管线）
        logger.warning("区域重读 VLM 调用失败 p%s: %s", region.page_no, exc)
        result.error_code = "llm_unavailable"
        return result
    if not isinstance(payload, Mapping):
        result.error_code = "llm_invalid_response"
        return result
    if {str(key) for key in payload} - set(REGION_RESPONSE_KEYS):
        result.error_code = "llm_invalid_response"
        result.notes.append("unexpected_keys")
        return result
    found = payload.get("found")
    if not isinstance(found, bool):
        result.error_code = "llm_invalid_response"
        return result
    result.response_chars = len(str(payload))
    if not found:
        return result
    body = str(payload.get("text") or "").strip()
    if not body:
        # "找到了"却不给逐字文本 ⇒ 无效输出（绝不编造值）
        result.error_code = "llm_invalid_response"
        return result
    result.found = True
    result.text = body
    result.bbox_hint = box_of(payload.get("bbox_hint"))
    return result


def _data_url(image_bytes: bytes, mime: str = MIME_PNG) -> str:
    return f"data:{mime};base64,{base64.b64encode(image_bytes).decode('ascii')}"


__all__ = [
    "MIME_PNG",
    "REGION_DPI",
    "REGION_ERROR_CODES",
    "REGION_PROMPT_KEYS",
    "REGION_RESPONSE_KEYS",
    "REGION_SYSTEM_KEY",
    "REGION_USER_KEY",
    "VLM_MAX_TOKENS",
    "Box",
    "RegionPlan",
    "RegionReadResult",
    "RenderedRegion",
    "box_of",
    "clamp_box",
    "converge_regions",
    "crop_page_image",
    "expand_box",
    "map_hint_to_page",
    "merge_boxes_by_gap",
    "page_image_path",
    "read_region",
    "render_page_region",
    "scale_box",
    "unscale_box",
    "union_box",
]
