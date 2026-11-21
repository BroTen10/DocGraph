# -*- coding: utf-8 -*-
"""Task E2.2：文档级 Clause Map 与来源覆盖门测试（零 DB、零网络、零真实 LLM）。

两种运行方式都支持（照抄 ``tests/rule_ir/test_validators.py`` 的独立入口约定）：

    env -u TEST_DATABASE_URL backend/.venv/bin/python tests/test_rule_clause_mapper.py
    backend/.venv/bin/python -m pytest tests/test_rule_clause_mapper.py -q

为什么必须自带独立入口：``tests/conftest.py`` 在缺 ``TEST_DATABASE_URL``（或 DSN 不以
``_test`` 结尾）时会 ``pytest.exit(2)``；直接 ``python tests/test_rule_clause_mapper.py``
不加载 conftest，因此本文件自带 ``_bootstrap()`` + ``main()`` + ``_discover()``。

语料来源（**不得在测试里另抄一份业务数据**）：

1. **E0.2 黄金集**：``tests/golden/manifest.yaml`` 的 ``sources[].blocks[]``（locator /
   ``text_sha256`` / ``destination`` / ``duplicate_of``）与 ``expect.source_coverage`` ——
   硬验收锚点；块正文一律由黄金集自己的 ``golden_schema.block_text``（或 spec 单元格）
   抽取复算，测试不复制正文；
2. **E1.3 影子口径**：与 ``rule_import_service._compute_source_coverage`` 的对账（用例 ㉘）；
3. 其余 fixture（docx / 假 pdf page / 小 xlsx）在测试内就地构造，领域中立。

用例编号与 ``/tmp/docgraph-e22-plan.md`` §8 一一对应。
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
import traceback
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
_GOLDEN_DIR = _TEST_DIR / "golden"


def _bootstrap() -> None:
    for _candidate in (str(_BACKEND_DIR), str(_TEST_DIR), str(_GOLDEN_DIR)):
        if _candidate not in sys.path:
            sys.path.insert(0, _candidate)


_bootstrap()

import golden_schema as gs  # noqa: E402  （E0.2：唯一预期真相源）
from pydantic import ValidationError  # noqa: E402

from app.llm_client import ERROR_INVALID_RESPONSE, ERROR_RETRYABLE, LLMError  # noqa: E402
from app.rule_ir import SOURCE_REF_KEYS  # noqa: E402
from app.schemas.rule_clause import (  # noqa: E402
    BlockClassification,
    ClauseMap,
    ClauseMapResult,
    SourceBlock,
)
from app.services import rule_clause_mapper as mapper  # noqa: E402
from app.services import rule_document_import_service as doc_import  # noqa: E402
from app.services import rule_import_service as legacy_import  # noqa: E402
from app.services import rule_source_blocks as rsb  # noqa: E402
from app.services.rule_lifecycle_hash import (  # noqa: E402
    compute_finding_fingerprint,
    hash_artifact_bytes,
    hash_text_block,
)
from app.services.rule_shadow_adapter import LIFECYCLE_MODE_KEY, resolve_shadow_mode  # noqa: E402


# ============================================================================
# 工具：黄金集 / 临时文件 / 假 page
# ============================================================================


def _cases() -> dict[str, dict[str, Any]]:
    return {str(case["id"]): case for case in gs.load_manifest()["cases"]}


def _rule_document_sources(case: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [s for s in case["sources"] if str(s.get("role")) == "rule_document"]


def _case(case_id: str) -> dict[str, Any]:
    return _cases()[case_id]


def _source(case_id: str, source_id: str) -> dict[str, Any]:
    for source in _case(case_id)["sources"]:
        if str(source["id"]) == source_id:
            return source
    raise AssertionError(f"黄金集缺少 source: {case_id}/{source_id}")


def _artifact_path(source: Mapping[str, Any]) -> Path:
    return _REPO_ROOT / str(source["artifact_path"])


def _material(source: Mapping[str, Any]) -> Any:
    path = _artifact_path(source)
    return doc_import.extract_block_material(str(path), path.name)


def _content_hash(source: Mapping[str, Any]) -> str:
    """``source`` = artifact 内容哈希（Q1：零 DB 可复现，与黄金集 artifact_sha256 对应）。"""

    return hash_artifact_bytes(_artifact_path(source).read_bytes())


def _build_blocks(source: Mapping[str, Any]) -> list[SourceBlock]:
    material = _material(source)
    blocks = rsb.build_source_blocks(material.materials, source=_content_hash(source))
    return rsb.detect_duplicate_blocks(blocks)


def _golden_block_pairs(source: Mapping[str, Any]) -> list[tuple[str, str]]:
    return [(str(b["locator"]), str(b["text_sha256"])) for b in source["blocks"]]


def _write_xlsx(rows: list[list[Any]], merges: list[str] | None = None, title: str = "规则") -> Path:
    from openpyxl import Workbook

    fd, path = tempfile.mkstemp(suffix=".xlsx")
    os.close(fd)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = title
    for row in rows:
        sheet.append(row)
    for cell_range in merges or []:
        sheet.merge_cells(cell_range)
    workbook.save(path)
    workbook.close()
    return Path(path)


def _write_docx() -> Path:
    from docx import Document as DocxDocument

    fd, path = tempfile.mkstemp(suffix=".docx")
    os.close(fd)
    document = DocxDocument()
    document.add_paragraph("alpha 文档标题")
    document.add_paragraph("")
    document.add_paragraph("alpha 规则一：金额应一致")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "编号"
    table.cell(0, 1).text = "要求"
    table.cell(1, 0).text = "1"
    table.cell(1, 1).text = "beta 必须签字"
    document.save(path)
    return Path(path)


class _FakeLine:
    """假 pdf 文本行（pdfplumber ``extract_text_lines`` 的形状子集）。"""

    def __init__(self, text: str, x0: float, top: float, x1: float, bottom: float) -> None:
        self._payload = {"text": text, "x0": x0, "top": top, "x1": x1, "bottom": bottom}

    def get(self, key: str, default: Any = None) -> Any:
        return self._payload.get(key, default)


class _FakeTable:
    def __init__(self, bboxes: list[tuple[float, float, float, float]]) -> None:
        self.rows = [type("_Row", (), {"cells": [bbox]})() for bbox in bboxes]


class _FakePage:
    """假 pdf 页：只暴露 ``extract_text_lines`` / ``extract_tables`` / ``find_tables``。"""

    def __init__(
        self,
        lines: list[tuple[str, tuple[float, float, float, float]]],
        tables: list[list[list[str]]] | None = None,
        table_bboxes: list[list[tuple[float, float, float, float]]] | None = None,
    ) -> None:
        self._lines = [_FakeLine(text, *bbox) for text, bbox in lines]
        self._tables = tables or []
        self._table_bboxes = table_bboxes or []

    def extract_text_lines(self) -> list[_FakeLine]:
        return list(self._lines)

    def extract_tables(self) -> list[list[list[str]]]:
        return [list(table) for table in self._tables]

    def find_tables(self) -> list[_FakeTable]:
        return [_FakeTable(bboxes) for bboxes in self._table_bboxes]


def _cleanup(path: Path) -> None:
    try:
        path.unlink()
    except OSError:  # pragma: no cover
        pass


def _material_by_locator(material: Any) -> dict[str, Any]:
    return {item.locator: item for item in material.materials}


def _spec_row_cells(source: Mapping[str, Any], locator: str) -> list[Any]:
    """按 ``xlsx:{sheet}!r{row}`` 从 spec 取原始单元格（比对拼接口径，不复制正文）。"""

    sheet_title, _, row_id = locator.removeprefix("xlsx:").partition("!")
    spec = gs.source_spec_doc(source, _GOLDEN_DIR)
    for sheet in spec.get("sheets") or []:
        if str(sheet.get("title")) != sheet_title:
            continue
        for row in sheet.get("rows") or []:
            if str(row.get("id")) == row_id:
                return list(row.get("cells") or [])
    raise AssertionError(f"spec 未命中: {locator}")


# ============================================================================
# A 组：建块 / 稳定性 / 黄金集
# ============================================================================


def test_case01_markdown_blocks_match_golden_locators_and_hashes() -> None:
    """① md 块与 golden locator/hash 全等；H1 不进块且计一次。"""

    md_sources = [
        (case_id, source)
        for case_id, case in _cases().items()
        for source in _rule_document_sources(case)
        if str(source.get("render")) == "markdown"
    ]
    assert len(md_sources) == 4
    for case_id, source in md_sources:
        material = _material(source)
        assert material.excluded_title_lines == 1, case_id
        blocks = _build_blocks(source)
        assert [(b.locator, b.text_sha256) for b in blocks] == _golden_block_pairs(source), case_id
        for block in blocks:
            assert not block.text.startswith("# "), block.locator
        assert blocks[0].locator.startswith("md:L3-"), case_id
        assert all(block.line_start and block.line_end for block in blocks)
        assert all(block.kind in ("section", "paragraph") for block in blocks)
        for block, golden in zip(blocks, source["blocks"]):
            assert block.text == gs.block_text(source, golden), block.locator
            assert block.text == gs.canonical_text(block.text)
            assert block.text_sha256 == hash_text_block(block.text)


def test_case02_xlsx_blocks_match_golden_locators_and_hashes() -> None:
    """② xlsx 12 块全等（数据行 4-11/4-7），块文本 = 表头顺序拼接的单元格值。"""

    source = _source("rule.edge.cases", "src.edge.rules.xlsx")
    material = _material(source)
    blocks = _build_blocks(source)

    assert [(b.sheet, b.row) for b in blocks] == [
        ("规则清单", 4), ("规则清单", 5), ("规则清单", 6), ("规则清单", 7),
        ("规则清单", 8), ("规则清单", 9), ("规则清单", 10), ("规则清单", 11),
        ("规则副本", 4), ("规则副本", 5), ("规则副本", 6), ("规则副本", 7),
    ]
    assert [(b.locator, b.text_sha256) for b in blocks] == _golden_block_pairs(source)
    assert [b.kind for b in blocks] == ["table_row"] * 12
    sheets_meta = {item["sheet"]: item for item in material.metadata["sheets"]}
    assert sheets_meta["规则清单"]["header_rows"] == [2, 3]
    assert sheets_meta["规则清单"]["banner_rows"] == [1]
    assert sheets_meta["规则清单"]["headers"] == [
        "序号", "规则内容/条款", "规则内容/阈值/对象", "例外",
    ]
    assert sheets_meta["规则清单"]["source_row_count"] == 8
    assert sheets_meta["规则副本"]["source_row_count"] == 4
    # 与 spec 原始单元格独立对账（不复制正文）
    for block, golden in zip(blocks, source["blocks"]):
        cells = _spec_row_cells(source, golden["locator"])
        expected = " | ".join("" if cell is None else str(cell) for cell in cells)
        assert block.text == gs.canonical_text(expected), block.locator
        assert block.text_sha256 == hash_text_block(block.text)


def test_case03_banner_and_sub_header_rows_are_not_data_rows() -> None:
    """③ 横幅行与子表头行都不是数据行（``excluded_header_rows == 6``）。"""

    source = _source("rule.edge.cases", "src.edge.rules.xlsx")
    material = _material(source)
    blocks = _build_blocks(source)
    # 两张表各 1 行横幅 + 2 行表头（A2:A3 / B2:C2 / D2:D3 多级表头）
    assert material.excluded_header_rows == 6
    assert 3 not in [b.row for b in blocks]
    assert all("边界情形规则清单" not in b.text for b in blocks)
    assert all("序号" not in b.text.split(" | ")[1:] for b in blocks)
    # 旧链路（未修正）确实会把 r3 当数据行 —— 新路径与它的差异可复算
    legacy = doc_import.extract_document_from_file(
        str(_artifact_path(source)), "edge_rules.xlsx"
    )
    legacy_refs = {row["source_ref"] for row in legacy.source_rows}
    assert {"规则清单!3", "规则副本!3"}.issubset(legacy_refs)
    assert len(legacy_refs) == len(blocks) + 2


def test_case04_block_ids_are_stable_across_builds() -> None:
    """④ block id / 顺序 / 内容两次构建完全稳定（Q10：同字节 + 同提取器 ⇒ 同 id）。"""

    for case in _cases().values():
        for source in _rule_document_sources(case):
            first = _build_blocks(source)
            second = _build_blocks(source)
            assert [b.model_dump() for b in first] == [b.model_dump() for b in second]
            assert [b.id for b in first] == [f"b{i}" for i in range(1, len(first) + 1)]


def test_case05_block_building_never_touches_llm_or_database() -> None:
    """⑤ 建块层不 import LLM / 不取数据库连接（AST 扫描 + 子进程隔离取证）。

    依赖面如实声明：经 ``schemas.rule_clause`` 的词表常量会**间接加载** ``sqlalchemy`` /
    ``app.database``（``create_engine`` 惰性），因此本用例断言的是"**不建连接、不触库**"，
    而不是"零 DB 依赖"。
    """

    module_path = _BACKEND_DIR / "app" / "services" / "rule_source_blocks.py"
    tree = ast.parse(module_path.read_text(encoding="utf-8"), filename=str(module_path))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.append(("." * node.level) + (node.module or ""))
    forbidden = ("llm", "openai", "requests", "httpx", "sqlalchemy", "database", "session")
    for name in imported:
        assert not any(token in name.lower() for token in forbidden), name

    code = (
        "import sys\n"
        f"sys.path.insert(0, {str(_BACKEND_DIR)!r})\n"
        "from app.services import rule_source_blocks as m\n"
        "from app.database import engine\n"
        "assert 'app.llm_client' not in sys.modules, 'C1 不得 import LLM 客户端'\n"
        "assert 'openai' not in sys.modules, 'C1 不得 import openai'\n"
        "assert any(m.startswith('sqlalchemy') for m in sys.modules), "
        "'如实声明：词表常量会间接加载 sqlalchemy（不建连接）'\n"
        "assert 'app.database' in sys.modules, '如实声明：app.database 会被间接加载（惰性引擎）'\n"
        "checked_out = getattr(engine.pool, 'checkedout', lambda: 0)()\n"
        "assert checked_out == 0, f'C1 不得取用数据库连接: {checked_out}'\n"
        "assert m.build_source_blocks and m.compute_source_coverage\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "TEST_DATABASE_URL")}
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, env=env, cwd=str(_REPO_ROOT)
    )
    assert proc.returncode == 0, proc.stderr


def test_case06_docx_paragraphs_and_table_rows_get_locators() -> None:
    """⑥ docx 段落 / 表格定位符与坐标。"""

    path = _write_docx()
    try:
        material = doc_import.extract_block_material(str(path), "rules.docx")
        by_locator = _material_by_locator(material)
        assert "docx:para1" in by_locator
        assert "docx:para3" in by_locator
        assert "docx:para2" not in by_locator  # 空段落不产出块
        assert by_locator["docx:para1"].kind == "docx_paragraph"
        assert by_locator["docx:para3"].paragraph == 3
        assert by_locator["docx:para3"].text == "alpha 规则一：金额应一致"
        row = by_locator["docx:table1!r2"]
        assert row.kind == "docx_table_row"
        assert (row.table_index, row.row) == (1, 2)
        assert row.text == "1 | beta 必须签字"
        assert [item.locator for item in material.materials] == [
            "docx:para1", "docx:para3", "docx:table1!r1", "docx:table1!r2",
        ]
    finally:
        _cleanup(path)


def test_case07_pdf_pages_bbox_and_duplicate_table_rows() -> None:
    """⑦ pdf 页序 / bbox / 页文本与表格重复 → duplicate_of（假 page，Q9）。"""

    pages = [
        _FakePage(
            lines=[("alpha 页一正文", (10.0, 20.0, 120.0, 32.0))],
            tables=[[["alpha 页一正文"], ["beta", "gamma"]]],
            table_bboxes=[[(10.0, 20.0, 120.0, 32.0), (10.0, 36.0, 140.0, 48.0)]],
        ),
        _FakePage(lines=[("gamma 页二正文", (5.0, 8.0, 90.0, 18.0))]),
    ]
    items = doc_import.pdf_block_material_from_pages(pages)
    assert [item.locator for item in items] == [
        "pdf:p1#L1", "pdf:p1#t1", "pdf:p1#t2", "pdf:p2#L1",
    ]
    line = items[0]
    assert (line.kind, line.page, line.line_start, line.line_end) == ("page_line", 1, 1, 1)
    assert line.bbox == (10.0, 20.0, 120.0, 32.0)
    table_row = items[1]
    assert (table_row.kind, table_row.page, table_row.table_index, table_row.row) == (
        "page_table_row", 1, 1, 1,
    )
    assert table_row.bbox == (10.0, 20.0, 120.0, 32.0)
    assert items[2].text == "beta | gamma" and items[2].row == 2
    assert items[2].bbox == (10.0, 36.0, 140.0, 48.0)
    assert items[3].page == 2 and items[3].bbox == (5.0, 8.0, 90.0, 18.0)

    blocks = rsb.detect_duplicate_blocks(rsb.build_source_blocks(items, source="pdf:fake"))
    assert [b.id for b in blocks] == ["b1", "b2", "b3", "b4"]
    # 表格行与页面文本同内容 → 后者是 duplicate，但不静默丢弃（仍计入块数）
    assert blocks[0].duplicate_of is None
    assert blocks[1].duplicate_of == "b1"
    assert blocks[1].text_sha256 == blocks[0].text_sha256
    assert blocks[2].duplicate_of is None and blocks[3].duplicate_of is None
    assert rsb.compute_source_coverage(blocks, source="pdf:fake").blocks_total == 4


# ============================================================================
# B 组：合并单元格 / 重复块
# ============================================================================


def test_case08_vertical_merge_expands_to_every_row_without_duplicate() -> None:
    """⑧ 纵向合并展开到每行、记录 merged_from，且不判成重复块。"""

    path = _write_xlsx(
        [
            ["文件类型", "业务条件", "规则描述"],
            ["报关单", "出口", "alpha 金额应一致"],
            [None, None, "beta 日期不得晚于合同日期"],
        ],
        merges=["A2:A3", "B2:B3"],
    )
    try:
        material = doc_import.extract_block_material(str(path), "rules.xlsx")
        assert [item.row for item in material.materials] == [2, 3]
        assert material.materials[1].merged_from == {"文件类型": "A2", "业务条件": "B2"}
        assert material.materials[1].text == "报关单 | 出口 | beta 日期不得晚于合同日期"
        blocks = rsb.detect_duplicate_blocks(
            rsb.build_source_blocks(material.materials, source="sha:merge")
        )
        assert all(block.duplicate_of is None for block in blocks)
        assert len(blocks) == 2
    finally:
        _cleanup(path)


def test_case09_duplicate_sheet_is_marked_and_still_counted() -> None:
    """⑨ 重复工作表标 duplicate_of 且仍计入 blocks_total（黄金集 12 块）。"""

    source = _source("rule.edge.cases", "src.edge.rules.xlsx")
    blocks = _build_blocks(source)
    golden_by_locator = {str(b["locator"]): b for b in source["blocks"]}
    duplicates = [b for b in blocks if b.duplicate_of]
    assert [b.locator for b in duplicates] == [
        "xlsx:规则副本!r4", "xlsx:规则副本!r5", "xlsx:规则副本!r6", "xlsx:规则副本!r7",
    ]
    assert [b.duplicate_of for b in duplicates] == ["b1", "b2", "b3", "b4"]
    assert [blocks[int(b.duplicate_of[1:]) - 1].locator for b in duplicates] == [
        "xlsx:规则清单!r4", "xlsx:规则清单!r5", "xlsx:规则清单!r6", "xlsx:规则清单!r7",
    ]
    for block in blocks:
        expected = golden_by_locator[block.locator].get("duplicate_of")
        assert (block.duplicate_of is not None) == bool(expected), block.locator
    coverage = rsb.compute_source_coverage(blocks, source="sha:x")
    assert coverage.blocks_total == len(blocks) == 12
    assert len(coverage.duplicate_blocks) == 4


def test_case10_duplicate_is_decided_by_canonical_hash_only() -> None:
    """⑩ 重复只按 canonical 文本哈希判定：行尾空白算重复，改标点不算。"""

    materials = [
        rsb.BlockMaterialItem(kind="paragraph", locator="md:L1-L1", text="alpha 金额应一致"),
        rsb.BlockMaterialItem(kind="paragraph", locator="md:L3-L3", text="alpha 金额应一致   "),
        rsb.BlockMaterialItem(kind="paragraph", locator="md:L5-L5", text="alpha 金额应一致。"),
    ]
    blocks = rsb.detect_duplicate_blocks(rsb.build_source_blocks(materials, source="sha:canon"))
    assert blocks[0].duplicate_of is None
    assert blocks[1].duplicate_of == "b1"
    assert blocks[2].duplicate_of is None


def test_case11_partial_overlap_is_not_duplicate() -> None:
    """⑪ 部分重叠不算重复（不同哈希一律不是重复块）。"""

    materials = [
        rsb.BlockMaterialItem(
            kind="paragraph", locator="md:L1-L2", text="alpha 金额应一致\nbeta 日期应一致"
        ),
        rsb.BlockMaterialItem(kind="paragraph", locator="md:L4-L4", text="alpha 金额应一致"),
    ]
    blocks = rsb.detect_duplicate_blocks(rsb.build_source_blocks(materials, source="sha:partial"))
    assert [b.duplicate_of for b in blocks] == [None, None]


# ============================================================================
# E 组：覆盖率 / 发布门
# ============================================================================


def _golden_coverage_inputs(
    case_id: str,
) -> tuple[dict[str, list[SourceBlock]], dict[str, str], set[str]]:
    """把黄金集的块与原子规则引用折成本引擎的输入（**按文档顺序位置对账**）。

    返回 ``(blocks_by_source_hash, source_hash_by_id, referenced_keys)``：
    块由真实提取产物构造（locator 必须与黄金集逐个相等），destination / duplicate_of 由
    黄金集数据回填；``referenced_keys`` 用 E2.2 的 ``{source}#{block}`` 形态。
    """

    case = _case(case_id)
    blocks_by_source: dict[str, list[SourceBlock]] = {}
    source_hash_by_id: dict[str, str] = {}
    referenced: set[str] = set()
    for source in _rule_document_sources(case):
        source_id = str(source["id"])
        source_hash = _content_hash(source)
        source_hash_by_id[source_id] = source_hash
        golden_blocks = source["blocks"]
        extracted = rsb.detect_duplicate_blocks(
            rsb.build_source_blocks(_material(source).materials, source=source_hash)
        )
        assert len(extracted) == len(golden_blocks), source_id
        golden_to_ours: dict[str, str] = {}
        for block, golden in zip(extracted, golden_blocks):
            assert block.locator == str(golden["locator"]), source_id
            golden_to_ours[str(golden["id"])] = block.id
            block.destination = str(golden["destination"])
        for block, golden in zip(extracted, golden_blocks):
            duplicate_of = golden.get("duplicate_of")
            block.duplicate_of = golden_to_ours[str(duplicate_of)] if duplicate_of else None
        for atomic in (case.get("expect") or {}).get("atomic_rules") or []:
            for ref in atomic.get("source_refs") or []:
                if str(ref.get("source")) != source_id:
                    continue
                our_id = golden_to_ours.get(str(ref.get("block")))
                if our_id:
                    referenced.add(rsb.block_key(source_hash, our_id))
        blocks_by_source[source_hash] = extracted
    return blocks_by_source, source_hash_by_id, referenced


def _coverage_for_case(case_id: str, target_ratio: float) -> tuple[Any, dict[str, str]]:
    blocks_by_source, source_hash_by_id, referenced = _golden_coverage_inputs(case_id)
    coverages = [
        rsb.compute_source_coverage(
            blocks, source=source_hash, referenced_keys=referenced, target_ratio=target_ratio
        )
        for source_hash, blocks in blocks_by_source.items()
    ]
    return rsb.merge_source_coverages(coverages, target_ratio=target_ratio), source_hash_by_id


def test_case25_coverage_reconciles_with_golden_edge_case() -> None:
    """㉕ 与 golden 对账：21/20、uncovered_allowed、4 个 duplicate key、ratio 0.952381。"""

    merged, source_hash_by_id = _coverage_for_case("rule.edge.cases", 0.9)
    golden = gs.compute_source_coverage(_case("rule.edge.cases"), _REPO_ROOT)
    assert merged.blocks_total == golden["blocks_total"] == 21
    assert merged.blocks_covered == golden["blocks_covered"] == 20
    assert merged.ratio == golden["ratio"] == 0.952381
    assert merged.uncovered_allowed == [f"{source_hash_by_id['src.edge.rules']}#b9"]
    assert len(merged.duplicate_blocks) == len(golden["duplicate_blocks"]) == 4
    assert merged.gate_passed is True
    assert merged.gate_reason is None


def test_case26_target_ratio_one_fails_on_same_document_but_dg_passes() -> None:
    """㉖ target 1.0：边界样例失败（uncovered_present），危险品规则 6 块过门。"""

    edge, _ = _coverage_for_case("rule.edge.cases", 1.0)
    assert edge.gate_passed is False
    assert edge.gate_reason == "uncovered_present"
    assert len(edge.uncovered_allowed) == 1

    blocks_by_source, source_hash_by_id, referenced = _golden_coverage_inputs(
        "rule.dg_transport.policy"
    )
    digest = source_hash_by_id["src.dg.rules"]
    dg = rsb.compute_source_coverage(
        blocks_by_source[digest], source=digest, referenced_keys=referenced, target_ratio=1.0
    )
    assert dg.blocks_total == 6
    assert dg.gate_passed is True
    assert dg.gate_reason is None
    assert gs.compute_source_coverage(_case("rule.dg_transport.policy"), _REPO_ROOT)["blocks_total"] == 6


def test_case27_coverage_keys_use_source_hash_shape() -> None:
    """㉗ key 形态 = ``{source}#{block_id}``，source 是 artifact 内容哈希。"""

    source = _source("rule.dg_transport.policy", "src.dg.rules")
    digest = _content_hash(source)
    assert digest == str(source["artifact_sha256"])
    blocks = _build_blocks(source)
    coverage = rsb.compute_source_coverage(blocks, source=digest, referenced_keys=set())
    assert coverage.source == digest
    assert re.fullmatch(r"[0-9a-f]{64}", digest)
    assert coverage.uncovered_allowed == [f"{digest}#{block.id}" for block in blocks]
    assert rsb.block_key(digest, "b1") == f"{digest}#b1"
    assert coverage.blocks_total == 6 and coverage.blocks_covered == 0
    assert coverage.ratio == 0.0


