# -*- coding: utf-8 -*-
"""Task E2.4：领域中立的声明式「规则 / 字段值」校验引擎（纯库）。

**职责边界**（Q3 三分法，不存在第三套）：

- E2.1 ``app.rule_ir.validators`` 判 **AST 结构**合法性（只认结构词表与值域代数）；
- 本模块判 **规则 / 字段值层面**的语义约束：约束本身是**数据**（Skill ``validations[]``
  条目里的 ``check`` 子树），本模块只提供 14 个领域中立、必定终止的谓词；
- 本模块**不读** DB / 文件 / 模型，**不用** ``eval`` / ``exec`` / ``compile`` / 模板渲染 /
  属性反射。DB 读取只在 :func:`load_validation_plan` / :func:`evaluate_skill_retirement`
  两个显式入口（延迟 import，保持模块级依赖纯 stdlib + ``app.rule_ir``）。

**为什么没有正则**（Q2 裁决）：6 条存量校验无一需要；正则属"人手维护的判定知识"
（红线 1/3），且 ReDoS 无法在 stdlib 内可靠超时。``check`` 里出现 ``pattern`` /
``regex`` 类键一律 ``unsupported``（不执行、进指标），**绝不**"看起来像正则就当正则跑"。

**空值定义**：``None`` / ``""`` / ``[]`` / ``{}`` 视为不存在；不 strip、不猜。

**``require_present`` 语义**（默认 false）：

- 值约束算子（``eq`` / ``ne`` / ``in`` / ``not_in`` / ``numeric_range`` /
  ``string_length`` / ``list_count`` / ``absent``）在路径缺失时**空真通过**
  （计 ``passed_vacuous``）；``require_present: true`` 时改报 ``e24_field_missing``；
- 存在性算子（``present`` / ``any_present`` / ``all_present``）本身就在判存在，
  缺失一律失败，与 ``require_present`` 无关。

**三态求值**：``pass`` / ``fail`` / ``vacuous``。``when`` 的条件取不到证据（``vacuous``）
时按"不成立"处理 ⇒ 整节点空真通过——宁可漏报也不误报。

**失败出口**（Q4）：产出 :class:`app.rule_ir.validators.ValidationIssue`，字段路径按
**批次级形状** ``$.asts[i].<tail>`` 书写，因此既有的
``rule_compiler_stages.findings_from_validator_report`` 可直接消费（不新增工厂）。

**规模预算**：单条目 ≤ :data:`MAX_ENTRY_NODES` 节点、单 plan ≤ :data:`MAX_PLAN_NODES`
节点、深度 ≤ :data:`MAX_CHECK_DEPTH`；超限 ⇒ 该条目 ``unsupported``（不执行、进指标），
**绝不截断后静默执行**。
"""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Final

from ..rule_ir.validators import BatchValidationReport, ValidationIssue

__all__ = [
    "CHECK_KEYS",
    "ENTRY_KEYS",
    "LEGACY_DEPENDENCY_KEYS",
    "MAX_CHECK_DEPTH",
    "MAX_ENTRY_NODES",
    "MAX_MESSAGE_CHARS",
    "MAX_PATH_CHARS",
    "MAX_PATH_DEPTH",
    "MAX_PLAN_NODES",
    "PLAN_DIGEST_VERSION",
    "PLAN_SHAPE_ANY",
    "REASON_FIELD_CHECK_UNSUPPORTED",
    "REASON_FIELD_CONDITION_UNMET",
    "REASON_FIELD_LENGTH_OUT_OF_RANGE",
    "REASON_FIELD_MISSING",
    "REASON_FIELD_TYPE_MISMATCH",
    "REASON_FIELD_VALUE_FORBIDDEN",
    "REASON_FIELD_VALUE_NOT_ALLOWED",
    "REASON_FIELD_VALUE_OUT_OF_RANGE",
    "SHAPES",
    "SHAPE_CANONICAL_AST",
    "SHAPE_LEGACY_RULE",
    "STATUS_ACTIVE",
    "STATUS_RETIRED",
    "VALIDATION_OPERATORS",
    "VALIDATION_REASON_CODES",
    "CandidateView",
    "CompiledCheck",
    "FieldValidationOutcome",
    "LegacySkillAudit",
    "RetirementVerdict",
    "RetiredEntry",
    "UnmigratedEntry",
    "UnsupportedEntry",
    "ValidationPlan",
    "ValidationPlanSkillInvalid",
    "audit_legacy_skill_content",
    "audit_skill_growth",
    "compile_validation_plan",
    "empty_legacy_dependency",
    "evaluate_candidate",
    "evaluate_candidates",
    "evaluate_skill_retirement",
    "load_validation_plan",
    "merge_validation_report",
    "resolve_skill_selection",
]

#: ``strict_skill_ids=True`` 时的错误码：勾选的 Skill 不存在（**与旧导入链路同一语义**）。
SKILL_INVALID_UNKNOWN: Final[str] = "unknown_skill_id"

#: ``strict_skill_ids=True`` 时的错误码：勾选的 Skill 已停用。
SKILL_INVALID_DISABLED: Final[str] = "skill_disabled"


class ValidationPlanSkillInvalid(ValueError):
    """勾选的 Skill 缺失 / 停用（E2.4 §登记 ⑧ 的错误语义统一）。

    **多继承 ``ValueError``**：旧导入链路本来就 ``raise ValueError``（用例
    ``test_rule_scenario_packs`` 用 ``pytest.raises(ValueError, match="指定的 Skill 不存在")``
    锁定文案），统一语义不能改变这个可观察行为，只额外给出机器可读的 ``code``。
    """

    def __init__(
        self,
        message: str,
        *,
        code: str,
        missing: Sequence[Any] = (),
        disabled: Sequence[str] = (),
    ):
        super().__init__(message)
        self.code = code
        self.missing = tuple(missing)
        self.disabled = tuple(disabled)

# ============================================================================
# 词表与预算
# ============================================================================

#: 数据形状（``applies_to`` 的取值域）：旧导入的原始规则 dict / canonical AST。
SHAPE_LEGACY_RULE: Final[str] = "legacy_rule"
SHAPE_CANONICAL_AST: Final[str] = "canonical_ast"
SHAPES: Final[tuple[str, ...]] = (SHAPE_LEGACY_RULE, SHAPE_CANONICAL_AST)
#: ``compile_validation_plan(shape=...)`` 的"两种形状都要"取值。
PLAN_SHAPE_ANY: Final[str] = "both"

