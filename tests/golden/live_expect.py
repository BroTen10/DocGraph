# -*- coding: utf-8 -*-
"""live 执行结果的**契约比较器**（Task E5.5 / C1）——纯函数、离线、零第三方依赖。

为什么单独一个模块
------------------

E5.5 之前，live 宿主的比对是**三条就地写法**（review 只比 verdict 序列、rule 只比
``blocks_covered``、evidence 只断言 ``facts`` 非空）。那种比对有一个致命性质：
**它自己能过，却说不出哪里不符**；而 E5.5 的全部价值是"证明新架构解决通用问题"，
一旦 live 结果与 manifest 不符，必须能**逐字段**指出差异。

因此这里把比对收成一份可离线单测的**纯函数**：

- 输入是 manifest 的 ``case``（唯一预期真相源）与执行器返回的结果映射；
- 输出 ``{"ok": bool, "failures": [...], "checked": int}``，每条 failure 带
  ``path/expected/actual/reason``；
- **零 I/O、零 app 依赖、零网络**（本模块只 import ``math``/``typing``，AST 守卫钉住）。

两条**故意的严格性**（都是 E5.5 的验收要求，不是风格偏好）
-----------------------------------------------------------

1. **``normalized`` 逐字比较，绝不做 NFKC**。
   证据面的 ``normalized`` 是"比较侧口径"（如文本事实为 NFKC + 折叠空白后的字符串）。
   比较器**不再**对期望值或实际值做任何再归一：全角/半角冒号（``：`` vs ``:``）的差异
   **必须判不等**。理由：A4 缺陷（manifest 期望值写成全角冒号、链路派生值恒为半角）
   正是靠"逐字比较"才暴露；若比较器做归一化，唯一能发现该缺陷的门就被降级成纸老虎。
   反过来说，**期望值必须写成比较侧口径**（Q8b 已在 manifest 修 1 处）。

2. **未知的 ``expect`` 键直接判失败**（``unknown_expect_key``）。
   比较器只认识白名单里的字段；manifest 新增一个期望键而比较器"顺手忽略"，
   等价于把该期望静默作废。宁可失败，不要静默。

行匹配策略：证据行按**自然键**匹配（源 + 页码/表名 + 类别/字段…），判定行按**位置**
匹配（``verdicts`` 的顺序本身是 manifest 的期望，见 Q6"verdicts 有序相符"）。
"""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

__all__ = [
    "EVIDENCE_EXPECT_KEYS",
    "REVIEW_EXPECT_KEYS",
    "RULE_EXPECT_KEYS",
    "bbox_close",
    "compare_case_result",
]

#: 比较器认识的 ``expect`` 键（按 kind 分）。未列出的键 ⇒ ``unknown_expect_key`` 失败。
EVIDENCE_EXPECT_KEYS: tuple[str, ...] = (
    "needs",
    "pages",
    "spans",
    "facts",
    "tables",
    "quality_anomalies",
    "legacy_field_absence",
)
REVIEW_EXPECT_KEYS: tuple[str, ...] = (
    "evidence_scenario",
    "documents",
    "verdicts",
    "metrics",
)
RULE_EXPECT_KEYS: tuple[str, ...] = (
    "source_coverage",
    "atomic_rules",
    "findings",
    "dedup_conflict",
)

_EXPECT_KEYS_BY_KIND: Mapping[str, tuple[str, ...]] = {
    "evidence": EVIDENCE_EXPECT_KEYS,
    "review": REVIEW_EXPECT_KEYS,
    "rule": RULE_EXPECT_KEYS,
}

#: 浮点比较的相对容差：只用于吸收 JSON 往返的表示误差（不是"业务容差"）。
_REL_TOL = 1e-9
_ABS_TOL = 1e-9

#: 各列表字段的行身份键（自然键；不含值本身，否则"值写错"会变成"行缺失"）。
_ROW_KEYS: Mapping[str, tuple[str, ...]] = {
    "pages": ("source", "page"),
    "spans": ("source", "page", "kind", "text"),
    "facts": ("source", "need_id", "field", "status", "page"),
    "tables": ("source", "page", "sheet"),
    "quality_anomalies": ("code", "page"),
    "documents": ("id",),
    "atomic_rules": ("atomic_id",),
    "findings": ("type", "target_ref"),
}


# ============================================================================
# 基础比较原语
# ============================================================================


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _numbers_close(left: Any, right: Any) -> bool:
    return math.isclose(
        float(left), float(right), rel_tol=_REL_TOL, abs_tol=_ABS_TOL
    )