def test_case28_coverage_reconciles_with_legacy_row_coverage_after_dropping_r3() -> None:
    """㉘ 剔除 r3 子表头行后，新路径未覆盖集合 == legacy ``missing_rows``（逐元素）。"""

    source = _source("rule.edge.cases", "src.edge.rules.xlsx")
    path = _artifact_path(source)
    legacy_document = doc_import.extract_document_from_file(str(path), "edge_rules.xlsx")
    legacy_rows = legacy_document.source_rows
    refs = [row["source_ref"] for row in legacy_rows]
    # 缺陷取证：旧提取器把两张表的子表头行 r3 都当数据行（14 行 vs 黄金集 12 块）
    assert {"规则清单!3", "规则副本!3"}.issubset(set(refs))
    assert len(refs) == 14

    sub_header_rows = {"规则清单!3", "规则副本!3"}
    pruned = [row for row in legacy_rows if row["source_ref"] not in sub_header_rows]
    assert len(pruned) == 12
    all_refs = {row["source_ref"] for row in pruned}

    def legacy_missing(covered: set[str]) -> list[str]:
        coverage, _warnings = legacy_import._compute_source_coverage(pruned, covered)
        assert coverage is not None
        return coverage["missing_rows"]

    digest = _content_hash(source)
    our_blocks = _build_blocks(source)
    # locator ``xlsx:{sheet}!r{row}`` ↔ legacy source_ref ``{sheet}!{row}``
    legacy_ref_by_our_id = {
        block.locator.removeprefix("xlsx:").replace("!r", "!"): block.id for block in our_blocks
    }
    assert legacy_ref_by_our_id["规则清单!4"] == "b1"
    assert legacy_ref_by_our_id["规则副本!7"] == "b12"
    assert sorted(legacy_ref_by_our_id) == sorted(all_refs)
    categories = [BlockClassification(block=b.id, category="rule_candidate") for b in our_blocks]

    # ① 全覆盖：两边都为空
    all_keys = {rsb.block_key(digest, b.id) for b in our_blocks}
    covered_all = rsb.assign_destinations(our_blocks, categories, all_keys, source=digest)
    coverage_all = rsb.compute_source_coverage(
        covered_all, source=digest, referenced_keys=all_keys, target_ratio=1.0
    )
    assert coverage_all.uncovered_allowed == []
    assert legacy_missing(all_refs) == []

    # ② 漏掉「规则清单!10」（第 7 条）：两边点同一行
    missing_ref = "规则清单!10"
    referenced = {key for key in all_keys if key != rsb.block_key(digest, legacy_ref_by_our_id[missing_ref])}
    assigned = rsb.assign_destinations(our_blocks, categories, referenced, source=digest)
    coverage = rsb.compute_source_coverage(
        assigned, source=digest, referenced_keys=referenced, target_ratio=1.0
    )
    assert coverage.uncovered_allowed == [rsb.block_key(digest, "b7")]
    our_missing_as_legacy = [
        block.locator.removeprefix("xlsx:").replace("!r", "!")
        for block in assigned
        if rsb.block_key(digest, block.id) in set(coverage.uncovered_allowed)
    ]
    assert our_missing_as_legacy == legacy_missing(all_refs - {missing_ref}) == [missing_ref]

    # ③ 已登记的有意差异：**重复块行**不参与"漏行"对账。
    #    golden 口径（`duplicate_of` 传递覆盖）下，来源块被覆盖 ⇒ 重复块即视为覆盖，
    #    即使 LLM 从未引用它。旧链路没有重复块概念，会把 规则副本!5 报成 missing_row。
    duplicate_ref = "规则副本!5"
    referenced_dup = {
        key for key in all_keys if key != rsb.block_key(digest, legacy_ref_by_our_id[duplicate_ref])
    }
    assigned_dup = rsb.assign_destinations(our_blocks, categories, referenced_dup, source=digest)
    coverage_dup = rsb.compute_source_coverage(
        assigned_dup, source=digest, referenced_keys=referenced_dup, target_ratio=1.0
    )
    assert coverage_dup.uncovered_allowed == []
    assert legacy_missing(all_refs - {duplicate_ref}) == [duplicate_ref]
    #    黄金集自己的算子在同一条规则上也是这个口径：xd1..xd4 没被任何 atomic 引用，
    #    但仍计入 blocks_covered（21 块里只有 b9 未覆盖）。
    golden_case = _case("rule.edge.cases")
    golden_referenced = {
        f"{ref['source']}#{ref['block']}"
        for atomic in golden_case["expect"]["atomic_rules"]
        for ref in atomic.get("source_refs") or []
    }
    golden_xlsx = _source("rule.edge.cases", "src.edge.rules.xlsx")
    golden_duplicates = [b["id"] for b in golden_xlsx["blocks"] if b.get("duplicate_of")]
    assert golden_duplicates and not [
        block_id
        for block_id in golden_duplicates
        if f"src.edge.rules.xlsx#{block_id}" in golden_referenced
    ]
    assert gs.compute_source_coverage(golden_case, _GOLDEN_DIR)["blocks_covered"] == 20


