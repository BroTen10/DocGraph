# -*- coding: utf-8 -*-
"""Task E3.1 / C2：执行计划纯编译器测试（零 DB / 零 Neo4j / 零 LLM / 零联网）。

覆盖（与实施计划 §6 的清单逐条对应）：

1. **49 算子全覆盖**：``set(PRIMITIVE_BY_OPERATOR) == set(OPERATORS)``、长度 49、值域落在
   ``EXECUTION_PRIMITIVES``，并对每个算子做参数化端到端编译（根原语 == 映射值）；
2. **映射表与版本**：``MAPPING_FINGERPRINT`` 冻结、``PLANNER_BY_HINT`` 与
   ``rule_projection.ROUTE_BY_HINT`` 逐项对账、legacy 别名表与
   ``doc_normalizer._OPERATOR_NORMALIZATION`` / ``graph_builder_service`` 对账；
3. **形状**：量词四态、组合语义、条件/例外、容差四种归一、语义/混合显式计划、
   ``non_executable`` 全部原因码、敌意输入不抛、Finding 词表与 blocking 规则；
4. **可重放三层**（Q7）：同输入两次同哈希、dict 插入序打乱同哈希、
   ``PYTHONHASHSEED=0/1`` 子进程逐条同哈希；计划内无运行时身份；
5. **黄金集**：20 条全部 ``status != non_executable`` 且 ``planner == ROUTE_BY_HINT[hint]``；
6. **守卫有牙齿**：只读 HASHED 字段 / 纯库 import 白名单 / 零业务字面量与 CJK 常量，
   全部做成"接收路径"的函数，可用 /tmp 副本注入违规证明其有效性；
7. **兼容边回归**（§0-F 的真实缺口）：兼容边必须能被**真** ``_dispatch_compare`` 消费，
   不出现 ``unsupported_operator``。

运行：``backend/.venv/bin/python -m pytest tests/test_rule_execution_compiler.py -q``
（纯用例，无 DB 依赖；不提供独立脚本入口，理由同 ``tests/test_rule_projection.py``。）
"""

from __future__ import annotations

