# -*- coding: utf-8 -*-
"""Canonical Rule AST v2 的**结构契约**（Task E2.1）。

本模块是 rule_ir 的**常量与判定基座**，只有两件事：

1. **白名单**：AST v2 的 27 个顶层键（20 个参与哈希 + 7 个不参与），以及
   顺序不敏感字段。定义**唯一来源**在此；``services/rule_lifecycle_hash`` 再导出同一对象
   （E2.1 R1 的搬迁裁决）。
2. **词表**：义务 / 量词 / 组合语义 / 聚合 / 执行提示 / 出处 / 值域代数，以及各子结构的
   子键闭集与形态正则。

**领域中立**：这里只有"值域代数"（可否排序、可否等值、是不是集合、带不带单位币种）与
结构词表。具体字段属于哪个值域**不在代码里查表**，而由 AST 显式声明的 ``value_type``、
``currency`` / ``unit`` / ``aggregate`` 与算子语义推导（见 ``operators.resolve_side_type``），
或由 E2.6 本体解析补充。禁止把"贸易 / 报销 / 客户 / 单据名称"这类业务字面量写进本文件。

**依赖约束**：rule_ir 必须是**纯库**（只 import stdlib）；E2.3 / E2.5 / E3.1 会反向
import 本包，任何 ``app.*`` 依赖都会成环。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Final

# ============================================================================
# schema 版本与顶层键白名单
# ============================================================================

#: 规范化 AST 的 schema 版本（参与 AST 哈希；扩白名单必须同步升版）。
AST_SCHEMA_VERSION: Final[str] = "2.0"

#: 受支持的 schema 版本（compiler / legacy 输入都必须落在集合内）。
SUPPORTED_SCHEMA_VERSIONS: Final[tuple[str, ...]] = (AST_SCHEMA_VERSION,)

#: 参与哈希的 AST 顶层字段（有序，便于评审 diff）。
HASHED_AST_FIELDS: Final[tuple[str, ...]] = (
    "schema_version",
    "statement",
    "subject",
    "object",
    "obligation",
    "operator",
    "condition",
    "exceptions",
    "quantifier",
    "at_least_n",
    "aggregate",
    "currency",
    "unit",
    "tolerance",
    "evidence_requirements",
    "intents",
    "execution_hint",
    "group_id",
    "group_kind",
    "legacy_uncompiled",
)

#: 明确**不参与**哈希的字段（引用 / 出处 / 运行时来源）。
UNHASHED_AST_FIELDS: Final[tuple[str, ...]] = (
    "atomic_id",
    "source_refs",
    "provenance",
    "candidate_no",
    "run_id",
    "artifact_id",
    "metadata",
)

#: 顺序不敏感的 AST 字段（哈希前按元素 canonical 形式排序）。
ORDER_INSENSITIVE_AST_FIELDS: Final[tuple[str, ...]] = ("evidence_requirements",)

#: 全部合法顶层键（白名单外顶层键一律报错，不许静默忽略；R9：增删必须同步 schema_version）。
KNOWN_AST_FIELDS: Final[frozenset[str]] = frozenset(HASHED_AST_FIELDS) | frozenset(UNHASHED_AST_FIELDS)

# ============================================================================
# 结构词表（全部领域中立）
# ============================================================================

#: 主义务（标量 = 单主 obligation）。
OBLIGATIONS: Final[tuple[str, ...]] = (
    "compare",
    "require",
    "prohibit",
    "exist",
    "complete",
    "semantic",
)

#: 量词（缺省 ``one``）。
QUANTIFIERS: Final[tuple[str, ...]] = ("one", "all", "any", "at_least")

#: 组合语义（RuleGroup 的 kind）。
GROUP_KINDS: Final[tuple[str, ...]] = ("and", "or", "at_least")

#: 组合语义 → ``models.rule_lifecycle.GROUP_LOGICS`` 的逻辑值（全单射；由测试对账）。
GROUP_KIND_TO_LOGIC: Final[dict[str, str]] = {"and": "all", "or": "any", "at_least": "at_least"}

#: 聚合函数词表。
AGGREGATES: Final[tuple[str, ...]] = ("sum", "count", "avg", "min", "max")

#: 执行路径提示（每条规则必须恰好落在一种路径上）。
EXECUTION_HINTS: Final[tuple[str, ...]] = ("deterministic", "semantic", "hybrid")

#: 容差类型。
TOLERANCE_TYPES: Final[tuple[str, ...]] = ("absolute", "relative")

#: AST 出处（provenance.origin）的合法取值。
PROVENANCE_ORIGINS: Final[tuple[str, ...]] = (
    "compiler",
    "clause_map",
    "legacy_shadow_import",
    "legacy_backfill",
    "human",
    "import",
)

#: legacy 投影的 origin 前缀（``is_legacy_projection`` 的判定之一）。
LEGACY_ORIGIN_PREFIX: Final[str] = "legacy_"

# ============================================================================
# 值域代数（不是业务类型表）
# ============================================================================

#: 值域词表：描述"这类值能做什么运算"，与单据/字段名无关。
VALUE_TYPES: Final[tuple[str, ...]] = (
    "money",  # 带币种的金额
    "number",  # 无量纲数字
    "quantity",  # 带计量单位的数量
    "duration",  # 时间跨度
    "date",  # 日期（无时刻）
    "datetime",  # 日期时刻
    "text",  # 文本
    "identifier",  # 标识符（编号 / 单号）
    "boolean",  # 布尔
    "signature",  # 签章（存在性与身份，不可与金额比较）
    "entity_ref",  # 实体引用
    "collection",  # 集合（选项 / 单证清单）
    "count",  # 计数（聚合结果）
)

#: 可排序值域（有序比较算子的两侧）。
ORDERABLE_VALUE_TYPES: Final[frozenset[str]] = frozenset(
    {"money", "number", "quantity", "duration", "date", "datetime", "count"}
)

#: 可等值比较的值域（等值算子的两侧）。
EQUALITY_VALUE_TYPES: Final[frozenset[str]] = frozenset(
    {
        "money",
        "number",
        "quantity",
        "duration",
        "date",
        "datetime",
        "text",
        "identifier",
        "boolean",
        "signature",
        "entity_ref",
        "count",
    }
)

#: 集合类值域（成员 / 齐套算子的左侧）。
COLLECTION_VALUE_TYPES: Final[frozenset[str]] = frozenset({"collection", "count", "entity_ref"})

#: 时间单位（结构常量：值域推导用，不是业务关键词表）。
TIME_UNITS: Final[tuple[str, ...]] = (
    "second",
    "minute",
    "hour",
    "day",
    "week",
    "month",
    "quarter",
    "year",
)

#: 可互相比较的值域分组（同组内视为同类；其余"异类且都已解析"⇒ 类型不相容）。
COMPARABLE_TYPE_GROUPS: Final[tuple[frozenset[str], ...]] = (
    frozenset({"money", "number"}),  # 金额与无量纲数字
    frozenset({"date", "datetime"}),  # 时间点
)

# ============================================================================
# 子键闭集与形态
# ============================================================================

#: ``subject`` / ``object`` 的子键闭集（``object_type`` 为主键，``doc_type`` 是 legacy 别名）。
SIDE_KEYS: Final[frozenset[str]] = frozenset(
    {
        "object_type",
        "doc_type",
        "field",
        "role",
        "aggregate",
        "value_type",
        "literal",
        "unit",
        "currency",
    }
)

#: ``condition`` / ``exceptions`` 条目的子键闭集。
CLAUSE_KEYS: Final[frozenset[str]] = frozenset({"text", "source_refs", "need_ids"})

#: ``source_refs`` 条目的子键闭集（黄金集形状 ∪ E1.3 投影形状）。
SOURCE_REF_KEYS: Final[frozenset[str]] = frozenset(
    {"source", "block", "text_sha256", "artifact_id", "run_id", "source_key", "chunk_index"}
)

#: ``evidence_requirements`` 条目的子键闭集。
EVIDENCE_REQUIREMENT_KEYS: Final[frozenset[str]] = frozenset(
    {"need_id", "object_type", "doc_type", "field", "aggregate", "value_type", "unit"}
)

#: ``provenance`` 的子键闭集。
PROVENANCE_KEYS: Final[frozenset[str]] = frozenset({"origin", "task", "legacy"})

GROUP_ID_RE: Final[re.Pattern[str]] = re.compile(r"^group\.[a-z0-9_]+(\.[a-z0-9_]+)*$")
NEED_ID_RE: Final[re.Pattern[str]] = re.compile(r"^need\.[a-z0-9_]+(\.[a-z0-9_]+)*$")
CURRENCY_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z]{3}$")
UNIT_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z][A-Za-z0-9_./^-]{0,15}$")
SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
COMPILER_ATOMIC_ID_RE: Final[re.Pattern[str]] = re.compile(r"^atomic\..+$")
LEGACY_ATOMIC_ID_RE: Final[re.Pattern[str]] = re.compile(r"^legacy(\.\w+)*$")

#: statement 长度上限（超出只告警：statement 是给人看的原文摘要）。
MAX_STATEMENT_CHARS: Final[int] = 2000

#: intents 条数上限（本体/意图是数据，没有闭词表，只限规模）。
MAX_INTENTS: Final[int] = 32


# ============================================================================
# legacy 投影判定
# ============================================================================


def is_legacy_projection(ast: Any) -> bool:
    """判断 AST 是不是 E1.3/E1.4 投出来的 **legacy 兼容输入**。

    判定顺序（E2.1 审查修订：**origin 优先**）：

    1. ``provenance.origin`` 存在且在 :data:`PROVENANCE_ORIGINS` 内时**以它为准**：
       以 ``legacy_`` 开头 → ``True``；其余（``compiler`` / ``clause_map`` / ``human`` /
       ``import``）→ ``False``，**不再**回落到 ``source_key``；
    2. 只有 origin **缺失或不可识别**时，才回落到 ``source_refs[].source_key``
       （E1.3/E1.4 投影的规则定位键；**compiler 硬契约禁止写它**，见
       :mod:`app.rule_ir` 的模块文档）。

    这样 ``origin="compiler"`` 的产物即使误带 ``source_key`` 也不会被降级成 legacy
    （否则真正的 error 会被静默降级为 warning，而 legacy 专属判据又会误报硬契约错误）。

    非映射输入一律 ``False``（由 ``validate_ast`` 报 ``e21_ast_not_mapping``）。
    """

    if not isinstance(ast, Mapping):
        return False

    provenance = ast.get("provenance")
    origin = provenance.get("origin") if isinstance(provenance, Mapping) else None
    if isinstance(origin, str) and origin in PROVENANCE_ORIGINS:
        return origin.startswith(LEGACY_ORIGIN_PREFIX)

    source_refs = ast.get("source_refs")
    if isinstance(source_refs, (list, tuple)):
        for ref in source_refs:
            if isinstance(ref, Mapping) and ref.get("source_key"):
                return True
    return False


__all__ = [
    "AST_SCHEMA_VERSION",
    "SUPPORTED_SCHEMA_VERSIONS",
    "HASHED_AST_FIELDS",
    "UNHASHED_AST_FIELDS",
    "ORDER_INSENSITIVE_AST_FIELDS",
    "KNOWN_AST_FIELDS",
    "OBLIGATIONS",
    "QUANTIFIERS",
    "GROUP_KINDS",
    "GROUP_KIND_TO_LOGIC",
    "AGGREGATES",
    "EXECUTION_HINTS",
    "TOLERANCE_TYPES",
    "PROVENANCE_ORIGINS",
    "LEGACY_ORIGIN_PREFIX",
    "VALUE_TYPES",
    "ORDERABLE_VALUE_TYPES",
    "EQUALITY_VALUE_TYPES",
    "COLLECTION_VALUE_TYPES",
    "TIME_UNITS",
    "COMPARABLE_TYPE_GROUPS",
    "SIDE_KEYS",
    "CLAUSE_KEYS",
    "SOURCE_REF_KEYS",
    "EVIDENCE_REQUIREMENT_KEYS",
    "PROVENANCE_KEYS",
    "GROUP_ID_RE",
    "NEED_ID_RE",
    "CURRENCY_RE",
    "UNIT_RE",
    "SHA256_RE",
    "COMPILER_ATOMIC_ID_RE",
    "LEGACY_ATOMIC_ID_RE",
    "MAX_STATEMENT_CHARS",
    "MAX_INTENTS",
    "is_legacy_projection",
]
