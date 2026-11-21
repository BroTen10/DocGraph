# -*- coding: utf-8 -*-
"""``app.rule_ir``：Canonical Rule AST v2 的**唯一结构契约**（Task E2.1）。

这是一个**纯库**包（只 import stdlib），提供四组东西：

- :mod:`app.rule_ir.schema`：27 键白名单、结构词表、值域代数、子键闭集与形态正则；
- :mod:`app.rule_ir.canonicalize`：``canonical_json``（自 ``services.rule_lifecycle_hash``
  搬迁，那里再导出同一对象）、``canonicalize_ast``、``structural_signature``；
- :mod:`app.rule_ir.operators`：49 个算子的 registry、算子族、类型相容矩阵与
  ``resolve_side_type`` 推导（E2.1 / C2）；
- :mod:`app.rule_ir.validators`：领域中立校验器（``validate_ast`` / ``validate_batch``，
  E2.1 / C3）——**不含任何贸易 / 报销 / 客户 / 单据名称等业务字面量**。

它取代 ``check_category`` 分派：E2.3（编译编排）、E2.5（去重冲突）、E3.1（执行计划编译）
都只依赖本包，因此本包**不得** import ``app.*``，否则会成环。

**``source_refs`` 的硬契约（下游必须遵守）**：

- **compiler 只写** ``source | block | text_sha256 | artifact_id | run_id | chunk_index``；
- ``source_key`` 是 **legacy 专有词**（E1.3/E1.4 投影的规则定位键）。
  :func:`app.rule_ir.schema.is_legacy_projection` 以 ``provenance.origin`` **优先**判定：
  origin 可识别时以它为准（``compiler`` 即 compiler，不看 ``source_refs``）；只有 origin
  缺失或不可识别时才回落到 ``source_key``。compiler 产物若写 ``source_key``，会被判成
  legacy 兼容输入并触发降级判定——**E2.3 必须按本契约书写**。
"""

from __future__ import annotations

from .canonicalize import (
    INPUT_ALIASES,
    SIGNATURE_FIELDS,
    canonical_json,
    canonicalize_ast,
    structural_signature,
)
from .operators import (
    AGGREGATE_COMPARISON_OPERATORS,
    ANY_VALUE_TYPES,
    COMPLETENESS_OPERATORS,
    DATE_ORDER_OPERATORS,
    EQUALITY_OPERATORS,
    EXISTENCE_OPERATORS,
    MEMBERSHIP_OPERATORS,
    OBLIGATION_ALLOWED_OPERATORS,
    OPERATOR_FAMILIES,
    OPERATOR_SPECS,
    OPERATORS,
    OPERATORS_BY_FAMILY,
    ORDERED_COMPARISON_OPERATORS,
    PRIMITIVE_OPERATORS,
    SEMANTIC_OPERATORS,
    TOLERANCE_COMPARISON_OPERATORS,
    OperatorSpec,
    ResolvedSideType,
    operator_spec,
    resolve_side_type,
    types_compatible,
)
from .validators import (
    GROUP_KIND_QUANTIFIERS,
    STRICT_IN_LEGACY,
    BatchValidationReport,
    ValidationIssue,
    ValidationReport,
    validate_ast,
    validate_batch,
)
from .schema import (
    AGGREGATES,
    AST_SCHEMA_VERSION,
    CLAUSE_KEYS,
    COLLECTION_VALUE_TYPES,
    COMPARABLE_TYPE_GROUPS,
    COMPILER_ATOMIC_ID_RE,
    CURRENCY_RE,
    EQUALITY_VALUE_TYPES,
    EVIDENCE_REQUIREMENT_KEYS,
    EXECUTION_HINTS,
    GROUP_ID_RE,
    GROUP_KINDS,
    GROUP_KIND_TO_LOGIC,
    HASHED_AST_FIELDS,
    KNOWN_AST_FIELDS,
    LEGACY_ATOMIC_ID_RE,
    LEGACY_ORIGIN_PREFIX,
    MAX_INTENTS,
    MAX_STATEMENT_CHARS,
    NEED_ID_RE,
    OBLIGATIONS,
    ORDERABLE_VALUE_TYPES,
    ORDER_INSENSITIVE_AST_FIELDS,
    PROVENANCE_KEYS,
    PROVENANCE_ORIGINS,
    QUANTIFIERS,
    SHA256_RE,
    SIDE_KEYS,
    SOURCE_REF_KEYS,
    SUPPORTED_SCHEMA_VERSIONS,
    TIME_UNITS,
    TOLERANCE_TYPES,
    UNHASHED_AST_FIELDS,
    UNIT_RE,
    VALUE_TYPES,
    is_legacy_projection,
)

__all__ = [
    # schema
    "AGGREGATES",
    "AST_SCHEMA_VERSION",
    "CLAUSE_KEYS",
    "COLLECTION_VALUE_TYPES",
    "COMPARABLE_TYPE_GROUPS",
    "COMPILER_ATOMIC_ID_RE",
    "CURRENCY_RE",
    "EQUALITY_VALUE_TYPES",
    "EVIDENCE_REQUIREMENT_KEYS",
    "EXECUTION_HINTS",
    "GROUP_ID_RE",
    "GROUP_KINDS",
    "GROUP_KIND_TO_LOGIC",
    "HASHED_AST_FIELDS",
    "KNOWN_AST_FIELDS",
    "LEGACY_ATOMIC_ID_RE",
    "LEGACY_ORIGIN_PREFIX",
    "MAX_INTENTS",
    "MAX_STATEMENT_CHARS",
    "NEED_ID_RE",
    "OBLIGATIONS",
    "ORDERABLE_VALUE_TYPES",
    "ORDER_INSENSITIVE_AST_FIELDS",
    "PROVENANCE_KEYS",
    "PROVENANCE_ORIGINS",
    "QUANTIFIERS",
    "SHA256_RE",
    "SIDE_KEYS",
    "SOURCE_REF_KEYS",
    "SUPPORTED_SCHEMA_VERSIONS",
    "TIME_UNITS",
    "TOLERANCE_TYPES",
    "UNHASHED_AST_FIELDS",
    "UNIT_RE",
    "VALUE_TYPES",
    "is_legacy_projection",
    # canonicalize
    "INPUT_ALIASES",
    "SIGNATURE_FIELDS",
    "canonical_json",
    "canonicalize_ast",
    "structural_signature",
    # operators
    "AGGREGATE_COMPARISON_OPERATORS",
    "ANY_VALUE_TYPES",
    "COMPLETENESS_OPERATORS",
    "DATE_ORDER_OPERATORS",
    "EQUALITY_OPERATORS",
    "EXISTENCE_OPERATORS",
    "MEMBERSHIP_OPERATORS",
    "OBLIGATION_ALLOWED_OPERATORS",
    "OPERATOR_FAMILIES",
    "OPERATOR_SPECS",
    "OPERATORS",
    "OPERATORS_BY_FAMILY",
    "ORDERED_COMPARISON_OPERATORS",
    "PRIMITIVE_OPERATORS",
    "SEMANTIC_OPERATORS",
    "TOLERANCE_COMPARISON_OPERATORS",
    "OperatorSpec",
    "ResolvedSideType",
    "operator_spec",
    "resolve_side_type",
    "types_compatible",
    # validators
    "BatchValidationReport",
    "GROUP_KIND_QUANTIFIERS",
    "STRICT_IN_LEGACY",
    "ValidationIssue",
    "ValidationReport",
    "validate_ast",
    "validate_batch",
]