def test_case29_empty_document_fails_gate_with_no_source_blocks() -> None:
    """㉙ 空文档：块数 0 → 门失败，原因码 ``no_source_blocks``。"""

    fd, path = tempfile.mkstemp(suffix=".md")
    os.close(fd)
    Path(path).write_text("# 只有标题\n", encoding="utf-8")
    try:
        material = doc_import.extract_block_material(path, "empty.md")
        assert material.materials == ()
        assert material.excluded_title_lines == 1
        coverage = rsb.compute_source_coverage([], source="sha:empty", target_ratio=1.0)
        assert coverage.blocks_total == 0
        assert coverage.ratio == 1.0
        assert coverage.gate_passed is False
        assert coverage.gate_reason == "no_source_blocks"
        merged = rsb.merge_source_coverages([coverage], target_ratio=1.0)
        assert merged.gate_passed is False and merged.gate_reason == "no_source_blocks"
    finally:
        _cleanup(Path(path))


# ============================================================================
# C/D/F/G/H 组：LLM 层（分类降级 / 条款映射 / Finding / 门禁 / 提示词契约）
# ============================================================================

#: 三条块的样例规则文档（块正文里不含 ``b1``/``b2``/``b3``，便于数提示词里的 id 次数）。
_DOC_LINES = [
    "# alpha 规则文档",
    "",
    "## 1 alpha 第一条",
    "alpha 金额应一致",
    "",
    "## 2 beta 第二条",
    "beta 日期不得晚于合同日期",
    "",
    "## 3 gamma 附录",
    "gamma 术语与缩写对照表",
]