import ast as py_ast
import copy
import json
import os
import subprocess
import sys
import uuid
from decimal import Decimal
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = TEST_DIR.parent
BACKEND_DIR = REPO_ROOT / "backend"
SERVICES_DIR = BACKEND_DIR / "app" / "services"
RULE_IR_DIR = TEST_DIR / "rule_ir"
GOLDEN_DIR = TEST_DIR / "golden"
COMPILER_PATH = SERVICES_DIR / "rule_execution_compiler.py"
for _candidate in (str(RULE_IR_DIR), str(GOLDEN_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

import rule_ir_world as irw  # noqa: E402  (must come after sys.path setup)

from app.rule_ir import (  # noqa: E402
    EXECUTION_HINTS,
    GROUP_KIND_QUANTIFIERS,
    OBLIGATION_ALLOWED_OPERATORS,
    OPERATORS,
    OPERATOR_SPECS,
    TIME_UNITS,
    validate_ast,
)
from app.services import rule_execution_compiler as comp  # noqa: E402

REASONS = comp.FINDING_REASON_CODES


# ============================================================================
# AST 构造器（领域中立词：alpha/beta…；不复用黄金集业务数据）
# ============================================================================


def base_ast(**overrides) -> dict:
    ast = {
        "schema_version": "2.0",
        "statement": "alpha document field must satisfy beta condition",
        "subject": {"object_type": "alpha_doc", "field": "alpha_field"},
        "object": {"object_type": "beta_doc", "field": "beta_field"},
        "obligation": "compare",
        "operator": "le",
        "condition": [],
        "exceptions": [],
        "quantifier": "one",
        "evidence_requirements": [],
        "execution_hint": "deterministic",
    }
    ast.update(overrides)
    return ast


def need(need_id: str, *, object_type: str = "alpha_doc", field: str = "alpha_field") -> dict:
    return {"need_id": need_id, "object_type": object_type, "field": field}


def ast_for_operator(operator: str) -> dict:
    """给每个算子一个"形状合法"的 AST（参数化全覆盖用）。"""

    spec = OPERATOR_SPECS[operator]
    family = spec.family
    if family == "ordered_comparison":
        return base_ast(operator=operator, currency="CNY")
    if family == "tolerance_comparison":
        return base_ast(
            operator=operator,
            currency="CNY",
            tolerance={"type": "relative", "value": 0.05},
        )
    if family == "date_order":
        return base_ast(
            operator=operator,
            subject={"object_type": "alpha_doc", "field": "alpha_date", "value_type": "date"},
            object={"object_type": "beta_doc", "field": "beta_date", "value_type": "date"},
        )
    if family == "equality":
        return base_ast(
            operator=operator,
            subject={"object_type": "alpha_doc", "field": "alpha_code", "value_type": "identifier"},
            object={"object_type": "beta_doc", "field": "beta_code", "value_type": "identifier"},
        )
    if family == "membership":
        return base_ast(
            operator=operator,
            subject={"object_type": "alpha_doc", "field": "alpha_code", "value_type": "text"},
            object={"literal": ["alpha", "beta"]},
        )
    if family == "existence":
        return base_ast(
            operator=operator,
            obligation="require",
            execution_hint="hybrid",
            evidence_requirements=[need("need.alpha_field")],
        )
    if family == "completeness":
        return base_ast(
            operator=operator,
            obligation="complete",
            evidence_requirements=[need("need.alpha_field")],
        )
    if family == "aggregate_comparison":
        aggregate = spec.aggregate
        return base_ast(
            operator=operator,
            aggregate=aggregate,
            subject={"object_type": "alpha_doc", "field": "alpha_field", "aggregate": aggregate},
            object={"literal": 3},
        )
    if family == "semantic":
        return base_ast(
            operator=operator,
            obligation="semantic",
            execution_hint="semantic",
        )
    raise AssertionError(f"uncovered family: {family}")  # pragma: no cover


# ============================================================================
# ① 49 算子全覆盖
# ============================================================================


def test_operator_registry_is_fully_mapped() -> None:
    assert len(OPERATORS) == 49
    assert set(comp.PRIMITIVE_BY_OPERATOR) == set(OPERATORS)
    assert len(comp.PRIMITIVE_BY_OPERATOR) == 49
    assert set(comp.PRIMITIVE_BY_OPERATOR.values()) <= set(comp.EXECUTION_PRIMITIVES)


#: 49 算子语料里**真的**会成为节点 ``primitive`` 的原语（实测冻结）。
OBSERVED_NODE_PRIMITIVES: frozenset[str] = frozenset(
    {
        "absent",
        "complete",
        "contains",
        "eq",
        "exists",
        "ge",
        "gt",
        "in",
        "le",
        "lt",
        "ne",
        "not_before",
        "not_later_than",
        "semantic",
        "within_tolerance",
    }
)


def test_primitive_vocabulary_is_split_into_node_and_data_only() -> None:
    """``EXECUTION_PRIMITIVES`` 是**值域**，不是"节点原语集合"（双向钉住，非恒真）。

    - 节点 ``primitive`` 实测集合 == ``PRIMITIVE_BY_OPERATOR.values()`` == 冻结的 15 个
      （任何"映射表写了但从不产"的漂移都会红）；
    - 其余原语只在**数据槽**里出现：``aggregate.name`` / ``quantifier.primitive`` /
      ``obligation.primitive`` ⇒ E5 不得期望在 ``primitive_histogram`` 里见到它们。
    """

    from app.services.rule_execution_compiler import EXECUTION_PRIMITIVES

    observed: set[str] = set()
    aggregates: set[str] = set()
    selectors: set[str] = set()
    obligations: set[str] = set()
    for operator in OPERATORS:
        plan = comp.compile_execution_plan(ast_for_operator(operator))
        assert plan.root is not None
        for node in plan.root.walk():
            observed.add(node.primitive)
            if node.aggregate:
                aggregates.add(node.aggregate)
            if node.selector and node.selector.get("primitive"):
                selectors.add(str(node.selector["primitive"]))
        if plan.quantifier.get("primitive"):
            selectors.add(str(plan.quantifier["primitive"]))
        if plan.obligation.get("primitive"):
            obligations.add(str(plan.obligation["primitive"]))
    # 量词三态需要显式声明（``any`` 必须落在规则组里，见 E2.1）
    all_plan = comp.compile_execution_plan(base_ast(quantifier="all"))
    selectors.add(str(all_plan.quantifier["primitive"]))
    any_plan = comp.compile_execution_plan(
        base_ast(
            quantifier="any",
            group_id="group.alpha.any",
            group_kind="or",
            obligation="require",
            operator="exists",
            evidence_requirements=[need("need.alpha_field")],
        )
    )
    selectors.add(str(any_plan.quantifier["primitive"]))
    # ``prohibit`` 是义务（否定算子表达），同样在数据槽里
    prohibit_plan = comp.compile_execution_plan(base_ast(obligation="prohibit", operator="absent"))
    selectors.add(str(prohibit_plan.quantifier["primitive"]))
    for plan in (all_plan, any_plan, prohibit_plan):
        if plan.obligation.get("primitive"):
            obligations.add(str(plan.obligation["primitive"]))

    assert observed == set(comp.PRIMITIVE_BY_OPERATOR.values())
    assert frozenset(observed) == OBSERVED_NODE_PRIMITIVES
    assert observed <= set(EXECUTION_PRIMITIVES)
    data_only = set(EXECUTION_PRIMITIVES) - observed
    assert data_only == {
        "sum",
        "count",
        "avg",
        "min",
        "max",
        "first",
        "any",
        "all",
        "date_diff",
        "compare",
        "require",
        "prohibit",
    }
    # 数据槽确实接住了它们（不是"词汇表里躺着没人用"）
    assert {"sum", "count", "avg", "min", "max"} <= aggregates
    assert {"first", "any", "all"} <= selectors
    assert {"compare", "require", "prohibit"} <= obligations
    # ``date_diff`` 是日期有序 + 时间单位容差的细化原语（默认语料不触发）
    refined = comp.compile_execution_plan(
        base_ast(operator="not_before", unit="day", tolerance={"type": "absolute", "value": 3})
    )
    assert refined.root is not None and refined.root.primitive == "date_diff"
    # 直方图只数节点原语：聚合原语不会混进来
    histogram = comp.compile_execution_plan(ast_for_operator("sum_le")).primitive_histogram()
    assert "sum" not in histogram and set(histogram) <= observed


@pytest.mark.parametrize("operator", OPERATORS)
def test_every_operator_compiles_to_its_primitive(operator: str) -> None:
    plan = comp.compile_execution_plan(ast_for_operator(operator))
    expected = comp.PRIMITIVE_BY_OPERATOR[operator]
    assert plan.status != "non_executable", [f.reason_code for f in plan.findings]
    assert plan.root is not None
    assert plan.root.primitive == expected
    for node in plan.root.walk():
        assert node.primitive in comp.EXECUTION_PRIMITIVES, node.primitive
        assert node.node_id


def test_date_order_with_time_unit_tolerance_refines_to_date_diff() -> None:
    ast = base_ast(
        operator="not_before",
        subject={"object_type": "alpha_doc", "field": "alpha_date", "value_type": "date"},
        object={"object_type": "beta_doc", "field": "beta_date", "value_type": "date"},
        unit="day",
        tolerance={"type": "absolute", "value": 30},
    )
    plan = comp.compile_execution_plan(ast)
    assert plan.root is not None
    assert plan.root.primitive == "date_diff"
    assert plan.root.cmp == "ge"
    assert plan.root.unit == "day"
    assert plan.tolerance["axis"] == "days"
    assert plan.tolerance["days"] == 30


def test_aggregate_comparison_carries_aggregate_attribute() -> None:
    plan = comp.compile_execution_plan(ast_for_operator("min_le"))
    assert plan.root is not None
    assert plan.root.primitive == "le"
    assert plan.root.aggregate == "min"
    assert plan.root.aggregate_of == "subject"
    assert plan.aggregate["source"] == "operator"


# ============================================================================
# ② 映射表 / 版本 / 别名对账
# ============================================================================


def test_mapping_fingerprint_is_frozen() -> None:
    """映射指纹冻结：改任何映射表都必须同批升 ``COMPILER_VERSION``（Q3 / §6）。"""

    import hashlib

    from app.rule_ir import canonical_json

    assert comp.MAPPING_FINGERPRINT == (
        "f829e9f29371079fdc50e11861ff2f72cfb187da3aa58d8157862945cd7e31e6"
    )
    recomputed = hashlib.sha256(
        canonical_json(comp._mapping_payload()).encode("utf-8")
    ).hexdigest()
    assert recomputed == comp.MAPPING_FINGERPRINT
    assert comp.COMPILER_VERSION in comp._mapping_payload()["compiler_version"]


def test_planner_table_matches_projection_route_table() -> None:
    """``PLANNER_BY_HINT`` 与 ``rule_projection.ROUTE_BY_HINT`` 必须逐项相等（防漂移）。"""

    from app.services.rule_projection import ROUTE_BY_HINT

    assert set(comp.PLANNER_BY_HINT) == set(EXECUTION_HINTS)
    assert comp.PLANNER_BY_HINT == dict(ROUTE_BY_HINT)
    for hint, route in comp.PLANNER_BY_HINT.items():
        assert comp.compile_execution_plan(base_ast(execution_hint=hint)).planner == route


def test_legacy_operator_aliases_match_doc_normalizer_vocabulary() -> None:
    """legacy 别名表是**已登记词汇**的 1:1 适配器（R1 / R8 防漂移对账）。"""

    from app.services.doc_normalizer import _OPERATOR_NORMALIZATION, normalize_operator

    legacy_values = set(_OPERATOR_NORMALIZATION.values())
    aliases = {**comp.LEGACY_OPERATOR_ALIASES, **comp.LEGACY_DATE_OPERATOR_ALIASES}
    assert set(aliases) <= set(OPERATORS)
    assert set(aliases.values()) <= legacy_values, sorted(set(aliases.values()) - legacy_values)
    for canonical, legacy in aliases.items():
        # 别名必须是旧归一化的**不动点**：否则旧链路会把它再改写一次
        assert normalize_operator(legacy) == legacy, (canonical, legacy)
    # 每张表各自单射（1:1 可逆）；两表之间刻意允许同一 canonical 出现两次
    # （``le`` 在数值域是"不大于"、在日期域是"时间不晚于"——值域不同，拼写必须不同）
    for table in (comp.LEGACY_OPERATOR_ALIASES, comp.LEGACY_DATE_OPERATOR_ALIASES):
        assert len(set(table.values())) == len(table)
    assert set(comp.LEGACY_OPERATOR_ALIASES) & set(comp.LEGACY_DATE_OPERATOR_ALIASES) == {"le", "ge"}


def test_legacy_check_roots_match_graph_builder_virtual_nodes() -> None:
    """兼容层的虚拟检查入口名必须与旧写入侧逐字一致（E3.4 的节点比对才可比）。"""

    from app.services import graph_builder_service as gbs

    assert comp.LEGACY_CHECK_ROOTS["exist"] == gbs._EXIST_ROOT
    assert comp.LEGACY_CHECK_ROOTS["stamp"] == gbs._STAMP_ROOT
    assert comp.LEGACY_CHECK_ROOTS["complete"] == gbs._COMPLETENESS_ROOT


# ============================================================================
# ③ 形状：量词 / 组合 / 条款 / 容差 / 语义
# ============================================================================


def test_quantifier_four_states() -> None:
    one = comp.compile_execution_plan(base_ast(quantifier="one"))
    assert one.quantifier["primitive"] == "first"
    assert one.quantifier["at_least_n"] is None

    all_plan = comp.compile_execution_plan(base_ast(quantifier="all"))
    assert all_plan.quantifier["primitive"] == "all"

    any_plan = comp.compile_execution_plan(
        base_ast(
            quantifier="any",
            group_id="group.alpha.any",
            group_kind="or",
            obligation="require",
            operator="exists",
            evidence_requirements=[need("need.alpha_field")],
        )
    )
    assert any_plan.quantifier["primitive"] == "any"
    assert any_plan.group == {"group_id": "group.alpha.any", "kind": "or", "logic": "any"}

    least = comp.compile_execution_plan(
        base_ast(
            quantifier="at_least",
            at_least_n=2,
            group_id="group.alpha.least",
            group_kind="at_least",
            obligation="require",
            operator="exists",
            evidence_requirements=[need("need.alpha_field"), need("need.beta_field")],
        )
    )
    assert least.quantifier["primitive"] == "count"
    assert least.quantifier["at_least_n"] == 2
    assert least.root is not None and least.root.selector["kind"] == "at_least"


def test_group_kind_quantifier_matrix_is_enforced() -> None:
    for kind, allowed in GROUP_KIND_QUANTIFIERS.items():
        for quantifier in ("one", "all", "any", "at_least"):
            ast = base_ast(
                quantifier=quantifier,
                at_least_n=1 if quantifier == "at_least" else None,
                group_id="group.alpha.matrix",
                group_kind=kind,
                obligation="require",
                operator="exists",
                evidence_requirements=[need("need.alpha_field")],
            )
            plan = comp.compile_execution_plan(ast)
            mismatch = [
                item for item in plan.findings if item.reason_code == "e31_quantifier_operator_mismatch"
            ]
            assert bool(mismatch) == (quantifier not in allowed), (kind, quantifier)


def test_conditions_and_exceptions_default_to_empty() -> None:
    plan = comp.compile_execution_plan(base_ast())
    assert plan.conditions == ()
    assert plan.exceptions == ()
    assert plan.execution_order == ("condition", "normalization", "assertion", "exception")
    assert plan.status == "compiled"
    assert plan.adjudication is None


def test_unstructured_clauses_downgrade_without_blocking() -> None:
    plan = comp.compile_execution_plan(
        base_ast(condition=[{"text": "if alpha holds"}], exceptions=[{"text": "unless beta"}])
    )
    assert plan.status == "downgraded_semantic"
    reasons = {item.reason_code for item in plan.findings}
    assert reasons == {"e31_condition_unstructured", "e31_exception_unevaluable"}
    assert all(item.blocking is False for item in plan.findings)
    assert plan.root is not None  # 断言核心仍在（降级 ≠ 不可执行）
    assert plan.deterministic_core is not None
    assert plan.adjudication["unstructured_clauses"]


def test_structured_clause_stays_compiled() -> None:
    plan = comp.compile_execution_plan(
        base_ast(condition=[{"field": "alpha_flag", "operator": "等于", "value": "yes"}])
    )
    assert plan.status == "compiled"
    assert plan.conditions[0]["evaluable"] is True


def test_tolerance_normalization_four_axes() -> None:
    relative = comp.compile_execution_plan(
        base_ast(operator="within_tolerance", currency="CNY", tolerance={"type": "relative", "value": 0.05})
    ).tolerance
    assert relative["axis"] == "percent" and relative["percent"] == 5

    days = comp.compile_execution_plan(
        base_ast(
            operator="not_before",
            subject={"object_type": "alpha_doc", "field": "alpha_date", "value_type": "date"},
            object={"object_type": "beta_doc", "field": "beta_date", "value_type": "date"},
            unit="week",
            tolerance={"type": "absolute", "value": 2},
        )
    ).tolerance
    assert days["axis"] == "days" and days["days"] == 14 and days["unit"] == "week"

    valued = comp.compile_execution_plan(
        base_ast(
            subject={"object_type": "alpha_doc", "field": "alpha_weight", "unit": "kg"},
            object={"literal": 10, "unit": "kg"},
            tolerance={"type": "absolute", "value": 0.5},
            unit="kg",
        )
    ).tolerance
    assert valued["axis"] == "value+unit" and valued["value"] == 0.5 and valued["unit"] == "kg"

    plain = comp.compile_execution_plan(
        base_ast(tolerance={"type": "absolute", "value": 1})
    ).tolerance
    assert plain["axis"] == "value" and plain["value"] == 1

    ignored = comp.compile_execution_plan(
        base_ast(operator="eq", tolerance={"type": "absolute", "value": 1})
    )
    assert ignored.tolerance["ignored"] is True
    assert ignored.tolerance["axis"] == "ignored"
    assert ignored.tolerance["ref"] is None
    # 被忽略的容差**不新增 Finding**（E2.1 已报 e21_warn_tolerance_ignored）
    assert ignored.findings == ()


def test_calendar_time_unit_has_no_implicit_day_count() -> None:
    plan = comp.compile_execution_plan(
        base_ast(
            operator="not_before",
            subject={"object_type": "alpha_doc", "field": "alpha_date", "value_type": "date"},
            object={"object_type": "beta_doc", "field": "beta_date", "value_type": "date"},
            unit="month",
            tolerance={"type": "absolute", "value": 1},
        )
    )
    assert plan.tolerance["axis"] == "days"
    assert plan.tolerance["days"] is None  # 月 → 天没有无歧义换算，不做隐式近似


def test_currency_and_unit_normalization_are_declarations_only() -> None:
    plan = comp.compile_execution_plan(
        base_ast(
            operator="within_tolerance",
            currency="CNY",
            tolerance={"type": "relative", "value": 0.01},
        )
    )
    kinds = {item["kind"] for item in plan.normalization}
    assert kinds == {"currency", "currency_equality"}
    assert all(item["mode"] == "declare" for item in plan.normalization)
    assert plan.root is not None and plan.root.value_type == "money"


def test_semantic_and_hybrid_are_explicit_plans() -> None:
    semantic = comp.compile_execution_plan(ast_for_operator("semantic"))
    assert semantic.status == "downgraded_semantic"
    assert semantic.planner == comp.PLANNER_SEMANTIC
    assert semantic.root is not None and semantic.root.primitive == "semantic"
    assert semantic.deterministic_core is None
    assert semantic.adjudication["mode"] == "llm_judgement"
    assert semantic.adjudication["authoritative"] is False
    assert semantic.legacy["legacy_edges"] == []

    hybrid = comp.compile_execution_plan(
        base_ast(
            obligation="require",
            operator="exists",
            execution_hint="hybrid",
            evidence_requirements=[need("need.alpha_field")],
        )
    )
    assert hybrid.status == "downgraded_semantic"
    assert hybrid.planner == comp.PLANNER_HYBRID
    assert hybrid.deterministic_core is not None
    assert hybrid.adjudication["mode"] == "llm_assisted"
    assert hybrid.adjudication["core_authoritative"] is True


def test_deterministic_route_with_semantic_root_is_downgraded() -> None:
    plan = comp.compile_execution_plan(
        base_ast(obligation="semantic", operator="semantic", execution_hint="deterministic")
    )
    reasons = {item.reason_code for item in plan.findings}
    assert reasons == {"e31_route_downgraded"}
    assert plan.declared_route == comp.PLANNER_DETERMINISTIC
    assert plan.planner == comp.PLANNER_SEMANTIC
    assert all(item.blocking is False for item in plan.findings)


def test_evidence_plan_unresolved_is_non_blocking() -> None:
    plan = comp.compile_execution_plan(
        base_ast(
            obligation="require",
            operator="exists",
            evidence_requirements=[{"need_id": "need.alpha.unmapped"}],
        )
    )
    assert plan.status == "compiled"
    reasons = {item.reason_code for item in plan.findings}
    assert reasons == {"e31_evidence_plan_unresolved"}
    assert plan.findings[0].finding_type == "evidence_plan_unresolved"


# ============================================================================
# ③′ non_executable 原因码（全部阻塞码参数化）
# ============================================================================


def blocking_case(reason: str) -> object:
    if reason == "e31_ast_not_mapping":
        return "not-a-mapping"
    if reason == "e31_obligation_unmappable":
        return base_ast(obligation="unknown_obligation")
    if reason == "e31_operator_unmappable":
        return base_ast(operator="unknown_operator")
    if reason == "e31_operator_not_allowed_for_obligation":
        return base_ast(obligation="prohibit", operator="gt")
    if reason == "e31_execution_hint_invalid":
        return base_ast(execution_hint="sometimes")
    if reason == "e31_at_least_n_invalid":
        return base_ast(
            quantifier="at_least",
            at_least_n=0,
            group_id="group.alpha.least",
            group_kind="at_least",
            obligation="require",
            operator="exists",
            evidence_requirements=[need("need.alpha_field")],
        )
    if reason == "e31_quantifier_operator_mismatch":
        return base_ast(
            quantifier="any",
            group_id="group.alpha.and",
            group_kind="and",
            obligation="require",
            operator="exists",
            evidence_requirements=[need("need.alpha_field")],
        )
    if reason == "e31_group_link_incomplete":
        return base_ast(
            quantifier="any",
            obligation="require",
            operator="exists",
            evidence_requirements=[need("need.alpha_field")],
        )
    if reason == "e31_object_side_missing":
        return base_ast(object={})
    if reason == "e31_subject_ref_missing":
        return base_ast(subject={})
    if reason == "e31_evidence_requirements_missing":
        return base_ast(obligation="require", operator="exists", evidence_requirements=[])
    if reason == "e31_legacy_uncompiled":
        return base_ast(legacy_uncompiled=True)
    raise AssertionError(f"uncovered blocking reason: {reason}")  # pragma: no cover


@pytest.mark.parametrize("reason", sorted(comp.BLOCKING_FINDING_TYPES))
def test_blocking_reasons_make_plan_non_executable(reason: str) -> None:
    plan = comp.compile_execution_plan(blocking_case(reason))
    assert plan.status == "non_executable"
    assert plan.root is None
    codes = [item.reason_code for item in plan.findings]
    assert reason in codes, codes
    blocking = [item for item in plan.findings if item.blocking]
    assert blocking and all(item.severity == "error" for item in blocking)
    assert plan.legacy["legacy_expressible"] is False
    assert plan.legacy["legacy_edges"] == []


def test_non_executable_iff_no_root_over_hostile_corpus() -> None:
    """Q4 的双条件：``status == non_executable`` ⟺ 计划里没有 ``root``。"""

    hostile = [
        None,
        0,
        3.5,
        "alpha",
        [],
        (),
        {},
        {"obligation": "compare"},
        {"obligation": "compare", "operator": "le", "subject": "alpha", "object": object()},
        {"obligation": "compare", "operator": "le", "subject": {"field": "a"}, "object": {"field": "b"}},
        base_ast(tolerance={"type": "absolute", "value": float("nan")}),
        base_ast(object={"literal": float("inf")}),
        base_ast(object={"literal": Decimal("1.5")}),
        base_ast(evidence_requirements="alpha"),
        base_ast(condition={"text": "alpha"}),
        base_ast(exceptions=[1, 2, 3]),
        base_ast(source_refs=[{"source_key": "alpha", "text_sha256": "0" * 64}]),
        base_ast(quantifier=object()),
        base_ast(at_least_n=True),
        {"obligation": "compare", "operator": "le", "subject": {"literal": {1, 2}}},
    ]
    for index, item in enumerate(hostile):
        plan = comp.compile_execution_plan(item)
        assert (plan.status == "non_executable") == (plan.root is None), index
        if plan.status == "non_executable":
            assert plan.blocking_findings, index
        # 敌意输入不得产出非 JSON 原生值
        json.dumps(plan.as_dict(), ensure_ascii=False)


def test_deeply_nested_hostile_input_does_not_raise() -> None:
    payload: object = {"object_type": "alpha_doc", "field": "alpha_field"}
    for _ in range(200):
        payload = {"literal": [payload]}
    plan = comp.compile_execution_plan(base_ast(object=payload))
    json.dumps(plan.as_dict())


# ============================================================================
# ③″ Finding 词表
# ============================================================================


def test_finding_vocabulary_is_closed_and_typed() -> None:
    from app.models.rule_lifecycle import FINDING_TYPES

    assert len(FINDING_TYPES) == 15
    assert len(REASONS) == 17
    assert set(REASONS) == set(comp.NON_BLOCKING_FINDINGS) | set(comp.BLOCKING_FINDING_TYPES)
    for reason in REASONS:
        finding = comp._finding(reason, "alpha")
        assert finding.finding_type in FINDING_TYPES, reason
        assert finding.blocking == (reason not in comp.NON_BLOCKING_FINDINGS)
        assert finding.severity in ("error", "warning", "info")
        assert finding.recommended_action == "recompile"
        assert finding.cluster_key == "plan.semantic"
        assert finding.as_dict()["type"] == finding.finding_type


def test_unknown_reason_code_falls_back_to_blocking_executability_violation() -> None:
    finding = comp._finding("e31_brand_new_code", "alpha")
    assert finding.finding_type == comp.FINDING_TYPE_DEFAULT == "executability_violation"
    assert finding.blocking is True
    assert finding.severity == "error"


# ============================================================================
# ④ 可重放三层（Q7）
# ============================================================================


def test_same_input_twice_same_hash() -> None:
    ast = base_ast(condition=[{"text": "alpha"}], tolerance={"type": "absolute", "value": 1})
    first = comp.compile_execution_plan(copy.deepcopy(ast))
    second = comp.compile_execution_plan(copy.deepcopy(ast))
    assert first.plan_hash == second.plan_hash
    assert first.as_dict() == second.as_dict()
    assert first.as_row()["plan_hash"] == first.plan_hash


def test_dict_insertion_order_does_not_change_hash() -> None:
    ast = base_ast()
    shuffled = {key: ast[key] for key in reversed(list(ast))}
    shuffled["subject"] = {key: ast["subject"][key] for key in reversed(list(ast["subject"]))}
    assert comp.compile_execution_plan(ast).plan_hash == comp.compile_execution_plan(shuffled).plan_hash
    # canonical_json 对键排序：连嵌套的 stage/legacy 也不受影响
    left = comp.compile_execution_plan(ast)
    right = comp.compile_execution_plan(shuffled)
    assert left.legacy == right.legacy


def test_hash_seed_does_not_change_hash() -> None:
    """``PYTHONHASHSEED=0/1`` 两个子进程逐条同哈希（跨进程可重放）。"""

    script = (
        "import json,sys\n"
        f"sys.path.insert(0,{str(RULE_IR_DIR)!r});sys.path.insert(0,{str(GOLDEN_DIR)!r})\n"
        f"sys.path.insert(0,{str(BACKEND_DIR)!r})\n"
        "import rule_ir_world as irw\n"
        "from app.services.rule_execution_compiler import compile_execution_plan, plan_set_hash\n"
        "asts=irw.golden_atomic_asts()\n"
        "print(json.dumps([compile_execution_plan(a).plan_hash for a in asts]))\n"
        "print(plan_set_hash([compile_execution_plan(a) for a in asts]))\n"
    )
    outputs = []
    for seed in ("0", "1"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        proc = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(BACKEND_DIR),
        )  # noqa: E501
        assert proc.returncode == 0, proc.stderr
        outputs.append(proc.stdout)
    assert outputs[0] == outputs[1] and outputs[0].strip()


def test_plan_carries_no_runtime_identity() -> None:
    """计划的**哈希字段**内不得出现 uuid / 时间戳 / run_id / candidate_id（Q7）。"""

    forbidden_keys = ("run_id", "candidate_id", "uuid", "created_at", "updated_at", "timestamp")
    for atomic in irw.golden_atomic_asts():
        plan = comp.compile_execution_plan(atomic)
        payload = plan.hashed_payload()

        def walk(value: object) -> None:
            if isinstance(value, dict):
                for key, item in value.items():
                    assert not any(token in str(key).lower() for token in forbidden_keys), key
                    walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)
            elif isinstance(value, str):
                try:
                    uuid.UUID(value)
                except (ValueError, AttributeError, TypeError):
                    return
                raise AssertionError(f"plan carries a uuid: {value}")

        walk(payload)
        # node_id 一律位置路径（n1 / n1.2）
        if plan.root is not None:
            for node in plan.root.walk():
                assert node.node_id == "n1" or node.node_id.startswith("n1.")


def test_plan_field_sets_are_closed_whitelists() -> None:
    """计划与节点的字段集合是**闭集**（§4 的字段表；多写键即违规）。"""

    plan = comp.compile_execution_plan(
        base_ast(condition=[{"text": "alpha"}], tolerance={"type": "absolute", "value": 1})
    )
    payload = plan.as_dict()
    assert set(payload) == set(comp.PLAN_FIELDS)
    assert set(comp.PLAN_HASHED_FIELDS) & set(comp.PLAN_UNHASHED_FIELDS) == set()
    assert set(plan.hashed_payload()) == set(comp.PLAN_HASHED_FIELDS)
    assert plan.root is not None
    for node in plan.root.walk():
        assert set(node.as_dict()) == set(comp.PLAN_NODE_FIELDS)
        assert set(node.as_dict()["args"]) <= set(comp.PLAN_NODE_ARG_KEYS)
    assert set(comp.PLAN_FIELDS) == set(payload) == set(plan.as_row()["plan"])
    assert "plan_hash" not in payload and "plan_hash" in plan.as_row()


def test_plan_census_and_set_hash_are_order_insensitive() -> None:
    plans = [comp.compile_execution_plan(a) for a in irw.golden_atomic_asts()]
    shuffled = list(reversed(plans))
    assert comp.plan_census(plans) == comp.plan_census(shuffled)
    assert comp.plan_set_hash(plans) == comp.plan_set_hash(shuffled)
    census = comp.plan_census(plans)
    assert census["plan_total"] == 20
    assert sum(census["status_counts"].values()) == 20
    assert census["plan_hashes"] == sorted(census["plan_hashes"])
    # 内容寻址：黄金集里 terms_30_a 与 terms_30_b 逐字段相同 ⇒ 同哈希（19 个去重哈希）
    assert len(set(census["plan_hashes"])) == 19


# ============================================================================
# ⑤ 黄金集（E0.2 的 20 条 atomic rule）
# ============================================================================


def test_golden_set_is_compilable_and_route_preserving() -> None:
    from app.services.rule_projection import ROUTE_BY_HINT

    asts = irw.golden_atomic_asts()
    assert len(asts) == 20
    for atomic in asts:
        plan = comp.compile_execution_plan(atomic)
        assert plan.status != "non_executable", (atomic["atomic_id"], [f.reason_code for f in plan.findings])
        assert plan.planner == ROUTE_BY_HINT[atomic["execution_hint"]], atomic["atomic_id"]
        assert plan.root is not None
        for node in plan.root.walk():
            assert node.primitive in comp.EXECUTION_PRIMITIVES, node.primitive


def test_golden_asts_are_valid_inputs() -> None:
    """编译器测试语料必须本身就是合法 AST（否则用例测的是敌意输入）。"""

    for atomic in irw.golden_atomic_asts():
        report = validate_ast(atomic, mode="compiler")
        errors = [issue for issue in report.issues if issue.severity == "error"]
        assert errors == [], (atomic.get("atomic_id"), [issue.rule_id for issue in errors])


# ============================================================================
# ⑥ 守卫（有牙齿：接收路径 + /tmp 副本注入）
# ============================================================================

#: 编译器**不得**读取的 AST 字段（不参与哈希 / legacy 专有形状）。
FORBIDDEN_AST_REFERENCES = ("legacy_structure", "legacy_scope", "legacy_tolerance", "metadata")

#: 纯库 import 白名单（Q7：无 DB / LLM / uuid / datetime / random / os / re）。
PURE_IMPORT_ALLOWLIST = (
    "__future__",
    "hashlib",
    "collections",
    "collections.abc",
    "dataclasses",
    "typing",
    "decimal",
    "app.rule_ir",
)

#: 纯库里禁止出现的名字（import 与用法都算）。
PURE_FORBIDDEN_NAMES = ("uuid", "datetime", "random", "os", "sys", "re", "json", "time")

#: 允许出现的 CJK 字符串常量（**唯一例外**：已登记的 legacy 词汇适配表）。
LEGACY_VOCABULARY_TABLES = (
    "LEGACY_OPERATOR_ALIASES",
    "LEGACY_DATE_OPERATOR_ALIASES",
    "LEGACY_CHECK_ROOTS",
)


def _cjk(text: str) -> bool:
    return any("\u4e00" <= char <= "\u9fff" for char in text)


def compiler_purity_violations(
    path: Path, *, allowed_cjk: frozenset[str], business_identifiers: frozenset[str]
) -> list[str]:
    """扫描源码路径，返回违规清单（空 = 通过）；**接受路径**故可用副本证明有牙齿。"""

    source = Path(path).read_text(encoding="utf-8")
    tree = py_ast.parse(source)
    violations: list[str] = []
    for node in py_ast.walk(tree):
        if isinstance(node, py_ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if not any(
                    alias.name == allowed or alias.name.startswith(f"{allowed}.")
                    for allowed in PURE_IMPORT_ALLOWLIST
                ):
                    violations.append(f"import {alias.name}")
                if root in PURE_FORBIDDEN_NAMES:
                    violations.append(f"forbidden import {alias.name}")
        elif isinstance(node, py_ast.ImportFrom):
            module = node.module or ""
            if node.level and module not in ("rule_ir",):
                violations.append(f"relative import level={node.level} {module}")
            if module and not node.level:
                if not any(
                    module == allowed or module.startswith(f"{allowed}.")
                    for allowed in PURE_IMPORT_ALLOWLIST
                ):
                    violations.append(f"from {module} import ...")
            root = module.split(".")[0] if module else ""
            if root in PURE_FORBIDDEN_NAMES:
                violations.append(f"forbidden from {module} import ...")
        elif isinstance(node, py_ast.Name) and node.id in PURE_FORBIDDEN_NAMES:
            violations.append(f"name {node.id}")
    # docstring 之外的字符串常量：CJK 只允许来自已登记词汇表
    docstrings: set[int] = set()
    for node in py_ast.walk(tree):
        if isinstance(node, (py_ast.Module, py_ast.ClassDef, py_ast.FunctionDef, py_ast.AsyncFunctionDef)):
            body = getattr(node, "body", None) or []
            if body and isinstance(body[0], py_ast.Expr) and isinstance(body[0].value, py_ast.Constant):
                docstrings.add(id(body[0].value))
    for node in py_ast.walk(tree):
        if isinstance(node, py_ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            if _cjk(node.value) and node.value not in allowed_cjk:
                violations.append(f"cjk literal {node.value!r}")
    # 业务字面量：按**完整 token** 判定（名字 / 字符串常量 / 字典键），不做子串匹配——
    # 否则已登记 legacy 词汇（如 ``amount_percent``）会被误判成业务字段名 ``amount``。
    tokens: set[str] = set()
    for node in py_ast.walk(tree):
        if isinstance(node, py_ast.Name):
            tokens.add(node.id)
        elif isinstance(node, py_ast.Attribute):
            tokens.add(node.attr)
        elif isinstance(node, py_ast.Constant) and isinstance(node.value, str):
            tokens.add(node.value)
        elif isinstance(node, py_ast.keyword) and node.arg:
            tokens.add(node.arg)
    for identifier in sorted(business_identifiers):
        if identifier and identifier in tokens:
            violations.append(f"business identifier {identifier}")
    # 只读 HASHED 字段：判据是"字段名被当成键用"（字符串常量），docstring 提及不算
    for forbidden in FORBIDDEN_AST_REFERENCES:
        if forbidden in tokens:
            violations.append(f"forbidden ast reference {forbidden}")
    return sorted(set(violations))


def _allowed_cjk() -> frozenset[str]:
    tables = (
        comp.LEGACY_OPERATOR_ALIASES,
        comp.LEGACY_DATE_OPERATOR_ALIASES,
        comp.LEGACY_CHECK_ROOTS,
    )
    values: set[str] = set()
    for table in tables:
        values.update(str(value) for value in table.values())
    return frozenset(values)


def test_compiler_module_is_pure_and_domain_neutral() -> None:
    violations = compiler_purity_violations(
        COMPILER_PATH,
        allowed_cjk=_allowed_cjk(),
        business_identifiers=frozenset(irw.golden_business_identifiers()),
    )
    assert violations == [], violations


def inject_after_future_import(source: str, statement: str) -> str:
    """在 ``__future__`` 导入之后插入一行语句（保住 module docstring 的位置）。

    直接把语句拼在文件开头会让 module docstring 不再是"第一条语句"，从而被守卫的
    CJK 字面量检查误判——那样"注入 CJK 后报违规"的证明就不成立（噪音掩盖真信号）。
    """

    tree = py_ast.parse(source)
    insert_after = 0
    for node in tree.body:
        if isinstance(node, py_ast.ImportFrom) and node.module == "__future__":
            insert_after = max(insert_after, node.end_lineno or 0)
    if not insert_after:  # pragma: no cover - 生产文件必有 __future__ 导入
        first = tree.body[0]
        insert_after = getattr(first, "end_lineno", 1)
    lines = source.splitlines(keepends=True)
    return "".join(lines[:insert_after]) + statement + "\n" + "".join(lines[insert_after:])


def test_purity_guard_has_teeth_on_injected_violations(tmp_path: Path) -> None:
    """守卫有牙齿：注入 ``import re`` / CJK 业务字面量 / 读 metadata ⇒ 必须报违规。"""

    source = COMPILER_PATH.read_text(encoding="utf-8")
    baseline = compiler_purity_violations(
        COMPILER_PATH,
        allowed_cjk=_allowed_cjk(),
        business_identifiers=frozenset(irw.golden_business_identifiers()),
    )
    assert baseline == []

    injected_re = tmp_path / "compiler_re.py"
    injected_re.write_text(inject_after_future_import(source, "import re"), encoding="utf-8")
    hits = compiler_purity_violations(
        injected_re, allowed_cjk=_allowed_cjk(), business_identifiers=frozenset()
    )
    assert hits == ["forbidden import re", "import re"], hits

    injected_cjk = tmp_path / "compiler_cjk.py"
    injected_cjk.write_text(
        inject_after_future_import(source, '_INVOICE_FIELD = "\u53d1\u7968\u91d1\u989d"'),
        encoding="utf-8",
    )
    hits = compiler_purity_violations(
        injected_cjk, allowed_cjk=_allowed_cjk(), business_identifiers=frozenset()
    )
    assert hits == ["cjk literal '\u53d1\u7968\u91d1\u989d'"], hits

    injected_meta = tmp_path / "compiler_meta.py"
    injected_meta.write_text(
        inject_after_future_import(source, '_X = ast.get("metadata")'), encoding="utf-8"
    )
    hits = compiler_purity_violations(
        injected_meta, allowed_cjk=_allowed_cjk(), business_identifiers=frozenset()
    )
    assert hits == ["forbidden ast reference metadata"], hits

    injected_relative = tmp_path / "compiler_relative.py"
    injected_relative.write_text(
        inject_after_future_import(source, "from ..models import Rule"), encoding="utf-8"
    )
    hits = compiler_purity_violations(
        injected_relative, allowed_cjk=_allowed_cjk(), business_identifiers=frozenset()
    )
    assert hits == ["relative import level=2 models"], hits

    hits = compiler_purity_violations(
        COMPILER_PATH,
        allowed_cjk=_allowed_cjk(),
        business_identifiers=frozenset({"gamma_business_field"}),
    )
    assert hits == []  # 未命中的业务标识符不得误报


def test_compiler_module_never_reads_unhashed_ast_fields() -> None:
    """计划只依赖 HASHED 字段（唯一例外 ``source_refs``）：源码级硬约束。

    判据是"字段名是否被当成键/取值串用"（字符串常量完整相等），不是子串——docstring 里
    写"绝不读 metadata"不算读取，已登记 legacy 词汇 ``legacy_tolerance_param_keys``
    也不是读 ``legacy_tolerance``。
    """

    violations = compiler_purity_violations(
        COMPILER_PATH,
        allowed_cjk=_allowed_cjk(),
        business_identifiers=frozenset(),
    )
    assert [item for item in violations if "forbidden ast reference" in item] == []
    source = COMPILER_PATH.read_text(encoding="utf-8")
    assert 'ast.get("source_refs")' in source
    # 反向自证：把四个字段名之一真的写进取值串 ⇒ 守卫必须报
    injected = COMPILER_PATH.parent / "_tmp_forbidden_probe.py"
    try:
        injected.write_text(
            inject_after_future_import(source, '_X = ast.get("legacy_scope")'), encoding="utf-8"
        )
        dirty = compiler_purity_violations(
            injected, allowed_cjk=_allowed_cjk(), business_identifiers=frozenset()
        )
        assert any("legacy_scope" in item for item in dirty), dirty
    finally:
        injected.unlink(missing_ok=True)


def test_plan_ignores_unhashed_ast_identity() -> None:
    """同一内容换 atomic_id / run_id / candidate_no / metadata ⇒ 计划哈希不变。"""

    ast = base_ast()
    plan = comp.compile_execution_plan(ast)
    noisy = {
        **ast,
        "atomic_id": "atomic.other",
        "source_refs": [{"run_id": str(uuid.uuid4()), "source_key": "alpha"}],
        "candidate_no": 9,
        "run_id": str(uuid.uuid4()),
        "metadata": {"execution_route": "planner.other.v1", "confidence": {"value": 0.1}},
    }
    other = comp.compile_execution_plan(noisy)
    assert other.plan_hash == plan.plan_hash
    assert other.hashed_payload() == plan.hashed_payload()
    # compiler 契约：source_key 是 legacy 专有词，永不进计划
    assert all("source_key" not in ref for ref in other.source_refs)
    assert all("source_key" not in ref for ref in other.as_dict()["source_refs"])


# ============================================================================
# ⑦ 兼容边回归：喂**真** ``_dispatch_compare``（§0-F 的真实缺口）
# ============================================================================


def legacy_edge_payloads() -> list[tuple[str, dict]]:
    out: list[tuple[str, dict]] = []
    for atomic in irw.golden_atomic_asts():
        plan = comp.compile_execution_plan(atomic)
        for edge in plan.legacy["legacy_edges"]:
            out.append((str(atomic["atomic_id"]), edge))
    return out


def compare_edge_payloads() -> list[tuple[str, dict]]:
    return [
        (rule_id, edge)
        for rule_id, edge in legacy_edge_payloads()
        if edge["type"] == comp.LEGACY_REL_COMPARE
    ]


def test_legacy_edges_are_dispatchable_by_real_compare_engine() -> None:
    """每条兼容边喂真 ``_dispatch_compare``：绝不出现 ``unsupported_operator``。"""

    from app.services.graph_review_service import _dispatch_compare, _props_dict

    payloads = compare_edge_payloads()
    assert payloads, "黄金集必须至少产出一条 COMPARE_TO 兼容边"
    checked = 0
    for rule_id, edge in payloads:
        assert edge["type"] == comp.LEGACY_REL_COMPARE
        operator = edge["attributes"]["operator"]
        assert operator, rule_id
        src_doc, src_field, src_agg = _split_legacy_node(edge["source"])
        tgt_doc, tgt_field, tgt_agg = _split_legacy_node(edge["target"])
        assert src_doc and src_field and tgt_doc and tgt_field, edge["source"]
        tolerance_params = edge["attributes"].get("tolerance_params")
        if tolerance_params is not None:
            # 投影后的属性是 JSON 字符串：真消费者按 _props_dict 反序列化
            tolerance_params = _props_dict(json.dumps(tolerance_params))
        result, _issue, detail = _dispatch_compare(
            operator=operator,
            src_doc_type=src_doc,
            src_field=src_field,
            tgt_doc_type=tgt_doc,
            tgt_field=tgt_field,
            docs=[],
            tolerance=float(edge["attributes"].get("tolerance") or 0),
            tolerance_params=tolerance_params,
            aggregate=edge["attributes"].get("aggregate") or src_agg or tgt_agg,
        )
        assert detail.get("reason") != "unsupported_operator", (rule_id, operator)
        assert result in ("pass", "fail", "unverifiable")
        checked += 1
    assert checked == len(payloads) >= 2


def _split_legacy_node(node_name: str) -> tuple[str, str, str | None]:
    """``文件类型.字段名[|SUM]`` → ``(doc_type, field, aggregate)``。"""

    from app.services.graph_review_service import _parse_field_node

    return _parse_field_node(node_name)


def test_legacy_operator_vocabulary_is_within_dispatch_branches() -> None:
    """兼容边的算子必须落在真 ``_dispatch_compare`` 的 9 个分支里（不是 13 个词都行）。"""

    import inspect

    from app.services import graph_review_service as grs

    source = inspect.getsource(grs._dispatch_compare)
    for edge_operator in {
        str(edge["attributes"]["operator"]) for _rule, edge in compare_edge_payloads()
    }:
        assert f'op == "{edge_operator}"' in source, edge_operator


def test_semantic_and_unexpressible_plans_produce_no_legacy_edges() -> None:
    asts = {atomic["atomic_id"]: atomic for atomic in irw.golden_atomic_asts()}
    semantic = comp.compile_execution_plan(asts["atomic.edge.ambiguous"])
    assert semantic.legacy["legacy_edges"] == []
    assert semantic.legacy["legacy_expressible"] is False

    at_least = comp.compile_execution_plan(asts["atomic.edge.at_least_n"])
    assert at_least.legacy["legacy_expressible"] is False
    assert any(
        item["reason"] in ("at_least_quantifier_not_expressible", "multi_witness_all_not_expressible")
        for item in at_least.legacy["skipped"]
    )

    multi_all = comp.compile_execution_plan(asts["atomic.edge.and_group"])
    assert multi_all.legacy["legacy_expressible"] is False
    assert any(item["reason"] == "multi_witness_all_not_expressible" for item in multi_all.legacy["skipped"])


def test_signature_value_domain_maps_to_must_stamp() -> None:
    """值域判定替代 check_category：``object.value_type == "signature"`` ⇒ MUST_STAMP。"""

    ast = base_ast(
        obligation="require",
        operator="exists",
        object={"object_type": "alpha_doc", "field": "alpha_seal", "value_type": "signature"},
        evidence_requirements=[need("need.alpha_seal", field="alpha_seal")],
    )
    plan = comp.compile_execution_plan(ast)
    edges = plan.legacy["legacy_edges"]
    assert [edge["type"] for edge in edges] == [comp.LEGACY_REL_STAMP]
    assert edges[0]["source"] == "alpha_doc"
    assert edges[0]["target"] == comp.LEGACY_CHECK_ROOTS["stamp"]
    # check_category 是有意缺省的（不是事实源）
    assert "check_category" not in edges[0]["attributes"]


def test_requirements_map_to_must_exist_edges() -> None:
    ast = base_ast(
        obligation="require",
        operator="exists",
        evidence_requirements=[
            need("need.alpha_field"),
            need("need.beta_field", object_type="beta_doc", field="beta_field"),
        ],
    )
    plan = comp.compile_execution_plan(ast)
    edges = plan.legacy["legacy_edges"]
    assert [edge["type"] for edge in edges] == [comp.LEGACY_REL_EXIST, comp.LEGACY_REL_EXIST]
    assert edges[0]["source"] == comp.LEGACY_CHECK_ROOTS["exist"]
    assert edges[1]["target"] == "beta_doc.beta_field"


def test_completeness_maps_to_required_edges() -> None:
    ast = base_ast(
        obligation="complete",
        operator="complete",
        subject={"object_type": "alpha_doc"},
        object={"literal": ["alpha", "beta"]},
        evidence_requirements=[need("need.alpha_field")],
    )
    plan = comp.compile_execution_plan(ast)
    edges = plan.legacy["legacy_edges"]
    assert [edge["type"] for edge in edges] == [comp.LEGACY_REL_REQUIRED]
    assert edges[0]["target"] == "alpha_doc"


def test_literal_operand_is_not_legacy_expressible() -> None:
    ast = base_ast(object={"literal": 400, "unit": "kg"})
    plan = comp.compile_execution_plan(ast)
    assert plan.legacy["legacy_expressible"] is False
    assert any(item["reason"] == "field_pair_not_expressible" for item in plan.legacy["skipped"])


def test_expressibility_flag_always_matches_edge_presence() -> None:
    """``legacy_expressible`` 与 ``legacy_edges`` 的存在性必须机械一致。"""

    for atomic in irw.golden_atomic_asts():
        legacy = comp.compile_execution_plan(atomic).legacy
        assert legacy["legacy_expressible"] == bool(legacy["legacy_edges"])


def test_requirement_and_completeness_edges_are_consumable_by_real_checkers() -> None:
    """MUST_EXIST / REQUIRED / MUST_STAMP 边喂**真**检查函数：结构可消费、不抛、不静默跳过。"""

    from app.services.graph_review_service import (
        _check_exist_requirements,
        _check_required_docs,
        _check_stamp_requirements,
    )

    payloads = [
        (rule_id, edge)
        for rule_id, edge in legacy_edge_payloads()
        if edge["type"] != comp.LEGACY_REL_COMPARE
    ]
    assert payloads, "黄金集必须至少产出一条存在性/齐套兼容边"
    for rule_id, edge in payloads:
        record = {
            "source": edge["source"],
            "target": edge["target"],
            "rel_props": edge["attributes"],
        }
        if edge["type"] == comp.LEGACY_REL_EXIST:
            results = _check_exist_requirements([record], [])
        elif edge["type"] == comp.LEGACY_REL_REQUIRED:
            results = _check_required_docs([record], [])
        else:
            results = _check_stamp_requirements([record], [])
        # 没有文档时：齐套/印章必须给出 fail（缺件），存在性给"跳过"（缺单据不重复报）
        assert all(item.result in ("pass", "fail", "unverifiable") for item in results), rule_id
        if edge["type"] == comp.LEGACY_REL_REQUIRED:
            assert [item.result for item in results] == ["fail"], rule_id
        if edge["type"] == comp.LEGACY_REL_EXIST:
            assert results == [], rule_id  # 缺单据由齐套性负责（真实消费口径）


def test_legacy_edges_carry_rule_id_placeholder_only() -> None:
    """编译器不注入运行时身份（rule_id 占位为 None，由投影器填）。"""

    for _rule, edge in legacy_edge_payloads():
        assert edge["attributes"]["rule_id"] is None
        assert edge["source_node"]["attributes"]["rule_id"] is None


def test_offset_plans_are_deterministic_across_batches() -> None:
    """同一条 AST 先后编译（模拟 run 侧与 publish 侧各编译一次）⇒ 同哈希同 census。"""

    ast = base_ast(condition=[{"text": "alpha"}], tolerance={"type": "absolute", "value": 1})
    run_side = comp.compile_execution_plan(copy.deepcopy(ast))
    publish_side = comp.compile_execution_plan(copy.deepcopy(ast))
    assert run_side.plan_hash == publish_side.plan_hash
    assert comp.plan_census([run_side]) == comp.plan_census([publish_side])


# ============================================================================
# ⑧ 消费侧字面/常量对账（E3.1 审查修复：docstring 曾声称"都有对账测试"）
# ============================================================================


def test_legacy_tolerance_param_keys_are_read_literally_by_the_consumer() -> None:
    """``LEGACY_TOLERANCE_PARAM_KEYS`` 的值必须被真消费者**按字面**读（改词即静默失效）。

    - ``time_days``：``_dispatch_compare`` 顶部算日期间隔容差（批次 13 修复的活路径）；
    - ``amount_percent``：``_cmp_total_eq`` 的百分比口径。
    """

    import inspect

    from app.services import graph_review_service as grs

    source = " ".join(inspect.getsource(grs).split())
    assert 'tolerance_params.get("time_days")' in source
    assert 'params.get("amount_percent")' in source
    for key in comp.LEGACY_TOLERANCE_PARAM_KEYS.values():
        assert f'"{key}"' in source, key
    # 投影侧写出的键名（rules.tolerance 列）与上表同源
    from app.services import rule_projection as proj

    assert set(comp.LEGACY_TOLERANCE_PARAM_KEYS.values()) <= set(proj.LEGACY_TOLERANCE_KEYS)


def test_legacy_aggregate_vocabulary_matches_consumer_literals() -> None:
    """聚合别名（``SUM``）与量词聚合（``ANY``）必须是消费者认识的**字面**值域。"""

    import inspect

    from app.services import graph_review_service as grs

    source = " ".join(inspect.getsource(grs).split())
    values = set(comp.LEGACY_AGGREGATE_ALIASES.values()) | set(
        comp.LEGACY_QUANTIFIER_AGGREGATES.values()
    )
    for value in values:
        assert f'"{value}"' in source, value
    # 节点名后缀解析与关系聚合解析都只认这三个词
    assert 'if agg in ("SUM", "ANY", "ALL")' in source
    assert 'if aggregate not in ("SUM", "ANY", "ALL")' in source
    assert values <= {"SUM", "ANY", "ALL"}


def test_legacy_check_roots_match_builder_constants() -> None:
    """``LEGACY_CHECK_ROOTS`` 与旧写入侧常量**逐字**一致（E3.4 的节点比对前提）。"""

    from app.services import graph_builder_service as gbs

    by_kind = comp.LEGACY_CHECK_ROOTS
    assert by_kind["complete"] == gbs._COMPLETENESS_ROOT == "齐套性检查"
    assert by_kind["stamp"] == gbs._STAMP_ROOT == "印章要求"
    assert by_kind["exist"] == gbs._EXIST_ROOT == "存在性检查"
    assert by_kind["compare"] == gbs._COMPLETENESS_ROOT
    # 消费侧（复核引擎）按同一批名字发查询
    import inspect

    from app.services import graph_review_service as grs

    source = inspect.getsource(grs)
    for name in set(by_kind.values()):
        assert name in source, name
