# -*- coding: utf-8 -*-
"""Task E5.1：从 ``RuleSetVersion`` 编译 ``ExtractionPlan``（规则决定找什么信息）。

**一句话**：规则（LLM 产出的 AST）决定"要找什么"，本模块把它编译成可检索、可完成、
可风控的抽取计划；**不生成也不改名 need 身份**（``need_id`` 由 LLM 在 AST 里声明）。

三层职责：

1. **纯核（零 DB / 零 LLM / 零时钟）**：``collect_requirements`` / ``assemble_needs`` /
   ``risk_level_for`` / ``plan_digest`` / ``rule_digest`` / ``derive_need_key``
   —— 六步里的①③④⑤（汇总、条件字段、合并、完成条件与风险）全在这里；
2. **落库面**：``plan_for_review_task`` —— 读版本事实、调 LLM 生成语义查询、按
   ``(tenant, task, schema_version, planner_version)`` 幂等落 ``extraction_plans`` /
   ``extraction_needs``，并把"计划不出来 / LLM 不可用 / 同键异签名 / 新概念"落成 Finding；
3. **接线**：``review_service`` 在 pin 解析之后调用一次（``off`` / legacy / 无版本 ⇒ ``None``，
   零 LLM、零写、零 Finding）。

**身份纪律（Q2 / 红线 1）**：``need_key`` ≡ AST 里 LLM 声明的 ``need_id`` 原文；
只有**没有 need_id 的 legacy 需求**才走内容寻址派生
``need.derived.<sha256(canonical_json({object_type,field,aggregate,value_type,unit}))[:12]>``
（顺序无关、可重放、**绝不自建人工映射表**）。

**智能优先（红线 4）**：语义查询由 LLM 生成，**没有**"省 Token 跳过 LLM"的开关；
LLM 失败才降级到**规则自己的原文**，且必须发非阻塞 Finding、抬到 ``risk ≥ medium``、
把 ``query_source`` 标成 ``rule_text_fallback``（E5.4 必须把它当"没查过"）。

**零新开关**：复用既有 mode 键 ``review.evidence_plan_v2_mode``（``MODE_KEYS`` 恒 10）；
批次 ``PLANNER_BATCH_NEEDS=20`` 是**结构常量**，不是 KNOB。
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models.evidence import ExtractionNeed, ExtractionPlan
from ..models.rule_lifecycle import (
    RuleCompilationRun,
    RuleIdentity,
    RuleRevision,
    RuleSetVersion,
    RuleSetVersionItem,
)
from ..prompt_templates import get_prompt_default
from ..rule_ir import canonical_json
from ..rule_ir.schema import NEED_ID_RE
from ..schemas.evidence_plan import (
    ACCEPT_STATUSES,
    COMPLETION_CONDITION_VERSION,
    DERIVED_NEED_DIGEST_CHARS,
    DERIVED_NEED_PREFIX,
    ESCALATE_STATUSES,
    INSUFFICIENT_STATUSES,
    LEGACY_PROJECTION_STATUS,
    MAX_SCOPE_NAMES,
    MAX_SEMANTIC_QUERY_CHARS,
    NEED_ROLES,
    NORMALIZATION_DECLARE,
    PAGE_SCOPE_DOCUMENT,
    PLAN_ESCALATE_WHEN,
    PLAN_NON_TERMINAL_STATUSES,
    PLAN_SATISFIED_WHEN,
    PLAN_SCHEMA_VERSION,
    PLAN_UNRESOLVED_POLICY,
    RISK_RANK,
    TEXTUAL_VALUE_TYPES,
    VALUE_TYPE_TO_FACT_TYPE,
    PlannerNeedQuery,
    PlannerNeedsResponse,
)
from . import ontology_resolver, review_version_pin

logger = logging.getLogger(__name__)

# ============================================================================
# 常量（版本 / 开关 / 批次 / 提示词 / 原因码）
# ============================================================================

#: 计划器版本（进 ``extraction_plans.planner_version``；升版 ⇒ 新行）。
PLANNER_VERSION: Final[str] = "evidence_planner/1"

#: 复用的既有 mode 键（E0.3 的第十个开关之一；**绝不新增**开关）。
PLANNER_MODE_KEY: Final[str] = "review.evidence_plan_v2_mode"

#: 计划器模式（与 ``evidence_ingest_service`` 同口径：``canary`` 解析后等同 ``live``）。
MODE_OFF: Final[str] = "off"
MODE_SHADOW: Final[str] = "shadow"
MODE_LIVE: Final[str] = "live"
PLANNER_MODES: Final[tuple[str, ...]] = (MODE_OFF, MODE_SHADOW, MODE_LIVE)

#: **结构常量**（不是 KNOB）：一批最多送多少条 need 给 LLM。
PLANNER_BATCH_NEEDS: Final[int] = 20

#: 两个提示词键（租户可覆盖，默认值在 ``app.prompt_templates``；与 E2.3 同通道）。
PLANNER_PROMPT_KEYS: Final[tuple[str, ...]] = (
    "evidence_planner.needs.system",
    "evidence_planner.needs.user",
)
PLANNER_SYSTEM_KEY: Final[str] = PLANNER_PROMPT_KEYS[0]
PLANNER_USER_KEY: Final[str] = PLANNER_PROMPT_KEYS[1]

#: LLM 调用参数（与 E2.3 同口径：确定性、关思维链、限制长度）。
PLANNER_LLM_CALL_PARAMS: Final[dict[str, Any]] = {
    "temperature": 0.0,
    "max_tokens": 4096,
    "disable_thinking": True,
}

#: LLM 失败原因码（**与 E2.3 同一口径**；由测试断言两处逐字相等）。
PLANNER_LLM_ERROR_CODES: Final[tuple[str, ...]] = (
    "llm_unavailable",
    "llm_output_invalid",
    "llm_output_truncated",
    "llm_output_empty",
)

#: 重试次数（"带错误码重试 1 次"，与 E2.3 一致）。
PLANNER_RETRY_LIMIT: Final[int] = 1

#: 截断类 JSON 错误的特征（``llm_client`` 只给 ``invalid_response``）。
_TRUNCATION_HINTS: Final[tuple[str, ...]] = (
    "unterminated",
    "expecting ',' delimiter",
    "expecting value",
    "unexpected end",
    "truncated",
)

#: 语义查询来源（``llm`` = 模型给的；``rule_text_fallback`` = 规则原文兜底 ⇒ E5.4 视为"没查过"）。
QUERY_SOURCE_LLM: Final[str] = "llm"
QUERY_SOURCE_RULE_TEXT: Final[str] = "rule_text_fallback"
QUERY_SOURCES: Final[tuple[str, ...]] = (QUERY_SOURCE_LLM, QUERY_SOURCE_RULE_TEXT)

#: 第四张 Finding 映射表（Q8：**全兜底**；5 码 → 同一非阻塞 warning 类型）。
#: **不改** E2.3 的三张表（``COMPILER_PROMPT_KEYS == 12`` 与那三张表被三处测试冻结）。
PLANNER_FINDING_TYPES: Mapping[str, str] = {
    "evidence_plan_unresolved": "evidence_plan_unresolved",
    "planner_llm_unavailable": "evidence_plan_unresolved",
    "planner_llm_omitted_need": "evidence_plan_unresolved",
    "need_identity_conflict": "evidence_plan_unresolved",
    "planner_novel_concept": "evidence_plan_unresolved",
}

#: 未登记原因码的兜底类型（**绝不 KeyError**）。
PLANNER_FINDING_DEFAULT_TYPE: Final[str] = "evidence_plan_unresolved"
PLANNER_FINDING_SEVERITY: Final[str] = "warning"
PLANNER_FINDING_BLOCKING: Final[bool] = False

#: Finding 目标种类（本模块只发 need 级；``"need"`` 由 E5.1 加进词表）。
PLANNER_FINDING_TARGET_KIND: Final[str] = "need"

#: 单份计划最多落多少条 Finding（安全阀；被丢弃的条数进 stats，**不静默**）。
MAX_PLANNER_FINDINGS: Final[int] = 200

#: 本体召回进 scope / 提示词的最低分（确定性召回的下限，不是业务阈值）。
ONTOLOGY_HINT_MIN_SCORE: Final[float] = 0.60

#: 终态 need 状态（重跑**不复位**：证据已定的结论不因重规划丢失）。
TERMINAL_NEED_STATUSES: Final[tuple[str, ...]] = ("satisfied", "unsatisfied", "escalated", "skipped")

#: 规则侧字段取值的合法键（``evidence_requirements`` 子键闭集的口径）。
_SIDE_KEYS: Final[tuple[str, str]] = ("subject", "object")


# ============================================================================
# 纯核 ①：数据结构
# ============================================================================


@dataclass(frozen=True)
class RevisionMember:
    """版本里的一个**不可变修订成员**（纯数据；DB 面从 ``rule_set_version_items`` 读）。"""

    ordinal: int
    rule_key: str
    ast: Mapping[str, Any]
    revision_id: uuid.UUID | None = None
    rule_no: int = 0
    origin: str = ""
    legacy_uncompiled: bool = False


@dataclass(frozen=True)
class NeedSource:
    """一条**声明**出来的需求（可能与其他规则的同名需求合并）。"""

    need_key: str
    declared_need_id: str | None
    rule_key: str
    ordinal: int
    object_type: str
    field: str
    aggregate: str | None = None
    value_type: str | None = None
    unit: str | None = None
    currency: str | None = None
    roles: tuple[str, ...] = ()
    rule_statement: str = ""
    obligation: str | None = None
    operator: str | None = None
    counterpart_literal: bool = False
    rule_has_field_target: bool = False
    revision_id: uuid.UUID | None = None
    rule_no: int = 0
    derivation: Mapping[str, Any] | None = None

    @property
    def signature(self) -> tuple[str, str, str | None, str | None, str | None]:
        """需求签名（合并判据的**辅助**：同 ``need_key`` 异签名 ⇒ 冲突，不静默合并）。"""

        return (self.object_type, self.field, self.aggregate, self.value_type, self.unit)

    @property
    def legacy_requirement(self) -> bool:
        """``True`` = AST 里没有合法 ``need_id``，键由内容寻址派生。"""

        return self.declared_need_id is None

    def as_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "need_key": self.need_key,
            "rule_key": self.rule_key,
            "ordinal": int(self.ordinal),
            "object_type": self.object_type,
            "field": self.field,
            "roles": list(self.roles),
        }
        for key in ("aggregate", "value_type", "unit", "currency"):
            value = getattr(self, key)
            if value is not None:
                payload[key] = value
        if self.derivation is not None:
            payload["derivation"] = dict(self.derivation)
        return payload


@dataclass(frozen=True)
class PlannedNeed:
    """计划里的一条 need（``ExtractionNeed`` 行的纯数据形态）。"""

    need_key: str
    semantic_query: str
    query_source: str
    object_scope: Mapping[str, Any]
    fact_type: str | None
    risk_level: str
    completion_condition: Mapping[str, Any]
    ref_rule_ids: tuple[str, ...]
    roles: tuple[str, ...]
    declarations: tuple[Mapping[str, Any], ...] = ()

    def as_requirement_payload(self) -> dict[str, Any]:
        """``extraction_plans.requirements`` 的紧凑形态（与 needs 行同源）。"""

        return {
            "need_key": self.need_key,
            "semantic_query": self.semantic_query,
            "query_source": self.query_source,
            "fact_type": self.fact_type,
            "risk_level": self.risk_level,
            "roles": list(self.roles),
            "ref_rule_ids": list(self.ref_rule_ids),
        }


@dataclass(frozen=True)
class PlanAssembly:
    """``assemble_needs`` 的产物（纯数据：needs + 记账）。"""

    needs: tuple[PlannedNeed, ...]
    unresolved: tuple[Mapping[str, Any], ...]
    conflicts: tuple[Mapping[str, Any], ...]
    stats: Mapping[str, Any] = field(default_factory=dict)


# ============================================================================
# 纯核 ②：need 身份
# ============================================================================


def derive_need_key(
    *,
    object_type: Any,
    field: Any,
    aggregate: Any = None,
    value_type: Any = None,
    unit: Any = None,
) -> str:
    """**内容寻址**派生 need 键（只用于 AST 里没有 ``need_id`` 的 legacy 需求）。

    载荷只含"要找什么"的五个声明（不含规则名 / 顺序 / 时间）⇒ 同一内容在任何规则、
    任何版本、任何重放里派生出**同一个键**；顺序无关由 ``canonical_json``（键排序）保证。
    **没有任何人工映射表**（红线 1）。
    """

    payload = {
        "object_type": _text(object_type),
        "field": _text(field),
        "aggregate": _text(aggregate),
        "value_type": _text(value_type),
        "unit": _text(unit),
    }
    digest = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
    return f"{DERIVED_NEED_PREFIX}{digest[:DERIVED_NEED_DIGEST_CHARS]}"


def _text(value: Any) -> str:
    return str(value).strip() if isinstance(value, str) else ""


def _dedup(values: Iterable[Any] | None) -> list[str]:
    out: list[str] = []
    for item in values or ():
        text = _text(item)
        if text and text not in out:
            out.append(text)
    return out


# ============================================================================
# 纯核 ③：汇总需求（含条件字段）
# ============================================================================


def _side_targets(ast: Mapping[str, Any]) -> dict[tuple[str, str], Mapping[str, Any]]:
    """``subject`` / ``object`` 的 ``(object_type, field)`` → 侧（``field`` 缺失的不算目标）。"""

    targets: dict[tuple[str, str], Mapping[str, Any]] = {}
    for key in _SIDE_KEYS:
        side = ast.get(key)
        if not isinstance(side, Mapping):
            continue
        type_name = _text(side.get("object_type")) or _text(side.get("doc_type"))
        field_name = _text(side.get("field"))
        if type_name and field_name:
            targets.setdefault((type_name, field_name), side)
    return targets


def _clause_need_ids(ast: Mapping[str, Any], key: str) -> set[str]:
    ids: set[str] = set()
    value = ast.get(key)
    if not isinstance(value, (list, tuple)):
        return ids
    for item in value:
        if not isinstance(item, Mapping):
            continue
        for need_id in item.get("need_ids") or []:
            text = _text(need_id)
            if text:
                ids.add(text)
    return ids


def _roles_for(
    *,
    target: tuple[str, str],
    need_id: str,
    side_targets: Mapping[tuple[str, str], Mapping[str, Any]],
    condition_ids: set[str],
    exception_ids: set[str],
    has_condition: bool,
    has_exception: bool,
) -> tuple[str, ...]:
    """需求角色（多值；见 ``schemas.evidence_plan.NEED_ROLES`` 的语义）。

    - 命中 subject/object 侧 ⇒ ``assertion``；
    - 被 ``condition[].need_ids`` / ``exceptions[].need_ids`` 声明 ⇒ ``condition`` / ``exception``；
    - **落不到侧上的需求**：该规则有条件闸门 ⇒ ``condition``（闸门字段必须进计划），
      只有例外闸门 ⇒ ``exception``（含例外的需求一律高风险），两者都没有 ⇒ ``declared``。
    """

    roles: set[str] = set()
    if target in side_targets:
        roles.add("assertion")
    if need_id in condition_ids:
        roles.add("condition")
    if need_id in exception_ids:
        roles.add("exception")
    if not roles:
        if has_condition:
            roles.add("condition")
        elif has_exception:
            roles.add("exception")
        else:
            roles.add("declared")
    return tuple(role for role in NEED_ROLES if role in roles)


def _member_of(member: Any, identities: Mapping[Any, str] | None) -> RevisionMember:
    """把鸭子类型成员规整成 :class:`RevisionMember`（纯函数，绝不抛）。"""

    if isinstance(member, RevisionMember):
        base = member
    elif isinstance(member, Mapping):
        base = RevisionMember(
            ordinal=int(member.get("ordinal") or 0),
            rule_key=_text(member.get("rule_key")),
            ast=member.get("ast") if isinstance(member.get("ast"), Mapping) else {},
            revision_id=member.get("revision_id"),
            rule_no=int(member.get("rule_no") or 0),
            origin=_text(member.get("origin")),
            legacy_uncompiled=bool(member.get("legacy_uncompiled")),
        )
    else:
        ast = getattr(member, "ast", None)
        if not isinstance(ast, Mapping):
            ast = getattr(member, "canonical_ast", None)
        base = RevisionMember(
            ordinal=int(getattr(member, "ordinal", 0) or 0),
            rule_key=_text(getattr(member, "rule_key", "")),
            ast=ast if isinstance(ast, Mapping) else {},
            revision_id=getattr(member, "revision_id", None) or getattr(member, "id", None),
            rule_no=int(getattr(member, "rule_no", 0) or 0),
            origin=_text(getattr(member, "origin", "")),
            legacy_uncompiled=bool(getattr(member, "legacy_uncompiled", False)),
        )
    override = (identities or {}).get(base.revision_id)
    if override and _text(override):
        return replace(base, rule_key=_text(override))
    return base


def collect_requirements(
    revisions: Iterable[Any], *, identities: Mapping[Any, str] | None = None
) -> tuple[NeedSource, ...]:
    """汇总版本成员的 ``evidence_requirements``（六步①③；**纯函数**）。

    - ``need_id`` **原文照抄**（LLM 拥有身份）；没有合法 ``need_id`` 才内容寻址派生；
    - 条件 / 例外闸门字段与断言字段**一视同仁**地进计划（只是角色不同）；
    - 形状缺 ``object_type`` / ``field`` 的需求**不在这里报**（那是 E3.1 的登记义务），
      本模块只记录能规划的部分。
    """

    sources: list[NeedSource] = []
    for raw in revisions:
        member = _member_of(raw, identities)
        ast = member.ast
        if not isinstance(ast, Mapping) or not ast:
            continue
        requirements = ast.get("evidence_requirements")
        if not isinstance(requirements, (list, tuple)):
            continue
        side_targets = _side_targets(ast)
        condition_ids = _clause_need_ids(ast, "condition")
        exception_ids = _clause_need_ids(ast, "exceptions")
        conditions = ast.get("condition")
        exceptions = ast.get("exceptions")
        has_condition = bool(conditions) if isinstance(conditions, (list, tuple)) else False
        has_exception = bool(exceptions) if isinstance(exceptions, (list, tuple)) else False
        statement = _text(ast.get("statement"))
        obligation = _text(ast.get("obligation")) or None
        operator = _text(ast.get("operator")) or None
        top_currency = _text(ast.get("currency")) or None
        top_unit = _text(ast.get("unit")) or None
        counterpart_literal = _has_literal_counterpart(ast, side_targets)
        for item in requirements:
            if not isinstance(item, Mapping):
                continue
            object_type = _text(item.get("object_type")) or _text(item.get("doc_type"))
            field_name = _text(item.get("field"))
            if not object_type or not field_name:
                # 形状缺项：E3.1 已按 e31_evidence_plan_unresolved 记账，E5.1 **不重复**
                continue
            target = (object_type, field_name)
            side = side_targets.get(target)
            declared = _text(item.get("need_id"))
            derivation: dict[str, Any] | None = None
            aggregate = _text(item.get("aggregate")) or None
            value_type = _text(item.get("value_type")) or None
            unit = _text(item.get("unit")) or None
            if isinstance(side, Mapping):
                aggregate = aggregate or _text(side.get("aggregate")) or None
                value_type = value_type or _text(side.get("value_type")) or None
                unit = unit or _text(side.get("unit")) or None
            # 单位口径：需求声明 > 命中侧 > 「本需求就是与被比较字面量同轴的那一侧」时的规则级单位。
            # （规则级 ``unit`` 属于**被比较的字面量**：``400 kg`` / ``30 day``；把它套到
            #   ``invoice.issue_date`` 这类派生需求上会把"天"错安到日期字段上。）
            if unit is None and target in side_targets and counterpart_literal:
                unit = top_unit
            # 币种口径：side 的 ``currency`` 优先，其次规则级 ``currency``（E2.1：币种来自
            # 规则级或 side——``evidence_requirements`` 子键闭集里**没有** ``currency``）。
            currency = (_text(side.get("currency")) if isinstance(side, Mapping) else "") or top_currency
            if not declared or not NEED_ID_RE.match(declared):
                declared = None
                need_key = derive_need_key(
                    object_type=object_type,
                    field=field_name,
                    aggregate=aggregate,
                    value_type=value_type,
                    unit=unit,
                )
                derivation = {
                    "origin": "legacy_requirement",
                    "rule_key": member.rule_key,
                    "ordinal": int(member.ordinal),
                }
            else:
                need_key = declared
            roles = _roles_for(
                target=target,
                need_id=need_key,
                side_targets=side_targets,
                condition_ids=condition_ids,
                exception_ids=exception_ids,
                has_condition=has_condition,
                has_exception=has_exception,
            )
            sources.append(
                NeedSource(
                    need_key=need_key,
                    declared_need_id=declared,
                    rule_key=member.rule_key,
                    ordinal=int(member.ordinal),
                    object_type=object_type,
                    field=field_name,
                    aggregate=aggregate,
                    value_type=value_type,
                    unit=unit,
                    currency=currency,
                    roles=roles,
                    rule_statement=statement,
                    obligation=obligation,
                    operator=operator,
                    counterpart_literal=counterpart_literal,
                    rule_has_field_target=bool(side_targets),
                    revision_id=member.revision_id,
                    rule_no=int(member.rule_no),
                    derivation=derivation,
                )
            )
    return tuple(sources)


def _has_literal_counterpart(
    ast: Mapping[str, Any], side_targets: Mapping[tuple[str, str], Mapping[str, Any]]
) -> bool:
    """对侧是否是**声明的字面量**（``object.literal`` 存在且 ``object`` 不指向字段）。"""

    obj = ast.get("object")
    if not isinstance(obj, Mapping):
        return False
    if "literal" not in obj:
        return False
    type_name = _text(obj.get("object_type")) or _text(obj.get("doc_type"))
    field_name = _text(obj.get("field"))
    return not (type_name and field_name and (type_name, field_name) in side_targets)


# ============================================================================
# 纯核 ④：风险与完成条件
# ============================================================================


def risk_level_for(*, roles: Iterable[str], facts: Mapping[str, Any] | None = None) -> str:
    """需求风险等级（**纯函数、领域中立**：只有角色 + 结构事实，零业务字面量）。

    - ``high`` ⇔ 含 ``exception`` ∨ 义务是 ``prohibit`` ∨ 对侧是声明字面量；
    - ``low`` ⇔ **仅** ``declared`` ∧ 语义判定 ∧ 文本类值域；
    - 其余 ``medium``（合并取 max）。
    """

    role_set = {str(role) for role in (roles or ())}
    payload = facts or {}
    if "exception" in role_set:
        return "high"
    if _text(payload.get("obligation")) == "prohibit":
        return "high"
    if bool(payload.get("counterpart_literal")):
        return "high"
    if role_set <= {"declared"} and bool(payload.get("semantic")):
        if _text(payload.get("value_type")) in TEXTUAL_VALUE_TYPES:
            return "low"
    return "medium"


def max_risk(left: str, right: str) -> str:
    """取两个风险等级里更高的那个（合并判据：闸门 + 结论双角色不得降级）。"""

    order = RISK_RANK
    return left if order.get(left, 1) >= order.get(right, 1) else right


def fact_type_for(value_type: Any) -> str | None:
    """``value_type`` → ``fact_type``（13 → 8 的**全域映射**；未知值如实 ``None``）。"""

    text = _text(value_type)
    if not text:
        return None
    return VALUE_TYPE_TO_FACT_TYPE.get(text)


def need_completion_condition(
    *,
    fact_type: str | None,
    currency: str | None,
    unit: str | None,
    aggregate: str | None,
    fields: Sequence[str],
    doc_types: Sequence[str],
    require_verification_gate: bool = False,
) -> dict[str, Any]:
    """need 级完成条件（**9 闭键**；E4.4 登记给 E5 的四条硬契约逐条落键）。"""

    return {
        "schema_version": COMPLETION_CONDITION_VERSION,
        "accept": {"status_in": list(ACCEPT_STATUSES), "min_confidence": None},
        "value": {
            "fact_type": fact_type,
            "currency": currency,
            "unit": unit,
            "aggregate": aggregate,
            "normalization": NORMALIZATION_DECLARE,
        },
        "scope": {
            "fields": list(fields),
            "doc_types": list(doc_types),
            "page_scope": PAGE_SCOPE_DOCUMENT,
            # ② page_count==0 ⇒ 抑制容器页号（legacy 回填的容器页不得当真实页）
            "container_page_suppressed_when_page_count_zero": True,
            # ③ 页行只存在于有行内容的页 ⇒ 不得按"页行数"反推页号
            "page_rows_only_when_page_has_rows": True,
        },
        # ① 没查过（缺页 / 未处理 / 低可读 / 冲突）绝不 ready
        "insufficient": {"status_in": list(INSUFFICIENT_STATUSES)},
        "escalate": {"status_in": list(ESCALATE_STATUSES)},
        # ① legacy_projection 或缺 stats.quality ⇒ gate_ran=False ⇒ awaiting_evidence
        "gate": {"require_gate_ran": True, "forbid_blocking_codes": True},
        # ①④ 只被 legacy 覆盖的字段 ⇒ not_found（**没查过 ≠ 票面没有**）
        "legacy": {"projection_status": LEGACY_PROJECTION_STATUS},
        "ontology": {"require_verification_gate": bool(require_verification_gate)},
    }


def plan_completion_condition() -> dict[str, Any]:
    """计划级完成条件（5 键）：全部 need satisfied 才算完成；未决一律等证据。"""

    return {
        "schema_version": COMPLETION_CONDITION_VERSION,
        "satisfied_when": PLAN_SATISFIED_WHEN,
        "unresolved_policy": PLAN_UNRESOLVED_POLICY,
        "escalate_when": PLAN_ESCALATE_WHEN,
        "non_terminal_statuses": list(PLAN_NON_TERMINAL_STATUSES),
    }


# ============================================================================
# 纯核 ⑤：本体消费（只读视图 → 提示词与 scope 的候选概念）
# ============================================================================


@dataclass(frozen=True)
class OntologyHint:
    """一个本体候选（规范名 + 别名 + 是否仍需验证门）。"""

    kind: str
    canonical: str
    aliases: tuple[str, ...] = ()
    active: bool = True
    score: float = 0.0
    basis: str = ""

    @property
    def provisional(self) -> bool:
        return not self.active

    def as_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"canonical": self.canonical, "active": bool(self.active)}
        if self.aliases:
            payload["aliases"] = list(self.aliases)
        return payload


def _targets_of(ontology: Any, kind: str) -> tuple[Any, ...]:
    targets = getattr(ontology, "targets", None)
    if targets is None and isinstance(ontology, Mapping):
        targets = ontology.get("targets")
    if not isinstance(targets, Mapping):
        return ()
    items = targets.get(kind)
    return tuple(items or ())


def _tombstones_of(ontology: Any, kind: str) -> tuple[Any, ...]:
    tombstones = getattr(ontology, "tombstones", None)
    if tombstones is None and isinstance(ontology, Mapping):
        tombstones = ontology.get("tombstones")
    if not isinstance(tombstones, Mapping):
        return ()
    return tuple(tombstones.get(kind) or ())


def ontology_hints(
    ontology: Any,
    *,
    object_type: Any,
    field: Any,
    limit: int = MAX_SCOPE_NAMES,
) -> tuple[OntologyHint, ...]:
    """把需求声明的 ``object_type`` / ``field`` 对到本体**已有**概念（**纯函数**）。

    路径（全部来自注册表数据，**没有**任何手写别名表）：
    1. ``doc_type``：五维召回（``recall_ontology``）取 ≥ :data:`ONTOLOGY_HINT_MIN_SCORE` 的命中；
    2. ``field``：先在该 ``doc_type`` 名下召回，空则跨类型召回同一字段名。
    """

    hints: list[OntologyHint] = []
    doc_name = _text(object_type)
    field_name = _text(field)
    doc_canonical = ""
    if doc_name:
        doc_targets = _targets_of(ontology, "doc_type")
        if doc_targets:
            observed = ontology_resolver.ObservedRef(
                kind="doc_type", observed_name=doc_name, source_kind="rule_import"
            )
            outcome = ontology_resolver.recall_ontology(
                observed, doc_targets, _tombstones_of(ontology, "doc_type")
            )
            for hit in outcome.hits:
                if float(hit.score) < ONTOLOGY_HINT_MIN_SCORE:
                    continue
                hints.append(
                    OntologyHint(
                        kind="doc_type",
                        canonical=str(hit.canonical),
                        aliases=tuple(str(item) for item in (hit.aliases or ())),
                        active=bool(hit.active),
                        score=float(hit.score),
                        basis=str(hit.basis),
                    )
                )
                if not doc_canonical:
                    doc_canonical = str(hit.canonical)
                if len(hints) >= limit:
                    break
    if field_name:
        field_targets = _targets_of(ontology, "field")
        owners = [doc_canonical] if doc_canonical else [""]
        found: list[OntologyHint] = []
        for owner in [*owners, ""]:
            scoped = tuple(
                item
                for item in field_targets
                if not owner or str(getattr(item, "owner_name", "") or "") == owner
            )
            if not scoped:
                continue
            observed = ontology_resolver.ObservedRef(
                kind="field",
                observed_name=field_name,
                owner_name=owner,
                source_kind="rule_import",
            )
            outcome = ontology_resolver.recall_ontology(
                observed, scoped, _tombstones_of(ontology, "field")
            )
            for hit in outcome.hits:
                if float(hit.score) < ONTOLOGY_HINT_MIN_SCORE:
                    continue
                entry = OntologyHint(
                    kind="field",
                    canonical=str(hit.canonical),
                    aliases=tuple(str(item) for item in (hit.aliases or ())),
                    active=bool(hit.active),
                    score=float(hit.score),
                    basis=str(hit.basis),
                )
                if all(existing.canonical != entry.canonical for existing in found):
                    found.append(entry)
            if found:
                break
        hints.extend(found[: max(limit - len(hints), 0)])
    return tuple(hints[:limit])


def ontology_digest(ontology: Any) -> str:
    """本体视图的摘要（进 ``plan_digest`` 与 ``object_scope.ontology.digest``）。"""

    digest = getattr(ontology, "digest", None)
    if isinstance(digest, str) and digest:
        return digest
    if isinstance(ontology, Mapping):
        value = ontology.get("digest")
        if isinstance(value, str):
            return value
    return ""


# ============================================================================
# 纯核 ⑥：合并与装配
# ============================================================================


def _asserted_names(declarations: Sequence[NeedSource], key: str) -> list[str]:
    out: list[str] = []
    for item in declarations:
        value = getattr(item, key)
        if isinstance(value, str) and value and value not in out:
            out.append(value)
    return out


def _merge_names(existing: Sequence[str], extra: Sequence[str]) -> list[str]:
    """按 **fold** 去重地合并名字（先到者优先：AST 声明 > 本体规范名 > LLM 接受的细化）。

    fold 去重让 LLM 的大小写/分隔差异（``Invoice`` vs ``invoice``）不会变成重复项，
    但**不同概念**一律保留 —— "细化"必须真的进 scope，而不是只记在中间产物里。
    """

    out: list[str] = []
    seen: set[str] = set()
    for name in [*existing, *extra]:
        text = _text(name)
        if not text:
            continue
        folded = ontology_resolver.fold_name(text)
        if not folded or folded in seen:
            continue
        seen.add(folded)
        out.append(text)
    return out


def _scope_payload(
    *,
    declarations: Sequence[NeedSource],
    primary: NeedSource,
    hints: Sequence[OntologyHint],
    ontology: Any,
    novel_concepts: Sequence[str],
    conflicts: Sequence[Mapping[str, Any]],
    query_source: str,
    accepted_doc_types: Sequence[str] = (),
    accepted_field_concepts: Sequence[str] = (),
) -> dict[str, Any]:
    canonical_names = [hint.canonical for hint in hints]
    aliases = _dedup(alias for hint in hints for alias in hint.aliases)
    provisional = [hint.canonical for hint in hints if hint.provisional]
    declared_doc_types = _asserted_names(declarations, "object_type")
    doc_types = _merge_names(
        [*declared_doc_types, *(h.canonical for h in hints if h.kind == "doc_type")],
        accepted_doc_types,
    )
    fields = _merge_names(
        [*(item.field for item in declarations), *(h.canonical for h in hints if h.kind == "field")],
        accepted_field_concepts,
    )
    ontology_payload: dict[str, Any] = {
        "digest": ontology_digest(ontology),
        "canonical": canonical_names,
        "aliases": aliases,
        "provisional": provisional,
        "unresolved": not hints,
    }
    payload: dict[str, Any] = {
        "fields": fields[:MAX_SCOPE_NAMES],
        "doc_types": doc_types[:MAX_SCOPE_NAMES],
        # E5.4 的读点：``query_source != "llm"`` ⇒ 这条 need **没查过**（不得 ready）
        "query_source": query_source,
        "currency": primary.currency,
        "unit": primary.unit,
        "aggregate": primary.aggregate,
        "value_type": primary.value_type,
        "roles": list(primary_roles(declarations)),
        "rules": [
            {
                "rule_key": item.rule_key,
                "ordinal": int(item.ordinal),
                "revision_id": str(item.revision_id) if item.revision_id else None,
                "roles": list(item.roles),
                "signature": _signature_payload(item),
            }
            for item in sorted(declarations, key=lambda x: (x.rule_key, x.ordinal))
        ],
        "ontology": ontology_payload,
    }
    if novel_concepts:
        payload["novel_concepts"] = list(novel_concepts)
    if conflicts:
        payload["conflicts"] = [dict(item) for item in conflicts]
    derivation = next(
        (dict(item.derivation) for item in declarations if item.derivation is not None), None
    )
    if derivation is not None:
        payload["derivation"] = derivation
    return payload


def primary_roles(declarations: Sequence[NeedSource]) -> tuple[str, ...]:
    """合并后的角色集合（保序、去重）。"""

    roles: set[str] = set()
    for item in declarations:
        roles.update(item.roles)
    return tuple(role for role in NEED_ROLES if role in roles)


def _signature_payload(item: NeedSource) -> dict[str, Any]:
    object_type, field_name, aggregate, value_type, unit = item.signature
    return {
        "object_type": object_type,
        "field": field_name,
        "aggregate": aggregate,
        "value_type": value_type,
        "unit": unit,
    }


def _fallback_query(item: NeedSource) -> str:
    """降级查询 = **规则自己的原文**（statement；没有原文时用规则声明的概念名）。"""

    text = _text(item.rule_statement)
    if text:
        return text[:MAX_SEMANTIC_QUERY_CHARS]
    return f"{item.object_type} {item.field}".strip()[:MAX_SEMANTIC_QUERY_CHARS]


def assemble_needs(
    *,
    requirements: Sequence[NeedSource],
    ontology: Any = None,
    queries: Mapping[str, Mapping[str, Any]] | None = None,
) -> PlanAssembly:
    """把声明合并成 need（六步②④⑤；**纯函数**：本体视图与查询都从入参来）。

    - **相同 need ⇔ 同 ``need_key``**（与字段无关；黄金里被 3 条规则声明的同一 need 只成一行）；
    - ``ref_rule_ids`` = 声明它的 ``rule_key`` **排序去重**；风险**取 max**；
    - 同键**异签名** ⇒ 不静默合并：按 ``(rule_key, ordinal)`` 取首见签名，
      全部签名进 ``object_scope.conflicts[]``，``risk_level="high"``，并记 ``need_identity_conflict``；
    - 不同 need_id **同签名** ⇒ 本版**不合并**，只记 ``stats.duplicate_targets``（登记 E6.2 治理）。
    """

    order: list[str] = []
    groups: dict[str, list[NeedSource]] = {}
    for item in requirements:
        if item.need_key not in groups:
            groups[item.need_key] = []
            order.append(item.need_key)
        groups[item.need_key].append(item)

    query_map = queries or {}
    needs: list[PlannedNeed] = []
    unresolved: list[Mapping[str, Any]] = []
    conflicts_payload: list[Mapping[str, Any]] = []
    signatures: dict[tuple[str, str, str | None, str | None, str | None], list[str]] = {}
    query_sources = {QUERY_SOURCE_LLM: 0, QUERY_SOURCE_RULE_TEXT: 0}
    novel_concepts_all: list[str] = []
    missing_need_keys: list[str] = []

    for need_key in order:
        declarations = sorted(groups[need_key], key=lambda item: (item.rule_key, item.ordinal))
        primary = declarations[0]
        ref_rule_ids = tuple(sorted({item.rule_key for item in declarations}))
        signatures.setdefault(primary.signature, []).append(need_key)

        conflicts: list[Mapping[str, Any]] = []
        for item in declarations[1:]:
            if item.signature == primary.signature:
                continue
            conflicts.append(
                {
                    "rule_key": item.rule_key,
                    "ordinal": int(item.ordinal),
                    "signature": _signature_payload(item),
                }
            )
        roles = primary_roles(declarations)
        risk = "low"
        for item in declarations:
            risk = max_risk(
                risk,
                risk_level_for(
                    roles=item.roles,
                    facts={
                        "obligation": item.obligation,
                        # 「对侧是声明字面量」只对**断言侧**成立：闸门 / 派生需求并不与
                        # 那个字面量比较（否则整个规则的所有 need 都被抬成 high）。
                        "counterpart_literal": bool(item.counterpart_literal)
                        and "assertion" in item.roles,
                        "semantic": _is_semantic(item),
                        "value_type": item.value_type,
                    },
                ),
            )
        if conflicts:
            risk = "high"
            conflicts_payload.append(
                {"need_key": need_key, "kept": _signature_payload(primary), "conflicts": conflicts}
            )

        hints = ontology_hints(
            ontology, object_type=primary.object_type, field=primary.field
        )
        if any(hint.provisional for hint in hints):
            # Q4：provisional_active 可作目标，但必须走验证门且不得低风险
            risk = max_risk(risk, "medium")

        query = query_map.get(need_key)
        query_source = QUERY_SOURCE_LLM
        if isinstance(query, Mapping) and _text(query.get("semantic_query")):
            semantic_query = _text(query["semantic_query"])[:MAX_SEMANTIC_QUERY_CHARS]
        else:
            semantic_query = _fallback_query(primary)
            query_source = QUERY_SOURCE_RULE_TEXT
            missing_need_keys.append(need_key)
            # 没有 LLM 语义查询 ⇒ E5.4 必须视为"没查过"：抬到 ≥ medium
            risk = max_risk(risk, "medium")
        novel_concepts = _dedup((query or {}).get("novel_concepts") if isinstance(query, Mapping) else ())
        if novel_concepts:
            novel_concepts_all.extend(novel_concepts)
        # LLM 的"细化"必须**真的进计划**（`_filter_query` 已把未声明/未注册的取值改道 novel_concepts）
        accepted_doc_types = _dedup(
            (query or {}).get("doc_types") if isinstance(query, Mapping) else ()
        )
        accepted_field_concepts = _dedup(
            (query or {}).get("field_concepts") if isinstance(query, Mapping) else ()
        )
        query_sources[query_source] += 1

        value_type = primary.value_type
        fact_type = fact_type_for(value_type)
        scope = _scope_payload(
            declarations=declarations,
            primary=primary,
            hints=hints,
            ontology=ontology,
            novel_concepts=novel_concepts,
            conflicts=conflicts,
            query_source=query_source,
            accepted_doc_types=accepted_doc_types,
            accepted_field_concepts=accepted_field_concepts,
        )
        completion = need_completion_condition(
            fact_type=fact_type,
            currency=primary.currency,
            unit=primary.unit,
            aggregate=primary.aggregate,
            fields=scope["fields"],
            doc_types=scope["doc_types"],
            require_verification_gate=bool(scope["ontology"]["provisional"]),
        )
        needs.append(
            PlannedNeed(
                need_key=need_key,
                semantic_query=semantic_query,
                query_source=query_source,
                object_scope=scope,
                fact_type=fact_type,
                risk_level=risk,
                completion_condition=completion,
                ref_rule_ids=ref_rule_ids,
                roles=roles,
                declarations=tuple(item.as_payload() for item in declarations),
            )
        )
        if not any(item.rule_has_field_target for item in declarations):
            # 计划期第三条 Finding（E2.1→E2.3 / E3.1 之外）：编译通过但**规划不出可检索目标**
            unresolved.append(
                {
                    "need_key": need_key,
                    "reason_code": "evidence_plan_unresolved",
                    "reason": "rule_has_no_field_target",
                    "ref_rule_ids": list(ref_rule_ids),
                }
            )

    duplicate_targets = [
        {
            "signature": {
                "object_type": signature[0],
                "field": signature[1],
                "aggregate": signature[2],
                "value_type": signature[3],
                "unit": signature[4],
            },
            "need_keys": sorted(keys),
        }
        for signature, keys in sorted(signatures.items())
        if len(keys) > 1
    ]

    stats: dict[str, Any] = {
        "requirements": len(requirements),
        "needs": len(needs),
        "query_sources": dict(query_sources),
        "missing_need_keys": missing_need_keys,
        "unresolved": [dict(item) for item in unresolved],
        "conflicts": [dict(item) for item in conflicts_payload],
        "duplicate_targets": duplicate_targets,
        "novel_concepts": _dedup(novel_concepts_all),
        "ontology": {
            "digest": ontology_digest(ontology),
            "hints": sum(1 for need in needs if not need.object_scope["ontology"]["unresolved"]),
            "unresolved": [
                need.need_key for need in needs if need.object_scope["ontology"]["unresolved"]
            ],
        },
    }
    return PlanAssembly(
        needs=tuple(needs),
        unresolved=tuple(unresolved),
        conflicts=tuple(conflicts_payload),
        stats=stats,
    )


def _is_semantic(item: NeedSource) -> bool:
    return item.operator == "semantic" or item.obligation == "semantic"


# ============================================================================
# 纯核 ⑦：摘要（规则侧可对账 / 计划侧含本体与查询）
# ============================================================================


def rule_digest(
    requirements: Sequence[NeedSource], *, schema_version: str = PLAN_SCHEMA_VERSION
) -> str:
    """**只含规则侧**的摘要（跨 run 可对账：同版本两跑逐字相等）。"""

    payload = {
        "v": schema_version,
        "needs": [
            {
                "need_key": item.need_key,
                "rule_key": item.rule_key,
                "ordinal": int(item.ordinal),
                "revision_id": str(item.revision_id) if item.revision_id else None,
                "signature": _signature_payload(item),
                "roles": list(item.roles),
            }
            for item in sorted(
                requirements,
                key=lambda x: (x.need_key, x.rule_key, int(x.ordinal)),
            )
        ],
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def plan_digest(
    needs: Sequence[PlannedNeed],
    *,
    schema_version: str = PLAN_SCHEMA_VERSION,
    planner_version: str = PLANNER_VERSION,
) -> str:
    """计划摘要（含本体与查询：LLM 或本体一变，摘要就变）。"""

    payload = {
        "schema_version": schema_version,
        "planner_version": planner_version,
        "needs": [
            {
                "need_key": need.need_key,
                "semantic_query": need.semantic_query,
                "query_source": need.query_source,
                "fact_type": need.fact_type,
                "risk_level": need.risk_level,
                "roles": list(need.roles),
                "ref_rule_ids": list(need.ref_rule_ids),
                "object_scope": dict(need.object_scope),
                "completion_condition": dict(need.completion_condition),
            }
            for need in needs
        ],
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


# ============================================================================
# 纯核 ⑧：模式解析（只读任务快照；fail-closed）
# ============================================================================


def resolve_planner_mode(flags_snapshot: Any) -> str:
    """从**任务启动快照**解析计划器模式（运行期绝不读设置）。

    fail-closed：空快照 / 缺键 / 非法值 / Kill Switch ⇒ ``off``（旧链路逐字节不变）。
    """

    view = review_version_pin.stored_flags_view(flags_snapshot)
    if view.kill_switch:
        return MODE_OFF
    effective = view.modes.get(PLANNER_MODE_KEY)
    if effective == MODE_SHADOW:
        return MODE_SHADOW
    if effective in ("on", "canary"):
        return MODE_LIVE
    return MODE_OFF


# ============================================================================
# LLM 面：语义查询生成（失败降级到规则原文）
# ============================================================================


@dataclass(frozen=True)
class _LLMCallOutcome:
    value: Any = None
    calls: int = 0
    error_code: str | None = None
    error_type: str | None = None


@dataclass(frozen=True)
class QueryOutcome:
    """一批 need 的语义查询结果 + 记账（可观察，不静默）。"""

    queries: Mapping[str, Mapping[str, Any]]
    llm_calls: int
    error_codes: tuple[str, ...]
    missing_need_keys: tuple[str, ...]
    duplicate_need_keys: tuple[str, ...]
    unknown_need_keys: tuple[str, ...]
    rejected_values: tuple[Mapping[str, Any], ...]
    batches: int
    prompt_snapshot: Mapping[str, Any]
    model: str | None
    #: 因**整批失败**而降级的 need（与"批成功但漏项"分开，Finding 原因码据此分流）
    failed_need_keys: tuple[str, ...] = ()


def _output_error_code(exc: Exception) -> str:
    """LLM 异常 → 原因码（与 E2.3 同口径：输出不可用与调用不可用分开）。"""

    error_type = getattr(exc, "error_type", "") or ""
    if error_type == "invalid_response":
        message = str(exc).lower()
        if any(hint in message for hint in _TRUNCATION_HINTS):
            return "llm_output_truncated"
        return "llm_output_invalid"
    return "llm_unavailable"


def _with_retry_note(messages: list[dict[str, str]], error_code: str | None) -> list[dict[str, str]]:
    note = (
        f"\n\n[上一次输出不可用：{error_code or 'llm_output_invalid'}]"
        "请严格按输出契约只输出合法 JSON，不要输出任何解释文字。"
    )
    return [*messages[:-1], {**messages[-1], "content": messages[-1]["content"] + note}]


def _call_model(llm: Any, messages: list[dict[str, str]]) -> _LLMCallOutcome:
    """调一次 LLM 并把出参校验成 :class:`PlannerNeedsResponse`（失败带错误码重试 1 次）。"""

    last_code: str | None = None
    last_type: str | None = None
    calls = 0
    for attempt in range(PLANNER_RETRY_LIMIT + 1):
        current = messages if attempt == 0 else _with_retry_note(messages, last_code)
        calls += 1
        try:
            payload = llm.chat_json(messages=current, **PLANNER_LLM_CALL_PARAMS)
        except Exception as exc:  # noqa: BLE001 - 任何调用期异常都降级，绝不炸掉审查
            last_code = _output_error_code(exc)
            last_type = getattr(exc, "error_type", None) or type(exc).__name__
            logger.warning("证据规划 needs 第 %d 次调用失败：%s", calls, exc)
            continue
        if not isinstance(payload, Mapping):
            last_code = "llm_output_invalid"
            last_type = type(payload).__name__
            continue
        try:
            return _LLMCallOutcome(
                value=PlannerNeedsResponse.model_validate(dict(payload)), calls=calls
            )
        except Exception as exc:  # noqa: BLE001 - 出参不合契约 = 输出不可用
            last_code = "llm_output_invalid"
            last_type = type(exc).__name__
            logger.warning("证据规划 needs 第 %d 次出参不合契约：%s", calls, exc)
    return _LLMCallOutcome(value=None, calls=calls, error_code=last_code, error_type=last_type)


def _prompts_of(prompts: Mapping[str, str] | None) -> dict[str, str]:
    values = {key: get_prompt_default(key) for key in PLANNER_PROMPT_KEYS}
    for key, value in (prompts or {}).items():
        if key in values and isinstance(value, str) and value.strip():
            values[key] = value
    return values


def _render_need_entry(
    *, item: NeedSource, hints: Sequence[OntologyHint], novel: Sequence[str]
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "need_key": item.need_key,
        "object_type": item.object_type,
        "field": item.field,
        "roles": list(item.roles),
        "ref_rule_ids": [item.rule_key],
    }
    for key in ("aggregate", "value_type", "unit", "currency"):
        value = getattr(item, key)
        if value is not None:
            entry[key] = value
    if item.rule_statement:
        entry["rule_statement"] = item.rule_statement
    if hints:
        entry["ontology"] = [hint.as_payload() for hint in hints]
    if novel:
        entry["novel_concepts"] = list(novel)
    return entry


def _render_user_prompt(
    template: str, *, batch_index: int, batch_total: int, entries: Sequence[Mapping[str, Any]]
) -> str:
    values = {
        "batch_index": batch_index,
        "batch_total": batch_total,
        "need_count": len(entries),
        "needs": canonical_json(list(entries)),
    }
    try:
        return template.format_map(_SafeFormat(values))
    except Exception:  # noqa: BLE001 - 模板非法时原样返回（绝不因模板中断计划）
        return template


class _SafeFormat(dict):
    """缺占位符渲染为空串（租户模板可能少写/多写占位符，但**不得因此中断计划**）。"""

    def __missing__(self, key: str) -> str:
        return ""


def _allowed_names(*, item: NeedSource, hints: Sequence[OntologyHint], kind: str) -> set[str]:
    allowed = {ontology_resolver.fold_name(item.object_type if kind == "doc_type" else item.field)}
    for hint in hints:
        if hint.kind != kind:
            continue
        allowed.add(ontology_resolver.fold_name(hint.canonical))
        allowed.update(ontology_resolver.fold_name(alias) for alias in hint.aliases)
    for value in (item.object_type, item.field):
        allowed.add(ontology_resolver.fold_name(value))
    return {name for name in allowed if name}


def _filter_query(
    *,
    item: NeedSource,
    query: PlannerNeedQuery,
    hints: Sequence[OntologyHint],
) -> tuple[dict[str, Any], list[Mapping[str, Any]]]:
    """只允许**重述或细化** AST/本体已有取值；新概念一律改道 ``novel_concepts``。"""

    rejected: list[Mapping[str, Any]] = []
    novel = list(query.novel_concepts)
    doc_types: list[str] = []
    for name in query.doc_types:
        if ontology_resolver.fold_name(name) in _allowed_names(item=item, hints=hints, kind="doc_type"):
            if name not in doc_types:
                doc_types.append(name)
        else:
            novel.append(name)
            rejected.append({"field": "doc_types", "value": name, "reason": "novel_concept"})
    field_concepts: list[str] = []
    for name in query.field_concepts:
        if ontology_resolver.fold_name(name) in _allowed_names(item=item, hints=hints, kind="field"):
            if name not in field_concepts:
                field_concepts.append(name)
        else:
            novel.append(name)
            rejected.append({"field": "field_concepts", "value": name, "reason": "novel_concept"})
    declared = {
        "currency": item.currency,
        "unit": item.unit,
        "aggregate": item.aggregate,
    }
    values: dict[str, Any] = {}
    for key, declared_value in declared.items():
        proposed = getattr(query, key)
        if proposed is None:
            values[key] = declared_value
            continue
        if declared_value is not None and str(proposed) == str(declared_value):
            values[key] = declared_value
            continue
        values[key] = declared_value
        rejected.append({"field": key, "value": str(proposed), "reason": "not_declared"})
    payload = {
        "semantic_query": query.semantic_query,
        "doc_types": doc_types,
        "field_concepts": field_concepts,
        "currency": values["currency"],
        "unit": values["unit"],
        "aggregate": values["aggregate"],
        "novel_concepts": _dedup(novel),
    }
    return payload, rejected


def generate_queries(
    *,
    candidates: Sequence[NeedSource],
    ontology: Any = None,
    llm: Any = None,
    prompts: Mapping[str, str] | None = None,
) -> QueryOutcome:
    """分批调 LLM 生成语义查询（每批 ≤ :data:`PLANNER_BATCH_NEEDS`）。

    **失败降级**：整批失败 ⇒ 该批 need 不进 ``queries``（由 ``assemble_needs`` 用规则原文兜底）；
    漏项 ⇒ 进 ``missing_need_keys``（可观察）。**不提供"跳过 LLM"的开关**（红线 4）。
    """

    values = _prompts_of(prompts)
    queries: dict[str, Mapping[str, Any]] = {}
    error_codes: list[str] = []
    missing: list[str] = []
    failed: list[str] = []
    duplicates: list[str] = []
    unknown: list[str] = []
    rejected: list[Mapping[str, Any]] = []
    rendered_parts: list[str] = []
    llm_calls = 0
    client = llm
    model = _text(getattr(llm, "model", "")) or None
    client_error: str | None = None
    if client is None and candidates:
        try:
            from ..llm_client import get_llm_client

            client = get_llm_client()
        except Exception as exc:  # noqa: BLE001 - 客户端建不起来同样是"LLM 不可用"
            client_error = _output_error_code(exc)
            logger.warning("证据规划 LLM 客户端不可用（整批降级为规则原文）: %s", exc)
            client = None
        model = _text(getattr(client, "model", "")) or model
    batches = [
        list(candidates[index : index + PLANNER_BATCH_NEEDS])
        for index in range(0, len(candidates), PLANNER_BATCH_NEEDS)
    ]
    if client is None and batches:
        # 一个客户端都建不起来 ⇒ 全部走规则原文兜底（**可观察**：error_codes + missing）
        error_codes.append(client_error or "llm_unavailable")
        missing.extend(item.need_key for item in candidates)
        failed.extend(item.need_key for item in candidates)
        batches = []
    for index, batch in enumerate(batches, start=1):
        entries = [
            _render_need_entry(
                item=item,
                hints=ontology_hints(
                    ontology, object_type=item.object_type, field=item.field
                ),
                novel=(),
            )
            for item in batch
        ]
        system = values[PLANNER_SYSTEM_KEY]
        user = _render_user_prompt(
            values[PLANNER_USER_KEY],
            batch_index=index,
            batch_total=len(batches),
            entries=entries,
        )
        rendered_parts.append(system)
        rendered_parts.append(user)
        outcome = _call_model(
            client, [{"role": "system", "content": system}, {"role": "user", "content": user}]
        )
        llm_calls += outcome.calls
        if outcome.value is None:
            error_codes.append(outcome.error_code or "llm_unavailable")
            missing.extend(item.need_key for item in batch)
            failed.extend(item.need_key for item in batch)
            continue
        by_key = {item.need_key: item for item in batch}
        seen: set[str] = set()
        for query in outcome.value.queries:
            if query.need_key not in by_key:
                unknown.append(query.need_key)
                continue
            if query.need_key in seen:
                duplicates.append(query.need_key)
                continue
            seen.add(query.need_key)
            item = by_key[query.need_key]
            payload, item_rejected = _filter_query(
                item=item,
                query=query,
                hints=ontology_hints(
                    ontology, object_type=item.object_type, field=item.field
                ),
            )
            queries[query.need_key] = payload
            rejected.extend(item_rejected)
        for item in batch:
            if item.need_key not in seen:
                missing.append(item.need_key)
    rendered = "\n".join(rendered_parts)
    return QueryOutcome(
        queries=queries,
        llm_calls=llm_calls,
        error_codes=tuple(error_codes),
        missing_need_keys=tuple(missing),
        failed_need_keys=tuple(failed),
        duplicate_need_keys=tuple(duplicates),
        unknown_need_keys=tuple(unknown),
        rejected_values=tuple(rejected),
        batches=len(batches),
        prompt_snapshot={
            "keys": list(PLANNER_PROMPT_KEYS),
            "rendered_sha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
            "chars": len(rendered),
        },
        model=model,
    )


# ============================================================================
# DB 面：版本成员 → 需求 → 计划行
# ============================================================================


@dataclass(frozen=True)
class PlanResult:
    """一次计划的结果（调用方只看这个；行本身在 DB 里）。"""

    plan_id: uuid.UUID
    status: str
    reused: bool
    rule_digest: str
    plan_digest: str
    need_keys: tuple[str, ...]
    unresolved: tuple[str, ...]
    findings_written: int
    findings_skipped: int
    llm_calls: int
    mode: str


def version_asts(
    db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID | None
) -> dict[str, Mapping[str, Any]]:
    """**只读**代理：版本成员 → ``rule_key → canonical_ast``（Task E5.4 的缺材料判据输入）。

    - 单一实现：版本成员读取口径只有 :func:`_revision_members` 一份，E5.4 不另写读路径；
    - 读不到（无 db / 无 version / 异常）⇒ 空映射，**只降级**（没有 AST ⇒ 判不了缺材料）；
    - 零写、零 LLM。
    """

    if db is None or version_id is None:
        return {}
    try:
        members, _skipped = _revision_members(db, tenant_id=tenant_id, version_id=version_id)
    except Exception:  # noqa: BLE001 - 版本事实读不到 ⇒ 空映射（调用方按"判不了"处理）
        logger.warning("版本 AST 读取失败（缺材料判定按无 AST 处理）", exc_info=True)
        return {}
    return {
        str(member.rule_key): member.ast
        for member in members
        if isinstance(member.ast, Mapping) and member.ast
    }


def _revision_members(
    db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID
) -> tuple[tuple[RevisionMember, ...], int]:
    """版本成员 → 不可变修订（**只读**；未启用的成员不算，分组项只计数）。"""
    stmt = (
        select(RuleSetVersionItem, RuleRevision, RuleIdentity)
        .join(
            RuleRevision,
            (RuleRevision.id == RuleSetVersionItem.rule_revision_id)
            & (RuleRevision.tenant_id == RuleSetVersionItem.tenant_id),
        )
        .join(
            RuleIdentity,
            (RuleIdentity.id == RuleRevision.rule_identity_id)
            & (RuleIdentity.tenant_id == RuleRevision.tenant_id),
        )
        .where(
            RuleSetVersionItem.tenant_id == tenant_id,
            RuleSetVersionItem.rule_set_version_id == version_id,
            RuleSetVersionItem.rule_revision_id.isnot(None),
        )
        .order_by(RuleSetVersionItem.ordinal.asc())
    )
    members: list[RevisionMember] = []
    skipped = 0
    for item, revision, identity in db.execute(stmt).all():
        if not bool(item.enabled):
            skipped += 1
            continue
        ast = revision.canonical_ast if isinstance(revision.canonical_ast, Mapping) else {}
        if not ast:
            skipped += 1
            continue
        members.append(
            RevisionMember(
                ordinal=int(item.ordinal),
                rule_key=str(identity.rule_key),
                ast=ast,
                revision_id=revision.id,
                rule_no=int(identity.rule_no or 0),
                origin=str(revision.origin or ""),
                legacy_uncompiled=bool(revision.legacy_uncompiled),
            )
        )
    group_items = db.execute(
        select(RuleSetVersionItem.id).where(
            RuleSetVersionItem.tenant_id == tenant_id,
            RuleSetVersionItem.rule_set_version_id == version_id,
            RuleSetVersionItem.rule_group_revision_id.isnot(None),
        )
    ).all()
    return tuple(members), skipped + len(group_items)


def _planner_finding(
    *,
    reason_code: str,
    need_key: str,
    rule_set_id: uuid.UUID,
    run_id: uuid.UUID,
    detail: Mapping[str, Any] | None = None,
) -> Any:
    """构造 Finding 上报入参（``target_kind="need"``，``target_ref="need:<need_id>"``）。"""

    from ..schemas.rule_lifecycle import FindingUpsertInput

    return FindingUpsertInput(
        rule_set_id=rule_set_id,
        run_id=run_id,
        finding_type=PLANNER_FINDING_TYPES.get(reason_code, PLANNER_FINDING_DEFAULT_TYPE),
        reason_code=reason_code,
        target_kind=PLANNER_FINDING_TARGET_KIND,
        target_ref=f"{PLANNER_FINDING_TARGET_KIND}:{need_key}",
        severity=PLANNER_FINDING_SEVERITY,
        blocking=PLANNER_FINDING_BLOCKING,
        discriminator=f"{reason_code}:{_text((detail or {}).get('reason')) or 'plan'}",
        impact={
            "need_key": need_key,
            "risk_level": _text((detail or {}).get("risk_level")) or "medium",
            "bulkable": True,
        },
        evidence=[
            {
                "kind": "evidence_plan",
                "ref": {
                    "need_key": need_key,
                    "reason_code": reason_code,
                    **{str(key): value for key, value in dict(detail or {}).items()},
                },
            }
        ],
    )


def _collect_finding_inputs(
    *,
    assembly: PlanAssembly,
    query_outcome: QueryOutcome,
    rule_set_id: uuid.UUID,
    run_id: uuid.UUID,
    needs_by_key: Mapping[str, PlannedNeed],
) -> tuple[list[Any], int]:
    """把"计划不出来 / LLM 不可用 / 同键异签名 / 新概念"落成 Finding 上报入参。"""

    inputs: list[Any] = []
    for item in assembly.unresolved:
        inputs.append(
            _planner_finding(
                reason_code="evidence_plan_unresolved",
                need_key=str(item["need_key"]),
                rule_set_id=rule_set_id,
                run_id=run_id,
                detail={"reason": str(item.get("reason") or "rule_has_no_field_target")},
            )
        )
    for need_key in query_outcome.missing_need_keys:
        plan = needs_by_key.get(need_key)
        if plan is None:
            continue
        batch_failed = need_key in set(query_outcome.failed_need_keys)
        reason = "llm_batch_failed" if batch_failed else "llm_omitted_need"
        reason_code = "planner_llm_unavailable" if batch_failed else "planner_llm_omitted_need"
        inputs.append(
            _planner_finding(
                reason_code=reason_code,
                need_key=need_key,
                rule_set_id=rule_set_id,
                run_id=run_id,
                detail={
                    "reason": reason,
                    "error_code": query_outcome.error_codes[-1] if query_outcome.error_codes else None,
                    "risk_level": plan.risk_level,
                },
            )
        )
    for item in assembly.conflicts:
        inputs.append(
            _planner_finding(
                reason_code="need_identity_conflict",
                need_key=str(item["need_key"]),
                rule_set_id=rule_set_id,
                run_id=run_id,
                detail={"reason": "signature_mismatch"},
            )
        )
    for need in assembly.needs:
        for concept in need.object_scope.get("novel_concepts") or []:
            inputs.append(
                _planner_finding(
                    reason_code="planner_novel_concept",
                    need_key=need.need_key,
                    rule_set_id=rule_set_id,
                    run_id=run_id,
                    detail={"reason": "novel_concept", "concept": str(concept)},
                )
            )
    dropped = 0
    if len(inputs) > MAX_PLANNER_FINDINGS:
        dropped = len(inputs) - MAX_PLANNER_FINDINGS
        inputs = inputs[:MAX_PLANNER_FINDINGS]
    return inputs, dropped


def _write_findings(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    run_id: Any,
    inputs: Sequence[Any],
) -> int:
    """逐条幂等上报（同指纹 ``touch`` / ``reopen``；**绝不**重复插行）。"""

    from .rule_lifecycle_service import upsert_finding

    written = 0
    for incoming in inputs:
        upsert_finding(db, tenant_id=tenant_id, incoming=incoming)
        written += 1
    return written


def _needs_payload(needs: Sequence[PlannedNeed]) -> list[dict[str, Any]]:
    return [need.as_requirement_payload() for need in needs]


def _persist_plan(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    task_id: uuid.UUID,
    version_id: uuid.UUID,
    existing: ExtractionPlan | None,
    needs: Sequence[PlannedNeed],
    stats: Mapping[str, Any],
) -> tuple[ExtractionPlan, int, int]:
    """落计划行 + needs 行（幂等；**终态 need 不被复位**）。返回 (行, 新增, 删除)。"""

    requirements = _needs_payload(needs)
    if existing is None:
        plan = ExtractionPlan(
            tenant_id=tenant_id,
            rule_set_version_id=version_id,
            review_task_id=task_id,
            schema_version=PLAN_SCHEMA_VERSION,
            planner_version=PLANNER_VERSION,
            requirements=requirements,
            completion_condition=plan_completion_condition(),
            status="active",
            stats=dict(stats),
        )
        db.add(plan)
        db.flush()
        existing_needs: dict[str, ExtractionNeed] = {}
    else:
        plan = existing
        plan.rule_set_version_id = version_id
        plan.requirements = requirements
        plan.completion_condition = plan_completion_condition()
        plan.status = "active"
        plan.error = None
        plan.stats = dict(stats)
        db.flush()
        rows = db.execute(
            select(ExtractionNeed).where(
                ExtractionNeed.tenant_id == tenant_id, ExtractionNeed.plan_id == plan.id
            )
        ).scalars()
        existing_needs = {str(row.need_key): row for row in rows}

    created = 0
    deleted = 0
    kept_terminal: list[str] = []
    planned_keys = {need.need_key for need in needs}
    for need in needs:
        row = existing_needs.get(need.need_key)
        if row is None:
            db.add(
                ExtractionNeed(
                    tenant_id=tenant_id,
                    plan_id=plan.id,
                    need_key=need.need_key,
                    semantic_query=need.semantic_query,
                    object_scope=dict(need.object_scope),
                    fact_type=need.fact_type,
                    risk_level=need.risk_level,
                    completion_condition=dict(need.completion_condition),
                    ref_rule_ids=list(need.ref_rule_ids),
                    status="open",
                )
            )
            created += 1
            continue
        terminal = str(row.status) in TERMINAL_NEED_STATUSES
        row.semantic_query = need.semantic_query
        row.object_scope = dict(need.object_scope)
        row.fact_type = need.fact_type
        row.risk_level = need.risk_level
        row.completion_condition = dict(need.completion_condition)
        row.ref_rule_ids = list(need.ref_rule_ids)
        if not terminal:
            row.status = "open"
            row.attempt_count = 0
        else:
            kept_terminal.append(str(row.need_key))
    for need_key, row in existing_needs.items():
        if need_key in planned_keys:
            continue
        if str(row.status) in TERMINAL_NEED_STATUSES:
            # 终态是**已定的结论**：重规划不得抹掉（可观察地留在计划里）
            kept_terminal.append(need_key)
            continue
        db.delete(row)
        deleted += 1
    db.flush()
    if kept_terminal:
        # 记账与 ``needs_created`` / ``needs_deleted`` 同处（``stats.planner``）：JSONB 不保序，
        # 消费方一律按键取值。
        payload = dict(plan.stats or {})
        planner_block = dict(payload.get("planner") or {})
        planner_block["needs_kept_terminal"] = sorted(set(kept_terminal))
        payload["planner"] = planner_block
        plan.stats = payload
        db.flush()
    return plan, created, deleted


def _supersede_other_plans(
    db: Session, *, tenant_id: uuid.UUID, task_id: uuid.UUID, keep_plan_id: uuid.UUID
) -> int:
    """同一任务下**别的 (schema, planner) 版本**的计划行标 ``superseded``（升版语义）。"""

    rows = db.execute(
        select(ExtractionPlan).where(
            ExtractionPlan.tenant_id == tenant_id,
            ExtractionPlan.review_task_id == task_id,
            ExtractionPlan.id != keep_plan_id,
            ExtractionPlan.status.in_(("draft", "active")),
        )
    ).scalars()
    count = 0
    for row in rows:
        row.status = "superseded"
        count += 1
    if count:
        db.flush()
    return count


def plan_for_review_task(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    task: Any,
    mode: str,
    llm: Any = None,
    prompts: Mapping[str, str] | None = None,
    force_replan: bool = False,
) -> PlanResult | None:
    """为一次审查任务编译抽取计划（``off`` / legacy / 无版本 ⇒ ``None``）。

    **零 LLM / 零写 / 零 Finding** 的前置：``mode="off"``、``legacy_version_mode=True``、
    任务快照里没有 ``version_id``、版本事实读不到、版本状态不是 ``published``。

    幂等：``(tenant, review_task, schema_version, planner_version)`` 上已有同 ``rule_digest``
    的计划 ⇒ **原样复用（零 LLM 调用）**；规则侧变了才就地刷新（终态 need 不复位）。
    """

    resolved_mode = mode if mode in PLANNER_MODES else MODE_OFF
    if resolved_mode == MODE_OFF:
        return None
    pin = review_version_pin.pin_from_snapshot(getattr(task, "pipeline_snapshot", None))
    if pin.legacy_version_mode or pin.version is None:
        return None
    facts = review_version_pin.load_version_facts(
        db, tenant_id=tenant_id, version_id=pin.version.version_id
    )
    if facts is None or facts.status != "published":
        logger.warning(
            "证据规划跳过：版本事实不可用 version=%s status=%s",
            pin.version.version_id,
            None if facts is None else facts.status,
        )
        return None
    version_row = db.execute(
        select(RuleSetVersion).where(
            RuleSetVersion.tenant_id == tenant_id, RuleSetVersion.id == facts.version_id
        )
    ).scalar_one_or_none()
    if version_row is None:  # pragma: no cover - load_version_facts 已保证存在
        return None
    rule_set_id = version_row.rule_set_id
    task_id = getattr(task, "id", None)
    if task_id is None:
        return None

    members, skipped_members = _revision_members(
        db, tenant_id=tenant_id, version_id=facts.version_id
    )
    requirements = collect_requirements(members)
    digest_of_rules = rule_digest(requirements)

    existing = db.execute(
        select(ExtractionPlan)
        .where(
            ExtractionPlan.tenant_id == tenant_id,
            ExtractionPlan.review_task_id == task_id,
            ExtractionPlan.schema_version == PLAN_SCHEMA_VERSION,
            ExtractionPlan.planner_version == PLANNER_VERSION,
        )
        .with_for_update()
    ).scalar_one_or_none()
    if (
        existing is not None
        and not force_replan
        and isinstance(existing.stats, Mapping)
        and str(existing.stats.get("rule_digest") or "") == digest_of_rules
        and str(existing.stats.get("rule_set_version_id") or "") == str(facts.version_id)
    ):
        # 复用：**零 LLM 调用、零写、零 Finding**（幂等的机械保证）
        rows = db.execute(
            select(ExtractionNeed)
            .where(ExtractionNeed.tenant_id == tenant_id, ExtractionNeed.plan_id == existing.id)
            .order_by(ExtractionNeed.need_key.asc())
        ).scalars()
        keys = tuple(str(row.need_key) for row in rows)
        stats_payload = dict(existing.stats or {})
        planner_stats = dict(stats_payload.get("planner") or {})
        return PlanResult(
            plan_id=existing.id,
            status=str(existing.status),
            reused=True,
            rule_digest=digest_of_rules,
            plan_digest=str(stats_payload.get("plan_digest") or ""),
            need_keys=keys,
            unresolved=tuple(
                str(item.get("need_key"))
                for item in (planner_stats.get("unresolved") or [])
                if isinstance(item, Mapping)
            ),
            findings_written=0,
            findings_skipped=len(planner_stats.get("findings", {}).get("skipped") or [])
            if isinstance(planner_stats.get("findings"), Mapping)
            else 0,
            llm_calls=0,
            mode=resolved_mode,
        )

    ontology = None
    ontology_error: str | None = None
    try:
        ontology = ontology_resolver.registry_view(db, tenant_id=tenant_id)
    except Exception as exc:  # noqa: BLE001 - 本体读不到**不阻塞**计划（只记 unresolved）
        ontology_error = type(exc).__name__
        logger.warning("本体注册表读取失败（不阻塞计划）: %s", exc)

    candidates = _query_candidates(requirements)
    query_outcome = generate_queries(
        candidates=candidates, ontology=ontology, llm=llm, prompts=prompts
    )
    assembly = assemble_needs(
        requirements=requirements,
        ontology=ontology,
        queries=query_outcome.queries,
    )
    needs_by_key = {need.need_key: need for need in assembly.needs}
    digest_of_plan = plan_digest(assembly.needs)

    stats: dict[str, Any] = {
        "schema": PLAN_SCHEMA_VERSION,
        "planner_version": PLANNER_VERSION,
        "mode": resolved_mode,
        "shadow": resolved_mode == MODE_SHADOW,
        "rule_set_version_id": str(facts.version_id),
        "version_no": int(facts.version_no),
        "rule_digest": digest_of_rules,
        "plan_digest": digest_of_plan,
        "members": {
            "total": len(members) + skipped_members,
            "planned": len(members),
            "skipped": skipped_members,
        },
        "planner": {
            **dict(assembly.stats),
            "batches": query_outcome.batches,
            "llm_calls": query_outcome.llm_calls,
            "llm_error_codes": list(query_outcome.error_codes),
            "duplicate_need_keys": list(query_outcome.duplicate_need_keys),
            "unknown_need_keys": list(query_outcome.unknown_need_keys),
            "rejected_values": [dict(item) for item in query_outcome.rejected_values],
            "prompt": dict(query_outcome.prompt_snapshot),
            "model": query_outcome.model,
            "call_params": dict(PLANNER_LLM_CALL_PARAMS),
            "ontology_error": ontology_error,
            "findings": {"written": 0, "skipped": [], "dropped": 0},
        },
    }

    finding_inputs: list[Any] = []
    skipped_findings: list[dict[str, Any]] = []
    run_id = _run_uuid(facts.publish_run_id)
    if run_id is not None:
        exists = db.execute(
            select(RuleCompilationRun.id).where(
                RuleCompilationRun.tenant_id == tenant_id,
                RuleCompilationRun.id == run_id,
            )
        ).scalar_one_or_none()
        if exists is None:
            run_id = None
    if run_id is None:
        # Q8b：无 run 的版本（legacy_v0）**不发 Finding**，改在 stats 记账（可观察、不静默）
        for item in _pending_reason_codes(assembly, query_outcome):
            skipped_findings.append({**item, "reason": "no_compilation_run"})
    else:
        finding_inputs, dropped = _collect_finding_inputs(
            assembly=assembly,
            query_outcome=query_outcome,
            rule_set_id=rule_set_id,
            run_id=run_id,
            needs_by_key=needs_by_key,
        )
        stats["planner"]["findings"]["dropped"] = dropped

    plan, created, deleted = _persist_plan(
        db,
        tenant_id=tenant_id,
        task_id=task_id,
        version_id=facts.version_id,
        existing=existing,
        needs=assembly.needs,
        stats=stats,
    )
    superseded = _supersede_other_plans(
        db, tenant_id=tenant_id, task_id=task_id, keep_plan_id=plan.id
    )

    written = 0
    findings_error: str | None = None
    if finding_inputs:
        try:
            # Finding 写失败不得丢计划（计划是判定输入，Finding 是可观察记账）
            with db.begin_nested():
                written = _write_findings(
                    db,
                    tenant_id=tenant_id,
                    rule_set_id=rule_set_id,
                    run_id=run_id,
                    inputs=finding_inputs,
                )
        except Exception as exc:  # noqa: BLE001 - 记进 stats，绝不静默
            findings_error = type(exc).__name__
            written = 0
            logger.warning("计划期 Finding 写入失败（计划照常落库）: %s", exc)
    planner_stats = dict(plan.stats.get("planner") or {})
    findings_block = dict(planner_stats.get("findings") or {})
    findings_block.update({"written": written, "skipped": skipped_findings})
    if findings_error is not None:
        findings_block["error"] = findings_error
    planner_stats["findings"] = findings_block
    planner_stats["needs_created"] = created
    planner_stats["needs_deleted"] = deleted
    planner_stats["plans_superseded"] = superseded
    updated = dict(plan.stats or {})
    updated["planner"] = planner_stats
    plan.stats = updated
    db.flush()
    return PlanResult(
        plan_id=plan.id,
        status=str(plan.status),
        reused=False,
        rule_digest=digest_of_rules,
        plan_digest=digest_of_plan,
        need_keys=tuple(need.need_key for need in assembly.needs),
        unresolved=tuple(str(item["need_key"]) for item in assembly.unresolved),
        findings_written=written,
        findings_skipped=len(skipped_findings),
        llm_calls=query_outcome.llm_calls,
        mode=resolved_mode,
    )


def _run_uuid(value: Any) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    text = _text(value)
    if not text:
        return None
    try:
        return uuid.UUID(text)
    except (TypeError, ValueError):
        return None


def _query_candidates(requirements: Sequence[NeedSource]) -> tuple[NeedSource, ...]:
    """送 LLM 的候选：每个 need 只送一条（按 ``(rule_key, ordinal)`` 首见的那条）。"""

    seen: set[str] = set()
    out: list[NeedSource] = []
    for item in sorted(requirements, key=lambda x: (x.need_key, x.rule_key, int(x.ordinal))):
        if item.need_key in seen:
            continue
        seen.add(item.need_key)
        out.append(item)
    return tuple(out)


def _pending_reason_codes(
    assembly: PlanAssembly, query_outcome: QueryOutcome
) -> list[dict[str, Any]]:
    """无 run 时的记账明细（与"若可发 Finding"一一对应，便于 E6.1 读 stats）。"""

    failed_set = set(query_outcome.failed_need_keys)
    items: list[dict[str, Any]] = []
    for entry in assembly.unresolved:
        items.append(
            {
                "reason_code": "evidence_plan_unresolved",
                "need_key": str(entry["need_key"]),
            }
        )
    for need_key in query_outcome.missing_need_keys:
        items.append(
            {
                "reason_code": (
                    "planner_llm_unavailable"
                    if need_key in failed_set
                    else "planner_llm_omitted_need"
                ),
                "need_key": need_key,
            }
        )
    for entry in assembly.conflicts:
        items.append({"reason_code": "need_identity_conflict", "need_key": str(entry["need_key"])})
    for need in assembly.needs:
        for _concept in need.object_scope.get("novel_concepts") or []:
            items.append({"reason_code": "planner_novel_concept", "need_key": need.need_key})
    return items


__all__ = [
    "PLANNER_VERSION",
    "PLANNER_MODE_KEY",
    "PLANNER_MODES",
    "PLANNER_BATCH_NEEDS",
    "PLANNER_PROMPT_KEYS",
    "PLANNER_LLM_CALL_PARAMS",
    "PLANNER_LLM_ERROR_CODES",
    "PLANNER_FINDING_TYPES",
    "PLANNER_FINDING_DEFAULT_TYPE",
    "PLANNER_FINDING_SEVERITY",
    "PLANNER_FINDING_BLOCKING",
    "PLANNER_FINDING_TARGET_KIND",
    "MAX_PLANNER_FINDINGS",
    "QUERY_SOURCE_LLM",
    "QUERY_SOURCE_RULE_TEXT",
    "QUERY_SOURCES",
    "TERMINAL_NEED_STATUSES",
    "MODE_OFF",
    "MODE_SHADOW",
    "MODE_LIVE",
    "RevisionMember",
    "NeedSource",
    "PlannedNeed",
    "PlanAssembly",
    "QueryOutcome",
    "PlanResult",
    "OntologyHint",
    "derive_need_key",
    "collect_requirements",
    "assemble_needs",
    "risk_level_for",
    "max_risk",
    "fact_type_for",
    "need_completion_condition",
    "plan_completion_condition",
    "ontology_hints",
    "ontology_digest",
    "rule_digest",
    "plan_digest",
    "resolve_planner_mode",
    "generate_queries",
    "plan_for_review_task",
]