#: 带文档级声明的样例（「场景与术语」块也必须是来源块，见用例 ㊴）。
_DECLARED_DOC_LINES = [
    "# alpha 规则文档",
    "",
    "场景与术语",
    "场景：alpha",
    "术语：alpha 单据 = alpha 单、alpha 凭证",
    "",
    "## 1 alpha 第一条",
    "alpha 金额应一致",
    "",
    "## 2 beta 第二条",
    "beta 日期不得晚于合同日期",
]

MODE_KEY = "rules.parser_v2_mode"


def _write_md(lines: list[str], name: str = "alpha.md") -> Path:
    directory = Path(tempfile.mkdtemp(prefix="e22-"))
    path = directory / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _snapshot(value: Any, *, kill_switch: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema": 1,
        "source": "provider",
        "captured_at": None,
        "flags": {MODE_KEY: value},
    }
    if kill_switch:
        payload["global"] = {"kill_switch": True}
    return payload


class _FakeLLM:
    """假 LLM 客户端：按脚本依次返回 dict（或抛异常），并记录每次调用的消息。"""

    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def chat_json(self, messages: list[dict], **kwargs: Any) -> dict:
        self.calls.append({"messages": [dict(item) for item in messages], "kwargs": dict(kwargs)})
        item = self.responses.pop(0) if self.responses else {"blocks": [], "clauses": []}
        if isinstance(item, Exception):
            raise item
        return item


def _classify(pairs: list[tuple[str, str]], extra: list[dict[str, Any]] | None = None) -> dict:
    return {
        "blocks": [
            {"block": block, "category": category, "confidence": 0.9, "rationale": "样例"}
            for block, category in pairs
        ]
        + list(extra or [])
    }


def _map(items: list[dict[str, Any]]) -> dict:
    return {"clauses": items}


def _run(
    responses: list[Any],
    *,
    mode: str = "on",
    path: Path | None = None,
    **kwargs: Any,
) -> Any:
    fake = _FakeLLM(responses)
    result = mapper.build_clause_map(
        flags_snapshot=_snapshot(mode),
        file_path=str(path or _write_md(_DOC_LINES)),
        filename="alpha.md",
        llm=fake,
        **kwargs,
    )
    result._fake = fake  # type: ignore[attr-defined]  # 便于断言提示词与调用次数
    return result


def _two_clause_script(pairs: list[tuple[str, str]] | None = None) -> list[Any]:
    pairs = pairs or [("b1", "rule_candidate"), ("b2", "rule_candidate"), ("b3", "non_rule")]
    return [
        _classify(pairs),
        _map(
            [
                {"clause_id": "c1", "text": "alpha 金额应一致", "blocks": ["b1"]},
                {"clause_id": "c2", "text": "beta 日期不得晚于合同日期", "blocks": ["b2"]},
            ]
        ),
    ]


def _reasons(result: Any) -> list[str]:
    return [finding.reason_code for finding in result.findings]


def test_case12_full_coverage_produces_no_finding() -> None:
    """⑫ 全覆盖：无 Finding、门通过、条款与块全覆盖。"""

    result = _run(_two_clause_script())
    assert result.mode == "live" and result.status == "ok"
    assert result.findings == []
    clause_map = result.clause_map
    assert [b.id for b in clause_map.blocks] == ["b1", "b2", "b3"]
    assert [b.destination for b in clause_map.blocks] == [
        "rule_candidate", "rule_candidate", "non_rule",
    ]
    assert [c.clause_id for c in clause_map.clauses] == ["c1", "c2"]
    assert clause_map.coverage.blocks_total == 3
    assert clause_map.coverage.blocks_covered == 3
    assert clause_map.coverage.ratio == 1.0
    assert clause_map.coverage.gate_passed is True
    assert clause_map.coverage.run_failed is False
    assert result.stats["gate_passed"] is True


def test_case13_omitted_block_stays_and_is_reported() -> None:
    """⑬ LLM 漏块：块仍在、去向 uncovered、阻塞 Finding、``blocks_omitted_by_llm==1``。"""

    result = _run(
        [
            _classify([("b1", "rule_candidate"), ("b2", "rule_candidate")]),
            _map(
                [
                    {"clause_id": "c1", "text": "alpha 金额应一致", "blocks": ["b1"]},
                    {"clause_id": "c2", "text": "beta 日期不得晚于合同日期", "blocks": ["b2"]},
                ]
            ),
        ]
    )
    clause_map = result.clause_map
    assert [b.id for b in clause_map.blocks] == ["b1", "b2", "b3"]
    omitted = clause_map.blocks[2]
    assert omitted.category is None and omitted.destination == "uncovered"
    assert result.stats["blocks_omitted_by_llm"] == 1
    finding = next(f for f in result.findings if f.reason_code == "source_block_uncovered")
    assert finding.finding_type == "source_uncovered"
    assert finding.blocking is True and finding.severity == "warning"
    assert finding.recommended_action == "recompile"
    assert finding.evidence[0]["ref"]["block"] == "b3"
    assert clause_map.coverage.gate_passed is False
    assert clause_map.coverage.gate_reason == "uncovered_present"


def test_case14_unknown_block_id_is_reported_without_dropping_real_blocks() -> None:
    """⑭ 未知 block id：非阻塞 ``source_ref_unknown``，真实块一个不丢。"""

    result = _run(
        [
            _classify(
                [("b1", "rule_candidate"), ("b2", "rule_candidate"), ("b3", "non_rule")],
                extra=[{"block": "b99", "category": "rule_candidate"}],
            ),
            _map(
                [
                    {"clause_id": "c1", "text": "alpha 金额应一致", "blocks": ["b1"]},
                    {"clause_id": "c2", "text": "beta 日期不得晚于合同日期", "blocks": ["b2"]},
                ]
            ),
        ]
    )
    assert [b.id for b in result.clause_map.blocks] == ["b1", "b2", "b3"]
    assert result.clause_map.unknown_block_ids == ["b99"]
    finding = next(f for f in result.findings if f.reason_code == "source_ref_unknown")
    assert finding.blocking is False and finding.finding_type == "format_violation"
    assert result.clause_map.coverage.gate_passed is True  # 未知 id 不影响真实块的覆盖


