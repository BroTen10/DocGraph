# -*- coding: utf-8 -*-
"""黄金集确定性样本生成器（E0.2 / D2）。

职责：

1. **确定性生成**全部文档样本（文本 PDF / 扫描 PDF / 图片 / DOCX / 多页表格 XLSX）；
2. 计算并写入 hash（内容 hash、参数 hash、产物 hash、block hash）；
3. 提供三种运行形态：
   - ``--check``：在临时目录生成并逐个比对 manifest 里的 hash，不一致退出码 1 并打印差异；
   - ``--out <dir>``：把全部 spec 产物生成到指定目录（人工检视用）；
   - ``--update-manifest``：按实测哈希重写 manifest（**产物必须独立提交并附 diff 说明**）；
   - 默认（无参数）：生成到 ``tests/golden/.generated/``（不入库，见 .gitignore）。

确定性手段（逐字节可复现，实测见 tests/test_golden_manifest.py）：

- PDF：固定 metadata（creationDate/modDate/producer/creator）+ ``tobytes(no_new_id=True)``；
  中文使用 PyMuPDF 内置 CJK 字体 ``china-s``（不依赖系统字体）；
- 扫描件/图片：Pillow 渲染，噪点用 ``random.Random(noise_seed)``；PNG/JPEG 编码本身不带时间戳；
- DOCX/XLSX：OOXML 包内含 zip 时间戳与 core.xml 修改时间 ⇒ 统一走 :func:`canonical_zip`
  固定条目时间戳与 core.xml 时间字段；
- 同一 (spec 文件, doc) 在任何 case 中都解析到同一份产物。

找不到 CJK 字体时抛 ``GOLDEN_FONT_MISSING``；调用方（测试/检查器）据此 SKIP 相关 case。
"""

from __future__ import annotations

import argparse
import datetime as _dt
import io
import os
import random
import re
import shutil
import sys
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import fonts as fonts_mod  # noqa: E402
import golden_schema as gs  # noqa: E402

GENERATOR_VERSION = gs.GENERATOR_VERSION

#: 固定时间戳（OOXML 内部时间字段 + zip 条目时间）。
FIXED_DT = _dt.datetime(2026, 1, 1, 0, 0, 0)
FIXED_ISO = "2026-01-01T00:00:00Z"
FIXED_ZIP_DATE = (2026, 1, 1, 0, 0, 0)
_TS_RE = re.compile(
    rb"(<dcterms:(?:created|modified)[^>]*>)[^<]*(</dcterms:(?:created|modified)>)"
)

PDF_METADATA = {
    "creationDate": "D:20260101000000Z",
    "modDate": "D:20260101000000Z",
    "producer": "DocGraph Golden Generator",
    "creator": "DocGraph Golden Generator",
    "title": "DocGraph golden sample",
    "author": "DocGraph",
    "subject": "synthetic sample for deterministic tests",
    "keywords": "docgraph,golden,synthetic",
}

DEFAULT_TEXT_PARAMS = {
    "page_width": 595.0,
    "page_height": 842.0,
    "margin": 48.0,
    "font_size": 11.0,
    "line_height": 18.0,
    "rows_per_page": 14,
}


# ============================================================================
# 通用工具
# ============================================================================


def canonical_zip(data: bytes) -> bytes:
    """把 OOXML 包重写为确定性 zip（固定条目时间戳 + 固定 core.xml 时间）。"""

    source = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for info in source.infolist():
            blob = source.read(info.filename)
            if info.filename == "docProps/core.xml":
                blob = _TS_RE.sub(
                    lambda match: match.group(1) + FIXED_ISO.encode() + match.group(2), blob
                )
            entry = zipfile.ZipInfo(info.filename, date_time=FIXED_ZIP_DATE)
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o600 << 16
            target.writestr(entry, blob)
    return out.getvalue()


def _fitz():
    import fitz  # 延迟导入：只有生成 PDF 时才需要

    return fitz


def pymupdf_version() -> str:
    try:
        version = _fitz().version
    except Exception:  # pragma: no cover - 环境异常
        return "unknown"
    if isinstance(version, (tuple, list)) and version:
        return str(version[0])
    return str(version)


def pillow_version() -> str:
    try:
        import PIL

        return str(PIL.__version__)
    except Exception:  # pragma: no cover
        return "unknown"


@dataclass(frozen=True)
class GenerationEnv:
    """生成环境指纹：产物 hash 只在同指纹下逐字节可比。"""

    platform: str
    python: str
    pymupdf: str
    pillow: str
    font: fonts_mod.FontAsset | None
    generator_version: str = GENERATOR_VERSION

    def fingerprint(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "platform": self.platform,
            "python": self.python,
            "pymupdf": self.pymupdf,
            "pillow": self.pillow,
            "generator_version": self.generator_version,
        }
        # 只有真正用了字体的产物才绑定字体指纹
        if self.font is not None:
            payload["font_sha256"] = self.font.sha256
            payload["font_file"] = self.font.path
        return payload


def current_env(*, need_font: bool = False) -> GenerationEnv:
    """环境指纹；``need_font`` 只对 scanned_image/image 类来源为 True。

    非位图来源**不记录字体**：换机器 / 换字体不影响 native_text/DOCX/XLSX 的
    逐字节可比性，字节门不会被无关因素"静默放宽"。
    """

    font = fonts_mod.find_cjk_font() if need_font else None
    return GenerationEnv(
        platform=sys.platform,
        python=f"{sys.version_info.major}.{sys.version_info.minor}",
        pymupdf=pymupdf_version(),
        pillow=pillow_version(),
        font=font,
    )


# ============================================================================
# 版面引擎（PDF 与位图共用同一套坐标 ⇒ bbox 预期可复用）
# ============================================================================


@dataclass
class TextItem:
    text: str
    x: float
    y: float  # 基线（page points / image pixels）
    size: float
    page: int
    kind: str = "line"  # line | cell


@dataclass
class TableLayout:
    page: int
    rows: int
    cols: int
    header_rows: int = 1


@dataclass
class Layout:
    items: list[TextItem] = field(default_factory=list)
    tables: list[TableLayout] = field(default_factory=list)
    grid_rects: list[tuple[int, tuple[float, float, float, float]]] = field(default_factory=list)
    pages: int = 1


