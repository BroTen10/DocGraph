# -*- coding: utf-8 -*-
"""Task E2.4 测试：声明式字段校验引擎与人工 Skill 降级。

分组（与实施计划 §7 一一对应）：

- **A schema**：``check`` 子键闭集、14 算子白名单、路径/预算/占位符边界；
- **B 语义**：14 算子逐条、空值四态、``bool``≠``1`` 而 ``1``==``1.0``、短路、空真、敌意输入；
- **C 危险输入**：DSL 无正则、无 eval/exec/compile/getattr、引擎源码无 CJK 常量；
- **E Finding**：8 码映射对账、discriminator 含 check_id、plan 级非阻塞 warning、自修复输入；
- **D 存量等价**：6 条内置 validation 的迁移状态与逐条等价性（数据来自冻结基线）；
- **F 指标**：``legacy_dependency`` 8 键、plan digest 稳定性、退役窗口判定；
- **G 守卫**：G1 文件级不增长 / G2 植入即红 / G3 DB 与 YAML 同口径 / G4 写路径单调不增；
- **H 退出条件**：新场景不依赖新增 YAML/Skill，黄金 AST 零 ``e24_*``、零未迁移；
- **I 编译集成**：validator 阶段 ``field_validation`` / 置信度分量 / 幂等版本 / 降级不改终态；
- **J 兼容回滚**：``directive_to_content`` 不丢新键、文档镜像已再生、旧导入键集不变。

**独立脚本入口（零 DB 用例可跑，DB 用例自动跳过）**：

    export TEST_DATABASE_URL="postgresql+psycopg2://postgres:<PW>@localhost:5432/doc_review_test"
    backend/.venv/bin/python tests/test_rule_validation_engine.py

安全：本文件在**任何 ``app.*`` 导入之前**调用 ``tests/db_safety.bind_test_database()``；
DB 用例重建 schema 前一律走 ``require_test_database(engine)``。缺 ``TEST_DATABASE_URL``
时独立入口退出码 2（``db_safety.EXIT_CODE_UNSAFE_DATABASE``）。
"""

from __future__ import annotations

