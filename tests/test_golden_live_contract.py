# -*- coding: utf-8 -*-
"""E5.5 / C1：live 结果**契约比较器**的离线契约测试（零 DB / 零网络 / 零 LLM）。

覆盖：

- 比较器对 manifest 两个 E5.5 目标用例做**全叶子变异扫描**：期望里每一个叶子字段被
  改坏，比较器都必须判失败（"逐字段比对"不是口号，是可证伪的性质）；
- ``normalized`` **逐字**比较：全角/半角冒号差异必须判不等（**不掩盖 A4**）；
- 未知 ``expect`` 键 ⇒ 失败（新增期望不得被静默忽略）；
- bbox 按 ``bbox_tolerance``（容差内通过 / 超差失败 / 人为改 bbox 必被抓住）；
- ``live_expect.py`` 是**离线纯净**模块（AST 守卫：零 app / 零 DB / 零网络 / 零动态 import）。
"""

from __future__ import annotations

import ast
import copy
import sys
import unicodedata
from pathlib import Path
from typing import Any, Mapping

_TEST_DIR = Path(__file__).resolve().parent
_GOLDEN_DIR = _TEST_DIR / "golden"
if str(_GOLDEN_DIR) not in sys.path:
    sys.path.insert(0, str(_GOLDEN_DIR))

import golden_schema as gs  # noqa: E402
import live_expect  # noqa: E402

#: 比较器**必须**能被离线导入（与 test_golden_manifest 同一张禁用前缀表，此处独立列出，
#: 避免"守卫跟着实现改"）。
FORBIDDEN_IMPORT_PREFIXES = (
    "requests",
    "httpx",
    "aiohttp",
    "urllib",
    "http",
    "socket",
    "smtplib",
    "openai",
    "anthropic",
    "dashscope",
    "app",
    "sqlalchemy",
    "psycopg2",
    "neo4j",
    "redis",
    "yaml",
)


def _manifest() -> dict[str, Any]:
    return gs.load_manifest()


def _cases() -> dict[str, dict[str, Any]]:
    return gs.case_index(_manifest())


#: E5.5 的**验收目标**用例（不是"随便挑两条"：这是本次专项的两条）。
TARGET_CASE_IDS = ("evidence.invoice.usd_note", "review.expense.remarks_missing")


def conforming_result(case: Mapping[str, Any]) -> dict[str, Any]:
    """按 ``expect`` 造一份"完全相符"的结果（比较器的正例输入）。

    以 ``expect`` 为源而不是拿真结果：这条用例要证的是**比较器本身**的性质
    （哪些差异必须被抓），不是链路正确性——后者见 ``test_golden_e55_offline.py``。
    """

    expect = case.get("expect") or {}
    result: dict[str, Any] = {"kind": case.get("kind")}
    for key, value in expect.items():
        if key == "legacy_field_absence":
            declared = value or {}
            absent = str(declared.get("absent_field") or "")
            # 实际值的形状由驱动器决定（预设清单 + 实测 absent 字段 + 旧字段键）；
            # 这里造一份"世界确实如此"的最小相符值。
            result[key] = {
                "document_type_preset_fields": list(
                    declared.get("document_type_preset_fields") or []
                ),
                "absent_fields": [absent],
                "legacy_extracted_fields": [],
            }
            continue
        result[key] = copy.deepcopy(value)
    return result


# ============================================================================
# A. 正例 / 反例
# ============================================================================


def test_a1_reference_results_pass_for_both_target_cases() -> None:
    cases = _cases()
    for case_id in TARGET_CASE_IDS:
        case = cases[case_id]
        outcome = live_expect.compare_case_result(case, conforming_result(case))
        assert outcome["ok"], (case_id, outcome["failures"])
        assert outcome["checked"] > 0, f"{case_id}: 比较器空转（checked=0）"


def test_a2_missing_or_extra_rows_are_caught() -> None:
    cases = _cases()
    case = cases["evidence.invoice.usd_note"]
    result = conforming_result(case)
    result["facts"] = result["facts"][:-1]
    outcome = live_expect.compare_case_result(case, result)
    assert not outcome["ok"]
    assert any(item["reason"] == "row_missing" for item in outcome["failures"])

    case = cases["review.expense.remarks_missing"]
    result = conforming_result(case)
    result["verdicts"] = result["verdicts"][:1]
    outcome = live_expect.compare_case_result(case, result)
    assert not outcome["ok"]
    assert any(item["reason"] == "verdict_count" for item in outcome["failures"])


def test_a3_verdicts_are_compared_by_position() -> None:
    """判定行**顺序即期望**（Q6"verdicts 有序相符"）：换序必须失败。"""

    case = _cases()["review.expense.low_legibility"]
    result = conforming_result(case)
    result["verdicts"] = list(reversed(result["verdicts"]))
    outcome = live_expect.compare_case_result(case, result)
    assert not outcome["ok"], "verdict 换序必须被抓"


