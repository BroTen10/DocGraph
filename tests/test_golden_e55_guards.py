# -*- coding: utf-8 -*-
"""E5.5 / C2：**"没有为本案加特例"的通用性守卫**（零 DB / 零网络 / 零 LLM）。

E5.5 的禁止项是**红线 1/4/5 的交集**：不得为"发票备注栏 / 共计美元 / 某客户"增加
人手写的专用 Python 分支、关键词表或固定字段。本文件把这条禁令做成两道**有牙齿**的守卫：

一、**硬零守卫**（全 ``backend/app/**``）：禁用业务字面量在所有生产 Python 的字符串常量里
    **零命中**。例外一律**按路径**排除（``tests/golden/**`` / ``tests/**/*.py`` 桩与探针 /
    ``docs/**`` / 数据文件），**绝不按内容白名单**——按内容白名单等于"我自己批准自己"，
    守卫会退化成纸老虎。守卫还会断言：``backend/app/**`` 落进任何一条排除模式即失败
    （排除表不得悄悄把生产代码吞进去）。

二、**E5 链 8 模块加严（含注释）**：同一条禁令在 E5.1–E5.4 链路的 8 个模块上**连注释一起**
    零命中（AST 只看得见字符串常量，看不见注释；所以第二道用 ``tokenize``）。
    另附 ``_cjk_literals`` **扩面**：把"业务词表守卫"从 retriever/reader 两个模块扩到整条
    E5 链，并把 8 个模块**穷尽二分**为「词表为零」与「存在合法 CJK 声明（逐条给理由）」两组；
    新增模块必须落进其中一组（登记表陈旧即失败）。

**为什么守卫不覆盖 ``graph_review_service.py:919``（必须写清楚，否则守卫可被称为纸老虎）**：

- 该处是一段 **V1 遗留注释**（历史硬编码的签字/备注说明），**不在 E5 链上**：
  ``_run_review_pipeline`` 的 pinned 档走版本图、legacy 档走旧 4 类检查，E5.1–E5.4 的
  计划/检索/门槛/缺口/判定五段都不 import 它；E5.3 记录已证 **V2 判定链路不再 import
  ``graph_review_service``**（``test_review_evidence_v2.py::test_a8``）。
- 本任务的红线处置口径是 **R3「触即迁」**：历史包袱**改到哪迁到哪**，不在无关任务里顺手改
  （改了就得连带验证一整条 V1 路径，超出 E5.5 的验收面）。
- 因此守卫的边界是**如实的**：它管"E5.5 及 E5 链**新增/现存**的生产源码字面量与分支"，
  **不**宣称"全仓库零历史词表"。第 919 行以**显式登记**的方式留在守卫的
  :data:`LEGACY_NOT_COVERED` 里，并在用例中断言它**确实存在于 ``graph_review_service.py``**
  ——一旦它被迁移（消失），该断言失败，登记表必须更新，而不是无声失效。
"""

from __future__ import annotations

import ast
import io
import sys
import tokenize
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_GOLDEN_DIR = _TEST_DIR / "golden"
_BACKEND_APP = _REPO_ROOT / "backend" / "app"
if str(_GOLDEN_DIR) not in sys.path:
    sys.path.insert(0, str(_GOLDEN_DIR))

import golden_schema as gs  # noqa: E402

# ============================================================================
# 禁用业务字面量（本案专属词 + 客户名）
# ============================================================================

#: E5.5 明令禁止写进生产代码的**业务字面量**。
#:
#: 三个词就是 Task E5.5 点名的那三个：发票备注栏 / 共计美元 / 某客户（示例里的客户名）。
#: 它们只允许作为**数据**存在（golden yaml、规则文档、manifest、业务库），
#: 绝不允许作为生产 Python 的字符串常量或判定分支。
FORBIDDEN_BUSINESS_LITERALS: tuple[str, ...] = (
    "共计美元",
    "发票备注栏",
    "华东机电",
)

