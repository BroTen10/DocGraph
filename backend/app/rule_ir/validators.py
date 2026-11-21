# -*- coding: utf-8 -*-
"""领域中立的 AST 校验器（Task E2.1 / C3）。

**目标**：把 Task E2.1 的九条"领域中立验证"落成**可执行**校验，取代 ``check_category``
分派。校验器只认 AST 的结构与值域代数，**不认识任何业务**：

1. ``subject`` 必须存在且类型非空；
2. 单主 ``obligation``（标量六值之一）；
3. ``compare`` 两侧齐全 + 类型相容矩阵；
4. ``condition`` / ``exceptions`` 不丢原文来源；
5. ``any`` / ``at_least`` 的组合必须由 RuleGroup 表达；
6. ``operator`` 属于通用 registry 或显式 ``semantic``；
7. ``tolerance`` / ``currency`` / ``unit`` 类型合法；
8. ``evidence_requirements`` 形状合法且可映射到 subject/object/condition；
9. 每条规则保留可定位的 ``source_refs`` 与合法 ``provenance``。

**两条硬约束**：

- ``message`` 是**纯 ASCII 的静态句子**，业务值一律进 ``details``（占位符实参），
  这样"校验器不含贸易/报销/客户/单据字面量"可以被自动化守卫（见 ``tests/rule_ir``）；
- ``rule_id == 错误码``，形如 ``e21_[warn_]<area>_<problem>``，可直接作为
  ``Finding.reason_code``。

**mode 语义**（E2.1 计划 §4）：

- ``auto``：命中 :func:`app.rule_ir.schema.is_legacy_projection` 即按 legacy 判定；
- ``compiler``：严格判定（新产物必须收敛）；
- ``legacy``：**只对 legacy 投影生效**——对 compiler AST 传入 ``legacy`` 仍然严格判定，
  防止调用方把 LLM 产物降级；legacy 输入除硬契约（白名单 / 版本 / subject / 来源可定位 /
  出处合法）外，其余 error 以 ``e21_warn_`` 前缀同名降级为 warning，并由
  ``ValidationReport.requires_recompile`` 强制走 E2.3 重编译。

**依赖约束**：rule_ir 必须是纯库（只 import stdlib）。
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Final, Literal

from .canonicalize import canonical_json, structural_signature
from .operators import (
    OBLIGATION_ALLOWED_OPERATORS,
    OperatorSpec,
    operator_spec,
    resolve_side_type,
    types_compatible,
)
from .schema import (
    AGGREGATES,
    CLAUSE_KEYS,
    COMPILER_ATOMIC_ID_RE,
    CURRENCY_RE,
    EVIDENCE_REQUIREMENT_KEYS,
    EXECUTION_HINTS,
    GROUP_ID_RE,
    GROUP_KINDS,
    GROUP_KIND_TO_LOGIC,
    KNOWN_AST_FIELDS,
    LEGACY_ATOMIC_ID_RE,
    MAX_INTENTS,
    MAX_STATEMENT_CHARS,
    NEED_ID_RE,
    OBLIGATIONS,
    PROVENANCE_KEYS,
    PROVENANCE_ORIGINS,
    QUANTIFIERS,
    SHA256_RE,
    SIDE_KEYS,
    SOURCE_REF_KEYS,
    SUPPORTED_SCHEMA_VERSIONS,
    TOLERANCE_TYPES,
    UNIT_RE,
    VALUE_TYPES,
    is_legacy_projection,
)

Severity = Literal["error", "warning"]
Mode = Literal["auto", "compiler", "legacy"]
EffectiveMode = Literal["compiler", "legacy"]

#: 组合语义与量词的相容关系（``or`` 允许 ``at_least``：至少 N 项是"或"的强化）。
GROUP_KIND_QUANTIFIERS: Final[dict[str, frozenset[str]]] = {
    "and": frozenset({"all"}),
    "or": frozenset({"any", "at_least"}),
    "at_least": frozenset({"at_least"}),
}

#: 即使在 legacy 模式下也必须保持 error 的**硬契约**（兼容输入也不能丢的东西）：
#: 白名单 / 版本 / subject / 来源可定位 / 出处合法 / 元数据形态。
STRICT_IN_LEGACY: Final[frozenset[str]] = frozenset(
    {
        "e21_ast_not_mapping",
        "e21_unknown_top_level_key",
        "e21_schema_version_missing",
        "e21_schema_version_unsupported",
        "e21_subject_missing",
        "e21_subject_not_mapping",
        "e21_subject_type_missing",
        "e21_side_unknown_key",
        "e21_obligation_missing",
        "e21_source_refs_missing",
        "e21_source_refs_not_list",
        "e21_source_ref_not_mapping",
        "e21_source_ref_unknown_key",
        "e21_source_ref_unresolvable",
        "e21_provenance_not_mapping",
        "e21_provenance_origin_invalid",
        "e21_metadata_not_mapping",
        "e21_execution_hint_invalid",
        "e21_atomic_id_invalid",
    }
)

#: 必须有右侧（object）的算子族：这些算子本质上在比较两个东西。
_RIGHT_SIDE_FAMILIES: Final[frozenset[str]] = frozenset(
    {
        "ordered_comparison",
        "tolerance_comparison",
        "date_order",
        "equality",
        "membership",
        "completeness",
        "aggregate_comparison",
    }
)

# ============================================================================
# 报告结构
# ============================================================================


@dataclass(frozen=True)
class ValidationIssue:
    """一条校验结论（``rule_id`` 可直接作为 ``Finding.reason_code``）。"""

    rule_id: str
    severity: Severity
    field_path: str
    message: str
    details: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity,
            "field_path": self.field_path,
            "message": self.message,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class ValidationReport:
    """单条 AST 的校验报告。"""

    ast_id: str | None
    mode: EffectiveMode
    issues: tuple[ValidationIssue, ...]
    legacy_uncompiled: bool = False

    @property
    def ok(self) -> bool:
        return self.errors == 0

    @property
    def errors(self) -> int:
        return sum(1 for issue in self.issues if issue.severity == "error")

    @property
    def warnings(self) -> int:
        return sum(1 for issue in self.issues if issue.severity == "warning")

    @property
    def error_issues(self) -> tuple[ValidationIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == "error")

    @property
    def warning_issues(self) -> tuple[ValidationIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == "warning")

    @property
    def requires_recompile(self) -> bool:
        """是否必须经 E2.3 重编译才能作为可执行规则（E2.7 发布门，见 §2 的 ``legacy_uncompiled``）。

        legacy 投影一律为真：它们是**兼容输入**而不是事实源（字段名、need 形状、算子写法
        都可能不是 canonical 形态，且 ``doc_type`` 只是过渡别名）。
        """

        return bool(self.legacy_uncompiled) or self.mode == "legacy"

    def as_dict(self) -> dict[str, Any]:
        return {
            "ast_id": self.ast_id,
            "mode": self.mode,
            "ok": self.ok,
            "errors": self.errors,
            "warnings": self.warnings,
            "requires_recompile": self.requires_recompile,
            "issues": [issue.as_dict() for issue in self.issues],
        }


@dataclass(frozen=True)
class BatchValidationReport:
    """一批 AST 的校验报告（E2.3 契约：**必须收到同一 CompilationRun 的完整批次**）。"""

    mode: Mode
    reports: tuple[ValidationReport, ...]
    issues: tuple[ValidationIssue, ...] = ()

    @property
    def ok(self) -> bool:
        return self.errors == 0

    @property
    def errors(self) -> int:
        return sum(report.errors for report in self.reports) + sum(
            1 for issue in self.issues if issue.severity == "error"
        )

    @property
    def warnings(self) -> int:
        return sum(report.warnings for report in self.reports) + sum(
            1 for issue in self.issues if issue.severity == "warning"
        )

    @property
    def error_issues(self) -> tuple[ValidationIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == "error")

    @property
    def warning_issues(self) -> tuple[ValidationIssue, ...]:
        return tuple(issue for issue in self.issues if issue.severity == "warning")

    @property
    def requires_recompile(self) -> bool:
        return any(report.requires_recompile for report in self.reports)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "ok": self.ok,
            "errors": self.errors,
            "warnings": self.warnings,
            "requires_recompile": self.requires_recompile,
            "issues": [issue.as_dict() for issue in self.issues],
            "reports": [report.as_dict() for report in self.reports],
        }


# ============================================================================
# 内部检查器
# ============================================================================


class _Checker:
    """把结论收集与 legacy 降级收敛在一处（检查函数只负责"发现事实"）。"""

    def __init__(self, ast: Mapping[str, Any], mode: EffectiveMode) -> None:
        self.ast = ast
        self.mode = mode
        self.issues: list[ValidationIssue] = []

    def add(
        self,
        rule_id: str,
        field_path: str,
        message: str,
        **details: Any,
    ) -> None:
        severity: Severity = "warning" if rule_id.startswith("e21_warn_") else "error"
        if severity == "error" and self.mode == "legacy" and rule_id not in STRICT_IN_LEGACY:
            rule_id = _downgraded(rule_id)
            severity = "warning"
        self.issues.append(
            ValidationIssue(
                rule_id=rule_id,
                severity=severity,
                field_path=field_path,
                message=message,
                details={key: value for key, value in details.items() if value is not None},
            )
        )


def _downgraded(rule_id: str) -> str:
    """``e21_x`` → ``e21_warn_x``（legacy 兼容输入的机械降级，命名可预测）。"""

    return f"e21_warn_{rule_id[len('e21_'):]}"


def _text(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ""


def _side_type_name(side: Mapping[str, Any]) -> str:
    return _text(side.get("object_type")) or _text(side.get("doc_type"))


def _locatable_ref(ref: Mapping[str, Any]) -> bool:
    if _text(ref.get("source")) and _text(ref.get("block")):
        return True
    if _text(ref.get("source_key")):
        return True
    return bool(_text(ref.get("artifact_id")))


def _uuid_text(value: Any) -> bool:
    if isinstance(value, uuid.UUID):
        return True
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return False
    return True


def _is_finite_number(value: Any) -> bool:
    """数字是否有限（``inf`` / ``-inf`` / ``nan`` / ``Decimal("NaN")`` 一律不合格）。

    依据：AST 最终要落 PG jsonb 并参与内容哈希，而非有限浮点/小数会被
    ``canonical_json`` 直接拒（``ValueError``）——校验器不能"接受"一个无法落库的 AST。
    """

    if isinstance(value, Decimal):
        return value.is_finite()
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):  # pragma: no cover - 类型已在调用点收敛
        return False


# ============================================================================
# 各项检查
# ============================================================================


def _check_top_level(checker: _Checker) -> None:
    for key in checker.ast:
        if not isinstance(key, str) or key not in KNOWN_AST_FIELDS:
            checker.add(
                "e21_unknown_top_level_key",
                "$",
                "unknown top-level key",
                key=str(key),
            )


def _check_identity(checker: _Checker) -> None:
    ast = checker.ast

    version = ast.get("schema_version")
    if not _text(version):
        checker.add("e21_schema_version_missing", "$.schema_version", "schema version is missing")
    elif version not in SUPPORTED_SCHEMA_VERSIONS:
        checker.add(
            "e21_schema_version_unsupported",
            "$.schema_version",
            "schema version is not supported",
            value=str(version),
            supported=list(SUPPORTED_SCHEMA_VERSIONS),
        )

    statement = ast.get("statement")
    if not _text(statement):
        checker.add("e21_statement_missing", "$.statement", "statement is missing")
    elif len(str(statement)) > MAX_STATEMENT_CHARS:
        checker.add(
            "e21_warn_statement_too_long",
            "$.statement",
            "statement is longer than the soft limit",
            length=len(str(statement)),
            limit=MAX_STATEMENT_CHARS,
        )

    atomic_id = ast.get("atomic_id")
    if atomic_id is not None:
        pattern = LEGACY_ATOMIC_ID_RE if checker.mode == "legacy" else COMPILER_ATOMIC_ID_RE
        if not isinstance(atomic_id, str) or not pattern.match(atomic_id):
            checker.add(
                "e21_atomic_id_invalid",
                "$.atomic_id",
                "atomic id does not match the expected pattern",
                value=str(atomic_id),
                mode=checker.mode,
            )

    candidate_no = ast.get("candidate_no")
    if candidate_no is not None and (
        isinstance(candidate_no, bool) or not isinstance(candidate_no, int) or candidate_no < 1
    ):
        checker.add(
            "e21_candidate_no_invalid",
            "$.candidate_no",
            "candidate number must be a positive integer",
            value=str(candidate_no),
        )

    run_id = ast.get("run_id")
    if run_id is not None and not _uuid_text(run_id):
        checker.add("e21_run_id_invalid", "$.run_id", "run id must be a uuid")

    artifact_id = ast.get("artifact_id")
    if artifact_id is not None and not _uuid_text(artifact_id):
        checker.add("e21_artifact_id_invalid", "$.artifact_id", "artifact id must be a uuid")

    legacy_uncompiled = ast.get("legacy_uncompiled")
    if legacy_uncompiled is not None and not isinstance(legacy_uncompiled, bool):
        checker.add(
            "e21_legacy_uncompiled_invalid",
            "$.legacy_uncompiled",
            "legacy_uncompiled must be a boolean",
            value=str(legacy_uncompiled),
        )

    metadata = ast.get("metadata")
    if metadata is not None and not isinstance(metadata, Mapping):
        checker.add("e21_metadata_not_mapping", "$.metadata", "metadata must be a mapping")

    intents = ast.get("intents")
    if intents is not None:
        if not isinstance(intents, (list, tuple)):
            checker.add("e21_intents_invalid", "$.intents", "intents must be a list of strings")
        elif len(intents) > MAX_INTENTS:
            checker.add(
                "e21_intents_invalid",
                "$.intents",
                "too many intents",
                length=len(intents),
                limit=MAX_INTENTS,
            )
        else:
            for index, intent in enumerate(intents):
                if not _text(intent):
                    checker.add(
                        "e21_intents_invalid",
                        f"$.intents[{index}]",
                        "intent must be a non-empty string",
                    )


def _check_side(checker: _Checker, key: str, *, required: bool) -> Mapping[str, Any] | None:
    ast = checker.ast
    side = ast.get(key)
    if side is None:
        if required:
            rule_id = "e21_subject_missing" if key == "subject" else "e21_object_missing"
            message = "subject is missing" if key == "subject" else "object is missing"
            checker.add(rule_id, f"$.{key}", message)
        return None
    if not isinstance(side, Mapping):
        rule_id = "e21_subject_not_mapping" if key == "subject" else "e21_object_not_mapping"
        message = "subject must be a mapping" if key == "subject" else "object must be a mapping"
        checker.add(rule_id, f"$.{key}", message)
        return None

    for sub_key in side:
        if not isinstance(sub_key, str) or sub_key not in SIDE_KEYS:
            checker.add(
                "e21_side_unknown_key",
                f"$.{key}.{sub_key}",
                "unknown side key",
                key=str(sub_key),
                side=key,
            )

    if key == "subject" and not _side_type_name(side):
        checker.add(
            "e21_subject_type_missing",
            "$.subject",
            "subject has neither object_type nor doc_type",
        )

    if checker.mode == "compiler" and _text(side.get("doc_type")):
        checker.add(
            "e21_warn_legacy_doc_type_alias",
            f"$.{key}.doc_type",
            "doc_type is a legacy alias of object_type",
            side=key,
        )

    value_type = side.get("value_type")
    if value_type is not None and str(value_type) not in VALUE_TYPES:
        checker.add(
            "e21_side_value_type_invalid",
            f"$.{key}.value_type",
            "side value_type is not a known value domain",
            value=str(value_type),
        )

    aggregate = side.get("aggregate")
    if aggregate is not None and str(aggregate) not in AGGREGATES:
        checker.add(
            "e21_side_aggregate_invalid",
            f"$.{key}.aggregate",
            "side aggregate is not supported",
            value=str(aggregate),
        )

    side_currency = side.get("currency")
    if side_currency is not None and (
        not isinstance(side_currency, str) or not CURRENCY_RE.match(side_currency)
    ):
        checker.add(
            "e21_currency_invalid",
            f"$.{key}.currency",
            "currency must be a three letter code",
            value=str(side_currency),
        )

    side_unit = side.get("unit")
    if side_unit is not None and (not isinstance(side_unit, str) or not UNIT_RE.match(side_unit)):
        checker.add(
            "e21_unit_invalid",
            f"$.{key}.unit",
            "unit does not match the unit pattern",
            value=str(side_unit),
        )
    return side


def _check_subject_object(checker: _Checker) -> tuple[Mapping[str, Any] | None, Mapping[str, Any] | None]:
    subject = _check_side(checker, "subject", required=True)
    obligation = _text(checker.ast.get("obligation"))
    operator = _text(checker.ast.get("operator"))
    spec = operator_spec(operator) if operator else None
    object_required = obligation == "compare" or (
        spec is not None and spec.family in _RIGHT_SIDE_FAMILIES
    )
    obj = _check_side(checker, "object", required=object_required)
    return subject, obj


def _check_obligation(checker: _Checker) -> str:
    ast = checker.ast
    obligation = ast.get("obligation")
    if obligation is None or (isinstance(obligation, str) and not obligation.strip()):
        checker.add("e21_obligation_missing", "$.obligation", "obligation is missing")
        return ""
    if isinstance(obligation, (list, tuple)):
        if checker.mode == "legacy":
            checker.add(
                "e21_warn_legacy_multi_obligation",
                "$.obligation",
                "legacy rule carries more than one obligation",
                count=len(obligation),
            )
        else:
            checker.add(
                "e21_obligation_invalid",
                "$.obligation",
                "an atomic rule must carry exactly one primary obligation",
                value=[str(item) for item in obligation],
            )
        return ""
    if not isinstance(obligation, str) or obligation not in OBLIGATIONS:
        checker.add(
            "e21_obligation_invalid",
            "$.obligation",
            "obligation is not supported",
            value=str(obligation),
        )
        return ""
    return obligation


def _check_operator(checker: _Checker, obligation: str) -> OperatorSpec | None:
    ast = checker.ast
    raw = ast.get("operator")
    execution_hint = _text(ast.get("execution_hint"))

    if execution_hint not in EXECUTION_HINTS:
        checker.add(
            "e21_execution_hint_invalid",
            "$.execution_hint",
            "execution hint must be one of the declared routes",
            value=str(ast.get("execution_hint")),
        )

    operator = _text(raw)
    spec: OperatorSpec | None = None
    if not operator:
        if obligation == "semantic":
            spec = None
        else:
            checker.add("e21_operator_missing", "$.operator", "operator is missing")
    else:
        spec = operator_spec(operator)
        if spec is None:
            checker.add(
                "e21_operator_not_in_registry",
                "$.operator",
                "operator is not in the domain neutral registry",
                operator=operator,
            )

    if spec is not None and obligation:
        allowed = OBLIGATION_ALLOWED_OPERATORS.get(obligation)
        if allowed is not None and spec.name not in allowed:
            checker.add(
                "e21_operator_not_allowed_for_obligation",
                "$.operator",
                "operator is not allowed for this obligation",
                operator=spec.name,
                obligation=obligation,
            )

    if spec is not None and spec.name == "semantic":
        if obligation == "compare":
            checker.add(
                "e21_semantic_operator_on_compare",
                "$.operator",
                "a compare rule can not use the semantic operator",
            )
        if execution_hint == "deterministic":
            checker.add(
                "e21_semantic_operator_with_deterministic",
                "$.operator",
                "the semantic operator can not run on the deterministic route",
            )
    if obligation == "semantic" and execution_hint == "deterministic":
        checker.add(
            "e21_semantic_obligation_deterministic",
            "$.obligation",
            "a semantic obligation can not run on the deterministic route",
        )
    return spec


def _check_compare_sides(
    checker: _Checker,
    obligation: str,
    subject: Mapping[str, Any] | None,
    obj: Mapping[str, Any] | None,
) -> None:
    if obligation != "compare":
        return
    left_ok = subject is not None and bool(_text(subject.get("field")) or _text(subject.get("role")))
    if not left_ok:
        checker.add(
            "e21_compare_side_missing",
            "$.subject",
            "compare rule needs a subject field or role",
            side="subject",
        )
    right_ok = obj is not None and any(
        obj.get(key) not in (None, "", [], {}) for key in ("field", "literal", "object_type", "role")
    )
    if not right_ok:
        checker.add(
            "e21_compare_side_missing",
            "$.object",
            "compare rule needs an object side",
            side="object",
        )


def _check_types(
    checker: _Checker,
    spec: OperatorSpec | None,
    subject: Mapping[str, Any] | None,
    obj: Mapping[str, Any] | None,
) -> None:
    """类型相容矩阵（保守推导，见 E2.1 R4）。

    - 两侧都解析不出值域：``deterministic`` → error，否则 warning；
    - 单侧解析不出：warning（字段值域由 E2.6 本体解析补齐）；
    - 两侧都解析出且异类：error。
    """

    if spec is None or not spec.type_checked or subject is None or obj is None:
        return

    rule_currency = _text(checker.ast.get("currency")) or None
    left = resolve_side_type(subject, currency=rule_currency, operator=spec)
    right = resolve_side_type(obj, currency=rule_currency, operator=spec)
    execution_hint = _text(checker.ast.get("execution_hint"))

    if left.value_type is None and right.value_type is None:
        if execution_hint == "deterministic":
            checker.add(
                "e21_type_unknown_deterministic",
                "$.operator",
                "deterministic comparison has no resolvable operand types",
                operator=spec.name,
                subject_source=left.source,
                object_source=right.source,
            )
        else:
            checker.add(
                "e21_warn_value_type_unknown",
                "$.operator",
                "operand types are not resolvable yet",
                operator=spec.name,
            )
        return

    for side_name, resolved in (("subject", left), ("object", right)):
        if resolved.value_type is None:
            checker.add(
                "e21_warn_value_type_unknown",
                f"$.{side_name}",
                "operand type is not resolvable yet",
                side=side_name,
                source=resolved.source,
            )

    if left.value_type is None or right.value_type is None:
        return

    if spec.requires_same_type and not types_compatible(left.value_type, right.value_type):
        checker.add(
            "e21_type_incompatible",
            "$.operator",
            "operand value domains are incompatible",
            left_type=left.value_type,
            right_type=right.value_type,
            operator=spec.name,
            left_source=left.source,
            right_source=right.source,
        )
    if spec.left_types is not None and left.value_type not in spec.left_types:
        checker.add(
            "e21_type_incompatible",
            "$.subject",
            "subject value domain is not allowed for this operator",
            value_type=left.value_type,
            operator=spec.name,
        )
    if spec.right_types is not None and right.value_type not in spec.right_types:
        checker.add(
            "e21_type_incompatible",
            "$.object",
            "object value domain is not allowed for this operator",
            value_type=right.value_type,
            operator=spec.name,
        )
    if (
        spec.requires_same_currency
        and left.currency is not None
        and right.currency is not None
        and left.currency != right.currency
    ):
        checker.add(
            "e21_currency_mismatch",
            "$.object",
            "tolerance comparison needs the same currency on both sides",
            left_currency=left.currency,
            right_currency=right.currency,
            operator=spec.name,
        )


def _check_tolerance_currency_unit(checker: _Checker, spec: OperatorSpec | None) -> None:
    ast = checker.ast

    currency = ast.get("currency")
    if currency is not None and (not isinstance(currency, str) or not CURRENCY_RE.match(currency)):
        checker.add(
            "e21_currency_invalid",
            "$.currency",
            "currency must be a three letter code",
            value=str(currency),
        )

    unit = ast.get("unit")
    if unit is not None and (not isinstance(unit, str) or not UNIT_RE.match(unit)):
        checker.add(
            "e21_unit_invalid",
            "$.unit",
            "unit does not match the unit pattern",
            value=str(unit),
        )

    tolerance = ast.get("tolerance")
    if tolerance is None:
        if spec is not None and spec.name == "within_tolerance":
            checker.add(
                "e21_tolerance_missing",
                "$.tolerance",
                "tolerance comparison needs an explicit tolerance",
            )
        return
    if not isinstance(tolerance, Mapping):
        checker.add("e21_tolerance_invalid", "$.tolerance", "tolerance must be a mapping")
        return

    tolerance_type = tolerance.get("type")
    if str(tolerance_type) not in TOLERANCE_TYPES:
        checker.add(
            "e21_tolerance_invalid",
            "$.tolerance.type",
            "tolerance type is not supported",
            value=str(tolerance_type),
        )
    value = tolerance.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        checker.add(
            "e21_tolerance_invalid",
            "$.tolerance.value",
            "tolerance value must be a non negative number",
            value=str(value),
        )
    elif not _is_finite_number(value):
        # 非有限值既不能落库（PG jsonb）也不能参与哈希：校验器必须在这里拦住
        checker.add(
            "e21_tolerance_invalid",
            "$.tolerance.value",
            "tolerance value must be a finite number",
            value=repr(value),
        )
    elif float(value) < 0:
        checker.add(
            "e21_tolerance_invalid",
            "$.tolerance.value",
            "tolerance value must be a non negative number",
            value=str(value),
        )
    elif str(tolerance_type) == "relative" and float(value) > 1:
        checker.add(
            "e21_tolerance_invalid",
            "$.tolerance.value",
            "relative tolerance must be within zero and one",
            value=str(value),
        )

    if spec is not None and not spec.consumes_tolerance:
        checker.add(
            "e21_warn_tolerance_ignored",
            "$.tolerance",
            "tolerance is ignored by this operator",
            operator=spec.name,
        )


def _check_clauses(checker: _Checker) -> None:
    for key in ("condition", "exceptions"):
        if key not in checker.ast:
            continue
        value = checker.ast[key]
        if not isinstance(value, (list, tuple)):
            checker.add("e21_clause_not_list", f"$.{key}", "clauses must be a list")
            continue
        for index, item in enumerate(value):
            path = f"$.{key}[{index}]"
            if not isinstance(item, Mapping):
                checker.add("e21_clause_not_mapping", path, "clause must be a mapping")
                continue
            for sub_key in item:
                if not isinstance(sub_key, str) or sub_key not in CLAUSE_KEYS:
                    checker.add(
                        "e21_clause_unknown_key",
                        f"{path}.{sub_key}",
                        "unknown clause key",
                        key=str(sub_key),
                    )
            if not _text(item.get("text")):
                checker.add("e21_clause_text_missing", path, "clause is missing its original text")
            refs = item.get("source_refs")
            if not isinstance(refs, (list, tuple)) or not refs:
                checker.add(
                    "e21_clause_source_missing",
                    path,
                    "clause is missing its source refs",
                )
                continue
            for ref_index, ref in enumerate(refs):
                ref_path = f"{path}.source_refs[{ref_index}]"
                if not isinstance(ref, Mapping) or not _locatable_ref(ref):
                    checker.add(
                        "e21_clause_source_missing",
                        ref_path,
                        "clause source ref is not locatable",
                    )
                    continue
                sha = ref.get("text_sha256")
                if sha is not None and (not isinstance(sha, str) or not SHA256_RE.match(sha)):
                    checker.add(
                        "e21_source_ref_sha_invalid",
                        ref_path,
                        "text_sha256 must be a sha256 hex digest",
                    )


def _check_quantifier_group(checker: _Checker, obj: Mapping[str, Any] | None) -> None:
    ast = checker.ast
    raw_quantifier = ast.get("quantifier")
    quantifier = _text(raw_quantifier) or "one"
    if raw_quantifier is not None and quantifier not in QUANTIFIERS:
        checker.add(
            "e21_quantifier_invalid",
            "$.quantifier",
            "quantifier is not supported",
            value=str(raw_quantifier),
        )
        quantifier = "one"

    at_least_n = ast.get("at_least_n")
    if quantifier == "at_least":
        if isinstance(at_least_n, bool) or not isinstance(at_least_n, int) or at_least_n < 1:
            checker.add(
                "e21_at_least_n_invalid",
                "$.at_least_n",
                "at_least_n must be a positive integer when the quantifier is at_least",
                value=str(at_least_n),
            )
        elif isinstance(obj, Mapping):
            literal = obj.get("literal")
            if isinstance(literal, list) and at_least_n > len(literal):
                checker.add(
                    "e21_at_least_n_exceeds_options",
                    "$.at_least_n",
                    "at_least_n exceeds the number of declared options",
                    at_least_n=at_least_n,
                    options=len(literal),
                )
    elif at_least_n is not None:
        checker.add(
            "e21_at_least_n_invalid",
            "$.at_least_n",
            "at_least_n is only allowed with the at_least quantifier",
            value=str(at_least_n),
        )

    group_id = ast.get("group_id")
    group_kind = ast.get("group_kind")
    if (group_id is None) != (group_kind is None):
        checker.add(
            "e21_group_pair_mismatch",
            "$.group_kind" if group_kind is None else "$.group_id",
            "group_id and group_kind must appear together",
        )
    if group_id is not None and (
        not isinstance(group_id, str) or not GROUP_ID_RE.match(group_id)
    ):
        checker.add(
            "e21_group_id_invalid",
            "$.group_id",
            "group id does not match the group id pattern",
            value=str(group_id),
        )
    if group_kind is not None and str(group_kind) not in GROUP_KINDS:
        checker.add(
            "e21_group_kind_invalid",
            "$.group_kind",
            "group kind is not supported",
            value=str(group_kind),
        )
        group_kind = None

    if group_kind is not None:
        allowed_quantifiers = GROUP_KIND_QUANTIFIERS.get(str(group_kind), frozenset())
        if quantifier not in allowed_quantifiers:
            checker.add(
                "e21_group_kind_quantifier_mismatch",
                "$.quantifier",
                "quantifier does not match the group kind",
                group_kind=str(group_kind),
                quantifier=quantifier,
                logic=GROUP_KIND_TO_LOGIC.get(str(group_kind)),
            )
    elif quantifier in ("any", "at_least"):
        checker.add(
            "e21_quantifier_requires_group",
            "$.quantifier",
            "combination quantifiers must be expressed by a rule group",
            quantifier=quantifier,
        )


def _check_aggregate(checker: _Checker, spec: OperatorSpec | None) -> None:
    ast = checker.ast
    declared = ast.get("aggregate")
    if declared is not None and str(declared) not in AGGREGATES:
        checker.add(
            "e21_aggregate_invalid",
            "$.aggregate",
            "aggregate is not supported",
            value=str(declared),
        )
        declared = None

    subject = ast.get("subject")
    subject_aggregate = subject.get("aggregate") if isinstance(subject, Mapping) else None
    if declared is not None and subject_aggregate is not None and str(declared) != str(subject_aggregate):
        checker.add(
            "e21_aggregate_conflict",
            "$.aggregate",
            "top level and subject aggregates disagree",
            aggregate=str(declared),
            subject_aggregate=str(subject_aggregate),
        )

    if spec is None or spec.aggregate is None:
        return
    effective = declared if declared is not None else subject_aggregate
    if effective is None:
        checker.add(
            "e21_aggregate_missing",
            "$.aggregate",
            "aggregate operator needs a declared aggregate",
            operator=spec.name,
            required=spec.aggregate,
        )
    elif str(effective) != spec.aggregate:
        checker.add(
            "e21_aggregate_mismatch",
            "$.aggregate",
            "declared aggregate does not match the operator prefix",
            aggregate=str(effective),
            operator=spec.name,
            required=spec.aggregate,
        )


def _evidence_targets(ast: Mapping[str, Any]) -> set[tuple[str, str]]:
    targets: set[tuple[str, str]] = set()
    for key in ("subject", "object"):
        side = ast.get(key)
        if isinstance(side, Mapping):
            type_name = _side_type_name(side)
            field_name = _text(side.get("field"))
            if type_name and field_name:
                targets.add((type_name, field_name))
    return targets


def _clause_need_ids(ast: Mapping[str, Any]) -> set[str]:
    need_ids: set[str] = set()
    for key in ("condition", "exceptions"):
        value = ast.get(key)
        if not isinstance(value, (list, tuple)):
            continue
        for item in value:
            if not isinstance(item, Mapping):
                continue
            for need_id in item.get("need_ids") or []:
                if _text(need_id):
                    need_ids.add(str(need_id))
    return need_ids


def _check_evidence(checker: _Checker) -> None:
    ast = checker.ast
    value = ast.get("evidence_requirements")
    if value is None:
        checker.add(
            "e21_evidence_requirements_missing",
            "$.evidence_requirements",
            "evidence requirements are missing",
        )
        return
    if not isinstance(value, (list, tuple)):
        checker.add(
            "e21_evidence_requirements_not_list",
            "$.evidence_requirements",
            "evidence requirements must be a list",
        )
        return
    if not value:
        # §2 的 "✔ 非空"：空数组 = 没有证据计划，与缺失同等对待（E2.3/E2.7 都不得放行）
        checker.add(
            "e21_evidence_requirements_missing",
            "$.evidence_requirements",
            "evidence requirements are missing",
            reason="empty",
        )
        return

    targets = _evidence_targets(ast)
    clause_needs = _clause_need_ids(ast)
    seen: set[str] = set()
    for index, item in enumerate(value):
        path = f"$.evidence_requirements[{index}]"
        if not isinstance(item, Mapping):
            checker.add("e21_evidence_requirement_not_mapping", path, "evidence requirement must be a mapping")
            continue
        for sub_key in item:
            if not isinstance(sub_key, str) or sub_key not in EVIDENCE_REQUIREMENT_KEYS:
                checker.add(
                    "e21_evidence_requirement_shape",
                    f"{path}.{sub_key}",
                    "unknown evidence requirement key",
                    reason="unknown_key",
                    key=str(sub_key),
                )
        need_id = _text(item.get("need_id"))
        if not need_id or not NEED_ID_RE.match(need_id):
            checker.add(
                "e21_evidence_requirement_shape",
                f"{path}.need_id",
                "evidence requirement needs a well formed need id",
                reason="need_id",
                value=need_id or None,
            )
        elif need_id in seen:
            checker.add(
                "e21_evidence_requirement_duplicate",
                f"{path}.need_id",
                "duplicate need id in the same rule",
                need_id=need_id,
            )
        else:
            seen.add(need_id)

        type_name = _text(item.get("object_type")) or _text(item.get("doc_type"))
        if not type_name:
            checker.add(
                "e21_evidence_requirement_shape",
                path,
                "evidence requirement needs an object type",
                reason="object_type",
            )
        field_name = _text(item.get("field"))
        if not field_name:
            checker.add(
                "e21_evidence_requirement_shape",
                path,
                "evidence requirement needs a field",
                reason="field",
            )
        aggregate = item.get("aggregate")
        if aggregate is not None and str(aggregate) not in AGGREGATES:
            checker.add(
                "e21_evidence_requirement_shape",
                f"{path}.aggregate",
                "evidence requirement aggregate is not supported",
                reason="aggregate",
                value=str(aggregate),
            )
        value_type = item.get("value_type")
        if value_type is not None and str(value_type) not in VALUE_TYPES:
            checker.add(
                "e21_evidence_requirement_shape",
                f"{path}.value_type",
                "evidence requirement value_type is not a known value domain",
                reason="value_type",
                value=str(value_type),
            )
        unit = item.get("unit")
        if unit is not None and (not isinstance(unit, str) or not UNIT_RE.match(unit)):
            checker.add(
                "e21_evidence_requirement_shape",
                f"{path}.unit",
                "evidence requirement unit does not match the unit pattern",
                reason="unit",
                value=str(unit),
            )

        if not need_id or not type_name or not field_name:
            continue
        if need_id in clause_needs or (type_name, field_name) in targets:
            continue
        # R3：确定性代码判不了"派生时间跨度"这类归属，未映射只告警；
        # E3.1 必须把未映射项落成 evidence_plan_unresolved Finding。
        checker.add(
            "e21_warn_evidence_requirement_unmapped",
            path,
            "evidence requirement is not mapped to subject, object or clause",
            need_id=need_id,
            object_type=type_name,
            field=field_name,
        )


def _check_source_refs(checker: _Checker) -> None:
    value = checker.ast.get("source_refs")
    if value is None:
        checker.add("e21_source_refs_missing", "$.source_refs", "source refs are missing")
        return
    if not isinstance(value, (list, tuple)):
        checker.add("e21_source_refs_not_list", "$.source_refs", "source refs must be a list")
        return
    if not value:
        checker.add(
            "e21_source_refs_missing",
            "$.source_refs",
            "source refs are missing",
            reason="empty",
        )
        return
    for index, ref in enumerate(value):
        path = f"$.source_refs[{index}]"
        if not isinstance(ref, Mapping):
            checker.add("e21_source_ref_not_mapping", path, "source ref must be a mapping")
            continue
        for sub_key in ref:
            if not isinstance(sub_key, str) or sub_key not in SOURCE_REF_KEYS:
                checker.add(
                    "e21_source_ref_unknown_key",
                    f"{path}.{sub_key}",
                    "unknown source ref key",
                    key=str(sub_key),
                )
        sha = ref.get("text_sha256")
        if sha is not None and (not isinstance(sha, str) or not SHA256_RE.match(sha)):
            checker.add(
                "e21_source_ref_sha_invalid",
                f"{path}.text_sha256",
                "text_sha256 must be a sha256 hex digest",
            )
        if not _locatable_ref(ref):
            checker.add(
                "e21_source_ref_unresolvable",
                path,
                "source ref can not be located",
                keys=sorted(str(key) for key in ref),
            )


def _check_provenance(checker: _Checker) -> None:
    provenance = checker.ast.get("provenance")
    if provenance is None:
        return
    if not isinstance(provenance, Mapping):
        checker.add("e21_provenance_not_mapping", "$.provenance", "provenance must be a mapping")
        return
    for key in provenance:
        if not isinstance(key, str) or key not in PROVENANCE_KEYS:
            checker.add(
                "e21_provenance_not_mapping",
                f"$.provenance.{key}",
                "unknown provenance key",
                key=str(key),
            )
    origin = provenance.get("origin")
    if origin is not None and str(origin) not in PROVENANCE_ORIGINS:
        checker.add(
            "e21_provenance_origin_invalid",
            "$.provenance.origin",
            "provenance origin is not supported",
            value=str(origin),
        )
    legacy_block = provenance.get("legacy")
    if legacy_block is not None and not isinstance(legacy_block, Mapping):
        checker.add(
            "e21_provenance_not_mapping",
            "$.provenance.legacy",
            "provenance legacy block must be a mapping",
        )


def _effective_mode(ast: Any, mode: str) -> EffectiveMode:
    if mode not in ("auto", "compiler", "legacy"):
        raise ValueError(f"unknown validation mode: {mode!r}")
    if mode == "legacy" and not is_legacy_projection(ast):
        # 关键守卫：legacy 不能放宽 compiler（LLM）产物
        return "compiler"
    if mode == "auto":
        return "legacy" if is_legacy_projection(ast) else "compiler"
    return "legacy" if mode == "legacy" else "compiler"


def _details_key(details: Mapping[str, Any]) -> str:
    try:
        return canonical_json(dict(details))
    except (TypeError, ValueError):  # pragma: no cover - details 只放 JSON 可表达的值
        return repr(sorted((str(key), repr(value)) for key, value in details.items()))


def _finalize(issues: Iterable[ValidationIssue]) -> tuple[ValidationIssue, ...]:
    deduped: dict[tuple[str, str, str, str], ValidationIssue] = {}
    for issue in issues:
        key = (issue.field_path, issue.rule_id, issue.message, _details_key(issue.details))
        deduped.setdefault(key, issue)
    return tuple(sorted(deduped.values(), key=lambda issue: (issue.field_path, issue.rule_id)))


# ============================================================================
# 对外入口
# ============================================================================


def validate_ast(ast: Any, *, mode: Mode = "auto") -> ValidationReport:
    """校验一条 AST，返回 :class:`ValidationReport`（纯函数，不落库、不调用模型）。"""

    if not isinstance(ast, Mapping):
        issue = ValidationIssue(
            rule_id="e21_ast_not_mapping",
            severity="error",
            field_path="$",
            message="ast must be a mapping",
            details={"type": type(ast).__name__},
        )
        return ValidationReport(ast_id=None, mode="compiler", issues=(issue,))

    effective = _effective_mode(ast, mode)
    checker = _Checker(ast, effective)
    _check_top_level(checker)
    _check_identity(checker)
    obligation = _check_obligation(checker)
    spec = _check_operator(checker, obligation)
    subject, obj = _check_subject_object(checker)
    _check_compare_sides(checker, obligation, subject, obj)
    _check_types(checker, spec, subject, obj)
    _check_tolerance_currency_unit(checker, spec)
    _check_clauses(checker)
    _check_quantifier_group(checker, obj)
    _check_aggregate(checker, spec)
    _check_evidence(checker)
    _check_source_refs(checker)
    _check_provenance(checker)

    atomic_id = checker.ast.get("atomic_id")
    return ValidationReport(
        ast_id=str(atomic_id) if _text(atomic_id) else None,
        mode=effective,
        issues=_finalize(checker.issues),
        legacy_uncompiled=checker.ast.get("legacy_uncompiled") is True,
    )


def validate_batch(asts: Sequence[Any], *, mode: Mode = "auto") -> BatchValidationReport:
    """校验同一 CompilationRun 的**完整**批次，并给跨规则结论（E2.1 计划 §4/§6）。

    批次级结论（E2.3 Critic 与 E2.5 候选索引都要消费）：

    - ``e21_warn_batch_duplicate_structure``：结构签名相同（疑似重复）；
    - ``e21_batch_group_kind_conflict``：同 ``group_id`` 却给出不同 ``group_kind``（组合语义冲突）；
    - ``e21_warn_possible_split_group``：同一结构被拆成多条无 group 的规则（组合语义丢失）。

    **只对 compiler 语义的 AST 做跨规则判定**：legacy 投影必须重编译，不做组合语义判定。
    """

    items = list(asts) if isinstance(asts, (list, tuple)) else list(asts)
    reports = tuple(validate_ast(item, mode=mode) for item in items)
    batch_issues: list[ValidationIssue] = []

    compiler_index = [
        index
        for index, report in enumerate(reports)
        if report.mode == "compiler" and isinstance(items[index], Mapping)
    ]

    def _ast(index: int) -> Mapping[str, Any]:
        return items[index]

    def _label(index: int) -> str:
        return reports[index].ast_id or f"#{index}"

    # ① 结构重复
    signature_groups: dict[str, list[int]] = {}
    for index in compiler_index:
        signature_groups.setdefault(structural_signature(_ast(index)), []).append(index)
    for signature, indices in signature_groups.items():
        if len(indices) < 2:
            continue
        labels = [_label(index) for index in indices]
        for index in indices:
            batch_issues.append(
                ValidationIssue(
                    rule_id="e21_warn_batch_duplicate_structure",
                    severity="warning",
                    field_path=f"$.asts[{index}]",
                    message="rules share the same structural signature",
                    details={"ast_id": _label(index), "peers": labels, "signature": signature},
                )
            )

    # ② 同 group_id 不同 group_kind
    group_kinds: dict[str, dict[int, str]] = {}
    for index in compiler_index:
        group_id = _text(_ast(index).get("group_id"))
        group_kind = _text(_ast(index).get("group_kind"))
        if group_id and group_kind:
            group_kinds.setdefault(group_id, {})[index] = group_kind
    for group_id, members in group_kinds.items():
        distinct = sorted(set(members.values()))
        if len(distinct) < 2:
            continue
        for index, group_kind in members.items():
            batch_issues.append(
                ValidationIssue(
                    rule_id="e21_batch_group_kind_conflict",
                    severity="error",
                    field_path=f"$.asts[{index}].group_kind",
                    message="rules in the same group declare different group kinds",
                    details={
                        "ast_id": _label(index),
                        "group_id": group_id,
                        "group_kind": group_kind,
                        "group_kinds": distinct,
                    },
                )
            )

    # ③ 疑似被拆开的组合规则（同 subject/条件/算子，仅 object 不同，且没有 group）
    if len(compiler_index) > 1:
        split_groups: dict[str, list[int]] = {}
        for index in compiler_index:
            ast = _ast(index)
            if _text(ast.get("group_id")):
                continue
            if not _text(ast.get("operator")):
                continue
            key = canonical_json(
                {
                    "obligation": ast.get("obligation"),
                    "operator": ast.get("operator"),
                    "subject": ast.get("subject"),
                    "condition": ast.get("condition"),
                    "exceptions": ast.get("exceptions"),
                }
            )
            split_groups.setdefault(key, []).append(index)
        for indices in split_groups.values():
            objects = {
                canonical_json(_ast(index).get("object") or {}) for index in indices
            }
            if len(indices) < 2 or len(objects) < 2:
                continue
            for index in indices:
                batch_issues.append(
                    ValidationIssue(
                        rule_id="e21_warn_possible_split_group",
                        severity="warning",
                        field_path=f"$.asts[{index}]",
                        message="unconditional rules look like one split combination rule",
                        details={
                            "ast_id": _label(index),
                            "peers": [_label(peer) for peer in indices],
                            "object_variants": len(objects),
                        },
                    )
                )

    return BatchValidationReport(
        mode=mode, reports=reports, issues=_finalize(batch_issues)
    )


__all__ = [
    "ValidationIssue",
    "ValidationReport",
    "BatchValidationReport",
    "validate_ast",
    "validate_batch",
    "GROUP_KIND_QUANTIFIERS",
    "STRICT_IN_LEGACY",
]