import ast as py_ast
import copy
import inspect
import json
import math
import os
import re
import sys
import time
import traceback
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Mapping

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
_GOLDEN_DIR = _TEST_DIR / "golden"
_RULE_IR_DIR = _TEST_DIR / "rule_ir"
for _candidate in (str(_BACKEND_DIR), str(_TEST_DIR), str(_GOLDEN_DIR), str(_RULE_IR_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

from db_safety import (  # noqa: E402
    EXIT_CODE_UNSAFE_DATABASE,
    bind_test_database,
    require_test_database,
)

#: 独立脚本入口：``TEST_DATABASE_URL`` → ``DATABASE_URL``（必须早于任何 ``app.*`` 导入）。
bind_test_database()

import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.services import rule_validation_engine as rve  # noqa: E402
import rule_compiler_world as rcw  # noqa: E402
from rule_compiler_world import (  # noqa: E402
    new_rule_set,
    session_for,
    table_counts,
    world,  # noqa: F401  (pytest 夹具：真实 DB + 两个租户)
)
from app.services import rule_compiler_stages as stages  # noqa: E402

# ============================================================================
# 语料构造（全部领域中立占位词）
# ============================================================================


def check(op: str, **params: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {"op": op}
    spec.update(params)
    return spec


def entry(field: str, spec: Mapping[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "field": field,
        "rule": "alpha must satisfy the declared constraint",
        "severity": "error",
    }
    if spec is not None:
        item["check"] = dict(spec)
    item.update(extra)
    return item


def legacy_rule(**values: Any) -> dict[str, Any]:
    base: dict[str, Any] = {"rule_text": "alpha must not exceed beta", "check_category": "alpha"}
    base.update(values)
    return base


def canonical_ast(**overrides: Any) -> dict[str, Any]:
    """一条**完全合法**的中性 canonical AST（语料来自 E2.3 测试底座，不另抄一份）。"""

    ast: dict[str, Any] = {
        "schema_version": "2.0",
        "condition": [],
        "exceptions": [],
        "source_refs": [
            {"source": "src.alpha", "block": "b1", "text_sha256": "a" * 64}
        ],
        "provenance": {"origin": "compiler"},
    }
    ast.update(copy.deepcopy(rcw.RULE_SPEC))
    ast["atomic_id"] = "atomic.alpha.one"
    ast.update(overrides)
    return ast


def test_canonical_ast_corpus_is_clean_in_compiler_mode() -> None:
    from app.rule_ir import validate_batch

    report = validate_batch([canonical_ast()], mode="compiler")
    assert report.errors == 0, [issue.as_dict() for issue in report.issues]
    assert report.mode == "compiler"


def view_legacy(rule: Mapping[str, Any], index: int = 0) -> Any:
    return rve.CandidateView.from_legacy_rule(rule, index=index)


def evaluate_one(rule: Mapping[str, Any], spec: Mapping[str, Any], **kwargs: Any) -> tuple[Any, ...]:
    plan = rve.compile_validation_plan([entry("alpha_field", spec)], shape=rve.SHAPE_LEGACY_RULE)
    assert plan.executable == 1, (spec, plan.unsupported)
    return rve.evaluate_candidate(view_legacy(rule, **kwargs), plan)


def reason_of(rule: Mapping[str, Any], spec: Mapping[str, Any]) -> str:
    issues = evaluate_one(rule, spec)
    assert len(issues) == 1, issues
    return issues[0].rule_id


def value_of(rule: Mapping[str, Any], spec: Mapping[str, Any]) -> str:
    issues = evaluate_one(rule, spec)
    assert len(issues) == 1, issues
    return str(issues[0].details.get("value"))


# ============================================================================
# A schema
# ============================================================================


def test_operator_whitelist_is_exactly_the_fourteen_approved_predicates() -> None:
    assert rve.VALIDATION_OPERATORS == (
        "present",
        "absent",
        "eq",
        "ne",
        "in",
        "not_in",
        "numeric_range",
        "string_length",
        "list_count",
        "any_present",
        "all_present",
        "all_of",
        "any_of",
        "when",
    )
    assert len(set(rve.VALIDATION_OPERATORS)) == 14
    assert rve.CHECK_KEYS == frozenset(
        {
            "op",
            "id",
            "path",
            "fields",
            "checks",
            "when",
            "then",
            "value",
            "values",
            "min",
            "max",
            "min_length",
            "max_length",
            "min_count",
            "max_count",
            "require_present",
        }
    )
    assert rve.ENTRY_KEYS == frozenset(
        {
            "field",
            "rule",
            "severity",
            "message",
            "check",
            "status",
            "retired_reason",
            "superseded_by",
            "deferred_to",
            "applies_to",
        }
    )


def test_unknown_check_key_and_unknown_operator_are_unsupported() -> None:
    plan = rve.compile_validation_plan(
        [
            entry("alpha_field", check("present", path="$.alpha", pattern="(a+)+$")),
            entry("beta_field", check("looks_like_regex", path="$.beta")),
            entry("gamma_field", {"path": "$.gamma"}),
        ],
        shape=rve.SHAPE_LEGACY_RULE,
    )
    assert plan.executable == 0
    assert [item.reason for item in plan.unsupported] == [
        "unknown_check_key",
        "unknown_operator",
        "missing_operator",
    ]
    # 不可执行的条目一律不产出**候选级** issue（绝不"猜着跑"）；只留一条计划级 warning
    outcome = rve.evaluate_candidates([view_legacy(legacy_rule())], plan)
    assert outcome.candidate_issues == ()
    assert len(outcome.plan_level_issues) == 1


def test_unknown_entry_key_is_tolerated_for_compat() -> None:
    plan = rve.compile_validation_plan(
        [entry("alpha_field", check("present", path="$.alpha"), tenant_note="legacy extra")],
        shape=rve.SHAPE_LEGACY_RULE,
    )
    assert plan.executable == 1 and plan.unsupported == ()


def test_path_rejects_wildcard_dotdot_slice_negative_and_overflow() -> None:
    bad_paths = (
        "",
        "alpha",
        "$.alpha.*",
        "$..alpha",
        "$.alpha[0:2]",
        "$.alpha[-1]",
        "$.alpha[+1]",
        "$.alpha[01]",
        "$.alpha[",
        "$.alpha[0]x",
        "$." + "a" * 119,
        "$" + ".a" * 9,
        "$.al pha",
        "$.alpha\n",
    )
    for path in bad_paths:
        plan = rve.compile_validation_plan(
            [entry("alpha_field", check("present", path=path))],
            shape=rve.SHAPE_LEGACY_RULE,
        )
        assert plan.unsupported and plan.unsupported[0].reason == "invalid_path", path
    good_paths = ("$", "$.alpha", "$.alpha.beta", "$.items[0]", "$.items[12].name")
    for path in good_paths:
        plan = rve.compile_validation_plan(
            [entry("alpha_field", check("present", path=path))],
            shape=rve.SHAPE_LEGACY_RULE,
        )
        assert plan.executable == 1, path


def test_scalar_and_list_bounds_are_enforced() -> None:
    cases = (
        check("in", path="$.alpha", values=[]),
        check("in", path="$.alpha", values=[str(index) for index in range(33)]),
        check("in", path="$.alpha", values=["x" * 65]),
        check("in", path="$.alpha", values=[["nested"]]),
        check("any_present", fields=["$.alpha"]),
        check("any_present", fields=["$.a%d" % index for index in range(17)]),
        check("all_present", fields=["$.alpha", "$.alpha"]),
        check("any_of", checks=[]),
        check("any_of", checks=[check("present", path="$.alpha")] * 17),
        check("numeric_range", path="$.alpha"),
        check("numeric_range", path="$.alpha", min=True),
        check("string_length", path="$.alpha", min_length=-1),
        check("list_count", path="$.alpha", max_count="three"),
        check("eq", path="$.alpha"),
    )
    for spec in cases:
        plan = rve.compile_validation_plan(
            [entry("alpha_field", spec)], shape=rve.SHAPE_LEGACY_RULE
        )
        assert plan.executable == 0 and plan.unsupported, spec


def test_node_and_depth_budget_is_unsupported_never_truncated() -> None:
    leaf = check("present", path="$.alpha")
    nested: dict[str, Any] = leaf
    for _ in range(8):
        nested = check("all_of", checks=[nested])
    plan = rve.compile_validation_plan(
        [entry("alpha_field", nested)], shape=rve.SHAPE_LEGACY_RULE
    )
    assert plan.executable == 0
    assert plan.unsupported[0].reason == "exceeded_max_depth"
    # 单条目节点预算：65 个叶子 > 64
    wide = check("all_present", fields=["$.f%d" % index for index in range(2)])
    many = check("any_of", checks=[check("present", path="$.f%d" % index) for index in range(16)])
    deep = check("all_of", checks=[check("all_of", checks=[copy.deepcopy(many) for _ in range(4)])])
    plan = rve.compile_validation_plan(
        [entry("alpha_field", deep)], shape=rve.SHAPE_LEGACY_RULE
    )
    assert plan.executable == 0 and plan.unsupported[0].reason == "exceeded_max_nodes"
    # plan 级预算：单个条目合法但累计超 256 节点 ⇒ 后续条目 unsupported，绝不截断执行
    big = check("any_of", checks=[check("present", path="$.f%d" % index) for index in range(16)])
    entries = [entry("field_%d" % index, copy.deepcopy(big)) for index in range(20)]
    plan = rve.compile_validation_plan(entries, shape=rve.SHAPE_LEGACY_RULE)
    assert plan.executable >= 1
    assert sum(1 for item in plan.unsupported if item.reason == "exceeded_plan_nodes") >= 1
    assert plan.nodes <= rve.MAX_PLAN_NODES
    # wide 仍可用（避免测试自身写错）
    assert rve.compile_validation_plan(
        [entry("alpha_field", wide)], shape=rve.SHAPE_LEGACY_RULE
    ).executable == 1


def test_applies_to_must_be_non_empty_subset() -> None:
    cases = ([], ["unknown_shape"], "legacy_rule", [1])
    for applies in cases:
        plan = rve.compile_validation_plan(
            [entry("alpha_field", check("present", path="$.alpha"), applies_to=applies)],
            shape=rve.SHAPE_LEGACY_RULE,
        )
        assert plan.executable == 0 and plan.unsupported, applies
    only_canonical = rve.compile_validation_plan(
        [entry("alpha_field", check("present", path="$.alpha"), applies_to=["canonical_ast"])],
        shape=rve.SHAPE_LEGACY_RULE,
    )
    assert only_canonical.executable == 0 and only_canonical.unsupported == ()
    assert only_canonical.skipped_entries == 1


def test_retired_requires_reason_and_supersession() -> None:
    ok = rve.compile_validation_plan(
        [
            entry(
                "alpha_field",
                status="retired",
                retired_reason="covered by the structural contract",
                superseded_by="e21_alpha_missing",
            ),
            entry("beta_field", status="retired", retired_reason="moved", deferred_to="E9.9"),
        ],
        shape=rve.SHAPE_LEGACY_RULE,
    )
    assert ok.retired_entries == 2 and ok.executable == 0 and ok.unsupported == ()
    bad = rve.compile_validation_plan(
        [entry("alpha_field", status="retired")], shape=rve.SHAPE_LEGACY_RULE
    )
    assert bad.unsupported and bad.unsupported[0].reason == "retired_without_supersession"
    bad_status = rve.compile_validation_plan(
        [entry("alpha_field", status="paused")], shape=rve.SHAPE_LEGACY_RULE
    )
    assert bad_status.unsupported and bad_status.unsupported[0].reason == "invalid_status"


def test_message_template_placeholders_and_length() -> None:
    long_message = "x" * (rve.MAX_MESSAGE_CHARS + 1)
    for template in ("{value}", "{path}", "{op}", "alpha {value} beta", ""):
        plan = rve.compile_validation_plan(
            [entry("alpha_field", check("present", path="$.alpha"), message=template)],
            shape=rve.SHAPE_LEGACY_RULE,
        )
        assert plan.executable == 1, template
    for template in ("{unknown}", "{value", "value}", "{}", long_message):
        plan = rve.compile_validation_plan(
            [entry("alpha_field", check("present", path="$.alpha"), message=template)],
            shape=rve.SHAPE_LEGACY_RULE,
        )
        assert plan.executable == 0 and plan.unsupported, template


def test_shape_argument_accepts_string_and_sequence() -> None:
    spec = entry("alpha_field", check("present", path="$.alpha"))
    assert rve.compile_validation_plan([spec], shape="both").executable == 1
    assert rve.compile_validation_plan([spec], shape=None).executable == 1
    assert rve.compile_validation_plan([spec], shape=[rve.SHAPE_LEGACY_RULE]).executable == 1
    assert rve.compile_validation_plan([spec], shape=[rve.SHAPE_CANONICAL_AST]).executable == 1
    legacy_only = entry(
        "alpha_field", check("present", path="$.alpha"), applies_to=["legacy_rule"]
    )
    assert (
        rve.compile_validation_plan([legacy_only], shape=[rve.SHAPE_CANONICAL_AST]).executable
        == 0
    )


# ============================================================================
# B 语义
# ============================================================================


def test_operator_present_passes_only_when_value_exists() -> None:
    spec = check("present", path="$.alpha")
    assert evaluate_one(legacy_rule(alpha="x"), spec) == ()
    for empty in (None, "", [], {}):
        assert reason_of(legacy_rule(alpha=empty), spec) == rve.REASON_FIELD_MISSING
    assert evaluate_one(legacy_rule(alpha=0), spec) == ()
    assert evaluate_one(legacy_rule(alpha=False), spec) == ()


def test_operator_absent_passes_only_when_value_is_missing() -> None:
    spec = check("absent", path="$.alpha")
    for empty in (None, "", [], {}):
        assert evaluate_one(legacy_rule(alpha=empty), spec) == ()
    issues = evaluate_one(legacy_rule(alpha="x"), spec)
    assert issues and issues[0].rule_id == rve.REASON_FIELD_VALUE_FORBIDDEN


def test_operator_eq_and_ne_use_strict_value_equality() -> None:
    eq = check("eq", path="$.alpha", value=1)
    ne = check("ne", path="$.alpha", value="blocked")
    assert evaluate_one(legacy_rule(alpha=1), eq) == ()
    assert evaluate_one(legacy_rule(alpha=1.0), eq) == ()
    assert reason_of(legacy_rule(alpha=True), eq) == rve.REASON_FIELD_VALUE_NOT_ALLOWED
    assert reason_of(legacy_rule(alpha=2), eq) == rve.REASON_FIELD_VALUE_NOT_ALLOWED
    # 值缺失 + require_present 默认 false ⇒ 空真通过
    assert evaluate_one(legacy_rule(), eq) == ()
    assert evaluate_one(legacy_rule(alpha="blocked"), ne)[0].rule_id == rve.REASON_FIELD_VALUE_FORBIDDEN
    assert evaluate_one(legacy_rule(alpha="ok"), ne) == ()


def test_operator_in_and_not_in_are_membership_checks() -> None:
    inside = check("in", path="$.alpha", values=["a", "b", 1])
    outside = check("not_in", path="$.alpha", values=["blocked"])
    assert evaluate_one(legacy_rule(alpha="a"), inside) == ()
    assert evaluate_one(legacy_rule(alpha=1.0), inside) == ()
    # bool ≠ 1：True 不在 ["a","b",1] 里（值不允许），而不是被当成 1
    assert reason_of(legacy_rule(alpha=True), inside) == rve.REASON_FIELD_VALUE_NOT_ALLOWED
    assert reason_of(legacy_rule(alpha="z"), inside) == rve.REASON_FIELD_VALUE_NOT_ALLOWED
    assert reason_of(legacy_rule(alpha=["a"]), inside) == rve.REASON_FIELD_TYPE_MISMATCH
    assert evaluate_one(legacy_rule(alpha="z"), outside) == ()
    assert reason_of(legacy_rule(alpha="blocked"), outside) == rve.REASON_FIELD_VALUE_FORBIDDEN


def test_operator_numeric_range_boundaries() -> None:
    spec = check("numeric_range", path="$.alpha", min=0, max=100)
    for value in (0, 0.5, 100, 100.0):
        assert evaluate_one(legacy_rule(alpha=value), spec) == (), value
    for value in (-0.0001, 100.0001):
        assert reason_of(legacy_rule(alpha=value), spec) == rve.REASON_FIELD_VALUE_OUT_OF_RANGE, value
    for value in (True, False, "5", None if False else "x", [1]):
        assert reason_of(legacy_rule(alpha=value), spec) == rve.REASON_FIELD_TYPE_MISMATCH, value
    for value in (float("nan"), float("inf"), float("-inf")):
        assert reason_of(legacy_rule(alpha=value), spec) == rve.REASON_FIELD_TYPE_MISMATCH, value


def test_operator_string_length_and_list_count() -> None:
    length = check("string_length", path="$.alpha", min_length=2, max_length=4)
    assert evaluate_one(legacy_rule(alpha="ab"), length) == ()
    assert evaluate_one(legacy_rule(alpha="abcd"), length) == ()
    assert reason_of(legacy_rule(alpha="a"), length) == rve.REASON_FIELD_LENGTH_OUT_OF_RANGE
    assert reason_of(legacy_rule(alpha="abcde"), length) == rve.REASON_FIELD_LENGTH_OUT_OF_RANGE
    assert reason_of(legacy_rule(alpha=12), length) == rve.REASON_FIELD_TYPE_MISMATCH
    count = check("list_count", path="$.alpha", min_count=1, max_count=2)
    assert evaluate_one(legacy_rule(alpha=["a"]), count) == ()
    # 空列表按"空值 = 不存在"处理 ⇒ 空真通过；要强制存在必须显式 require_present
    assert evaluate_one(legacy_rule(alpha=[]), count) == ()
    required = check("list_count", path="$.alpha", min_count=1, require_present=True)
    assert reason_of(legacy_rule(alpha=[]), required) == rve.REASON_FIELD_MISSING
    assert reason_of(legacy_rule(alpha=["a", "b", "c"]), count) == rve.REASON_FIELD_VALUE_OUT_OF_RANGE
    assert reason_of(legacy_rule(alpha="abc"), count) == rve.REASON_FIELD_TYPE_MISMATCH


def test_operator_any_present_and_all_present() -> None:
    any_spec = check("any_present", fields=["$.alpha", "$.beta"])
    all_spec = check("all_present", fields=["$.alpha", "$.beta"])
    assert evaluate_one(legacy_rule(alpha="x"), any_spec) == ()
    assert evaluate_one(legacy_rule(beta=1), any_spec) == ()
    assert reason_of(legacy_rule(), any_spec) == rve.REASON_FIELD_MISSING
    assert reason_of(legacy_rule(alpha=""), any_spec) == rve.REASON_FIELD_MISSING
    assert evaluate_one(legacy_rule(alpha="x", beta="y"), all_spec) == ()
    issues = evaluate_one(legacy_rule(alpha="x"), all_spec)
    assert issues and issues[0].rule_id == rve.REASON_FIELD_MISSING
    assert issues[0].details["missing"] == ["$.beta"]


def test_operator_all_of_and_any_of_propagate_child_reasons() -> None:
    all_spec = check(
        "all_of",
        checks=[
            check("present", path="$.alpha"),
            check("numeric_range", path="$.alpha", min=0),
        ],
    )
    assert evaluate_one(legacy_rule(alpha=1), all_spec) == ()
    assert reason_of(legacy_rule(alpha=-1), all_spec) == rve.REASON_FIELD_VALUE_OUT_OF_RANGE
    assert reason_of(legacy_rule(), all_spec) == rve.REASON_FIELD_MISSING
    any_spec = check(
        "any_of",
        checks=[
            check("eq", path="$.alpha", value="a"),
            check("eq", path="$.alpha", value="b"),
        ],
    )
    assert evaluate_one(legacy_rule(alpha="a"), any_spec) == ()
    assert reason_of(legacy_rule(alpha="c"), any_spec) == rve.REASON_FIELD_CONDITION_UNMET
    # 子检查全部无证据（缺路径）⇒ 整节点空真通过，绝不误报
    assert evaluate_one(legacy_rule(), any_spec) == ()


def test_operator_when_is_conditional_and_vacuous_when_condition_unmet() -> None:
    spec = check(
        "when",
        when=check("eq", path="$.kind", value="alpha"),
        then=check("present", path="$.alpha"),
    )
    assert evaluate_one(legacy_rule(kind="alpha", alpha="x"), spec) == ()
    issues = evaluate_one(legacy_rule(kind="alpha"), spec)
    assert issues and issues[0].rule_id == rve.REASON_FIELD_CONDITION_UNMET
    # 条件不成立 ⇒ 整节点通过（不是 issue）
    assert evaluate_one(legacy_rule(kind="beta"), spec) == ()
    assert evaluate_one(legacy_rule(), spec) == ()


def test_vacuous_passes_are_counted_and_require_present_flips_them() -> None:
    plan = rve.compile_validation_plan(
        [
            entry("alpha_field", check("numeric_range", path="$.alpha", min=0)),
            entry(
                "beta_field",
                check("numeric_range", path="$.beta", min=0, require_present=True),
            ),
        ],
        shape=rve.SHAPE_LEGACY_RULE,
    )
    outcome = rve.evaluate_candidates([view_legacy(legacy_rule())], plan)
    assert outcome.status == "ok"
    assert outcome.passed_vacuous == 1
    assert outcome.failed == 1
    assert [issue.rule_id for issue in outcome.issues] == [rve.REASON_FIELD_MISSING]
    assert outcome.counts["legacy_skill_validation_applied"] == 2
    assert outcome.counts["legacy_skill_validation_failed"] == 1


def test_short_circuit_yields_at_most_one_issue_per_candidate_and_entry() -> None:
    spec = check(
        "all_of",
        checks=[
            check("present", path="$.alpha"),
            check("present", path="$.beta"),
            check("present", path="$.gamma"),
        ],
    )
    issues = evaluate_one(legacy_rule(), spec)
    assert len(issues) == 1


def test_candidate_failing_two_entries_yields_one_issue_each() -> None:
    plan = rve.compile_validation_plan(
        [
            entry("alpha_field", check("present", path="$.alpha", id="alpha.present")),
            entry("beta_field", check("present", path="$.beta", id="beta.present")),
        ],
        shape=rve.SHAPE_LEGACY_RULE,
    )
    issues = rve.evaluate_candidate(view_legacy(legacy_rule(), index=3), plan)
    assert len(issues) == 2
    assert {issue.details["check_id"] for issue in issues} == {"alpha.present", "beta.present"}
    assert all(issue.field_path.startswith("$.asts[3]") for issue in issues)


def test_hostile_inputs_never_raise_and_degrade_to_skip_records() -> None:
    class HostileMapping(Mapping):
        def __getitem__(self, key: Any) -> Any:  # pragma: no cover - 只用来触发异常
            raise RuntimeError("hostile mapping")

        def __iter__(self):  # pragma: no cover
            raise RuntimeError("hostile mapping")

        def __len__(self) -> int:  # pragma: no cover
            return 0

        def __contains__(self, key: Any) -> bool:
            raise RuntimeError("hostile mapping")

    plan = rve.compile_validation_plan(
        [entry("alpha_field", check("present", path="$.alpha"))],
        shape=rve.SHAPE_LEGACY_RULE,
    )
    hostile_views = [
        rve.CandidateView(data=HostileMapping(), shape=rve.SHAPE_LEGACY_RULE, index=0),
        rve.CandidateView(data=None, shape=rve.SHAPE_LEGACY_RULE, index=1),
        rve.CandidateView(data=[1, 2, 3], shape=rve.SHAPE_LEGACY_RULE, index=2),
        rve.CandidateView(data={"alpha": {"deep": object()}}, shape=rve.SHAPE_LEGACY_RULE, index=3),
    ]
    outcome = rve.evaluate_candidates(hostile_views, plan)
    assert outcome.status in ("ok", "degraded")
    assert outcome.skipped_candidates >= 2
    assert all(issue.rule_id.startswith("e24_") for issue in outcome.issues)
    # 求值器本身是全域函数：任意 JSON 形状都不抛
    for data in (None, [], "text", 12, {"alpha": [1, {"b": None}]}):
        rve.evaluate_candidates(
            [rve.CandidateView(data=data, shape=rve.SHAPE_LEGACY_RULE, index=0)], plan
        )


def test_values_are_not_stripped_or_guessed() -> None:
    spec = check("eq", path="$.alpha", value="alpha")
    assert reason_of(legacy_rule(alpha=" alpha "), spec) == rve.REASON_FIELD_VALUE_NOT_ALLOWED
    assert evaluate_one(legacy_rule(alpha="alpha"), spec) == ()


def test_bool_is_not_one_but_int_equals_float() -> None:
    eq_one = check("eq", path="$.alpha", value=1)
    eq_true = check("eq", path="$.alpha", value=True)
    assert reason_of(legacy_rule(alpha=True), eq_one) == rve.REASON_FIELD_VALUE_NOT_ALLOWED
    assert reason_of(legacy_rule(alpha=1), eq_true) == rve.REASON_FIELD_VALUE_NOT_ALLOWED
    assert evaluate_one(legacy_rule(alpha=1.0), eq_one) == ()
    assert evaluate_one(legacy_rule(alpha=True), eq_true) == ()


# ============================================================================
# C 危险输入
# ============================================================================


def test_regex_keys_are_unsupported_because_the_dsl_has_no_regex() -> None:
    for regex_key in ("pattern", "regex", "regex_match", "match", "replace"):
        plan = rve.compile_validation_plan(
            [entry("alpha_field", check("present", path="$.alpha", **{regex_key: "(a+)+$"}))],
            shape=rve.SHAPE_LEGACY_RULE,
        )
        assert plan.executable == 0
        assert plan.unsupported[0].reason == "unknown_check_key", regex_key


def test_catastrophic_pattern_and_huge_value_are_rejected_without_compiling_regex() -> None:
    started = time.monotonic()
    huge = "a" * (10 * 1024 * 1024)
    plan = rve.compile_validation_plan(
        [
            entry("alpha_field", check("in", path="$.alpha", values=[huge])),
            entry("beta_field", check("present", path="$.beta", pattern="(a+)+$")),
            entry("gamma_field", check("in", path="$.gamma", values=["(a+)+$", "x"])),
            entry("delta_field", check("string_length", path="$.delta", max_length=8)),
        ],
        shape=rve.SHAPE_LEGACY_RULE,
    )
    outcome = rve.evaluate_candidates([view_legacy(legacy_rule())], plan)
    elapsed = time.monotonic() - started
    # 只拒绝"声明了正则/超长值"的条目；正常条目照常编译（不是一刀切禁用）
    assert plan.executable == 2
    assert {item.reason for item in plan.unsupported} == {"invalid_values", "unknown_check_key"}
    assert elapsed < 2.0, elapsed
    for issue in outcome.issues:
        assert len(issue.message) <= 240
        assert huge not in issue.message
        for value in issue.details.values():
            assert huge not in str(value)


def test_dynamic_evaluation_keys_are_unsupported() -> None:
    for key in ("eval", "exec", "compile", "format", "lookup", "template", "call", "import"):
        plan = rve.compile_validation_plan(
            [entry("alpha_field", check("present", path="$.alpha", **{key: "x"}))],
            shape=rve.SHAPE_LEGACY_RULE,
        )
        assert plan.executable == 0 and plan.unsupported, key


def test_module_source_has_no_dynamic_evaluation_and_no_cjk_constants() -> None:
    source_path = Path(rve.__file__)
    source = source_path.read_text(encoding="utf-8")
    tree = py_ast.parse(source)
    banned = {"eval", "exec", "compile", "__import__", "getattr", "setattr", "globals", "locals"}
    for node in py_ast.walk(tree):
        if isinstance(node, py_ast.Name):
            assert node.id not in banned, node.id
        if isinstance(node, py_ast.Attribute):
            assert node.attr not in banned, node.attr
        if isinstance(node, py_ast.Import):
            assert all(alias.name != "re" for alias in node.names), "DSL 模块不得依赖正则引擎"
        if isinstance(node, py_ast.ImportFrom):
            assert node.module != "re", "DSL 模块不得依赖正则引擎"
    docstrings = set()
    for node in py_ast.walk(tree):
        if isinstance(node, (py_ast.Module, py_ast.ClassDef, py_ast.FunctionDef, py_ast.AsyncFunctionDef)):
            text = py_ast.get_docstring(node, clean=False)
            if text:
                docstrings.add(text)
    for node in py_ast.walk(tree):
        if isinstance(node, py_ast.Constant) and isinstance(node.value, str):
            if node.value in docstrings:
                continue  # 中文文档串是仓库规范；**常量**必须是 ASCII
            assert node.value.isascii(), node.value


def test_engine_messages_are_ascii_and_free_of_golden_identifiers() -> None:
    import rule_ir_world as irw

    identifiers = irw.golden_business_identifiers()
    plan = rve.compile_validation_plan(
        [
            entry("alpha_field", check("present", path="$.alpha")),
            entry("beta_field", check("numeric_range", path="$.beta", min=0, max=1)),
            entry("gamma_field", check("present", path="$.gamma", pattern="(a+)+$")),
            entry("delta_field"),
        ],
        shape=rve.SHAPE_LEGACY_RULE,
    )
    outcome = rve.evaluate_candidates(
        [view_legacy(legacy_rule(alpha="alpha_record"), index=0)], plan
    )
    messages = [issue.message for issue in outcome.issues]
    assert messages
    for message in messages:
        assert message.isascii(), message
        assert not any(identifier in message for identifier in identifiers), message
    # 计划级结论一条（非阻塞）且为 ASCII
    plan_issue = [issue for issue in outcome.issues if issue.details.get("plan_level")]
    assert len(plan_issue) == 1
    assert plan_issue[0].message.isascii()
    assert plan_issue[0].severity == "warning"


# ============================================================================
# E Finding
# ============================================================================


def _refs(count: int = 2) -> Any:
    from app.services import rule_compiler_stages as stages

    return stages.FindingRefs(
        candidates=tuple(
            stages.CandidateRef(candidate_no=index + 1, fingerprint="fp%d" % index)
            for index in range(count)
        ),
        run_ref="run-alpha",
    )


def test_every_e24_code_is_registered_in_the_three_mapping_tables() -> None:
    from app.services import rule_compiler_stages as stages

    errors = {
        rve.REASON_FIELD_VALUE_OUT_OF_RANGE,
        rve.REASON_FIELD_VALUE_NOT_ALLOWED,
        rve.REASON_FIELD_VALUE_FORBIDDEN,
        rve.REASON_FIELD_MISSING,
        rve.REASON_FIELD_LENGTH_OUT_OF_RANGE,
        rve.REASON_FIELD_TYPE_MISMATCH,
        rve.REASON_FIELD_CONDITION_UNMET,
    }
    assert errors | {rve.REASON_FIELD_CHECK_UNSUPPORTED} == set(rve.VALIDATION_REASON_CODES)
    assert len(rve.VALIDATION_REASON_CODES) == 8
    for code, expected in (
        (rve.REASON_FIELD_VALUE_OUT_OF_RANGE, "executability_violation"),
        (rve.REASON_FIELD_VALUE_NOT_ALLOWED, "format_violation"),
        (rve.REASON_FIELD_VALUE_FORBIDDEN, "format_violation"),
        (rve.REASON_FIELD_MISSING, "missing_value"),
        (rve.REASON_FIELD_LENGTH_OUT_OF_RANGE, "format_violation"),
        (rve.REASON_FIELD_TYPE_MISMATCH, "executability_violation"),
        (rve.REASON_FIELD_CONDITION_UNMET, "logical_contradiction"),
    ):
        assert stages.VALIDATOR_FINDING_TYPES.get(code) == expected, code
    assert stages.VALIDATOR_WARNING_TYPES.get(rve.REASON_FIELD_CHECK_UNSUPPORTED) == "uncertainty"
    assert rve.REASON_FIELD_CHECK_UNSUPPORTED not in stages.VALIDATOR_BLOCKING_WARNINGS


def _merged_report(plan: Any, rules: list[Mapping[str, Any]]) -> Any:
    from app.rule_ir import validate_batch

    asts = [canonical_ast(atomic_id="atomic.alpha.%d" % index) for index in range(len(rules))]
    report = validate_batch(asts, mode="compiler")
    outcome = rve.evaluate_candidates(
        [
            rve.CandidateView.from_canonical_ast(rule, index=index)
            for index, rule in enumerate(rules)
        ],
        plan,
    )
    return rve.merge_validation_report(report, outcome), outcome


def test_discriminator_contains_check_id_and_two_checks_become_two_findings() -> None:
    from app.services import rule_compiler_stages as stages

    plan = rve.compile_validation_plan(
        [
            entry("alpha", check("present", path="$.alpha", id="alpha.present")),
            entry("beta", check("present", path="$.beta", id="beta.present")),
        ],
        shape=rve.SHAPE_CANONICAL_AST,
    )
    merged, outcome = _merged_report(plan, [canonical_ast()])
    assert len(outcome.issues) == 2
    drafts = stages.findings_from_validator_report(merged, refs=_refs(1))
    e24 = [draft for draft in drafts if draft.reason_code.startswith("e24_")]
    assert len(e24) == 2
    assert {draft.discriminator for draft in e24} == {
        "%s:alpha.present" % rve.REASON_FIELD_MISSING,
        "%s:beta.present" % rve.REASON_FIELD_MISSING,
    }
    for draft in e24:
        assert draft.severity == "error" and draft.blocking is True
        assert draft.stage == "validator" and draft.recommended_action == "ast_patch"
        assert draft.target_kind == "candidate" and draft.target_ref == "fp0"
        assert draft.evidence[0]["ref"]["check_id"] in ("alpha.present", "beta.present")
        assert draft.impact["stage"] == "validator"


def test_plan_level_unsupported_is_a_single_non_blocking_warning() -> None:
    from app.services import rule_compiler_stages as stages

    plan = rve.compile_validation_plan(
        [
            entry("alpha", check("present", path="$.alpha", pattern="(a+)+$")),
            entry("beta"),
        ],
        shape=rve.SHAPE_CANONICAL_AST,
    )
    merged, outcome = _merged_report(plan, [canonical_ast()])
    drafts = [
        draft
        for draft in stages.findings_from_validator_report(merged, refs=_refs(1))
        if draft.reason_code == rve.REASON_FIELD_CHECK_UNSUPPORTED
    ]
    assert len(drafts) == 1
    assert drafts[0].severity == "warning" and drafts[0].blocking is False
    assert drafts[0].target_kind == "run"
    assert drafts[0].recommended_action is None
    assert len(outcome.plan_level_issues) == 1
    assert outcome.candidate_issues == ()


def test_fingerprint_is_recomputable_from_the_finding_draft() -> None:
    from app.services import rule_compiler_stages as stages
    from app.services.rule_lifecycle_hash import compute_finding_fingerprint

    plan = rve.compile_validation_plan(
        [entry("alpha", check("present", path="$.alpha", id="alpha.present"))],
        shape=rve.SHAPE_CANONICAL_AST,
    )
    merged, _ = _merged_report(plan, [canonical_ast()])
    draft = stages.findings_from_validator_report(merged, refs=_refs(1))[0]
    fingerprint = compute_finding_fingerprint(
        finding_type=draft.finding_type,
        reason_code=draft.reason_code,
        target_kind=draft.target_kind,
        target_ref=draft.target_ref,
        discriminator=draft.discriminator,
    )
    assert len(fingerprint) == 64
    assert fingerprint == compute_finding_fingerprint(
        finding_type=draft.finding_type,
        reason_code=draft.reason_code,
        target_kind=draft.target_kind,
        target_ref=draft.target_ref,
        discriminator=draft.discriminator,
    )


def test_e24_error_lowers_validator_pass_and_repair_input_keeps_wording() -> None:
    from app.services import rule_compiler_stages as stages
    from app.services.rule_compiler_prompts import build_repair_issues

    plan = rve.compile_validation_plan(
        [
            entry(
                "alpha",
                check("present", path="$.alpha", id="alpha.present"),
                message="alpha field is required",
            )
        ],
        shape=rve.SHAPE_CANONICAL_AST,
    )
    merged, _ = _merged_report(plan, [canonical_ast()])
    assert stages.compute_validator_pass(errors=0, warnings=0) == 1.0
    assert stages.compute_validator_pass(
        errors=merged.errors, warnings=merged.warnings
    ) < 1.0
    issue = merged.issues[0]
    assert stages.batch_index_from_path(issue.field_path) == 0
    rendered = build_repair_issues(
        issues=[
            {
                "candidate_no": 1,
                "rule_id": issue.rule_id,
                "field_path": issue.field_path,
                "message": issue.message,
            }
        ],
        verdicts=[],
    )
    assert issue.rule_id in rendered and issue.field_path in rendered
    assert issue.message in rendered


def test_merge_validation_report_preserves_ast_issues_and_mode() -> None:
    from app.rule_ir import validate_batch

    asts = [canonical_ast()]
    report = validate_batch(asts, mode="compiler")
    plan = rve.compile_validation_plan(
        [entry("alpha", check("present", path="$.alpha", id="alpha.present"))],
        shape=rve.SHAPE_CANONICAL_AST,
    )
    outcome = rve.evaluate_candidates([], plan)
    assert rve.merge_validation_report(report, outcome) == report
    merged, _ = _merged_report(plan, [canonical_ast()])
    assert merged.mode == report.mode
    assert len(merged.reports) == len(report.reports)
    assert [issue.as_dict() for issue in report.error_issues] == [
        issue.as_dict() for issue in merged.error_issues if issue.rule_id.startswith("e21_")
    ]
    # 重排去重后仍按 (field_path, rule_id) 有序
    keys = [(issue.field_path, issue.rule_id) for issue in merged.issues]
    assert keys == sorted(keys)
    assert len(keys) == len(set(keys))
    # 二次合并幂等（同 issue 不重复）
    again = rve.merge_validation_report(merged, _merged_report(plan, [canonical_ast()])[1])
    assert len(again.issues) == len(merged.issues)


# ============================================================================
# D 存量等价（数据来自冻结基线 tests/golden/legacy_skill_baseline.json）
# ============================================================================

_BASELINE_PATH = _GOLDEN_DIR / "legacy_skill_baseline.json"
_PACKS_DIR = _BACKEND_DIR / "app" / "rule_parse_skills"

#: 迁移后的预期状态（Q5 裁决：3 active 带 check、3 retired、NL 未迁移 0）
_EXPECTED_STATUS = {
    ("00_通用解析契约.yaml", "tolerance.amount_percent"): "active",
    ("00_通用解析契约.yaml", "tolerance.weight_kg"): "active",
    ("00_通用解析契约.yaml", "tolerance.quantity"): "retired",
    ("00_通用解析契约.yaml", "tolerance.time_days"): "active",
    ("10_贸易单证.yaml", "check_category"): "retired",
    ("10_贸易单证.yaml", "rule_text"): "retired",
}

#: 已证明"真报 error"的 e21 码 → 构造样例（``superseded_by`` 必须落在这里）
_SUPERSEDING_SAMPLES: dict[str, Callable[[], Any]] = {
    "e21_tolerance_invalid": lambda: canonical_ast(
        tolerance={"type": "absolute", "value": -1}
    ),
    "e21_operator_missing": lambda: {
        key: value
        for key, value in canonical_ast().items()
        if key != "operator"
    },
}


def legacy_baseline() -> dict[str, Any]:
    return json.loads(_BASELINE_PATH.read_text(encoding="utf-8"))


def pack_content(filename: str) -> dict[str, Any]:
    import yaml

    doc = yaml.safe_load((_PACKS_DIR / filename).read_text(encoding="utf-8"))
    return doc.get("content") or {}


def pack_validations(filename: str) -> list[dict[str, Any]]:
    return [
        item
        for item in (pack_content(filename).get("validations") or [])
        if isinstance(item, Mapping)
    ]


def test_baseline_freezes_the_pre_migration_surface() -> None:
    baseline = legacy_baseline()
    assert baseline["captured_from"] == "f917341"
    assert len(baseline["validations"]) == 6
    assert baseline["totals"] == {
        "field_mappings": 19,
        "term_normalization": 0,
        "text_preprocessing": 4,
        "text_preprocessing_regex": 4,
        "validations": 6,
    }
    assert baseline["count_keys"] == list(rve.LegacySkillAudit().counts())
    # 基线里的 6 条原文与"迁移前"逐字一致（审计/等价性对照的唯一真相源）
    fields = [item["field"] for item in baseline["validations"]]
    assert fields == [
        "tolerance.amount_percent",
        "tolerance.weight_kg",
        "tolerance.quantity",
        "tolerance.time_days",
        "check_category",
        "rule_text",
    ]


def test_each_of_the_six_entries_has_the_ruled_migration_status() -> None:
    baseline = legacy_baseline()
    migrated: dict[tuple[str, str], Mapping[str, Any]] = {}
    for filename in baseline["packs"]:
        for item in pack_validations(filename):
            migrated[(filename, str(item.get("field")))] = item
    assert len(migrated) == 6

    for old in baseline["validations"]:
        key = (old["pack"], old["field"])
        new = migrated[key]
        # ① 审计原文一字不改（迁移只是"补可执行体"，不是改写知识）
        for audit_key in ("rule", "severity", "message"):
            assert new.get(audit_key) == old[audit_key], key
        assert _EXPECTED_STATUS[key] == (new.get("status") or "active"), key
        if _EXPECTED_STATUS[key] == "active":
            check_spec = new.get("check")
            assert isinstance(check_spec, Mapping), key
            assert new.get("applies_to") == ["legacy_rule"], key
            assert check_spec.get("op") in rve.VALIDATION_OPERATORS, key
            assert check_spec.get("path") == f"$.{old['field']}", key
        else:
            assert not new.get("check"), key
            assert str(new.get("retired_reason") or "").strip(), key
            assert str(new.get("superseded_by") or "").strip() or str(
                new.get("deferred_to") or ""
            ).strip(), key


def test_pack_audit_shows_three_active_three_retired_and_zero_unmigrated() -> None:
    audits = {
        filename: rve.audit_legacy_skill_content(pack_content(filename))
        for filename in legacy_baseline()["packs"]
    }
    for audit in audits.values():
        assert audit.nl_validations == 0, "迁移后不得再有未迁移的自然语言校验"
    assert sum(audit.check_validations for audit in audits.values()) == 3
    assert sum(audit.retired_validations for audit in audits.values()) == 3
    assert sum(audit.validations for audit in audits.values()) == 6
    plan = rve.compile_validation_plan(
        [
            item
            for filename in audits
            for item in pack_validations(filename)
        ],
        shape=rve.SHAPE_LEGACY_RULE,
    )
    assert plan.executable == 3 and plan.retired_entries == 3 and plan.unmigrated_entries == 0
    assert plan.unsupported == ()


def _independent_number(value: Any) -> bool:
    """测试侧独立判定"是不是有限数值"（**不借用被测实现**，否则等于自证）。"""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _legacy_oracle(rule_text: str, value: Any) -> bool:
    """从**基线里的自然语言 rule 原文**推导判定（旧语义参照物，独立实现）。

    **等价性边界（必须说清）**：

    - **数值区间**的等价是独立可验证的：``0-100`` 与 ``>=0`` 由本函数自行推导
      （不用引擎的 ``_is_finite_number``），与 DSL 逐值对照；
    - **非数值 / bool 的拒绝是本次 DSL 的新定义**，不是"旧语义一致"——旧链路只有一句
      自然语言、对 ``"abc"``/``True``/``[1]`` 从未有过执行语义。两者在"是否失败"上一致
      （都被拒），但**原因码是新增的**（``e24_field_type_mismatch``，旧语义里没有这个概念）。
    """

    if "0-100" in rule_text:
        return _independent_number(value) and 0 <= float(value) <= 100
    if ">= 0" in rule_text:
        return _independent_number(value) and float(value) >= 0
    raise AssertionError(f"未登记的旧语义，等价性无法对照: {rule_text}")


def rule_with_field(field: str, value: Any) -> dict[str, Any]:
    """按旧条目的 ``field``（点号路径）把值放进规则 dict（形状与旧导入一致）。"""

    rule = legacy_rule()
    if "." in field:
        head, tail = field.split(".", 1)
        nested = rule.get(head)
        nested = dict(nested) if isinstance(nested, Mapping) else {}
        nested[tail] = value
        rule[head] = nested
    else:
        rule[field] = value
    return rule


def test_active_checks_agree_with_the_legacy_rule_text_on_boundary_samples() -> None:
    baseline = legacy_baseline()
    # 非空值样本：旧语义与 DSL 必须逐值一致（空值四态另行断言，旧语义未定义）
    samples: list[Any] = [0, 100, 100.0001, -0.0001, 0.5, 50, 1e-9, "abc", "0", True, False, [1]]
    compared = 0
    for old in baseline["validations"]:
        key = (old["pack"], old["field"])
        if _EXPECTED_STATUS[key] != "active":
            continue
        plan = rve.compile_validation_plan(
            pack_validations(old["pack"]), shape=rve.SHAPE_LEGACY_RULE
        )
        check_id = next(
            item.check_id for item in plan.checks if item.check_id.startswith(old["field"])
        )
        assert check_id
        for value in samples:
            rule = rule_with_field(old["field"], value)
            issues = rve.evaluate_candidate(view_legacy(rule), plan)
            dsl_failed = any(issue.details.get("check_id") == check_id for issue in issues)
            assert dsl_failed == (not _legacy_oracle(old["rule"], value)), (
                old["field"],
                value,
                dsl_failed,
            )
            if not _independent_number(value):  # 非数值：新定义必须显式给"类型不符"
                assert all(
                    issue.rule_id == rve.REASON_FIELD_TYPE_MISMATCH
                    for issue in issues
                    if issue.details.get("check_id") == check_id
                ), (old["field"], value)
            compared += 1
    assert compared >= 30
    # 空值四态：旧语义未定义 ⇒ DSL 一律空真通过（绝不误报）
    for empty in (None, "", [], {}):
        for old in baseline["validations"]:
            key = (old["pack"], old["field"])
            if _EXPECTED_STATUS[key] != "active":
                continue
            plan = rve.compile_validation_plan(
                pack_validations(old["pack"]), shape=rve.SHAPE_LEGACY_RULE
            )
            rule = rule_with_field(old["field"], empty)
            assert rve.evaluate_candidate(view_legacy(rule), plan) == (), (old["field"], empty)


def test_superseded_by_codes_exist_and_really_error_on_a_sample() -> None:
    from app.rule_ir import validate_ast
    from app.rule_ir import validators as ir_validators

    source = Path(ir_validators.__file__).read_text(encoding="utf-8")
    known = set(re.findall(r'"(e21_[a-z0-9_]+)"', source))
    superseded = [
        str(item.get("superseded_by"))
        for filename in legacy_baseline()["packs"]
        for item in pack_validations(filename)
        if item.get("superseded_by")
    ]
    assert superseded, "退役条目必须给出替代路径"
    for code in superseded:
        assert code in known, code
        assert code in _SUPERSEDING_SAMPLES, f"{code} 缺少可执行样例（无法证明它真报 error）"
        report = validate_ast(_SUPERSEDING_SAMPLES[code](), mode="compiler")
        assert code in {issue.rule_id for issue in report.error_issues}, code


def test_retired_entries_never_produce_issues_in_any_shape() -> None:
    entries = [
        item
        for filename in legacy_baseline()["packs"]
        for item in pack_validations(filename)
    ]
    retired_fields = {
        str(item.get("field")) for item in entries if (item.get("status") or "active") == "retired"
    }
    plan = rve.compile_validation_plan(entries, shape="both")
    assert any(item.field in retired_fields for item in plan.retired)
    hostile = [
        rve.CandidateView.from_legacy_rule({"rule_text": "", "check_category": "谁也不是"}),
        rve.CandidateView.from_legacy_rule({"tolerance": "not-a-mapping"}),
        rve.CandidateView.from_canonical_ast(canonical_ast()),
        rve.CandidateView.from_legacy_rule({}),
    ]
    outcome = rve.evaluate_candidates(hostile, plan)
    for issue in outcome.issues:
        assert issue.rule_id != rve.REASON_FIELD_CHECK_UNSUPPORTED
        assert issue.details.get("check_id") not in retired_fields
    assert outcome.counts["legacy_skill_validation_retired"] == 3


# ============================================================================
# G 守卫
# ============================================================================


def test_g1_builtin_packs_never_grow_beyond_the_frozen_baseline() -> None:
    baseline = legacy_baseline()
    totals = rve.LegacySkillAudit()
    for filename, frozen in baseline["packs"].items():
        audit = rve.audit_legacy_skill_content(pack_content(filename))
        assert audit.growth_violations(frozen["counts"]) == (), filename
        assert audit.validations <= frozen["counts"]["validations"], filename
        totals = rve.LegacySkillAudit(
            field_mappings=totals.field_mappings + audit.field_mappings,
            term_normalization=totals.term_normalization + audit.term_normalization,
            text_preprocessing=totals.text_preprocessing + audit.text_preprocessing,
            text_preprocessing_regex=totals.text_preprocessing_regex + audit.text_preprocessing_regex,
            validations=totals.validations + audit.validations,
        )
    assert totals.growth_violations(baseline["totals"]) == ()
    # 迁移后人工条目面**只减不增**：校验条目数持平，未迁移归零
    assert totals.validations == baseline["totals"]["validations"]
    assert rve.audit_legacy_skill_content(
        pack_content("00_通用解析契约.yaml")
    ).nl_validations == 0


def test_g2_planted_growth_is_always_reported() -> None:
    baseline = legacy_baseline()
    base = pack_content("00_通用解析契约.yaml")
    frozen = baseline["packs"]["00_通用解析契约.yaml"]["counts"]

    plus_mapping = copy.deepcopy(base)
    plus_mapping["field_mappings"].setdefault("check_category", {})["新增别名"] = "基础判断"
    audit = rve.audit_legacy_skill_content(plus_mapping)
    assert audit.growth_violations(frozen), "植入 +1 mapping 必须报违规"
    assert rve.audit_skill_growth(base, plus_mapping) == (
        "field_mappings:new_key:check_category",
    ) or any(
        item.startswith("field_mappings:new_entry:check_category")
        for item in rve.audit_skill_growth(base, plus_mapping)
    )

    plus_regex = copy.deepcopy(base)
    plus_regex["text_preprocessing"].append(
        {"type": "replace", "pattern": "(a+)+$", "replacement": "a", "description": "植入"}
    )
    audit = rve.audit_legacy_skill_content(plus_regex)
    assert audit.text_preprocessing_regex == frozen["text_preprocessing_regex"] + 1
    assert audit.growth_violations(frozen) == (
        f"text_preprocessing:{frozen['text_preprocessing'] + 1}>{frozen['text_preprocessing']}",
        f"text_preprocessing_regex:{frozen['text_preprocessing_regex'] + 1}>{frozen['text_preprocessing_regex']}",
    )
    assert "text_preprocessing:new_step:4" in rve.audit_skill_growth(base, plus_regex)

    plus_nl = copy.deepcopy(base)
    plus_nl["validations"].append(
        {"field": "check_category", "rule": "人工新增的自然语言校验", "severity": "error"}
    )
    audit = rve.audit_legacy_skill_content(plus_nl)
    assert audit.nl_validations == 1
    assert audit.growth_violations(frozen) == (
        f"validations:{frozen['validations'] + 1}>{frozen['validations']}",
    )
    plan = rve.compile_validation_plan(plus_nl["validations"], shape=rve.SHAPE_LEGACY_RULE)
    assert plan.unmigrated_entries == 1


# ============================================================================
# J 兼容 / 回滚
# ============================================================================


def test_directive_to_content_keeps_the_new_keys() -> None:
    from app.default_rule_parse_skill import merge_skill_contents
    from app.services import rule_parse_engine as engine

    entries = [
        item
        for filename in legacy_baseline()["packs"]
        for item in pack_validations(filename)
    ]
    content = merge_skill_contents([{"validations": entries}])
    merged = content["validations"]
    assert len(merged) == 6
    by_field = {item["field"]: item for item in merged}
    assert by_field["tolerance.amount_percent"]["check"]["op"] == "numeric_range"
    assert by_field["tolerance.amount_percent"]["applies_to"] == ["legacy_rule"]
    assert by_field["tolerance.quantity"]["status"] == "retired"
    assert by_field["tolerance.quantity"]["superseded_by"] == "e21_tolerance_invalid"
    assert by_field["check_category"]["deferred_to"] == "E2.6"
    assert by_field["rule_text"]["superseded_by"] == "e21_operator_missing"
    # 旧条目（无新键）镜像形状与历史逐字一致
    legacy = engine.directive_to_content(
        engine.RuleParseDirective(
            validations=[engine.ValidationRule(field="alpha", rule="beta", message="gamma")]
        )
    )["validations"]
    assert legacy == [{"field": "alpha", "rule": "beta", "severity": "error", "message": "gamma"}]


def test_docs_mirror_is_regenerated_with_the_migration() -> None:
    import yaml

    from app.default_rule_parse_skill import load_default_rule_parse_skill_content

    content = load_default_rule_parse_skill_content()
    mirror = yaml.safe_load(
        (_REPO_ROOT / "docs" / "通用贸易默认Skill.yaml").read_text(encoding="utf-8")
    )
    assert mirror == content
    validations = {item["field"]: item for item in content["validations"]}
    assert validations["tolerance.weight_kg"]["check"]["path"] == "$.tolerance.weight_kg"
    assert {"status", "superseded_by"} <= set(validations["tolerance.quantity"])
    assert "check" not in validations["check_category"]


# ============================================================================
# F 指标（C3：旧链路执行 + legacy dependency 折算）
# ============================================================================


class _CapturingLLM:
    def __init__(self, response: Any) -> None:
        self.response = response
        self.calls = 0

    def chat_json(self, **_kwargs: Any) -> Any:
        self.calls += 1
        return copy.deepcopy(self.response)


def _capture_rule_factory(captured: list[Any]) -> Callable[..., Any]:
    def _create(_db: Any, _tenant_id: Any, _rule_set_id: Any, payload: Any) -> Any:
        data = payload.model_dump(mode="json")
        captured.append(data)
        data["id"] = str(uuid.uuid4())
        data["rule_code"] = f"R-{len(captured)}"
        return SimpleNamespace(model_dump=lambda mode="json": data)

    return _create


def _run_import(
    world: Any,
    *,
    tolerance: Mapping[str, Any] | None,
    with_directive: bool,
    rule_text: str = "alpha must not exceed beta",
) -> tuple[dict[str, Any], list[Any]]:
    """跑一次真实 DB 的导入（LLM 与冲突检测打桩；其余全走生产路径）。"""

    from unittest.mock import patch

    from app.services import rule_import_service as ris

    tenant_id = world.tenant_a
    with session_for(tenant_id) as db:
        rule_set = new_rule_set(db, tenant_id, prefix="e24")
        db.commit()
        rule_set_id = rule_set.id
    captured: list[Any] = []
    response = {"rules": [{"rule_text": rule_text, "tolerance": dict(tolerance or {})}]}
    llm = _CapturingLLM(response)
    with (
        patch.object(ris, "get_llm_client", return_value=llm),
        patch.object(
            ris,
            "get_prompt",
            side_effect=lambda _db, _tenant_id, key: (
                "{doc_types}{check_categories}{raw_text}"
                if key == "rule_import.user"
                else "system"
            ),
        ),
        patch.object(ris, "_known_doc_types", return_value=[]),
        patch.object(ris, "_known_check_categories", return_value=[]),
        patch.object(ris, "create_rule", side_effect=_capture_rule_factory(captured)),
        patch(
            "app.services.rule_conflict_detector.run_conflict_detection",
            return_value={},
        ),
    ):
        with session_for(tenant_id) as db:
            if with_directive:
                result = ris.import_rules_with_skills(
                    db, tenant_id, rule_set_id, rule_text
                )
            else:
                result = ris.import_rules_from_text(
                    db, tenant_id, rule_set_id, rule_text
                )
    return result, captured


def test_apply_stats_count_each_legacy_capability() -> None:
    from app.services import rule_parse_engine as engine

    stats = rve.empty_legacy_dependency()
    rules = [{"check_category": "alpha", "rule_text": "alpha gamma"}]
    engine.apply_field_mappings(
        rules, {"check_category": {"alpha": "gamma"}}, stats=stats
    )
    assert stats["legacy_skill_mapping_hit"] == 1
    engine.apply_term_normalization(rules, {"delta": ["gamma"]}, stats=stats)
    assert stats["legacy_skill_normalization_hit"] == 1
    engine.apply_defaults(
        rules,
        {"tolerance": {"amount_percent": 0, "weight_kg": 0}, "priority": {"gamma": 7}},
        stats=stats,
    )
    assert stats["legacy_skill_default_applied"] == 3
    engine.apply_text_preprocessing(
        "alpha",
        [engine.PreprocessStep(type="replace", pattern="a", replacement="b")],
        stats=stats,
    )
    assert stats["legacy_skill_preprocess_total"] == 1
    assert set(stats) <= set(rve.LEGACY_DEPENDENCY_KEYS)
    # 无命中不涨计数：mapping/normalization 记的是**真实替换次数**（不是声明数）；
    # preprocess_total 记的是**已执行的替换步数**（正则未匹配到文本也 +1），
    # 因此它刻意不参与退役判据（见引擎文档与退役用例）。
    engine.apply_field_mappings(rules, {"check_category": {"zzz": "gamma"}}, stats=stats)
    engine.apply_text_preprocessing(
        "alpha", [engine.PreprocessStep(type="replace", pattern="not-there", replacement="x")],
        stats=stats,
    )
    assert stats["legacy_skill_mapping_hit"] == 1
    assert stats["legacy_skill_preprocess_total"] == 2


def test_plan_digest_is_stable_and_plan_sensitive() -> None:
    entries = [
        entry("alpha_field", check("present", path="$.alpha")),
        entry("beta_field", check("numeric_range", path="$.beta", min=0, max=1)),
    ]
    # 注：``first``/``second`` 的摘要必须与"仅两条条目"的第一次编译一致
    first = rve.compile_validation_plan(entries, shape=rve.SHAPE_LEGACY_RULE)
    second = rve.compile_validation_plan(copy.deepcopy(entries), shape=rve.SHAPE_LEGACY_RULE)
    assert first.digest == second.digest and len(first.digest) == 64
    changed = rve.compile_validation_plan(
        entries + [entry("gamma_field", check("present", path="$.gamma"))],
        shape=rve.SHAPE_LEGACY_RULE,
    )
    assert changed.digest != first.digest
    assert rve.compile_validation_plan(entries, shape=rve.SHAPE_CANONICAL_AST).digest != first.digest
    # 规范投影：同一约束的不同书写方式（显式 status=active / 键序 / 未知条目键 / 空 message）
    # 必须得到同一指纹 —— 否则会凭空换幂等键、触发无谓重编译
    baseline_entry = entry("alpha_field", check("present", path="$.alpha"))
    variants = [
        dict(reversed(list(baseline_entry.items()))),
        entry("alpha_field", check("present", path="$.alpha"), status="active", note="tenant extra"),
        entry("alpha_field", check("present", path="$.alpha"), message=""),
    ]
    single = rve.compile_validation_plan([baseline_entry], shape=rve.SHAPE_LEGACY_RULE)
    for variant in variants:
        assert (
            rve.compile_validation_plan([variant], shape=rve.SHAPE_LEGACY_RULE).digest
            == single.digest
        ), variant
    assert single.digest != first.digest


def test_plan_digest_distinguishes_executability_changes() -> None:
    """改了约束却复用旧幂等键 = 静默跳过校验；两对"可执行/不可执行"必须指纹不同。"""

    def digest(entry_spec: Mapping[str, Any]) -> str:
        return rve.compile_validation_plan([entry_spec], shape=rve.SHAPE_LEGACY_RULE).digest

    missing_value = entry("alpha_field", check("eq", path="$.alpha"))
    explicit_null = entry("alpha_field", check("eq", path="$.alpha", value=None))
    assert rve.compile_validation_plan(
        [missing_value], shape=rve.SHAPE_LEGACY_RULE
    ).unsupported[0].reason == "missing_value"
    assert rve.compile_validation_plan(
        [explicit_null], shape=rve.SHAPE_LEGACY_RULE
    ).executable == 1
    assert digest(missing_value) != digest(explicit_null)

    clean = entry("alpha_field", check("present", path="$.alpha"))
    with_pattern = entry("alpha_field", check("present", path="$.alpha", pattern="(a+)+$"))
    assert rve.compile_validation_plan(
        [with_pattern], shape=rve.SHAPE_LEGACY_RULE
    ).unsupported[0].reason == "unknown_check_key"
    assert digest(clean) != digest(with_pattern)
    # 反向：完全相同的约束（含键序差异）仍必须同指纹
    assert digest(clean) == digest(dict(reversed(list(clean.items()))))
    assert digest(explicit_null) == digest(entry("alpha_field", check("eq", path="$.alpha", value=None)))


def test_empty_legacy_dependency_has_exactly_the_eight_keys_at_zero() -> None:
    counts = rve.empty_legacy_dependency()
    assert tuple(counts) == rve.LEGACY_DEPENDENCY_KEYS
    assert len(counts) == 8 and set(counts.values()) == {0}


def test_import_chain_executes_declared_validations(world: Any) -> None:  # noqa: F811
    result, captured = _run_import(
        world, tolerance={"amount_percent": 150, "weight_kg": 0}, with_directive=True
    )
    dependency = result["legacy_dependency"]
    assert dependency["legacy_skill_validation_applied"] >= 2
    assert dependency["legacy_skill_validation_failed"] >= 1
    assert dependency["legacy_skill_default_applied"] >= 1
    assert dependency["legacy_skill_validation_unmigrated"] == 0
    assert dependency["legacy_skill_validation_retired"] == 3
    assert captured, "规则应已入库"
    defects = captured[0]["defects"]
    invalid = [item for item in defects if item["type"] == "field_value_invalid"]
    assert invalid and invalid[0]["severity"] == "error"
    assert "amount_percent" in invalid[0]["description"]
    # 越界 → 阻断缺陷 → 待确认 + 禁用（既有健康度分类逻辑，不新增分支）
    assert captured[0]["status"] == "pending" and captured[0]["enabled"] is False


def test_import_chain_accepts_in_range_values_without_defects(world: Any) -> None:  # noqa: F811
    result, captured = _run_import(
        world, tolerance={"amount_percent": 0, "weight_kg": 0}, with_directive=True
    )
    assert result["legacy_dependency"]["legacy_skill_validation_failed"] == 0
    assert not [
        item for item in captured[0]["defects"] if item["type"] == "field_value_invalid"
    ]
    assert captured[0]["status"] == "confirmed" and captured[0]["enabled"] is True


def test_directive_free_import_keeps_the_old_key_set_and_does_not_execute_checks(
    world: Any,  # noqa: F811
) -> None:
    old_result, old_captured = _run_import(
        world, tolerance={"amount_percent": 150}, with_directive=False
    )
    new_result, _ = _run_import(
        world, tolerance={"amount_percent": 150}, with_directive=True
    )
    # 旧链路（import_rules_from_text）返回结构：冻结键集 + **只新增** legacy_dependency
    assert set(old_result) == {
        "total",
        "imported",
        "skipped",
        "rules",
        "errors",
        "conflict_report",
        "new_doc_types",
        "new_check_categories",
        "import_warnings",
        "source_coverage",
        "legacy_dependency",
    }
    assert old_result["legacy_dependency"] == rve.empty_legacy_dependency()
    # Skill 入口在旧键集之上只多 scenario / applied_skills
    assert set(new_result) - set(old_result) == {"scenario", "applied_skills"}
    # 无 directive：零字段校验、零额外缺陷（旧行为逐字保留）
    assert not [
        item for item in old_captured[0]["defects"] if item["type"].startswith("field_")
    ]
    assert old_captured[0]["status"] == "confirmed" and old_captured[0]["enabled"] is True


def test_legacy_dependency_is_folded_into_the_existing_import_summary_event(world: Any) -> None:  # noqa: F811
    from app.models import RefactorMetricEvent, RuleImportRun
    from app.services import refactor_metrics as metrics

    tenant_id = world.tenant_b
    with session_for(tenant_id) as db:
        rule_set = new_rule_set(db, tenant_id, prefix="e24-metrics")
        db.flush()
        run = RuleImportRun(
            tenant_id=tenant_id,
            rule_set_id=rule_set.id,
            task_id=f"task-{uuid.uuid4().hex[:8]}",
            status="success",
            total_chunks=1,
            parsed_chunks=1,
            total_rules=2,
            imported_rules=2,
            import_errors=0,
            conflict_found=0,
        )
        db.add(run)
        db.commit()
        run_id, rule_set_id = run.id, rule_set.id
        dependency = rve.empty_legacy_dependency()
        dependency["legacy_skill_mapping_hit"] = 3
        dependency["legacy_skill_validation_unmigrated"] = 0
        dependency["legacy_skill_validation_retired"] = 3
        event = metrics.record_import_summary(
            db,
            run,
            result={"legacy_dependency": dependency, "source_coverage": {}},
        )
        assert event is not None
        db.commit()
        db.refresh(event)
        assert event.event_type == "import_summary"
        assert event.reason_code == "ok"
        for key in rve.LEGACY_DEPENDENCY_KEYS:
            assert event.counts.get(key) == dependency[key], key
        assert event.counts["rule_imported"] == 2
        # 不新增 REASON_CODES / EVENT_TYPES：依赖度只是既有事件的计数键
        assert "import_summary" in metrics.EVENT_TYPES
        for key in rve.LEGACY_DEPENDENCY_KEYS:
            assert key not in metrics.EVENT_TYPES
            assert key not in metrics.REASON_CODES
        # 去重：同一 run 终态重复落档不产生第二条事件
        again = metrics.record_import_summary(
            db, run, result={"legacy_dependency": dependency}
        )
        assert again is None
        rows = db.execute(
            select(RefactorMetricEvent).where(
                RefactorMetricEvent.tenant_id == tenant_id,
                RefactorMetricEvent.event_type == "import_summary",
            )
        ).scalars().all()
        assert len(rows) == 1


def test_partial_legacy_dependency_is_tolerated(world: Any) -> None:  # noqa: F811
    from app.services import refactor_metrics as metrics

    tenant_id = world.tenant_b
    with session_for(tenant_id) as db:
        rule_set = new_rule_set(db, tenant_id, prefix="e24-partial")
        db.flush()
        from app.models import RuleImportRun

        run = RuleImportRun(
            tenant_id=tenant_id,
            rule_set_id=rule_set.id,
            task_id=f"task-{uuid.uuid4().hex[:8]}",
            status="success",
        )
        db.add(run)
        db.commit()
        event = metrics.record_import_summary(
            db, run, result={"legacy_dependency": {"legacy_skill_mapping_hit": 2, "unknown_key": 9}}
        )
        assert event is not None and event.counts["legacy_skill_mapping_hit"] == 2
        assert "unknown_key" not in event.counts
        assert run.id  # 缺键默认 0 由 empty_legacy_dependency() 在生产侧保证


# ============================================================================
# H 退出条件（新场景不得依赖新增 YAML / 人工 Skill）+ I 编译集成
# ============================================================================

_NEW_SCENARIO = "dg_transport"
_NEW_SCENARIO_CASE = "rule.dg_transport.policy"


def _generic_only_entries(world: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """新场景规则集实际生效的 directive（只应来自通用契约包）。"""

    from app.services.rule_parse_engine import compile_directive_with_skills

    with session_for(world.tenant_b) as db:
        rule_set = new_rule_set(db, world.tenant_b, prefix="e24-new-scenario")
        rule_set.scenario = _NEW_SCENARIO
        db.commit()
        directive, skills = compile_directive_with_skills(
            db, world.tenant_b, rule_set.id, scenario=_NEW_SCENARIO
        )
    return [rule.as_entry() for rule in directive.validations], [s.name for s in skills]


def test_h_new_scenario_has_no_skill_pack_of_its_own(world: Any) -> None:  # noqa: F811
    from app.default_rule_parse_skill import known_scenarios, packs_for_scenario

    assert _NEW_SCENARIO not in known_scenarios()
    assert [pack.key for pack in packs_for_scenario(_NEW_SCENARIO)] == ["generic"]
    entries, skill_names = _generic_only_entries(world)
    assert len(skill_names) == 1, skill_names
    assert all(item["field"].startswith("tolerance.") for item in entries), entries
    assert len(entries) == 4


def test_h_new_scenario_directive_is_generic_only_and_fully_migrated(world: Any) -> None:  # noqa: F811
    entries, _ = _generic_only_entries(world)
    plan = rve.compile_validation_plan(entries, shape=rve.SHAPE_CANONICAL_AST)
    assert plan.unmigrated_entries == 0, "新场景不得依赖未迁移的自然语言校验"
    assert plan.unsupported == ()
    assert plan.retired_entries == 1
    # 3 条 active 都是旧形状约束（规范侧由 E2.1 负责）⇒ 规范形态零可执行检查
    assert plan.executable == 0


def test_h_golden_new_scenario_ast_yields_zero_e24_findings(world: Any) -> None:  # noqa: F811
    import rule_ir_world as irw

    entries, _ = _generic_only_entries(world)
    plan = rve.compile_validation_plan(entries, shape="both")
    atomics = [
        atomic for case_id, atomic in irw.golden_atomics() if case_id == _NEW_SCENARIO_CASE
    ]
    assert len(atomics) == 4, "黄金集新场景用例应有 4 条 atomic rule"
    views = [
        rve.CandidateView.from_canonical_ast(irw.golden_ast(atomic), index=index)
        for index, atomic in enumerate(atomics)
    ]
    outcome = rve.evaluate_candidates(views, plan)
    assert outcome.candidate_issues == ()
    assert outcome.plan_level_issues == ()
    assert outcome.counts["legacy_skill_validation_unmigrated"] == 0
    assert not [issue for issue in outcome.issues if issue.rule_id.startswith("e24_")]


def _llm_spec_keys() -> tuple[str, ...]:
    """LLM 出参允许的键：**直接取自 ``CompilerRuleSpec`` 的字段**（手工清单会漂移）。

    回归教训：曾经手工抄一份白名单并漏掉 ``group_id``/``group_kind``，于是黄金
    ``atomic.dg.emergency_option``（``quantifier=at_least``）在回放里被误判成"契约缺口"。
    """

    return tuple(stages.CompilerRuleSpec.model_fields)


def _llm_spec(atomic: Mapping[str, Any]) -> dict[str, Any]:
    """黄金 atomic → LLM 出参形状（condition/exceptions 只给原文片段，与生产契约一致）。"""

    spec = {key: copy.deepcopy(atomic[key]) for key in _llm_spec_keys() if atomic.get(key) is not None}
    for key in ("condition", "exceptions"):
        spec[key] = [
            str(item.get("text")) if isinstance(item, Mapping) else str(item)
            for item in (spec.get(key) or [])
        ]
    return spec


def _new_scenario_script(atomics: list[Mapping[str, Any]]) -> list[Any]:
    return [
        rcw.parser_response(
            *[dict(_llm_spec(atomic), clause_id=f"c{index}") for index, atomic in enumerate(atomics, 1)]
        ),
        rcw.splitter_response(
            *[dict(_llm_spec(atomic), source_no=index) for index, atomic in enumerate(atomics, 1)]
        ),
        rcw.critic_response(*[rcw.critic_verdict(index) for index in range(1, len(atomics) + 1)]),
    ]


def test_h_llm_spec_projection_covers_the_group_keys() -> None:
    """回放投影必须覆盖出参模型的组合键，否则会把黄金 atomic 误判成"编译不了"。"""

    import rule_ir_world as irw

    keys = _llm_spec_keys()
    for required in ("group_id", "group_kind", "quantifier", "at_least_n"):
        assert required in keys, required
    atomic = next(
        item
        for case_id, item in irw.golden_atomics()
        if case_id == _NEW_SCENARIO_CASE and item.get("group_id")
    )
    projected = _llm_spec(atomic)
    assert projected["group_id"] == atomic["group_id"]
    assert projected["group_kind"] == atomic["group_kind"]


def test_h_new_scenario_golden_asts_compile_clean_and_are_all_accepted(world: Any) -> None:  # noqa: F811
    import rule_compiler_world as rcw
    import rule_ir_world as irw

    entries, _ = _generic_only_entries(world)
    atomics = [
        atomic for case_id, atomic in irw.golden_atomics() if case_id == _NEW_SCENARIO_CASE
    ]
    texts = tuple(str(atomic["statement"]) for atomic in atomics)
    # E2.5：脚本必须**显式**给出语义去重的裁决（测试替身默认返回"漏项"，
    # 那是唯一安全的默认值——需要"干净编译"的用例要自己把逐对 distinct 写出来）。
    spec_count = len(atomics)
    compiled = rcw.compile_for(
        world,
        responses=_new_scenario_script([dict(atomic) for atomic in atomics])
        + [rcw.dedup_response(*rcw.candidate_pairs(spec_count))],
        texts=texts,
        clause_map=rcw.clause_map_for(texts),
        validation_specs=entries,
        tenant_id=world.tenant_b,
    )
    assert compiled.outcome.state == "resolving"
    # ★ E2.4 退出条件（权威口径）：零 e24 Finding、零未迁移、字段校验 ok
    payload = compiled.stage_payload("validator")
    assert payload["field_validation"]["unmigrated"] == 0
    # 3 条 active 约束都是旧形状 ⇒ 规范侧的字段校验计划为空，状态必须是 skipped（不是"跑过了"）
    assert payload["field_validation"]["checks"] == 0
    assert payload["field_validation"]["status"] == "skipped"
    assert payload["field_validation"]["failed"] == 0
    assert not [item for item in compiled.findings() if item.reason_code.startswith("e24_")]
    assert not [
        code
        for code in payload["error_codes"] + payload["warning_codes"]
        if code.startswith("e24_")
    ]
    # 黄金 4 条候选**全部直接通过**（含 at_least 组合：group_id/group_kind 在出参白名单里）
    assert compiled.outcome.accepted == len(atomics)
    assert compiled.outcome.escalated == 0
    # 零 e24（E2.4 退出条件）且零 error 级 Finding（= 没有候选被判死）；
    # 黄金 atomic 自带的 e21_warn_* 是 E2.1 的非阻塞告警（manifest 的 evidence 需求未写
    # value_type 等），与本次字段校验无关，不在此断言范围内。
    assert not [item for item in compiled.findings() if item.reason_code.startswith("e24_")]
    import sys as _sys
    assert not [item for item in compiled.findings() if item.severity == "error"]
    grouped = [
        item
        for item in compiled.candidates()
        if (item.canonical_ast or {}).get("group_id")
    ]
    assert grouped and grouped[0].status == "accepted"


def test_i_validator_payload_records_field_validation_and_dependency(world: Any) -> None:  # noqa: F811
    specs = [
        entry(
            "alpha",
            check("present", path="$.alpha", id="alpha.present"),
            message="alpha field is required",
        )
    ]
    compiled = rcw.compile_for(
        world, responses=rcw.passing_script(), validation_specs=specs, tenant_id=world.tenant_b
    )
    payload = compiled.stage_payload("validator")
    assert set(payload["field_validation"]) >= {"status", "plan_digest", "failed", "unmigrated"}
    assert payload["field_validation"]["status"] == "ok"
    assert payload["field_validation"]["failed"] == 1
    assert set(payload["legacy_dependency"]) == set(rve.LEGACY_DEPENDENCY_KEYS)
    assert payload["legacy_dependency"]["legacy_skill_validation_failed"] == 1
    # 思维链绝不进 payload（E2.3 既有硬约束照旧）
    from app.models.rule_lifecycle_guards import find_chain_of_thought_key

    assert find_chain_of_thought_key(payload) is None
    # Finding 落库：reason_code / discriminator / 证据齐备
    from app.services.rule_lifecycle_hash import compute_finding_fingerprint

    findings = [item for item in compiled.findings() if item.reason_code.startswith("e24_")]
    assert len(findings) == 1
    assert findings[0].blocking is True and findings[0].type == "missing_value"
    assert findings[0].evidence[0]["ref"]["check_id"] == "alpha.present"
    assert findings[0].impact["check_ids"] == ["alpha.present"]
    # discriminator（reason_code:check_id）确实进了指纹（同一候选两条 check 各自成条）
    assert findings[0].fingerprint == compute_finding_fingerprint(
        finding_type=findings[0].type,
        reason_code=findings[0].reason_code,
        target_kind=findings[0].target_kind,
        target_ref=findings[0].target_ref,
        discriminator=f"{rve.REASON_FIELD_MISSING}:alpha.present",
    )
    # stage 名仍是 6 个（不新增阶段）
    assert {row.stage for row in compiled.stages()} == set(stages.COMPILER_STAGES)


def test_i_warning_severity_check_lowers_validator_pass_component(world: Any) -> None:  # noqa: F811
    specs = [
        entry(
            "alpha",
            check("present", path="$.alpha", id="alpha.present"),
            severity="warning",
        )
    ]
    compiled = rcw.compile_for(
        world, responses=rcw.passing_script(), validation_specs=specs, tenant_id=world.tenant_b
    )
    candidate = compiled.candidates()[0]
    metadata = dict(candidate.canonical_ast.get("metadata") or {})
    confidence = dict(metadata.get("confidence") or {})
    components = dict(confidence.get("components") or {})
    assert components["validator_pass"] < 1.0, components
    assert compiled.outcome.accepted == 1 and compiled.outcome.escalated == 0


def test_i_plan_level_unsupported_is_one_non_blocking_warning_only_on_first_attempt(
    world: Any,  # noqa: F811
) -> None:
    specs = [entry("alpha", check("present", path="$.alpha", pattern="(a+)+$"))]
    compiled = rcw.compile_for(
        world, responses=rcw.passing_script(), validation_specs=specs, tenant_id=world.tenant_b
    )
    e24 = [item for item in compiled.findings() if item.reason_code.startswith("e24_")]
    assert len(e24) == 1
    assert e24[0].reason_code == rve.REASON_FIELD_CHECK_UNSUPPORTED
    assert e24[0].severity == "warning" and e24[0].blocking is False
    payload = compiled.stage_payload("validator")
    assert payload["field_validation"]["unsupported"] == 1
    # attempt 门：第二轮只有候选级结论，不发第二条 plan 级 warning
    plan = rcw.rc.build_validation_plan(specs)
    capture = SimpleNamespace(validation_plan=plan, field_validation_degraded=False)
    first = rcw.rc._run_field_validation(capture, [canonical_ast()], attempt=1)
    second = rcw.rc._run_field_validation(capture, [canonical_ast()], attempt=2)
    assert len(first.plan_level_issues) == 1 and second.plan_level_issues == ()


def test_i_off_mode_keeps_zero_field_validation(world: Any) -> None:  # noqa: F811
    specs = [entry("alpha", check("present", path="$.alpha"))]
    before = rcw.table_counts(world.tenant_b)
    compiled = rcw.compile_for(
        world,
        responses=rcw.passing_script(),
        mode="off",
        validation_specs=specs,
        tenant_id=world.tenant_b,
    )
    assert compiled.outcome.state == "off" and compiled.run() is None
    assert compiled.stages() == () and compiled.findings() == []
    assert rcw.table_counts(world.tenant_b) == before


def test_i_config_hash_and_idempotency_follow_the_plan_digest(world: Any) -> None:  # noqa: F811
    # E2.5：新增两个去重 KNOB + 两把提示词模板进配置哈希 ⇒ 算法版本 2 → 3
    # E2.6：新增 ontology_resolution 阶段 + 四个本体 KNOB ⇒ v3 → v4
    assert stages.COMPILER_IDEMPOTENCY_VERSION == 4
    plan_a = rcw.rc.build_validation_plan([entry("alpha", check("present", path="$.alpha"))])
    plan_b = rcw.rc.build_validation_plan([entry("beta", check("present", path="$.beta"))])
    base = {
        "pipeline_version": stages.COMPILER_PIPELINE_VERSION,
        "model_snapshot": {"client": "FakeLLM", "model": "m"},
        "prompt_snapshot": {},
        "settings": stages.normalize_settings(None),
        "skill_snapshot": (),
    }
    head_a = stages.build_compiler_config_hash(**base, validation_plan_digest=plan_a.digest)
    head_b = stages.build_compiler_config_hash(**base, validation_plan_digest=plan_b.digest)
    head_none = stages.build_compiler_config_hash(**base)
    assert len({head_a, head_b, head_none}) == 3
    assert rcw.rc.build_validation_plan([]) is None
    # 真编译：校验声明不同 ⇒ 幂等键不同 ⇒ 不会命中旧 plan 的缓存 run
    first = rcw.compile_for(
        world,
        responses=rcw.passing_script(),
        validation_specs=[entry("alpha", check("present", path="$.alpha"))],
        tenant_id=world.tenant_b,
        rule_set_id=None,
    )
    second = rcw.compile_for(
        world,
        responses=rcw.passing_script(),
        validation_specs=[entry("beta", check("present", path="$.beta"))],
        tenant_id=world.tenant_b,
        rule_set_id=first.rule_set_id,
        content_hash=None,
    )
    assert first.outcome.state == "resolving" and second.outcome.state == "resolving"


def test_i_engine_failure_degrades_without_changing_the_run_state(
    world: Any, monkeypatch: Any  # noqa: F811
) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("engine exploded")

    monkeypatch.setattr(rcw.rc, "evaluate_candidates", _boom)
    compiled = rcw.compile_for(
        world,
        responses=rcw.passing_script(),
        validation_specs=[entry("alpha", check("present", path="$.alpha"))],
        tenant_id=world.tenant_b,
    )
    assert compiled.outcome.state == "resolving"
    payload = compiled.stage_payload("validator")
    assert payload["field_validation"]["status"] == "degraded"
    assert compiled.outcome.accepted == 1
    row = compiled.run()
    assert row is not None and row.status not in ("failed",)


def test_i_repeat_compile_touches_the_same_e24_finding(world: Any) -> None:  # noqa: F811
    import rule_compiler_world as rcw
    from app.models import RuleFinding

    specs = [entry("alpha", check("present", path="$.alpha", id="alpha.present"))]
    compiled = rcw.compile_for(
        world, responses=rcw.passing_script(), validation_specs=specs, tenant_id=world.tenant_b
    )
    first = [item for item in compiled.findings() if item.reason_code.startswith("e24_")]
    assert len(first) == 1
    fingerprint = first[0].fingerprint
    again = rcw.compile_for(
        world,
        responses=rcw.passing_script(),
        validation_specs=specs,
        tenant_id=world.tenant_b,
        rule_set_id=compiled.rule_set_id,
    )
    with session_for(world.tenant_b) as db:
        rows = db.execute(
            select(RuleFinding).where(
                RuleFinding.tenant_id == world.tenant_b,
                RuleFinding.rule_set_id == compiled.rule_set_id,
                RuleFinding.fingerprint == fingerprint,
            )
        ).scalars().all()
    assert len(rows) == 1, "同指纹二次检出必须 upsert=touch 而不是新插一行"
    assert again.outcome.state == "resolving"
    assert rows[0].reopen_count == 0


# ============================================================================
# G3 / G4 守卫（C5）与退役窗口（F）
# ============================================================================


def test_g3_db_builtin_rows_match_the_yaml_audit(world: Any) -> None:  # noqa: F811
    from app.default_rule_parse_skill import load_builtin_skill_packs
    from app.models import RuleParseSkill

    packs = load_builtin_skill_packs()
    with session_for(world.tenant_a) as db:
        rows = db.execute(
            select(RuleParseSkill).where(
                RuleParseSkill.is_builtin.is_(True),
                RuleParseSkill.tenant_id.is_(None),
            )
        ).scalars().all()
    assert len(rows) == len(packs) >= 3
    by_scenario = {row.scenario: row for row in rows}
    for pack in packs:
        row = by_scenario[pack.scenario]
        # ① 种子幂等：DB 行与 YAML 逐字一致（G1 的文件级守卫因此等价于 DB 守卫）
        assert row.content == pack.content, pack.key
        # ② 同口径计数：DB 内置行不得比 YAML 多出人工条目
        assert (
            rve.audit_legacy_skill_content(row.content).counts()
            == rve.audit_legacy_skill_content(pack.content).counts()
        ), pack.key
        assert rve.audit_legacy_skill_content(row.content).nl_validations == 0, pack.key


def _skill_payload(**kwargs: Any) -> Any:
    from app.schemas.rule_parse_skill import RuleParseSkillCreate

    return RuleParseSkillCreate(**kwargs)


def test_g4_create_skill_rejects_new_manual_entries(world: Any) -> None:  # noqa: F811
    from app.services import rule_parse_skill_service as skills

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="e24-g4")
        db.commit()
        rule_set_id = rule_set.id
        # 纯提示词经验的 Skill 可以新建（LLM 维护通道）
        created = skills.create_skill(
            db,
            world.tenant_a,
            rule_set_id,
            _skill_payload(
                name="经验修正（测试）",
                content={
                    "prompt_instructions": ["alpha 类规则按 beta 解析"],
                    "field_mappings": {},
                    "term_normalization": {},
                    "text_preprocessing": [],
                    "validations": [],
                },
            ),
        )
        assert created.id is not None
        for content, label in (
            ({"field_mappings": {"check_category": {"齐套": "齐套性"}}}, "field_mappings"),
            ({"term_normalization": {"齐套性": ["齐套"]}}, "term_normalization"),
            (
                {"text_preprocessing": [{"type": "replace", "pattern": "(a+)+$", "replacement": "a"}]},
                "text_preprocessing",
            ),
        ):
            with pytest.raises(ValueError) as excinfo:
                skills.create_skill(
                    db,
                    world.tenant_a,
                    rule_set_id,
                    _skill_payload(name=f"新增-{label}", content=dict(content)),
                )
            assert label in str(excinfo.value)


def test_g4_update_skill_allows_deletion_and_checks_but_rejects_growth(world: Any) -> None:  # noqa: F811
    from app.schemas.rule_parse_skill import RuleParseSkillUpdate
    from app.services import rule_parse_skill_service as skills

    base_content = {
        "prompt_instructions": ["alpha"],
        "field_mappings": {"check_category": {"a": "A", "b": "B"}},
        "term_normalization": {"A": ["a1", "a2"]},
        "text_preprocessing": [
            {"type": "replace", "pattern": "x", "replacement": "y", "description": "d"},
            {"type": "replace", "pattern": "z", "replacement": "w", "description": "d2"},
        ],
        "validations": [
            {"field": "alpha_field", "rule": "alpha", "severity": "error"},
        ],
    }
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="e24-g4-update")
        db.commit()
        # 建一条"历史人工 Skill"（内容是迁移前的人工条目，用于验证删除/子集放行）
        from app.models import RuleParseSkill

        custom = RuleParseSkill(
            tenant_id=world.tenant_a,
            rule_set_id=rule_set.id,
            name="历史人工 Skill",
            is_builtin=False,
            enabled=True,
            priority=100,
            content=copy.deepcopy(base_content),
            version=1,
        )
        db.add(custom)
        db.commit()
        skill_id = custom.id

        # ① 纯删除 / 子集 ⇒ 放行
        reduced = copy.deepcopy(base_content)
        reduced["field_mappings"] = {"check_category": {"a": "A"}}
        reduced["term_normalization"] = {}
        reduced["text_preprocessing"] = reduced["text_preprocessing"][:1]
        updated = skills.update_skill(
            db,
            world.tenant_a,
            rule_set.id,
            skill_id,
            RuleParseSkillUpdate(content=reduced),
        )
        assert updated is not None and updated.version == 2

        # ①b 给既有预处理步补 description（非语义键）⇒ 放行，不算"新增条目"
        annotated = copy.deepcopy(reduced)
        annotated["text_preprocessing"][0]["description"] = "补一句说明"
        annotated_out = skills.update_skill(
            db,
            world.tenant_a,
            rule_set.id,
            skill_id,
            RuleParseSkillUpdate(content=annotated),
        )
        assert annotated_out is not None and annotated_out.version == 3

        # ② 仅改 prompt_instructions / 加声明式 check ⇒ 放行
        evolved = copy.deepcopy(reduced)
        evolved["prompt_instructions"] = ["alpha", "beta"]
        evolved["validations"] = [
            {
                "field": "alpha_field",
                "rule": "alpha",
                "severity": "error",
                "check": {"op": "present", "path": "$.alpha"},
            }
        ]
        grown = skills.update_skill(
            db,
            world.tenant_a,
            rule_set.id,
            skill_id,
            RuleParseSkillUpdate(content=evolved),
        )
        assert grown is not None and grown.version == 4

        # ③ 新增映射键/别名、改映射目标、新增预处理步骤 ⇒ 拒绝
        for mutate, label in (
            (lambda content: content["field_mappings"].update({"doc_type": {"a": "A"}}), "new_key"),
            (
                lambda content: content["field_mappings"]["check_category"].update({"c": "C"}),
                "new_entry",
            ),
            (
                lambda content: content["field_mappings"]["check_category"].update({"a": "Z"}),
                "rewritten",
            ),
            (
                lambda content: content["term_normalization"].update({"A": ["a3"]}),
                "new_variant",
            ),
            (
                lambda content: content["text_preprocessing"].append(
                    {"type": "replace", "pattern": "new", "replacement": "n"}
                ),
                "new_step",
            ),
            (
                lambda content: content["text_preprocessing"].__setitem__(
                    0, {"type": "replace", "pattern": "x2", "replacement": "y"}
                ),
                "rewritten_pattern",
            ),
            (
                lambda content: content["text_preprocessing"].__setitem__(
                    0, {"type": "extraction", "extraction": "$.alpha", "description": "补一句说明"}
                ),
                "rewritten_type",
            ),
        ):
            candidate = copy.deepcopy(evolved)
            mutate(candidate)
            with pytest.raises(ValueError) as excinfo:
                skills.update_skill(
                    db,
                    world.tenant_a,
                    rule_set.id,
                    skill_id,
                    RuleParseSkillUpdate(content=candidate),
                )
            assert label.split("_")[0] in str(excinfo.value) or "禁止通过 Skill" in str(excinfo.value)

        # ④ 闸门拒绝后内容没被写坏
        db.refresh(custom)
        assert custom.version == 4


def test_g4_builtin_copy_is_allowed_but_cannot_grow(world: Any) -> None:  # noqa: F811
    from app.default_rule_parse_skill import load_builtin_skill_packs
    from app.schemas.rule_parse_skill import RuleParseSkillUpdate
    from app.models import RuleParseSkill
    from app.services import rule_parse_skill_service as skills

    trade_pack = next(pack for pack in load_builtin_skill_packs() if pack.scenario == "trade")
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="e24-g4-builtin")
        db.commit()
        builtin = db.execute(
            select(RuleParseSkill).where(
                RuleParseSkill.is_builtin.is_(True),
                RuleParseSkill.tenant_id.is_(None),
                RuleParseSkill.scenario == "trade",
            )
        ).scalars().one()
        # ① 原样副本（子集语义）⇒ 放行
        copy_out = skills.update_skill(
            db,
            world.tenant_a,
            rule_set.id,
            builtin.id,
            RuleParseSkillUpdate(content=copy.deepcopy(trade_pack.content)),
        )
        assert copy_out is not None
        # ② 副本上新增人工条目 ⇒ 拒绝
        grown = copy.deepcopy(trade_pack.content)
        grown["field_mappings"].setdefault("check_category", {})["新别名"] = "基础判断"
        with pytest.raises(ValueError):
            skills.update_skill(
                db,
                world.tenant_a,
                rule_set.id,
                builtin.id,
                RuleParseSkillUpdate(content=grown),
            )
        # ③ 内置原文未被就地修改
        db.refresh(builtin)
        assert builtin.content == trade_pack.content


def _import_metric_event(db: Any, tenant_id: Any, rule_set_id: Any, counts: Mapping[str, int]) -> Any:
    from app.models import RefactorMetricEvent

    event = RefactorMetricEvent(
        tenant_id=tenant_id,
        stage="import",
        event_type="import_summary",
        reason_code="ok",
        counts=dict(counts),
        refs={"rule_set_id": str(rule_set_id)},
        dedup_key=f"import:import_summary:{uuid.uuid4()}",
    )
    db.add(event)
    db.commit()
    return event


def test_evaluate_skill_retirement_requires_a_full_window_of_clean_runs(world: Any) -> None:  # noqa: F811
    tenant_id = world.tenant_b
    with session_for(tenant_id) as db:
        rule_set = new_rule_set(db, tenant_id, prefix="e24-retire")
        db.commit()
        rule_set_id = rule_set.id
        verdict = rve.evaluate_skill_retirement(db, tenant_id, rule_set_id)
        assert verdict.retire is False and verdict.reason == "insufficient_history"
        assert verdict.runs_considered == 0
        for _ in range(3):
            _import_metric_event(db, tenant_id, rule_set_id, rve.empty_legacy_dependency())
        verdict = rve.evaluate_skill_retirement(db, tenant_id, rule_set_id)
        assert verdict.retire is True and verdict.reason == "ok"
        assert verdict.runs_considered == 3 and verdict.counterexamples == ()
        # 一轮出现人工依赖 ⇒ 不可退役（窗口内任一非零即否决）
        dirty = rve.empty_legacy_dependency()
        dirty["legacy_skill_mapping_hit"] = 2
        _import_metric_event(db, tenant_id, rule_set_id, dirty)
        verdict = rve.evaluate_skill_retirement(db, tenant_id, rule_set_id)
        assert verdict.retire is False and verdict.reason == "legacy_skill_in_use"
        assert any(item.startswith("legacy_skill_mapping_hit") for item in verdict.counterexamples)
        # 未迁移的自然语言校验同样否决（R4）
        dirty_nl = rve.empty_legacy_dependency()
        dirty_nl["legacy_skill_validation_unmigrated"] = 1
        _import_metric_event(db, tenant_id, rule_set_id, dirty_nl)
        verdict = rve.evaluate_skill_retirement(db, tenant_id, rule_set_id)
        assert verdict.retire is False
        assert any(
            item.startswith("legacy_skill_validation_unmigrated")
            for item in verdict.counterexamples
        )


def test_retirement_criterion_ignores_preprocess_total(world: Any) -> None:  # noqa: F811
    """``preprocess_total`` 只数"已执行步数"，不构成"还在依赖人工 Skill"的证据。"""

    tenant_id = world.tenant_b
    with session_for(tenant_id) as db:
        rule_set = new_rule_set(db, tenant_id, prefix="e24-retire-preprocess")
        db.commit()
        rule_set_id = rule_set.id
        counts = rve.empty_legacy_dependency()
        counts["legacy_skill_preprocess_total"] = 4  # 每次导入都跑了 4 个预处理步
        counts["legacy_skill_validation_applied"] = 3
        counts["legacy_skill_validation_retired"] = 3
        for _ in range(3):
            _import_metric_event(db, tenant_id, rule_set_id, counts)
        verdict = rve.evaluate_skill_retirement(db, tenant_id, rule_set_id)
        assert verdict.retire is True, verdict
        assert verdict.counts["legacy_skill_preprocess_total"] == 4


def test_evaluate_skill_retirement_checks_the_compilation_side(world: Any) -> None:  # noqa: F811
    tenant_id = world.tenant_b
    # ① 有未迁移声明的最新编译 run ⇒ 否决
    stale = rcw.compile_for(
        world,
        responses=rcw.passing_script(),
        validation_specs=[entry("statement", check("present", path="$.statement"))],
        tenant_id=tenant_id,
    )
    with session_for(tenant_id) as db:
        for _ in range(3):
            _import_metric_event(db, tenant_id, stale.rule_set_id, rve.empty_legacy_dependency())
        verdict = rve.evaluate_skill_retirement(db, tenant_id, stale.rule_set_id)
        assert verdict.retire is True and verdict.compile_checked is True
    unmigrated = rcw.compile_for(
        world,
        responses=rcw.passing_script(),
        validation_specs=[entry("alpha")],
        tenant_id=tenant_id,
    )
    with session_for(tenant_id) as db:
        for _ in range(3):
            _import_metric_event(db, tenant_id, unmigrated.rule_set_id, rve.empty_legacy_dependency())
        verdict = rve.evaluate_skill_retirement(db, tenant_id, unmigrated.rule_set_id)
        assert verdict.retire is False and verdict.reason == "unmigrated_present"
    # ② 编译链路有 e24 Finding ⇒ 否决
    broken = rcw.compile_for(
        world,
        responses=rcw.passing_script(),
        validation_specs=[entry("alpha", check("present", path="$.alpha", id="alpha.present"))],
        tenant_id=tenant_id,
    )
    with session_for(tenant_id) as db:
        for _ in range(3):
            _import_metric_event(db, tenant_id, broken.rule_set_id, rve.empty_legacy_dependency())
        verdict = rve.evaluate_skill_retirement(db, tenant_id, broken.rule_set_id)
        assert verdict.retire is False and verdict.reason == "compile_findings_present"


def test_load_validation_plan_follows_the_import_merge_order(world: Any) -> None:  # noqa: F811
    from app.services import rule_parse_skill_service as skills

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="e24-load")
        db.commit()
        # 出厂场景（未勾选 Skill）：通用契约 + trade 场景包 ⇒ 3 active / 3 retired
        plan = rve.load_validation_plan(db, world.tenant_a, rule_set.id)
        assert plan.executable == 3
        assert plan.retired_entries == 3 and plan.unmigrated_entries == 0
        assert plan.digest == rve.compile_validation_plan(
            [
                item
                for filename in legacy_baseline()["packs"]
                for item in pack_validations(filename)
            ],
            shape=rve.PLAN_SHAPE_ANY,
        ).digest
        # 自定义场景通道（勾选 Skill）：系统预设 + 勾选的 Skill，后写覆盖先写
        custom = skills.create_skill(
            db,
            world.tenant_a,
            rule_set.id,
            _skill_payload(
                name="alpha 声明式校验",
                content={
                    "validations": [
                        {
                            "field": "alpha_field",
                            "rule": "alpha must be present",
                            "severity": "error",
                            "check": {"id": "alpha.present", "op": "present", "path": "$.alpha"},
                        }
                    ]
                },
            ),
        )
        overlay = rve.load_validation_plan(db, world.tenant_a, rule_set.id, skill_ids=[custom.id])
        assert overlay.executable == 4
        assert "alpha.present" in overlay.check_ids
        assert overlay.unmigrated_entries == 0


def test_load_validation_plan_strict_skill_ids_shares_import_error_semantics(world: Any) -> None:  # noqa: F811
    """E2.7 / E2.4 §登记 ⑧：``strict_skill_ids`` 让编译快照与导入链路取**同一处**错误语义。

    - 默认 ``False``：缺失/停用静默跳过（**旧调用方逐字节不变** —— 用同一输入对照）；
    - ``True``：缺失 ⇒ ``unknown_skill_id``，停用 ⇒ ``skill_disabled``；两者都是
      ``ValueError`` 子类（既有 ``pytest.raises(ValueError)`` 断言继续成立）。
    """

    from app.services import rule_parse_skill_service as skills

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="e27-strict")
        db.commit()
        created = skills.create_skill(
            db,
            world.tenant_a,
            rule_set.id,
            _skill_payload(
                name="alpha 声明式校验（strict 用例）",
                content={
                    "validations": [
                        {
                            "field": "alpha_field",
                            "rule": "alpha must be present",
                            "severity": "error",
                            "check": {"id": "alpha.present", "op": "present", "path": "$.alpha"},
                        }
                    ]
                },
            ),
        )
        ghost = uuid.uuid4()

        # 默认档：缺失的 skill 静默跳过 —— 与"只传存在的那个"逐字节同结果
        loose = rve.load_validation_plan(
            db, world.tenant_a, rule_set.id, skill_ids=[created.id, ghost]
        )
        baseline = rve.load_validation_plan(
            db, world.tenant_a, rule_set.id, skill_ids=[created.id]
        )
        assert loose.digest == baseline.digest
        assert loose.check_ids == baseline.check_ids

        # 严格档：与导入链路同一错误类型 + 机器可读 code
        assert issubclass(rve.ValidationPlanSkillInvalid, ValueError)
        with pytest.raises(rve.ValidationPlanSkillInvalid) as missing:
            rve.load_validation_plan(
                db, world.tenant_a, rule_set.id, skill_ids=[created.id, ghost], strict_skill_ids=True
            )
        assert missing.value.code == rve.SKILL_INVALID_UNKNOWN
        assert list(missing.value.missing) == [ghost]

        # 停用 ⇒ skill_disabled
        from app.models import RuleParseSkill

        skill_row = db.get(RuleParseSkill, created.id)
        skill_row.enabled = False
        db.flush()
        with pytest.raises(rve.ValidationPlanSkillInvalid) as disabled:
            rve.load_validation_plan(
                db, world.tenant_a, rule_set.id, skill_ids=[created.id], strict_skill_ids=True
            )
        assert disabled.value.code == rve.SKILL_INVALID_DISABLED
        assert "alpha 声明式校验（strict 用例）" in disabled.value.disabled
        db.rollback()