def test_a7_legacy_field_absence_each_clause_has_teeth() -> None:
    """``legacy_field_absence`` 的四条判据逐条证伪（**不回声期望值**）。"""

    case = _cases()["evidence.invoice.usd_note"]
    absent = case["expect"]["legacy_field_absence"]["absent_field"]
    base = conforming_result(case)

    assert live_expect.compare_case_result(case, base)["ok"]

    # ① 预设清单不一致
    bad = copy.deepcopy(base)
    bad["legacy_field_absence"]["document_type_preset_fields"] = ["something_else"]
    assert not live_expect.compare_case_result(case, bad)["ok"]

    # ② 世界并没有把它判为 absent
    bad = copy.deepcopy(base)
    bad["legacy_field_absence"]["absent_fields"] = []
    outcome = live_expect.compare_case_result(case, bad)
    assert not outcome["ok"]
    assert any(
        item["reason"] == "field_not_discovered_absent" for item in outcome["failures"]
    )

    # ③ 期望自相矛盾（预设清单里居然有它）
    bad = copy.deepcopy(base)
    bad["legacy_field_absence"]["document_type_preset_fields"] = list(
        case["expect"]["legacy_field_absence"]["document_type_preset_fields"]
    ) + [absent]
    outcome = live_expect.compare_case_result(case, bad)
    assert not outcome["ok"]
    assert any(
        item["reason"] == "world_contradicts_absence" for item in outcome["failures"]
    )

    # ④ 旧链路居然提取到了它（"旧字段不含"被推翻）
    bad = copy.deepcopy(base)
    bad["legacy_field_absence"]["legacy_extracted_fields"] = [absent]
    outcome = live_expect.compare_case_result(case, bad)
    assert not outcome["ok"]
    assert any(item["reason"] == "legacy_field_present" for item in outcome["failures"])


def test_a8_unknown_expect_key_is_a_failure() -> None:
    case = _cases()["review.expense.remarks_missing"]
    mutated = copy.deepcopy(case)
    mutated["expect"]["brand_new_expectation"] = {"anything": 1}
    result = conforming_result(mutated)
    outcome = live_expect.compare_case_result(mutated, result)
    assert not outcome["ok"]
    assert [item["reason"] for item in outcome["failures"]] == ["unknown_expect_key"]


def test_a5_bbox_tolerance_has_both_directions() -> None:
    case = _cases()["evidence.invoice.usd_note"]
    expect_span = case["expect"]["spans"][0]
    tolerance = float(expect_span["bbox_tolerance"])

    inside = conforming_result(case)
    inside["spans"][0]["bbox"] = [
        float(value) + tolerance * 0.5 for value in expect_span["bbox"]
    ]
    assert live_expect.compare_case_result(case, inside)["ok"], "容差内必须通过"

    outside = conforming_result(case)
    outside["spans"][0]["bbox"] = [
        float(value) + tolerance * 3 for value in expect_span["bbox"]
    ]
    outcome = live_expect.compare_case_result(case, outside)
    assert not outcome["ok"], "超差必须失败"
    assert any(item["reason"] == "bbox_out_of_tolerance" for item in outcome["failures"])


def test_a6_mutation_sweep_over_every_expected_leaf() -> None:
    """**全叶子变异扫描**：期望里每个叶子被改坏，比较器都必须判失败。

    这是"逐字段比对"的可证伪形式：漏掉任何一个叶子（例如把 citation 的
    ``normalized`` 忘了比），扫描就会在这里暴露。
    """

    cases = _cases()
    for case_id in TARGET_CASE_IDS:
        case = cases[case_id]
        paths = _leaf_paths(case["expect"])
        # ``bbox_tolerance`` 是**容差声明**本身（比较时用作阈值，不作为取值），
        # 改它不构成"值不符"；另外扫描。``legacy_field_absence`` 是**语义**比对
        # （期望的键名与实际不同名），由 ``test_a7`` 单独逐条证伪。
        paths = [
            path
            for path in paths
            if path[-1] != "bbox_tolerance" and path[0] != "legacy_field_absence"
        ]
        assert len(paths) >= 20, f"{case_id}: 叶子太少（{len(paths)}），扫描没有意义"
        for path in paths:
            result = conforming_result(case)
            _mutate_leaf(result, path)
            outcome = live_expect.compare_case_result(case, result)
            assert not outcome["ok"], f"{case_id}: 变异未被抓住 -> {path}"


# ============================================================================
# B. ``normalized`` 逐字比较（A4）
# ============================================================================

_FULLWIDTH_REMARK = "备注：合计金额见明细清单"
_HALFWIDTH_REMARK = "备注:合计金额见明细清单"