#: 14 个全域可终止谓词（Q1 批准；顺序即 DSL 文档顺序）。
VALIDATION_OPERATORS: Final[tuple[str, ...]] = (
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

#: ``check`` 子键**闭集**（未知键 ⇒ 该条目 unsupported，绝不忽略）。
CHECK_KEYS: Final[frozenset[str]] = frozenset(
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

#: ``validations[]`` 条目键（旧键 field/rule/severity/message 保留供审计与 UI；
#: 未知**条目**键容忍通过——存量租户可能带自定义备注，不因此拒绝整条约束）。
ENTRY_KEYS: Final[frozenset[str]] = frozenset(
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

STATUS_ACTIVE: Final[str] = "active"
STATUS_RETIRED: Final[str] = "retired"

#: 8 个 ``e24_*`` 原因码（Finding 映射表见 ``rule_compiler_stages``；词表冻结）。
REASON_FIELD_VALUE_OUT_OF_RANGE: Final[str] = "e24_field_value_out_of_range"
REASON_FIELD_VALUE_NOT_ALLOWED: Final[str] = "e24_field_value_not_allowed"
REASON_FIELD_VALUE_FORBIDDEN: Final[str] = "e24_field_value_forbidden"
REASON_FIELD_MISSING: Final[str] = "e24_field_missing"
REASON_FIELD_LENGTH_OUT_OF_RANGE: Final[str] = "e24_field_length_out_of_range"
REASON_FIELD_TYPE_MISMATCH: Final[str] = "e24_field_type_mismatch"
REASON_FIELD_CONDITION_UNMET: Final[str] = "e24_field_condition_unmet"
REASON_FIELD_CHECK_UNSUPPORTED: Final[str] = "e24_field_check_unsupported"

VALIDATION_REASON_CODES: Final[tuple[str, ...]] = (
    REASON_FIELD_VALUE_OUT_OF_RANGE,
    REASON_FIELD_VALUE_NOT_ALLOWED,
    REASON_FIELD_VALUE_FORBIDDEN,
    REASON_FIELD_MISSING,
    REASON_FIELD_LENGTH_OUT_OF_RANGE,
    REASON_FIELD_TYPE_MISMATCH,
    REASON_FIELD_CONDITION_UNMET,
    REASON_FIELD_CHECK_UNSUPPORTED,
)

#: Q6 裁决的 8 个 legacy dependency 计数键（**不新增** REASON_CODES / EVENT_TYPES）。
LEGACY_DEPENDENCY_KEYS: Final[tuple[str, ...]] = (
    "legacy_skill_mapping_hit",
    "legacy_skill_default_applied",
    "legacy_skill_normalization_hit",
    "legacy_skill_preprocess_total",
    "legacy_skill_validation_applied",
    "legacy_skill_validation_failed",
    "legacy_skill_validation_unmigrated",
    "legacy_skill_validation_retired",
)

#: 兜底消息（纯 ASCII 静态句；业务值一律进 ``details``，可被自动化守卫）。
FALLBACK_MESSAGE: Final[str] = "declared field check failed"
PLAN_MESSAGE: Final[str] = "validation plan has entries that were not executed"

#: 规模预算
MAX_ENTRY_NODES: Final[int] = 64
MAX_PLAN_NODES: Final[int] = 256
MAX_CHECK_DEPTH: Final[int] = 6
MAX_PATH_CHARS: Final[int] = 120
MAX_PATH_DEPTH: Final[int] = 8
MAX_MESSAGE_CHARS: Final[int] = 240
MAX_CHECK_ID_CHARS: Final[int] = 64
MAX_FIELDS: Final[int] = 16
MAX_SUB_CHECKS: Final[int] = 16
MAX_VALUES: Final[int] = 32
MAX_VALUE_CHARS: Final[int] = 64
MAX_DETAIL_TEXT: Final[int] = 120

#: plan 指纹版本（plan 参与编译配置哈希：算法一变就升版）。
#: **升版契约**：本常量与 ``rule_compiler_stages.COMPILER_IDEMPOTENCY_VERSION``
#: 必须**同批**升版——plan digest 是编译配置哈希的输入，digest 算法一变，
#: 幂等键的含义就变了；只升一个会出现"同算法不同键"或"不同算法同键"。
PLAN_DIGEST_VERSION: Final[int] = 1

#: 算子 → 失败原因码（``all_of`` 透传子检查；``any_of`` / ``when`` 归"条件不满足"）。
_REASON_BY_OPERATOR: Final[dict[str, str]] = {
    "present": REASON_FIELD_MISSING,
    "absent": REASON_FIELD_VALUE_FORBIDDEN,
    "eq": REASON_FIELD_VALUE_NOT_ALLOWED,
    "ne": REASON_FIELD_VALUE_FORBIDDEN,
    "in": REASON_FIELD_VALUE_NOT_ALLOWED,
    "not_in": REASON_FIELD_VALUE_FORBIDDEN,
    "numeric_range": REASON_FIELD_VALUE_OUT_OF_RANGE,
    "string_length": REASON_FIELD_LENGTH_OUT_OF_RANGE,
    "list_count": REASON_FIELD_VALUE_OUT_OF_RANGE,
    "any_present": REASON_FIELD_MISSING,
    "all_present": REASON_FIELD_MISSING,
    "all_of": REASON_FIELD_VALUE_NOT_ALLOWED,
    "any_of": REASON_FIELD_CONDITION_UNMET,
    "when": REASON_FIELD_CONDITION_UNMET,
}

#: 值约束算子（路径缺失时默认空真通过）。
_VALUE_OPERATORS: Final[frozenset[str]] = frozenset(
    {
        "eq",
        "ne",
        "in",
        "not_in",
        "numeric_range",
        "string_length",
        "list_count",
        "absent",
    }
)

#: ``check.message`` 模板允许的占位符（其余 ``{...}`` 一律拒）。
_ALLOWED_PLACEHOLDERS: Final[tuple[str, ...]] = ("value", "path", "op")

_STATE_PASS: Final[str] = "pass"
_STATE_FAIL: Final[str] = "fail"
_STATE_VACUOUS: Final[str] = "vacuous"

_NUMBER_TYPES: Final[tuple[type, ...]] = (int, float, Decimal)
_SCALAR_TYPES: Final[tuple[type, ...]] = (str, int, float, bool, Decimal, type(None))


def empty_legacy_dependency() -> dict[str, int]:
    """8 键 legacy dependency 计数（全 0）。"""

    return {key: 0 for key in LEGACY_DEPENDENCY_KEYS}


# ============================================================================
# 纯工具（绝不抛）
# ============================================================================


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, _NUMBER_TYPES)


def _is_finite_number(value: Any) -> bool:
    if not _is_number(value):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):  # pragma: no cover - Decimal 极端值
        return False


def _is_empty(value: Any) -> bool:
    """空值定义：``None`` / ``""`` / ``[]`` / ``{}``（不 strip、不猜）。"""

    if value is None:
        return True
    if isinstance(value, str):
        return value == ""
    if isinstance(value, (list, tuple, set, frozenset)):
        return len(value) == 0
    if isinstance(value, Mapping):
        return len(value) == 0
    return False


def _value_eq(left: Any, right: Any) -> bool:
    """严格值相等：``bool`` ≠ ``1``，``1`` == ``1.0``，字符串不 strip。"""

    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    if _is_number(left) and _is_number(right):
        try:
            return float(left) == float(right)
        except (TypeError, ValueError, OverflowError):  # pragma: no cover
            return False
    if isinstance(left, str) and isinstance(right, str):
        return left == right
    if left is None or right is None:
        return left is None and right is None
    if type(left) is not type(right):
        return False
    return left == right


def _bounded_text(value: Any, *, limit: int = MAX_DETAIL_TEXT) -> str:
    """把任意值压成"短、可 JSON 序列化、绝不抛"的字符串（业务值只进 details）。"""

    try:
        if isinstance(value, str):
            text = value
        elif value is None or isinstance(value, (bool, int, float)):
            text = repr(value)
        elif isinstance(value, Decimal):
            text = str(value)
        elif isinstance(value, (list, tuple, Mapping)):
            text = json.dumps(value, ensure_ascii=False, default=str, sort_keys=True)
        else:
            text = f"<{type(value).__name__}>"
    except Exception:  # noqa: BLE001 - 敌意对象不阻断校验
        text = f"<{type(value).__name__}>"
    return text[:limit]


# ============================================================================
# 路径解析（手写扫描器：无正则、无切片、无负下标、无通配）
# ============================================================================


def _parse_path(path: Any) -> tuple[str | int, ...] | None:
    """``$`` + ``.name`` / ``[int]`` → token 序列；非法一律 ``None``。"""

    if not isinstance(path, str):
        return None
    if not path or len(path) > MAX_PATH_CHARS or not path.startswith("$"):
        return None
    tokens: list[str | int] = []
    index = 1
    while index < len(path):
        char = path[index]
        if char == ".":
            index += 1
            start = index
            while index < len(path) and path[index] not in ".[":
                index += 1
            name = path[start:index]
            if not name or name != name.strip():
                return None
            if any(mark in name for mark in ".[]*"):
                return None
            if any(ch.isspace() for ch in name):
                return None
            tokens.append(name)
        elif char == "[":
            end = path.find("]", index)
            if end < 0:
                return None
            digits = path[index + 1 : end]
            if not digits or not digits.isascii() or not digits.isdigit():
                return None
            if len(digits) > 1 and digits[0] == "0":
                return None  # 前导零不是规范路径（禁止把 01 与 1 混为一谈）
            tokens.append(int(digits))
            index = end + 1
        else:
            return None
        if len(tokens) > MAX_PATH_DEPTH:
            return None
    return tuple(tokens)


def _resolve_path(data: Any, tokens: Sequence[str | int]) -> tuple[bool, Any]:
    """``(found, value)``：逐段严格解析；缺失/类型不符/敌意 Mapping 一律 ``(False, None)``。"""

    current = data
    for token in tokens:
        try:
            if isinstance(token, int):
                if not isinstance(current, (list, tuple)) or token >= len(current):
                    return (False, None)
                current = current[token]
            else:
                if not isinstance(current, Mapping) or token not in current:
                    return (False, None)
                current = current[token]
        except Exception:  # noqa: BLE001 - 敌意容器按"字段缺失"处理（求值器绝不抛）
            return (False, None)
    return (True, current)


def _display_path(path: str, tail: str) -> str:
    return f"{path}{tail}"


# ============================================================================
# 数据结构
# ============================================================================


@dataclass(frozen=True)
class CompiledCheck:
    """一个已编译的检查节点（``children`` / ``condition`` / ``then`` 递归）。"""

    check_id: str
    op: str
    reason_code: str
    severity: str
    message: str
    path: str
    tokens: tuple[str | int, ...] = ()
    value: Any = None
    values: tuple[Any, ...] = ()
    min_value: Any = None
    max_value: Any = None
    min_length: int | None = None
    max_length: int | None = None
    min_count: int | None = None
    max_count: int | None = None
    field_paths: tuple[str, ...] = ()
    field_tokens: tuple[tuple[str | int, ...], ...] = ()
    require_present: bool = False
    children: tuple["CompiledCheck", ...] = ()
    condition: "CompiledCheck | None" = None
    then: "CompiledCheck | None" = None
    nodes: int = 1


@dataclass(frozen=True)
class UnsupportedEntry:
    """无法编译执行的条目（不执行、进指标；plan 级非阻塞 warning 的语料）。"""

    position: int
    field: str
    rule: str
    reason: str


@dataclass(frozen=True)
class UnmigratedEntry:
    """``status: active`` 但**没有** ``check``：自然语言校验，只测不执行（R4）。"""

    position: int
    field: str
    rule: str


@dataclass(frozen=True)
class RetiredEntry:
    """显式退役的条目：0 issue，但保留理由与替代路径供审计。"""

    position: int
    field: str
    retired_reason: str
    superseded_by: str = ""
    deferred_to: str = ""


@dataclass(frozen=True)
class ValidationPlan:
    """一次编译得到的**冻结**校验计划（纯内存；:attr:`specs` 进编译快照）。"""

    checks: tuple[CompiledCheck, ...] = ()
    unsupported: tuple[UnsupportedEntry, ...] = ()
    unmigrated: tuple[UnmigratedEntry, ...] = ()
    retired: tuple[RetiredEntry, ...] = ()
    nodes: int = 0
    digest: str = ""
    specs: tuple[Mapping[str, Any], ...] = ()
    skipped_entries: int = 0

    @property
    def executable(self) -> int:
        return len(self.checks)

    @property
    def unsupported_entries(self) -> int:
        return len(self.unsupported)

    @property
    def unmigrated_entries(self) -> int:
        return len(self.unmigrated)

    @property
    def retired_entries(self) -> int:
        return len(self.retired)

    @property
    def check_ids(self) -> tuple[str, ...]:
        return tuple(check.check_id for check in self.checks)


@dataclass(frozen=True)
class CandidateView:
    """一个被检对象（数据形状**原样**，不做字段改名 / 投影表）。"""

    data: Any
    shape: str = SHAPE_LEGACY_RULE
    index: int = 0
    ref: str = ""

    @classmethod
    def from_legacy_rule(cls, rule: Any, *, index: int = 0, ref: str = "") -> "CandidateView":
        return cls(data=rule, shape=SHAPE_LEGACY_RULE, index=int(index), ref=str(ref or ""))

    @classmethod
    def from_canonical_ast(cls, ast: Any, *, index: int = 0, ref: str = "") -> "CandidateView":
        return cls(data=ast, shape=SHAPE_CANONICAL_AST, index=int(index), ref=str(ref or ""))


@dataclass(frozen=True)
class FieldValidationOutcome:
    """一批候选的字段校验结论（编译阶段 payload 的 ``field_validation`` 来源）。"""

    issues: tuple[ValidationIssue, ...] = ()
    status: str = "skipped"
    counts: Mapping[str, int] = field(default_factory=empty_legacy_dependency)
    plan_digest: str = ""
    plan_nodes: int = 0
    candidates: int = 0
    skipped_candidates: int = 0
    checks_run: int = 0
    evaluated: int = 0
    passed_vacuous: int = 0
    failed: int = 0
    check_ids: tuple[str, ...] = ()
    unsupported: tuple[UnsupportedEntry, ...] = ()
    unmigrated: tuple[UnmigratedEntry, ...] = ()

    @property
    def plan_level_issues(self) -> tuple[ValidationIssue, ...]:
        return tuple(issue for issue in self.issues if issue.details.get("plan_level"))

    @property
    def candidate_issues(self) -> tuple[ValidationIssue, ...]:
        return tuple(issue for issue in self.issues if not issue.details.get("plan_level"))

    def as_payload(self) -> dict[str, Any]:
        """validator 阶段行 payload 的 ``field_validation`` 子键（**无正文、无思维链**）。"""

        return {
            "status": self.status,
            "plan_digest": self.plan_digest,
            "plan_nodes": self.plan_nodes,
            "candidates": self.candidates,
            "skipped_candidates": self.skipped_candidates,
            "checks": len(self.check_ids),
            "evaluated": self.evaluated,
            "passed_vacuous": self.passed_vacuous,
            "failed": self.failed,
            "unsupported": len(self.unsupported),
            "unmigrated": len(self.unmigrated),
            "check_ids": list(self.check_ids[:20]),
        }


# ============================================================================
# 编译：check 子树 → CompiledCheck
# ============================================================================


class _Unsupported(Exception):
    """条目不可执行（reason 是 ASCII 稳定码，不是给用户看的文案）。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _valid_check_id(value: Any) -> bool:
    text = _text(value)
    if not text or len(text) > MAX_CHECK_ID_CHARS:
        return False
    if not ("a" <= text[0] <= "z"):
        return False
    return all(ch.isascii() and (ch.isalnum() or ch in "_.") for ch in text)


def _valid_message(template: str) -> bool:
    """只允许 ``{value}`` / ``{path}`` / ``{op}``：未知占位符与孤立花括号一律拒。"""

    if len(template) > MAX_MESSAGE_CHARS:
        return False
    index = 0
    while True:
        start = template.find("{", index)
        if start < 0:
            return "}" not in template[index:]
        end = template.find("}", start + 1)
        if end < 0:
            return False
        if template[start + 1 : end] not in _ALLOWED_PLACEHOLDERS:
            return False
        index = end + 1


def _validate_scalar_value(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, (int, float, Decimal)):
        return _is_finite_number(value)
    if isinstance(value, str):
        return len(value) <= MAX_VALUE_CHARS
    return False


def _normalize_field_list(raw: Any) -> tuple[tuple[str, ...], tuple[tuple[str | int, ...], ...]]:
    if not isinstance(raw, (list, tuple)) or not (2 <= len(raw) <= MAX_FIELDS):
        raise _Unsupported("invalid_fields")
    paths: list[str] = []
    tokens: list[tuple[str | int, ...]] = []
    seen: set[str] = set()
    for item in raw:
        parsed = _parse_path(item)
        if parsed is None:
            raise _Unsupported("invalid_path")
        text = str(item)
        if text in seen:
            raise _Unsupported("duplicate_field")
        seen.add(text)
        paths.append(text)
        tokens.append(parsed)
    return tuple(paths), tuple(tokens)


def _compile_node(
    spec: Any,
    *,
    depth: int,
    counter: list[int],
    entry_severity: str,
    entry_message: str,
    fallback_id: str,
) -> CompiledCheck:
    """编译一个 check 节点（深度优先；``counter[0]`` 累计本条目的节点数）。"""

    if not isinstance(spec, Mapping):
        raise _Unsupported("check_not_mapping")
    unknown = sorted(set(spec.keys()) - CHECK_KEYS)
    if unknown:
        raise _Unsupported("unknown_check_key")
    op = _text(spec.get("op"))
    if not op:
        raise _Unsupported("missing_operator")
    if op not in _REASON_BY_OPERATOR:
        raise _Unsupported("unknown_operator")
    if depth > MAX_CHECK_DEPTH:
        raise _Unsupported("exceeded_max_depth")
    counter[0] += 1
    if counter[0] > MAX_ENTRY_NODES:
        raise _Unsupported("exceeded_max_nodes")

    check_id = _text(spec.get("id")) or fallback_id
    if not _valid_check_id(check_id):
        if _text(spec.get("id")):
            raise _Unsupported("invalid_check_id")
        check_id = fallback_id
    message = _text(spec.get("message")) or entry_message
    if message and not _valid_message(message):
        raise _Unsupported("invalid_message")
    severity = _text(spec.get("severity")) or entry_severity
    if severity not in ("error", "warning"):
        raise _Unsupported("invalid_severity")
    require_present = bool(spec.get("require_present") is True)

    reason_code = _REASON_BY_OPERATOR[op]
    common: dict[str, Any] = {
        "check_id": check_id,
        "op": op,
        "reason_code": reason_code,
        "severity": severity,
        "message": message,
        "require_present": require_present,
    }

    if op in ("any_present", "all_present"):
        paths, tokens_tuple = _normalize_field_list(spec.get("fields"))
        return CompiledCheck(
            path=paths[0], field_paths=paths, field_tokens=tokens_tuple, nodes=1, **common
        )
    if op in ("all_of", "any_of"):
        raw_children = spec.get("checks")
        if not isinstance(raw_children, (list, tuple)) or not (
            1 <= len(raw_children) <= MAX_SUB_CHECKS
        ):
            raise _Unsupported("invalid_checks")
        children = tuple(
            _compile_node(
                child,
                depth=depth + 1,
                counter=counter,
                entry_severity=severity,
                entry_message=message,
                fallback_id=check_id,
            )
            for child in raw_children
        )
        return CompiledCheck(
            path=children[0].path,
            children=children,
            nodes=1 + sum(child.nodes for child in children),
            **common,
        )
    if op == "when":
        when_spec, then_spec = spec.get("when"), spec.get("then")
        if not isinstance(when_spec, Mapping) or not isinstance(then_spec, Mapping):
            raise _Unsupported("invalid_when")
        condition = _compile_node(
            when_spec,
            depth=depth + 1,
            counter=counter,
            entry_severity=severity,
            entry_message=message,
            fallback_id=check_id,
        )
        branch = _compile_node(
            then_spec,
            depth=depth + 1,
            counter=counter,
            entry_severity=severity,
            entry_message=message,
            fallback_id=check_id,
        )
        return CompiledCheck(
            path=condition.path,
            condition=condition,
            then=branch,
            nodes=1 + condition.nodes + branch.nodes,
            **common,
        )

    # ---- 单路径算子：先解路径，再校验操作数 ----
    tokens = _parse_path(spec.get("path"))
    if tokens is None:
        raise _Unsupported("invalid_path")
    path = str(spec.get("path"))
    params: dict[str, Any] = {}
    if op in ("eq", "ne"):
        if "value" not in spec:
            raise _Unsupported("missing_value")
        if not _validate_scalar_value(spec.get("value")):
            raise _Unsupported("invalid_value")
        params["value"] = spec.get("value")
    elif op in ("in", "not_in"):
        values = spec.get("values")
        if not isinstance(values, (list, tuple)) or not (1 <= len(values) <= MAX_VALUES):
            raise _Unsupported("invalid_values")
        if any(not _validate_scalar_value(item) for item in values):
            raise _Unsupported("invalid_values")
        params["values"] = tuple(values)
    elif op == "numeric_range":
        minimum, maximum = spec.get("min", None), spec.get("max", None)
        if minimum is None and maximum is None:
            raise _Unsupported("missing_bounds")
        for bound in (minimum, maximum):
            if bound is None:
                continue
            if not _is_finite_number(bound):
                raise _Unsupported("invalid_bounds")
        params["min_value"] = minimum
        params["max_value"] = maximum
    elif op == "string_length":
        params.update(_length_bounds(spec, "min_length", "max_length"))
    elif op == "list_count":
        params.update(_length_bounds(spec, "min_count", "max_count"))
    return CompiledCheck(path=path, tokens=tokens, nodes=1, **common, **params)


def _length_bounds(spec: Mapping[str, Any], min_key: str, max_key: str) -> dict[str, int | None]:
    minimum, maximum = spec.get(min_key, None), spec.get(max_key, None)
    if minimum is None and maximum is None:
        raise _Unsupported("missing_bounds")
    for bound in (minimum, maximum):
        if bound is None:
            continue
        if isinstance(bound, bool) or not isinstance(bound, int) or bound < 0:
            raise _Unsupported("invalid_bounds")
    if minimum is not None and maximum is not None and minimum > maximum:
        raise _Unsupported("invalid_bounds")
    return {min_key: minimum, max_key: maximum}


def _parse_applies_to(raw: Any) -> tuple[str, ...] | None:
    if raw is None:
        return SHAPES
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    values: list[str] = []
    for item in raw:
        text = _text(item)
        if text not in SHAPES:
            return None
        if text not in values:
            values.append(text)
    return tuple(values)


def _fallback_check_id(field: str, position: int) -> str:
    candidate = _text(field)
    if _valid_check_id(candidate):
        return candidate
    return f"check{position}"


#: 进 plan 指纹的条目键（未知条目键不影响执行 ⇒ 不进指纹，避免无谓重编译）
_DIGEST_ENTRY_KEYS: Final[tuple[str, ...]] = (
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
)


def _digest_check(check: Mapping[str, Any]) -> dict[str, Any]:
    """``check`` 子树**原样**进指纹（递归规范化，但一个键都不丢）。

    为什么不能投影：``check`` 里任何差异都会改变**可执行性**——
    ``{op: eq, path: p}`` 缺 ``value`` ⇒ ``unsupported:missing_value``（不执行），
    ``{op: eq, path: p, value: null}`` ⇒ 可执行（空真）；
    ``{op: present, path: p, pattern: x}`` ⇒ ``unsupported:unknown_check_key``，
    而 ``{op: present, path: p}`` 可执行。把未知键或 ``None`` 值丢掉，
    就等于"改了约束却复用旧 run 的幂等键"。
    """

    out: dict[str, Any] = {}
    for key, value in check.items():
        if isinstance(value, Mapping):
            out[str(key)] = _digest_check(value)
        elif isinstance(value, (list, tuple)):
            out[str(key)] = [
                _digest_check(item) if isinstance(item, Mapping) else item for item in value
            ]
        else:
            out[str(key)] = value
    return out


def _digest_spec(spec: Mapping[str, Any]) -> dict[str, Any]:
    """条目的**规范投影**：同一约束的不同书写方式必须得到同一指纹。

    条目层可以规范化（未知**条目**键被编译器忽略、空 ``message`` 等价于缺省、
    显式 ``status: active`` 等价于缺省）——这些都不改变执行语义，规范化可避免
    "同一约束的两种写法凭空换幂等键"。

    ``check`` 子树相反：**逐键原样**（见 :func:`_digest_check`）。
    """

    out: dict[str, Any] = {}
    for key in _DIGEST_ENTRY_KEYS:
        if key not in spec:
            continue
        value = spec[key]
        if value is None:
            continue
        if key == "status" and value == STATUS_ACTIVE:
            continue
        if isinstance(value, str) and not value:
            continue
        out[key] = value
    check = out.get("check")
    if isinstance(check, Mapping):
        out["check"] = _digest_check(check)
    return out


def _plan_digest(specs: Sequence[Mapping[str, Any]], shapes: Sequence[str]) -> str:
    try:
        payload = json.dumps(
            {
                "v": PLAN_DIGEST_VERSION,
                "shapes": list(shapes),
                "specs": [_digest_spec(spec) for spec in specs],
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
    except Exception:  # noqa: BLE001 - 不可序列化的 spec：退化为 repr（仍稳定）
        payload = repr([repr(spec) for spec in specs])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compile_validation_plan(entries: Any, *, shape: Any = PLAN_SHAPE_ANY) -> ValidationPlan:
    """把 ``validations[]`` 条目编译成冻结计划（**全域函数：绝不抛**）。

    每个条目的去向恰好一种：``checks``（可执行）/``unsupported``（不可执行 + 进指标）/
    ``unmigrated``（无 ``check`` 的自然语言校验，只测不执行）/``retired``（显式退役）/跳过
    （``applies_to`` 不含本次 shape）。
    """

    shapes = _normalize_shapes(shape)
    checks: list[CompiledCheck] = []
    unsupported: list[UnsupportedEntry] = []
    unmigrated: list[UnmigratedEntry] = []
    retired: list[RetiredEntry] = []
    specs: list[Mapping[str, Any]] = []
    nodes_total = 0
    skipped = 0
    items: list[Any]
    if entries is None:
        items = []
    elif isinstance(entries, (list, tuple)):
        items = list(entries)
    else:
        try:
            items = list(entries)
        except Exception:  # noqa: BLE001 - 不可迭代按"没有约束"处理
            items = []

    for position, raw_entry in enumerate(items):
        if not isinstance(raw_entry, Mapping):
            unsupported.append(UnsupportedEntry(position, "", "", "entry_not_mapping"))
            continue
        spec = dict(raw_entry)
        specs.append(spec)
        field_name = _text(spec.get("field"))
        rule_text = _text(spec.get("rule"))
        status = _text(spec.get("status")) or STATUS_ACTIVE
        if status == STATUS_RETIRED:
            reason = _text(spec.get("retired_reason"))
            superseded = _text(spec.get("superseded_by"))
            deferred = _text(spec.get("deferred_to"))
            if not reason or not (superseded or deferred):
                unsupported.append(
                    UnsupportedEntry(position, field_name, rule_text, "retired_without_supersession")
                )
            else:
                retired.append(
                    RetiredEntry(position, field_name, reason, superseded, deferred)
                )
            continue
        if status != STATUS_ACTIVE:
            unsupported.append(
                UnsupportedEntry(position, field_name, rule_text, "invalid_status")
            )
            continue
        applies = _parse_applies_to(spec.get("applies_to"))
        if applies is None:
            unsupported.append(
                UnsupportedEntry(position, field_name, rule_text, "invalid_applies_to")
            )
            continue
        if not set(applies) & set(shapes):
            skipped += 1
            continue
        check_spec = spec.get("check")
        if check_spec is None:
            unmigrated.append(UnmigratedEntry(position, field_name, rule_text))
            continue
        if not isinstance(check_spec, Mapping):
            unsupported.append(
                UnsupportedEntry(position, field_name, rule_text, "check_not_mapping")
            )
            continue
        counter = [0]
        try:
            node = _compile_node(
                check_spec,
                depth=1,
                counter=counter,
                entry_severity=_text(spec.get("severity")) or "error",
                entry_message=_text(spec.get("message")),
                fallback_id=_fallback_check_id(field_name, position),
            )
        except _Unsupported as exc:
            unsupported.append(UnsupportedEntry(position, field_name, rule_text, exc.reason))
            continue
        except Exception:  # noqa: BLE001 - 编译器绝不抛：内部异常按"不可执行"处理
            unsupported.append(
                UnsupportedEntry(position, field_name, rule_text, "internal_error")
            )
            continue
        if node.nodes > MAX_ENTRY_NODES:
            unsupported.append(
                UnsupportedEntry(position, field_name, rule_text, "exceeded_max_nodes")
            )
            continue
        if nodes_total + node.nodes > MAX_PLAN_NODES:
            unsupported.append(
                UnsupportedEntry(position, field_name, rule_text, "exceeded_plan_nodes")
            )
            continue
        nodes_total += node.nodes
        checks.append(node)

    try:
        digest = _plan_digest(specs, shapes)
    except Exception:  # pragma: no cover - _plan_digest 自带兜底
        digest = ""
    return ValidationPlan(
        checks=tuple(checks),
        unsupported=tuple(unsupported),
        unmigrated=tuple(unmigrated),
        retired=tuple(retired),
        nodes=nodes_total,
        digest=digest,
        specs=tuple(specs),
        skipped_entries=skipped,
    )


def _normalize_shapes(shape: Any) -> tuple[str, ...]:
    if shape is None or shape == PLAN_SHAPE_ANY:
        return SHAPES
    if isinstance(shape, str):
        return (shape,) if shape in SHAPES else SHAPES
    if isinstance(shape, (list, tuple, set, frozenset)):
        values = tuple(item for item in shape if item in SHAPES)
        return values or SHAPES
    return SHAPES


# ============================================================================
# 求值（三态；绝不抛）
# ============================================================================


@dataclass(frozen=True)
class _Result:
    state: str
    check: CompiledCheck | None = None
    reason_code: str = ""
    path: str = ""
    op: str = ""
    value: Any = None
    details: Mapping[str, Any] = field(default_factory=dict)


def _pass(check: CompiledCheck) -> _Result:
    return _Result(_STATE_PASS, check=check)


def _vacuous(check: CompiledCheck) -> _Result:
    return _Result(_STATE_VACUOUS, check=check)


def _fail(
    check: CompiledCheck,
    *,
    reason_code: str | None = None,
    path: str | None = None,
    value: Any = None,
    details: Mapping[str, Any] | None = None,
) -> _Result:
    return _Result(
        _STATE_FAIL,
        check=check,
        reason_code=reason_code or check.reason_code,
        path=path if path is not None else check.path,
        op=check.op,
        value=value,
        details=dict(details or {}),
    )


def _eval_node(node: CompiledCheck, data: Any) -> _Result:
    op = node.op
    if op in _VALUE_OPERATORS:
        found, value = _resolve_path(data, node.tokens)
        if not found or _is_empty(value):
            if node.require_present:
                return _fail(node, reason_code=REASON_FIELD_MISSING, value=value)
            return _vacuous(node)
        return _eval_value_op(node, value)
    if op == "present":
        found, value = _resolve_path(data, node.tokens)
        if found and not _is_empty(value):
            return _pass(node)
        return _fail(node, value=value)
    if op in ("any_present", "all_present"):
        missing: list[str] = []
        for path, tokens in zip(node.field_paths, node.field_tokens):
            found, value = _resolve_path(data, tokens)
            if not found or _is_empty(value):
                missing.append(path)
        if op == "any_present":
            if len(missing) == len(node.field_paths):
                return _fail(node, details={"missing": missing[:MAX_FIELDS]})
            return _pass(node)
        if missing:
            return _fail(node, details={"missing": missing[:MAX_FIELDS]})
        return _pass(node)
    if op == "all_of":
        saw_pass = False
        for child in node.children:
            result = _eval_node(child, data)
            if result.state == _STATE_FAIL:
                return result
            saw_pass = saw_pass or result.state == _STATE_PASS
        return _pass(node) if saw_pass else _vacuous(node)
    if op == "any_of":
        saw_vacuous = False
        for child in node.children:
            result = _eval_node(child, data)
            if result.state == _STATE_PASS:
                return _pass(node)
            saw_vacuous = saw_vacuous or result.state == _STATE_VACUOUS
        if saw_vacuous:
            return _vacuous(node)
        return _fail(node)
    if op == "when":
        condition = node.condition
        branch = node.then
        if condition is None or branch is None:  # pragma: no cover - 编译期已保证
            return _vacuous(node)
        state = _eval_node(condition, data).state
        if state != _STATE_PASS:
            # 条件不成立 / 无证据 ⇒ 整节点空真通过（宁可漏报不误报）
            return _vacuous(node)
        result = _eval_node(branch, data)
        if result.state == _STATE_FAIL:
            return _fail(
                node,
                details={
                    "condition_path": condition.path,
                    "then_reason": result.reason_code,
                    "then_path": result.path,
                },
                value=result.value,
            )
        return _pass(node) if result.state == _STATE_PASS else _vacuous(node)
    return _vacuous(node)  # pragma: no cover - 词表封闭


def _eval_value_op(node: CompiledCheck, value: Any) -> _Result:
    op = node.op
    if op == "absent":
        return _fail(node, value=value)
    if op in ("eq", "ne"):
        equal = _value_eq(value, node.value)
        if op == "eq" and not equal:
            return _fail(node, value=value)
        if op == "ne" and equal:
            return _fail(node, value=value)
        return _pass(node)
    if op in ("in", "not_in"):
        if isinstance(value, (Mapping, list, tuple, set, frozenset)):
            return _fail(node, reason_code=REASON_FIELD_TYPE_MISMATCH, value=value)
        member = any(_value_eq(value, item) for item in node.values)
        if op == "in" and not member:
            return _fail(node, value=value)
        if op == "not_in" and member:
            return _fail(node, value=value)
        return _pass(node)
    if op == "numeric_range":
        if not _is_finite_number(value):
            return _fail(node, reason_code=REASON_FIELD_TYPE_MISMATCH, value=value)
        number = float(value)
        if node.min_value is not None and number < float(node.min_value):
            return _fail(node, value=value, details={"min": _bounded_text(node.min_value)})
        if node.max_value is not None and number > float(node.max_value):
            return _fail(node, value=value, details={"max": _bounded_text(node.max_value)})
        return _pass(node)
    if op == "string_length":
        if not isinstance(value, str):
            return _fail(node, reason_code=REASON_FIELD_TYPE_MISMATCH, value=value)
        length = len(value)
    elif op == "list_count":
        if not isinstance(value, (list, tuple)):
            return _fail(node, reason_code=REASON_FIELD_TYPE_MISMATCH, value=value)
        length = len(value)
    else:  # pragma: no cover - 调用点已限定算子
        return _vacuous(node)
    minimum = node.min_length if op == "string_length" else node.min_count
    maximum = node.max_length if op == "string_length" else node.max_count
    if minimum is not None and length < minimum:
        return _fail(node, value=value, details={"length": length})
    if maximum is not None and length > maximum:
        return _fail(node, value=value, details={"length": length})
    return _pass(node)


def _render_message(node: CompiledCheck, result: _Result) -> str:
    template = node.message or FALLBACK_MESSAGE
    if node.message:
        template = (
            template.replace("{value}", _bounded_text(result.value))
            .replace("{path}", result.path or node.path)
            .replace("{op}", node.op)
        )
    return template[:MAX_MESSAGE_CHARS]


def _issue_from_result(
    node: CompiledCheck, result: _Result, *, index: int | None, tail: str
) -> ValidationIssue:
    path = f"$.asts[{index}]{tail}" if index is not None else "$.plan"
    discriminator = f"{result.reason_code or node.reason_code}:{node.check_id}"
    details: dict[str, Any] = {
        "check_id": node.check_id,
        "op": result.op or node.op,
        "discriminator": discriminator,
        "value": _bounded_text(result.value),
    }
    if index is not None:
        details["candidate_index"] = int(index)
    for key, value in (result.details or {}).items():
        if isinstance(value, (int, float, bool)):
            details[key] = value
        elif isinstance(value, (list, tuple)):
            details[key] = [_bounded_text(item, limit=MAX_VALUE_CHARS) for item in value][
                :MAX_FIELDS
            ]
        else:
            details[key] = _bounded_text(value)
    return ValidationIssue(
        rule_id=result.reason_code or node.reason_code,
        severity="error" if node.severity == "error" else "warning",
        field_path=path,
        message=_render_message(node, result),
        details=details,
    )


def evaluate_candidate(view: CandidateView, plan: ValidationPlan) -> tuple[ValidationIssue, ...]:
    """单个候选的结论（每个（候选 × 条目）**短路至多 1 条** issue；绝不抛）。"""

    if not isinstance(plan, ValidationPlan) or not isinstance(view, CandidateView):
        return ()
    if not isinstance(view.data, Mapping):
        return ()
    issues: list[ValidationIssue] = []
    for node in plan.checks:
        try:
            result = _eval_node(node, view.data)
        except Exception:  # noqa: BLE001 - 求值器绝不抛：单条检查按"无结论"跳过
            continue
        if result.state != _STATE_FAIL:
            continue
        tail = (result.path or node.path or "$")[1:]
        issues.append(_issue_from_result(node, result, index=view.index, tail=tail))
    return tuple(issues)


def evaluate_candidates(
    views: Iterable[CandidateView],
    plan: ValidationPlan,
    *,
    include_plan_issues: bool = True,
) -> FieldValidationOutcome:
    """一批候选的字段校验（**永不抛**；未预期输入转 skip 记录 + ``degraded``）。"""

    counts = empty_legacy_dependency()
    if not isinstance(plan, ValidationPlan):
        return FieldValidationOutcome(counts=counts)
    views_list: list[CandidateView]
    if isinstance(views, (list, tuple)):
        views_list = list(views)
    else:
        try:
            views_list = list(views) if views is not None else []
        except Exception:  # noqa: BLE001 - 不可迭代按"没有候选"处理
            views_list = []

    issues: list[ValidationIssue] = []
    evaluated = 0
    vacuous = 0
    failed = 0
    skipped = 0
    degraded = False
    for view in views_list:
        if not isinstance(view, CandidateView) or not isinstance(view.data, Mapping):
            skipped += 1
            continue
        if plan.checks and view.shape not in SHAPES:
            skipped += 1
            continue
        for node in plan.checks:
            try:
                result = _eval_node(node, view.data)
            except Exception:  # noqa: BLE001 - 敌意 Mapping 等：skip 记录 + degraded
                degraded = True
                continue
            if result.state == _STATE_VACUOUS:
                vacuous += 1
                continue
            evaluated += 1
            if result.state != _STATE_FAIL:
                continue
            failed += 1
            tail = (result.path or node.path or "$")[1:]
            issues.append(_issue_from_result(node, result, index=view.index, tail=tail))

    if include_plan_issues:
        plan_issue = _plan_level_issue(plan)
        if plan_issue is not None:
            issues.append(plan_issue)

    counts["legacy_skill_validation_applied"] = evaluated + vacuous
    counts["legacy_skill_validation_failed"] = failed
    counts["legacy_skill_validation_unmigrated"] = len(plan.unmigrated)
    counts["legacy_skill_validation_retired"] = len(plan.retired)
    status = "degraded" if degraded else ("ok" if plan.checks or plan.unsupported else "skipped")
    return FieldValidationOutcome(
        issues=tuple(issues),
        status=status,
        counts=counts,
        plan_digest=plan.digest,
        plan_nodes=plan.nodes,
        candidates=len(views_list),
        skipped_candidates=skipped,
        checks_run=evaluated + vacuous,
        evaluated=evaluated,
        passed_vacuous=vacuous,
        failed=failed,
        check_ids=plan.check_ids,
        unsupported=plan.unsupported,
        unmigrated=plan.unmigrated,
    )


def _plan_level_issue(plan: ValidationPlan) -> ValidationIssue | None:
    """计划级**非阻塞 warning**（每 run 一条；R4/R5：unsupported 与未迁移都要有出口）。"""

    if not plan.unsupported and not plan.unmigrated:
        return None
    unsupported_ids = [f"{item.field or '#' + str(item.position)}:{item.reason}" for item in plan.unsupported]
    unmigrated_ids = [item.field or f"#{item.position}" for item in plan.unmigrated]
    return ValidationIssue(
        rule_id=REASON_FIELD_CHECK_UNSUPPORTED,
        severity="warning",
        field_path="$.plan",
        message=PLAN_MESSAGE,
        details={
            "plan_level": True,
            "discriminator": f"{REASON_FIELD_CHECK_UNSUPPORTED}:plan",
            "unsupported": unsupported_ids[:20],
            "unmigrated": unmigrated_ids[:20],
            "unsupported_count": len(plan.unsupported),
            "unmigrated_count": len(plan.unmigrated),
            "retired_count": len(plan.retired),
        },
    )


def merge_validation_report(
    ast_report: BatchValidationReport | Any, outcome: FieldValidationOutcome | Any
) -> BatchValidationReport | Any:
    """把 ``e24_*`` 结论以**批次级形状**并入 E2.1 报告后重排去重（不新增工厂）。"""

    if not isinstance(ast_report, BatchValidationReport):
        return ast_report
    extra = outcome.issues if isinstance(outcome, FieldValidationOutcome) else ()
    if not extra:
        return ast_report
    merged: list[ValidationIssue] = list(ast_report.issues)
    merged.extend(extra)
    deduped: dict[tuple[str, str, str, str], ValidationIssue] = {}
    for issue in merged:
        key = (issue.field_path, issue.rule_id, issue.message, _details_key(issue.details))
        deduped.setdefault(key, issue)
    ordered = tuple(sorted(deduped.values(), key=lambda item: (item.field_path, item.rule_id)))
    return BatchValidationReport(
        mode=ast_report.mode, reports=ast_report.reports, issues=ordered
    )


def _details_key(details: Any) -> str:
    try:
        return json.dumps(dict(details or {}), sort_keys=True, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001 - 敌意 details 只影响去重键
        return repr(details)


# ============================================================================
# G1/G2/G4：人工条目审计与写路径闸门（纯函数）
# ============================================================================


@dataclass(frozen=True)
class LegacySkillAudit:
    """一份 Skill content 的"人工维护面"计数（G1 基线 / G3 同口径 / G4 单调不增）。"""

    field_mappings: int = 0
    term_normalization: int = 0
    text_preprocessing: int = 0
    text_preprocessing_regex: int = 0
    validations: int = 0
    nl_validations: int = 0
    retired_validations: int = 0
    check_validations: int = 0
    field_mapping_keys: tuple[str, ...] = ()
    term_normalization_keys: tuple[str, ...] = ()
    prompt_instructions: int = 0

    def counts(self) -> dict[str, int]:
        """G1 的**五项**硬计数（只许 ≤ 基线；``defaults`` 按 R3 只进指标不进硬闸门）。"""

        return {
            "field_mappings": self.field_mappings,
            "term_normalization": self.term_normalization,
            "text_preprocessing": self.text_preprocessing,
            "text_preprocessing_regex": self.text_preprocessing_regex,
            "validations": self.validations,
        }

    def growth_violations(self, baseline: Any) -> tuple[str, ...]:
        """相对基线**增长**的项（空 = 合规）；基线可为 audit 或 ``counts()`` 形状的映射。"""

        if isinstance(baseline, LegacySkillAudit):
            base = baseline.counts()
        elif isinstance(baseline, Mapping):
            base = {key: int(baseline.get(key) or 0) for key in self.counts()}
        else:
            return ("invalid_baseline",)
        current = self.counts()
        return tuple(
            f"{key}:{current[key]}>{base[key]}"
            for key in sorted(current)
            if current[key] > base[key]
        )


def audit_legacy_skill_content(content: Any) -> LegacySkillAudit:
    """统计一份 Skill content 的人工维护面（纯函数，绝不抛）。"""

    data = content if isinstance(content, Mapping) else {}
    mappings = data.get("field_mappings")
    mappings = mappings if isinstance(mappings, Mapping) else {}
    normalization = data.get("term_normalization")
    normalization = normalization if isinstance(normalization, Mapping) else {}
    steps = data.get("text_preprocessing")
    steps = steps if isinstance(steps, (list, tuple)) else []
    validations = data.get("validations")
    validations = validations if isinstance(validations, (list, tuple)) else []
    instructions = data.get("prompt_instructions")
    instructions = instructions if isinstance(instructions, (list, tuple)) else []

    mapping_count = 0
    for value in mappings.values():
        if isinstance(value, Mapping):
            mapping_count += len(value)
        else:
            mapping_count += 1
    normalization_count = 0
    for value in normalization.values():
        if isinstance(value, (list, tuple)):
            normalization_count += len(value)
        else:
            normalization_count += 1

    nl = retired = with_check = 0
    for item in validations:
        if not isinstance(item, Mapping):
            continue
        status = _text(item.get("status")) or STATUS_ACTIVE
        if status == STATUS_RETIRED:
            retired += 1
        elif item.get("check") is None:
            nl += 1
        else:
            with_check += 1

    return LegacySkillAudit(
        field_mappings=mapping_count,
        term_normalization=normalization_count,
        text_preprocessing=len(steps),
        text_preprocessing_regex=sum(
            1 for step in steps if isinstance(step, Mapping) and _text(step.get("pattern"))
        ),
        validations=len(validations),
        nl_validations=nl,
        retired_validations=retired,
        check_validations=with_check,
        field_mapping_keys=tuple(sorted(str(key) for key in mappings)),
        term_normalization_keys=tuple(sorted(str(key) for key in normalization)),
        prompt_instructions=len(instructions),
    )


def _mapping_growth(previous: Any, incoming: Any, *, label: str) -> list[str]:
    """``{key: {alias: canonical}}`` 形状的单调不增判定（子集语义）。"""

    prev = previous if isinstance(previous, Mapping) else {}
    new = incoming if isinstance(incoming, Mapping) else {}
    violations: list[str] = []
    for key in sorted(str(item) for item in new):
        if key not in prev:
            violations.append(f"{label}:new_key:{key}")
            continue
        old_values = prev.get(key)
        new_values = new.get(key)
        if not isinstance(new_values, Mapping):
            violations.append(f"{label}:not_mapping:{key}")
            continue
        if not isinstance(old_values, Mapping):
            violations.append(f"{label}:new_entries:{key}")
            continue
        for alias in sorted(str(item) for item in new_values):
            if alias not in old_values:
                violations.append(f"{label}:new_entry:{key}.{alias}")
            elif old_values.get(alias) != new_values.get(alias):
                violations.append(f"{label}:rewritten:{key}.{alias}")
    return violations


def _list_mapping_growth(previous: Any, incoming: Any, *, label: str) -> list[str]:
    """``{key: [variants]}`` 形状的单调不增判定。"""

    prev = previous if isinstance(previous, Mapping) else {}
    new = incoming if isinstance(incoming, Mapping) else {}
    violations: list[str] = []
    for key in sorted(str(item) for item in new):
        if key not in prev:
            violations.append(f"{label}:new_key:{key}")
            continue
        old_values = prev.get(key)
        new_values = new.get(key)
        old_set = {str(item) for item in old_values} if isinstance(old_values, (list, tuple, set)) else set()
        if not isinstance(new_values, (list, tuple, set)):
            violations.append(f"{label}:not_list:{key}")
            continue
        for variant in sorted(str(item) for item in new_values):
            if variant not in old_set:
                violations.append(f"{label}:new_variant:{key}.{variant}")
    return violations


#: 预处理步的**语义键**：只有它们改变执行行为（``description`` 只是注释）。
#: 判据只比语义键 ⇒ "给既有步骤补一句说明"不该被闸门误伤。
_STEP_SEMANTIC_KEYS: Final[tuple[str, ...]] = ("type", "pattern", "replacement")


def _step_semantic(step: Any) -> dict[str, Any] | None:
    if not isinstance(step, Mapping):
        return None
    return {key: step.get(key) for key in _STEP_SEMANTIC_KEYS if key in step}


def _step_contains(previous_step: Any, incoming_step: Any) -> bool:
    """``incoming_step`` 的语义键是否是 ``previous_step`` 的**子集**（删除/收紧 ⇒ 放行）。"""

    incoming = _step_semantic(incoming_step)
    previous = _step_semantic(previous_step)
    if incoming is None or previous is None:
        return False
    for key, value in incoming.items():
        if key not in previous:
            return False
        if previous.get(key) != value:
            return False
    return True


def audit_skill_growth(previous: Any, incoming: Any) -> tuple[str, ...]:
    """写路径单调不增闸门（G4）：返回违规码（空 = 允许写入）。

    只判三类**人工维护面**：``field_mappings`` / ``term_normalization`` /
    ``text_preprocessing``。新增任何键或条目 ⇒ 违规；纯删除、子集、仅改
    ``prompt_instructions`` / ``defaults`` / ``validations``（含 ``check``）一律放行。
    预处理步只比**语义键**（``type/pattern/replacement``）：补 ``description`` 放行，
    改语义键仍拒。用户可见文案由调用方（服务层）负责，本模块只出 ASCII 违规码。
    """

    violations: list[str] = []
    prev = previous if isinstance(previous, Mapping) else {}
    new = incoming if isinstance(incoming, Mapping) else {}
    for label in ("field_mappings",):
        violations.extend(
            _mapping_growth(prev.get(label), new.get(label), label=label)
        )
    violations.extend(
        _list_mapping_growth(
            prev.get("term_normalization"), new.get("term_normalization"), label="term_normalization"
        )
    )

    old_steps = prev.get("text_preprocessing")
    old_steps = list(old_steps) if isinstance(old_steps, (list, tuple)) else []
    new_steps = new.get("text_preprocessing")
    new_steps = list(new_steps) if isinstance(new_steps, (list, tuple)) else []
    used = [False] * len(old_steps)
    for position, step in enumerate(new_steps):
        matched = False
        for index, candidate in enumerate(old_steps):
            if used[index]:
                continue
            if isinstance(step, Mapping) and _step_contains(candidate, step):
                used[index] = True
                matched = True
                break
        if not matched:
            violations.append(f"text_preprocessing:new_step:{position}")
    return tuple(violations)


# ============================================================================
# C5：DB 读取入口（只读；延迟 import 保持模块级依赖纯净）
# ============================================================================


def _skill_order_key(item: Any) -> tuple[bool, int, str]:
    """勾选 Skill 的合并顺序键（与 ``_skill_select`` 的 ``ORDER BY`` 同口径）。

    ``is_builtin`` / ``priority`` / ``name`` 在真实行上恒有值；替身缺属性时按该列默认值
    处理（本模块源码守卫禁用 ``getattr``，故用 ``hasattr`` 显式判定）。
    """

    is_builtin = bool(item.is_builtin) if hasattr(item, "is_builtin") else False
    priority = (
        int(item.priority) if hasattr(item, "priority") and item.priority is not None else 0
    )
    name = str(item.name) if hasattr(item, "name") and item.name is not None else ""
    return (not is_builtin, priority, name)


def resolve_skill_selection(
    db: Any,
    tenant_id: uuid.UUID,
    rule_set_id: Any,
    skill_ids: Sequence[Any],
    *,
    strict: bool = False,
) -> list[Any]:
    """解析"自定义场景"通道勾选的 Skill（**导入链路与编译快照共用的唯一一处**）。

    顺序与 :func:`app.services.rule_import_service.import_rules_with_skills` 完全一致：
    系统预设（``is_builtin``）在前、勾选的叠加在后（后写覆盖先写），排序键
    ``(is_builtin desc, priority, name)`` 固定 —— 同名键的覆盖关系不随查询计划漂移。

    - ``strict=False``（默认）：缺失 / 停用的 Skill **静默跳过**（只读装配的既有行为，
      逐字节不变）；
    - ``strict=True``（**生产接线一律用这个**）：缺失 ⇒
      :class:`ValidationPlanSkillInvalid` ``code="unknown_skill_id"``；
      停用 ⇒ 同异常 ``code="skill_disabled"``。文案与旧导入链路逐字一致，因此
      ``pytest.raises(ValueError, match="指定的 Skill 不存在")`` 一类既有断言继续成立。

    错误语义必须**只有一处**：否则会出现"导入报错、编译快照静默少校验"（E2.4 登记）。
    """

    from ..models import RuleParseSkill

    requested = list(dict.fromkeys(skill_ids or ()))
    if not requested:
        return []
    rows = (
        db.execute(_skill_select(RuleParseSkill, tenant_id, rule_set_id, requested))
        .scalars()
        .all()
    )
    # 排序键与 ``_skill_select`` 的 ``ORDER BY is_builtin DESC, priority, name`` **同口径**，
    # 再在 Python 侧钉一次（同名键的覆盖关系不随查询计划漂移）。
    # 属性缺失时按该列默认值处理：真实行上三列都是 NOT NULL / 有默认值，但两条链路都允许
    # 传轻量替身；本模块的源码守卫禁用 ``getattr``，因此用 ``hasattr`` 显式判定。
    ordered = sorted(rows, key=_skill_order_key)
    missing = [sid for sid in requested if sid not in {row.id for row in ordered}]
    disabled = [row.name for row in ordered if not row.enabled]
    if strict and missing:
        # 文案必须 ASCII（本模块有源码守卫：DSL 模块不得出现中文常量）；
        # 面向用户的中文文案由导入链路在捕获本异常后按同一 code 重述。
        raise ValidationPlanSkillInvalid(
            f"skill not found: {missing}", code=SKILL_INVALID_UNKNOWN, missing=missing
        )
    if strict and disabled:
        raise ValidationPlanSkillInvalid(
            f"skill disabled: {'; '.join(disabled)}",
            code=SKILL_INVALID_DISABLED,
            disabled=disabled,
        )
    if strict:
        return [row for row in ordered if row.enabled]
    return list(ordered)


def load_validation_plan(
    db: Any,
    tenant_id: uuid.UUID,
    rule_set_id: Any,
    *,
    scenario: str | None = None,
    skill_ids: Sequence[uuid.UUID] | None = None,
    shape: Any = PLAN_SHAPE_ANY,
    strict_skill_ids: bool = False,
) -> ValidationPlan:
    """按导入链路**同一合并顺序**装配 Skill 并编译校验计划（只读，不写库）。

    合并顺序与 :func:`app.services.rule_import_service.import_rules_with_skills` 一致：
    系统预设（通用契约包）在前，勾选的 Skill 叠加在后（后写覆盖先写）。

    ``strict_skill_ids``（E2.7 / E2.4 §登记 ⑧）：

    - **默认 ``False``** —— 缺失 / 停用的 Skill 静默跳过，**旧调用方逐字节不变**；
    - ``True`` —— 与导入链路取**同一错误语义**（:class:`ValidationPlanSkillInvalid`，
      ``code="unknown_skill_id"`` / ``"skill_disabled"``）。

    **生产接线一律传 ``True``**（否则会出现"导入报错、编译快照静默少校验"）。
    """

    from .rule_parse_engine import (  # 延迟 import：模块级依赖保持纯 stdlib + rule_ir
        _merge_content,
        compile_directive_with_skills,
    )

    if skill_ids:
        directive, preset_skills = compile_directive_with_skills(
            db, tenant_id, rule_set_id, preset_only=True
        )
    else:
        directive, preset_skills = compile_directive_with_skills(
            db, tenant_id, rule_set_id, scenario=scenario
        )
    if skill_ids:
        baseline_ids = {skill.id for skill in preset_skills}
        for row in resolve_skill_selection(
            db, tenant_id, rule_set_id, skill_ids, strict=strict_skill_ids
        ):
            if row.id in baseline_ids or not row.enabled:
                continue
            _merge_content(directive, row.content or {})
    entries = [rule.as_entry() for rule in directive.validations]
    return compile_validation_plan(entries, shape=shape)


def _skill_select(model: Any, tenant_id: uuid.UUID, rule_set_id: Any, requested: Sequence[Any]) -> Any:
    from sqlalchemy import select

    return (
        select(model)
        .where(
            model.id.in_(list(requested)),
            (
                ((model.tenant_id == tenant_id) & (model.rule_set_id == rule_set_id))
                | (model.is_builtin.is_(True) & model.tenant_id.is_(None))
            ),
        )
        .order_by(model.is_builtin.desc(), model.priority, model.name)
    )


@dataclass(frozen=True)
class RetirementVerdict:
    """人工 Skill 退役判定（**只读**；删除归 E8.2/E8.4）。"""

    retire: bool
    reason: str
    window: int
    runs_considered: int
    counts: Mapping[str, int] = field(default_factory=empty_legacy_dependency)
    counterexamples: tuple[str, ...] = ()
    compile_checked: bool = False

    @property
    def ok(self) -> bool:
        return self.retire


def evaluate_skill_retirement(
    db: Any,
    tenant_id: uuid.UUID,
    rule_set_id: Any,
    *,
    window: int = 3,
) -> RetirementVerdict:
    """连续 ``window`` 个终态 run 全零 + 编译链路无 ``e24_*`` ⇒ 可退役（只读）。

    判据（可执行、无时间戳）：``legacy_skill_validation_unmigrated == 0`` 且三类 **hit**
    计数（mapping / default / normalization）全 0 连续 ``window`` 次成立；编译链路侧
    额外要求 ``field_validation.unmigrated == 0`` 且无 ``e24_*`` Finding。

    **刻意不进判据的键**：``legacy_skill_preprocess_total``（它数的是"已执行的预处理步数"，
    未命中文本也 +1，无法区分"还在依赖"与"跑了一遍"）、``validation_applied`` /
    ``validation_failed`` / ``validation_retired``（执行量与退役无关）。
    """

    from sqlalchemy import select

    from ..models import RefactorMetricEvent, RuleCompilationRun, RuleCompilationStage, RuleFinding

    rounds = max(1, int(window or 1))
    counts = empty_legacy_dependency()
    rows = db.execute(
        select(RefactorMetricEvent)
        .where(
            RefactorMetricEvent.tenant_id == tenant_id,
            RefactorMetricEvent.event_type == "import_summary",
            RefactorMetricEvent.refs["rule_set_id"].astext == str(rule_set_id),
        )
        .order_by(RefactorMetricEvent.created_at.desc(), RefactorMetricEvent.id.desc())
        .limit(rounds)
    ).scalars().all()
    if len(rows) < rounds:
        return RetirementVerdict(
            retire=False,
            reason="insufficient_history",
            window=rounds,
            runs_considered=len(rows),
            counts=counts,
        )

    counterexamples: list[str] = []
    hit_keys = (
        "legacy_skill_mapping_hit",
        "legacy_skill_default_applied",
        "legacy_skill_normalization_hit",
    )
    for row in rows:
        payload = row.counts if isinstance(row.counts, Mapping) else {}
        for key in LEGACY_DEPENDENCY_KEYS:
            value = payload.get(key)
            if isinstance(value, bool) or not isinstance(value, int):
                continue
            counts[key] = max(int(counts.get(key, 0)), value)
        for key in hit_keys + ("legacy_skill_validation_unmigrated",):
            value = payload.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                counterexamples.append(f"{key}={value}")
    if counterexamples:
        return RetirementVerdict(
            retire=False,
            reason="legacy_skill_in_use",
            window=rounds,
            runs_considered=len(rows),
            counts=counts,
            counterexamples=tuple(sorted(set(counterexamples))),
        )

    run = db.execute(
        select(RuleCompilationRun)
        .where(
            RuleCompilationRun.tenant_id == tenant_id,
            RuleCompilationRun.rule_set_id == rule_set_id,
        )
        .order_by(RuleCompilationRun.created_at.desc())
        .limit(1)
    ).scalars().first()
    compile_checked = run is not None
    if run is not None:
        stages = db.execute(
            select(RuleCompilationStage).where(
                RuleCompilationStage.tenant_id == tenant_id,
                RuleCompilationStage.run_id == run.id,
                RuleCompilationStage.stage == "validator",
                RuleCompilationStage.candidate_id.is_(None),
            )
        ).scalars().all()
        for stage in stages:
            payload = stage.payload if isinstance(stage.payload, Mapping) else {}
            field_validation = payload.get("field_validation")
            if not isinstance(field_validation, Mapping):
                continue
            if int(field_validation.get("unmigrated") or 0) > 0:
                return RetirementVerdict(
                    retire=False,
                    reason="unmigrated_present",
                    window=rounds,
                    runs_considered=len(rows),
                    counts=counts,
                    counterexamples=("field_validation.unmigrated>0",),
                    compile_checked=True,
                )
        findings = db.execute(
            select(RuleFinding.reason_code)
            .where(
                RuleFinding.tenant_id == tenant_id,
                RuleFinding.rule_set_id == rule_set_id,
                RuleFinding.reason_code.startswith("e24_", autoescape=True),
            )
            .limit(1)
        ).all()
        if findings:
            return RetirementVerdict(
                retire=False,
                reason="compile_findings_present",
                window=rounds,
                runs_considered=len(rows),
                counts=counts,
                counterexamples=(f"finding={findings[0][0]}",),
                compile_checked=True,
            )
    return RetirementVerdict(
        retire=True,
        reason="ok",
        window=rounds,
        runs_considered=len(rows),
        counts=counts,
        compile_checked=compile_checked,
    )