def _values_equal(expected: Any, actual: Any) -> bool:
    """**逐字**相等：数字按数值（吸收 JSON 往返误差），其余按 ``==`` 且类型不混。"""

    if expected is None or actual is None:
        return expected is None and actual is None
    if _is_number(expected) and _is_number(actual):
        return _numbers_close(expected, actual)
    if isinstance(expected, bool) != isinstance(actual, bool):
        # ``True == 1`` 在 Python 里成立，但"布尔被当成数字"是类型错误，必须判不等。
        return False
    if isinstance(expected, Mapping) and isinstance(actual, Mapping):
        if set(map(str, expected)) != set(map(str, actual)):
            return False
        return all(_values_equal(expected[key], actual[key]) for key in expected)
    if isinstance(expected, (list, tuple)) and isinstance(actual, (list, tuple)):
        if len(expected) != len(actual):
            return False
        return all(_values_equal(a, b) for a, b in zip(expected, actual))
    if isinstance(expected, (Mapping, list, tuple)) or isinstance(
        actual, (Mapping, list, tuple)
    ):
        return False
    return expected == actual


def bbox_close(expected: Sequence[Any], actual: Sequence[Any], tolerance: float) -> bool:
    """bbox 按 ``tolerance`` 逐分量比较（点数；manifest 用 ``bbox_tolerance`` 声明）。"""

    if not isinstance(actual, (list, tuple)) or len(actual) != len(expected):
        return False
    try:
        return all(
            abs(float(left) - float(right)) <= float(tolerance) + 1e-9
            for left, right in zip(expected, actual)
        )
    except (TypeError, ValueError):
        return False


def _row_key(row: Mapping[str, Any], keys: Sequence[str]) -> tuple[Any, ...]:
    return tuple(row.get(key) for key in keys)


def _diff(path: str, expected: Any, actual: Any, reason: str) -> dict[str, Any]:
    return {"path": path, "expected": expected, "actual": actual, "reason": reason}


# ============================================================================
# 主入口
# ============================================================================


def compare_case_result(case: Mapping[str, Any], result: Mapping[str, Any]) -> dict[str, Any]:
    """把执行器结果与 manifest ``expect`` **逐字段**比对。

    返回 ``{"ok": bool, "failures": [ {...} ], "checked": int}``；``checked`` 是实际
    比较过的叶子字段数（用于"比较器没空转"的自证，见契约测试）。
    """

    failures: list[dict[str, Any]] = []
    checked = 0
    kind = str(case.get("kind") or "")
    expect = case.get("expect")
    if not isinstance(expect, Mapping):
        return {"ok": False, "failures": [_diff("expect", "映射", expect, "expect_missing")], "checked": 0}
    if not isinstance(result, Mapping):
        return {
            "ok": False,
            "failures": [_diff("result", "映射", type(result).__name__, "result_not_mapping")],
            "checked": 0,
        }

    known = _EXPECT_KEYS_BY_KIND.get(kind, ())
    if not known:
        failures.append(_diff("kind", sorted(_EXPECT_KEYS_BY_KIND), kind, "unknown_kind"))

    for key in expect:
        if str(key) not in known:
            failures.append(
                _diff(str(key), "已注册的期望键", expect[key], "unknown_expect_key")
            )

    if kind == "review":
        checked += _compare_review(expect, result, failures)
    elif kind == "rule":
        checked += _compare_rule(expect, result, failures)
    else:
        checked += _compare_evidence(expect, result, failures)

    return {"ok": not failures, "failures": failures, "checked": checked}


# ---------------------------------------------------------------- 通用列表


def _compare_rows(
    *,
    name: str,
    expected_rows: Sequence[Any],
    actual_rows: Any,
    failures: list[dict[str, Any]],
    tolerance_keys: Sequence[str] = (),
) -> int:
    """按键匹配的比较（顺序无关）：期望行必须一条不少地命中实际行，字段逐个相等。"""

    checked = 0
    if not isinstance(actual_rows, Sequence) or isinstance(actual_rows, (str, bytes)):
        failures.append(_diff(name, "序列", type(actual_rows).__name__, "not_a_sequence"))
        return checked
    keys = _ROW_KEYS.get(name, ())
    actual_index: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in actual_rows:
        if isinstance(row, Mapping):
            actual_index.setdefault(_row_key(row, keys), dict(row))
    for position, expected in enumerate(expected_rows):
        if not isinstance(expected, Mapping):
            failures.append(_diff(f"{name}[{position}]", "映射", expected, "expect_row_not_mapping"))
            checked += 1
            continue
        key = _row_key(expected, keys)
        actual = actual_index.get(key)
        label = f"{name}[{key!r}]"
        if actual is None:
            failures.append(_diff(label, expected, None, "row_missing"))
            checked += 1
            continue
        tolerance = expected.get("bbox_tolerance")
        for field, want in expected.items():
            if field in tolerance_keys:
                continue
            got = actual.get(field)
            if field == "bbox" and tolerance is not None and isinstance(want, (list, tuple)):
                if not bbox_close(want, got or [], float(tolerance)):
                    failures.append(_diff(f"{label}.bbox", want, got, "bbox_out_of_tolerance"))
                checked += 1
                continue
            if field in keys:
                continue
            if not _values_equal(want, got):
                failures.append(_diff(f"{label}.{field}", want, got, "value_mismatch"))
            checked += 1
    return checked