def test_case15_invalid_json_retries_once_then_degrades() -> None:
    """⑮ 非法 / 截断 JSON：带错误重试 1 次后降级（``llm_retry_count==1``）。"""

    truncated = LLMError(
        "模型返回的不是有效 JSON: Unterminated string starting at: line 1 column 5 (char 4)",
        ERROR_INVALID_RESPONSE,
    )
    result = _run([truncated, truncated])
    assert result.status == "degraded"
    assert result.stats["llm_retry_count"] == 1
    assert len(result._fake.calls) == 2  # 首发 + 重试 1 次
    assert "上一次输出不可用" in result._fake.calls[1]["messages"][-1]["content"]
    assert "llm_output_truncated" in _reasons(result)
    assert all(b.destination == "uncovered" for b in result.clause_map.blocks)
    assert len(result.clause_map.blocks) == 3
    assert result.clause_map.coverage.gate_passed is False
    failure = next(f for f in result.findings if f.reason_code == "llm_output_truncated")
    assert failure.blocking is True and failure.severity == "error"

    plain = LLMError(
        "模型返回的不是有效 JSON: Expecting value: line 1 column 1 (char 0)",
        ERROR_INVALID_RESPONSE,
    )
    other = _run([plain, plain])
    assert "llm_output_invalid" in _reasons(other)
    assert other.stats["llm_retry_count"] == 1


def test_case16_timeout_degrades_but_blocks_survive() -> None:
    """⑯ 超时 / LLMError：降级但块列表非空，``llm_unavailable`` 阻塞。"""

    timeout = LLMError("请求超时", ERROR_RETRYABLE)
    result = _run([timeout, timeout])
    assert result.status == "degraded"
    assert result.stats["llm_retry_count"] == 1
    assert [b.id for b in result.clause_map.blocks] == ["b1", "b2", "b3"]
    assert result.clause_map.clauses == []
    assert "llm_unavailable" in _reasons(result)
    failure = next(f for f in result.findings if f.reason_code == "llm_unavailable")
    assert failure.blocking is True and failure.finding_type == "executability_violation"
    assert failure.evidence[0]["ref"]["retry_count"] == 1
    assert result.clause_map.coverage.uncovered_allowed == sorted(
        rsb.block_key(result.clause_map.source, block.id) for block in result.clause_map.blocks
    )


def test_case17_duplicate_classification_entries_are_reported() -> None:
    """⑰ 同块多条分类：取第一条并报告（非阻塞）。"""

    result = _run(
        [
            {
                "blocks": [
                    {"block": "b1", "category": "rule_candidate"},
                    {"block": "b1", "category": "non_rule"},
                    {"block": "b2", "category": "rule_candidate"},
                    {"block": "b3", "category": "non_rule"},
                ]
            },
            _map(
                [
                    {"clause_id": "c1", "text": "alpha 金额应一致", "blocks": ["b1"]},
                    {"clause_id": "c2", "text": "beta 日期不得晚于合同日期", "blocks": ["b2"]},
                ]
            ),
        ]
    )
    assert result.clause_map.blocks[0].category == "rule_candidate"
    finding = next(f for f in result.findings if f.reason_code == "classifier_duplicate_block")
    assert finding.blocking is False
    assert finding.evidence[0]["ref"]["categories"] == ["rule_candidate", "non_rule"]
    assert result.clause_map.coverage.gate_passed is True


def test_case18_cross_block_refs_are_kept_and_contiguity_is_reported() -> None:
    """⑱ 跨块保留全部 refs（``contiguous``）；Q11：改写原文 → partial + 非阻塞 Finding。"""

    result = _run(
        [
            _classify([("b1", "rule_candidate"), ("b2", "rule_candidate"), ("b3", "rule_candidate")]),
            _map(
                [
                    {"clause_id": "c1", "text": "alpha 金额应一致", "blocks": ["b1", "b2"]},
                    {"clause_id": "c2", "text": "gamma 术语与缩写对照表", "blocks": ["b1", "b3"]},
                ]
            ),
        ]
    )
    first, second = result.clause_map.clauses
    assert first.block_ids == ["b1", "b2"]
    assert [ref.block for ref in first.source_refs] == ["b1", "b2"]
    assert [ref.role for ref in first.source_refs] == ["primary", "primary"]
    assert first.contiguous is True
    assert first.span == "exact"
    assert second.block_ids == ["b1", "b3"]
    assert second.contiguous is False  # 中间夹了 b2
    assert second.span == "exact"

    # 改写原文（不是任何块的连续片段）→ partial + 非阻塞 Finding
    rewritten = _run(
        [
            _classify([("b1", "rule_candidate"), ("b2", "rule_candidate"), ("b3", "non_rule")]),
            _map([{"clause_id": "c1", "text": "alpha 金额应当完全一致", "blocks": ["b1"]}]),
        ]
    )
    clause = rewritten.clause_map.clauses[0]
    assert clause.span == "partial"
    finding = next(f for f in rewritten.findings if f.reason_code == "clause_text_partial")
    assert finding.blocking is False and finding.finding_type == "format_violation"
    assert clause.text == "alpha 金额应当完全一致"  # 原文不做静默改写

    # 兜底：LLM 不抄原文 / clause_id 不合形时，条款与块引用都不能丢（Q11 + 出参健壮性）
    degraded_text = _run(
        [
            _classify([("b1", "rule_candidate"), ("b2", "rule_candidate"), ("b3", "non_rule")]),
            _map(
                [
                    {"clause_id": "第一条", "text": "", "blocks": ["b1", "b2"]},
                    {"clause_id": "c9", "text": "gamma 术语与缩写对照表", "blocks": ["b3"]},
                ]
            ),
        ]
    )
    first_clause = degraded_text.clause_map.clauses[0]
    assert first_clause.clause_id == "c1"  # 回落为文档顺序 id
    assert first_clause.block_ids == ["b1", "b2"]
    assert first_clause.text == "" and first_clause.span == "partial"
    assert degraded_text.stats["clause_ids_sanitized"] == 1
    assert any("clause_id" in warning for warning in degraded_text.warnings)
    assert degraded_text.clause_map.coverage.gate_passed is True  # 引用没丢 → 覆盖率不受影响


def test_case19_cross_page_refs_are_kept() -> None:
    """⑲ 跨页：条款引用跨页两块，refs 全保留（假 page，Q9）。"""

    pages = [
        _FakePage(lines=[("alpha 页一正文", (1.0, 2.0, 3.0, 4.0))]),
        _FakePage(lines=[("beta 页二正文", (5.0, 6.0, 7.0, 8.0))]),
    ]
    items = doc_import.pdf_block_material_from_pages(pages)
    blocks = rsb.build_source_blocks(items, source="pdf:cross-page")
    outcome = mapper.map_clauses(
        _FakeLLM([_map([{"clause_id": "c1", "text": "alpha 页一正文", "blocks": ["b1", "b2"]}])]),
        blocks,
        source="pdf:cross-page",
    )
    assert outcome.error_code is None
    clause = outcome.clauses[0]
    assert clause.block_ids == ["b1", "b2"]
    assert clause.contiguous is True
    assert [ref.source for ref in clause.source_refs] == ["pdf:cross-page"] * 2
    assert blocks[0].page == 1 and blocks[1].page == 2
    assert [block.locator for block in blocks] == ["pdf:p1#L1", "pdf:p2#L1"]


def test_case20_cross_chunk_refs_carry_chunk_index() -> None:
    """⑳ 跨 chunk：chunk 是块序列的派生视图，精确子串定位，找不到填 None（Q2）。"""

    path = _write_md(_DOC_LINES)
    chunks = [
        "## 1 alpha 第一条\nalpha 金额应一致",
        "## 2 beta 第二条\nbeta 日期不得晚于合同日期",
    ]
    result = _run(_two_clause_script(), path=path, legacy_chunks=chunks)
    clause_map = result.clause_map
    assert [block.chunk_index for block in clause_map.blocks] == [1, 2, None]
    assert clause_map.blocks[2].chunk_last_index is None
    first, second = clause_map.clauses
    assert first.source_refs[0].chunk_index == 1
    assert second.source_refs[0].chunk_index == 2
    assert [ref.block for ref in first.source_refs + second.source_refs] == ["b1", "b2"]


def test_case21_context_block_referenced_by_clause_is_promoted() -> None:
    """㉑ ``promote``：被条款引用的 context 块提为 rule_candidate 并留痕。"""

    result = _run(
        [
            _classify([("b1", "context"), ("b2", "rule_candidate"), ("b3", "non_rule")]),
            _map(
                [
                    {"clause_id": "c1", "text": "alpha 金额应一致", "blocks": ["b1"]},
                    {"clause_id": "c2", "text": "beta 日期不得晚于合同日期", "blocks": ["b2"]},
                ]
            ),
        ]
    )
    clause_map = result.clause_map
    assert clause_map.promoted_block_ids == ["b1"]
    assert clause_map.blocks[0].category == "rule_candidate"
    assert clause_map.blocks[0].destination == "rule_candidate"
    assert result.stats["promoted_blocks"] == 1
    finding = next(f for f in result.findings if f.reason_code == "source_block_promoted")
    assert finding.blocking is False and finding.severity == "info"
    assert finding.impact == {
        "category": "context",
        "promoted_to": "rule_candidate",
        "duplicates": [],
    }
    assert clause_map.coverage.gate_passed is True


def test_case22_unknown_refs_in_mapping_are_reported_without_truncation() -> None:
    """㉒ 条款引用未知块：报告且**不静默截断**已知 refs。"""

    result = _run(
        [
            _classify([("b1", "rule_candidate"), ("b2", "rule_candidate"), ("b3", "non_rule")]),
            _map(
                [
                    {
                        "clause_id": "c1",
                        "text": "alpha 金额应一致",
                        "blocks": ["b1", "b99", "b2"],
                    }
                ]
            ),
        ]
    )
    clause = result.clause_map.clauses[0]
    assert [ref.block for ref in clause.source_refs] == ["b1", "b2"]
    assert clause.block_ids == ["b1", "b2"]
    assert clause.unknown_block_ids == ["b99"]
    assert "b99" in result.clause_map.unknown_block_ids
    assert "source_ref_unknown" in _reasons(result)
    assert [b.id for b in result.clause_map.blocks] == ["b1", "b2", "b3"]