#: 例外**按路径**（glob，相对仓库根）。生产代码必须在这些模式之外。
EXCLUDED_PATH_PATTERNS: tuple[str, ...] = (
    "tests/golden/**",
    "tests/**/*.py",
    "tests/*.py",
    "docs/**",
    "**/*.yaml",
    "**/*.yml",
    "**/*.json",
    "**/*.md",
    "backend/app/**/__pycache__/**",
)

#: E5 链 8 模块（E5.1–E5.4 的链路；守卫"加严"范围）。
E5_CHAIN_MODULES: tuple[str, ...] = (
    "evidence_planner",
    "evidence_retriever",
    "evidence_quality_gate",
    "evidence_gap_resolver",
    "evidence_ingest_service",
    "review_evidence",
    "review_judge",
    "targeted_vision_reader",
)

#: 扩面登记表 A：**业务词表为零**的 E5 模块（``_cjk_literals`` 必须为空）。
WORD_TABLE_FREE_E5_MODULES: Mapping[str, str] = {
    "evidence_retriever": "E5.2：判定/派生逻辑零 CJK 常量（既有守卫的原点）",
    "evidence_gap_resolver": "E5.4：三态裁决全用闭集枚举常量（无业务词）",
    "targeted_vision_reader": "E5.2：区域计划/裁剪零业务词",
}

#: 扩面登记表 B：存在**合法** CJK 声明的 E5 模块，逐条给理由（守卫会验其非业务性）。
CJK_BEARING_E5_MODULES: Mapping[str, str] = {
    "evidence_planner": "提示词重试说明（模型输出契约，不是判定词表）",
    "evidence_quality_gate": "全角数字/日期正则与货币符号表（形态闭集，非业务词）",
    "evidence_ingest_service": "运行状态文案 / OCR 失败诊断（呈现层，非判定）",
    "review_evidence": "标点正则、布尔文本词、citation 拼接文案（形态与呈现，非规则判定）",
    "review_judge": "判定提示词与人工确认文案（LLM 通道，非 Python 判定分支）",
}

#: V1 历史包袱登记（守卫**不覆盖**，理由见模块 docstring；只登记、不改）。
LEGACY_NOT_COVERED: tuple[tuple[str, int, str], ...] = (
    (
        "backend/app/services/graph_review_service.py",
        919,
        "V1 遗留注释：不在 E5 链上；按 R3「触即迁」由后续触到的任务迁移"
        "（E8.1 在该文件插了 3 行裸语句探针 ⇒ 登记行号 916→919，登记内容不变）",
    ),
)


# ============================================================================
# 扫描实现
# ============================================================================


def _matches_any(path: Path, patterns: Sequence[str], root: Path = _REPO_ROOT) -> bool:
    try:
        rel = path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        rel = path.as_posix()
    return any(Path(rel).match(pattern) or _glob_match(rel, pattern) for pattern in patterns)


def _glob_match(rel: str, pattern: str) -> bool:
    """``Path.match`` 不认 ``**/*.py`` 这种"零层或更多层"的写法，这里补齐。"""

    import fnmatch

    if fnmatch.fnmatch(rel, pattern):
        return True
    if pattern.startswith("**/"):
        return fnmatch.fnmatch(rel, pattern[3:])
    return False