def _text_params(doc: Mapping[str, Any], overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    params = dict(DEFAULT_TEXT_PARAMS)
    params.update(doc.get("params") or {})
    if overrides:
        params.update(overrides)
    return params


def _cell_x(margin: float, width: float, cols: int, index: int, padding: float = 5.0) -> float:
    step = width / cols
    return margin + index * step + padding


def layout_document(
    doc: Mapping[str, Any],
    *,
    page_width: float | None = None,
    page_height: float | None = None,
    margin: float | None = None,
    font_size: float | None = None,
    line_height: float | None = None,
    rows_per_page: int | None = None,
    draw_tables: bool = True,
) -> Layout:
    """把 ``blocks`` 排成页面坐标上的文本项序列（确定性）。"""

    base = _text_params(doc)
    width = float(page_width if page_width is not None else base["page_width"])
    height = float(page_height if page_height is not None else base["page_height"])
    left = float(margin if margin is not None else base["margin"])
    size = float(font_size if font_size is not None else base["font_size"])
    step = float(line_height if line_height is not None else base["line_height"])
    max_rows = int(rows_per_page if rows_per_page is not None else base["rows_per_page"])
    grid = bool((doc.get("params") or {}).get("grid_lines", True))

    layout = Layout()
    page = 1
    y = left + size
    rows_on_page = 0

    def new_page() -> None:
        nonlocal page, y, rows_on_page
        page += 1
        layout.pages = page
        y = left + size
        rows_on_page = 0

    blocks = list(doc.get("blocks") or [])
    for index, block in enumerate(blocks):
        kind = str(block.get("kind") or "paragraph")
        if block.get("page_break") and (layout.items or index > 0):
            new_page()
        if kind == "heading":
            if layout.items:
                y += step * 0.6
            layout.items.append(TextItem(str(block.get("text") or ""), left, y, size + 2.5, page, "line"))
            y += step + 4
            continue
        if kind in ("paragraph", "note"):
            layout.items.append(TextItem(str(block.get("text") or ""), left, y, size, page, "line"))
            y += step
            continue
        if kind == "key_value":
            for row in block.get("rows") or []:
                cells = ["" if cell is None else str(cell) for cell in row]
                text = f"{cells[0]}：{cells[1] if len(cells) > 1 else ''}"
                if y > height - left:
                    new_page()
                layout.items.append(TextItem(text, left, y, size, page, "line"))
                y += step
            y += step * 0.3
            continue
        if kind == "table":
            headers = ["" if cell is None else str(cell) for cell in block.get("headers") or []]
            body = [
                ["" if cell is None else str(cell) for cell in row] for row in block.get("body") or []
            ]
            cols = max([len(headers)] + [len(row) for row in body] or [1])
            table_width = width - 2 * left
            col_width = table_width / cols
            row_height = step + 2

            def draw_header() -> None:
                nonlocal y
                for col in range(cols):
                    text = headers[col] if col < len(headers) else ""
                    layout.items.append(
                        TextItem(text, _cell_x(left, table_width, cols, col), y, size, page, "cell")
                    )
                _push_grid(layout, page, left, y, table_width, col_width, cols, row_height, grid, size)
                y += row_height

            draw_header()
            rows_on_page = 0
            start_page = page
            data_rows = 0
            for row in body:
                if rows_on_page >= max_rows:
                    layout.tables.append(TableLayout(start_page, data_rows, cols))
                    new_page()
                    draw_header()
                    rows_on_page = 0
                    start_page = page
                    data_rows = 0
                for col in range(cols):
                    text = row[col] if col < len(row) else ""
                    layout.items.append(
                        TextItem(text, _cell_x(left, table_width, cols, col), y, size, page, "cell")
                    )
                _push_grid(layout, page, left, y, table_width, col_width, cols, row_height, grid, size)
                y += row_height
                rows_on_page += 1
                data_rows += 1
            layout.tables.append(TableLayout(start_page, data_rows, cols))
            y += step * 0.4
            continue
        raise ValueError(f"未知 block kind: {kind}")

    layout.pages = page
    return layout


def _push_grid(
    layout: Layout,
    page: int,
    left: float,
    baseline: float,
    table_width: float,
    col_width: float,
    cols: int,
    row_height: float,
    grid: bool,
    font_size: float,
) -> None:
    """记录表格行的网格矩形（页面坐标），供 PDF 渲染器画线。"""

    if not grid:
        return
    top = baseline - font_size - 1.0
    bottom = top + row_height
    layout.grid_rects.append((page, (left, top, left + table_width, bottom)))
    for col in range(1, cols):
        x = left + col * col_width
        layout.grid_rects.append((page, (x, top, x, bottom)))


# ============================================================================
# 渲染器
# ============================================================================


def render_native_text_pdf(doc: Mapping[str, Any]) -> bytes:
    """文本层 PDF：PyMuPDF + 内置 CJK 字体，固定 metadata，无新 ID。"""

    fitz = _fitz()
    params = _text_params(doc)
    width = float(params["page_width"])
    height = float(params["page_height"])
    layout = layout_document(doc)
    document = fitz.open()
    for index in range(layout.pages):
        page = document.new_page(width=width, height=height)
        for item in layout.items:
            if item.page != index + 1 or not item.text:
                continue
            page.insert_text(
                fitz.Point(item.x, item.y),
                item.text,
                fontname="china-s",
                fontsize=item.size,
            )
        for page_no, rect in layout.grid_rects:
            if page_no != index + 1:
                continue
            page.draw_rect(fitz.Rect(*rect), color=(0.55, 0.55, 0.55), width=0.4)
    document.set_metadata(dict(PDF_METADATA))
    data = document.tobytes(no_new_id=True, deflate=True, garbage=3)
    document.close()
    return data


def _pil_font(env: GenerationEnv, size: int):
    from PIL import ImageFont

    if env.font is None:  # pragma: no cover - current_env(need_font=True) 已保证
        raise fonts_mod.GoldenFontMissing("渲染位图需要 CJK 字体")
    return ImageFont.truetype(env.font.path, size, index=env.font.index)


def _add_noise(image, amount: float, seed: int):
    if amount <= 0:
        return image
    from PIL import Image

    rng = random.Random(seed)
    pixels = image.load()
    width, height = image.size
    span = int(255 * max(0.0, min(1.0, amount)))
    for y in range(height):
        for x in range(width):
            value = rng.randint(-span, span)
            r, g, b = pixels[x, y][:3]
            pixels[x, y] = (
                max(0, min(255, r + value)),
                max(0, min(255, g + value)),
                max(0, min(255, b + value)),
            )
    return image


def _blur(image, radius: float):
    if radius <= 0:
        return image
    from PIL import ImageFilter

    return image.filter(ImageFilter.GaussianBlur(radius))


def render_page_bitmap(doc: Mapping[str, Any], env: GenerationEnv, *, supersample: float = 2.0):
    """把文档版面渲染成 PIL 位图（扫描件 / 图片共用）。"""

    from PIL import Image, ImageDraw

    params = _text_params(doc)
    width = int(float(params["page_width"]) * supersample)
    height = int(float(params["page_height"]) * supersample)
    margin = float(params["margin"]) * supersample
    base_size = float(params.get("render_font_size") or params["font_size"] * supersample)
    line_height = base_size * 1.7
    layout = layout_document(
        doc,
        page_width=width / 1.0,
        page_height=height / 1.0,
        margin=margin,
        font_size=base_size,
        line_height=line_height,
        rows_per_page=int(params.get("rows_per_page") or 14),
    )
    images = []
    for page_no in range(1, layout.pages + 1):
        image = Image.new("RGB", (width, height), "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle([margin * 0.4, margin * 0.4, width - margin * 0.4, height - margin * 0.4], outline=(120, 120, 120), width=2)
        font = _pil_font(env, int(base_size))
        for item in layout.items:
            if item.page != page_no or not item.text:
                continue
            draw.text((item.x, item.y - base_size * 0.85), item.text, font=font, fill=(20, 20, 20))
        scale = float(params.get("scale") or 1.0)
        if scale != 1.0:
            image = image.resize((max(1, int(width * scale)), max(1, int(height * scale))), Image.LANCZOS)
        image = _blur(image, float(params.get("blur_radius") or 0.0))
        image = _add_noise(image, float(params.get("noise_amount") or 0.0), int(params.get("noise_seed") or 20260101))
        images.append(image)
    return images, layout


def _encode_image(image, fmt: str, quality: int) -> bytes:
    buffer = io.BytesIO()
    fmt = fmt.upper()
    if fmt in ("JPG", "JPEG"):
        image.save(buffer, format="JPEG", quality=quality, optimize=False, progressive=False)
    else:
        image.save(buffer, format="PNG", optimize=False)
    return buffer.getvalue()


def render_scanned_pdf(doc: Mapping[str, Any], env: GenerationEnv) -> bytes:
    """扫描件 PDF：位图逐页嵌入（无文本层），页面尺寸与参数一致。"""

    fitz = _fitz()
    params = _text_params(doc)
    page_width = float(params["page_width"])
    page_height = float(params["page_height"])
    images, _layout = render_page_bitmap(doc, env)
    fmt = str((doc.get("params") or {}).get("image_format") or "JPEG")
    quality = int((doc.get("params") or {}).get("jpeg_quality") or 70)
    document = fitz.open()
    for image in images:
        page = document.new_page(width=page_width, height=page_height)
        page.insert_image(page.rect, stream=_encode_image(image, fmt, quality))
    document.set_metadata(dict(PDF_METADATA))
    data = document.tobytes(no_new_id=True, deflate=True, garbage=3)
    document.close()
    return data


def render_image(doc: Mapping[str, Any], env: GenerationEnv) -> bytes:
    """单页图片样本（PNG/JPEG），尺寸由 params.width/height 决定。"""

    from PIL import Image

    params = _text_params(doc)
    width = int(params.get("width") or 900)
    height = int(params.get("height") or 560)
    render_size = float(params.get("render_font_size") or 24)
    virtual = dict(doc)
    virtual["params"] = dict(doc.get("params") or {})
    virtual["params"].update(
        {
            "page_width": width,
            "page_height": height,
            "margin": render_size * 1.2,
            "font_size": render_size,
            "line_height": render_size * 1.7,
        }
    )
    layout = layout_document(
        virtual,
        page_width=width,
        page_height=height,
        margin=render_size * 1.2,
        font_size=render_size,
        line_height=render_size * 1.7,
    )
    image = Image.new("RGB", (width, height), "white")
    from PIL import ImageDraw

    draw = ImageDraw.Draw(image)
    font = _pil_font(env, int(render_size))
    for item in layout.items:
        if not item.text:
            continue
        draw.text((item.x, item.y - render_size * 0.85), item.text, font=font, fill=(20, 20, 20))
    image = _blur(image, float(params.get("blur_radius") or 0.0))
    image = _add_noise(image, float(params.get("noise_amount") or 0.0), int(params.get("noise_seed") or 20260101))
    fmt = str(params.get("format") or "PNG")
    quality = int(params.get("jpeg_quality") or 70)
    return _encode_image(image, fmt, quality)


def render_office(doc: Mapping[str, Any]) -> bytes:
    """DOCX / DOCX 表格，确定性 zip。"""

    import docx

    document = docx.Document()
    table_style = str((doc.get("params") or {}).get("table_style") or "Table Grid")
    for block in doc.get("blocks") or []:
        kind = str(block.get("kind") or "paragraph")
        if kind == "heading":
            document.add_heading(str(block.get("text") or ""), level=2)
        elif kind in ("paragraph", "note"):
            document.add_paragraph(str(block.get("text") or ""))
        elif kind == "key_value":
            for row in block.get("rows") or []:
                cells = ["" if cell is None else str(cell) for cell in row]
                document.add_paragraph(f"{cells[0]}：{cells[1] if len(cells) > 1 else ''}")
        elif kind == "table":
            headers = ["" if cell is None else str(cell) for cell in block.get("headers") or []]
            body = block.get("body") or []
            table = document.add_table(rows=0, cols=max(1, len(headers)))
            table.style = table_style
            table.add_row()
            for col, text in enumerate(headers):
                table.rows[0].cells[col].text = text
            for row in body:
                cells = table.add_row().cells
                for col, value in enumerate(row):
                    if col < len(cells):
                        cells[col].text = "" if value is None else str(value)
        else:  # pragma: no cover - 枚举已校验
            raise ValueError(f"未知 block kind: {kind}")
    properties = document.core_properties
    properties.created = FIXED_DT
    properties.modified = FIXED_DT
    properties.creator = "DocGraph Golden Generator"
    properties.last_modified_by = "DocGraph Golden Generator"
    properties.revision = 1
    buffer = io.BytesIO()
    document.save(buffer)
    return canonical_zip(buffer.getvalue())


def render_xlsx(doc: Mapping[str, Any]) -> bytes:
    """XLSX（可多 sheet、多级表头、合并单元格），确定性 zip。"""

    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    params = doc.get("params") or {}
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    title_fill = PatternFill("solid", fgColor=str(params.get("title_fill") or "DDEBF7"))
    header_fill = PatternFill("solid", fgColor=str(params.get("header_fill") or "F2F2F2"))
    widths = list(params.get("column_widths") or [])
    for sheet_index, sheet in enumerate(doc.get("sheets") or []):
        worksheet = workbook.create_sheet(title=str(sheet.get("title") or f"Sheet{sheet_index + 1}"))
        for column, width in enumerate(widths, start=1):
            worksheet.column_dimensions[get_column_letter(column)].width = float(width)
        header_rows = sheet.get("header_rows") or []
        for row_index, row in enumerate(header_rows, start=1):
            for col_index, value in enumerate(row, start=1):
                if value is None:
                    continue
                cell = worksheet.cell(row=row_index, column=col_index, value=value)
                cell.fill = title_fill if row_index == 1 else header_fill
                cell.font = Font(bold=True)
                cell.alignment = Alignment(horizontal="center", vertical="center")
        for merge in sheet.get("merges") or []:
            worksheet.merge_cells(str(merge))
        start = len(header_rows) + 1
        for offset, row in enumerate(sheet.get("rows") or []):
            for col_index, value in enumerate(row.get("cells") or [], start=1):
                if value is None or value == "":
                    continue
                worksheet.cell(row=start + offset, column=col_index, value=value)
    properties = workbook.properties
    properties.created = FIXED_DT
    properties.modified = FIXED_DT
    properties.creator = "DocGraph Golden Generator"
    properties.lastModifiedBy = "DocGraph Golden Generator"
    buffer = io.BytesIO()
    workbook.save(buffer)
    return canonical_zip(buffer.getvalue())


def build_document(doc: Mapping[str, Any], env: GenerationEnv) -> bytes:
    render = str(doc.get("render") or "")
    if render == "native_text":
        return render_native_text_pdf(doc)
    if render == "scanned_image":
        return render_scanned_pdf(doc, env)
    if render == "image":
        return render_image(doc, env)
    if render in ("docx", "docx_table"):
        return render_office(doc)
    if render == "xlsx":
        return render_xlsx(doc)
    raise ValueError(f"不支持的 render: {render}")


# ============================================================================
# source / case 级构建
# ============================================================================


def source_needs_font(source: Mapping[str, Any]) -> bool:
    requires = source.get("requires") or {}
    return "cjk" in [str(item) for item in requires.get("fonts") or []]


def artifact_key(source: Mapping[str, Any]) -> str:
    ref = source.get("spec_ref") or {}
    return f"{ref.get('file')}#{ref.get('doc')}"


def build_source(source: Mapping[str, Any], root: Path | str | None = None, *, env: GenerationEnv | None = None) -> bytes:
    """生成单个 source 的产物字节（spec_render 专用；committed_text 直接读文件）。"""

    if not gs.source_is_spec_driven(source):
        return gs._committed_path(source, root).read_bytes()
    doc = gs.source_spec_doc(source, root)
    active_env = env or current_env(need_font=source_needs_font(source))
    return build_document(doc, active_env)


def artifact_sha256_of(source: Mapping[str, Any], data: bytes, root: Path | str | None = None) -> str:
    if not gs.source_is_spec_driven(source):
        media = str(source.get("media_type") or "")
        if media.startswith(gs.MEDIA_TYPE_PREFIX_TEXT):
            return gs.sha256_bytes(gs.lf_normalize(data))
    return gs.sha256_bytes(data)


def materialized_sources(manifest: Mapping[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for case in manifest.get("cases") or []:
        for source in case.get("sources") or []:
            if source.get("materialized"):
                pairs.append((dict(case), dict(source)))
    return pairs


def build_all_artifacts(
    root: Path | str | None = None,
    manifest: Mapping[str, Any] | None = None,
    *,
    env: GenerationEnv | None = None,
    require_env_match: bool = False,
) -> tuple[dict[str, bytes], list[str]]:
    """生成全部 spec 产物（按 (spec,doc) 去重）；返回 (产物, SKIP 原因)。"""

    manifest = manifest or gs.load_manifest(root)
    artifacts: dict[str, bytes] = {}
    skipped: list[str] = []
    for _case, source in materialized_sources(manifest):
        if not gs.source_is_spec_driven(source):
            continue
        key = artifact_key(source)
        if key in artifacts:
            continue
        needs_font = source_needs_font(source)
        try:
            active_env = env or current_env(need_font=needs_font)
            if needs_font and active_env.font is None:
                raise fonts_mod.GoldenFontMissing("位图样本需要 CJK 字体")
            if require_env_match:
                recorded = source.get("artifact_env")
                if recorded != active_env.fingerprint():
                    skipped.append(f"{key}: 生成环境与 manifest 记录不一致 ⇒ 跳过逐字节比对")
                    continue
            artifacts[key] = build_document(gs.source_spec_doc(source, root), active_env)
        except fonts_mod.GoldenFontMissing as exc:
            skipped.append(f"{key}: {exc}")
    return artifacts, skipped


def write_generated_tree(root: Path | str | None, artifacts: Mapping[str, bytes]) -> list[Path]:
    """把产物写到各自声明的路径（committed 的写回原路径，其余写 .generated/）。"""

    written: list[Path] = []
    base = gs.golden_root(root)
    manifest = gs.load_manifest(root)
    for _case, source in materialized_sources(manifest):
        if not gs.source_is_spec_driven(source):
            continue
        key = artifact_key(source)
        if key not in artifacts:
            continue
        if source.get("committed"):
            target = gs._committed_path(source, root)
        else:
            target = gs.generated_artifact_path(source, root)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(artifacts[key])
        written.append(target)
    return written


def write_out_tree(out_dir: Path | str, artifacts: Mapping[str, bytes], manifest: Mapping[str, Any], root: Path | str | None = None) -> list[Path]:
    """把产物按**仓库布局**镜像到 ``--out`` 目录（committed 输入同样镜像，便于比对）。"""

    written: list[Path] = []
    base = Path(out_dir)
    seen: set[str] = set()
    for _case, source in materialized_sources(manifest):
        if not gs.source_is_spec_driven(source):
            continue
        key = artifact_key(source)
        if key in seen or key not in artifacts:
            continue
        seen.add(key)
        rel = str(source.get("artifact_path") or gs.artifact_relpath(source))
        target = base / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(artifacts[key])
        written.append(target)
    return written


# ============================================================================
# 校验 / 检查 / 更新
# ============================================================================


@dataclass
class CheckReport:
    differences: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    checked_sources: int = 0
    env_mismatch: bool = False
    hash_updates: int = 0

    @property
    def ok(self) -> bool:
        return not self.differences


def _env_diff_keys(recorded: Any, actual: Mapping[str, Any]) -> list[str]:
    """列出环境指纹的差异键（便于诊断"为什么 SKIP"）。"""

    import json

    if isinstance(recorded, str):
        try:
            recorded = json.loads(recorded)
        except ValueError:
            return ["<unparsable>"]
    if not isinstance(recorded, Mapping):
        return ["<missing>"]
    keys = sorted(set(recorded) | set(actual))
    return [key for key in keys if recorded.get(key) != actual.get(key)]


def _same_env(recorded: Any, actual: Mapping[str, Any]) -> bool:
    if isinstance(recorded, str):
        try:
            import json

            recorded = json.loads(recorded)
        except ValueError:
            return False
    if not isinstance(recorded, Mapping):
        return False
    return dict(recorded) == dict(actual)


def check(
    root: Path | str | None = None,
    *,
    manifest: Mapping[str, Any] | None = None,
    verbose: bool = True,
) -> CheckReport:
    """``--check`` 等价逻辑：内容/参数/产物/block hash 全量比对。"""

    base = gs.golden_root(root)
    manifest = manifest or gs.load_manifest(root)
    report = CheckReport()
    report.differences.extend(gs.validate_manifest(manifest, root=root, check_files=True))

    env_cache: dict[bool, GenerationEnv] = {}
    artifacts_cache: dict[str, bytes] = {}
    seen: set[str] = set()
    for case in manifest.get("cases") or []:
        for source in case.get("sources") or []:
            sid = f"{case.get('id')}#{source.get('id')}"
            needs_font = source_needs_font(source)
            if needs_font not in env_cache:
                try:
                    env_cache[needs_font] = current_env(need_font=needs_font)
                except fonts_mod.GoldenFontMissing as exc:
                    report.skipped.append(f"{sid}: {exc}")
                    env_cache[needs_font] = current_env(need_font=False)
            env = env_cache[needs_font]
            report.checked_sources += 1

            # 1) 内容 / 参数 hash（平台无关，永远可比）
            try:
                content = gs.source_content_sha256(source, root)
                if content != source.get("content_sha256"):
                    report.differences.append(
                        f"{sid}: content_sha256 不一致 {source.get('content_sha256')} != {content}"
                    )
                params = gs.source_params_sha256(source, root)
                if params != source.get("params_sha256"):
                    report.differences.append(
                        f"{sid}: params_sha256 不一致 {source.get('params_sha256')} != {params}"
                    )
            except (OSError, ValueError, KeyError) as exc:
                report.differences.append(f"{sid}: spec/内容读取失败: {exc}")
                continue

            # 2) block hash
            for block in gs.source_blocks(source):
                try:
                    actual = gs.block_sha256(source, block, root)
                except (OSError, ValueError, KeyError) as exc:
                    report.differences.append(f"{sid}#{block.get('id')}: block 无法解析: {exc}")
                    continue
                if actual != block.get("text_sha256"):
                    report.differences.append(
                        f"{sid}#{block.get('id')}: text_sha256 不一致 {block.get('text_sha256')} != {actual}"
                    )

            # 3) 产物 hash
            key = artifact_key(source) if gs.source_is_spec_driven(source) else str(source.get("artifact_path"))
            if source.get("materialized") is False:
                if source.get("artifact_sha256") is not None:
                    report.differences.append(f"{sid}: materialized=false 不应有 artifact_sha256")
                continue
            if key in seen:
                continue
            seen.add(key)
            if not gs.source_is_spec_driven(source):
                path = gs._committed_path(source, root)
                if not path.is_file():
                    report.differences.append(f"{sid}: committed 文件不存在 {path}")
                    continue
                actual = artifact_sha256_of(source, path.read_bytes(), root)
                if actual != source.get("artifact_sha256"):
                    report.differences.append(
                        f"{sid}: artifact_sha256 不一致 {source.get('artifact_sha256')} != {actual}"
                    )
                continue
            if needs_font and env.font is None:
                report.skipped.append(f"{sid}: 缺少 CJK 字体，跳过产物逐字节比对")
                continue
            recorded_env = source.get("artifact_env")
            if not _same_env(recorded_env, env.fingerprint()):
                report.env_mismatch = True
                report.skipped.append(
                    f"{sid}: 生成环境与 manifest 记录不一致（差异键: "
                    f"{', '.join(_env_diff_keys(recorded_env, env.fingerprint()))}），跳过产物逐字节比对"
                )
                continue
            data = build_source(source, root, env=env)
            artifacts_cache[key] = data
            actual = artifact_sha256_of(source, data, root)
            if actual != source.get("artifact_sha256"):
                report.differences.append(
                    f"{sid}: artifact_sha256 不一致 {source.get('artifact_sha256')} != {actual}"
                )
                continue
            if source.get("committed"):
                path = gs._committed_path(source, root)
                if not path.is_file():
                    report.differences.append(f"{sid}: committed 产物不存在 {path}")
                elif path.read_bytes() != data:
                    report.differences.append(f"{sid}: committed 产物与重新生成结果不一致: {path}")

    # 内容/版面门：span 文本、fact span_text、bbox、表格结构必须与产物一致
    content_problems, content_skips = verify_layout_expectations(
        manifest, root=root, artifacts=artifacts_cache
    )
    report.differences.extend(f"[内容] {line}" for line in content_problems)
    report.skipped.extend(content_skips)

    if verbose:
        for line in report.differences:
            print(f"[DIFF] {line}")
        for line in report.skipped:
            print(f"[SKIP] {line}")
        print(
            f"[CHECK] sources={report.checked_sources} differences={len(report.differences)} "
            f"skipped={len(report.skipped)} env_mismatch={report.env_mismatch}"
        )
    return report


def compute_hashes(
    root: Path | str | None = None, *, manifest: Mapping[str, Any] | None = None
) -> dict[tuple[str, str, str], str | None]:
    """计算全部 hash 更新项：键为 (kind, case_id, source_id[, block_id])。"""

    manifest = manifest or gs.load_manifest(root)
    updates: dict[tuple[str, str, str], str | None] = {}
    env_cache: dict[bool, GenerationEnv] = {}
    artifacts: dict[str, bytes] = {}
    for case in manifest.get("cases") or []:
        case_id = str(case.get("id"))
        for source in case.get("sources") or []:
            sid = str(source.get("id"))
            updates[("source", case_id, sid, "content_sha256")] = gs.source_content_sha256(source, root)
            updates[("source", case_id, sid, "params_sha256")] = gs.source_params_sha256(source, root)
            for block in gs.source_blocks(source):
                updates[("block", case_id, sid, str(block.get("id")))] = gs.block_sha256(source, block, root)
            if source.get("materialized") is False:
                updates[("source", case_id, sid, "artifact_sha256")] = None
                updates[("source", case_id, sid, "artifact_env")] = None
                continue
            if not gs.source_is_spec_driven(source):
                data = gs._committed_path(source, root).read_bytes()
                updates[("source", case_id, sid, "artifact_sha256")] = artifact_sha256_of(source, data, root)
                updates[("source", case_id, sid, "artifact_env")] = None
                continue
            needs_font = source_needs_font(source)
            if needs_font not in env_cache:
                try:
                    env_cache[needs_font] = current_env(need_font=needs_font)
                except fonts_mod.GoldenFontMissing:
                    env_cache[needs_font] = current_env(need_font=False)
            env = env_cache[needs_font]
            key = artifact_key(source)
            if needs_font and env.font is None:
                updates[("source", case_id, sid, "artifact_sha256")] = None
                updates[("source", case_id, sid, "artifact_env")] = None
                continue
            if key not in artifacts:
                artifacts[key] = build_document(gs.source_spec_doc(source, root), env)
            updates[("source", case_id, sid, "artifact_sha256")] = artifact_sha256_of(
                source, artifacts[key], root
            )
            updates[("source", case_id, sid, "artifact_env")] = env.fingerprint()
    return updates


_HASH_KEY_RE = re.compile(
    r"^(\s*)(artifact_sha256|content_sha256|params_sha256|text_sha256|artifact_env):\s*(.*?)\s*$"
)
_CONTAINER_RE = re.compile(r"^(\s*)([A-Za-z_][A-Za-z0-9_]*):\s*$")
_ITEM_RE = re.compile(r"^(\s*)-\s+([A-Za-z_][A-Za-z0-9_]*):\s*(.*)$")


def update_manifest_file(
    root: Path | str | None = None, *, manifest: Mapping[str, Any] | None = None, dry_run: bool = False
) -> tuple[str, list[str]]:
    """按实测哈希**原位**重写 manifest（保留注释与排版，最小 diff）。"""

    path = gs.manifest_path(root)
    manifest = manifest or gs.load_manifest(root)
    updates = compute_hashes(root, manifest=manifest)

    def render(value: Any) -> str:
        if value is None:
            return "null"
        if isinstance(value, Mapping):
            import json

            payload = json.dumps(dict(value), ensure_ascii=False, sort_keys=True)
            return "'" + payload.replace("'", "''") + "'"
        return str(value)

    text = path.read_text(encoding="utf-8")
    lines = text.split("\n")
    container_stack: list[tuple[int, str]] = []
    item_stack: list[tuple[int, str, str, int]] = []  # indent, container, item_id, line_index
    case_id: str | None = None
    changed: list[str] = []

    for index, line in enumerate(lines):
        # 流式写法（inline flow mapping）：`- {id: b1, locator: ..., text_sha256: null}`
        flow_item = re.match(r"^(\s*)-\s*\{(.*)\}\s*$", line)
        if flow_item and "text_sha256" in line and case_id is not None:
            indent = len(flow_item.group(1))
            container = "root"
            for candidate in reversed(container_stack):
                if candidate[0] < indent:
                    container = candidate[1]
                    break
            source_id = ""
            for candidate in reversed(item_stack):
                if candidate[1] == "sources" and candidate[0] < indent:
                    source_id = candidate[2]
                    break
            fields = dict(
                re.findall(r"([A-Za-z_][A-Za-z0-9_]*):\s*([^,}]+)", flow_item.group(2))
            )
            value: str | None = None
            if container == "blocks" and source_id:
                value = updates.get(("block", case_id, source_id, fields.get("id", "").strip()))
            elif container == "source_refs":
                value = updates.get(
                    (
                        "block",
                        case_id,
                        fields.get("source", "").strip(),
                        fields.get("block", "").strip(),
                    )
                )
            if value is not None:
                old = fields.get("text_sha256", "").strip()
                if old != value:
                    lines[index] = line.replace(f"text_sha256: {old}", f"text_sha256: {value}")
                    changed.append(
                        f"L{index + 1} {container}.text_sha256: {old} -> {value}"
                    )
            continue
        match = _HASH_KEY_RE.match(line)
        if match:
            indent, key, old = len(match.group(1)), match.group(2), match.group(3)
            item = None
            for candidate in reversed(item_stack):
                if candidate[0] < indent:
                    item = candidate
                    break
            if item is None:
                continue
            item_indent, container, item_id, start = item
            new_value: str | None = None
            if container == "sources" and case_id is not None and key in (
                "artifact_sha256",
                "content_sha256",
                "params_sha256",
                "artifact_env",
            ):
                new_value = render(updates.get(("source", case_id, item_id, key)))
            elif container == "blocks" and case_id is not None and key == "text_sha256":
                new_value = render(updates.get(("block", case_id, item_id, "")))
            else:
                new_value = _lookup_ref_hash(lines, start, item_indent, updates, case_id, key)
            if new_value is None:
                continue
            if new_value != old:
                lines[index] = f"{' ' * indent}{key}: {new_value}"
                changed.append(f"L{index + 1} {container}[{item_id}].{key}: {old} -> {new_value}")
            continue
        match = _ITEM_RE.match(line)
        if match:
            indent, key, value = len(match.group(1)), match.group(2), match.group(3).strip()
            while item_stack and item_stack[-1][0] >= indent:
                item_stack.pop()
            container = "root"
            for candidate in reversed(container_stack):
                if candidate[0] < indent:
                    container = candidate[1]
                    break
            item_id = value if key == "id" else ""
            item_stack.append((indent, container, item_id, index))
            if container == "cases" and key == "id":
                case_id = value
            continue
        match = _CONTAINER_RE.match(line)
        if match:
            indent, key = len(match.group(1)), match.group(2)
            while container_stack and container_stack[-1][0] >= indent:
                container_stack.pop()
            container_stack.append((indent, key))
            if key != "cases" and indent == 0:
                case_id = None

    new_text = "\n".join(lines)
    problems = _verify_updated_text(new_text, updates)
    if not dry_run and new_text != text and not problems:
        path.write_text(new_text, encoding="utf-8")
    return new_text, changed, problems


def _verify_updated_text(text: str, updates: Mapping[tuple[str, str, str], Any]) -> list[str]:
    """写完自查：重新解析 YAML，确认每个 hash 字段真的等于实测值。

    防止"补丁打错位置"这类静默损坏（曾经出现过：全局值替换把某条来源的环境指纹
    写到了其它来源上）。
    """

    import yaml

    try:
        parsed = yaml.safe_load(text)
    except Exception as exc:  # pragma: no cover - 自身产物不应非法
        return [f"update-manifest 结果无法解析: {exc}"]
    problems: list[str] = []
    for case in parsed.get("cases") or []:
        case_id = str(case.get("id"))
        for source in case.get("sources") or []:
            sid = str(source.get("id"))
            for key in ("content_sha256", "params_sha256", "artifact_sha256", "artifact_env"):
                expected = updates.get(("source", case_id, sid, key))
                actual = source.get(key)
                if isinstance(expected, Mapping):
                    continue
                if expected is None and actual is None:
                    continue
                if key == "artifact_env":
                    if expected is None and actual is None:
                        continue
                    if actual is None and expected is not None:
                        problems.append(f"{case_id}#{sid}.{key} 未写入")
                    continue
                if expected != actual:
                    problems.append(f"{case_id}#{sid}.{key} 写入结果不符: {actual} != {expected}")
            for block in source.get("blocks") or []:
                expected = updates.get(("block", case_id, sid, str(block.get("id"))))
                if expected is not None and expected != block.get("text_sha256"):
                    problems.append(
                        f"{case_id}#{sid}#{block.get('id')}.text_sha256 写入结果不符"
                    )
    return problems


def _lookup_ref_hash(
    lines: Sequence[str],
    item_start: int,
    item_indent: int,
    updates: Mapping[tuple[str, str, str], str | None],
    case_id: str | None,
    key: str,
) -> str | None:
    """``source_refs`` / condition / exceptions 里的 text_sha256：按同条目的 source+block 反查。"""

    if key != "text_sha256" or case_id is None:
        return None
    source_id = block_id = None
    for probe in range(item_start, min(len(lines), item_start + 8)):
        line = lines[probe]
        if probe > item_start and re.match(r"^\s*-\s", line) and len(line) - len(line.lstrip()) <= item_indent:
            break
        match = re.match(r"^\s*source:\s*(\S+)\s*$", line)
        if match:
            source_id = match.group(1)
        match = re.match(r"^\s*block:\s*(\S+)\s*$", line)
        if match:
            block_id = match.group(1)
    if source_id and block_id:
        value = updates.get(("block", case_id, source_id, block_id))
        if value is not None:
            return value
        return None
    return None


# ============================================================================
# 内容门：manifest 预期 ↔ 生成物内容/版面的强校验（N1）
# ============================================================================
#
# 这些检查是"硬门"：span 文本必须真的在产物里、bbox 必须在页内且与真实渲染位置
# 在容差内、fact 的 span_text 必须对应真实 span、table 的 rows/cols/merged 必须与
# 产物一致。由 check() 统一调用，因此 `generate_samples.py --check` 与离线测试都会
# 因内容篡改而失败。


def _layout_items(doc: Mapping[str, Any], render: str) -> list[TextItem]:
    """按 render 还原位图/文本版面坐标（用于扫描件与图片的 span/bbox 校验）。"""

    params = _text_params(doc)
    if render == "scanned_image":
        supersample = 2.0
        return layout_document(
            doc,
            page_width=float(params["page_width"]) * supersample,
            page_height=float(params["page_height"]) * supersample,
            margin=float(params["margin"]) * supersample,
            font_size=float(params.get("render_font_size") or params["font_size"] * supersample),
            line_height=float(params.get("render_font_size") or params["font_size"] * supersample) * 1.7,
        ).items
    if render == "image":
        size = float(params.get("render_font_size") or 24)
        return layout_document(
            doc,
            page_width=int(params.get("width") or 900),
            page_height=int(params.get("height") or 560),
            margin=size * 1.2,
            font_size=size,
            line_height=size * 1.7,
        ).items
    return []


def _raster_item_rect(item: TextItem, env: GenerationEnv, supersample: float = 2.0) -> tuple[float, float, float, float]:
    """位图文本项 → 产物坐标矩形（扫描 PDF 为 page points，图片为像素）。"""

    from PIL import ImageFont

    assert env.font is not None
    font = ImageFont.truetype(env.font.path, int(item.size), index=env.font.index)
    ascent, descent = font.getmetrics()
    width = font.getlength(item.text)
    scale = 1.0 / supersample
    return (
        item.x * scale,
        (item.y - ascent) * scale,
        (item.x + width) * scale,
        (item.y + descent) * scale,
    )


def _text_surface(doc: Mapping[str, Any], data: bytes, render: str, env: GenerationEnv) -> dict[str, str]:
    """产物的可检索文本面：page/sheet → 文本（用于 span/fact 文本对应校验）。"""

    fitz = _fitz()
    surface: dict[str, str] = {}
    if render == "native_text":
        document = fitz.open(stream=data, filetype="pdf")
        try:
            for index in range(document.page_count):
                surface[str(index + 1)] = document[index].get_text()
        finally:
            document.close()
        return surface
    if render == "scanned_image":
        items = _layout_items(doc, render)
        supersample = 2.0
        for item in items:
            key = str(item.page)
            surface[key] = surface.get(key, "") + item.text + "\n"
        del supersample
        return surface
    if render == "image":
        for item in _layout_items(doc, render):
            surface["1"] = surface.get("1", "") + item.text + "\n"
        return surface
    if render in ("docx", "docx_table"):
        import docx

        document = docx.Document(io.BytesIO(data))
        chunks = [item.text for item in document.paragraphs]
        for table in document.tables:
            for row in table.rows:
                cells = [cell.text for cell in row.cells]
                chunks.extend(cells)
                chunks.append(" | ".join(cells))
        surface["1"] = "\n".join(chunks)
        return surface
    if render == "xlsx":
        import openpyxl

        workbook = openpyxl.load_workbook(io.BytesIO(data))
        for sheet in doc.get("sheets") or []:
            worksheet = workbook[str(sheet.get("title"))]
            chunks: list[str] = []
            for row in worksheet.iter_rows(values_only=True):
                values = ["" if value is None else str(value) for value in row]
                chunks.extend(values)
                chunks.append(" | ".join(values))
            surface[str(sheet.get("title"))] = "\n".join(chunks)
        return surface
    return surface


def _fact_surface_keys(fact: Mapping[str, Any]) -> list[str]:
    if fact.get("sheet") is not None:
        return [str(fact.get("sheet"))]
    if fact.get("page") is not None:
        return [str(fact.get("page"))]
    return []


def verify_layout_expectations(
    manifest: Mapping[str, Any] | None = None,
    *,
    root: Path | str | None = None,
    env: GenerationEnv | None = None,
    artifacts: Mapping[str, bytes] | None = None,
    tolerance_override: float | None = None,
) -> tuple[list[str], list[str]]:
    """校验 manifest 的 pages/spans/facts/tables 预期与真实生成物一致。

    ``artifacts`` 可传入已生成的产物（key = ``<spec_file>#<doc>``）避免重复生成。
    返回 ``(problems, skipped)``；缺字体或生成环境与记录不一致时进入 skipped
    （SKIP 而非 FAIL，语义见 README）。
    """

    fitz = _fitz()
    manifest = manifest or gs.load_manifest(root)
    problems: list[str] = []
    skipped: list[str] = []
    seen: set[str] = set()
    for case in manifest.get("cases") or []:
        expect = case.get("expect") or {}
        case_id = str(case.get("id"))
        for source in case.get("sources") or []:
            if source.get("materialized") is False or not gs.source_is_spec_driven(source):
                continue
            sid = str(source.get("id"))
            needs_font = source_needs_font(source)
            try:
                active_env = env or current_env(need_font=needs_font)
            except fonts_mod.GoldenFontMissing as exc:
                skipped.append(f"{case_id}#{sid}: {exc}（跳过内容/版面校验）")
                continue
            if needs_font and active_env.font is None:
                skipped.append(f"{case_id}#{sid}: 缺少 CJK 字体，跳过内容/版面校验")
                continue
            if not _same_env(source.get("artifact_env"), active_env.fingerprint()):
                skipped.append(
                    f"{case_id}#{sid}: 生成环境与记录不一致（差异键: "
                    f"{', '.join(_env_diff_keys(source.get('artifact_env'), active_env.fingerprint()))}），"
                    "跳过内容/版面校验"
                )
                continue
            doc = gs.source_spec_doc(source, root)
            render = str(source.get("render"))
            key = artifact_key(source)
            data = (artifacts or {}).get(key)
            if data is None:
                data = build_document(doc, active_env)
            if key in seen and render not in ("native_text", "scanned_image", "image"):
                continue
            seen.add(key)
            problems.extend(
                _verify_citations(case_id, sid, expect, doc, data, render, active_env)
            )
            if render in ("native_text", "scanned_image"):
                problems.extend(
                    _verify_pdf(
                        case_id, sid, source, doc, expect, data, render, fitz, active_env, tolerance_override
                    )
                )
            elif render in ("docx", "docx_table"):
                problems.extend(_verify_docx(case_id, sid, doc, data, expect, source))
            elif render == "xlsx":
                problems.extend(_verify_xlsx(case_id, sid, doc, data, expect, source))
            elif render == "image":
                problems.extend(_verify_image(case_id, sid, doc, data, expect, active_env, tolerance_override))
    return problems, skipped


def _verify_citations(
    case_id: str,
    sid: str,
    expect: Mapping[str, Any],
    doc: Mapping[str, Any],
    data: bytes,
    render: str,
    env: GenerationEnv,
) -> list[str]:
    """citation 的 span_text_contains 必须真的能在被引产物的文本面里找到（E5.3）。"""

    problems: list[str] = []
    label = f"{case_id}#{sid}"
    surface = _text_surface(doc, data, render, env)
    for verdict in expect.get("verdicts") or []:
        citation = verdict.get("citation") or {}
        if str(citation.get("source") or "") != sid:
            continue
        text = str(citation.get("span_text_contains") or "")
        if not text:
            continue
        key = str(citation.get("sheet") or citation.get("page") or 1)
        if text not in surface.get(key, ""):
            problems.append(
                f"{label}: verdict[{verdict.get('atomic_ref')}] 的 citation.span_text_contains "
                f"不在被引产物文本面: {text!r}"
            )
    return problems


def _verify_bbox_in_page(
    rect: Sequence[float], page_rect: Sequence[float], tolerance: float, label: str
) -> list[str]:
    x0, y0, x1, y1 = (float(value) for value in rect)
    px0, py0, px1, py1 = (float(value) for value in page_rect)
    if not (x0 < x1 and y0 < y1):
        return [f"{label}: bbox 顺序非法 {list(rect)}"]
    if x0 < px0 - tolerance or y0 < py0 - tolerance or x1 > px1 + tolerance or y1 > py1 + tolerance:
        return [f"{label}: bbox 越界 {list(rect)}（页面 {list(page_rect)}）"]
    return []


def _verify_pdf(
    case_id: str,
    sid: str,
    source: Mapping[str, Any],
    doc: Mapping[str, Any],
    expect: Mapping[str, Any],
    data: bytes,
    render: str,
    fitz,
    env: GenerationEnv,
    tolerance_override: float | None,
) -> list[str]:
    problems: list[str] = []
    label = f"{case_id}#{sid}"
    document = fitz.open(stream=data, filetype="pdf")
    try:
        if document.page_count != int(source.get("pages") or 1):
            problems.append(f"{label}: 页数不符 {document.page_count} != {source.get('pages')}")

        declared_pages = [item for item in expect.get("pages") or [] if str(item.get("source") or "") == sid]
        for item in declared_pages:
            page_no = int(item.get("page") or 0)
            if page_no > document.page_count:
                problems.append(f"{label}: pages 声明页号越界 {page_no}")
                continue
            actual_render = "text_layer" if render == "native_text" else "raster"
            if str(item.get("expected")) != actual_render:
                problems.append(
                    f"{label}: pages[{page_no}].expected={item.get('expected')} 与产物不符（应为 {actual_render}）"
                )
            page = document[page_no - 1]
            if render == "scanned_image" and not page.get_images():
                problems.append(f"{label}: 扫描页 {page_no} 缺少位图")
            if render == "native_text" and not page.get_text().strip():
                problems.append(f"{label}: 文本页 {page_no} 没有文本层")

        layout_items = _layout_items(doc, render) if render in ("scanned_image",) else []

        spans = [item for item in expect.get("spans") or [] if str(item.get("source") or "") == sid]
        for span in spans:
            page_no = int(span.get("page") or 1)
            text = str(span.get("text") or "")
            if page_no > document.page_count:
                problems.append(f"{label}: span 页号越界 {page_no}")
                continue
            page = document[page_no - 1]
            tolerance = float(
                tolerance_override
                if tolerance_override is not None
                else (span.get("bbox_tolerance") or 2.0)
            )
            if render == "scanned_image":
                candidates = [item for item in layout_items if item.page == page_no and item.text == text]
                if not candidates:
                    problems.append(f"{label}: span 文本不在版面中: {text!r}")
                    continue
                actual = _raster_item_rect(candidates[0], env)
                if not span.get("bbox"):
                    continue
                problems.extend(
                    _verify_bbox_in_page(span["bbox"], (0, 0, page.rect.width, page.rect.height), 0.0, f"{label} span {text!r}")
                )
                expected = [float(value) for value in span["bbox"]]
                if any(abs(a - b) > tolerance for a, b in zip(actual, expected)):
                    problems.append(
                        f"{label}: span bbox 超差 期望={expected} 实际={[round(v, 2) for v in actual]} 容差={tolerance}"
                    )
                continue
            matches = page.search_for(text)
            if not matches:
                problems.append(f"{label}: span 文本在文本层未找到: {text!r}")
                continue
            if not span.get("bbox"):
                continue
            expected = [float(value) for value in span["bbox"]]
            problems.extend(
                _verify_bbox_in_page(expected, (0, 0, page.rect.width, page.rect.height), 0.0, f"{label} span {text!r}")
            )
            best = min(
                matches,
                key=lambda rect: abs(rect.x0 - expected[0]) + abs(rect.y0 - expected[1]),
            )
            actual = [best.x0, best.y0, best.x1, best.y1]
            if any(abs(a - b) > tolerance for a, b in zip(actual, expected)):
                problems.append(
                    f"{label}: span bbox 超差 期望={expected} 实际={[round(v, 2) for v in actual]} 容差={tolerance}"
                )

        surface = _text_surface(doc, data, render, env)
        facts = [item for item in expect.get("facts") or [] if str(item.get("source") or "") == sid]
        for fact in facts:
            span_text = str(fact.get("span_text") or "")
            if not span_text:
                continue
            status = str(fact.get("status"))
            keys = _fact_surface_keys(fact)
            hit = any(span_text in surface.get(key, "") for key in keys)
            if not hit:
                problems.append(
                    f"{label}: fact[{fact.get('need_id')}#{fact.get('field')}] 的 span_text 不在产物文本面: {span_text!r}"
                )
                continue
            if status == "present" and not (
                span_text in str(fact.get("raw") or "") or str(fact.get("raw") or "") in span_text
            ):
                problems.append(
                    f"{label}: fact[{fact.get('need_id')}] present 的 raw 与 span_text 不对应"
                )

        for verdict in expect.get("verdicts") or []:
            citation = verdict.get("citation") or {}
            if str(citation.get("source") or "") != sid or not citation.get("bbox"):
                continue
            page_no = int(citation.get("page") or 1)
            if page_no > document.page_count:
                problems.append(f"{label}: citation 页号越界 {page_no}")
                continue
            page = document[page_no - 1]
            expected = [float(value) for value in citation["bbox"]]
            tolerance = float(
                tolerance_override
                if tolerance_override is not None
                else (citation.get("bbox_tolerance") or 2.0)
            )
            problems.extend(
                _verify_bbox_in_page(
                    expected, (0, 0, page.rect.width, page.rect.height), 0.0,
                    f"{label} citation[{verdict.get('atomic_ref')}]",
                )
            )
            text = str(citation.get("span_text_contains") or "")
            if render == "native_text" and text:
                matches = page.search_for(text)
                if matches:
                    best = min(
                        matches,
                        key=lambda rect: abs(rect.x0 - expected[0]) + abs(rect.y0 - expected[1]),
                    )
                    actual = [best.x0, best.y0, best.x1, best.y1]
                    if any(abs(a - b) > tolerance for a, b in zip(actual, expected)):
                        problems.append(
                            f"{label}: citation[{verdict.get('atomic_ref')}] bbox 超差 "
                            f"期望={expected} 实际={[round(v, 2) for v in actual]} 容差={tolerance}"
                        )

        layout = layout_document(doc)
        tables = [item for item in expect.get("tables") or [] if str(item.get("source") or "") == sid]
        for table in tables:
            if table.get("page") is None:
                continue
            page_no = int(table["page"])
            if page_no > document.page_count:
                problems.append(f"{label}: table 页号越界 {page_no}")
                continue
            matches = [item for item in layout.tables if item.page == page_no]
            if not matches:
                problems.append(f"{label}: 第 {page_no} 页应有表格（版面未产出）")
                continue
            actual_rows = sum(item.rows for item in matches)
            actual_cols = max(item.cols for item in matches)
            if int(table.get("rows") or 0) != actual_rows:
                problems.append(
                    f"{label}: table 数据行数不符 声明={table.get('rows')} 实际={actual_rows}"
                )
            if int(table.get("cols") or 0) != actual_cols:
                problems.append(f"{label}: table 列数不符 声明={table.get('cols')} 实际={actual_cols}")
            if table.get("merged") is not False:
                problems.append(f"{label}: 文本 PDF 表格不应声明 merged=true")
    finally:
        document.close()
    return problems


def _verify_docx(
    case_id: str,
    sid: str,
    doc: Mapping[str, Any],
    data: bytes,
    expect: Mapping[str, Any],
    source: Mapping[str, Any],
) -> list[str]:
    import docx

    problems: list[str] = []
    label = f"{case_id}#{sid}"
    document = docx.Document(io.BytesIO(data))
    joined = "\n".join(item.text for item in document.paragraphs if item.text.strip())
    for block in doc.get("blocks") or []:
        if block.get("kind") in ("heading", "paragraph", "note"):
            if str(block.get("text")) not in joined:
                problems.append(f"{label}: DOCX 缺少段落 {block.get('text')!r}")
    expected_tables = [block for block in doc.get("blocks") or [] if block.get("kind") == "table"]
    if len(expected_tables) != len(document.tables):
        problems.append(f"{label}: DOCX 表格数不符 {len(document.tables)} != {len(expected_tables)}")
        return problems
    for block, table in zip(expected_tables, document.tables):
        body = block.get("body") or []
        if len(table.rows) != len(body) + 1:
            problems.append(f"{label}: DOCX 表格行数不符 {len(table.rows)} != {len(body) + 1}")
        for row_index, row in enumerate(body):
            cells = [cell.text for cell in table.rows[row_index + 1].cells]
            for col_index, value in enumerate(row):
                if col_index < len(cells) and str(value) != cells[col_index]:
                    problems.append(
                        f"{label}: DOCX 单元格不符 r{row_index + 2}c{col_index + 1} {cells[col_index]!r} != {value!r}"
                    )
    # tables 预期（若有）
    surface = _text_surface(doc, data, str(source.get("render")), current_env(need_font=False))
    for table in expect.get("tables") or []:
        if str(table.get("source") or "") != sid:
            continue
        problems.append(f"{label}: docx 表格支持通过 spec 校验，不应同时声明 tables 预期")
    del surface
    return problems


def _verify_xlsx(
    case_id: str,
    sid: str,
    doc: Mapping[str, Any],
    data: bytes,
    expect: Mapping[str, Any],
    source: Mapping[str, Any],
) -> list[str]:
    import openpyxl

    problems: list[str] = []
    label = f"{case_id}#{sid}"
    workbook = openpyxl.load_workbook(io.BytesIO(data))
    sheets = list(doc.get("sheets") or [])
    if workbook.sheetnames != [str(sheet.get("title")) for sheet in sheets]:
        problems.append(
            f"{label}: sheet 名不符 {workbook.sheetnames} != {[s.get('title') for s in sheets]}"
        )
        return problems
    for sheet in sheets:
        title = str(sheet.get("title"))
        worksheet = workbook[title]
        merge_ranges = [str(item) for item in worksheet.merged_cells.ranges]
        for merge in sheet.get("merges") or []:
            if str(merge) not in merge_ranges:
                problems.append(f"{label}: 合并单元格缺失 {merge}")
        start = len(sheet.get("header_rows") or []) + 1
        for offset, row in enumerate(sheet.get("rows") or []):
            values = worksheet[start + offset]
            for col_index, value in enumerate(row.get("cells") or []):
                if value is None or value == "":
                    continue
                actual = values[col_index].value
                if actual is None:
                    problems.append(f"{label}: XLSX 单元格缺失 r{start + offset}c{col_index + 1}")
                elif str(actual) != str(value):
                    problems.append(
                        f"{label}: XLSX 单元格不符 r{start + offset}c{col_index + 1} {actual!r} != {value!r}"
                    )
        for table in expect.get("tables") or []:
            if str(table.get("source") or "") != sid or str(table.get("sheet")) != title:
                continue
            rows = list(sheet.get("rows") or [])
            cols = max(
                [len(item.get("cells") or []) for item in rows]
                + [len(row) for row in sheet.get("header_rows") or []]
                or [0]
            )
            if int(table.get("rows") or 0) != len(rows):
                problems.append(
                    f"{label}: table[{title}] 数据行数不符 声明={table.get('rows')} 实际={len(rows)}"
                )
            if int(table.get("cols") or 0) != cols:
                problems.append(f"{label}: table[{title}] 列数不符 声明={table.get('cols')} 实际={cols}")
            if bool(table.get("merged")) != bool(merge_ranges):
                problems.append(
                    f"{label}: table[{title}] merged 不符 声明={table.get('merged')} 实际={bool(merge_ranges)}"
                )
    return problems


def _verify_image(
    case_id: str,
    sid: str,
    doc: Mapping[str, Any],
    data: bytes,
    expect: Mapping[str, Any],
    env: GenerationEnv,
    tolerance_override: float | None,
) -> list[str]:
    from PIL import Image

    problems: list[str] = []
    label = f"{case_id}#{sid}"
    image = Image.open(io.BytesIO(data))
    params = doc.get("params") or {}
    width, height = int(params.get("width") or 900), int(params.get("height") or 560)
    if image.size != (width, height):
        problems.append(f"{label}: 图片尺寸不符 {image.size} != {(width, height)}")
    items = _layout_items(doc, "image")
    spans = [item for item in expect.get("spans") or [] if str(item.get("source") or "") == sid]
    for span in spans:
        text = str(span.get("text") or "")
        candidates = [item for item in items if item.text == text]
        if not candidates:
            problems.append(f"{label}: span 文本不在图片版面中: {text!r}")
            continue
        if not span.get("bbox"):
            continue
        tolerance = float(
            tolerance_override if tolerance_override is not None else (span.get("bbox_tolerance") or 2.0)
        )
        problems.extend(
            _verify_bbox_in_page(span["bbox"], (0, 0, width, height), 0.0, f"{label} span {text!r}")
        )
        actual = _raster_item_rect(candidates[0], env, supersample=1.0)
        expected = [float(value) for value in span["bbox"]]
        if any(abs(a - b) > tolerance for a, b in zip(actual, expected)):
            problems.append(
                f"{label}: span bbox 超差 期望={expected} 实际={[round(v, 2) for v in actual]} 容差={tolerance}"
            )
    surface = _text_surface(doc, data, "image", env)
    for fact in [item for item in expect.get("facts") or [] if str(item.get("source") or "") == sid]:
        span_text = str(fact.get("span_text") or "")
        if span_text and span_text not in surface.get("1", ""):
            problems.append(f"{label}: fact[{fact.get('need_id')}] 的 span_text 不在图片文本面: {span_text!r}")
    return problems


# ============================================================================
# CLI
# ============================================================================


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DocGraph 黄金集确定性样本生成器")
    parser.add_argument("--check", action="store_true", help="临时生成并比对全部 hash（不一致退出码 1）")
    parser.add_argument("--out", metavar="DIR", help="把全部 spec 产物生成到指定目录")
    parser.add_argument("--update-manifest", action="store_true", help="按实测哈希原位重写 manifest.yaml")
    parser.add_argument("--dry-run", action="store_true", help="配合 --update-manifest：只打印将要发生的改动")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)

    root = gs.golden_root()
    manifest = gs.load_manifest(root)

    if args.update_manifest:
        _text, changed, problems = update_manifest_file(root, manifest=manifest, dry_run=args.dry_run)
        for line in changed:
            print(f"[HASH] {line}")
        for line in problems:
            print(f"[ERROR] {line}")
        print(f"[UPDATE] {'dry-run ' if args.dry_run else ''}共 {len(changed)} 处 hash 变更")
        return 1 if problems else 0

    if args.out:
        artifacts, skipped = build_all_artifacts(root, manifest)
        written = write_out_tree(args.out, artifacts, manifest, root)
        for line in skipped:
            print(f"[SKIP] {line}")
        print(f"[OUT] 写出 {len(written)} 个产物到 {args.out}")
        return 0

    if args.check:
        report = check(root, manifest=manifest, verbose=not args.quiet)
        if not report.ok:
            return 1
        if report.env_mismatch:
            print(
                "[CHECK] 生成环境与 manifest 记录不一致：非位图产物已强校验，"
                "位图/字体相关产物只能 SKIP ⇒ 退出码 2（不是通过）"
            )
            return 2
        if report.skipped:
            print("[CHECK] 存在 SKIP（见上），字节门未完全执行 ⇒ 退出码 2")
            return 2
        return 0

    # 默认：生成到 tests/golden/.generated/（并同步 committed 的 spec 产物）
    artifacts, skipped = build_all_artifacts(root, manifest)
    written = write_generated_tree(root, artifacts)
    for line in skipped:
        print(f"[SKIP] {line}")
    if not args.quiet:
        print(f"[GEN] {len(written)} 个文件 -> {gs.golden_root(root) / gs.GENERATED_DIRNAME}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
