# -*- coding: utf-8 -*-
"""Task E5.2：⑤ 定向区域重读的几何与多模态通道（``targeted_vision_reader``）。

**分层**：几何用例零 DB / 零 IO（纯函数）；裁剪用例写真文件（pytest ``tmp_path``）；
PDF clip 用例用 PyMuPDF 现造一页小 PDF。**零出网、零真实 Neo4j**。

**安全闸门（必须早于任何 ``app.*`` 导入）**：独立脚本入口缺 ``_test`` DSN 时退出码 2。

覆盖（对照计划 §6 的 V 组）：区域合并与排序；margin / 上限截断记账；缺 bbox ⇒ 无区域；
页图裁剪切像素框；PDF 点按 dpi 换算；``bbox_hint`` 映射回页坐标；缺 hint ⇒ bbox 全 NULL；
逐字转写与 ``found=false`` 路径；provider 错误记码**不抛**；4 个提示词键注册齐全；
零业务词表与零网络 import；大区域收敛记账。
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parent
_BACKEND_DIR = _TEST_DIR.parent / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于任何 app.* 导入（缺 _test DSN 时独立脚本退出码 2）。
from db_safety import bind_test_database  # noqa: E402

bind_test_database()

import pytest  # noqa: E402

from app.prompt_templates import PROMPT_META, PROMPT_TEMPLATES  # noqa: E402
from app.services import evidence_ingest_service as ingest  # noqa: E402
from app.services import targeted_vision_reader as vision  # noqa: E402

CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x3000, 0x303F),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
    (0xFF00, 0xFFEF),
)


def _has_cjk(value: str) -> bool:
    return any(any(low <= ord(char) <= high for low, high in CJK_RANGES) for char in value)


class RegionLLM:
    """假 VLM：脚本化出参 + 记录消息（零网络）。"""

    model = "fake-vlm"

    def __init__(self, replies=None, *, fail: bool = False):
        self.replies = list(replies or [])
        self.fail = fail
        self.calls: list[dict] = []

    def chat_json(self, messages=None, **kwargs):
        index = len(self.calls)
        self.calls.append({"messages": messages, "kwargs": dict(kwargs)})
        if self.fail:
            raise RuntimeError("stub vlm down")
        if index < len(self.replies):
            return self.replies[index]
        return {"found": False, "text": None, "bbox_hint": None}


class _Need:
    need_key = "need.t.amount"
    semantic_query = "找出备注栏的金额与币种"
    object_scope = {"fields": ["remarks_amount"], "currency": "USD"}


def _region(
    *,
    clip: vision.Box | None = None,
    width: int = 100,
    height: int = 20,
    page_no: int = 1,
    scale: float = 1.0,
) -> vision.RenderedRegion:
    return vision.RenderedRegion(
        page_no=page_no,
        image_bytes=b"\x89PNG\r\n\x1a\nstub",
        pixel_width=width,
        pixel_height=height,
        clip=clip or vision.Box(10.0, 40.0, 200.0, 60.0),
        scale=scale,
    )


# ============================================================================
# 几何
# ============================================================================


def test_v1_box_of_and_merge_by_gap() -> None:
    """区域合并与排序：y 排序 + 间隙 ≤ 阈值合并（重叠必合并、间隙过大不合并）。"""

    assert vision.box_of([1, 2, 3, 4]) == vision.Box(1.0, 2.0, 3.0, 4.0)
    assert vision.box_of((1, 2, 3, 4)) == vision.Box(1.0, 2.0, 3.0, 4.0)
    assert vision.box_of([1, 2, 3]) is None
    assert vision.box_of("nope") is None
    assert vision.box_of([3, 2, 1, 0]) is None  # 退化框（right<=left）
    assert vision.box_of([float("nan"), 0, 1, 1]) is None
    merged, merges = vision.merge_boxes_by_gap(
        [
            vision.Box(10, 100, 200, 110),
            vision.Box(10, 50, 200, 60),
            vision.Box(10, 111, 200, 121),
            vision.Box(10, 400, 200, 410),
        ],
        gap=16.0,
    )
    assert [box.as_list() for box in merged] == [
        [10.0, 50.0, 200.0, 60.0],
        [10.0, 100.0, 200.0, 121.0],
        [10.0, 400.0, 200.0, 410.0],
    ]
    assert merges == 1
    overlaps, count = vision.merge_boxes_by_gap(
        [vision.Box(0, 10, 50, 20), vision.Box(40, 15, 90, 25)], gap=0.0
    )
    assert count == 1 and overlaps[0].as_list() == [0.0, 10.0, 90.0, 25.0]


def test_v2_expand_margin_and_clamp() -> None:
    """margin 外扩按**自身**尺寸比例，并夹回页内（页尺寸未知 ⇒ 只外扩不夹取）。"""

    expanded = vision.expand_box(
        vision.Box(10.0, 40.0, 200.0, 60.0), margin_ratio=0.015
    )
    assert expanded.left == pytest.approx(10 - 190 * 0.015)
    assert expanded.right == pytest.approx(200 + 190 * 0.015)
    assert expanded.top == pytest.approx(40 - 20 * 0.015)
    assert expanded.bottom == pytest.approx(60 + 20 * 0.015)
    clamped = vision.expand_box(
        vision.Box(0.0, 0.0, 100.0, 50.0),
        margin_ratio=0.5,
        page_width=100.0,
        page_height=50.0,
    )
    assert clamped.as_list() == [0.0, 0.0, 100.0, 50.0]
    assert vision.scale_box(vision.Box(1, 2, 3, 4), 2.0).as_list() == [2.0, 4.0, 6.0, 8.0]
    assert vision.unscale_box(vision.Box(2, 4, 6, 8), 2.0).as_list() == [1.0, 2.0, 3.0, 4.0]
    assert vision.unscale_box(vision.Box(2, 4, 6, 8), 0).as_list() == [2.0, 4.0, 6.0, 8.0]


def test_v3_converge_accounts_caps_and_area() -> None:
    """条数超上限 ⇒ 截断并记账；面积超上限 ⇒ 收敛到**含锚点的最小框**。"""

    boxes = [vision.Box(10, 40 * index, 200, 40 * index + 10) for index in range(8)]
    plan = vision.converge_regions(
        1,
        boxes,
        anchors=[vision.Box(10, 80, 200, 90)],
        page_area=600 * 800,
        max_regions=4,
        max_area_ratio=0.35,
    )
    assert len(plan.regions) == 4
    assert plan.truncated == 4
    assert "regions_truncated" in plan.notes
    assert plan.area_ratio < 0.35
    # 锚点区域必须留下（"收敛到含锚点的最小区域"）
    assert any(
        region.left <= 200 and 80 <= region.bottom and 90 >= region.top
        for region in plan.regions
    )
    big = vision.converge_regions(
        1,
        [vision.Box(0, 0, 600, 780)],
        anchors=[vision.Box(10, 100, 200, 120)],
        page_area=600 * 800,
        max_regions=4,
        max_area_ratio=0.35,
    )
    assert big.regions[0].as_list() == [10.0, 100.0, 200.0, 120.0]
    assert big.truncated == 1 and "area_converged" in big.notes
    # 没有锚点 ⇒ 无从收敛（**不伪造**收敛结果）
    no_anchor = vision.converge_regions(
        1,
        [vision.Box(0, 0, 600, 780)],
        page_area=600 * 800,
        max_regions=4,
        max_area_ratio=0.35,
    )
    assert no_anchor.regions[0].as_list() == [0.0, 0.0, 600.0, 780.0]
    assert no_anchor.truncated == 0
    assert vision.RegionPlan(1, ()).as_dict()["page"] == 1
    assert vision.union_box([]) is None


def test_v4_no_geometry_means_no_region() -> None:
    """缺 bbox / 无页 ⇒ 没有区域（绝不猜框）。"""

    assert vision.box_of([None, 1, 2, 3]) is None
    plan = vision.converge_regions(
        1, [], anchors=[], page_area=100.0, max_regions=4, max_area_ratio=0.35
    )
    assert plan.regions == ()
    assert plan.as_dict()["regions"] == []
    merged, merges = vision.merge_boxes_by_gap([], gap=1.0)
    assert merged == [] and merges == 0
    page = type("P", (), {"image_ref": None})()
    assert vision.page_image_path(page) is None
    bad = type("P", (), {"image_ref": "../escape.png"})()
    assert vision.page_image_path(bad) is None
    absolute = type("P", (), {"image_ref": "/etc/passwd"})()
    assert vision.page_image_path(absolute) is None


# ============================================================================
# 裁剪：页图（PIL）与 PDF clip
# ============================================================================


def test_v5_page_image_crop_uses_pixel_box(tmp_path: Path, monkeypatch) -> None:
    """页图裁剪切**像素框**；``pdf_points`` 页按页记录 dpi 换算。"""

    from PIL import Image

    monkeypatch.setattr(ingest, "evidence_upload_root", lambda: tmp_path)
    Image.new("RGB", (600, 800), "white").save(tmp_path / "page.png")
    page = type(
        "P",
        (),
        {
            "page_no": 1,
            "image_ref": "page.png",
            "render_kind": "raster",
            "quality": {"unit": "image_pixels"},
            "width": 600.0,
            "height": 800.0,
            "coord_space": "absolute",
        },
    )()
    assert vision.page_image_path(page) == tmp_path / "page.png"
    cropped = vision.crop_page_image(
        tmp_path / "page.png", vision.Box(10.0, 20.0, 110.0, 60.0), scale=1.0
    )
    assert cropped is not None
    data, width, height, actual = cropped
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    assert (width, height) == (100, 40)
    assert actual.as_list() == [10.0, 20.0, 110.0, 60.0]
    # 越界 ⇒ 夹回图内
    clamped = vision.crop_page_image(
        tmp_path / "page.png", vision.Box(-50.0, -50.0, 700.0, 900.0), scale=1.0
    )
    assert clamped is not None and (clamped[1], clamped[2]) == (600, 800)
    # 空框 / 文件不存在 ⇒ None（调用方记 geometry_unavailable）
    assert vision.crop_page_image(tmp_path / "page.png", vision.Box(5, 5, 5, 9)) is None
    assert vision.crop_page_image(tmp_path / "missing.png", vision.Box(0, 0, 5, 5)) is None
    # ``pdf_points`` 页：页图是按 200dpi 渲染的 ⇒ scale = 200/72
    points_page = type(
        "P",
        (),
        {
            "page_no": 1,
            "image_ref": "page.png",
            "render_kind": "raster",
            "quality": {"unit": "pdf_points", "dpi": 200},
            "width": 612.0,
            "height": 792.0,
            "coord_space": "absolute",
        },
    )()
    from app.services import evidence_retriever as retriever

    scale, unit = retriever._page_unit_scale(points_page)
    assert unit == "pdf_points"
    assert scale == pytest.approx(200 / 72)
    scaled = vision.crop_page_image(
        tmp_path / "page.png", vision.Box(0.0, 0.0, 72.0, 72.0), scale=scale
    )
    assert scaled is not None
    assert (scaled[1], scaled[2]) == pytest.approx((200.0, 200.0), abs=1.0)
    assert scaled[3].width == pytest.approx(72.0, abs=0.5)  # 回写的是页坐标


def test_v6_pdf_region_render_uses_clip_and_dpi(tmp_path: Path) -> None:
    """PDF 按 dpi + clip 渲染指定区域；页不存在 / 空框 / 非点坐标 ⇒ ``None``/``ValueError``。"""

    import fitz

    pdf_path = tmp_path / "sample.pdf"
    document = fitz.open()
    page = document.new_page(width=300.0, height=200.0)
    page.insert_text((50, 100), "USD 1,234.50")
    document.save(str(pdf_path))
    document.close()

    region = vision.render_page_region(
        pdf_path, 1, [40.0, 80.0, 140.0, 110.0], dpi=300
    )
    assert region is not None
    assert region.source == "pdf_clip"
    assert region.clip.as_list() == [40.0, 80.0, 140.0, 110.0]
    # 100pt × 30pt @300dpi ⇒ 约 417 × 125 像素
    assert region.pixel_width == pytest.approx(100 * 300 / 72, abs=2)
    assert region.pixel_height == pytest.approx(30 * 300 / 72, abs=2)
    assert region.scale == pytest.approx(300 / 72)
    assert region.page_width == pytest.approx(300.0)
    assert region.image_bytes[:8] == b"\x89PNG\r\n\x1a\n"
    assert vision.render_page_region(pdf_path, 2, [1.0, 1.0, 10.0, 10.0]) is None
    assert vision.render_page_region(pdf_path, 1, [10.0, 10.0, 10.0, 20.0]) is None
    assert vision.render_page_region(pdf_path, 1, "nope") is None
    # 裁剪框超出页面 ⇒ 夹回页内（不是 None）
    clamped = vision.render_page_region(pdf_path, 1, [-50.0, -50.0, 500.0, 500.0])
    assert clamped is not None
    assert clamped.clip.as_list() == [0.0, 0.0, 300.0, 200.0]
    # **``Box`` 与 ``[l,t,r,b]`` 必须同解**（调用方常持有 Box；只收 list 会让 PDF 裁剪在生产上死掉）
    via_box = vision.render_page_region(
        pdf_path, 1, vision.Box(40.0, 80.0, 140.0, 110.0), dpi=300
    )
    assert via_box is not None
    assert (via_box.pixel_width, via_box.pixel_height) == (
        region.pixel_width,
        region.pixel_height,
    )
    assert via_box.clip.as_list() == region.clip.as_list()
    assert via_box.image_bytes == region.image_bytes
    # 本入口只认**页坐标（PDF 点）**：单位换算在调用方（见 ``_page_unit_scale``），
    # 所以这里没有 unit 参数（传了会 TypeError —— 防止"以为它会换算"的误用）
    with pytest.raises(TypeError):
        vision.render_page_region(pdf_path, 1, [1.0, 1.0, 10.0, 10.0], unit="image_pixels")
    assert "unit" not in vision.render_page_region.__code__.co_varnames


def test_v7_bbox_hint_maps_back_to_page_coordinates() -> None:
    """``bbox_hint``（裁剪图像素）线性映射回页坐标；退化/越界 ⇒ ``None``（不伪造）。"""

    region = _region(clip=vision.Box(100.0, 200.0, 300.0, 240.0), width=200, height=40)
    mapped = vision.map_hint_to_page([0, 0, 100, 20], region)
    assert mapped is not None
    assert mapped.as_list() == [100.0, 200.0, 200.0, 220.0]
    # 已经算好的 Box 也接受（``read_region`` 返回的就是 Box）
    assert vision.map_hint_to_page(vision.Box(0, 0, 100, 20), region) == mapped
    # 越界部分先夹回裁剪图内
    clamped = vision.map_hint_to_page([-10, -10, 999, 999], region)
    assert clamped is not None and clamped.as_list() == [100.0, 200.0, 300.0, 240.0]
    assert vision.map_hint_to_page([200, 0, 400, 20], region) is None  # 完全在框外
    assert vision.map_hint_to_page(None, region) is None
    assert vision.map_hint_to_page([5, 5, 5, 9], region) is None
    zero = vision.RenderedRegion(
        page_no=1, image_bytes=b"", pixel_width=0, pixel_height=0, clip=vision.Box(0, 0, 1, 1)
    )
    assert vision.map_hint_to_page([0, 0, 1, 1], zero) is None


# ============================================================================
# VLM 读点
# ============================================================================


def test_v8_read_region_transcribes_verbatim_and_reports_cost() -> None:
    """逐字转写 + ``found=false`` 路径 + 图片随提示词发出 + 成本计数（零网络）。"""

    llm = RegionLLM(
        replies=[
            {"found": True, "text": "备注：共计美元 USD 1,234.50", "bbox_hint": [1, 1, 40, 12]}
        ]
    )
    result = vision.read_region(llm, need=_Need(), region=_region())
    assert result.error_code is None
    assert result.found is True
    assert result.text == "备注：共计美元 USD 1,234.50"  # 逐字，未归一化
    assert result.bbox_hint == vision.Box(1.0, 1.0, 40.0, 12.0)
    assert (result.vlm_calls, result.images, result.image_pixels) == (1, 1, 2000)
    assert result.prompt_chars > 0 and result.response_chars > 0
    assert set(result.as_stats()) >= {"found", "vlm_calls", "images", "image_pixels"}
    messages = llm.calls[0]["messages"]
    assert messages[0]["role"] == "system"
    parts = messages[1]["content"]
    assert parts[1]["type"] == "image_url"
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert "USD 1,234.50" not in str(parts[0]["text"])  # 提示词里不预置答案
    # found=false 是合法结论（这一小块没有目标信息）
    quiet = vision.read_region(RegionLLM(), need=_Need(), region=_region())
    assert quiet.found is False and quiet.text == "" and quiet.error_code is None
    # 没有 llm ⇒ 记码但不抛
    unavailable = vision.read_region(None, need=_Need(), region=_region())
    assert unavailable.error_code == "llm_unavailable"
    assert unavailable.as_stats()["error_code"] == "llm_unavailable"


def test_v9_read_region_records_provider_errors_without_raising() -> None:
    """provider 错误只记码；非法出参（多键 / 非布尔 / 空文本）一律无效，**绝不编造值**。"""

    assert vision.read_region(RegionLLM(fail=True), need=_Need(), region=_region()).error_code == (
        "llm_unavailable"
    )
    unknown = vision.read_region(
        RegionLLM(replies=[{"found": True, "text": "x", "bbox_hint": None, "score": 0.9}]),
        need=_Need(),
        region=_region(),
    )
    assert unknown.error_code == "llm_invalid_response"
    assert "unexpected_keys" in unknown.notes
    assert unknown.text == ""
    not_bool = vision.read_region(
        RegionLLM(replies=[{"found": "yes", "text": "x", "bbox_hint": None}]),
        need=_Need(),
        region=_region(),
    )
    assert not_bool.error_code == "llm_invalid_response"
    empty = vision.read_region(
        RegionLLM(replies=[{"found": True, "text": "   ", "bbox_hint": None}]),
        need=_Need(),
        region=_region(),
    )
    assert empty.error_code == "llm_invalid_response"
    assert empty.found is False and empty.text == ""
    not_mapping = vision.read_region(
        RegionLLM(replies=[["not", "a", "mapping"]]), need=_Need(), region=_region()
    )
    assert not_mapping.error_code == "llm_invalid_response"
    assert set(vision.REGION_ERROR_CODES) == {
        "llm_unavailable",
        "llm_invalid_response",
        "image_unavailable",
        "region_render_failed",
    }
    assert vision.REGION_RESPONSE_KEYS == ("found", "text", "bbox_hint")
    assert vision.REGION_DPI == 300
    assert vision.VLM_MAX_TOKENS == 4096


def test_v10_prompt_keys_are_registered_and_render() -> None:
    """4 个提示词键注册齐全；用户模板占位符渲染不抛（缺占位符渲染为空串）。"""

    for key in (
        "evidence_retriever.recall.system",
        "evidence_retriever.recall.user",
        "evidence_retriever.region.system",
        "evidence_retriever.region.user",
    ):
        assert key in PROMPT_TEMPLATES and key in PROMPT_META
        assert PROMPT_META[key]["label"] and PROMPT_META[key]["group"] == "证据检索"
    assert vision.REGION_PROMPT_KEYS == (
        "evidence_retriever.region.system",
        "evidence_retriever.region.user",
    )
    assert PROMPT_TEMPLATES[vision.REGION_USER_KEY].format_map(
        {"need_key": "n", "semantic_query": "q", "fields": "f", "page": 1}
    )
    # 系统提示词的硬约束必须写死在默认模板里（不是靠调用方拼）
    system_text = PROMPT_TEMPLATES[vision.REGION_SYSTEM_KEY]
    assert "found" in system_text and "bbox_hint" in system_text
    assert "逐字" in system_text


def test_v11_zero_business_vocabulary_and_zero_network_imports() -> None:
    """零业务词表（判定函数）与零网络 import；**植入探针反证守卫有牙齿**。"""

    path = Path(vision.__file__)
    assert _cjk_literals(path) == []
    banned = ("requests", "httpx", "aiohttp", "openai", "neo4j", "urllib", "socket")
    offenders = [
        name for name in _imported_modules(path) if any(bad in name for bad in banned)
    ]
    assert offenders == [], offenders
    # 只允许这两条延迟导入（真裁剪 / 真渲染时才 import）
    lazy = _lazy_import_modules(path)
    assert set(lazy) <= {"PIL", "fitz", "io"}
    probe = _TEST_DIR / "_e52_vision_probe.py"
    probe.write_text(
        "# -*- coding: utf-8 -*-\n"
        "import requests\n"
        "def crop_page_image(path, box):\n"
        "    if box.width > 0 and path.name == '共计美元':\n"
        "        return None\n"
        "    return path\n",
        encoding="utf-8",
    )
    try:
        # 审查者的探针形态：词表放进 ``crop_page_image``（白名单之外）也必须被抓
        assert "共计美元" in _cjk_literals(probe)
        assert _cjk_literals(Path(vision.__file__)) == []
        assert any("requests" in name for name in _imported_modules(probe))
    finally:
        probe.unlink(missing_ok=True)


def test_v12_region_result_stats_are_structural() -> None:
    """成本事实只放结构化字段（无思维链 / 无价格）。"""

    result = vision.RegionReadResult(
        found=True, text="x", vlm_calls=1, images=1, image_pixels=10, prompt_chars=40
    )
    payload = result.as_stats()
    assert set(payload) == {
        "found",
        "vlm_calls",
        "images",
        "image_pixels",
        "prompt_chars",
        "response_chars",
    }
    assert all(
        banned not in key for key in payload for banned in ("price", "usd", "cost", "vendor")
    )
    assert "text" not in payload  # 原文只进证据行，不进面向运维的 stats


# ============================================================================
# 守卫辅助（AST）
# ============================================================================


def _docstrings(tree: ast.AST) -> set[str]:
    values: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc:
                values.add(doc)
    return values


def _diagnostic_literals(node: ast.AST) -> set[int]:
    """``logger.*(...)`` 与 ``raise`` 里的字符串是诊断信息，不是"判定词表"。"""

    skip: set[int] = set()
    for inner in ast.walk(node):
        if (
            isinstance(inner, ast.Call)
            and isinstance(inner.func, ast.Attribute)
            and isinstance(inner.func.value, ast.Name)
            and inner.func.value.id == "logger"
        ):
            for argument in inner.args:
                if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                    skip.add(id(argument))
        if isinstance(inner, ast.Raise):
            for argument in ast.walk(inner):
                if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                    skip.add(id(argument))
    return skip


def _cjk_literals(path: Path) -> list[str]:
    """业务词表守卫：**全部函数体**（不限白名单）+ 模块级/类级字符串表。"""

    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = _docstrings(tree)
    skipped = _diagnostic_literals(tree)
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in docstrings or id(node) in skipped:
                continue
            if _has_cjk(node.value):
                out.append(node.value)
    return out


def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    return names


def _lazy_import_modules(path: Path) -> list[str]:
    """函数体内的 import（延迟导入白名单用）。"""

    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for inner in ast.walk(node):
                if isinstance(inner, ast.Import):
                    names.extend(alias.name for alias in inner.names)
                elif isinstance(inner, ast.ImportFrom) and inner.module:
                    names.append(inner.module)
    return sorted(set(names))