def _compare_mapping(
    *,
    name: str,
    expected: Any,
    actual: Any,
    failures: list[dict[str, Any]],
) -> int:
    checked = 0
    if not isinstance(expected, Mapping):
        return checked
    if not isinstance(actual, Mapping):
        failures.append(_diff(name, "映射", type(actual).__name__, "not_a_mapping"))
        return checked
    for key, want in expected.items():
        got = actual.get(key)
        if not _values_equal(want, got):
            failures.append(_diff(f"{name}.{key}", want, got, "value_mismatch"))
        checked += 1
    return checked


# ---------------------------------------------------------------- evidence


def _compare_evidence(
    expect: Mapping[str, Any], result: Mapping[str, Any], failures: list[dict[str, Any]]
) -> int:
    checked = 0
    for name in ("pages", "spans", "facts", "tables", "quality_anomalies"):
        if name not in expect:
            continue
        checked += _compare_rows(
            name=name,
            expected_rows=list(expect.get(name) or []),
            actual_rows=result.get(name),
            failures=failures,
            tolerance_keys=("bbox_tolerance",),
        )
    if "needs" in expect:
        want = [str(item) for item in (expect.get("needs") or [])]
        got = result.get("needs")
        actual = [str(item) for item in got] if isinstance(got, Sequence) and not isinstance(got, (str, bytes)) else got
        if not _values_equal(want, actual):
            failures.append(_diff("needs", want, actual, "value_mismatch"))
        checked += 1
    if "legacy_field_absence" in expect:
        checked += _compare_legacy_absence(
            expect.get("legacy_field_absence"), result.get("legacy_field_absence"), failures
        )
    return checked


def _compare_legacy_absence(
    expected: Any, actual: Any, failures: list[dict[str, Any]]
) -> int:
    """旧链路「取不到该字段」的语义比对（**不回声期望值**）。

    期望声明两件事：DocumentType 预设字段清单、以及**哪个字段不在其中**。
    实际值由驱动器**从世界读数**得出三件事：预设清单 / 计划里确实不在预设清单中的字段 /
    旧链路 ``extracted_fields`` 实际持有的键。判据：

    1. 预设清单**逐字**相等（含顺序：那是世界构建的事实）；
    2. 期望的 ``absent_field`` **确实**被世界判为 absent（落在 ``absent_fields``）；
    3. 它**确实不在**预设清单里；
    4. 它**确实不在**旧链路 ```extracted_fields``` 的键里 —— 这才是"旧字段不含"的实测。
    """

    if not isinstance(expected, Mapping):
        return 0
    if not isinstance(actual, Mapping):
        failures.append(_diff("legacy_field_absence", "映射", actual, "not_a_mapping"))
        return 1
    checked = 0
    preset_expected = [str(item) for item in expected.get("document_type_preset_fields") or []]
    preset_actual = actual.get("document_type_preset_fields")
    if not _values_equal(preset_expected, [str(item) for item in preset_actual or []]):
        failures.append(
            _diff("legacy_field_absence.document_type_preset_fields", preset_expected, preset_actual, "value_mismatch")
        )
    checked += 1
    absent_field = str(expected.get("absent_field") or "")
    if absent_field not in [str(item) for item in actual.get("absent_fields") or []]:
        failures.append(
            _diff(
                "legacy_field_absence.absent_fields",
                f"必须含 {absent_field}",
                actual.get("absent_fields"),
                "field_not_discovered_absent",
            )
        )
    checked += 1
    if absent_field in preset_expected:
        failures.append(
            _diff("legacy_field_absence.absent_field", "不在预设字段清单", absent_field, "expect_self_contradiction")
        )
    checked += 1
    preset_world = [str(item) for item in actual.get("document_type_preset_fields") or []]
    if absent_field in preset_world:
        failures.append(
            _diff(
                "legacy_field_absence.document_type_preset_fields",
                f"不得含 {absent_field}",
                preset_world,
                "world_contradicts_absence",
            )
        )
    checked += 1
    legacy_keys = [str(item) for item in actual.get("legacy_extracted_fields") or []]
    if absent_field in legacy_keys:
        failures.append(
            _diff(
                "legacy_field_absence.legacy_extracted_fields",
                f"不得含 {absent_field}",
                legacy_keys,
                "legacy_field_present",
            )
        )
    checked += 1
    return checked


