# -*- coding: utf-8 -*-
"""Rule AST → 执行计划的**纯编译器**（Task E3.1 / C2，Q3–Q5 / Q7 裁决）。

这是"删除新路径对 ``check_category`` 业务分派"的落点：计划由 **AST 形状 + 值域 + 算子
注册表**决定，不看任何检查类别、客户、单据类型。新增算子只需改 ``rule_ir`` 的注册表与
本模块的**数据表**（映射表 / 别名表 / Finding 表），不改分支。

**E8.2 / ⑤ 判定（本模块零逻辑改动，只登记口径）**：新发布版本的执行链
（``canonical_ast`` → 本编译器 → :mod:`app.services.rule_graph_projector` →
:mod:`app.services.versioned_graph_service`）对 ``check_category`` **一次也不读取**——
它只出现在本说明文字里；判据是"名称 / 属性**读取**为 0"，不是"字面量出现为 0"
（说明性文字、注释与 :data:`LEGACY_ADVISORY_REASONS` 里的 ``check_category_omitted``
原因码都**不算**读取）。见 ``tests/test_rule_pipeline_no_check_category.py``。
``RuleRevision`` / ``RuleSetVersionItem`` **没有**该列；``check_category_omitted`` 是
advisory，**不阻断**门禁。**诚实边界**：旧图的
``graph_builder_service.build_graph`` 四条 category-driven 分派**原地保留**
（旧版本只读兼容，hit 计数见 ``legacy_branch_probe`` 的四条 ``graph_build_dispatch_*`` 键，
E8.1 登记、E8.4 才谈退役）⇒ ⑤ 的 DoD 只是"**新版本不用**"，**不是**"零命中"。

**纯库**（由 ``tests/test_rule_execution_compiler.py`` 的源码级守卫钉住）：
只 import ``__future__ / hashlib / collections.abc / dataclasses / typing / decimal``
与 ``app.rule_ir``；**无** DB / LLM / ``uuid`` / ``datetime`` / ``random`` / ``os`` / ``re``，
计划内**无** uuid / 时间戳 / run_id / candidate_id（Q7：可重放 ⇒ 同输入同 ``plan_hash``）。

**七条硬契约**（评审与 C4–C6 接线都必须遵守）：

1. **只读 HASHED AST 字段**（唯一例外是 ``source_refs``，它同样不是身份）：绝不读
   ``metadata`` 等不参与哈希的字段——否则"同一内容不同批次"会得到不同计划。
   ``source_refs`` 只保留 compiler 契约的 6 个键（``source_key`` 是 legacy 专有词，丢弃）。
2. **``plan_hash`` 只覆盖** :data:`PLAN_HASHED_FIELDS`：``findings`` / ``legacy`` /
   ``source_refs`` 不参与哈希（诊断与兼容视图变了不该换计划身份）。``plan_hash``
   **绝不**进 ``RuleRevision.content_hash`` / ``hash_version_content``（Q7）。
3. ``status`` 三值（:data:`EXECUTION_STATUSES`）：``non_executable`` ⟺ 映射函数对这个
   形状没有映射规则（``root is None``）且**必有** blocking Finding；``compiled`` 与
   ``downgraded_semantic`` 的区别只在于"是否还需要 LLM 裁决"（Q4）。
4. ``semantic`` / ``hybrid`` 是**显式计划**：``deterministic_core`` +
   ``adjudication{mode,ask,unstructured_clauses,subject_ref,object_ref}``；
   ``semantic`` 计划**绝不**产 ``COMPARE_TO`` 边（Q5 / Q6）。
5. ``tolerance`` 归一在编译器完成：``relative ⇒ axis=percent``（``value*100``，对齐旧链路
   ``amount_percent`` 的口径）、``absolute + 时间单位 ⇒ axis=days``、否则 ``axis=value`` /
   ``value+unit``。**绝不使用字段名关键词**判金额/重量（那是 E8.2 的退役对象）。
   ``currency`` / ``unit`` 归一化只是**声明**（:data:`NORMALIZATION_MODE`），不查汇率表。
6. **legacy 兼容投影按已登记词汇 1:1 适配**（R1 / R8）：:data:`LEGACY_OPERATOR_ALIASES`
   与日期细化表、:data:`LEGACY_CHECK_ROOTS`、:data:`LEGACY_AGGREGATE_ALIASES`、
   :data:`LEGACY_TOLERANCE_PARAM_KEYS` 都是"旧词汇 → 新词汇"的适配器，并登记 E8.4 退役。
   对账口径（E3.1 审查后**逐条落实**，不再是一句概括）：
   ``LEGACY_OPERATOR_ALIASES`` ↔ ``doc_normalizer._OPERATOR_NORMALIZATION`` 的值与不动点；
   ``LEGACY_DATE_OPERATOR_ALIASES`` ↔ 真 ``graph_review_service._dispatch_compare`` 的日期分支；
   ``LEGACY_CHECK_ROOTS`` ↔ ``graph_builder_service`` 的 ``_COMPLETENESS_ROOT`` /
   ``_STAMP_ROOT`` / ``_EXIST_ROOT`` 常量；``LEGACY_AGGREGATE_ALIASES`` /
   ``LEGACY_QUANTIFIER_AGGREGATES`` ↔ 消费者的 ``("SUM", "ANY", "ALL")`` 字面值域；
   ``LEGACY_TOLERANCE_PARAM_KEYS`` ↔ 消费者按字面读的 ``amount_percent`` / ``time_days``。
   兼容边还必须能被**真** ``graph_review_service._dispatch_compare`` 消费（回归用例直接喂真私有函数）。
   E2.7 之后的投影侧同样走这些表：``rule_projection.legacy_operator_of`` 把
   ``rules.structure.assertion.operator`` 归一为旧引擎认识的拼写（§0-F 修复）。
7. 计划里名为 ``rule_id`` 的位置一律是 ``None`` **占位**：运行时身份（rule_key /
   graph_id / tenant_id / layer）由投影器注入——编译器是纯函数，不知道运行时身份。

**与 E5 的接口**（Q5，本轮只产出计划与路由，不实现执行）：``planner`` / ``root`` |
``deterministic_core`` / ``adjudication`` / ``evidence_needs`` 四个字段。

**两处 §4 未明文点出的结构**（C4–C6 / E5 消费时按此口径）：

- 规则原文 ``statement`` **不单列顶层键**（§4 的字段表是闭集，由测试钉住），只出现在
  ``adjudication.ask.statement``（哈希内，E5 的裁决输入）与 ``legacy.rule_text``
  （哈希外，兼容边的 ``rule_text`` 属性）两处；
- ``legacy.legacy_edges[]`` 除 ``type/source/target/attributes`` 外还带
  ``source_node`` / ``target_node``（旧写入侧给节点写的属性：``doc_type`` / ``field`` /
  ``must`` 等）。节点属性里的 ``rule_id`` 与边属性里的 ``rule_id`` 都是 ``None`` **占位**，
  由投影器注入（契约 7）。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from ..rule_ir import (
    EXECUTION_HINTS,
    GROUP_KIND_QUANTIFIERS,
    GROUP_KIND_TO_LOGIC,
    OBLIGATION_ALLOWED_OPERATORS,
    OBLIGATIONS,
    OPERATORS,
    QUANTIFIERS,
    TIME_UNITS,
    TOLERANCE_TYPES,
    OperatorSpec,
    canonical_json,
    operator_spec,
    resolve_side_type,
)

# ============================================================================
# 版本与词汇
# ============================================================================

#: 计划 schema 版本（与 ``models.execution_plan.PLAN_SCHEMA_VERSION`` 同值，测试对账）。
PLAN_SCHEMA_VERSION: Final[str] = "1.0"

#: 编译器版本。**改任何映射表/别名表都必须升版**（:data:`MAPPING_FINGERPRINT` 的冻结
#: 测试会失败，提醒同批升版），否则历史计划无法区分"哪版编译器产出的"。
COMPILER_VERSION: Final[str] = "rule_execution_compiler/1"

#: 计划状态（Q4：三值；``semantic`` 与"降级成语义"合并，降级原因进 Finding）。
EXECUTION_STATUSES: Final[tuple[str, ...]] = (
    "compiled",
    "downgraded_semantic",
    "non_executable",
)

#: 通用执行原语（**词汇表**：计划里所有 ``primitive`` 槽位的取值域）。聚合函数也是原语：
#: 量词 ``at_least`` 落 ``count``（§3 映射表的 ``count≥n``），``first`` / ``any`` / ``all``
#: 描述选择语义。
#:
#: ⚠️ **值域 ≠ 节点原语集合**（E3.1 审查后写准）：本元组里只有 15 个会真的出现在
#: ``PlanNode.primitive`` 上；其余（``sum`` / ``count`` / ``avg`` / ``min`` / ``max`` /
#: ``first`` / ``any`` / ``all`` / ``date_diff`` / ``compare`` / ``require`` / ``prohibit``）
#: 只出现在**数据槽**里——``aggregate.name``、``quantifier.primitive``、
#: ``obligation.primitive``、``selector``。因此 **E5 不得期望在
#: ``primitive_histogram`` 里见到 ``sum`` / ``count`` 这类聚合原语**：直方图只数
#: 节点原语（口径见 ``ExecutionPlan.primitive_histogram``）。
EXECUTION_PRIMITIVES: Final[tuple[str, ...]] = (
    # 比较根与方向
    "compare",
    "lt",
    "le",
    "gt",
    "ge",
    "eq",
    "ne",
    "contains",
    "in",
    # 容差 / 时间差 / 日期有序
    "within_tolerance",
    "date_diff",
    "not_before",
    "not_later_than",
    # 存在性 / 义务
    "exists",
    "absent",
    "complete",
    "require",
    "prohibit",
    # 聚合与选择
    "sum",
    "count",
    "avg",
    "min",
    "max",
    "first",
    "any",
    "all",
    # 语义
    "semantic",
)

#: 比较方向原语（``cmp`` 的取值域）。
COMPARISON_PRIMITIVES: Final[tuple[str, ...]] = (
    "lt",
    "le",
    "gt",
    "ge",
    "eq",
    "ne",
    "contains",
    "in",
)

#: 需要取负的算子（同一原语表达肯定/否定两态，§4 的 ``negate``）。
NEGATED_OPERATORS: Final[frozenset[str]] = frozenset(
    {"ne", "distinct_from", "not_contains", "not_in", "absent"}
)

#: 义务 → 计划根原语之外的语义标记（数据，不写分支逻辑）。
OBLIGATION_PRIMITIVE: Final[dict[str, str]] = {
    "compare": "compare",
    "require": "require",
    "exist": "exists",
    "complete": "complete",
    "prohibit": "prohibit",
    "semantic": "semantic",
}

#: **49 算子 → 执行原语**（Q3 裁决的核心映射表；键集合 == :data:`OPERATORS`，测试钉住）。
#: 聚合比较的 30 个算子映射到**比较原语**，聚合函数落在计划节点的 ``aggregate`` 属性上
#: （"原语作为数据属性"）。
PRIMITIVE_BY_OPERATOR: Final[dict[str, str]] = {
    # 有序比较（4）
    "gt": "gt",
    "ge": "ge",
    "lt": "lt",
    "le": "le",
    # 容差比较（1）
    "within_tolerance": "within_tolerance",
    # 日期有序（2，形状细化见 DATE_DIFF_*）
    "not_before": "not_before",
    "not_later_than": "not_later_than",
    # 等值（4）
    "eq": "eq",
    "ne": "ne",
    "same_as": "eq",
    "distinct_from": "ne",
    # 成员（4）
    "contains": "contains",
    "not_contains": "contains",
    "in": "in",
    "not_in": "in",
    # 存在性（2）
    "exists": "exists",
    "absent": "absent",
    # 齐套（1）
    "complete": "complete",
    # 聚合比较（30 = 5 聚合 × 6 比较）
    **{
        f"{aggregate}_{comparison}": comparison
        for aggregate in ("sum", "count", "avg", "min", "max")
        for comparison in ("eq", "ne", "gt", "ge", "lt", "le")
    },
    # 语义（1）
    "semantic": "semantic",
}

#: 日期有序算子在"声明了时间单位且有容差"时细化为 ``date_diff`` 原语（§4 的映射表
#: 第二行；``cmp`` 由算子定方向，``unit`` 保留时间单位）。
DATE_DIFF_SHAPED_PRIMITIVES: Final[dict[str, str]] = {
    "not_before": "date_diff",
    "not_later_than": "date_diff",
}

#: 日期有序算子 → 比较方向（``not_before`` = 日期不早于 = ``ge``）。既用于
#: ``date_diff`` 细化后的 ``cmp``，也用于未细化时 ``not_before`` / ``not_later_than``
#: 原语的 ``cmp``（两者语义相同，方向只由算子定）。
DATE_ORDER_CMP: Final[dict[str, str]] = {"not_before": "ge", "not_later_than": "le"}

#: 量词 → 选择原语（Q3：``quantifier`` → ``first`` / ``all`` / ``any`` / ``count≥n``）。
QUANTIFIER_PRIMITIVES: Final[dict[str, str]] = {
    "one": "first",
    "all": "all",
    "any": "any",
    "at_least": "count",
}

#: 执行顺序（§4：顺序是**数据**；条件 → 归一 → 断言 → 例外）。
EXECUTION_ORDER: Final[tuple[str, ...]] = (
    "condition",
    "normalization",
    "assertion",
    "exception",
)

#: 参与 ``plan_hash`` 的计划字段（§4；``findings`` / ``legacy`` / ``source_refs`` 除外）。
PLAN_HASHED_FIELDS: Final[tuple[str, ...]] = (
    "plan_schema_version",
    "compiler_version",
    "status",
    "planner",
    "declared_route",
    "obligation",
    "root",
    "deterministic_core",
    "adjudication",
    "conditions",
    "exceptions",
    "execution_order",
    "quantifier",
    "group",
    "aggregate",
    "selection",
    "tolerance",
    "normalization",
    "evidence_needs",
)

#: **不**参与哈希的计划字段（诊断 / 兼容视图 / 出处）。
PLAN_UNHASHED_FIELDS: Final[tuple[str, ...]] = ("findings", "legacy", "source_refs")

#: 计划 schema 的全部字段（白名单；``as_dict`` 之外不得多写键）。
PLAN_FIELDS: Final[tuple[str, ...]] = PLAN_HASHED_FIELDS + PLAN_UNHASHED_FIELDS

#: 计划节点字段（§4 的 ``PlanNode``；顺序即评审顺序）。
PLAN_NODE_FIELDS: Final[tuple[str, ...]] = (
    "node_id",
    "primitive",
    "negate",
    "cmp",
    "aggregate",
    "selector",
    "threshold",
    "args",
    "aggregate_of",
    "unit",
    "currency",
    "value_type",
    "tolerance_ref",
    "children",
)

#: ``args`` 的子键（subject / object / literal 三者之一以上）。
PLAN_NODE_ARG_KEYS: Final[tuple[str, ...]] = ("subject", "object", "literal")

#: 计划节点数上限（安全阀：敌意 AST 的深层嵌套不得把编译器拖死）。
MAX_PLAN_NODES: Final[int] = 512

#: ``evidence_requirements`` 的解析结果键（值域/单位/聚合都是声明，不猜语义）。
EVIDENCE_NEED_KEYS: Final[tuple[str, ...]] = (
    "need_id",
    "object_type",
    "field",
    "aggregate",
    "value_type",
    "unit",
)

#: compiler 写进计划的 ``source_refs`` 键（硬契约：``source_key`` 是 legacy 专有词）。
COMPILER_SOURCE_REF_KEYS: Final[tuple[str, ...]] = (
    "source",
    "block",
    "text_sha256",
    "artifact_id",
    "run_id",
    "chunk_index",
)

#: 条款（condition / exception）的可求值判据键（E5 会引入；本轮 canonical 条款只有 text）。
CLAUSE_CRITERION_KEYS: Final[tuple[str, ...]] = ("field", "operator", "value")

#: 条款种类词表。
CLAUSE_KINDS: Final[tuple[str, ...]] = ("condition", "exception")

#: ``currency`` / ``unit`` 归一化是**声明而非执行**（Q3：不查汇率表、不做单位换算）。
NORMALIZATION_MODE: Final[str] = "declare"

#: 时间单位 → 天的**确定换算**（只有 day / week 无歧义；month/quarter/year 的日历语义
#: 留给执行侧按 ``unit`` 处理——不做 30 天的隐式近似，避免隐式口径）。
TIME_UNIT_DAYS: Final[dict[str, int]] = {"day": 1, "week": 7}

#: 执行路由标签（与 ``services/rule_projection.ROUTE_BY_HINT`` 同值，测试对账防漂移）。
#: 编译器是纯库、不能 import 那个带 DB 依赖的模块，因此这里是**同一数据的第二处声明**，
#: 由测试断言两表逐项相等。
PLANNER_DETERMINISTIC: Final[str] = "planner.deterministic.v1"
PLANNER_SEMANTIC: Final[str] = "planner.semantic.v1"
PLANNER_HYBRID: Final[str] = "planner.hybrid.v1"
PLANNER_BY_HINT: Final[dict[str, str]] = {
    "deterministic": PLANNER_DETERMINISTIC,
    "semantic": PLANNER_SEMANTIC,
    "hybrid": PLANNER_HYBRID,
}

# ============================================================================
# Finding 词表（Q4：``e31_*`` 命名空间，15 值类型闭集 + 全兜底）
# ============================================================================

#: 非阻塞 Finding：``reason_code → (finding_type, severity)``。
#: **未登记的原因码一律 blocking**（fail-closed：宁可拦住也不要静默放过）。
NON_BLOCKING_FINDINGS: Final[dict[str, tuple[str, str]]] = {
    "e31_plan_semantic_route": ("uncertainty", "info"),
    "e31_route_downgraded": ("executability_violation", "warning"),
    "e31_condition_unstructured": ("incomplete_condition", "warning"),
    "e31_exception_unevaluable": ("incomplete_condition", "warning"),
    "e31_evidence_plan_unresolved": ("evidence_plan_unresolved", "warning"),
}

#: 阻塞 Finding 的**显式**类型映射（``reason_code → finding_type``）。全部 15 值词表内的
#: 值；未登记码走 :data:`FINDING_TYPE_DEFAULT`（全兜底，绝不 KeyError）。
BLOCKING_FINDING_TYPES: Final[dict[str, str]] = {
    "e31_operator_unmappable": "executability_violation",
    "e31_operator_not_allowed_for_obligation": "executability_violation",
    "e31_obligation_unmappable": "executability_violation",
    "e31_execution_hint_invalid": "executability_violation",
    "e31_at_least_n_invalid": "executability_violation",
    "e31_quantifier_operator_mismatch": "logical_contradiction",
    "e31_group_link_incomplete": "logical_contradiction",
    "e31_object_side_missing": "executability_violation",
    "e31_subject_ref_missing": "ambiguous_reference",
    "e31_evidence_requirements_missing": "executability_violation",
    "e31_legacy_uncompiled": "executability_violation",
    "e31_ast_not_mapping": "format_violation",
}

#: 未登记原因码的兜底 Finding 类型（§4：全兜底 ``executability_violation``）。
FINDING_TYPE_DEFAULT: Final[str] = "executability_violation"

#: 阻塞原因码集合（显式表 + 兜底 ⇒ 任何未登记码都阻塞）。
BLOCKING_REASON_CODES: Final[frozenset[str]] = frozenset(BLOCKING_FINDING_TYPES)

#: 全部 ``e31_*`` 原因码（评审用的封闭清单）。
FINDING_REASON_CODES: Final[tuple[str, ...]] = tuple(
    sorted(set(NON_BLOCKING_FINDINGS) | set(BLOCKING_FINDING_TYPES))
)

#: Finding 的统一建议动作（Q4）与簇键（同簇一次决策）。
FINDING_RECOMMENDED_ACTION: Final[str] = "recompile"
FINDING_CLUSTER_KEY: Final[str] = "plan.semantic"

# ============================================================================
# legacy 兼容词汇（Q6 / R1 / R8：**已登记**的 1:1 适配器，登记 E8.4 退役）
# ============================================================================

#: legacy 关系类型（旧图谱消费者按类型发查询；类型必须与旧写入侧逐字一致）。
LEGACY_REL_COMPARE: Final[str] = "COMPARE_TO"
LEGACY_REL_EXIST: Final[str] = "MUST_EXIST"
LEGACY_REL_STAMP: Final[str] = "MUST_STAMP"
LEGACY_REL_REQUIRED: Final[str] = "REQUIRED"
LEGACY_REL_TYPES: Final[tuple[str, ...]] = (
    LEGACY_REL_COMPARE,
    LEGACY_REL_EXIST,
    LEGACY_REL_STAMP,
    LEGACY_REL_REQUIRED,
)

#: **canonical 算子 → legacy 中文算子拼写**（真 ``_dispatch_compare`` 消费的 9 个分支内的
#: 词）。只收"语义逐字等价"的：``le`` ⇒ 不大于、``ge`` ⇒ 不小于、``eq`` ⇒ 等于、
#: ``within_tolerance`` ⇒ 总额等于（百分比口径）、``in`` ⇒ 包含于、
#: ``not_before`` ⇒ 时间不早于、``not_later_than`` ⇒ 时间不晚于。
#: 单射（每个 legacy 词只用一次）；值集合与 ``doc_normalizer._OPERATOR_NORMALIZATION``
#: 的**值**对账（测试钉住），并对每个值断言是 ``normalize_operator`` 的不动点。
LEGACY_OPERATOR_ALIASES: Final[dict[str, str]] = {
    "eq": "等于",
    "le": "不大于",
    "ge": "不小于",
    "within_tolerance": "总额等于",
    "in": "包含于",
    "not_before": "时间不早于",
    "not_later_than": "时间不晚于",
}

#: **日期值域细化**：同一批比较算子在两侧值域是日期/时刻时必须换成 legacy 的日期算子，
#: 否则旧引擎把它们当数值比（``unverifiable``）。判据是 :func:`resolve_side_type` 推出的
#: **值域**，不是字段名。
LEGACY_DATE_OPERATOR_ALIASES: Final[dict[str, str]] = {
    "lt": "时间早于",
    "le": "时间不晚于",
    "gt": "时间晚于",
    "ge": "时间不早于",
}

#: 判定"两侧是日期值域"的值域集合。
LEGACY_DATE_VALUE_TYPES: Final[frozenset[str]] = frozenset({"date", "datetime"})

#: legacy 聚合属性词（旧链路只认 SUM / ANY / ALL 三值）。
LEGACY_AGGREGATE_ALIASES: Final[dict[str, str]] = {"sum": "SUM"}
LEGACY_QUANTIFIER_AGGREGATES: Final[dict[str, str]] = {"one": "SUM", "any": "ANY"}

#: legacy 兼容节点名（虚拟检查入口；与 ``graph_builder_service`` 的常量逐字一致，
#: 测试对账）。E3.4 的"旧图 vs 新图"节点比对要求名字必须相同。
LEGACY_CHECK_ROOTS: Final[dict[str, str]] = {
    "compare": "齐套性检查",
    "complete": "齐套性检查",
    "exist": "存在性检查",
    "stamp": "印章要求",
}

#: legacy ``tolerance_params`` 的键（旧链路按值域键组织容差；这里是 1:1 词汇适配）。
LEGACY_TOLERANCE_PARAM_KEYS: Final[dict[str, str]] = {
    "percent": "amount_percent",
    "days": "time_days",
}

#: 值域判定为"签章"时的值域名（MUST_STAMP 的判据，**替代** check_category）。
SIGNATURE_VALUE_TYPE: Final[str] = "signature"

# ============================================================================
# 映射指纹（改映射必升 COMPILER_VERSION；测试冻结字面量）
# ============================================================================


def _mapping_payload() -> dict[str, Any]:
    """参与指纹的映射数据（编译器"行为"的完整声明）。"""

    return {
        "compiler_version": COMPILER_VERSION,
        "plan_schema_version": PLAN_SCHEMA_VERSION,
        "primitive_by_operator": PRIMITIVE_BY_OPERATOR,
        "date_diff_shaped_primitives": DATE_DIFF_SHAPED_PRIMITIVES,
        "date_order_cmp": DATE_ORDER_CMP,
        "quantifier_primitives": QUANTIFIER_PRIMITIVES,
        "obligation_primitive": OBLIGATION_PRIMITIVE,
        "negated_operators": sorted(NEGATED_OPERATORS),
        "execution_primitives": EXECUTION_PRIMITIVES,
        "execution_order": EXECUTION_ORDER,
        "planner_by_hint": PLANNER_BY_HINT,
        "plan_hashed_fields": PLAN_HASHED_FIELDS,
        "plan_unhashed_fields": PLAN_UNHASHED_FIELDS,
        "node_fields": PLAN_NODE_FIELDS,
        "time_unit_days": TIME_UNIT_DAYS,
        "non_blocking_findings": NON_BLOCKING_FINDINGS,
        "blocking_finding_types": BLOCKING_FINDING_TYPES,
        "legacy_operator_aliases": LEGACY_OPERATOR_ALIASES,
        "legacy_date_operator_aliases": LEGACY_DATE_OPERATOR_ALIASES,
        "legacy_aggregate_aliases": LEGACY_AGGREGATE_ALIASES,
        "legacy_quantifier_aggregates": LEGACY_QUANTIFIER_AGGREGATES,
        "legacy_check_roots": LEGACY_CHECK_ROOTS,
        "legacy_tolerance_param_keys": LEGACY_TOLERANCE_PARAM_KEYS,
    }


#: 映射指纹：``sha256(canonical_json(全部映射表))``。冻结在测试里——改任何映射而不升
#: ``COMPILER_VERSION`` 会让冻结值对不上，从而强制"映射与版本同批变"。
MAPPING_FINGERPRINT: Final[str] = hashlib.sha256(
    canonical_json(_mapping_payload()).encode("utf-8")
).hexdigest()

# ============================================================================
# 计划节点与 Finding
# ============================================================================


@dataclass(frozen=True)
class PlanFinding:
    """计划级 Finding（纯数据；落库由 C4/C5 的 Finding 通道负责）。"""

    reason_code: str
    finding_type: str
    severity: str
    blocking: bool
    message: str
    target_kind: str = "candidate"
    target_ref: str = ""
    recommended_action: str = FINDING_RECOMMENDED_ACTION
    cluster_key: str = FINDING_CLUSTER_KEY
    details: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "reason_code": self.reason_code,
            "type": self.finding_type,
            "severity": self.severity,
            "blocking": self.blocking,
            "message": self.message,
            "target_kind": self.target_kind,
            "target_ref": self.target_ref,
            "recommended_action": self.recommended_action,
            "cluster_key": self.cluster_key,
            "details": _jsonable(dict(self.details)),
        }


@dataclass(frozen=True)
class PlanNode:
    """执行计划树的一个节点（§4 的 ``PlanNode``；``node_id`` 是**位置路径**）。"""

    node_id: str
    primitive: str
    negate: bool = False
    cmp: str | None = None
    aggregate: str | None = None
    selector: Mapping[str, Any] | None = None
    threshold: Any = None
    args: Mapping[str, Any] = field(default_factory=dict)
    aggregate_of: str | None = None
    unit: str | None = None
    currency: str | None = None
    value_type: str | None = None
    tolerance_ref: str | None = None
    children: tuple["PlanNode", ...] = ()

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "node_id": self.node_id,
            "primitive": self.primitive,
            "negate": bool(self.negate),
            "cmp": self.cmp,
            "aggregate": self.aggregate,
            "selector": _jsonable(dict(self.selector)) if self.selector else None,
            "threshold": _jsonable(self.threshold),
            "args": _jsonable(dict(self.args)),
            "aggregate_of": self.aggregate_of,
            "unit": self.unit,
            "currency": self.currency,
            "value_type": self.value_type,
            "tolerance_ref": self.tolerance_ref,
            "children": [child.as_dict() for child in self.children],
        }
        return {key: payload[key] for key in PLAN_NODE_FIELDS}

    def walk(self) -> tuple["PlanNode", ...]:
        """先序展开（含自身）；顺序确定，供直方图与节点计数使用。"""

        out: list[PlanNode] = [self]
        for child in self.children:
            out.extend(child.walk())
        return tuple(out)


@dataclass(frozen=True)
class ExecutionPlan:
    """一条规则的执行计划（不可变；``plan_hash`` 由 :func:`plan_hash` 计算）。"""

    plan_schema_version: str
    compiler_version: str
    status: str
    planner: str
    declared_route: str | None
    obligation: Mapping[str, Any]
    root: PlanNode | None
    deterministic_core: PlanNode | None
    adjudication: Mapping[str, Any] | None
    conditions: tuple[Mapping[str, Any], ...]
    exceptions: tuple[Mapping[str, Any], ...]
    execution_order: tuple[str, ...]
    quantifier: Mapping[str, Any]
    group: Mapping[str, Any] | None
    aggregate: Mapping[str, Any]
    selection: Mapping[str, Any]
    tolerance: Mapping[str, Any]
    normalization: tuple[Mapping[str, Any], ...]
    evidence_needs: tuple[Mapping[str, Any], ...]
    findings: tuple[PlanFinding, ...]
    legacy: Mapping[str, Any]
    source_refs: tuple[Mapping[str, Any], ...]

    # ---------- 派生视图 ----------

    @property
    def plan_hash(self) -> str:
        return plan_hash(self)

    @property
    def blocking_findings(self) -> tuple[PlanFinding, ...]:
        return tuple(item for item in self.findings if item.blocking)

    @property
    def root_primitive(self) -> str | None:
        return self.root.primitive if self.root is not None else None

    @property
    def node_count(self) -> int:
        return len(self.root.walk()) if self.root is not None else 0

    def primitive_histogram(self) -> dict[str, int]:
        """``{原语: 节点数}``（键排序；``root`` 为 None 时为空表）。"""

        counts: dict[str, int] = {}
        if self.root is None:
            return counts
        for node in self.root.walk():
            counts[node.primitive] = counts.get(node.primitive, 0) + 1
        return {key: counts[key] for key in sorted(counts)}

    def hashed_payload(self) -> dict[str, Any]:
        """只含 :data:`PLAN_HASHED_FIELDS` 的载荷（``plan_hash`` 的输入）。"""

        full = self.as_dict()
        return {key: full[key] for key in PLAN_HASHED_FIELDS}

    def as_dict(self) -> dict[str, Any]:
        """完整计划（哈希字段 + 诊断 / 兼容 / 出处），JSON 原生类型。"""

        return {
            "plan_schema_version": self.plan_schema_version,
            "compiler_version": self.compiler_version,
            "status": self.status,
            "planner": self.planner,
            "declared_route": self.declared_route,
            "obligation": _jsonable(dict(self.obligation)),
            "root": self.root.as_dict() if self.root is not None else None,
            "deterministic_core": (
                self.deterministic_core.as_dict() if self.deterministic_core is not None else None
            ),
            "adjudication": _jsonable(dict(self.adjudication)) if self.adjudication else None,
            "conditions": _jsonable([dict(item) for item in self.conditions]),
            "exceptions": _jsonable([dict(item) for item in self.exceptions]),
            "execution_order": list(self.execution_order),
            "quantifier": _jsonable(dict(self.quantifier)),
            "group": _jsonable(dict(self.group)) if self.group else None,
            "aggregate": _jsonable(dict(self.aggregate)),
            "selection": _jsonable(dict(self.selection)),
            "tolerance": _jsonable(dict(self.tolerance)),
            "normalization": _jsonable([dict(item) for item in self.normalization]),
            "evidence_needs": _jsonable([dict(item) for item in self.evidence_needs]),
            "findings": [item.as_dict() for item in self.findings],
            "legacy": _jsonable(dict(self.legacy)),
            "source_refs": _jsonable([dict(item) for item in self.source_refs]),
        }

    def as_row(self) -> dict[str, Any]:
        """``rule_execution_plans`` 的**内容列**取值（身份/外键/时间列由 C5 补）。

        刻意不含 ``content_hash``（那是修订内容的哈希，由发布侧提供，编译器不猜）。
        """

        return {
            "plan_schema_version": self.plan_schema_version,
            "compiler_version": self.compiler_version,
            "plan_hash": self.plan_hash,
            "status": self.status,
            "planner": self.planner,
            "root_primitive": self.root_primitive,
            "primitive_histogram": self.primitive_histogram(),
            "node_count": self.node_count,
            "plan": self.as_dict(),
            "compat": _jsonable(dict(self.legacy)),
            "findings": [item.as_dict() for item in self.findings],
        }


# ============================================================================
# 计划哈希 / 统计（Q7：三层可重放；Q2b：版本级统计）
# ============================================================================


def plan_hash(plan: ExecutionPlan) -> str:
    """``sha256(canonical_json(计划哈希字段))``（同输入 ⇒ 同哈希，跨进程稳定）。"""

    return hashlib.sha256(
        canonical_json(plan.hashed_payload()).encode("utf-8")
    ).hexdigest()


def plan_census(plans: Sequence[ExecutionPlan] | Any) -> dict[str, Any]:
    """一批计划的**确定性**统计（Q8：run 侧与 publish 侧对账用同一口径）。

    只依赖计划内容（``plan_hash`` / 状态 / 路由 / 原语 / Finding 原因码），**不含**
    规则身份、uuid、时间戳——因此"同一批 AST 编译两次"必然相等。
    """

    items = list(plans)
    statuses: dict[str, int] = {}
    planners: dict[str, int] = {}
    primitives: dict[str, int] = {}
    reasons: dict[str, int] = {}
    hashes: list[str] = []
    for plan in items:
        statuses[plan.status] = statuses.get(plan.status, 0) + 1
        planners[plan.planner] = planners.get(plan.planner, 0) + 1
        for primitive, count in plan.primitive_histogram().items():
            primitives[primitive] = primitives.get(primitive, 0) + count
        for finding in plan.findings:
            reasons[finding.reason_code] = reasons.get(finding.reason_code, 0) + 1
        hashes.append(plan.plan_hash)
    return {
        "plan_total": len(items),
        "status_counts": {key: statuses[key] for key in sorted(statuses)},
        "planner_counts": {key: planners[key] for key in sorted(planners)},
        "primitive_counts": {key: primitives[key] for key in sorted(primitives)},
        "finding_counts": {key: reasons[key] for key in sorted(reasons)},
        "plan_hashes": sorted(hashes),
    }


def plan_set_hash(plans: Sequence[ExecutionPlan] | Any) -> str:
    """一批计划整体的内容哈希（进 ``RuleSetVersion.stats['plan_set_hash']``）。"""

    return hashlib.sha256(canonical_json(plan_census(plans)).encode("utf-8")).hexdigest()


# ============================================================================
# 输入侧小工具（纯函数；敌意输入一律不抛）
# ============================================================================


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _sequence(value: Any) -> list[Any]:
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float, Decimal))


def _decimal(value: Any) -> Decimal | None:
    """数值 → ``Decimal``（``float`` 走 ``str`` 以免二进制误差进入计划）。"""

    if not _is_number(value):
        return None
    try:
        result = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError):  # pragma: no cover - Decimal(str) 已覆盖
        return None
    return result if result.is_finite() else None


def _json_number(value: Decimal) -> Any:
    """``Decimal`` → JSON 原生数值（整除给 ``int``，否则 ``float``）。"""

    if value == value.to_integral_value():
        return int(value)
    return float(value)


class _Unsafe:
    """非 JSON 原生值的哨兵（计划必须能被 JSONB 无损存取）。"""

    __slots__ = ()


_UNSAFE = _Unsafe()


def _json_safe(value: Any, *, depth: int = 0) -> Any:
    """把值收敛成 JSON 原生类型；不可收敛的值返回 :data:`_UNSAFE`。

    覆盖：``None`` / ``bool`` / ``int`` / ``float`` / ``Decimal`` / ``str`` / 序列 / 映射。
    **不**对未知类型调 ``str()``（``str(obj)`` 带内存地址 ⇒ 破坏可重放）。
    """

    if depth > 8:
        return _UNSAFE
    if value is None or isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return _UNSAFE
        return value
    if isinstance(value, Decimal):
        return _json_number(value) if value.is_finite() else _UNSAFE
    if isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
        if isinstance(value, (set, frozenset)):
            items = sorted(items, key=lambda item: canonical_json(_json_safe(item)))
        out: list[Any] = []
        for item in items:
            safe = _json_safe(item, depth=depth + 1)
            if safe is _UNSAFE:
                return _UNSAFE
            out.append(safe)
        return out
    if isinstance(value, Mapping):
        out_map: dict[str, Any] = {}
        for key in sorted(value.keys(), key=lambda item: str(item)):
            if not isinstance(key, str):
                return _UNSAFE
            safe = _json_safe(value[key], depth=depth + 1)
            if safe is _UNSAFE:
                return _UNSAFE
            out_map[key] = safe
        return out_map
    return _UNSAFE


def _jsonable(value: Any) -> Any:
    """``as_dict`` 用的收敛器：``_UNSAFE`` → ``None``（不抛）。"""

    safe = _json_safe(value)
    return None if safe is _UNSAFE else safe


def _bind_target(
    findings: Sequence[PlanFinding], target_ref: str
) -> tuple[PlanFinding, ...]:
    """把 AST 的 ``atomic_id`` 绑成 Finding 的目标引用（``findings`` 不参与哈希）。"""

    if not target_ref:
        return tuple(findings)
    return tuple(replace(item, target_ref=target_ref) for item in findings)


def _finding(reason_code: str, message: str, **details: Any) -> PlanFinding:
    """按词表构造 Finding（未登记码 = 阻塞 + 兜底类型，绝不 KeyError）。"""

    non_blocking = NON_BLOCKING_FINDINGS.get(reason_code)
    if non_blocking is not None:
        finding_type, severity = non_blocking
        blocking = False
    else:
        finding_type = BLOCKING_FINDING_TYPES.get(reason_code, FINDING_TYPE_DEFAULT)
        severity = "error"
        blocking = True
    return PlanFinding(
        reason_code=reason_code,
        finding_type=finding_type,
        severity=severity,
        blocking=blocking,
        message=message,
        details={key: value for key, value in details.items() if value is not None},
    )


# ============================================================================
# 值域 / 侧 / 条款 / 需求
# ============================================================================


def _side_descriptor(
    raw: Any, *, currency: str | None, spec: OperatorSpec | None
) -> dict[str, Any]:
    """一侧的**解析结果**（``doc_type`` 按已登记 1:1 别名归一为 ``object_type``）。

    ``value_type`` / ``value_type_source`` 来自 :func:`resolve_side_type` 的文档化顺序
    （声明 → 单位 → 聚合 → 字面量 → 币种 → 算子施加 → 未知），**不查字段名**。
    """

    side = _mapping(raw)
    resolved = resolve_side_type(side if side else None, currency=currency, operator=spec)
    out: dict[str, Any] = {}
    object_type = _text(side.get("object_type")) or _text(side.get("doc_type"))
    if object_type:
        out["object_type"] = object_type
    for key in ("field", "role", "aggregate"):
        value = _text(side.get(key))
        if value:
            out[key] = value
    if "literal" in side:
        literal = _json_safe(side.get("literal"))
        if literal is not _UNSAFE:
            out["literal"] = literal
    if resolved.unit:
        out["unit"] = resolved.unit
    if resolved.currency:
        out["currency"] = resolved.currency
    out["value_type"] = resolved.value_type
    out["value_type_source"] = resolved.source
    return out


def _side_present(side: Mapping[str, Any]) -> bool:
    return bool(side.get("object_type") or side.get("field") or "literal" in side)


def _clause_descriptors(raw: Any, *, kind: str) -> tuple[tuple[dict[str, Any], ...], bool]:
    """条款（condition / exceptions）→ 计划内的求值描述。

    返回 ``(descriptors, has_unevaluable)``。``evaluable`` 的判据是**条款里是否真有**
    ``field`` + ``value``（:data:`CLAUSE_CRITERION_KEYS`），而不是"条款出现在哪个字段"——
    canonical AST 目前只有 ``text``，因此本轮恒为不可求值（登记给 E5）。
    """

    descriptors: list[dict[str, Any]] = []
    has_unevaluable = False
    for index, item in enumerate(_clause_items(raw)):
        clause = _mapping(item)
        text = _text(clause.get("text"))
        field = _text(clause.get("field"))
        value = clause.get("value")
        structured = bool(field) and value is not None
        has_unevaluable = has_unevaluable or not structured
        descriptor: dict[str, Any] = {
            "index": index,
            "kind": kind,
            "text": text,
            "structured": structured,
            "evaluable": structured,
            "invalid": not clause,
        }
        if field:
            descriptor["field"] = field
        if value is not None:
            descriptor["value"] = _jsonable(value)
        operator = _text(clause.get("operator"))
        if operator:
            descriptor["operator"] = operator
        refs = _source_refs(clause.get("source_refs"))
        if refs:
            descriptor["source_refs"] = list(refs)
        descriptors.append(descriptor)
    return tuple(descriptors), has_unevaluable


def _clause_items(raw: Any) -> list[Any]:
    """条款输入归一（镜像旧链路 ``_clause_list`` 的宽容口径，但只认结构化输入）。"""

    if raw is None or raw == "" or raw == [] or raw == {}:
        return []
    if isinstance(raw, Mapping):
        return [raw]
    if isinstance(raw, str):
        return [{"text": raw}]
    if isinstance(raw, (list, tuple)):
        return list(raw)
    return [{"unsupported": type(raw).__name__}]


def _source_refs(raw: Any) -> tuple[dict[str, Any], ...]:
    """``source_refs`` 只保留 compiler 契约的 6 个键（``source_key`` 是 legacy 专有词）。"""

    out: list[dict[str, Any]] = []
    for item in _sequence(raw):
        ref = _mapping(item)
        if not ref:
            continue
        kept = {
            key: _jsonable(ref[key]) for key in COMPILER_SOURCE_REF_KEYS if ref.get(key) is not None
        }
        if kept:
            out.append(kept)
    return tuple(out)


def _evidence_needs(raw: Any) -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]]:
    """``evidence_requirements`` → ``(有效需求, 未解析需求)``。

    未解析 = 没有 ``object_type`` 或没有 ``field``（对应 E2.1 的
    ``e21_warn_evidence_requirement_unmapped``）⇒ 非阻塞
    ``e31_evidence_plan_unresolved`` Finding（第 8 条的登记义务，line 670）。
    """

    resolved: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    for index, item in enumerate(_sequence(raw)):
        need = _mapping(item)
        if not need:
            unresolved.append({"index": index, "reason": "evidence_requirement_not_mapping"})
            continue
        object_type = _text(need.get("object_type")) or _text(need.get("doc_type"))
        field_name = _text(need.get("field"))
        entry: dict[str, Any] = {"index": index}
        for key in EVIDENCE_NEED_KEYS:
            value = _text(need.get(key))
            if value:
                entry[key] = value
        if object_type:
            entry["object_type"] = object_type
        entry["resolved"] = bool(object_type and field_name)
        if entry["resolved"]:
            resolved.append(entry)
        else:
            unresolved.append({**entry, "reason": "evidence_requirement_unmapped"})
    return tuple(resolved), tuple(unresolved)


# ============================================================================
# 容差归一（Q3：编译器完成，绝不使用字段名关键词）
# ============================================================================


def _normalize_tolerance(
    raw: Any,
    *,
    spec: OperatorSpec | None,
    unit: str | None,
) -> dict[str, Any]:
    """容差归一化结果（``axis`` / ``percent`` / ``days`` / ``ignored``）。"""

    base: dict[str, Any] = {
        "present": False,
        "valid": True,
        "ignored": False,
        "type": None,
        "value": None,
        "axis": "none",
        "percent": None,
        "days": None,
        "unit": unit,
        "ref": None,
    }
    if raw is None:
        return base
    if not isinstance(raw, Mapping):
        return {**base, "present": True, "valid": False, "ignored": True, "axis": "invalid"}
    tolerance_type = _text(raw.get("type"))
    value = _decimal(raw.get("value"))
    if tolerance_type not in TOLERANCE_TYPES or value is None or value < 0:
        return {
            **base,
            "present": True,
            "valid": False,
            "ignored": True,
            "axis": "invalid",
            "type": tolerance_type,
        }
    if tolerance_type == "relative" and value > 1:
        return {
            **base,
            "present": True,
            "valid": False,
            "ignored": True,
            "axis": "invalid",
            "type": tolerance_type,
        }
    ignored = spec is None or not spec.consumes_tolerance
    normalized: dict[str, Any] = {
        **base,
        "present": True,
        "type": tolerance_type,
        "value": _json_number(value),
        "ignored": ignored,
        "ref": None if ignored else "t1",
    }
    if ignored:
        normalized["axis"] = "ignored"
        return normalized
    if tolerance_type == "relative":
        # 对齐旧链路 amount_percent 的口径（0.05 ⇒ 5）
        normalized["axis"] = "percent"
        normalized["percent"] = _json_number(value * 100)
        return normalized
    declared_unit = _text(raw.get("unit")) or unit
    if declared_unit in TIME_UNITS:
        normalized["axis"] = "days"
        normalized["unit"] = declared_unit
        factor = TIME_UNIT_DAYS.get(declared_unit)
        normalized["days"] = _json_number(value * factor) if factor is not None else None
        return normalized
    normalized["axis"] = "value+unit" if declared_unit else "value"
    normalized["unit"] = declared_unit
    return normalized


# ============================================================================
# 计划节点构造
# ============================================================================


def _node(
    node_id: str,
    primitive: str,
    *,
    negate: bool = False,
    cmp: str | None = None,
    aggregate: str | None = None,
    selector: Mapping[str, Any] | None = None,
    threshold: Any = None,
    args: Mapping[str, Any] | None = None,
    aggregate_of: str | None = None,
    unit: str | None = None,
    currency: str | None = None,
    value_type: str | None = None,
    tolerance_ref: str | None = None,
    children: Sequence[PlanNode] = (),
) -> PlanNode:
    return PlanNode(
        node_id=node_id,
        primitive=primitive,
        negate=negate,
        cmp=cmp,
        aggregate=aggregate,
        selector=selector,
        threshold=_jsonable(threshold),
        args=_jsonable(dict(args or {})),
        aggregate_of=aggregate_of,
        unit=unit,
        currency=currency,
        value_type=value_type,
        tolerance_ref=tolerance_ref,
        children=tuple(children),
    )


def _cmp_of(operator: str, primitive: str) -> str | None:
    """节点的比较方向：比较原语即自身；容差比较 / 日期差按算子定方向。"""

    if primitive in COMPARISON_PRIMITIVES:
        return primitive
    if primitive == "within_tolerance":
        return "eq"
    if primitive == "date_diff" or primitive in DATE_ORDER_CMP:
        return DATE_ORDER_CMP.get(operator)
    return None


# ============================================================================
# legacy 兼容视图（Q6 / R1：可表达才产边；不可表达标 false 且不产边）
# ============================================================================


def _legacy_node_name(doc_type: str | None, field_name: str | None, aggregate: str | None) -> str:
    """旧链路的字段节点名 ``文件类型.字段名[|SUM|ANY|ALL]``（``graph_builder`` 同口径）。"""

    name = f"{doc_type or ''}.{field_name or ''}"
    if aggregate:
        name = f"{name}|{aggregate}"
    return name


def _legacy_operator_alias(
    operator: str, *, subject_type: str | None, object_type: str | None
) -> tuple[str | None, dict[str, Any] | None]:
    """canonical 算子 → legacy 中文算子（日期值域走日期细化表）。"""

    is_date = (
        subject_type in LEGACY_DATE_VALUE_TYPES or object_type in LEGACY_DATE_VALUE_TYPES
    )
    if is_date and operator in LEGACY_DATE_OPERATOR_ALIASES:
        return LEGACY_DATE_OPERATOR_ALIASES[operator], {
            "canonical": operator,
            "legacy": LEGACY_DATE_OPERATOR_ALIASES[operator],
            "reason": "date_value_type",
        }
    alias = LEGACY_OPERATOR_ALIASES.get(operator)
    if alias is None:
        return None, None
    return alias, {"canonical": operator, "legacy": alias, "reason": "registered_alias"}


def _legacy_tolerance(
    tolerance: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None, str | None]:
    """容差 → legacy 属性（``(标量/参数片段, tolerance_params, 不可表达原因)``）。"""

    if not tolerance.get("present") or tolerance.get("ignored") or not tolerance.get("valid"):
        return {}, None, None
    axis = tolerance.get("axis")
    if axis == "percent":
        # 百分比进 tolerance_params.amount_percent（旧链路按它判 pct）；标量保持 0，
        # 避免"非金额字段按绝对容差"的隐式宽松（宁可更严，不可假过）。
        return {"tolerance": 0}, {"amount_percent": tolerance.get("percent")}, None
    if axis == "days":
        days = tolerance.get("days")
        if days is None:
            return {"tolerance": 0}, None, "tolerance_time_unit_not_expressible"
        return {"tolerance": 0}, {"time_days": days}, None
    if axis in ("value", "value+unit"):
        return {"tolerance": tolerance.get("value") or 0}, None, None
    return {}, None, None


def _legacy_aggregate(
    *, quantifier: str, aggregate: Mapping[str, Any]
) -> tuple[str | None, str | None]:
    """legacy 聚合属性（``(值, 不可表达原因)``）。

    旧链路只认 ``SUM`` / ``ANY`` / ``ALL``；canonical 的 ``count`` / ``avg`` / ``min`` /
    ``max`` 无对应（旧引擎按求和算，语义不符 ⇒ 不可表达）。
    """

    name = aggregate.get("name")
    if name not in (None, "sum"):
        return None, "aggregate_not_expressible"
    if quantifier == "any":
        return LEGACY_QUANTIFIER_AGGREGATES["any"], None
    if name == "sum":
        return LEGACY_AGGREGATE_ALIASES["sum"], None
    return None, None


#: legacy **不可表达**原因码闭集（E3.4 / Q4：`"有解释"`的机械判据之一）。
#: 来源 = :func:`_legacy_expressibility` 的全部返回分支；`legacy_expressible=false` 的
#: 计划**必定**带其中一条（且只带这一条作为首因）。
LEGACY_SKIP_REASONS: frozenset[str] = frozenset(
    {
        "plan_not_executable",
        "semantic_plan_not_expressible",
        "multi_witness_all_not_expressible",
        "at_least_quantifier_not_expressible",
        "any_of_options_not_expressible",
        "unknown_quantifier_not_expressible",
        "operator_not_expressible",
        "field_pair_not_expressible",
        "aggregate_not_expressible",
        "evidence_target_unresolved",
        "requirement_target_missing",
        "obligation_not_expressible",
    }
)

#: legacy **可表达但降级**（advisory）原因码闭集：边仍然产出，只是语义有损。
#: 来源 = :func:`_legacy_blocks` / :func:`_legacy_tolerance` / :func:`_legacy_aggregate`
#: 的 skipped 分支；这些**不阻断**门禁，但进 ``diffs`` 的 advisory 明细。
LEGACY_ADVISORY_REASONS: frozenset[str] = frozenset(
    {
        "check_category_omitted",
        "condition_unstructured",
        "exception_unevaluable",
        "tolerance_time_unit_not_expressible",
        "no_legacy_edge_for_shape",
    }
)

#: 全部 legacy 原因码（不可表达 ∪ 降级）；``"有解释"`` 的白名单就是它。
LEGACY_REASON_CODES: frozenset[str] = LEGACY_SKIP_REASONS | LEGACY_ADVISORY_REASONS


def _legacy_expressibility(
    *,
    status: str,
    planner: str,
    root: PlanNode | None,
    quantifier: str,
    option_count: int,
    operator: str,
    obligation: str,
    aggregate: Mapping[str, Any],
    subject: Mapping[str, Any],
    obj: Mapping[str, Any],
    needs: Sequence[Mapping[str, Any]],
    needs_unresolved: Sequence[Mapping[str, Any]],
    alias: str | None,
) -> tuple[bool, str | None]:
    """判断这条计划能否被旧图谱引擎真实表达（``(可表达, 不可表达原因)``）。"""

    if status == "non_executable" or root is None:
        return False, "plan_not_executable"
    if planner == PLANNER_SEMANTIC or root.primitive == "semantic":
        return False, "semantic_plan_not_expressible"
    if quantifier == "all":
        # 多证人 all：旧链路的 MUST_EXIST 是"任一单据具备即通过"，语义不符
        return False, "multi_witness_all_not_expressible"
    if quantifier == "at_least":
        return False, "at_least_quantifier_not_expressible"
    if quantifier == "any" and option_count > 1:
        # "任一备选满足"无法用"每条 MUST_EXIST 都必须满足"表达（会变成过严）
        return False, "any_of_options_not_expressible"
    if quantifier not in ("one", "any"):
        return False, "unknown_quantifier_not_expressible"
    if obligation == "compare":
        if alias is None:
            return False, "operator_not_expressible"
        if not _text(subject.get("field")) or not _text(obj.get("field")):
            # 旧链路的 COMPARE_TO 两端都必须是 文件类型.字段名
            return False, "field_pair_not_expressible"
        if aggregate.get("name") not in (None, "sum"):
            return False, "aggregate_not_expressible"
        return True, None
    if obligation in ("require", "exist", "complete"):
        if needs_unresolved:
            return False, "evidence_target_unresolved"
        if not needs and not _text(subject.get("object_type")):
            return False, "requirement_target_missing"
        return True, None
    return False, "obligation_not_expressible"


def _legacy_blocks(
    *,
    statement: str | None,
    obligation: str,
    operator: str,
    subject: Mapping[str, Any],
    obj: Mapping[str, Any],
    needs: Sequence[Mapping[str, Any]],
    needs_unresolved: Sequence[Mapping[str, Any]],
    tolerance: Mapping[str, Any],
    aggregate: Mapping[str, Any],
    quantifier: str,
    conditions: Sequence[Mapping[str, Any]],
    exceptions: Sequence[Mapping[str, Any]],
    condition_unstructured: bool,
    exception_unevaluable: bool,
    signature: bool,
    planner: str,
    status: str,
    root: PlanNode | None,
    alias: str | None,
    alias_meta: Mapping[str, Any] | None,
    option_count: int,
) -> dict[str, Any]:
    """构造 ``plan['legacy']``（Q6 的兼容视图；运行时身份由投影器注入）。"""

    skipped: list[dict[str, Any]] = []
    expressible, reason = _legacy_expressibility(
        status=status,
        planner=planner,
        root=root,
        quantifier=quantifier,
        option_count=option_count,
        operator=operator,
        obligation=obligation,
        aggregate=aggregate,
        subject=subject,
        obj=obj,
        needs=needs,
        needs_unresolved=needs_unresolved,
        alias=alias,
    )
    if not expressible:
        skipped.append({"reason": reason, "detail": "plan is not expressible in the legacy graph"})
        return {
            "legacy_expressible": False,
            "legacy_edges": [],
            "skipped": skipped,
            "operator_alias": dict(alias_meta) if alias_meta else None,
        }

    tolerance_attrs, tolerance_params, tolerance_skip = _legacy_tolerance(tolerance)
    if tolerance_skip:
        skipped.append({"reason": tolerance_skip, "detail": "tolerance degraded to strict"})
    if condition_unstructured:
        skipped.append(
            {"reason": "condition_unstructured", "detail": "legacy pre-check returns unknown"}
        )
    if exception_unevaluable:
        skipped.append(
            {"reason": "exception_unevaluable", "detail": "legacy exemption needs manual review"}
        )
    skipped.append(
        {
            "reason": "check_category_omitted",
            "detail": "category is not a fact source (E2.7/E3.1 ruling)",
        }
    )

    common_attrs: dict[str, Any] = {
        "rule_id": None,  # 占位：投影器注入 rule_key
        "rule_text": statement,
    }
    condition_payload = _legacy_clause_payload(conditions)
    exception_list = _legacy_clause_list(exceptions)

    edges: list[dict[str, Any]] = []
    if obligation == "compare":
        src_doc = _text(subject.get("object_type"))
        tgt_doc = _text(obj.get("object_type"))
        src_field = _text(subject.get("field"))
        tgt_field = _text(obj.get("field"))
        legacy_aggregate, aggregate_reason = _legacy_aggregate(
            quantifier=quantifier,
            aggregate=aggregate,
        )
        if aggregate_reason:
            skipped.append({"reason": aggregate_reason, "detail": "aggregate not expressible"})
            return {
                "legacy_expressible": False,
                "legacy_edges": [],
                "skipped": skipped,
                "operator_alias": dict(alias_meta) if alias_meta else None,
            }
        src_name = _legacy_node_name(src_doc, src_field, legacy_aggregate)
        tgt_name = _legacy_node_name(tgt_doc, tgt_field, legacy_aggregate)
        rel_attrs: dict[str, Any] = {
            **common_attrs,
            "doc_type": src_doc,
            "operator": alias,
            "condition": condition_payload,
            "exceptions": exception_list,
            **tolerance_attrs,
            "layer": "execution",
        }
        if tolerance_params:
            rel_attrs["tolerance_params"] = tolerance_params
        if legacy_aggregate:
            rel_attrs["aggregate"] = legacy_aggregate
        for key in ("currency", "unit"):
            value = subject.get(key) if key == "currency" else (subject.get("unit") or obj.get("unit"))
            if value:
                rel_attrs[key] = value
        edges.append(
            {
                "type": LEGACY_REL_COMPARE,
                "source": src_name,
                "target": tgt_name,
                "attributes": rel_attrs,
                "source_node": _legacy_field_node(
                    src_doc, src_field, legacy_aggregate, subject, tolerance_attrs, tolerance_params
                ),
                "target_node": _legacy_field_node(
                    tgt_doc, tgt_field, legacy_aggregate, obj, tolerance_attrs, tolerance_params
                ),
            }
        )
    elif obligation in ("require", "exist", "complete"):
        doc_types: list[str] = []
        if obligation == "complete":
            if _text(subject.get("object_type")):
                doc_types.append(str(subject["object_type"]))
            for need in needs:
                doc_type = _text(need.get("object_type"))
                if doc_type and doc_type not in doc_types:
                    doc_types.append(doc_type)
            root_name = LEGACY_CHECK_ROOTS["complete"]
            for doc_type in doc_types:
                edges.append(
                    {
                        "type": LEGACY_REL_REQUIRED,
                        "source": root_name,
                        "target": doc_type,
                        "attributes": {
                            **common_attrs,
                            "doc_type": doc_type,
                            "layer": "execution",
                        },
                        "source_node": {
                            "type": "CheckRoot",
                            "attributes": {"rule_id": None, "layer": "ontology"},
                        },
                        "target_node": {
                            "type": "RequiredDoc",
                            "attributes": {
                                "doc_type": doc_type,
                                "rule_id": None,
                                "layer": "ontology",
                            },
                        },
                    }
                )
        elif signature:
            # 值域判定（object.value_type == "signature"）⇒ 印章要求；**不**看 check_category
            stamp_types = [str(subject["object_type"])] if _text(subject.get("object_type")) else []
            for need in needs:
                doc_type = _text(need.get("object_type"))
                if doc_type and doc_type not in stamp_types:
                    stamp_types.append(doc_type)
            stamp_root = LEGACY_CHECK_ROOTS["stamp"]
            for doc_type in stamp_types:
                edges.append(
                    {
                        "type": LEGACY_REL_STAMP,
                        "source": doc_type,
                        "target": stamp_root,
                        "attributes": {
                            **common_attrs,
                            "doc_type": doc_type,
                            "layer": "execution",
                        },
                        "source_node": {
                            "type": "StampRequirement",
                            "attributes": {
                                "doc_type": doc_type,
                                "rule_id": None,
                                "layer": "ontology",
                            },
                        },
                        "target_node": {
                            "type": "CheckRoot",
                            "attributes": {"rule_id": None, "layer": "ontology"},
                        },
                    }
                )
        else:
            exist_root = LEGACY_CHECK_ROOTS["exist"]
            for need in needs:
                doc_type = _text(need.get("object_type"))
                field_name = _text(need.get("field"))
                if not doc_type or not field_name:
                    continue
                target = _legacy_node_name(doc_type, field_name, None)
                rel_attrs = {
                    **common_attrs,
                    "doc_type": doc_type,
                    "condition": condition_payload,
                    "exceptions": exception_list,
                    "layer": "execution",
                }
                if tolerance_params:
                    rel_attrs["tolerance_params"] = tolerance_params
                edges.append(
                    {
                        "type": LEGACY_REL_EXIST,
                        "source": exist_root,
                        "target": target,
                        "attributes": rel_attrs,
                        "source_node": {
                            "type": "CheckRoot",
                            "attributes": {"rule_id": None, "layer": "ontology"},
                        },
                        "target_node": {
                            "type": "Field",
                            "attributes": {
                                "doc_type": doc_type,
                                "field": field_name,
                                "rule_id": None,
                                "layer": "ontology",
                            },
                        },
                    }
                )

    if not edges:
        skipped.append(
            {"reason": "no_legacy_edge_for_shape", "detail": "no legacy consumer for this shape"}
        )
    return {
        "legacy_expressible": bool(edges),
        "legacy_edges": edges,
        "skipped": skipped,
        "operator_alias": dict(alias_meta) if alias_meta else None,
    }


def _legacy_field_node(
    doc_type: str | None,
    field_name: str | None,
    legacy_aggregate: str | None,
    side: Mapping[str, Any],
    tolerance_attrs: Mapping[str, Any],
    tolerance_params: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """旧链路的字段节点（``_convert_structured_rule`` 同口径；身份由投影器注入）。"""

    attributes: dict[str, Any] = {
        "doc_type": doc_type,
        "field": field_name,
        "rule_id": None,
        "layer": "ontology",
    }
    if legacy_aggregate:
        attributes["aggregate"] = legacy_aggregate
    for key in ("role", "currency", "unit"):
        value = side.get(key)
        if value:
            attributes[key] = value
    if tolerance_params:
        attributes["tolerance_params"] = dict(tolerance_params)
    attributes["tolerance"] = tolerance_attrs.get("tolerance", 0) or 0
    return {"type": "Field", "attributes": attributes}


def _legacy_clause_payload(clauses: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """条款 → 旧链路的 ``condition`` 形状（``{text, field, operator, value}`` 取首条）。"""

    for clause in clauses:
        if clause.get("evaluable"):
            payload: dict[str, Any] = {}
            for key in ("field", "operator", "value", "text"):
                if clause.get(key) is not None:
                    payload[key] = clause[key]
            return payload or None
    for clause in clauses:
        text = clause.get("text")
        if text:
            return {"text": text}
    return None


def _legacy_clause_list(clauses: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for clause in clauses:
        payload: dict[str, Any] = {}
        for key in ("field", "operator", "value", "text"):
            if clause.get(key) is not None:
                payload[key] = clause[key]
        if payload:
            out.append(payload)
    return out


# ============================================================================
# 主入口
# ============================================================================


def compile_execution_plan(ast: Any) -> ExecutionPlan:
    """Canonical AST → 执行计划（**纯函数**：无 DB / LLM / 随机 / 时钟 / 环境）。

    流程：形状与算子校验（阻塞 ⇒ ``non_executable`` + 无 ``root``）→ 侧/条款/需求/容差
    解析 → 计划树 → 路由与状态 → legacy 兼容视图。任何输入都不抛异常（敌意输入落
    ``non_executable`` + Finding）。
    """

    findings: list[PlanFinding] = []
    if not isinstance(ast, Mapping):
        findings.append(
            _finding("e31_ast_not_mapping", "plan input is not a mapping", value=type(ast).__name__)
        )
        return _empty_plan(findings=findings)

    target_ref = _text(ast.get("atomic_id")) or ""

    # ---------- ① 形状与算子 ----------
    raw_hint = _text(ast.get("execution_hint"))
    declared_route = PLANNER_BY_HINT.get(raw_hint) if raw_hint in EXECUTION_HINTS else None
    if declared_route is None:
        findings.append(
            _finding(
                "e31_execution_hint_invalid",
                "execution_hint is missing or not in the registry",
                value=raw_hint,
            )
        )

    raw_obligation = _text(ast.get("obligation"))
    obligation = raw_obligation if raw_obligation in OBLIGATIONS else None
    if obligation is None:
        findings.append(
            _finding(
                "e31_obligation_unmappable",
                "obligation is missing or not in the registry",
                value=raw_obligation,
            )
        )

    raw_operator = _text(ast.get("operator"))
    spec = operator_spec(raw_operator)
    operator = raw_operator if spec is not None and raw_operator in OPERATORS else None
    if operator is None:
        findings.append(
            _finding(
                "e31_operator_unmappable",
                "operator is missing or not in the registry",
                value=raw_operator,
            )
        )
    elif obligation is not None:
        allowed = OBLIGATION_ALLOWED_OPERATORS.get(obligation, frozenset())
        if operator not in allowed:
            findings.append(
                _finding(
                    "e31_operator_not_allowed_for_obligation",
                    "operator is not allowed for this obligation",
                    operator=operator,
                    obligation=obligation,
                )
            )

    # ---------- ② 词表：量词 / 分组 / 聚合 ----------
    raw_quantifier = ast.get("quantifier")
    if raw_quantifier is None:
        quantifier, quantifier_valid = "one", True
    else:
        declared_quantifier = _text(raw_quantifier)
        quantifier_valid = declared_quantifier in QUANTIFIERS
        quantifier = declared_quantifier if quantifier_valid else "one"
    if not quantifier_valid:
        findings.append(
            _finding(
                "e31_quantifier_operator_mismatch",
                "quantifier is not in the registry",
                value=str(raw_quantifier),
            )
        )

    raw_at_least_n = ast.get("at_least_n")
    at_least_n = (
        int(raw_at_least_n)
        if isinstance(raw_at_least_n, int) and not isinstance(raw_at_least_n, bool)
        else None
    )
    if quantifier == "at_least":
        if at_least_n is None or at_least_n < 1:
            findings.append(
                _finding(
                    "e31_at_least_n_invalid",
                    "at_least_n must be a positive integer for the at_least quantifier",
                    value=str(raw_at_least_n),
                )
            )
    elif at_least_n is not None:
        findings.append(
            _finding(
                "e31_at_least_n_invalid",
                "at_least_n is only allowed with the at_least quantifier",
                value=str(raw_at_least_n),
            )
        )

    group_id = _text(ast.get("group_id"))
    group_kind = _text(ast.get("group_kind"))
    if (group_id is None) != (group_kind is None):
        findings.append(
            _finding(
                "e31_group_link_incomplete",
                "group_id and group_kind must appear together",
                group_id=group_id,
                group_kind=group_kind,
            )
        )
        group_id = None
        group_kind = None
    if group_kind is None and quantifier in ("any", "at_least"):
        findings.append(
            _finding(
                "e31_group_link_incomplete",
                "combination quantifiers must be expressed by a rule group",
                quantifier=quantifier,
            )
        )
    if group_kind is not None:
        allowed_quantifiers = GROUP_KIND_QUANTIFIERS.get(group_kind, frozenset())
        if quantifier not in allowed_quantifiers:
            findings.append(
                _finding(
                    "e31_quantifier_operator_mismatch",
                    "group kind and quantifier disagree",
                    group_kind=group_kind,
                    quantifier=quantifier,
                )
            )
    group = (
        {"group_id": group_id, "kind": group_kind, "logic": GROUP_KIND_TO_LOGIC.get(group_kind)}
        if group_kind is not None
        else None
    )

    # ---------- ③ 侧 / 条款 / 需求 ----------
    raw_currency = _text(ast.get("currency"))
    raw_unit = _text(ast.get("unit"))
    subject = _side_descriptor(ast.get("subject"), currency=raw_currency, spec=spec)
    obj = _side_descriptor(ast.get("object"), currency=raw_currency, spec=spec)
    if not _side_present(subject):
        findings.append(
            _finding("e31_subject_ref_missing", "subject side is missing or unusable")
        )
    if obligation == "compare" and not _side_present(obj):
        findings.append(
            _finding("e31_object_side_missing", "compare needs an object side or literal")
        )

    conditions, condition_unstructured = _clause_descriptors(ast.get("condition"), kind="condition")
    exceptions, exception_unevaluable = _clause_descriptors(ast.get("exceptions"), kind="exception")
    if condition_unstructured:
        findings.append(
            _finding(
                "e31_condition_unstructured",
                "condition has no machine evaluable criterion",
                count=len(conditions),
            )
        )
    if exception_unevaluable:
        findings.append(
            _finding(
                "e31_exception_unevaluable",
                "exception has no machine evaluable criterion",
                count=len(exceptions),
            )
        )

    needs, needs_unresolved = _evidence_needs(ast.get("evidence_requirements"))
    if needs_unresolved:
        findings.append(
            _finding(
                "e31_evidence_plan_unresolved",
                "evidence requirement has no resolvable target",
                count=len(needs_unresolved),
            )
        )
    if obligation in ("require", "exist", "complete") and not needs and not needs_unresolved:
        findings.append(
            _finding(
                "e31_evidence_requirements_missing",
                "requirement obligation needs at least one evidence requirement",
                obligation=obligation,
            )
        )

    if ast.get("legacy_uncompiled") is True:
        findings.append(
            _finding(
                "e31_legacy_uncompiled",
                "legacy rule has no compiled structure to plan",
            )
        )

    # ---------- ④ 容差 / 归一 / 聚合 ----------
    tolerance = _normalize_tolerance(
        ast.get("tolerance"),
        spec=spec,
        unit=raw_unit or _text(obj.get("unit")) or _text(subject.get("unit")),
    )
    aggregate_name = None
    aggregate_source = None
    if spec is not None and spec.aggregate is not None:
        aggregate_name = spec.aggregate
        aggregate_source = "operator"
    else:
        declared_aggregate = _text(ast.get("aggregate")) or _text(subject.get("aggregate"))
        if declared_aggregate:
            aggregate_name = declared_aggregate
            aggregate_source = "ast" if _text(ast.get("aggregate")) else "side"
    aggregate = {
        "name": aggregate_name,
        "source": aggregate_source,
        "of": "subject" if aggregate_name else None,
        "threshold": (
            at_least_n
            if quantifier == "at_least" and at_least_n is not None
            else (obj.get("literal") if _is_number(obj.get("literal")) else None)
        ),
    }
    normalization = _normalization_declarations(subject=subject, obj=obj, spec=spec)

    # ---------- ⑤ 计划树 ----------
    root = _build_root(
        ast=ast,
        obligation=obligation,
        operator=operator,
        spec=spec,
        subject=subject,
        obj=obj,
        needs=needs,
        tolerance=tolerance,
        aggregate=aggregate,
        quantifier=quantifier,
        at_least_n=at_least_n,
        needs_unresolved=needs_unresolved,
        ast_unit=raw_unit,
    )

    # ---------- ⑥ 路由与状态 ----------
    planner = declared_route or PLANNER_DETERMINISTIC
    route_downgraded = False
    if (
        declared_route == PLANNER_DETERMINISTIC
        and root is not None
        and root.primitive == "semantic"
    ):
        planner = PLANNER_SEMANTIC
        route_downgraded = True
    if declared_route in (PLANNER_SEMANTIC, PLANNER_HYBRID):
        findings.append(
            _finding(
                "e31_plan_semantic_route",
                "declared route is semantic; plan carries an adjudication block",
                route=declared_route,
            )
        )
    if route_downgraded:
        findings.append(
            _finding(
                "e31_route_downgraded",
                "declared deterministic route carries a semantic root primitive",
                declared_route=declared_route,
                planner=planner,
            )
        )

    blocking = [item for item in findings if item.blocking]
    if root is None and not blocking:
        # Q4 的双条件（"没有 root" ⟺ non_executable）必须机械成立：形状没被映射到任何
        # 规则时也要有阻塞原因，否则会静默产出"可编译但没有计划"的假象。
        blocking = [
            _finding(
                "e31_operator_unmappable",
                "no mapping rule for this AST shape",
                obligation=obligation,
                operator=operator,
            )
        ]
        findings.append(blocking[0])

    if blocking:
        status = "non_executable"
        root = None
        deterministic_core = None
        adjudication = None
    else:
        semantic_root = root is not None and root.primitive == "semantic"
        needs_adjudication = (
            semantic_root
            or declared_route in (PLANNER_SEMANTIC, PLANNER_HYBRID)
            or condition_unstructured
            or exception_unevaluable
        )
        status = "downgraded_semantic" if needs_adjudication else "compiled"
        deterministic_core = root if (needs_adjudication and not semantic_root) else None
        adjudication = (
            _adjudication_block(
                mode=(
                    "llm_judgement"
                    if semantic_root
                    else ("llm_assisted" if declared_route == PLANNER_HYBRID else "llm_condition")
                ),
                ast=ast,
                conditions=conditions,
                exceptions=exceptions,
                subject=subject,
                obj=obj,
                deterministic_core=deterministic_core,
            )
            if needs_adjudication
            else None
        )

    # ---------- ⑦ legacy 兼容视图 ----------
    alias, alias_meta = (None, None)
    if operator is not None and obligation == "compare":
        alias, alias_meta = _legacy_operator_alias(
            operator,
            subject_type=subject.get("value_type"),
            object_type=obj.get("value_type"),
        )
    option_count = _option_count(obj, needs)
    legacy = _legacy_blocks(
        statement=_text(ast.get("statement")),
        obligation=obligation or "",
        operator=operator or "",
        subject=subject,
        obj=obj,
        needs=needs,
        needs_unresolved=needs_unresolved,
        tolerance=tolerance,
        aggregate=aggregate,
        quantifier=quantifier,
        conditions=conditions,
        exceptions=exceptions,
        condition_unstructured=condition_unstructured,
        exception_unevaluable=exception_unevaluable,
        signature=obj.get("value_type") == SIGNATURE_VALUE_TYPE,
        planner=planner,
        status=status,
        root=root,
        alias=alias,
        alias_meta=alias_meta,
        option_count=option_count,
    )
    return ExecutionPlan(
        plan_schema_version=PLAN_SCHEMA_VERSION,
        compiler_version=COMPILER_VERSION,
        status=status,
        planner=planner,
        declared_route=declared_route,
        obligation={
            "name": obligation,
            "operator": operator,
            "primitive": OBLIGATION_PRIMITIVE.get(obligation or ""),
            "legacy_uncompiled": ast.get("legacy_uncompiled") is True,
        },
        root=root,
        deterministic_core=deterministic_core,
        adjudication=adjudication,
        conditions=conditions,
        exceptions=exceptions,
        execution_order=EXECUTION_ORDER,
        quantifier={
            "kind": quantifier,
            "declared": raw_quantifier if isinstance(raw_quantifier, str) else quantifier,
            "primitive": QUANTIFIER_PRIMITIVES.get(quantifier, "first"),
            "at_least_n": at_least_n if quantifier == "at_least" else None,
            "threshold": at_least_n if quantifier == "at_least" else None,
        },
        group=group,
        aggregate=aggregate,
        selection={"subject": subject, "object": obj if _side_present(obj) else None},
        tolerance=tolerance,
        normalization=normalization,
        evidence_needs=needs,
        findings=_bind_target(findings, target_ref),
        legacy=legacy,
        source_refs=_source_refs(ast.get("source_refs")),
    )


def _option_count(obj: Mapping[str, Any], needs: Sequence[Mapping[str, Any]]) -> int:
    """可选项个数（``object.literal`` 列表长度，否则证据需求条数）。"""

    literal = obj.get("literal")
    if isinstance(literal, list):
        return len(literal)
    return len(needs)


def _normalization_declarations(
    *, subject: Mapping[str, Any], obj: Mapping[str, Any], spec: OperatorSpec | None
) -> tuple[dict[str, Any], ...]:
    """``currency`` / ``unit`` 归一化**声明**（Q3：不查汇率表、不做单位换算）。"""

    out: list[dict[str, Any]] = []
    for side_name, side in (("subject", subject), ("object", obj)):
        currency = _text(side.get("currency"))
        if currency:
            out.append(
                {
                    "kind": "currency",
                    "side": side_name,
                    "currency": currency,
                    "mode": NORMALIZATION_MODE,
                }
            )
        unit = _text(side.get("unit"))
        if unit:
            out.append(
                {"kind": "unit", "side": side_name, "unit": unit, "mode": NORMALIZATION_MODE}
            )
    if spec is not None and spec.requires_same_currency:
        out.append(
            {
                "kind": "currency_equality",
                "sides": ["subject", "object"],
                "mode": NORMALIZATION_MODE,
            }
        )
    return tuple(sorted(out, key=lambda item: canonical_json(item)))


def _adjudication_block(
    *,
    mode: str,
    ast: Mapping[str, Any],
    conditions: Sequence[Mapping[str, Any]],
    exceptions: Sequence[Mapping[str, Any]],
    subject: Mapping[str, Any],
    obj: Mapping[str, Any],
    deterministic_core: PlanNode | None,
) -> dict[str, Any]:
    """语义 / 混合计划的裁决块（Q5 的 E5 接口；本轮只产出，不执行）。"""

    unstructured = [
        {"kind": clause["kind"], "index": clause["index"], "text": clause.get("text")}
        for clause in (*conditions, *exceptions)
        if not clause.get("evaluable")
    ]
    return {
        "mode": mode,
        "ask": {
            "statement": _text(ast.get("statement")),
            "subject": _jsonable(dict(subject)),
            "object": _jsonable(dict(obj)) if _side_present(obj) else None,
        },
        "unstructured_clauses": unstructured,
        "subject_ref": "root.args.subject" if subject else None,
        "object_ref": "root.args.object" if obj else None,
        "authoritative": False,
        "core_authoritative": deterministic_core is not None,
    }


def _build_root(
    *,
    ast: Mapping[str, Any],
    obligation: str | None,
    operator: str | None,
    spec: OperatorSpec | None,
    subject: Mapping[str, Any],
    obj: Mapping[str, Any],
    ast_unit: str | None,
    needs: Sequence[Mapping[str, Any]],
    tolerance: Mapping[str, Any],
    aggregate: Mapping[str, Any],
    quantifier: str,
    at_least_n: int | None,
    needs_unresolved: Sequence[Mapping[str, Any]],
) -> PlanNode | None:
    """计划树（``root``）；形状没有映射规则时返回 ``None``（⇒ non_executable）。"""

    if obligation is None or operator is None or spec is None:
        return None
    primitive = PRIMITIVE_BY_OPERATOR.get(operator)
    if primitive is None or primitive not in EXECUTION_PRIMITIVES:
        return None
    tolerance_ref = tolerance.get("ref") if tolerance.get("present") else None

    # 顶层 ``unit`` 不参与值域推导（E2.1 的 ``resolve_side_type`` 只吃 side.unit），
    # 但作为"这条比较的单位声明"传播到节点 / 容差 / 兼容边。
    unit = ast_unit or _text(subject.get("unit")) or _text(obj.get("unit"))
    if (
        operator in DATE_DIFF_SHAPED_PRIMITIVES
        and unit in TIME_UNITS
        and tolerance.get("present")
        and not tolerance.get("ignored")
    ):
        primitive = DATE_DIFF_SHAPED_PRIMITIVES[operator]

    selector: dict[str, Any] | None = None
    if obligation == "complete":
        selector = {"kind": "complete", "subject": _jsonable(dict(subject))}
    elif quantifier == "at_least":
        selector = {
            "kind": "at_least",
            "at_least_n": at_least_n,
            "options": _jsonable(obj.get("literal")) if isinstance(obj.get("literal"), list) else None,
        }

    args: dict[str, Any] = {}
    if _side_present(subject):
        args["subject"] = _jsonable(dict(subject))
    if _side_present(obj):
        if "literal" in obj and not _text(obj.get("field")):
            # 字面量操作数：值进 args.literal，单位/值域在节点属性上（§4 的 args 三态）
            args["literal"] = _jsonable(obj.get("literal"))
        else:
            args["object"] = _jsonable(dict(obj))

    def child_nodes(parent_id: str) -> tuple[PlanNode, ...]:
        children: list[PlanNode] = []
        for position, need in enumerate(needs, start=1):
            child_primitive = "absent" if operator == "absent" else "exists"
            child_args = {"object": _jsonable(dict(need))}
            children.append(
                _node(
                    f"{parent_id}.{position}",
                    child_primitive,
                    negate=operator == "absent",
                    args=child_args,
                    unit=_text(need.get("unit")),
                    currency=None,
                    value_type=_text(need.get("value_type")),
                    tolerance_ref=None,
                )
            )
            if len(children) + 1 >= MAX_PLAN_NODES:
                break
        return tuple(children)

    root = _node(
        "n1",
        primitive,
        negate=operator in NEGATED_OPERATORS,
        cmp=_cmp_of(operator, primitive),
        aggregate=aggregate.get("name") if primitive in COMPARISON_PRIMITIVES else None,
        selector=selector,
        threshold=aggregate.get("threshold") if primitive in COMPARISON_PRIMITIVES else None,
        args=args,
        aggregate_of=aggregate.get("of") if primitive in COMPARISON_PRIMITIVES else None,
        unit=unit,
        currency=_text(subject.get("currency")) or _text(obj.get("currency")),
        value_type=subject.get("value_type"),
        tolerance_ref=tolerance_ref,
        children=child_nodes("n1"),
    )
    return root


def _empty_plan(*, findings: Sequence[PlanFinding]) -> ExecutionPlan:
    """非映射输入的降级计划（``non_executable``；不抛异常）。"""

    return ExecutionPlan(
        plan_schema_version=PLAN_SCHEMA_VERSION,
        compiler_version=COMPILER_VERSION,
        status="non_executable",
        planner=PLANNER_DETERMINISTIC,
        declared_route=None,
        obligation={
            "name": None,
            "operator": None,
            "primitive": None,
            "legacy_uncompiled": False,
        },
        root=None,
        deterministic_core=None,
        adjudication=None,
        conditions=(),
        exceptions=(),
        execution_order=EXECUTION_ORDER,
        quantifier={
            "kind": "one",
            "declared": "one",
            "primitive": "first",
            "at_least_n": None,
            "threshold": None,
        },
        group=None,
        aggregate={"name": None, "source": None, "of": None, "threshold": None},
        selection={"subject": None, "object": None},
        tolerance={
            "present": False,
            "valid": True,
            "ignored": False,
            "type": None,
            "value": None,
            "axis": "none",
            "percent": None,
            "days": None,
            "unit": None,
            "ref": None,
        },
        normalization=(),
        evidence_needs=(),
        findings=_bind_target(findings, ""),
        legacy={
            "legacy_expressible": False,
            "legacy_edges": [],
            "skipped": [{"reason": "plan_not_executable", "detail": "input is not a mapping"}],
            "operator_alias": None,
        },
        source_refs=(),
    )


__all__ = [
    "BLOCKING_FINDING_TYPES",
    "BLOCKING_REASON_CODES",
    "CLAUSE_CRITERION_KEYS",
    "CLAUSE_KINDS",
    "COMPARISON_PRIMITIVES",
    "COMPILER_SOURCE_REF_KEYS",
    "COMPILER_VERSION",
    "DATE_ORDER_CMP",
    "DATE_DIFF_SHAPED_PRIMITIVES",
    "EVIDENCE_NEED_KEYS",
    "EXECUTION_ORDER",
    "EXECUTION_PRIMITIVES",
    "EXECUTION_STATUSES",
    "FINDING_CLUSTER_KEY",
    "FINDING_REASON_CODES",
    "FINDING_RECOMMENDED_ACTION",
    "FINDING_TYPE_DEFAULT",
    "LEGACY_AGGREGATE_ALIASES",
    "LEGACY_ADVISORY_REASONS",
    "LEGACY_CHECK_ROOTS",
    "LEGACY_DATE_OPERATOR_ALIASES",
    "LEGACY_DATE_VALUE_TYPES",
    "LEGACY_OPERATOR_ALIASES",
    "LEGACY_QUANTIFIER_AGGREGATES",
    "LEGACY_REASON_CODES",
    "LEGACY_REL_COMPARE",
    "LEGACY_REL_EXIST",
    "LEGACY_REL_REQUIRED",
    "LEGACY_REL_STAMP",
    "LEGACY_REL_TYPES",
    "LEGACY_SKIP_REASONS",
    "LEGACY_TOLERANCE_PARAM_KEYS",
    "MAPPING_FINGERPRINT",
    "MAX_PLAN_NODES",
    "NEGATED_OPERATORS",
    "NON_BLOCKING_FINDINGS",
    "NORMALIZATION_MODE",
    "OBLIGATION_PRIMITIVE",
    "PLANNER_BY_HINT",
    "PLANNER_DETERMINISTIC",
    "PLANNER_HYBRID",
    "PLANNER_SEMANTIC",
    "PLAN_FIELDS",
    "PLAN_HASHED_FIELDS",
    "PLAN_NODE_ARG_KEYS",
    "PLAN_NODE_FIELDS",
    "PLAN_SCHEMA_VERSION",
    "PLAN_UNHASHED_FIELDS",
    "PRIMITIVE_BY_OPERATOR",
    "QUANTIFIER_PRIMITIVES",
    "SIGNATURE_VALUE_TYPE",
    "TIME_UNIT_DAYS",
    "ExecutionPlan",
    "PlanFinding",
    "PlanNode",
    "compile_execution_plan",
    "plan_census",
    "plan_hash",
    "plan_set_hash",
]
