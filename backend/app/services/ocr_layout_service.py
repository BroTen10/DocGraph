"""使用 RapidOCR 提取文字行坐标。

多模态模型适合识别语义和字段，但其返回的 bbox 是估计值，页面越往下偏差越明显。
本模块用本地 OCR 引擎返回原生文本框，仅负责坐标定位，字段和语义仍由多模态模型完成。

Task E4.2（Q4/Q5b）：证据层存**绝对**坐标（模型侧一律绝对 + ``coord_space``），
因此本模块把"识别 → 绝对像素行"与"绝对 → 0-1 归一化行"拆成两个纯函数：

- :func:`extract_layout_spans`：绝对像素行（含引擎置信度），证据层的 span 用它；
- :func:`spans_to_normalized_lines`：0-1 比例行，旧链路 ``documents.ocr_layout`` 用它
  （前端只吃比例）；
- :func:`extract_layout_lines`：两者组合，**输出逐字节等于重构前**（off 档冻结参考证明）。

**与重构前的一处有意差异**（审查者差分 1271 例中仅此 2 例不同）：图片能识别出文字但
``Image.open`` 本身失败时，重构前会把异常抛给调用方，本模块的 :func:`image_size` 改为
**吞掉异常返回 ``None``** ⇒ ``extract_layout_lines`` 返回 ``[]``（与"图读不出来 ⇒ 没有坐标"
同口径）。方向是更健壮，但**不是**逐字节等价的严格形态，特此写明。

span 粒度：E4.2 只落行级（``kind='line'``）；词级 / 单元格级登记 E4.3。
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Iterable

from PIL import Image

logger = logging.getLogger(__name__)

#: 行高/行宽小于该比例的行丢弃（噪声框；与重构前同阈值）。
MIN_LINE_RATIO = 0.002


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))

_engine: Any = None
_engine_lock = threading.Lock()


def _get_engine():
    """延迟加载 RapidOCR 单例，避免应用启动时占用额外内存。"""
    global _engine
    if _engine is not None:
        return _engine
    with _engine_lock:
        if _engine is None:
            from rapidocr_onnxruntime import RapidOCR

            _engine = RapidOCR()
            logger.info("RapidOCR 已加载，用于 OCR 坐标定位")
        return _engine


def image_size(image_path: str) -> tuple[int, int] | None:
    """图片像素尺寸；读不了返回 ``None``（调用方按"无坐标"处理，不伪造）。"""

    try:
        with Image.open(image_path) as image:
            width, height = image.size
    except Exception:
        logger.warning("读取图片尺寸失败: %s", image_path, exc_info=True)
        return None
    if width <= 0 or height <= 0:
        return None
    return int(width), int(height)


def extract_layout_spans(image_path: str, min_confidence: float = 0.35) -> list[dict]:
    """从图片提取文字行，坐标是**绝对像素**（E4.2 证据层用）。

    Returns:
        ``[{"text": str, "bbox": [left, top, right, bottom], "confidence": float}]``
    """

    try:
        engine = _get_engine()
        result, _elapse = engine(image_path)
    except Exception:
        logger.exception("RapidOCR 坐标提取失败: %s", image_path)
        return []

    if not result:
        return []

    spans: list[dict] = []
    for item in result:
        if not isinstance(item, (list, tuple)) or len(item) < 3:
            continue
        points, text, score = item[0], item[1], item[2]
        text = str(text or "").strip()
        try:
            confidence = float(score)
        except (TypeError, ValueError):
            confidence = 0.0
        if not text or confidence < min_confidence or not points:
            continue

        try:
            xs = [float(point[0]) for point in points]
            ys = [float(point[1]) for point in points]
        except (TypeError, ValueError, IndexError):
            continue

        spans.append(
            {
                "text": text,
                "bbox": [min(xs), min(ys), max(xs), max(ys)],
                "confidence": confidence,
            }
        )
    return spans


def scale_spans(spans: Iterable[dict], factor: float) -> list[dict]:
    """绝对坐标整体缩放（像素 → PDF 点：``factor = 72 / dpi``）；不裁剪、不丢行。"""

    scaled: list[dict] = []
    for span in spans or []:
        bbox = span.get("bbox")
        if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
            continue
        try:
            values = [round(float(value) * factor, 6) for value in bbox]
        except (TypeError, ValueError):
            continue
        item = {"text": str(span.get("text") or ""), "bbox": values}
        if span.get("confidence") is not None:
            item["confidence"] = float(span["confidence"])
        scaled.append(item)
    return scaled


def spans_to_normalized_lines(
    spans: Iterable[dict], width: float, height: float
) -> list[dict]:
    """绝对像素行 → 0-1 比例行（裁剪 + 6 位小数 + 丢弃过小框 + 阅读顺序排序）。

    与重构前 ``extract_layout_lines`` 的输出**逐字节相同**（同一阈值、同一舍入、同一排序）。
    """

    if not width or not height or width <= 0 or height <= 0:
        return []

    lines: list[dict] = []
    for span in spans or []:
        bbox = span.get("bbox")
        if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
            continue
        text = str(span.get("text") or "")
        if not text:
            continue
        x1 = _clamp01(float(bbox[0]) / width)
        y1 = _clamp01(float(bbox[1]) / height)
        x2 = _clamp01(float(bbox[2]) / width)
        y2 = _clamp01(float(bbox[3]) / height)
        if x2 - x1 < MIN_LINE_RATIO or y2 - y1 < MIN_LINE_RATIO:
            continue

        lines.append(
            {
                "text": text,
                "bbox": [round(x1, 6), round(y1, 6), round(x2, 6), round(y2, 6)],
            }
        )

    # 按阅读顺序排序，便于调试和匹配。
    lines.sort(key=lambda line: (line["bbox"][1], line["bbox"][0]))
    return lines


def extract_layout_lines(image_path: str, min_confidence: float = 0.35) -> list[dict]:
    """从图片提取文字行及归一化坐标。

    Returns:
        [{"text": str, "bbox": [left, top, right, bottom]}]，坐标均为 0-1 比例。
    """

    spans = extract_layout_spans(image_path, min_confidence)
    if not spans:
        return []
    size = image_size(image_path)
    if size is None:
        return []
    return spans_to_normalized_lines(spans, size[0], size[1])