# ---------------------------------------------------------------- review


def _compare_review(
    expect: Mapping[str, Any], result: Mapping[str, Any], failures: list[dict[str, Any]]
) -> int:
    checked = 0
    if "evidence_scenario" in expect:
        if not _values_equal(expect.get("evidence_scenario"), result.get("evidence_scenario")):
            failures.append(
                _diff(
                    "evidence_scenario",
                    expect.get("evidence_scenario"),
                    result.get("evidence_scenario"),
                    "value_mismatch",
                )
            )
        checked += 1
    if "documents" in expect:
        checked += _compare_rows(
            name="documents",
            expected_rows=list(expect.get("documents") or []),
            actual_rows=result.get("documents"),
            failures=failures,
        )
    if "verdicts" in expect:
        checked += _compare_verdicts(expect.get("verdicts") or [], result.get("verdicts"), failures)
    if "metrics" in expect:
        checked += _compare_mapping(
            name="metrics",
            expected=expect.get("metrics"),
            actual=result.get("metrics"),
            failures=failures,
        )
    return checked


def _compare_verdicts(
    expected_rows: Sequence[Any], actual_rows: Any, failures: list[dict[str, Any]]
) -> int:
    """判定行**按位置**比对（顺序即期望，见 Q6"verdicts 有序相符"）。"""

    checked = 0
    if not isinstance(actual_rows, Sequence) or isinstance(actual_rows, (str, bytes)):
        failures.append(_diff("verdicts", "序列", type(actual_rows).__name__, "not_a_sequence"))
        return checked
    if len(expected_rows) != len(actual_rows):
        failures.append(_diff("verdicts", len(expected_rows), len(actual_rows), "verdict_count"))
    for position, expected in enumerate(expected_rows):
        if not isinstance(expected, Mapping):
            continue
        label = f"verdicts[{position}]"
        actual = actual_rows[position] if position < len(actual_rows) else None
        if not isinstance(actual, Mapping):
            failures.append(_diff(label, expected, actual, "verdict_missing"))
            checked += 1
            continue
        want_citation = expected.get("citation")
        for field, want in expected.items():
            if field == "citation":
                continue
            got = actual.get(field)
            if not _values_equal(want, got):
                failures.append(_diff(f"{label}.{field}", want, got, "value_mismatch"))
            checked += 1
        if want_citation is None:
            continue
        checked += _compare_citation(label, want_citation, actual.get("citation"), failures)
    return checked


def _compare_citation(
    label: str, expected: Any, actual: Any, failures: list[dict[str, Any]]
) -> int:
    checked = 0
    if not isinstance(expected, Mapping):
        return checked
    if not isinstance(actual, Mapping):
        failures.append(_diff(f"{label}.citation", "映射", actual, "citation_missing"))
        return checked + 1
    tolerance = expected.get("bbox_tolerance")
    for field, want in expected.items():
        if field == "bbox_tolerance":
            continue
        got = actual.get(field)
        if field == "bbox" and tolerance is not None and isinstance(want, (list, tuple)):
            if not bbox_close(want, got or [], float(tolerance)):
                failures.append(_diff(f"{label}.citation.bbox", want, got, "bbox_out_of_tolerance"))
            checked += 1
            continue
        if not _values_equal(want, got):
            # ``normalized`` 走这里：**逐字**比较（不做 NFKC）⇒ 全角/半角冒号差异判不等。
            failures.append(_diff(f"{label}.citation.{field}", want, got, "value_mismatch"))
        checked += 1
    return checked


# ---------------------------------------------------------------- rule


def _compare_rule(
    expect: Mapping[str, Any], result: Mapping[str, Any], failures: list[dict[str, Any]]
) -> int:
    checked = 0
    if "source_coverage" in expect:
        checked += _compare_mapping(
            name="source_coverage",
            expected=expect.get("source_coverage"),
            actual=result.get("source_coverage"),
            failures=failures,
        )
    for name in ("atomic_rules", "findings"):
        if name in expect:
            checked += _compare_rows(
                name=name,
                expected_rows=list(expect.get(name) or []),
                actual_rows=result.get(name),
                failures=failures,
            )
    if "dedup_conflict" in expect:
        checked += _compare_mapping(
            name="dedup_conflict",
            expected=expect.get("dedup_conflict"),
            actual=result.get("dedup_conflict"),
            failures=failures,
        )
    return checked