def test_case23_candidate_without_clause_reference_is_a_gap() -> None:
    """㉓ 候选块无 clause 引用 → 未覆盖 gap（阻塞 ``source_block_unmatched``）。"""

    # 安全网：即使调用方漏了 assign_destinations（块仍是 rule_candidate），1.0 门也不放行
    path = _write_md(_DOC_LINES)
    result = _run(
        [
            _classify([("b1", "rule_candidate"), ("b2", "rule_candidate"), ("b3", "non_rule")]),
            _map([{"clause_id": "c1", "text": "alpha 金额应一致", "blocks": ["b1"]}]),
        ],
        path=path,
    )
    clause_map = result.clause_map
    digest = clause_map.source
    assert clause_map.blocks[1].destination == "uncovered"
    assert clause_map.coverage.uncovered_allowed == [rsb.block_key(digest, "b2")]
    finding = next(f for f in result.findings if f.reason_code == "source_block_unmatched")
    assert finding.blocking is True
    assert finding.evidence[0]["ref"]["block"] == "b2"
    assert clause_map.coverage.gate_passed is False
    assert clause_map.coverage.gate_reason == "uncovered_present"

    # 安全网：调用方若忘了 assign_destinations（块仍是 rule_candidate），1.0 门也不放行
    material = doc_import.extract_block_material(str(path), "alpha.md")
    raw = rsb.build_source_blocks(material.materials, source=digest)
    stale_blocks = [
        block.model_copy(
            update={
                "category": "rule_candidate" if block.id in ("b1", "b2") else "non_rule",
                "destination": "rule_candidate" if block.id in ("b1", "b2") else "non_rule",
            }
        )
        for block in raw
    ]
    stale = rsb.compute_source_coverage(
        stale_blocks, source=digest, referenced_keys={rsb.block_key(digest, "b1")}
    )
    assert stale.unreferenced_candidates == [rsb.block_key(digest, "b2")]
    assert stale.uncovered_allowed == []
    assert stale.gate_passed is False and stale.gate_reason == "uncovered_present"


def test_case24_exception_refs_use_e21_source_ref_keys() -> None:
    """㉔ 例外块 role=``referenced``；进 AST 的 refs 只含 E2.1 键集。"""

    result = _run(
        [
            _classify([("b1", "rule_candidate"), ("b2", "rule_candidate"), ("b3", "rule_candidate")]),
            _map(
                [
                    {
                        "clause_id": "c1",
                        "text": "alpha 金额应一致",
                        "blocks": ["b1"],
                        "condition": [{"text": "beta 条件", "blocks": ["b2"]}],
                        "exceptions": [{"text": "gamma 例外", "blocks": ["b3"]}],
                    }
                ]
            ),
        ]
    )
    clause = result.clause_map.clauses[0]
    assert [ref.role for ref in clause.source_refs] == ["primary"]
    assert [ref.role for ref in clause.condition[0].source_refs] == ["referenced"]
    assert [ref.role for ref in clause.exceptions[0].source_refs] == ["referenced"]
    assert clause.exceptions[0].text == "gamma 例外"
    refs = (
        list(clause.source_refs)
        + list(clause.condition[0].source_refs)
        + list(clause.exceptions[0].source_refs)
    )
    assert [ref.block for ref in refs] == ["b1", "b2", "b3"]
    for ref in refs:
        ast_ref = ref.to_ast_source_ref()
        assert set(ast_ref) <= set(SOURCE_REF_KEYS)
        assert "source_key" not in ast_ref
        assert "role" not in ast_ref and "locator" not in ast_ref
        assert ast_ref["source"] == result.clause_map.source
        assert ast_ref["text_sha256"] == ref.text_sha256
    # 全部块都被引用 → 无 gap
    assert result.clause_map.coverage.gate_passed is True


def test_case30_finding_fingerprints_are_stable_and_recomputable() -> None:
    """㉚ 指纹可复算、跨运行稳定、异块不同；``reason_code`` 全部合形。"""

    result = _run(
        [
            _classify([("b1", "rule_candidate"), ("b2", "rule_candidate"), ("b3", "rule_candidate")]),
            _map([{"clause_id": "c1", "text": "alpha 金额应一致", "blocks": ["b1"]}]),
        ]
    )
    assert result.findings
    rsb.assert_finding_vocabulary()  # 工厂产出的原因码自检（词表守卫）
    for finding in result.findings:
        assert re.fullmatch(r"[a-z][a-z0-9_]{0,47}", finding.reason_code), finding.reason_code
        recomputed = compute_finding_fingerprint(
            finding_type=finding.finding_type,
            reason_code=finding.reason_code,
            target_kind=finding.target_kind,
            target_ref=finding.target_ref,
            discriminator=finding.discriminator,
        )
        assert finding.fingerprint == recomputed
    fingerprints = [finding.fingerprint for finding in result.findings]
    assert len(set(fingerprints)) == len(fingerprints)  # 异块不同

    # 跨运行稳定：同一份文档 + 同一脚本 → 同指纹（不含 run_id / 租户）
    again = _run(
        [
            _classify([("b1", "rule_candidate"), ("b2", "rule_candidate"), ("b3", "rule_candidate")]),
            _map([{"clause_id": "c1", "text": "alpha 金额应一致", "blocks": ["b1"]}]),
        ]
    )
    assert [f.fingerprint for f in again.findings] == fingerprints


def test_case31_finding_converts_to_upsert_input() -> None:
    """㉛ 转 ``FindingUpsertInput`` 通过 ``extra="forbid"``（E1.2 契约）。"""

    result = _run(
        [
            _classify([("b1", "rule_candidate"), ("b2", "rule_candidate"), ("b3", "rule_candidate")]),
            _map([{"clause_id": "c1", "text": "alpha 金额应一致", "blocks": ["b1"]}]),
        ]
    )
    finding = result.findings[0]
    payload = finding.to_upsert_input(rule_set_id=uuid.uuid4(), run_id=uuid.uuid4())
    assert payload.finding_type == finding.finding_type
    assert payload.reason_code == finding.reason_code
    assert payload.fingerprint == finding.fingerprint
    assert payload.evidence and payload.evidence[0]["kind"] == "source_block"
    dumped = payload.model_dump()
    dumped["brand_new_key"] = 1
    try:
        type(payload)(**dumped)
    except ValidationError:
        pass
    else:  # pragma: no cover - extra="forbid" 必须生效
        raise AssertionError("FindingUpsertInput 必须拒绝白名单外的键")


def test_case32_finding_evidence_never_carries_block_text() -> None:
    """㉜ evidence 不含块正文（只放 locator / hash / 结构坐标）。"""

    result = _run(
        [
            _classify([("b1", "rule_candidate"), ("b2", "rule_candidate")]),
            _map([{"clause_id": "c1", "text": "alpha 金额应当完全一致", "blocks": ["b1", "b99"]}]),
        ]
    )
    assert result.findings
    for finding in result.findings:
        blob = json.dumps(finding.evidence, ensure_ascii=False)
        for block in result.clause_map.blocks:
            assert block.text not in blob
            for line in block.text.split("\n"):
                if len(line.strip()) >= 6:
                    assert line.strip() not in blob


def test_case33_off_mode_skips_everything() -> None:
    """㉝ ``off`` → skipped：不读文件、不建块、不调 LLM、不产 Finding。"""

    fake = _FakeLLM([AssertionError("off 模式不得调用 LLM")])
    result = mapper.build_clause_map(
        flags_snapshot=_snapshot("off"),
        file_path="/nonexistent/never-read.md",
        filename="never-read.md",
        llm=fake,
    )
    assert result.mode == "off" and result.status == "skipped"
    assert result.clause_map is None and result.findings == []
    assert fake.calls == []
    assert result.stats["mode"] == "off"
    # 快照缺失 / 垃圾值 / Kill Switch 同样是 off
    for snapshot in (None, {}, {"flags": {}}, _snapshot("bogus"), _snapshot("on", kill_switch=True)):
        assert mapper.resolve_clause_map_mode(snapshot) == "off", snapshot
        skipped = mapper.build_clause_map(
            flags_snapshot=snapshot,
            file_path="/nonexistent/never-read.md",
            filename="never-read.md",
            llm=fake,
        )
        assert skipped.status == "skipped" and skipped.findings == []


def test_case34_shadow_and_on_differ_only_in_mode() -> None:
    """㉞ shadow 与 on 行为一致，仅 ``mode`` 不同（shadow 不得当解析结果用）。"""

    shadow = _run(_two_clause_script(), mode="shadow")
    live = _run(_two_clause_script(), mode="on")
    assert shadow.mode == "shadow" and live.mode == "live"
    assert shadow.status == live.status == "ok"
    assert shadow.clause_map.model_dump() == live.clause_map.model_dump()
    assert [f.model_dump() for f in shadow.findings] == [f.model_dump() for f in live.findings]
    differing = {
        key for key in set(shadow.stats) | set(live.stats) if shadow.stats.get(key) != live.stats.get(key)
    }
    # 只有"模式三键"可以不同；覆盖率 / 块 / Finding / 调用次数必须逐字一致
    assert differing <= {"mode", "declared_mode", "effective_mode"}


def test_case35_bare_canary_falls_back_to_shadow_with_warning() -> None:
    """㉟ 裸 ``canary`` → shadow + warning（与 E1.3 先例一致）。"""

    snapshot = {"flags": {MODE_KEY: "canary"}}
    assert mapper.resolve_clause_map_mode(snapshot) == "shadow"
    resolution = mapper.describe_mode_resolution(snapshot)
    assert resolution.mode == "shadow" and resolution.warnings
    result = mapper.build_clause_map(
        flags_snapshot=snapshot,
        file_path=str(_write_md(_DOC_LINES)),
        filename="alpha.md",
        llm=_FakeLLM(_two_clause_script()),
    )
    assert result.mode == "shadow" and result.status == "ok"
    assert result.warnings