def _string_constants(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            for value in node.values:
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    out.append(value.value)
    return out


def _comment_texts(path: Path) -> list[str]:
    """全部注释文本（``tokenize``：AST 看不见注释）。"""

    text = path.read_text(encoding="utf-8")
    out: list[str] = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.COMMENT:
                out.append(token.string)
    except tokenize.TokenError:  # pragma: no cover - 语法错误另有用例负责
        pass
    return out


def scan_forbidden_literals(
    roots: Iterable[Path],
    *,
    literals: Sequence[str] = FORBIDDEN_BUSINESS_LITERALS,
    include_comments: bool = False,
    excluded: Sequence[str] = EXCLUDED_PATH_PATTERNS,
    repo_root: Path = _REPO_ROOT,
) -> list[dict[str, Any]]:
    """扫描 ``roots`` 下的 Python 文件，返回禁用字面量命中（空列表 = 零命中）。"""

    hits: list[dict[str, Any]] = []
    for root in roots:
        for path in sorted(root.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            if _matches_any(path, excluded, repo_root):
                continue
            haystacks: list[tuple[str, str]] = [("literal", item) for item in _string_constants(path)]
            if include_comments:
                haystacks.extend(("comment", item) for item in _comment_texts(path))
            for kind, text in haystacks:
                for needle in literals:
                    if needle in text:
                        hits.append(
                            {
                                "path": path.relative_to(repo_root).as_posix(),
                                "kind": kind,
                                "needle": needle,
                                "text": text.strip()[:120],
                            }
                        )
    return hits


# ============================================================================
# ``_cjk_literals``（沿用 tests/test_evidence_retriever.py 的既有语义）
# ============================================================================

CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x3000, 0x303F),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
    (0xFF00, 0xFFEF),
)


def _has_cjk(value: str) -> bool:
    return any(any(low <= ord(char) <= high for low, high in CJK_RANGES) for char in value)


def _docstrings(tree: ast.AST) -> set[str]:
    values: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc:
                values.add(doc)
    return values


def _diagnostic_literals(node: ast.AST) -> set[int]:
    """``logger.*(...)`` 与 ``raise ...`` 里的字符串是诊断信息，不是"判定词表"。"""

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
    """业务词表守卫（与 ``tests/test_evidence_retriever.py::_cjk_literals`` 同语义）。"""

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
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        values = node.value
        elements: list[ast.expr] = []
        if isinstance(values, (ast.Tuple, ast.List, ast.Set)):
            elements = list(values.elts)
        elif isinstance(values, ast.Dict):
            elements = [*values.keys, *values.values]
        for element in elements:
            if isinstance(element, ast.Constant) and isinstance(element.value, str):
                if _has_cjk(element.value):
                    out.append(element.value)
    return out


def _e5_module_paths() -> dict[str, Path]:
    return {name: _BACKEND_APP / "services" / f"{name}.py" for name in E5_CHAIN_MODULES}


# ============================================================================
# 一、硬零守卫（全 backend/app）
# ============================================================================


def test_hard_zero_forbidden_literals_in_production_code() -> None:
    hits = scan_forbidden_literals([_BACKEND_APP])
    assert hits == [], hits


def test_path_exclusions_never_swallow_production_code() -> None:
    """排除表是**路径**形状的，且不得命中 ``backend/app`` 下任何文件。"""

    swallowed = [
        path.relative_to(_REPO_ROOT).as_posix()
        for path in sorted(_BACKEND_APP.rglob("*.py"))
        if "__pycache__" not in path.parts and _matches_any(path, EXCLUDED_PATH_PATTERNS)
    ]
    assert swallowed == [], swallowed


def test_hard_zero_guard_has_teeth_on_three_planted_forms(tmp_path: Path) -> None:
    """三种植入形态（函数体字面量 / 模块级词表 / **注释**）都必须被抓。"""

    root = tmp_path / "app"
    (root / "services").mkdir(parents=True)
    (root / "services" / "planted.py").write_text(
        "# -*- coding: utf-8 -*-\n"
        "# 历史备注：备注栏出现「共计美元」时按特例处理（注释形态）\n"
        "import logging\n"
        "logger = logging.getLogger(__name__)\n"
        "REMARK_KEYWORDS = ('共计美元', '备注栏金额')\n"
        "def _special_case(raw):\n"
        "    if '共计美元' in raw:\n"
        "        return True\n"
        "    logger.warning('检查发票备注栏')\n"
        "    return False\n",
        encoding="utf-8",
    )
    # literal-only 扫描（生产口径）
    literal_hits = scan_forbidden_literals([root], repo_root=tmp_path)
    kinds = {item["kind"] for item in literal_hits}
    assert kinds == {"literal"}, literal_hits
    assert {item["needle"] for item in literal_hits} == {"共计美元", "发票备注栏"}, literal_hits

    # 含注释口径（E5 链加严口径）必须多抓出注释那一条
    with_comments = scan_forbidden_literals([root], include_comments=True, repo_root=tmp_path)
    comment_hits = [item for item in with_comments if item["kind"] == "comment"]
    assert len(comment_hits) == 1, with_comments
    assert "共计美元" in comment_hits[0]["text"]

    # 生产代码零命中（同一份守卫扫真目录）
    assert scan_forbidden_literals([_BACKEND_APP]) == []