def test_validation_specs_from_plan_freezes_the_compile_snapshot(world: Any) -> None:  # noqa: F811
    """E2.4 §登记 ⑦ 的桥：``ValidationPlan.specs`` → ``CompileRequest.validation_specs``。"""

    from app.services import rule_compiler as compiler

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="e27-bridge")
        db.commit()
        plan = rve.load_validation_plan(db, world.tenant_a, rule_set.id)
        specs = compiler.validation_specs_from_plan(plan)
        assert len(specs) == len(plan.specs) > 0
        assert all(isinstance(item, dict) for item in specs)
        # 编译器按同一份 specs 重建出同 digest 的计划（冻结语义：不再读 DB）
        assert rve.compile_validation_plan(specs, shape=rve.PLAN_SHAPE_ANY).digest == plan.digest
        # 非计划输入零异常（接线期容错）
        assert compiler.validation_specs_from_plan(None) == ()
        assert compiler.validation_specs_from_plan(object()) == ()


# ============================================================================
# 独立脚本入口
# ============================================================================


def _discover(namespace: Mapping[str, Any]) -> list[Callable[..., Any]]:
    found: list[Callable[..., Any]] = []
    for name, value in sorted(namespace.items()):
        if name.startswith("test_") and callable(value) and not inspect.signature(value).parameters:
            found.append(value)
    return found


def main() -> int:
    if not os.environ.get("TEST_DATABASE_URL", "").endswith("_test"):
        print(
            "[db-safety] 独立脚本入口必须先导出以 _test 结尾的 TEST_DATABASE_URL",
            file=sys.stderr,
        )
        return EXIT_CODE_UNSAFE_DATABASE
    passed = failed = 0
    failures: list[str] = []
    for function in _discover(globals()):
        try:
            function()
        except Exception as exc:  # noqa: BLE001 - 独立脚本需要打印全部失败
            failed += 1
            failures.append(function.__name__)
            print(f"[FAIL] {function.__name__} -> {exc}")
            traceback.print_exc()
        else:
            passed += 1
            print(f"[PASS] {function.__name__}")
    print(f"[RULE-VALIDATION] passed={passed} failed={failed}")
    if failures:
        print("失败用例: " + ", ".join(failures))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