def test_case36_snapshot_shapes_and_agreement_with_shadow_resolver() -> None:
    """㊱ 快照形态：FlagResolution / 扁平 / 缺失；与 E1.3 的 off 边界一致。"""

    assert mapper.resolve_clause_map_mode({"flags": {MODE_KEY: {"effective": "on"}}}) == "live"
    assert mapper.resolve_clause_map_mode({"flags": {MODE_KEY: {"effective": "shadow"}}}) == "shadow"
    assert mapper.resolve_clause_map_mode({MODE_KEY: "shadow"}) == "shadow"
    assert mapper.resolve_clause_map_mode({"modes": {MODE_KEY: "on"}}) == "live"

    class _Resolution:
        effective = "on"

    assert mapper.resolve_clause_map_mode({"flags": {MODE_KEY: _Resolution()}}) == "live"

    # off/on 边界与 E1.3 完全一致（同一取值、各自的开关 key：parser vs lifecycle）
    for value in ("off", "shadow", "on", "canary", "bogus"):
        ours = mapper.resolve_clause_map_mode(_snapshot(value))
        theirs = resolve_shadow_mode({"flags": {LIFECYCLE_MODE_KEY: value}})
        assert (ours != "off") == (theirs != "off"), value
    for missing in (None, {}, {"flags": {}}):
        assert mapper.resolve_clause_map_mode(missing) == "off"
        assert resolve_shadow_mode(missing) == "off"
    assert (
        mapper.resolve_clause_map_mode(_snapshot("on", kill_switch=True)),
        resolve_shadow_mode({"flags": {LIFECYCLE_MODE_KEY: "on"}, "global": {"kill_switch": True}}),
    ) == ("off", "off")


def test_case37_service_never_reads_parser_mode_setting() -> None:
    """㊲ 服务层从不直读 mode 设置（AST 扫描 + monkeypatch ``get_setting`` 抛错）。"""

    source = Path(mapper.__file__).read_text(encoding="utf-8")
    # 不 import 设置服务，也不出现任何读取调用（文档里提到名字不算，AST 说了算）
    assert "settings_service" not in source
    tree = ast.parse(source, filename=str(mapper.__file__))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            assert name not in ("get_setting", "get_pipeline_flags", "get_all_settings"), node.lineno
        if isinstance(node, ast.ImportFrom):
            assert "settings_service" not in (node.module or ""), node.lineno
    assert MODE_KEY in source  # 常量声明（键名唯一入口），但没有读取调用

    from app.services import settings_service

    original = settings_service.get_setting

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("服务层不得直读 rules.parser_v2_mode")

    settings_service.get_setting = _boom  # type: ignore[assignment]
    try:
        result = _run(_two_clause_script())
    finally:
        settings_service.get_setting = original  # type: ignore[assignment]
    assert result.status == "ok"


def test_case38_classify_prompt_lists_every_block_once() -> None:
    """㊳ 分类提示词：每个 block id 恰出现一次 + 不得漏项 / 不得新增 id。"""

    result = _run(_two_clause_script())
    classify_call = result._fake.calls[0]
    system = classify_call["messages"][0]["content"]
    user = classify_call["messages"][1]["content"]
    for block in result.clause_map.blocks:
        assert len(re.findall(rf"(?<![A-Za-z0-9_]){block.id}(?![0-9])", user)) == 1, block.id
        assert block.text in user
    assert "不得漏项" in system
    assert "不得新增" in system
    assert classify_call["kwargs"]["disable_thinking"] is True
    assert classify_call["kwargs"]["temperature"] == 0.0


def test_case39_map_prompt_receives_all_blocks_and_glossary() -> None:
    """㊴ 映射提示词收到**全量**块（不是只送候选）与文档级术语表。"""

    path = _write_md(_DECLARED_DOC_LINES)
    fake = _FakeLLM(
        [
            _classify([("b1", "context"), ("b2", "rule_candidate"), ("b3", "rule_candidate")]),
            _map(
                [
                    {"clause_id": "c1", "text": "alpha 金额应一致", "blocks": ["b2"]},
                    {"clause_id": "c2", "text": "beta 日期不得晚于合同日期", "blocks": ["b3"]},
                ]
            ),
        ]
    )
    result = mapper.build_clause_map(
        flags_snapshot=_snapshot("on"),
        file_path=str(path),
        filename="declared.md",
        llm=fake,
    )
    assert result.status == "ok"
    clause_map = result.clause_map
    assert [block.id for block in clause_map.blocks] == ["b1", "b2", "b3"]
    assert clause_map.blocks[0].kind == "paragraph"  # 声明块也是来源块（不静默丢弃）

    user = fake.calls[1]["messages"][1]["content"]
    system = fake.calls[1]["messages"][0]["content"]
    for block in clause_map.blocks:
        assert block.text in user, block.id  # 全量块（含 context 块）
    assert "alpha 单据" in user and "alpha 单" in user and "alpha 凭证" in user
    assert "术语与别名" in user
    assert "跨多个来源块" in system and "连续片段" in system
    assert fake.calls[1]["kwargs"]["disable_thinking"] is True


# ============================================================================
# 独立审查修订（R1–R7）：不变量 / 唯一性 / 门前置 / 失败态 / 合并计数 / 契约措辞
# ============================================================================


def test_review_fix01_promotion_follows_duplicate_origin() -> None:
    """R1：真重复块被条款引用时，提升必须归约到源头，且源头与全部重复块去向一致。"""

    path = _write_xlsx(
        [
            ["序号", "规则内容"],
            [1, "alpha 金额应一致"],
            [1, "alpha 金额应一致"],
        ],
        title="规则清单",
    )
    try:
        material = doc_import.extract_block_material(str(path), "rules.xlsx")
        raw = rsb.build_source_blocks(material.materials, source="sha:promote-dup")
        assert [b.text_sha256 for b in raw] == [raw[0].text_sha256] * 2
        deduped = rsb.detect_duplicate_blocks(raw)
        assert deduped[1].duplicate_of == "b1"

        result = mapper.build_clause_map(
            flags_snapshot=_snapshot("on"),
            file_path=str(path),
            filename="rules.xlsx",
            llm=_FakeLLM(
                [
                    _classify([("b1", "context"), ("b2", "context")]),
                    _map([{"clause_id": "c1", "text": "alpha 金额应一致", "blocks": ["b2"]}]),
                ]
            ),
        )
    finally:
        _cleanup(path)

    clause_map = result.clause_map
    digest = clause_map.source
    by_id = {block.id: block for block in clause_map.blocks}
    origins = rsb.duplicate_origins(clause_map.blocks)
    # 不变量：源头与重复块的分类 / 去向必须一致（审查修订 R1）
    for block in clause_map.blocks:
        origin = by_id[origins[block.id]]
        assert (block.category, block.destination) == (origin.category, origin.destination), block.id
    assert [by_id["b1"].category, by_id["b2"].category] == ["rule_candidate"] * 2
    assert clause_map.promoted_block_ids == ["b1", "b2"]  # 源头 + 全部重复块
    finding = next(f for f in result.findings if f.reason_code == "source_block_promoted")
    assert finding.evidence[0]["ref"]["block"] == "b1"  # 只对源头报一条
    assert finding.impact["duplicates"] == ["b2"]
    # 与 golden `key in referenced` 逐字一致（Lead 已登记给 E2.3 的解释提示）：
    # 只引用重复块 id 时，来源块自身未被引用 ⇒ **整组**判 uncovered（阻塞），
    # 且只在来源块上报一条 Finding（重复块不重复报）。
    assert [by_id["b1"].destination, by_id["b2"].destination] == ["uncovered"] * 2
    assert clause_map.coverage.uncovered_allowed == [
        rsb.block_key(digest, "b1"),
        rsb.block_key(digest, "b2"),
    ]
    assert clause_map.coverage.unreferenced_candidates == []
    blocking = [
        f for f in result.findings if f.blocking and f.reason_code == "source_block_unmatched"
    ]
    assert [f.evidence[0]["ref"]["block"] for f in blocking] == ["b1"]
    assert clause_map.coverage.gate_passed is False
    assert clause_map.coverage.gate_reason == "uncovered_present"
    assert result.status == "ok"  # 没有 LLM 失败：门失败的原因是覆盖缺口，不是 run_failed

    # 反向：引用**来源块**时整组被提升且都覆盖，门通过、无覆盖类 Finding
    other_path = _write_xlsx(
        [
            ["序号", "规则内容"],
            [1, "alpha 金额应一致"],
            [1, "alpha 金额应一致"],
        ],
        title="规则清单",
    )
    try:
        forward = mapper.build_clause_map(
            flags_snapshot=_snapshot("on"),
            file_path=str(other_path),
            filename="rules.xlsx",
            llm=_FakeLLM(
                [
                    _classify([("b1", "context"), ("b2", "context")]),
                    _map([{"clause_id": "c1", "text": "alpha 金额应一致", "blocks": ["b1"]}]),
                ]
            ),
        )
    finally:
        _cleanup(other_path)
    forward_map = forward.clause_map
    assert [block.destination for block in forward_map.blocks] == ["rule_candidate"] * 2
    assert [block.category for block in forward_map.blocks] == ["rule_candidate"] * 2
    assert forward_map.coverage.gate_passed is True
    assert forward_map.coverage.uncovered_allowed == []
    assert not [f for f in forward.findings if f.blocking]