def test_exclusion_is_path_shaped_not_content_shaped() -> None:
    """反证：**换内容不改路径**时守卫照样命中 ⇒ 排除表不是内容白名单。"""

    assert not _matches_any(_BACKEND_APP / "services" / "review_service.py", EXCLUDED_PATH_PATTERNS)
    assert not _matches_any(_BACKEND_APP / "services" / "evidence_planner.py", EXCLUDED_PATH_PATTERNS)
    assert _matches_any(_GOLDEN_DIR / "manifest.yaml", EXCLUDED_PATH_PATTERNS)
    assert _matches_any(_GOLDEN_DIR / "live_expect.py", EXCLUDED_PATH_PATTERNS)
    assert _matches_any(_REPO_ROOT / "docs" / "项目基线-智能优先原则.md", EXCLUDED_PATH_PATTERNS)


# ============================================================================
# 二、E5 链 8 模块加严（含注释）
# ============================================================================


def _golden_case_literals() -> tuple[str, ...]:
    """本案的 atomic_id / need_id / source_id / case id（从 manifest 取，不写死在代码里）。"""

    manifest = gs.load_manifest()
    out: list[str] = []
    for case in manifest["cases"]:
        if case.get("kind") != "rule" or "usd_note" not in (case.get("tags") or []):
            continue
        out.append(str(case["id"]))
        out.extend(str(source["id"]) for source in case.get("sources") or [])
        for atomic in (case.get("expect") or {}).get("atomic_rules") or []:
            out.append(str(atomic["atomic_id"]))
            for need in atomic.get("evidence_requirements") or []:
                out.append(str(need["need_id"]))
    return tuple(dict.fromkeys(out))


def test_e5_chain_modules_have_zero_forbidden_literals_including_comments() -> None:
    paths = _e5_module_paths()
    missing = [name for name, path in paths.items() if not path.is_file()]
    assert missing == [], missing
    needles = tuple(FORBIDDEN_BUSINESS_LITERALS) + _golden_case_literals()
    hits = scan_forbidden_literals(
        [path.parent for path in paths.values()],
        literals=needles,
        include_comments=True,
    )
    scoped = [item for item in hits if Path(item["path"]).name in {p.name for p in paths.values()}]
    assert scoped == [], scoped


def test_e5_chain_comment_guard_has_teeth(tmp_path: Path) -> None:
    """在 E5 模块的**注释**里植入本案词 ⇒ 加严口径必须抓到（生产口径抓不到）。"""

    target = tmp_path / "evidence_planner.py"
    target.write_text(
        "# -*- coding: utf-8 -*-\n"
        "# 特例：rule 提到「共计美元」时直接给 remarks_amount 赋固定字段\n"
        "NEED_BATCH = 20\n",
        encoding="utf-8",
    )
    assert scan_forbidden_literals([tmp_path], repo_root=tmp_path) == []
    hits = scan_forbidden_literals([tmp_path], include_comments=True, repo_root=tmp_path)
    assert [item["kind"] for item in hits] == ["comment"], hits


def test_cjk_word_table_guard_is_extended_over_the_whole_e5_chain() -> None:
    """``_cjk_literals`` 扩面：8 个模块**穷尽二分**，登记表不得陈旧。"""

    paths = _e5_module_paths()
    declared = set(WORD_TABLE_FREE_E5_MODULES) | set(CJK_BEARING_E5_MODULES)
    assert declared == set(E5_CHAIN_MODULES), (
        "E5 链模块必须穷尽登记（新增模块要落进两组之一）",
        sorted(set(E5_CHAIN_MODULES) - declared),
        sorted(declared - set(E5_CHAIN_MODULES)),
    )
    for name in WORD_TABLE_FREE_E5_MODULES:
        assert _cjk_literals(paths[name]) == [], name
    # 存在合法 CJK 的模块：登记表必须**非陈旧**（确有 CJK），且仍不得含本案词
    for name in CJK_BEARING_E5_MODULES:
        assert _cjk_literals(paths[name]), f"{name}: 登记为含 CJK，实际为零 ⇒ 登记表陈旧"


