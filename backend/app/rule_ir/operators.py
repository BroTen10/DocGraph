# -*- coding: utf-8 -*-
"""算子 registry 与**类型相容矩阵**（Task E2.1 / C2）。

**为什么这不违反"智能优先"基线**：这里的类型名描述的是**值域代数**——能不能排序、
能不能等值、是不是集合、带不带单位或币种——与"金额 / 签字 / 报销单"这类单据词无关。
具体字段属于哪个值域**不在代码里查表**：

1. AST 可显式声明 ``value_type``；
2. 否则由 ``unit`` / ``currency`` / ``aggregate`` / ``literal`` 形态与算子语义**推导**
   （:func:`resolve_side_type`）；
3. 仍无法判定的，交给 E2.6 本体解析，本模块只报"未知"而不猜。

**registry = 49 个算子**：18 个基元 + 30 个聚合比较（5 聚合 × 6 比较）+ 1 个 ``semantic``。
新增算子只需改**数据**（本文件的表），不需要改校验/执行代码的分支；``predicate`` 之类的
旧写法只作输入别名（见 :func:`app.rule_ir.canonicalize.canonicalize_ast`），**永不落库**。

**依赖约束**：rule_ir 必须是纯库（只 import stdlib）；本模块只依赖 :mod:`app.rule_ir.schema`。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final

from .schema import (
    AGGREGATES,
    COLLECTION_VALUE_TYPES,
    COMPARABLE_TYPE_GROUPS,
    EQUALITY_VALUE_TYPES,
    ORDERABLE_VALUE_TYPES,
    TIME_UNITS,
    VALUE_TYPES,
)

# ============================================================================
# 算子族（互斥、全覆盖）
# ============================================================================

OPERATOR_FAMILIES: Final[tuple[str, ...]] = (
    "ordered_comparison",
    "tolerance_comparison",
    "date_order",
    "equality",
    "membership",
    "existence",
    "completeness",
    "aggregate_comparison",
    "semantic",
)

ORDERED_COMPARISON_OPERATORS: Final[tuple[str, ...]] = ("gt", "ge", "lt", "le")
TOLERANCE_COMPARISON_OPERATORS: Final[tuple[str, ...]] = ("within_tolerance",)
DATE_ORDER_OPERATORS: Final[tuple[str, ...]] = ("not_before", "not_later_than")
EQUALITY_OPERATORS: Final[tuple[str, ...]] = ("eq", "ne", "same_as", "distinct_from")
MEMBERSHIP_OPERATORS: Final[tuple[str, ...]] = ("contains", "not_contains", "in", "not_in")
EXISTENCE_OPERATORS: Final[tuple[str, ...]] = ("exists", "absent")
COMPLETENESS_OPERATORS: Final[tuple[str, ...]] = ("complete",)
SEMANTIC_OPERATORS: Final[tuple[str, ...]] = ("semantic",)

#: 聚合比较的比较后缀（等值两枚 + 有序四枚）。
AGGREGATE_COMPARISON_SUFFIXES: Final[tuple[str, ...]] = (
    ("eq", "ne") + ORDERED_COMPARISON_OPERATORS
)

#: 聚合比较 = ``{sum,count,avg,min,max} × {eq,ne,gt,ge,lt,le}``（30 个，无野生项）。
AGGREGATE_COMPARISON_OPERATORS: Final[tuple[str, ...]] = tuple(
    f"{aggregate}_{comparison}"
    for aggregate in AGGREGATES
    for comparison in AGGREGATE_COMPARISON_SUFFIXES
)

#: 基元算子（18）。
PRIMITIVE_OPERATORS: Final[tuple[str, ...]] = (
    ORDERED_COMPARISON_OPERATORS
    + TOLERANCE_COMPARISON_OPERATORS
    + DATE_ORDER_OPERATORS
    + EQUALITY_OPERATORS
    + MEMBERSHIP_OPERATORS
    + EXISTENCE_OPERATORS
    + COMPLETENESS_OPERATORS
)

#: 全部算子（49）。
OPERATORS: Final[tuple[str, ...]] = (
    PRIMITIVE_OPERATORS + AGGREGATE_COMPARISON_OPERATORS + SEMANTIC_OPERATORS
)

#: 全类型放行（无类型约束的一侧）。
ANY_VALUE_TYPES: Final[frozenset[str]] = frozenset(VALUE_TYPES)


# ============================================================================
# 算子规格
# ============================================================================


@dataclass(frozen=True)
class OperatorSpec:
    """一个算子的类型契约（纯数据，便于评审与扩展）。"""

    name: str
    family: str
    #: 左侧（subject）允许的值域；``None`` = 不做类型判定。
    left_types: frozenset[str] | None = None
    #: 右侧（object）允许的值域；``None`` = 不做类型判定。
    right_types: frozenset[str] | None = None
    #: 是否参与类型相容判定（存在性 / 语义算子不参与）。
    type_checked: bool = False
    #: 两侧是否必须同族（有序 / 等值比较：金额不能和签字比）。
    requires_same_type: bool = False
    #: 算子**施加**的值域（日期有序算子把两侧当日期看）。
    imposes_value_type: str | None = None
    #: 是否要求两侧币种一致（容差比较）。
    requires_same_currency: bool = False
    #: 是否消费 ``tolerance``（其余算子上的 tolerance 会被告警为无效）。
    consumes_tolerance: bool = False
    #: 聚合比较算子要求的聚合前缀（``count_ge`` → ``count``）。
    aggregate: str | None = None


def _spec(
    name: str,
    family: str,
    *,
    left: frozenset[str] | None = None,
    right: frozenset[str] | None = None,
    type_checked: bool = False,
    same_type: bool = False,
    imposes: str | None = None,
    same_currency: bool = False,
    tolerance: bool = False,
    aggregate: str | None = None,
) -> OperatorSpec:
    return OperatorSpec(
        name=name,
        family=family,
        left_types=left,
        right_types=right,
        type_checked=type_checked,
        requires_same_type=same_type,
        imposes_value_type=imposes,
        requires_same_currency=same_currency,
        consumes_tolerance=tolerance,
        aggregate=aggregate,
    )


def _build_specs() -> dict[str, OperatorSpec]:
    specs: dict[str, OperatorSpec] = {}
    for name in ORDERED_COMPARISON_OPERATORS:
        specs[name] = _spec(
            name,
            "ordered_comparison",
            left=ORDERABLE_VALUE_TYPES,
            right=ORDERABLE_VALUE_TYPES,
            type_checked=True,
            same_type=True,
            tolerance=True,
        )
    for name in TOLERANCE_COMPARISON_OPERATORS:
        specs[name] = _spec(
            name,
            "tolerance_comparison",
            left=ORDERABLE_VALUE_TYPES,
            right=ORDERABLE_VALUE_TYPES,
            type_checked=True,
            same_type=True,
            same_currency=True,
            tolerance=True,
        )
    for name in DATE_ORDER_OPERATORS:
        specs[name] = _spec(
            name,
            "date_order",
            left=ORDERABLE_VALUE_TYPES,
            right=ORDERABLE_VALUE_TYPES,
            type_checked=True,
            same_type=True,
            imposes="date",
            tolerance=True,
        )
    for name in EQUALITY_OPERATORS:
        specs[name] = _spec(
            name,
            "equality",
            left=EQUALITY_VALUE_TYPES,
            right=EQUALITY_VALUE_TYPES,
            type_checked=True,
            same_type=True,
        )
    for name in MEMBERSHIP_OPERATORS:
        specs[name] = _spec(
            name,
            "membership",
            left=frozenset({"text", "collection"}),
            right=ANY_VALUE_TYPES,
            type_checked=True,
        )
    for name in EXISTENCE_OPERATORS:
        specs[name] = _spec(name, "existence")
    for name in COMPLETENESS_OPERATORS:
        specs[name] = _spec(
            name,
            "completeness",
            left=COLLECTION_VALUE_TYPES,
            right=ANY_VALUE_TYPES,
            type_checked=True,
            tolerance=False,
        )
    for name in AGGREGATE_COMPARISON_OPERATORS:
        aggregate, _, _comparison = name.partition("_")
        specs[name] = _spec(
            name,
            "aggregate_comparison",
            # 聚合比较的右侧允许是"选项集合"（count_ge 对 object.literal 列表）
            left=ORDERABLE_VALUE_TYPES,
            right=frozenset(ORDERABLE_VALUE_TYPES | {"collection"}),
            type_checked=True,
            aggregate=aggregate,
            tolerance=True,
        )
    for name in SEMANTIC_OPERATORS:
        specs[name] = _spec(name, "semantic")
    return specs


#: 算子 → 规格（覆盖全部 49 个）。
OPERATOR_SPECS: Final[dict[str, OperatorSpec]] = _build_specs()

#: 族 → 成员（保持 :data:`OPERATOR_FAMILIES` 的顺序）。
OPERATORS_BY_FAMILY: Final[dict[str, tuple[str, ...]]] = {
    family: tuple(name for name in OPERATORS if OPERATOR_SPECS[name].family == family)
    for family in OPERATOR_FAMILIES
}


def operator_spec(name: Any) -> OperatorSpec | None:
    """查算子规格；未知算子返回 ``None``（由校验器报 ``e21_operator_not_in_registry``）。"""

    if not isinstance(name, str):
        return None
    return OPERATOR_SPECS.get(name)


# ============================================================================
# 义务 → 算子白名单（按算子，不按族：prohibit 只允许否定算子）
# ============================================================================

_COUNT_AGGREGATE_OPERATORS: Final[tuple[str, ...]] = tuple(
    f"count_{comparison}" for comparison in AGGREGATE_COMPARISON_SUFFIXES
)

#: 每个义务允许的算子集合（并集 == 全部 49 个算子，由测试锁定）。
OBLIGATION_ALLOWED_OPERATORS: Final[dict[str, frozenset[str]]] = {
    "compare": frozenset(
        ORDERED_COMPARISON_OPERATORS
        + TOLERANCE_COMPARISON_OPERATORS
        + DATE_ORDER_OPERATORS
        + EQUALITY_OPERATORS
        + MEMBERSHIP_OPERATORS
        + AGGREGATE_COMPARISON_OPERATORS
    ),
    "require": frozenset(
        EXISTENCE_OPERATORS
        + COMPLETENESS_OPERATORS
        + EQUALITY_OPERATORS
        + MEMBERSHIP_OPERATORS
        + AGGREGATE_COMPARISON_OPERATORS
        + SEMANTIC_OPERATORS
    ),
    "exist": frozenset(
        EXISTENCE_OPERATORS + COMPLETENESS_OPERATORS + _COUNT_AGGREGATE_OPERATORS + SEMANTIC_OPERATORS
    ),
    "complete": frozenset(
        EXISTENCE_OPERATORS + COMPLETENESS_OPERATORS + _COUNT_AGGREGATE_OPERATORS + SEMANTIC_OPERATORS
    ),
    "prohibit": frozenset({"absent", "not_in", "not_contains", "ne", "distinct_from", "semantic"}),
    "semantic": frozenset(SEMANTIC_OPERATORS),
}


# ============================================================================
# 类型相容矩阵与推导
# ============================================================================


def types_compatible(left: str, right: str) -> bool:
    """两侧值域是否相容（同型，或落在同一可比分组：金额~数字、日期~时刻）。

    只对**已解析**的值域作答；未解析（``None``）由调用方决定按 error 还是 warning 处理，
    见 E2.1 R4 的保守推导裁决。
    """

    if left == right:
        return True
    return any(left in group and right in group for group in COMPARABLE_TYPE_GROUPS)


@dataclass(frozen=True)
class ResolvedSideType:
    """一侧的值域推导结果（值域 + 依据 + 币种/单位）。"""

    value_type: str | None
    source: str
    currency: str | None = None
    unit: str | None = None


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def resolve_side_type(
    side: Mapping[str, Any] | None,
    *,
    currency: str | None = None,
    operator: OperatorSpec | None = None,
) -> ResolvedSideType:
    """按**文档化顺序**推导一侧的值域（纯函数，不猜、不查业务表）。

    顺序（E2.1 计划 §3）：

    1. 显式 ``value_type``（唯一"声明"来源，类型冲突以它为准）；
    2. ``unit``：∈ :data:`TIME_UNITS` → ``duration``，否则 → ``quantity``；
    3. ``aggregate``：``count`` → ``count``；``sum`` / ``avg`` → ``number``；
    4. ``literal`` 形态：列表 → ``collection``；布尔 → ``boolean``；数字 →
       有币种则 ``money`` 否则 ``number``；字符串 → ``text``；映射 → ``entity_ref``；
    5. ``currency``（侧上或规则级）→ ``money``；
    6. 算子**施加**（``not_before`` / ``not_later_than`` → ``date``）；
    7. 仍无法判定 → ``value_type=None``、``source="unknown"``。
    """

    block: Mapping[str, Any] = side if isinstance(side, Mapping) else {}
    resolved_currency = _text(block.get("currency")) or _text(currency)
    resolved_unit = _text(block.get("unit"))

    declared = _text(block.get("value_type"))
    if declared is not None:
        return ResolvedSideType(declared, "declared", resolved_currency, resolved_unit)

    if resolved_unit is not None:
        value_type = "duration" if resolved_unit in TIME_UNITS else "quantity"
        return ResolvedSideType(value_type, "unit", resolved_currency, resolved_unit)

    aggregate = _text(block.get("aggregate"))
    if aggregate == "count":
        return ResolvedSideType("count", "aggregate", resolved_currency, resolved_unit)
    if aggregate in ("sum", "avg"):
        return ResolvedSideType("number", "aggregate", resolved_currency, resolved_unit)

    literal = block.get("literal")
    if literal is not None:
        if isinstance(literal, (list, tuple)):
            return ResolvedSideType("collection", "literal", resolved_currency, resolved_unit)
        if isinstance(literal, bool):
            return ResolvedSideType("boolean", "literal", resolved_currency, resolved_unit)
        if isinstance(literal, (int, float, Decimal)):
            value_type = "money" if resolved_currency is not None else "number"
            return ResolvedSideType(value_type, "literal", resolved_currency, resolved_unit)
        if isinstance(literal, Mapping):
            return ResolvedSideType("entity_ref", "literal", resolved_currency, resolved_unit)
        if isinstance(literal, str):
            return ResolvedSideType("text", "literal", resolved_currency, resolved_unit)

    if resolved_currency is not None:
        return ResolvedSideType("money", "currency", resolved_currency, resolved_unit)

    if operator is not None and operator.imposes_value_type is not None:
        return ResolvedSideType(
            operator.imposes_value_type, "operator", resolved_currency, resolved_unit
        )

    return ResolvedSideType(None, "unknown", resolved_currency, resolved_unit)


__all__ = [
    "OPERATOR_FAMILIES",
    "ORDERED_COMPARISON_OPERATORS",
    "TOLERANCE_COMPARISON_OPERATORS",
    "DATE_ORDER_OPERATORS",
    "EQUALITY_OPERATORS",
    "MEMBERSHIP_OPERATORS",
    "EXISTENCE_OPERATORS",
    "COMPLETENESS_OPERATORS",
    "SEMANTIC_OPERATORS",
    "AGGREGATE_COMPARISON_SUFFIXES",
    "AGGREGATE_COMPARISON_OPERATORS",
    "PRIMITIVE_OPERATORS",
    "OPERATORS",
    "ANY_VALUE_TYPES",
    "OperatorSpec",
    "OPERATOR_SPECS",
    "OPERATORS_BY_FAMILY",
    "operator_spec",
    "OBLIGATION_ALLOWED_OPERATORS",
    "types_compatible",
    "ResolvedSideType",
    "resolve_side_type",
]