def test_review_fix02_clause_ids_are_unique_and_collision_safe() -> None:
    """R2：``clause_id`` 兜底不抢占合法 id，且同一个 ClauseMap 内 id 必须唯一。"""

    result = _run(
        [
            _classify([("b1", "rule_candidate"), ("b2", "rule_candidate"), ("b3", "non_rule")]),
            _map(
                [
                    {"clause_id": "第一条", "text": "alpha 金额应一致", "blocks": ["b1"]},
                    {"clause_id": "c1", "text": "beta 日期不得晚于合同日期", "blocks": ["b2"]},
                    {"clause_id": "c1", "text": "gamma 术语与缩写对照表", "blocks": ["b3"]},
                ]
            ),
        ]
    )
    ids = [clause.clause_id for clause in result.clause_map.clauses]
    assert len(set(ids)) == len(ids) == 3
    assert ids[1] == "c1"  # LLM 的合法 id 原样保留
    assert ids[0].startswith("c1-") and ids[2].startswith("c1-")
    assert result.stats["clause_ids_sanitized"] == 1
    assert result.stats["clause_id_collisions"] == 2
    assert any("clause_id 归一" in warning for warning in result.warnings)
    # ClauseMap 契约：重复 clause_id 必须被拒（E2.3 以它为键持久化）
    payload = result.clause_map.model_dump()
    payload["clauses"] = [payload["clauses"][0], payload["clauses"][0]]
    try:
        ClauseMap(**payload)
    except ValidationError:
        pass
    else:  # pragma: no cover - 唯一性校验必须生效
        raise AssertionError("ClauseMap 必须拒绝重复 clause_id")


def test_review_fix03_gate_fails_when_run_has_llm_failure() -> None:
    """R3：映射阶段失败时，数值门即使达标也必须 ``gate_passed=False``（原因码 run_failed）。"""

    long_doc = ["# alpha 规则文档", ""]
    for index in range(1, 11):
        long_doc += [f"## {index} alpha 第{index}条", f"alpha 第{index}条要求金额一致", ""]
    path = _write_md(long_doc, name="ten.md")
    timeout = LLMError("请求超时", ERROR_RETRYABLE)
    fake = _FakeLLM(
        [
            _classify([("b1", "rule_candidate")] + [(f"b{i}", "non_rule") for i in range(2, 11)]),
            timeout,
            timeout,
        ]
    )
    result = mapper.build_clause_map(
        flags_snapshot=_snapshot("on"),
        file_path=str(path),
        filename="ten.md",
        llm=fake,
        target_ratio=0.9,
    )
    clause_map = result.clause_map
    assert len(clause_map.blocks) == 10
    assert result.status == "degraded"
    assert result.stats["clauses_total"] == 0
    assert clause_map.coverage.ratio == 0.9  # 数值上达标（9/10）
    assert clause_map.coverage.gate_passed is False
    assert clause_map.coverage.gate_reason == "run_failed"
    assert clause_map.coverage.run_failed is True
    assert result.stats["gate_passed"] is False and result.stats["gate_reason"] == "run_failed"
    # 两类阻塞 Finding 并存：LLM 不可用（run 级）+ 候选块无引用（块级）
    reasons = {finding.reason_code for finding in result.findings if finding.blocking}
    assert {"llm_unavailable", "source_block_unmatched"}.issubset(reasons)
    # 合并门同样不放行（多文件规则集场景）
    merged = rsb.merge_source_coverages([clause_map.coverage], target_ratio=0.9)
    assert merged.gate_passed is False and merged.gate_reason == "run_failed"


def test_review_fix04_extraction_or_io_failure_is_reported_not_raised() -> None:
    """R4：不存在的路径 / 损坏的 xlsx 一律降级为 ``status="failed"``，绝不外抛。"""

    missing = mapper.build_clause_map(
        flags_snapshot=_snapshot("on"),
        file_path="/nonexistent/never-read.md",
        filename="never-read.md",
        llm=_FakeLLM([]),
    )
    assert missing.mode == "live" and missing.status == "failed"
    assert missing.clause_map is None and missing.findings
    finding = missing.findings[0]
    assert (finding.finding_type, finding.reason_code) == ("executability_violation", "extraction_failed")
    assert finding.blocking is True and finding.target_kind == "run"
    assert finding.evidence[0]["ref"]["file_name"] == "never-read.md"
    assert missing.stats["gate_passed"] is False and missing.stats["gate_reason"] == "run_failed"
    assert any("failed" in warning for warning in missing.warnings)

    broken = Path(tempfile.mkdtemp(prefix="e22-broken-")) / "broken.xlsx"
    broken.write_bytes(b"not a zip at all")
    damaged = mapper.build_clause_map(
        flags_snapshot=_snapshot("shadow"),
        file_path=str(broken),
        filename="broken.xlsx",
        llm=_FakeLLM([]),
    )
    assert damaged.mode == "shadow" and damaged.status == "failed"
    assert damaged.findings[0].reason_code == "extraction_failed"
    assert damaged.findings[0].evidence[0]["ref"]["error_type"] in {"BadZipFile", "InvalidFileException"}
    # 契约：failed 必须带阻塞 Finding，且不得携带 clause_map
    payload = {"mode": "live", "status": "failed", "clause_map": None, "findings": []}
    try:
        ClauseMapResult(**payload)
    except ValidationError:
        pass
    else:  # pragma: no cover - failed 无 Finding 必须被拒
        raise AssertionError("failed 结果必须带 run 级阻塞 Finding")


def test_review_fix05_merge_counts_by_key_not_by_input() -> None:
    """R5：同一 source 重复传入不得把覆盖率算成 1.0（去重 + 按 key 计数）。"""

    source = _source("rule.dg_transport.policy", "src.dg.rules")
    digest = _content_hash(source)
    raw_blocks = _build_blocks(source)
    categories = [BlockClassification(block=b.id, category="rule_candidate") for b in raw_blocks]
    referenced = {rsb.block_key(digest, "b1")}
    blocks = rsb.assign_destinations(raw_blocks, categories, referenced, source=digest)
    single = rsb.compute_source_coverage(
        blocks, source=digest, referenced_keys=referenced, target_ratio=0.9
    )
    assert single.ratio == round(1 / 6, 6)
    assert single.blocks_total == 6 and single.blocks_covered == 1

    merged = rsb.merge_source_coverages([single, single], target_ratio=0.9)
    assert merged.blocks_total == single.blocks_total == 6
    assert merged.blocks_covered == single.blocks_covered == len(merged.covered_keys) == 1
    assert merged.ratio == single.ratio
    assert merged.gate_passed == single.gate_passed and merged.gate_reason == single.gate_reason
    assert merged.uncovered_allowed == single.uncovered_allowed

    # 不同 source 才相加；其中一个是失败 run 时合并门必须失败
    other = _source("rule.edge.cases", "src.edge.rules")
    other_digest = _content_hash(other)
    other_blocks = _build_blocks(other)
    healthy = rsb.compute_source_coverage(other_blocks, source=other_digest, target_ratio=0.9)
    failed = rsb.compute_source_coverage(
        other_blocks, source=other_digest, target_ratio=0.9, run_failed=True
    )
    mixed = rsb.merge_source_coverages([single, failed], target_ratio=0.9)
    assert mixed.blocks_total == 6 + other_blocks.__len__()
    assert mixed.gate_passed is False and mixed.gate_reason == "run_failed"
    assert rsb.merge_source_coverages([single, healthy], target_ratio=0.9).run_failed is False


def test_review_fix06_contract_docs_state_dependency_and_id_boundary() -> None:
    """R6：契约文档如实声明依赖面与 Q10 的 id 稳定性后果（防"表述不实"复发）。"""

    import app.schemas.rule_clause as rule_clause

    module_doc = rsb.__doc__ or ""
    assert "不建连接" in module_doc and "sqlalchemy" in module_doc
    assert "不建连接" in (rule_clause.__doc__ or "")
    # Q10 的后果说明必须写在"建块"与"块契约"两处（审查明确点名的两个位置）
    assert "extractor_version" in (rsb.build_source_blocks.__doc__ or "")
    assert "extractor_version" in (SourceBlock.__doc__ or "")


def test_review_fix07_golden_gate_vocabulary_matches_e22() -> None:
    """R7：黄金集覆盖门口径已与 E2.2 收敛（blocking + 原因码 + 发布说明）。"""

    manifest = gs.load_manifest()
    checked = 0
    reason_codes: set[str] = set()
    for case in manifest["cases"]:
        expectation = case.get("expect") or {}
        coverage = expectation.get("source_coverage") or {}
        uncovered = list(coverage.get("uncovered_allowed") or [])
        if not uncovered:
            continue
        checked += 1
        findings = [
            finding
            for finding in expectation.get("findings") or []
            if str(finding.get("type")) == "source_uncovered"
        ]
        assert findings, case["id"]
        blocking = [finding for finding in findings if finding.get("blocking")]
        assert blocking, f"{case['id']}: 未覆盖块必须带 blocking Finding"
        for finding in blocking:
            reason_codes.add(str(finding["reason_code"]))
            assert str(finding["reason_code"]) in (
                rsb.REASON_BLOCK_UNCOVERED,
                rsb.REASON_BLOCK_UNMATCHED,
            ), finding
            assert str(finding["target_ref"]).removeprefix("source:") in uncovered, finding
    assert checked >= 1 and reason_codes
    dimension = next(
        item
        for item in manifest["coverage"]["dimensions"]
        if str(item["key"]) == "gate.source_coverage"
    )
    assert "100%" in str(dimension["requirement"])  # 发布仍需 100% 覆盖
    assert "shadow" in str(dimension["requirement"])


# ============================================================================
# 独立脚本入口
# ============================================================================


def _discover(namespace: Mapping[str, Any]) -> list[Callable[[], None]]:
    return [
        value
        for name, value in sorted(namespace.items())
        if name.startswith("test_") and callable(value)
    ]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    passed = failed = 0
    failures: list[str] = []
    for function in _discover(globals()):
        name = function.__name__
        try:
            function()
        except Exception as exc:  # noqa: BLE001 - 独立脚本需要打印全部失败
            failed += 1
            failures.append(name)
            print(f"[FAIL] {name} -> {exc}")
            traceback.print_exc()
        else:
            passed += 1
            print(f"[PASS] {name}")
    print(f"[RULE-CLAUSE-MAPPER] passed={passed} failed={failed}")
    if failures:
        print("失败用例: " + ", ".join(failures))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