def test_b1_nfkc_would_fold_the_colon_but_the_comparator_does_not() -> None:
    """比较器**不做** NFKC：全角/半角冒号差异必须判不等（否则 A4 会被掩盖）。"""

    assert unicodedata.normalize("NFKC", _FULLWIDTH_REMARK) == _HALFWIDTH_REMARK
    assert not live_expect._values_equal(
        {"text": _FULLWIDTH_REMARK}, {"text": _HALFWIDTH_REMARK}
    )
    assert not live_expect._values_equal(_FULLWIDTH_REMARK, _HALFWIDTH_REMARK)


def test_b2_pre_fix_expectation_would_be_caught_by_the_comparator() -> None:
    """把 manifest 的值倒回修正前（全角冒号）⇒ 与实际比较侧值**逐字不等**并被抓住。

    这条是 Q8b 的意义所在：修的是**数据**（期望值口径），不是把比较器降级成归一化比较。
    """

    case = copy.deepcopy(_cases()["review.expense.remarks_missing"])
    citation = case["expect"]["verdicts"][1]["citation"]
    assert citation["normalized"]["text"] == _HALFWIDTH_REMARK, "manifest 必须是比较侧口径"
    citation["normalized"]["text"] = _FULLWIDTH_REMARK  # 倒回 A4 缺陷形态

    result = conforming_result(case)
    result["verdicts"][1]["citation"]["normalized"]["text"] = _HALFWIDTH_REMARK
    outcome = live_expect.compare_case_result(case, result)
    assert not outcome["ok"], "全角/半角差异必须判不等（不掩盖 A4）"
    assert any(
        item["path"].endswith("citation.normalized") for item in outcome["failures"]
    ), outcome["failures"]


def test_b3_manifest_value_is_the_comparison_side_of_the_same_raw_text() -> None:
    """manifest 的 ``normalized`` 必须等于**同一 citation 的 raw** 的比较侧口径。"""

    case = _cases()["review.expense.remarks_missing"]
    citation = case["expect"]["verdicts"][1]["citation"]
    raw = str(citation["raw"])
    comparison_side = unicodedata.normalize("NFKC", raw)
    comparison_side = " ".join(comparison_side.split())
    assert citation["normalized"] == {"text": comparison_side}
    assert citation["span_text_contains"] in raw


# ============================================================================
# C. 离线纯净（AST 守卫）
# ============================================================================


def test_c1_live_expect_is_offline_pure() -> None:
    path = _GOLDEN_DIR / "live_expect.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Call):
            name = ""
            if isinstance(node.func, ast.Name):
                name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                name = node.func.attr
            assert name not in ("import_module", "__import__"), f"{path.name} 动态 import"
    for module in imported:
        for prefix in FORBIDDEN_IMPORT_PREFIXES:
            assert not module.startswith(prefix), f"{path.name} 违规 import: {module}"


def test_c2_guard_has_teeth_on_planted_probe(tmp_path: Path) -> None:
    """植入探针反证：上面那条守卫真的看得见违规写法。"""

    probe = tmp_path / "probe_live_expect.py"
    probe.write_text(
        "# -*- coding: utf-8 -*-\n"
        "import importlib\n"
        "import socket\n"
        "from app.services import evidence_planner\n"
        "importlib.import_module('app.services.evidence_planner')\n",
        encoding="utf-8",
    )
    tree = ast.parse(probe.read_text(encoding="utf-8"))
    imported: set[str] = set()
    dynamic: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Call):
            name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            if name in ("import_module", "__import__"):
                dynamic.append(name)
    offenders = [
        module
        for module in imported
        for prefix in FORBIDDEN_IMPORT_PREFIXES
        if module.startswith(prefix)
    ]
    assert sorted(offenders) == ["app.services", "socket"], offenders
    assert dynamic == ["import_module"], dynamic


# ============================================================================
# 叶子路径工具（变异扫描）
# ============================================================================


def _leaf_paths(node: Any, prefix: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    if isinstance(node, Mapping):
        out: list[tuple[Any, ...]] = []
        for key, value in node.items():
            out.extend(_leaf_paths(value, prefix + (key,)))
        return out
    if isinstance(node, (list, tuple)):
        out = []
        for index, value in enumerate(node):
            out.extend(_leaf_paths(value, prefix + (index,)))
        return out
    return [prefix]


def _mutate_leaf(result: Any, path: tuple[Any, ...]) -> None:
    cursor = result
    for step in path[:-1]:
        cursor = cursor[step]
    last = path[-1]
    original = cursor[last]
    if isinstance(original, bool):
        cursor[last] = not original
    elif isinstance(original, (int, float)):
        cursor[last] = original + 7
    elif original is None:
        cursor[last] = "mutated"
    else:
        cursor[last] = f"{original}#mutated"


if __name__ == "__main__":  # pragma: no cover - 便于单文件直跑
    import pytest

    raise SystemExit(pytest.main([__file__, "-q"]))