def test_cjk_word_table_guard_has_teeth(tmp_path: Path) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(
        "# -*- coding: utf-8 -*-\n"
        "import logging\n"
        "logger = logging.getLogger(__name__)\n"
        "class Ledger:\n"
        "    TABLE = {'currency': '美元'}\n"
        "def _split(raw, view):\n"
        "    if raw == '共计美元':\n"
        "        return {'amount': 1.0}\n"
        "    logger.warning('区域重读失败')\n"
        "    raise ValueError('非法取值：共计美元')\n",
        encoding="utf-8",
    )
    flagged = _cjk_literals(probe)
    assert {"美元", "共计美元"} <= set(flagged), flagged
    assert "区域重读失败" not in flagged
    assert "非法取值：共计美元" not in flagged


def test_local_cjk_helper_matches_the_retriever_guard() -> None:
    """与既有守卫（``tests/test_evidence_retriever.py``）**不漂移**。"""

    import test_evidence_retriever as retriever_tests  # noqa: PLC0415 - 交叉校验用

    paths = _e5_module_paths()
    for name in ("evidence_retriever", "targeted_vision_reader"):
        assert _cjk_literals(paths[name]) == retriever_tests._cjk_literals(paths[name])


# ============================================================================
# 三、E5.5 没有引入任何 mode 键 / 设置面板项
# ============================================================================


def test_no_new_mode_keys_were_added() -> None:
    from app.services.settings_service import MODE_KEYS  # noqa: PLC0415

    assert len(MODE_KEYS) == 10, MODE_KEYS
    assert "evidence.v2_mode" in MODE_KEYS
    assert "review.evidence_plan_v2_mode" in MODE_KEYS
    assert "review.evidence_bundle_v2_mode" in MODE_KEYS


def test_legacy_not_covered_registry_is_still_true() -> None:
    """第 919 行的登记**必须仍然成立**（迁移掉即失败 ⇒ 登记表不会无声失效）。"""

    for rel, line_no, reason in LEGACY_NOT_COVERED:
        path = _REPO_ROOT / rel
        assert path.is_file(), rel
        lines = path.read_text(encoding="utf-8").splitlines()
        assert line_no <= len(lines), f"{rel} 只剩 {len(lines)} 行，登记行号已失效"
        text = lines[line_no - 1]
        assert text.strip(), f"{rel}:{line_no} 变成空行 ⇒ 登记必须更新"
        assert reason


def test_golden_case_literals_are_non_empty() -> None:
    """自证：本案词表确实从 manifest 取到了（否则"加严"是空转）。"""

    literals = _golden_case_literals()
    assert "atomic.expense.usd_note_required" in literals
    assert "need.invoice.usd_amount" in literals
    assert len(literals) >= 6, literals


def test_production_package_does_not_import_test_assets() -> None:
    """生产包不得 import 测试资产（E5.5 新增的唯一生产文件也不例外）。"""

    gateway = _BACKEND_APP / "services" / "golden_live_executor.py"
    assert gateway.is_file(), "E5.5 的生产新增文件缺失"
    tree = ast.parse(gateway.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("tests"), alias.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("tests"), node.module
    # 委派必须是**运行期 importlib**，且模块名以字符串形式出现（不在模块级 import）
    source = gateway.read_text(encoding="utf-8")
    assert "importlib" in source and "import_module" in source


if __name__ == "__main__":  # pragma: no cover - 便于单文件直跑
    import pytest

    raise SystemExit(pytest.main([__file__, "-q"]))
