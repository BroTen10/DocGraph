# -*- coding: utf-8 -*-
"""Task E5.4：证据缺口闭环（Gap Resolver）——把"字段缺失 → 无法核验"改成"缺口 → 检索/重读 → 终态"。

**职责边界（Q2）**：消费 E5.1 的计划 needs、E5.2 的检索账（``TaskOutcome``）与质量门结果，
产出**三态**（``ready`` / ``awaiting_evidence`` / ``escalated``）并落 need 终态与 canonical 裁决。
本模块**不检索、不重读、不调 LLM**（检索归 E5.2、判定归 E5.3/judge）。

**写路径唯一入口（Q7b）**：canonical 一律经
:func:`app.services.evidence_ingest_service.upsert_canonical_fact`（内部委托既有
``upsert_conflicting_canonical_fact`` / ``_supersede_slot``，同一条两段式取代链）；
本模块**零** ``CanonicalFact(...)`` 构造（AST 守卫）。

**开关（Q9）**：复用既有 ``review.evidence_plan_v2_mode``（``MODE_KEYS`` 恒 10）。

- ``off`` ⇒ 返回 ``None``（零读 / 零写 / 零 LLM，``detail`` 无新键）；
- ``shadow`` ⇒ 只算三态 + 写 ``plan.stats``（**零写**、不影响 judge/人工队列）；
- ``live|canary`` ⇒ 写 + 供 judge 的 gate 使用。

**三态真值表（Q3 / Q3b，先命中先定）**：

===============================================  ==========================================
事实                                             终态
===============================================  ==========================================
任一升级（``escalations != ∅``）                  ``escalated``（按映射表给缺口码）
任一可接受证据（``present``）                     ``ready``（``evidence_present``）
``material_missing is True``                     ``awaiting_evidence``（``material_missing``）
任一 ``not_found``                               ``awaiting_evidence``（按映射表给缺口码）
in_scope 全 ``absent`` ∧ 最严九条成立             ``ready``（``exhaustive_absence``）
没查过（无账 / 非 llm 查询 / 无检索面 / 只被
legacy 覆盖 / 门没跑）                            ``awaiting_evidence``（``evidence_not_searched``）
其余（含 ``proof.exhaustive is False``）          ``awaiting_evidence``（``evidence_incomplete``）
===============================================  ==========================================
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional, Sequence

from sqlalchemy import select

from . import evidence_ingest_service as ingest
from . import evidence_planner as planner
from . import evidence_retriever as retriever
from . import ontology_resolver
from .doc_normalizer import normalize_doc_type

logger = logging.getLogger(__name__)

# ============================================================================
# 版本 / 开关 / 结构常量
# ============================================================================

RESOLVER_VERSION: str = "evidence_gap_resolver/1"

#: 模式来源与 E5.1/E5.2 **同一个键**（``MODE_KEYS`` 恒 10；Q9）。
MODE_KEY: str = planner.PLANNER_MODE_KEY

MODE_OFF: str = planner.MODE_OFF
MODE_SHADOW: str = planner.MODE_SHADOW
MODE_LIVE: str = planner.MODE_LIVE

#: **结构常量**（不是 KNOB，绝不 ``get_setting``）：同一 need 在本任务内的判定轮次上限。
MAX_GAP_ATTEMPTS: int = 1

#: 三态（**没有第四态**：最终 verdict 仍用 ``unverifiable``，状态区分落 ``detail["evidence_gap"]``）。
GAP_READY: str = "ready"
GAP_AWAITING: str = "awaiting_evidence"
GAP_ESCALATED: str = "escalated"
GAP_STATES: tuple[str, ...] = (GAP_READY, GAP_AWAITING, GAP_ESCALATED)

#: 缺口原因码（闭集；judge/E6.1 按键取值）。
REASON_MATERIAL_MISSING: str = "material_missing"
REASON_NOT_SEARCHED: str = "evidence_not_searched"
REASON_INCOMPLETE: str = "evidence_incomplete"
REASON_VALUE_CONFLICT: str = "value_conflict"
REASON_LOW_LEGIBILITY: str = "low_legibility"
REASON_PROVIDER_FAILURE: str = "provider_failure"
REASON_BUDGET_EXHAUSTED: str = "budget_exhausted"
GAP_REASON_CODES: tuple[str, ...] = (
    REASON_MATERIAL_MISSING,
    REASON_NOT_SEARCHED,
    REASON_INCOMPLETE,
    REASON_VALUE_CONFLICT,
    REASON_LOW_LEGIBILITY,
    REASON_PROVIDER_FAILURE,
    REASON_BUDGET_EXHAUSTED,
)

#: ``ready`` 的原因码（不是缺口码；与 R5 的 ``exhaustive_absence`` 同名，供 E5.5 消费）。
REASON_PRESENT: str = "evidence_present"
REASON_EXHAUSTIVE_ABSENCE: str = "exhaustive_absence"
READY_REASON_CODES: tuple[str, ...] = (REASON_PRESENT, REASON_EXHAUSTIVE_ABSENCE)
RESOLUTION_REASON_CODES: tuple[str, ...] = GAP_REASON_CODES + READY_REASON_CODES

#: need 终态（**不可逆**；``open`` 仍是非终态）。
NEED_SATISFIED: str = "satisfied"
NEED_UNSATISFIED: str = "unsatisfied"
NEED_ESCALATED: str = "escalated"

#: 两张映射表（**全兜底**：闭集外的原因码一律落到 ``evidence_incomplete``，绝不 KeyError）。
ESCALATION_TO_GAP_CODE: Mapping[str, str] = {
    "conflict_unresolved": REASON_VALUE_CONFLICT,
    "illegible_unrecoverable": REASON_LOW_LEGIBILITY,
    "budget_exhausted": REASON_BUDGET_EXHAUSTED,
    "provider_failure": REASON_PROVIDER_FAILURE,
    "window_incomplete": REASON_INCOMPLETE,
    "geometry_unavailable": REASON_INCOMPLETE,
}
NOT_FOUND_TO_GAP_CODE: Mapping[str, str] = {
    "no_proof": REASON_NOT_SEARCHED,
    "query_source_not_llm": REASON_NOT_SEARCHED,
    "searched_nothing": REASON_NOT_SEARCHED,
    "dry_run": REASON_NOT_SEARCHED,
    "client_unavailable": REASON_NOT_SEARCHED,
    "no_declared_scope": REASON_NOT_SEARCHED,
    "legacy_projection_only": REASON_NOT_SEARCHED,
    "not_exhaustive": REASON_INCOMPLETE,
    "exhausted": REASON_INCOMPLETE,
    **{key: REASON_INCOMPLETE for key in retriever.EXHAUSTIVE_KEYS},
    **{reason: ESCALATION_TO_GAP_CODE[reason] for reason in retriever.ESCALATION_REASONS},
}
GAP_CODE_FALLBACK: str = REASON_INCOMPLETE

#: canonical 裁决状态（与 ``CanonicalFact`` 的 CHECK 同值；只用这四个）。
CANONICAL_PRESENT: str = "present"
CANONICAL_ABSENT: str = "absent"
CANONICAL_NOT_FOUND: str = "not_found"
CANONICAL_CONFLICTING: str = "conflicting"
CANONICAL_RULINGS: tuple[str, ...] = (
    CANONICAL_PRESENT,
    CANONICAL_ABSENT,
    CANONICAL_NOT_FOUND,
    CANONICAL_CONFLICTING,
)

#: 升级原因里的"冲突"码（走既有 ``upsert_conflicting_canonical_fact`` 入口）。
ESCALATION_CONFLICT: str = "conflict_unresolved"

#: ``absent`` 的九条最严判据（Q8；**全部复用 E5.2 已算出的事实**，写点再逐条复核）。
ABSENT_CONDITIONS: tuple[str, ...] = (
    "status_exhausted",
    "mode_live",
    "proof_all_true",
    "searched_rows",
    "no_accepted",
    "no_escalations",
    "no_legacy_hits",
    "llm_query",
    "gate_clean",
)


def resolve_mode(flags_snapshot: Any) -> str:
    """从任务启动快照解析模式（**与 E5.1/E5.2 同一个键**；fail-closed ⇒ ``off``）。"""

    return planner.resolve_planner_mode(flags_snapshot)


#: 三个 mode 判定助手（**E5.3 的 ``mode_is_v2`` / ``mode_is_shadow`` 同模式**）：
#: mode 比较只出现在这几个声明的入口里（``tests/test_page_evidence_ingest.py`` 的 AST 守卫）。
def is_off_mode(mode: Any) -> bool:
    """是否 ``off``（零读 / 零写 / 零 LLM）。"""

    return str(mode or "") == MODE_OFF


def is_shadow_mode(mode: Any) -> bool:
    """是否 ``shadow``（只算不写）。"""

    return str(mode or "") == MODE_SHADOW


def is_live_mode(mode: Any) -> bool:
    """是否 ``live|canary``（``resolve_mode`` 已把 ``canary`` 归一到 ``live``）。"""

    return str(mode or "") == MODE_LIVE


# ============================================================================
# 纯核 ①：映射表
# ============================================================================


def gap_code_for_escalation(reason: Any) -> str:
    """升级原因码 → 缺口码（**全兜底**：闭集外不抛、落到 ``evidence_incomplete``）。"""

    return ESCALATION_TO_GAP_CODE.get(str(reason or ""), GAP_CODE_FALLBACK)


def gap_code_for_not_found(reason: Any) -> str:
    """``not_found`` 的原因码 → 缺口码（**全兜底**）。"""

    return NOT_FOUND_TO_GAP_CODE.get(str(reason or ""), GAP_CODE_FALLBACK)


# ============================================================================
# 纯核 ②：absent 的九条最严判据（Q8）
# ============================================================================


def absent_blockers(
    *,
    status: Any,
    reason: Any,
    mode: Any,
    dry_run: Any,
    proof: Any = None,
    accepted: Sequence[Any] = (),
    escalations: Sequence[Any] = (),
    legacy_field_hits: Any = 0,
    query_source: Any = "",
    terms: Sequence[Any] = (),
    gate_ran: Any = False,
    blocking_codes: Sequence[Any] = (),
) -> tuple[str, ...]:
    """逐条复核九条最严判据，返回**未通过的条件名**（空 = 九条全真，才允许写 ``absent``）。

    缺一即拒 ⇒ 调用方按 :func:`canonical_ruling` 的显式真值表决定写什么（**绝不写没依据的裁决**）。
    """

    six = {}
    keys = (
        None if proof is None else getattr(proof, "keys", None)
    )
    if isinstance(keys, Mapping):
        six = dict(keys)
    elif isinstance(proof, Mapping):
        six = {key: proof.get(key) for key in retriever.EXHAUSTIVE_KEYS}
    failed: list[str] = []
    if not (str(status or "") == retriever.STATUS_ABSENT and str(reason or "") == "exhausted"):
        failed.append("status_exhausted")
    if not (is_live_mode(mode) and dry_run is False):
        failed.append("mode_live")
    if len(six) != len(retriever.EXHAUSTIVE_KEYS) or not all(
        bool(six.get(key)) for key in retriever.EXHAUSTIVE_KEYS
    ):
        failed.append("proof_all_true")
    searched = 0 if proof is None else int(getattr(proof, "searched_rows", 0) or 0)
    if searched <= 0:
        failed.append("searched_rows")
    if tuple(accepted or ()):
        failed.append("no_accepted")
    if tuple(escalations or ()):
        failed.append("no_escalations")
    if int(legacy_field_hits or 0) != 0:
        failed.append("no_legacy_hits")
    if not (str(query_source or "") == planner.QUERY_SOURCE_LLM and tuple(terms or ())):
        failed.append("llm_query")
    if not gate_ran or tuple(blocking_codes or ()):
        failed.append("gate_clean")
    return tuple(failed)


def absent_writable(**kwargs: Any) -> bool:
    """:func:`absent_blockers` 的布尔形态（**九条全真才 True**）。"""

    return not absent_blockers(**kwargs)


# ============================================================================
# 纯核 ③：material_missing（Q3b）
# ============================================================================


def declared_doc_types(
    ast: Mapping[str, Any] | None,
    *,
    normalize: Any = None,
) -> tuple[tuple[str, ...], int]:
    """规则 AST 声明的**文档类型清单**与"至少需要几个"（``(声明, 需要数)``）。

    - 只认 ``object.literal`` 的**列表**（标量 literal 是语义容器 —— "相关单证" —— 不是清单）；
    - 列表项经 ``normalize``（生产口径 = 既有 :func:`doc_normalizer.normalize_doc_type`）折叠；
    - 需要数 = ``at_least_n``（``quantifier == "at_least"`` 时）否则 ``len(声明)``。
    """

    if not isinstance(ast, Mapping):
        return (), 0
    obj = ast.get("object")
    literal = obj.get("literal") if isinstance(obj, Mapping) else None
    if not isinstance(literal, (list, tuple)):
        return (), 0
    names: list[str] = []
    for item in literal:
        text = str(item).strip() if isinstance(item, (str, int, float)) else ""
        if not text:
            continue
        if normalize is not None:
            folded = str(normalize(text) or "").strip()
            text = folded or text
        if text not in names:
            names.append(text)
    if not names:
        return (), 0
    required = len(names)
    at_least = ast.get("at_least_n")
    if (
        str(ast.get("quantifier") or "") == "at_least"
        and isinstance(at_least, int)
        and not isinstance(at_least, bool)
        and at_least >= 1
    ):
        required = int(at_least)
    return tuple(names), required


def material_gap(
    asts: Iterable[Mapping[str, Any]] | Mapping[str, Any] | None,
    case_doc_types: Iterable[Any] = (),
    *,
    known_doc_types: Iterable[Any] | None = None,
    normalize: Any = None,
) -> Optional[bool]:
    """缺材料判据：``True`` 缺 / ``False`` 不缺 / ``None`` **判不了（不得据它报缺材料）**。

    - 任一规则声明"需要 N 个单据，本案只有 M 个（M < N）" ⇒ ``True``；
    - 声明为空（无 literal 列表 / 空列表）⇒ ``None``；
    - 声明项**全是本体未解析的容器对象**（给定了 ``known_doc_types`` 且一个都不在里面）⇒ ``None``；
    - 其余 ⇒ ``False``（声明都能在本案找到）。
    """

    if isinstance(asts, Mapping):
        asts = [asts]
    case = {str(item).strip() for item in (case_doc_types or ()) if str(item).strip()}
    known = None if known_doc_types is None else {
        str(item).strip() for item in (known_doc_types or ()) if str(item).strip()
    }
    verdict: Optional[bool] = None
    saw_false = False
    for ast in asts or ():
        names, required = declared_doc_types(ast, normalize=normalize)
        if not names or required <= 0:
            continue
        if known is not None and not any(name in known for name in names):
            # 全是本体未解析的容器对象 ⇒ 判不了（红线 1：不自建别名表去猜）
            continue
        if len([name for name in names if name in case]) < required:
            return True
        saw_false = True
    if saw_false:
        return False
    return verdict


# ============================================================================
# 纯核 ④：三态真值表
# ============================================================================


@dataclass(frozen=True)
class NeedFacts:
    """一条 need 的判定输入（**全部来自 E5.1/E5.2/门已算出的事实**；纯数据）。"""

    escalations: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    has_outcome: bool = False
    has_present: bool = False
    in_scope_absent_all: bool = False
    absent_ok: bool = False
    material_missing: Optional[bool] = None
    query_source: str = ""
    terms: tuple[str, ...] = ()
    legacy_field_hits: int = 0
    gate_ran: bool = False
    terminated: str = ""


def classify_need_state(facts: NeedFacts) -> tuple[str, str]:
    """三态真值表（**先命中先定**）：返回 ``(state, reason_code)``。"""

    if facts.terminated:
        if facts.terminated == NEED_ESCALATED:
            return GAP_ESCALATED, REASON_INCOMPLETE
        if facts.terminated == NEED_SATISFIED:
            return GAP_READY, REASON_PRESENT
        if facts.terminated == "skipped":
            return GAP_READY, REASON_PRESENT
        # ``unsatisfied``：上一轮已定的"没有可用证据" ⇒ 保守按等证据处理（**不产生确定性结论**）
        return GAP_AWAITING, REASON_INCOMPLETE
    if facts.escalations:
        return GAP_ESCALATED, gap_code_for_escalation(facts.escalations[0])
    if facts.has_present:
        return GAP_READY, REASON_PRESENT
    if facts.material_missing is True:
        return GAP_AWAITING, REASON_MATERIAL_MISSING
    not_found_reason = next(
        (
            reason
            for status, reason in zip(facts.statuses, facts.reasons)
            if status == retriever.STATUS_NOT_FOUND
        ),
        None,
    )
    if not_found_reason is not None:
        return GAP_AWAITING, gap_code_for_not_found(not_found_reason)
    if facts.has_outcome and facts.in_scope_absent_all and facts.absent_ok:
        return GAP_READY, REASON_EXHAUSTIVE_ABSENCE
    if (
        not facts.has_outcome
        or facts.query_source != planner.QUERY_SOURCE_LLM
        or not facts.terms
        or int(facts.legacy_field_hits or 0) > 0
        or not facts.gate_ran
    ):
        return GAP_AWAITING, REASON_NOT_SEARCHED
    return GAP_AWAITING, REASON_INCOMPLETE


def need_status_for(state: str, *, has_present: bool) -> str:
    """三态 → need 终态（词表只有 ``satisfied|unsatisfied|escalated``，无迁移）。"""

    if state == GAP_ESCALATED:
        return NEED_ESCALATED
    if state == GAP_READY and has_present:
        return NEED_SATISFIED
    return NEED_UNSATISFIED


def combine_states(states: Sequence[str]) -> str:
    """intent 级三态：**升级优先、其次等证据**，无 need 恒 ``ready``（今天行为不变）。"""

    values = tuple(states)
    if not values:
        return GAP_READY
    if GAP_ESCALATED in values:
        return GAP_ESCALATED
    if GAP_AWAITING in values:
        return GAP_AWAITING
    return GAP_READY


def canonical_ruling(
    *,
    has_present: bool,
    escalations: Sequence[str] = (),
    statuses: Sequence[str] = (),
    absent_ok: bool = False,
) -> Optional[str]:
    """一条 need × 文档的 canonical 裁决（``None`` = **没有裁决 ⇒ 不写**）。

    **显式真值表**（按序判定，先命中先定；`absent_ok` = :func:`absent_writable` 的结果）::

        #  条件                                                  canonical         依据
        1  有可接受证据（present）                               present           观察到的事实
        2  升级含 conflict_unresolved                           conflicting       门⑤ 的冲突裁决（既有入口）
        3  E5.2 判过 absent ∧ 九条全真                            absent            穷尽裁决（唯一 absent 写者）
        4  E5.2 判过 absent ∧ 九条缺一                            not_found         "查不全"的降级命名（绝不 absent）
        5  E5.2 判 escalated（供应商/预算/窗口/几何/不可辨认）      not_found         "没查全"⇒ 不冒充 absent
        6  其余（status=not_found / 没有这一跑 / 没查过）          **不写**          没有依据的裁决比不写更坏
                                                                                  （写 not_found 会让同槽
                                                                                   唯一可引用行被
                                                                                   not_selected_by_canonical 拒收）

    ``present`` 只有在**解得出被选中的候选行**时才真正落库（见 :func:`_write_canonical`）：
    ``selected_candidate_id`` 为空的 present 裁决同样是"不可引用"的坏裁决。
    """

    if has_present:
        return CANONICAL_PRESENT
    if ESCALATION_CONFLICT in tuple(escalations or ()):
        return CANONICAL_CONFLICTING
    status_values = tuple(str(item) for item in (statuses or ()))
    if retriever.STATUS_ABSENT in status_values:
        return CANONICAL_ABSENT if absent_ok else CANONICAL_NOT_FOUND
    if retriever.STATUS_ESCALATED in status_values:
        # 供应商/预算/窗口/几何/不可辨认 ⇒ 降级写 not_found（**绝不冒充 absent**）
        return CANONICAL_NOT_FOUND
    return None


# ============================================================================
# 数据：NeedResolution / GapReport
# ============================================================================


@dataclass(frozen=True)
class NeedResolution:
    """一条 need 的终态裁定（纯数据；``detail["evidence_gap"]`` 的来源）。"""

    need_key: str
    state: str
    reason_code: str
    need_status: str
    attempts: int = 0
    need_id: uuid.UUID | None = None
    plan_id: uuid.UUID | None = None
    terminal: bool = False
    field_key: str = ""
    statuses: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    escalations: tuple[str, ...] = ()
    documents: tuple[str, ...] = ()
    canonical_statuses: tuple[str, ...] = ()
    has_present: bool = False
    material_missing: Optional[bool] = None
    query_source: str = ""
    terms: tuple[str, ...] = ()
    legacy_field_hits: int = 0
    gate_ran: bool = False
    quality_decision: Optional[str] = None
    blocking_codes: tuple[str, ...] = ()

    @property
    def writable(self) -> bool:
        """是否该写 need 终态（终态已定的 need **不复位**）。"""

        return not self.terminal

    def as_stats(self) -> dict[str, Any]:
        return {
            "need_key": self.need_key,
            "state": self.state,
            "reason_code": self.reason_code,
            "need_status": self.need_status,
            "attempts": int(self.attempts),
            "field_key": self.field_key,
            "statuses": list(self.statuses),
            "reasons": list(self.reasons),
            "escalations": list(self.escalations),
            "canonical_statuses": list(self.canonical_statuses),
            "material_missing": self.material_missing,
            "query_source": self.query_source,
            "legacy_field_hits": int(self.legacy_field_hits),
            "gate_ran": bool(self.gate_ran),
            "quality_decision": self.quality_decision,
            "blocking_codes": list(self.blocking_codes),
            "terminal": bool(self.terminal),
        }

    def as_ruling(self) -> dict[str, Any]:
        """给 judge / E5.5 的证据裁决（**闭键**；绝不伪造事实行）。"""

        return {
            "need_key": self.need_key,
            "state": self.state,
            "reason_code": self.reason_code,
            "field_key": self.field_key,
            "statuses": list(self.statuses),
            "escalations": list(self.escalations),
            "canonical_statuses": list(self.canonical_statuses),
            "attempts": int(self.attempts),
        }


@dataclass
class GapReport:
    """一次缺口闭环的完整结果（judge 只读这个对象；纯数据 + 查表）。"""

    mode: str
    plan_id: uuid.UUID | None = None
    resolutions: tuple[NeedResolution, ...] = ()
    need_keys_by_rule: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    shadow: bool = False
    writes: Mapping[str, Any] = field(default_factory=dict)

    # ---- 查询（intent 只带 need_keys，查表在报告里） ----

    def resolution_for(self, need_key: Any) -> Optional[NeedResolution]:
        key = str(need_key or "")
        for item in self.resolutions:
            if item.need_key == key:
                return item
        return None

    def _states_of(self, intent: Mapping[str, Any]) -> tuple[str, ...]:
        keys = tuple(intent.get("need_keys") or ())
        return tuple(
            item.state
            for key in keys
            for item in (self.resolution_for(key),)
            if item is not None
        )

    def state_for_intent(self, intent: Mapping[str, Any]) -> str:
        """intent 级三态；**无 need / need 不在本报告里 ⇒ ``ready``**（今天行为不变）。"""

        return combine_states(self._states_of(intent))

    def reason_for_intent(self, intent: Mapping[str, Any]) -> Optional[str]:
        state = self.state_for_intent(intent)
        for key in tuple(intent.get("need_keys") or ()):
            item = self.resolution_for(key)
            if item is not None and item.state == state:
                return item.reason_code
        return None

    def rulings_for_intent(self, intent: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
        """该 intent 关联 need 的证据裁决（present / absent / not_found / conflicting）。"""

        return tuple(
            item.as_ruling()
            for key in tuple(intent.get("need_keys") or ())
            for item in (self.resolution_for(key),)
            if item is not None
        )

    def states_by_intent(self, intents: Iterable[Mapping[str, Any]]) -> dict[str, str]:
        return {
            str(intent.get("intent_id") or ""): self.state_for_intent(intent)
            for intent in intents
        }

    def reasons_by_intent(self, intents: Iterable[Mapping[str, Any]]) -> dict[str, Optional[str]]:
        return {
            str(intent.get("intent_id") or ""): self.reason_for_intent(intent)
            for intent in intents
        }

    def rulings_by_intent(
        self, intents: Iterable[Mapping[str, Any]]
    ) -> dict[str, tuple[dict[str, Any], ...]]:
        return {
            str(intent.get("intent_id") or ""): self.rulings_for_intent(intent)
            for intent in intents
        }

    # ---- 记账 ----

    def counts(self) -> dict[str, int]:
        payload = {state: 0 for state in GAP_STATES}
        for item in self.resolutions:
            payload[item.state] = int(payload.get(item.state, 0)) + 1
        return payload

    def as_stats(self) -> dict[str, Any]:
        reasons: dict[str, int] = {}
        for item in self.resolutions:
            reasons[item.reason_code] = int(reasons.get(item.reason_code, 0)) + 1
        return {
            "version": RESOLVER_VERSION,
            "mode": self.mode,
            "shadow": bool(self.shadow),
            "plan_id": None if self.plan_id is None else str(self.plan_id),
            "max_gap_attempts": int(MAX_GAP_ATTEMPTS),
            "states": self.counts(),
            "reasons": dict(sorted(reasons.items())),
            "writes": dict(self.writes),
            "needs": [item.as_stats() for item in self.resolutions],
        }


# ============================================================================
# 读路径（只读；零写）
# ============================================================================


def version_asts(
    db: Any, *, tenant_id: uuid.UUID, version_id: uuid.UUID | None
) -> dict[str, Mapping[str, Any]]:
    """版本成员的**只读 AST 代理**：委托 E5.1 的同名单一实现（本模块不另写读路径）。"""

    return planner.version_asts(db, tenant_id=tenant_id, version_id=version_id)


def _load_plan(db: Any, *, tenant_id: uuid.UUID, plan_result: Any, task: Any) -> Any:
    from ..models import ExtractionPlan  # noqa: PLC0415 - 只在这里用

    plan_id = getattr(plan_result, "plan_id", None)
    if plan_id is not None:
        row = db.execute(
            select(ExtractionPlan).where(
                ExtractionPlan.tenant_id == tenant_id, ExtractionPlan.id == plan_id
            )
        ).scalar_one_or_none()
        if row is not None:
            return row
    task_id = getattr(task, "id", None)
    if task_id is None:
        return None
    return db.execute(
        select(ExtractionPlan)
        .where(
            ExtractionPlan.tenant_id == tenant_id,
            ExtractionPlan.review_task_id == task_id,
            ExtractionPlan.schema_version == planner.PLAN_SCHEMA_VERSION,
            ExtractionPlan.planner_version == planner.PLANNER_VERSION,
        )
        .order_by(ExtractionPlan.created_at.desc())
        .limit(1)
    ).scalars().first()


def _load_needs(db: Any, *, tenant_id: uuid.UUID, plan_id: uuid.UUID | None) -> list[Any]:
    from ..models import ExtractionNeed  # noqa: PLC0415

    if plan_id is None:
        return []
    return list(
        db.execute(
            select(ExtractionNeed)
            .where(
                ExtractionNeed.tenant_id == tenant_id,
                ExtractionNeed.plan_id == plan_id,
            )
            .order_by(ExtractionNeed.need_key.asc())
        ).scalars()
    )


def need_keys_by_rule(needs: Iterable[Any]) -> dict[str, tuple[str, ...]]:
    """``rule_key → need_keys``（来自 need 行的 ``ref_rule_ids``；**不新建映射表**）。"""

    out: dict[str, list[str]] = {}
    for need in needs:
        key = str(getattr(need, "need_key", "") or "")
        if not key:
            continue
        for rule_key in getattr(need, "ref_rule_ids", None) or ():
            text = str(rule_key or "").strip()
            if not text:
                continue
            bucket = out.setdefault(text, [])
            if key not in bucket:
                bucket.append(key)
    return {rule_key: tuple(keys) for rule_key, keys in out.items()}


def _quality_by_revision(
    db: Any, *, tenant_id: uuid.UUID, retrieval: Any
) -> dict[str, Any]:
    """need × 文档**实际用的**门结果（按修订取；**不重算**，只反读 ``stats.quality``）。"""

    from ..models import DocumentRevision  # noqa: PLC0415

    revision_ids = {
        str(getattr(outcome, "revision_id", ""))
        for outcome in (getattr(retrieval, "needs", ()) or ())
        if getattr(outcome, "revision_id", None) is not None
    }
    if not revision_ids:
        return {}
    rows = list(
        db.execute(
            select(DocumentRevision).where(
                DocumentRevision.tenant_id == tenant_id,
                DocumentRevision.id.in_([uuid.UUID(item) for item in revision_ids]),
            )
        ).scalars()
    )
    return {
        str(row.id): retriever.quality_result_from_stats(
            None if (run := retriever.quality_run(db, row)) is None else run.stats
        )
        for row in rows
    }


def _outcomes_by_need(retrieval: Any) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for outcome in getattr(retrieval, "needs", ()) or ():
        key = str(getattr(outcome, "need_key", "") or "")
        if key:
            out.setdefault(key, []).append(outcome)
    return out


def _case_doc_types(db: Any, *, tenant_id: uuid.UUID, documents: Iterable[Any]) -> set[str]:
    """本案文档类型（**既有数据驱动口径** ``normalize_doc_type``；零别名表）。"""

    out: set[str] = set()
    for document in documents or ():
        raw = str(getattr(document, "doc_type", "") or "").strip()
        if not raw:
            continue
        folded = str(normalize_doc_type(db, raw, tenant_id=tenant_id) or "").strip()
        out.add(folded or raw)
    return out


def _known_doc_types(
    db: Any, *, tenant_id: uuid.UUID, case_doc_types: Iterable[Any]
) -> set[str]:
    """本体注册表里**已解析**的文档类型名（数据驱动；读不到 ⇒ 只用本案类型）。"""

    out = {str(item) for item in (case_doc_types or ()) if str(item).strip()}
    try:
        view = ontology_resolver.registry_view(db, tenant_id=tenant_id)
    except Exception:  # pragma: no cover - 本体读不到 ⇒ material_gap 更保守（None）
        logger.warning("本体注册表读取失败（缺材料判定更保守）", exc_info=True)
        return out
    targets = getattr(view, "targets", None)
    rows = targets.get("doc_type") if isinstance(targets, Mapping) else None
    for row in rows or ():
        canonical = str(getattr(row, "canonical", "") or "").strip()
        if canonical:
            folded = str(normalize_doc_type(db, canonical, tenant_id=tenant_id) or "").strip()
            out.add(folded or canonical)
        for alias in getattr(row, "aliases", ()) or ():
            text = str(alias or "").strip()
            if text:
                folded = str(normalize_doc_type(db, text, tenant_id=tenant_id) or "").strip()
                out.add(folded or text)
    return out


# ============================================================================
# 分类（纯函数组合；零写）
# ============================================================================


@dataclass(frozen=True)
class _PlannedWrite:
    """一条 need × 文档的 canonical 写计划（**先记后写**，保存点内执行）。"""

    need_key: str
    document_id: uuid.UUID | None
    field_key: str
    status: str
    need_id: uuid.UUID | None = None
    item: Any = None
    conflict: Mapping[str, Any] | None = None


def _conflict_payload(
    quality: Any, *, field_key: str
) -> Mapping[str, Any] | None:
    """该槽位的门冲突 → ``upsert_conflicting_canonical_fact`` 的入参（按页序拼接原文）。"""

    if quality is None:
        return None
    for conflict in quality.conflicts:
        if conflict.field_key != field_key:
            continue
        values = [str(item) for item in (conflict.values or ()) if str(item).strip()]
        pages = [int(item) for item in (conflict.pages or ()) if item is not None]
        return {
            "raw_text": " / ".join(values) or None,
            "page_no": pages[-1] if pages else None,
            "sheet_name": conflict.sheet_name,
            "currency": None,
            "supporting_candidate_ids": list(conflict.candidates or ()),
            "source_span_ids": (),
        }
    return None


def _resolution_for(
    *,
    need: Any,
    outcomes: Sequence[Any],
    quality_by_revision: Mapping[str, Any],
    asts: Mapping[str, Mapping[str, Any]],
    case_doc_types: Iterable[Any],
    known_doc_types: Iterable[Any],
    normalize: Any,
) -> tuple[NeedResolution, tuple[_PlannedWrite, ...]]:
    """一条 need → ``(终态裁定, canonical 写计划)``（**纯计算**；写由调用方在保存点内做）。"""

    view = retriever.view_of(need)
    rule_keys = tuple(str(item) for item in (getattr(need, "ref_rule_ids", None) or ()))
    gap = material_gap(
        [asts[key] for key in rule_keys if key in asts],
        case_doc_types,
        known_doc_types=known_doc_types,
        normalize=normalize,
    )
    statuses: list[str] = []
    reasons: list[str] = []
    escalations: list[str] = []
    writes: list[_PlannedWrite] = []
    canonical_statuses: list[str] = []
    documents: list[str] = []
    present = False
    absent_all = bool(outcomes)
    absent_ok_all = bool(outcomes)
    gate_ran_any = False
    quality_decision: Optional[str] = None
    blocking: list[str] = []
    for outcome in outcomes:
        document_id = getattr(outcome, "document_id", None)
        if document_id is not None:
            documents.append(str(document_id))
        statuses.append(str(getattr(outcome, "status", "") or ""))
        reasons.append(str(getattr(outcome, "reason", "") or ""))
        escalations.extend(str(item) for item in (getattr(outcome, "escalations", ()) or ()))
        accepted = tuple(getattr(outcome, "accepted", ()) or ())
        legacy_hits = int(getattr(outcome, "legacy_field_hits", 0) or 0)
        quality = quality_by_revision.get(str(getattr(outcome, "revision_id", "")))
        gate_ran = bool(quality is not None and quality.gate_ran)
        gate_ran_any = gate_ran_any or gate_ran
        codes = retriever.gate_blocking_for(
            quality, field_key=view.primary_field, page_no=None
        )
        blocking.extend(codes)
        if quality is not None and quality_decision is None:
            quality_decision = str(quality.decision)
        absent_ok = absent_writable(
            status=getattr(outcome, "status", ""),
            reason=getattr(outcome, "reason", ""),
            mode=getattr(outcome, "mode", ""),
            dry_run=bool(getattr(outcome, "dry_run", False)),
            proof=getattr(outcome, "proof", None),
            accepted=accepted,
            escalations=tuple(getattr(outcome, "escalations", ()) or ()),
            legacy_field_hits=legacy_hits,
            query_source=view.query_source,
            terms=view.terms,
            gate_ran=gate_ran,
            blocking_codes=codes,
        )
        if accepted:
            present = True
            absent_all = False
        if str(getattr(outcome, "status", "")) != retriever.STATUS_ABSENT:
            absent_all = False
        if not absent_ok:
            absent_ok_all = False
        ruling = canonical_ruling(
            has_present=bool(accepted),
            escalations=tuple(getattr(outcome, "escalations", ()) or ()),
            statuses=[str(getattr(outcome, "status", ""))],
            absent_ok=absent_ok,
        )
        if ruling is None:
            continue
        canonical_statuses.append(ruling)
        item = accepted[0] if accepted else None
        writes.append(
            _PlannedWrite(
                need_key=view.need_key,
                document_id=document_id,
                field_key=str(
                    getattr(item, "field_key", "") or view.primary_field or ""
                ),
                status=ruling,
                need_id=getattr(need, "id", None),
                item=item,
                conflict=(
                    _conflict_payload(quality, field_key=view.primary_field)
                    if ruling == CANONICAL_CONFLICTING
                    else None
                ),
            )
        )
    current_status = str(getattr(need, "status", "") or "")
    terminal = current_status in planner.TERMINAL_NEED_STATUSES
    facts = NeedFacts(
        escalations=tuple(dict.fromkeys(escalations)),
        statuses=tuple(statuses),
        reasons=tuple(reasons),
        has_outcome=bool(outcomes),
        has_present=present,
        in_scope_absent_all=absent_all,
        absent_ok=absent_ok_all,
        material_missing=gap,
        query_source=view.query_source,
        terms=view.terms,
        legacy_field_hits=max(
            [int(getattr(outcome, "legacy_field_hits", 0) or 0) for outcome in outcomes]
            or [0]
        ),
        gate_ran=gate_ran_any,
        terminated=current_status if terminal else "",
    )
    state, reason_code = classify_need_state(facts)
    resolution = NeedResolution(
        need_key=view.need_key,
        state=state,
        reason_code=reason_code,
        need_status=need_status_for(state, has_present=present),
        attempts=len(outcomes),
        need_id=getattr(need, "id", None),
        plan_id=getattr(need, "plan_id", None),
        terminal=terminal,
        field_key=view.primary_field,
        statuses=tuple(statuses),
        reasons=tuple(reasons),
        escalations=facts.escalations,
        documents=tuple(documents),
        canonical_statuses=tuple(canonical_statuses),
        has_present=present,
        material_missing=gap,
        query_source=view.query_source,
        terms=view.terms,
        legacy_field_hits=facts.legacy_field_hits,
        gate_ran=gate_ran_any,
        quality_decision=quality_decision,
        blocking_codes=tuple(dict.fromkeys(blocking)),
    )
    return resolution, tuple(writes)


# ============================================================================
# 写路径（**唯一写点**：保存点内先 flush canonical 再写 need 终态）
# ============================================================================


def _selected_candidate_id(db: Any, *, tenant_id: uuid.UUID, write: _PlannedWrite) -> Any:
    """找到该证据项对应的候选行（present 的 ``selected_candidate_id`` 必须指向真候选）。"""

    from ..models import FactCandidate  # noqa: PLC0415

    if write.document_id is None or write.item is None:
        return None
    item = write.item
    stmt = select(FactCandidate.id).where(
        FactCandidate.tenant_id == tenant_id,
        FactCandidate.document_id == write.document_id,
        FactCandidate.field_key == write.field_key,
        FactCandidate.status == "present",
    )
    raw_text = getattr(item, "raw_text", None)
    if raw_text is not None:
        stmt = stmt.where(FactCandidate.raw_text == raw_text)
    if getattr(item, "page_no", None) is not None:
        stmt = stmt.where(FactCandidate.page_no == int(item.page_no))
    rows = list(db.execute(stmt.order_by(FactCandidate.created_at.desc())).scalars())
    return rows[0] if rows else None


def _write_canonical(
    db: Any, *, tenant_id: uuid.UUID, plan_id: Any, document: Any, write: _PlannedWrite
) -> bool:
    """落一条 canonical 裁决（**必经** ``ingest.upsert_canonical_fact``）；``False`` = 没写。

    ``present`` 但**解不出被选中的候选行**时**不写**：一条"说 present 却不可引用"的裁决
    （``selected_candidate_id`` 为空）会让同槽候选全被 ``not_selected_by_canonical`` 拒收，
    比"没有裁决"更坏（红线 1/5）。此时只 warning + 记账。
    """

    item = write.item
    if write.status == CANONICAL_PRESENT and item is not None:
        candidate_id = _selected_candidate_id(db, tenant_id=tenant_id, write=write)
        if candidate_id is None:
            logger.warning(
                "present 裁决解不出候选行（不写 canonical）: field=%s page=%s",
                write.field_key,
                getattr(item, "page_no", None),
            )
            return False
        ingest.upsert_canonical_fact(
            db,
            document,
            field_key=write.field_key,
            status=CANONICAL_PRESENT,
            plan_id=plan_id,
            need_id=write.need_id,
            normalized_fields={write.field_key: getattr(item, "normalized_value", None)},
            raw_text=getattr(item, "raw_text", None),
            page_no=getattr(item, "page_no", None),
            currency=getattr(item, "currency", None),
            unit=getattr(item, "unit", None),
            fact_type=getattr(item, "fact_type", None),
            normalization=dict(getattr(item, "normalization", None) or {}),
            source_span_ids=tuple(getattr(item, "source_span_ids", ()) or ()),
            selected_candidate_id=candidate_id,
            decided_by="system",
        )
        return True
    if write.status == CANONICAL_CONFLICTING:
        payload = dict(write.conflict or {})
        ingest.upsert_canonical_fact(
            db,
            document,
            field_key=write.field_key,
            status=CANONICAL_CONFLICTING,
            plan_id=plan_id,
            need_id=write.need_id,
            raw_text=payload.get("raw_text"),
            page_no=payload.get("page_no"),
            sheet_name=payload.get("sheet_name"),
            currency=payload.get("currency"),
            supporting_candidate_ids=tuple(payload.get("supporting_candidate_ids") or ()),
            source_span_ids=tuple(payload.get("source_span_ids") or ()),
            decided_by="system",
        )
        return True
    ingest.upsert_canonical_fact(
        db,
        document,
        field_key=write.field_key,
        status=write.status,
        plan_id=plan_id,
        need_id=write.need_id,
        decided_by="system",
    )
    return True


def _write_resolutions(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    plan_id: Any,
    resolutions: Sequence[NeedResolution],
    writes: Sequence[_PlannedWrite],
    need_rows: Mapping[str, Any],
    documents_by_id: Mapping[str, Any],
) -> dict[str, Any]:
    """**保存点内**同一事务完成"canonical 取代 + need 终态"：先 flush canonical 再写 need。"""

    stats = {
        "canonical": 0,
        "needs": 0,
        "skipped": 0,
        "failed": 0,
        # present 解不出候选 ⇒ 不写该 canonical（**绝不留下"说 present 却不可引用"的裁决**）
        "no_candidate": [],
    }
    # 终态 need **整条跳过**（终态不可逆：重放既不叠加 attempt_count，也不churn 取代链）
    terminal_keys = {
        resolution.need_key for resolution in resolutions if resolution.terminal
    }
    try:
        with db.begin_nested():
            for write in writes:
                if write.need_key in terminal_keys:
                    stats["skipped"] = int(stats["skipped"]) + 1
                    continue
                document = documents_by_id.get(str(write.document_id))
                if document is None:
                    stats["skipped"] = int(stats["skipped"]) + 1
                    continue
                if _write_canonical(
                    db, tenant_id=tenant_id, plan_id=plan_id, document=document, write=write
                ):
                    stats["canonical"] = int(stats["canonical"]) + 1
                else:
                    stats["skipped"] = int(stats["skipped"]) + 1
                    stats["no_candidate"] = [*stats["no_candidate"], write.need_key]
            for resolution in resolutions:
                if not resolution.writable:
                    continue
                row = need_rows.get(resolution.need_key)
                if row is None:
                    continue
                row.status = resolution.need_status
                row.attempt_count = int(resolution.attempts)
                stats["needs"] = int(stats["needs"]) + 1
            db.flush()
    except Exception:  # noqa: BLE001 - 缺口闭环是加性能力：失败只降级（canonical 与 need 双回滚）
        stats["failed"] = 1
        logger.warning("证据缺口落库失败（canonical 与 need 双回滚，判定面照常 gate）", exc_info=True)
    return stats


def _record_gap_rollup(db: Any, plan: Any, report: GapReport) -> None:
    """把缺口账并入 ``plan.stats["gap"]``（零迁移、零新表；失败只降级）。"""

    if plan is None:
        return
    try:
        stats = dict(plan.stats or {})
        stats["gap"] = report.as_stats()
        plan.stats = stats
        db.flush()
    except Exception:  # pragma: no cover - 记账失败不影响结论
        logger.warning("缺口账记入 plan.stats 失败（不影响判定）", exc_info=True)


# ============================================================================
# 入口
# ============================================================================


def resolve_gaps(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    task: Any,
    plan_result: Any = None,
    retrieval: Any = None,
    documents: Sequence[Any] = (),
    mode: str | None = None,
    asts: Mapping[str, Mapping[str, Any]] | None = None,
) -> Optional[GapReport]:
    """唯一入口：``off`` ⇒ ``None``；``shadow`` ⇒ 只算（零写）；``live`` ⇒ 写 + 供 gate。

    写路径：canonical（先 flush）与 need 终态在**同一保存点**内完成；失败只降级。
    """

    resolved = (
        resolve_mode(getattr(task, "feature_flags_snapshot", None)) if mode is None else str(mode)
    )
    if is_off_mode(resolved) or not (is_shadow_mode(resolved) or is_live_mode(resolved)):
        return None
    plan = _load_plan(db, tenant_id=tenant_id, plan_result=plan_result, task=task)
    plan_id = None if plan is None else getattr(plan, "id", None)
    needs = _load_needs(db, tenant_id=tenant_id, plan_id=plan_id)
    need_rows = {str(getattr(row, "need_key", "")): row for row in needs}
    if asts is None:
        asts = version_asts(
            db,
            tenant_id=tenant_id,
            version_id=None if plan is None else getattr(plan, "rule_set_version_id", None),
        )
    case_types = _case_doc_types(db, tenant_id=tenant_id, documents=documents)
    known_types = _known_doc_types(db, tenant_id=tenant_id, case_doc_types=case_types)

    def _normalize(name: Any) -> str:
        text = str(name or "").strip()
        return str(normalize_doc_type(db, text, tenant_id=tenant_id) or "").strip() or text

    quality_by_revision = _quality_by_revision(db, tenant_id=tenant_id, retrieval=retrieval)
    outcomes_by_need = _outcomes_by_need(retrieval)
    resolutions: list[NeedResolution] = []
    writes: list[_PlannedWrite] = []
    for need in needs:
        key = str(getattr(need, "need_key", "") or "")
        resolution, planned = _resolution_for(
            need=need,
            outcomes=outcomes_by_need.get(key, ()),
            quality_by_revision=quality_by_revision,
            asts=asts,
            case_doc_types=case_types,
            known_doc_types=known_types,
            normalize=_normalize,
        )
        resolutions.append(resolution)
        writes.extend(planned)
    report = GapReport(
        mode=resolved,
        plan_id=plan_id,
        resolutions=tuple(resolutions),
        need_keys_by_rule=need_keys_by_rule(needs),
        shadow=is_shadow_mode(resolved),
    )
    if report.shadow:
        # 影子档：**零写**（只把三态并进 plan.stats；不进 judge/人工队列）
        _record_gap_rollup(db, plan, report)
        return report
    documents_by_id = {
        str(getattr(document, "id", "")): document for document in documents or ()
    }
    report.writes = _write_resolutions(
        db,
        tenant_id=tenant_id,
        plan_id=plan_id,
        resolutions=report.resolutions,
        writes=tuple(writes),
        need_rows=need_rows,
        documents_by_id=documents_by_id,
    )
    _record_gap_rollup(db, plan, report)
    return report


__all__ = [
    "ABSENT_CONDITIONS",
    "CANONICAL_ABSENT",
    "CANONICAL_CONFLICTING",
    "CANONICAL_NOT_FOUND",
    "CANONICAL_PRESENT",
    "CANONICAL_RULINGS",
    "ESCALATION_TO_GAP_CODE",
    "GAP_AWAITING",
    "GAP_ESCALATED",
    "GAP_READY",
    "GAP_REASON_CODES",
    "GAP_STATES",
    "GapReport",
    "MAX_GAP_ATTEMPTS",
    "MODE_KEY",
    "MODE_LIVE",
    "MODE_OFF",
    "MODE_SHADOW",
    "NEED_ESCALATED",
    "NEED_SATISFIED",
    "NEED_UNSATISFIED",
    "NOT_FOUND_TO_GAP_CODE",
    "NeedFacts",
    "NeedResolution",
    "REASON_EXHAUSTIVE_ABSENCE",
    "REASON_PRESENT",
    "READY_REASON_CODES",
    "RESOLUTION_REASON_CODES",
    "RESOLVER_VERSION",
    "absent_blockers",
    "absent_writable",
    "canonical_ruling",
    "classify_need_state",
    "combine_states",
    "declared_doc_types",
    "gap_code_for_escalation",
    "gap_code_for_not_found",
    "is_live_mode",
    "is_off_mode",
    "is_shadow_mode",
    "material_gap",
    "need_keys_by_rule",
    "need_status_for",
    "resolve_gaps",
    "resolve_mode",
    "version_asts",
]
