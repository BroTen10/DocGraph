# -*- coding: utf-8 -*-
"""Task E7.3 / C1：修正知识的**六门评测判据**（只读；先评测，再生效）。

**一句话**：E7.2 把人工修正泛化成 ``correction_knowledge`` 候选行；本模块回答"这条知识
到底能不能生效"，并把结论写成**定键投影**的 ``evaluation``（写库由
:mod:`app.services.knowledge_promotion` 负责 —— 本模块**零写入**，包括零指标写入）。

六门判据（任务书 E7.3 的"晋升门"逐条机械落地，红色=不许晋升）：

① ``related_samples`` 相关历史样本变好 —— 样本 = 该知识经 ``correction_knowledge_events``
   归属的**不可变** ``correction_events``（**不是** ``llm_corrections.hit_count``）。
   1b 成员方向一致（不存在互为反向的 ``(before, after)`` 成员，否则
   ``member_direction_conflict``）；1c 逐成员用 :func:`~app.models.semantic_fingerprint`
   **重算须等于列**（否则 ``fingerprint_version_drift``）；1d LLM ``verdict`` 闭集四值，
   ``improved`` 必须附**非空且不越界**的 ``improved_basis``（越界整条拒收，与 E7.2 越簇拒收同口径）。
   绿 = 1b ∧ 1c ∧ ``verdict == "improved"``；
② ``key_samples`` 既有关键样本不退化 —— **K1 黄金集是验收期门**（跑既有
   ``tests/test_golden_manifest.py``，本模块**绝不在运行时重复实现**语义评测）；
   运行时的机械判据 = **K2**：既有 ``active/monitored/effective`` 知识行的**内容哈希**
   在晋升前后逐字不变，且不存在"同一 ``cluster_key`` + 同一 ``object`` 但 ``before/after``
   **互为反向**"的生效行（否则 ``knowledge_semantic_regression``）；
③ ``alias_binding`` 无 alias/binding 冲突 —— **一律跑同一套检查，禁 ``kind → 检查`` 分派**
   （红线 1）：只读别名索引 ``(kind, 归一叫法) → canonical`` + 把本行的"叫法→概念"主张
   当作**新增条目**送进**唯一别名写路径的纯函数闸门**
   :func:`~app.services.ontology_resolver.audit_alias_mutation` **试算**（零写入），
   再叠加绑定侧只读复用 :func:`~app.services.field_binding_service.conflict_groups` /
   :func:`~app.services.field_binding_service.registry_claims`；任一冲突 ⇒
   ``alias_binding_conflict``。**误报方向安全**（只导致不晋升），人工解决走既有 E6.3 ③
   收件箱 ``provide_term``（**不新增人工入口**）；
④ ``applicability`` 适用范围明确 —— **纯机械判据、无任何按值分支**：
   ``applicability IS NOT NULL`` ∧ ``semantic_fingerprint IS NOT NULL`` ∧ LLM 非空
   ``scope_basis``（且全部在本知识成员内）∧ ``doc_type`` 与成员一致。
   **明确排除**"非 ``tenant``"（需要值排序＝人手映射表）与"必须有 ``exceptions``"
   （会制造假例外）；语义充分性交 LLM，宽范围风险由 ⑤ + shadow + 回滚共同承担；
⑤ ``risk`` 高风险知识需人工批准 —— **纯数据谓词 OR（领域中立、无枚举映射）**：
   ``recurrence_count < 2`` ∨ ``exceptions`` 非空 ∨ LLM ``risk.level == "high"`` ∨
   **跨桶泛化**（成员 ``distinct cluster_key > 1``）∨ **评测不稳定**
   （``previous_verdict`` 存在且 ≠ 本次）。命中 ⇒ 停在 ``validated``（零迁移落点），
   ``evaluation.requires_human_approval = true``；
⑥ ``rollback`` 发布版本可回滚 —— 三级锚：第一级 = 目标状态的**状态机回退路径存在**
   （从 :data:`~app.models.CORRECTION_KNOWLEDGE_STATUS_FLOW` 推导，不写第二份表）；
   第二级 = ``rule_set_id`` 非空 ⇒ **必须存在 published 版本**（否则
   ``rollback_version_missing``，硬红）；第三级 = ``rule_set_id IS NULL`` ⇒ 只走第一级并
   **如实登记"无版本锚"**（``anchor_mode="status_only"``，**不是**把门降成纸老虎）。

**无数据 ⇒ 如实降级（Q2b 硬要求）**：无成员 / 无 LLM / LLM 输出非法 ⇒
``verdict="insufficient_evidence"``、``recommended_status=None``、
``requires_human_approval=False``：**保持 ``candidate``、不写 ``promoted_*``、不进 ⑧**，
只写 ``evaluation`` 与指标。**绝不把"没数据"写成"评测通过"**；真实数据到来后同一函数自动生效。

**红色 = 不许晋升（两个落点方向都受这条约束）**：落点由 :func:`gates_all_ok`
（①–④ ∧ ⑥，与 :attr:`KnowledgeEvaluation.gates_ok` **同一实现**）统一裁决：

- 晋升（``candidate → validated|active``）与**复评的升级方向**（``monitored → effective``）
  都必须全绿；
- **降级方向**（``monitored/active/effective → ineffective``）**有意不设门**：
  判无效是止损，"越红越该降"，给降级加门会让已经坏了的知识永远留在生效面上；
- 第六门锚在**落点状态**上（不是当前状态）：复评升级按 ``effective`` 判、降级按
  ``ineffective`` 判、只评测不落点按当前状态判。

**零写入（机械可测）**：本模块只读 ``correction_events`` / ``correction_knowledge`` /
``correction_knowledge_events`` / ``document_types`` / ``field_bindings`` /
``rule_set_versions``，**绝不** import 任何生效写入口（``apply_alias_mutation`` 只用于试算，
它**本身是纯函数**，且本模块的 AST 守卫把它从"调用即写"的名单里单独标注：
调用它时**不传 db**——纯函数签名里也没有 db）。AST 守卫见
``tests/test_knowledge_promotion.py``（含植入探针反证）。

**raw LLM 载荷绝不整体入库（R6）**：``evaluation`` 是**定键投影**（固定键集合，见
:func:`project_evaluation_payload`），模型的 CoT / 额外键在结构上进不来
（``extra="forbid"`` + 投影 + :mod:`app.models.correction_knowledge_guards` 的黑名单三保险）。

**零新开关**：只读 ``learning.knowledge_promotion_v2_mode``（``MODE_KEYS`` 恒 10）；
两个新提示词键 ``learning.knowledge_evaluation.{system,user}`` 进
``PROMPT_TEMPLATES`` / ``PROMPT_META``，**不并入** ``COMPILER_PROMPT_KEYS``（恒 12）。
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (
    CORRECTION_KNOWLEDGE_STATUSES,
    CORRECTION_KNOWLEDGE_STATUS_FLOW,
    CorrectionEvent,
    CorrectionKnowledge,
    CorrectionKnowledgeEvent,
    can_transition_knowledge,
    normalize_fingerprint_text,
    semantic_fingerprint,
)
from ..models import DocumentType
from ..prompt_templates import get_prompt_default
from ..rule_ir import canonical_json
from .field_binding_service import conflict_groups, registry_claims
from .knowledge_candidate_service import (
    MERGE_BLOCKING_STATUSES,
    render_template,
    single_line_violation,
)
from .ontology_resolver import audit_alias_mutation, fold_name
from .rule_compiler_stages import LLM_ERROR_CODES

logger = logging.getLogger(__name__)

# ============================================================================
# 常量（提示词 / LLM 参数 / 版本 / 判据闭集 / 原因码）
# ============================================================================

#: 两个提示词键（租户可覆盖，默认值在 ``app.prompt_templates``）。
KNOWLEDGE_EVALUATION_PROMPT_KEYS: Final[tuple[str, str]] = (
    "learning.knowledge_evaluation.system",
    "learning.knowledge_evaluation.user",
)
EVALUATION_SYSTEM_KEY: Final[str] = KNOWLEDGE_EVALUATION_PROMPT_KEYS[0]
EVALUATION_USER_KEY: Final[str] = KNOWLEDGE_EVALUATION_PROMPT_KEYS[1]

#: LLM 调用参数（与 E2.3/E5.1/E7.2 同口径：确定性、关思维链）。
EVALUATION_LLM_CALL_PARAMS: Final[dict[str, Any]] = {
    "temperature": 0.0,
    "max_tokens": 4096,
    "disable_thinking": True,
}

#: 重试次数（"带错误码重试 1 次"）。
EVALUATION_RETRY_LIMIT: Final[int] = 1

#: LLM 失败原因码（**与 E2.3 同源**：直接取 ``rule_compiler_stages.LLM_ERROR_CODES``）。
EVALUATION_LLM_ERROR_CODES: Final[tuple[str, ...]] = LLM_ERROR_CODES

#: 评测载荷的版本钉（键集或判据公式一变 ⇒ 必须换版本，便于对账）。
EVALUATION_VERSION: Final[str] = "ke1"

#: 截断类 JSON 错误的特征（``llm_client`` 只给 ``invalid_response``）。
_TRUNCATION_HINTS: Final[tuple[str, ...]] = (
    "unterminated",
    "expecting ',' delimiter",
    "expecting value",
    "unexpected end",
    "truncated",
)

#: LLM ``verdict`` 闭集（R6：**不进 DB CHECK**，只在 Python 侧钉住 ⇒ 零迁移）。
VERDICT_IMPROVED: Final[str] = "improved"
VERDICT_UNCHANGED: Final[str] = "unchanged"
VERDICT_WORSENED: Final[str] = "worsened"
VERDICT_INSUFFICIENT: Final[str] = "insufficient_evidence"
EVALUATION_VERDICTS: Final[tuple[str, ...]] = (
    VERDICT_IMPROVED,
    VERDICT_UNCHANGED,
    VERDICT_WORSENED,
    VERDICT_INSUFFICIENT,
)

#: LLM ``risk.level`` 闭集（**纯标签**，不触发任何动作；只有 ``high`` 进 ⑤ 的谓词 OR）。
RISK_LEVEL_HIGH: Final[str] = "high"
RISK_LEVELS: Final[tuple[str, ...]] = ("low", "medium", "high")

#: ⑤ 的第一条谓词阈值：复发不足 2 次 ⇒ 数据不足 ⇒ 高风险（**结构常量，不是 KNOB**）。
LOW_RECURRENCE_THRESHOLD: Final[int] = 2

#: ④ 的 ``scope_basis`` 上限（超出即整条拒收，绝不截断）。
MAX_SCOPE_BASIS: Final[int] = 8

#: 渲染预算（**只影响展示**：装不下就整条降级为 insufficient，而不是悄悄截断样本）。
MAX_RENDER_CHARS: Final[int] = 48_000
#: 一次评测最多渲染多少条成员（与 ``correction_clusterer.MAX_CLUSTER_MEMBERS`` 同口径）。
MAX_MEMBERS_PER_EVALUATION: Final[int] = 24
MAX_CONTEXT_CHARS: Final[int] = 300
MAX_RATIONALE_CHARS: Final[int] = 300
MAX_VALUE_CHARS: Final[int] = 600

#: 评测用途（决定"结论往哪里落"）：晋升候选 / 已生效行的复评。
PURPOSE_PROMOTION: Final[str] = "promotion"
PURPOSE_REEVALUATION: Final[str] = "reevaluation"
EVALUATION_PURPOSES: Final[tuple[str, ...]] = (PURPOSE_PROMOTION, PURPOSE_REEVALUATION)

#: 评测结论的四种形态（进 ``evaluation.purpose`` 之外的 ``mode`` 字段；**纯记账**）。
MODE_REEVALUATION: Final[str] = "reevaluation"
MODE_DUPLICATE: Final[str] = "duplicate"
MODE_INSUFFICIENT: Final[str] = "insufficient"

#: 六门判据的 id（**恒为同一套检查**；不随知识类型变化 ⇒ 红线 1）。
GATE_RELATED_SAMPLES: Final[str] = "related_samples"
GATE_KEY_SAMPLES: Final[str] = "key_samples"
GATE_ALIAS_BINDING: Final[str] = "alias_binding"
GATE_APPLICABILITY: Final[str] = "applicability"
GATE_RISK: Final[str] = "risk"
GATE_ROLLBACK: Final[str] = "rollback"
GATE_IDS: Final[tuple[str, ...]] = (
    GATE_RELATED_SAMPLES,
    GATE_KEY_SAMPLES,
    GATE_ALIAS_BINDING,
    GATE_APPLICABILITY,
    GATE_RISK,
    GATE_ROLLBACK,
)

#: 原因码（全部进 run summary + 指标层；**无静默失败**）。
REASON_MEMBER_DIRECTION_CONFLICT: Final[str] = "member_direction_conflict"
REASON_FINGERPRINT_VERSION_DRIFT: Final[str] = "fingerprint_version_drift"
REASON_SAMPLES_NOT_IMPROVED: Final[str] = "samples_not_improved"
REASON_KNOWLEDGE_SEMANTIC_REGRESSION: Final[str] = "knowledge_semantic_regression"
REASON_ALIAS_BINDING_CONFLICT: Final[str] = "alias_binding_conflict"
REASON_APPLICABILITY_UNCLEAR: Final[str] = "applicability_unclear"
REASON_HIGH_RISK_REQUIRES_HUMAN_APPROVAL: Final[str] = "high_risk_requires_human_approval"
REASON_ROLLBACK_VERSION_MISSING: Final[str] = "rollback_version_missing"
REASON_INSUFFICIENT_EVIDENCE: Final[str] = "insufficient_evidence"
REASON_PROMPT_TOO_LARGE: Final[str] = "prompt_too_large"
REASON_LLM_UNAVAILABLE: Final[str] = "llm_unavailable"
REASON_LLM_OUTPUT_INVALID: Final[str] = "llm_output_invalid"
REASON_LLM_OUTPUT_TRUNCATED: Final[str] = "llm_output_truncated"
REASON_LLM_OUTPUT_EMPTY: Final[str] = "llm_output_empty"

#: 本模块可能产出的**全部**原因码（测试与指标层按它对齐）。
EVALUATION_REASON_CODES: Final[tuple[str, ...]] = (
    *EVALUATION_LLM_ERROR_CODES,
    REASON_MEMBER_DIRECTION_CONFLICT,
    REASON_FINGERPRINT_VERSION_DRIFT,
    REASON_SAMPLES_NOT_IMPROVED,
    REASON_KNOWLEDGE_SEMANTIC_REGRESSION,
    REASON_ALIAS_BINDING_CONFLICT,
    REASON_APPLICABILITY_UNCLEAR,
    REASON_HIGH_RISK_REQUIRES_HUMAN_APPROVAL,
    REASON_ROLLBACK_VERSION_MISSING,
    REASON_INSUFFICIENT_EVIDENCE,
    REASON_PROMPT_TOO_LARGE,
)

#: ③ 试算用的**来源标签**（必须是 ``ONTOLOGY_ORIGINS`` 的成员；见 ``audit_alias_mutation``）。
#: 试算是"这条知识若作为**新增别名条目**进入唯一写路径，闸门会不会拒"——不传 db、零写入。
TRIAL_ALIAS_ORIGIN: Final[str] = "resolver_auto"
TRIAL_RESOLVER_TYPE: Final[str] = "knowledge_evaluation_trial"

#: ② 的 K2 内容哈希覆盖的列（**内容**，不含 ``status``/``evaluation``/``promoted_*``/时间戳
#: ⇒ 同一次运行里晋升 A 不会让 B 的"既有关键样本哈希"发生变化）。
KNOWLEDGE_CONTENT_FIELDS: Final[tuple[str, ...]] = (
    "knowledge_fingerprint",
    "semantic_fingerprint",
    "cluster_key",
    "knowledge_kind",
    "applicability",
    "doc_type",
    "object",
    "before",
    "after",
    "statement",
    "exceptions",
)

#: **可复评**的状态（从状态机**推导**，不写第二份清单）：能转到 ``ineffective`` 的那些。
REEVALUABLE_STATUSES: Final[tuple[str, ...]] = tuple(
    status
    for status in CORRECTION_KNOWLEDGE_STATUSES
    if "ineffective" in CORRECTION_KNOWLEDGE_STATUS_FLOW.get(status, frozenset())
)

#: ``evaluation`` 的**定键集合**（raw LLM 载荷绝不整体入库；顺序即投影顺序）。
EVALUATION_PAYLOAD_KEYS: Final[tuple[str, ...]] = (
    "v",
    "purpose",
    "mode",
    "verdict",
    "gates",
    "reason_codes",
    "requires_human_approval",
    "risk",
    "improved_basis",
    "scope_basis",
    "rationale",
    "member_count",
    "member_ids",
    "previous_verdict",
    "duplicate_of",
    "recommended_status",
    "rollback",
    "effective_digest",
    "effective_rows",
    "llm_calls",
    "model",
    "prompt_snapshot",
    "evaluated_at",
)


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clean_line(value: Any) -> str:
    return " ".join(str(value if value is not None else "").split())


def _clamp(value: Any, limit: int) -> str:
    text = str(value if value is not None else "")
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


# ============================================================================
# 数据类（全 ``frozen=True``：**不持有 ORM 对象**，防调用方误改事实行）
# ============================================================================


@dataclass(frozen=True)
class EvaluationMember:
    """一条归属到本知识的修正事件（只带判据需要的事实）。"""

    event_id: str
    scope: str
    field: str
    doc_type: str | None
    check_category: str | None
    applicability: str | None
    before: str
    after: str
    context: str | None
    human_rationale: str | None
    semantic_fingerprint: str
    #: 来自归属行 ``match_evidence``（跨桶泛化判据 ⑤ 的唯一数据源）
    cluster_key: str | None
    occurred_at: datetime | None


def gates_all_ok(gates: Mapping[str, Mapping[str, Any]]) -> bool:
    """**唯一**"全绿"判据：①–④ 与 ⑥ 全 ``ok``（⑤ 的"高风险"不算红，它只要求人工批准）。

    晋升与**复评的升级方向**共用这一条（独立审查发现的缺口：复评曾只查状态机合法性
    ⇒ 任一门红也能 ``monitored → effective``，等于"红色 = 不许晋升"的头号不变量失效）。
    """

    return all(
        bool(gates.get(gate_id, {}).get("ok"))
        for gate_id in (
            GATE_RELATED_SAMPLES,
            GATE_KEY_SAMPLES,
            GATE_ALIAS_BINDING,
            GATE_APPLICABILITY,
            GATE_ROLLBACK,
        )
    )


@dataclass(frozen=True)
class GateResult:
    """一门的结论（``ok=False`` ⇒ 不许自动晋升）。"""

    gate: str
    ok: bool
    reason_codes: tuple[str, ...] = ()
    detail: Mapping[str, Any] = field(default_factory=dict)

    def as_payload(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "reason_codes": list(self.reason_codes),
            "detail": dict(self.detail),
        }


@dataclass(frozen=True)
class KnowledgeEvaluation:
    """一次评测的完整结论（服务层据此落 ``evaluation`` 与状态，本类自身不写库）。"""

    knowledge_id: str
    status: str
    mode: str
    verdict: str
    member_count: int
    requires_human_approval: bool
    #: **唯一**驱动写库的字段：``None`` = 什么都不动（保持现状）。
    recommended_status: str | None
    gates: Mapping[str, Mapping[str, Any]]
    reason_codes: tuple[str, ...]
    llm_calls: int = 0
    payload: Mapping[str, Any] = field(default_factory=dict)

    def gate(self, gate_id: str) -> Mapping[str, Any]:
        return self.gates.get(gate_id, {})

    @property
    def gates_ok(self) -> bool:
        """①–④ 与 ⑥ 是否全绿（**与落点决策共用** :func:`gates_all_ok` 的同一实现）。"""
        return gates_all_ok(self.gates)


# ============================================================================
# LLM 出参契约（``extra="forbid"``：**结构上没有安放思维链的地方**）
# ============================================================================


class KnowledgeEvaluationRisk(BaseModel):
    """风险等级 + 单行依据（``extra="forbid"``）。"""

    model_config = ConfigDict(extra="forbid")

    level: str
    basis: str | None = None


class KnowledgeEvaluationResponse(BaseModel):
    """``learning.knowledge_evaluation`` 的唯一合法响应形状。"""

    model_config = ConfigDict(extra="forbid")

    verdict: str
    improved_basis: list[str] = Field(default_factory=list)
    scope_basis: list[str] = Field(default_factory=list)
    risk: KnowledgeEvaluationRisk
    rationale: str


def validate_evaluation_response(
    members: Sequence[EvaluationMember],
    response: KnowledgeEvaluationResponse,
) -> tuple[str, ...]:
    """逐条机械校验；返回**去重保序**的原因码元组（空元组 = 通过）。

    "整条拒收"与 E7.2 的"越簇拒收"同口径：任何一条不合法都**不采信任何字段**，
    由调用方降级为 ``insufficient_evidence``（**绝不把非法输出当"未改善"**）。
    """

    reasons: list[str] = []
    known_events = {member.event_id for member in members}

    if response.verdict not in EVALUATION_VERDICTS:
        reasons.append(REASON_LLM_OUTPUT_INVALID)
    if response.risk.level not in RISK_LEVELS:
        reasons.append(REASON_LLM_OUTPUT_INVALID)
    if not _clean_line(response.rationale) or single_line_violation(response.rationale):
        reasons.append(REASON_LLM_OUTPUT_INVALID)
    if response.risk.basis is not None and single_line_violation(response.risk.basis):
        reasons.append(REASON_LLM_OUTPUT_INVALID)

    basis = list(response.improved_basis or [])
    if response.verdict == VERDICT_IMPROVED:
        if not basis:
            reasons.append(REASON_LLM_OUTPUT_INVALID)
    elif basis:
        # 非 improved 却给出"变好依据"= 自相矛盾 ⇒ 整条拒收（契约写死在提示词里）
        reasons.append(REASON_LLM_OUTPUT_INVALID)
    for event_id in basis:
        if event_id not in known_events:
            reasons.append(REASON_LLM_OUTPUT_INVALID)

    scope = list(response.scope_basis or [])
    if len(scope) > MAX_SCOPE_BASIS:
        reasons.append(REASON_LLM_OUTPUT_INVALID)
    for event_id in scope:
        if event_id not in known_events:
            reasons.append(REASON_LLM_OUTPUT_INVALID)

    return tuple(dict.fromkeys(reasons))


# ============================================================================
# 只读装载（成员 / 生效知识内容哈希 / 别名索引）
# ============================================================================


def load_knowledge(db: Session, tenant_id: uuid.UUID, knowledge_id: uuid.UUID):
    """按租户读一行知识（不存在 ⇒ ``None``；**只读**）。"""

    return (
        db.execute(
            select(CorrectionKnowledge).where(
                CorrectionKnowledge.tenant_id == tenant_id,
                CorrectionKnowledge.id == knowledge_id,
            )
        )
        .scalars()
        .first()
    )


def load_members(
    db: Session, tenant_id: uuid.UUID, knowledge_id: uuid.UUID
) -> tuple[EvaluationMember, ...]:
    """归属到本知识的修正事件（``(occurred_at, id)`` 升序 ⇒ 最旧优先，确定性）。"""

    stmt = (
        select(CorrectionEvent, CorrectionKnowledgeEvent.match_evidence)
        .select_from(CorrectionKnowledgeEvent)
        .join(CorrectionEvent, CorrectionEvent.id == CorrectionKnowledgeEvent.event_id)
        .where(
            CorrectionKnowledgeEvent.tenant_id == tenant_id,
            CorrectionKnowledgeEvent.knowledge_id == knowledge_id,
            CorrectionEvent.tenant_id == tenant_id,
        )
        .order_by(CorrectionEvent.occurred_at.asc(), CorrectionEvent.id.asc())
    )
    members: list[EvaluationMember] = []
    for event, match_evidence in db.execute(stmt).all():
        evidence = match_evidence if isinstance(match_evidence, Mapping) else {}
        raw_key = evidence.get("cluster_key")
        members.append(
            EvaluationMember(
                event_id=str(event.id),
                scope=str(event.scope),
                field=str(event.field),
                doc_type=event.doc_type,
                check_category=event.check_category,
                applicability=event.applicability,
                before=str(event.before or ""),
                after=str(event.after or ""),
                context=event.context,
                human_rationale=event.human_rationale,
                semantic_fingerprint=str(event.semantic_fingerprint or ""),
                cluster_key=str(raw_key) if raw_key else None,
                occurred_at=event.occurred_at,
            )
        )
    return tuple(members)


def knowledge_content_payload(row: CorrectionKnowledge) -> dict[str, Any]:
    """知识行的**内容**载荷（K2 哈希的输入；不含状态 / 评测 / 晋升痕迹）。"""

    payload: dict[str, Any] = {"id": str(row.id)}
    for name in KNOWLEDGE_CONTENT_FIELDS:
        payload[name] = getattr(row, name, None)
    return payload


def effective_knowledge_digest(
    db: Session, tenant_id: uuid.UUID, *, exclude_id: uuid.UUID | None = None
) -> tuple[str, int]:
    """② K2：既有**生效**知识行（``active/monitored/effective``）的内容哈希与行数。

    状态集合从状态机推导（``ineffective`` 可达的那些），**不写第二份清单**；
    ``exclude_id`` 用于排除"正在被评测的那一行"（它的 ``evaluation`` 会被本任务改写，
    但内容字段不变 —— 排除只是让口径更直白）。
    """

    statuses = tuple(
        status
        for status in CORRECTION_KNOWLEDGE_STATUSES
        if "ineffective" in CORRECTION_KNOWLEDGE_STATUS_FLOW.get(status, frozenset())
    )
    stmt = select(CorrectionKnowledge).where(
        CorrectionKnowledge.tenant_id == tenant_id,
        CorrectionKnowledge.status.in_(statuses),
    )
    if exclude_id is not None:
        stmt = stmt.where(CorrectionKnowledge.id != exclude_id)
    rows = list(db.execute(stmt).scalars().all())
    payloads = [
        canonical_json(knowledge_content_payload(row)) for row in rows
    ]
    payloads.sort()
    digest = hashlib.sha256("\n".join(payloads).encode("utf-8")).hexdigest()
    return digest, len(payloads)


def effective_knowledge_rows(
    db: Session, tenant_id: uuid.UUID, *, exclude_id: uuid.UUID | None = None
) -> list[CorrectionKnowledge]:
    """既有**生效**知识行（② 的"同语义相反结论"判据需要逐行比较）。"""

    statuses = REEVALUABLE_STATUSES
    stmt = select(CorrectionKnowledge).where(
        CorrectionKnowledge.tenant_id == tenant_id,
        CorrectionKnowledge.status.in_(statuses),
    )
    if exclude_id is not None:
        stmt = stmt.where(CorrectionKnowledge.id != exclude_id)
    return list(db.execute(stmt).scalars().all())


def alias_registry_index(db: Session, tenant_id: uuid.UUID) -> dict[tuple[str, str], str]:
    """只读别名索引：``(kind, 归一叫法) → 归一概念``。

    ``kind`` 取注册表**自己的两个列名**（``aliases`` = 文件类型级 / ``field_aliases`` =
    字段级），不是业务枚举；归一用 :func:`~app.services.ontology_resolver.fold_name`
    （与唯一别名写路径**同一实现**，不做第二份 folding）。
    """

    index: dict[tuple[str, str], str] = {}
    rows = (
        db.execute(select(DocumentType).where(DocumentType.tenant_id == tenant_id))
        .scalars()
        .all()
    )
    for row in rows:
        canonical_doc_type = fold_name(row.name)
        for alias in row.aliases or []:
            key = fold_name(alias)
            if key and canonical_doc_type:
                index[("aliases", key)] = canonical_doc_type
        for doc_key, value in dict(row.field_aliases or {}).items():
            key = fold_name(doc_key)
            canonical = value.get("field") if isinstance(value, Mapping) else value
            canonical = fold_name(canonical)
            if key and canonical:
                index[("field_aliases", key)] = canonical
    return index


# ============================================================================
# ① 相关历史样本变好
# ============================================================================


def reversed_direction(
    left_before: Any, left_after: Any, right_before: Any, right_after: Any
) -> bool:
    """两组取值是否**互为反向**（``(a→b)`` 与 ``(b→a)``，且 ``a != b`` 且两侧都非空）。"""

    a = normalize_fingerprint_text(left_before)
    b = normalize_fingerprint_text(left_after)
    c = normalize_fingerprint_text(right_before)
    d = normalize_fingerprint_text(right_after)
    return bool(a) and bool(b) and a != b and a == d and b == c


def evaluate_related_samples(
    members: Sequence[EvaluationMember],
    *,
    verdict: str,
    improved_basis: Sequence[str] = (),
) -> GateResult:
    """①：方向一致（1b）∧ 指纹可重算（1c）∧ ``verdict == improved`` 且依据非空（1d）。"""

    reasons: list[str] = []
    detail: dict[str, Any] = {"members": len(members)}

    # ---- 1b 成员方向一致 ----
    conflicts: list[list[str]] = []
    for index, member in enumerate(members):
        for other in members[index + 1 :]:
            if reversed_direction(
                member.before, member.after, other.before, other.after
            ):
                conflicts.append([member.event_id, other.event_id])
    detail["direction_conflicts"] = conflicts
    if conflicts:
        reasons.append(REASON_MEMBER_DIRECTION_CONFLICT)

    # ---- 1c 逐成员重算语义指纹 ----
    drifted: list[str] = []
    for member in members:
        recomputed = semantic_fingerprint(
            scope=member.scope,
            field=member.field,
            doc_type=member.doc_type,
            check_category=member.check_category,
            applicability=member.applicability,
            before=member.before,
            after=member.after,
        )
        if recomputed != member.semantic_fingerprint:
            drifted.append(member.event_id)
    detail["fingerprint_drift"] = drifted
    if drifted:
        reasons.append(REASON_FINGERPRINT_VERSION_DRIFT)

    # ---- 1d LLM 结论 ----
    basis = [str(item) for item in improved_basis if str(item)]
    detail["verdict"] = verdict
    detail["improved_basis"] = basis
    if verdict != VERDICT_IMPROVED:
        reasons.append(REASON_SAMPLES_NOT_IMPROVED)
    elif not basis:
        # 契约层已拒收这种形状；这里再兜一次（防调用方绕过校验直接构造）
        reasons.append(REASON_SAMPLES_NOT_IMPROVED)

    return GateResult(
        gate=GATE_RELATED_SAMPLES,
        ok=not reasons,
        reason_codes=tuple(dict.fromkeys(reasons)),
        detail=detail,
    )


# ============================================================================
# ② 既有关键样本不退化（K2；K1 黄金集是**验收期**门，不在运行时重复实现）
# ============================================================================


def evaluate_key_samples(
    db: Session,
    tenant_id: uuid.UUID,
    row: CorrectionKnowledge,
) -> GateResult:
    """②：生效知识内容哈希 + "同语义相反结论" 判据（全只读）。"""

    reasons: list[str] = []
    digest, count = effective_knowledge_digest(db, tenant_id, exclude_id=row.id)
    detail: dict[str, Any] = {"effective_digest": digest, "effective_rows": count}

    regressions: list[dict[str, Any]] = []
    row_key = row.cluster_key
    row_object = fold_name(row.object)
    if row_key is not None:
        for other in effective_knowledge_rows(db, tenant_id, exclude_id=row.id):
            if other.cluster_key != row_key:
                continue
            if fold_name(other.object) != row_object:
                continue
            if reversed_direction(row.before, row.after, other.before, other.after):
                regressions.append(
                    {
                        "knowledge_id": str(other.id),
                        "status": other.status,
                        "before": other.before,
                        "after": other.after,
                    }
                )
    detail["semantic_regressions"] = regressions
    if regressions:
        reasons.append(REASON_KNOWLEDGE_SEMANTIC_REGRESSION)

    return GateResult(
        gate=GATE_KEY_SAMPLES,
        ok=not reasons,
        reason_codes=tuple(dict.fromkeys(reasons)),
        detail=detail,
    )


# ============================================================================
# ③ 无 alias / binding 冲突（**同一套检查**，禁 kind 分派）
# ============================================================================


def evaluate_alias_binding(
    db: Session, tenant_id: uuid.UUID, row: CorrectionKnowledge
) -> GateResult:
    """③：别名索引 + 唯一写路径**试算** + 绑定冲突组 / 注册表指向（全只读）。"""

    reasons: list[str] = []
    detail: dict[str, Any] = {}

    index = alias_registry_index(db, tenant_id)
    alias = fold_name(row.object)
    canonical = fold_name(row.after)
    detail["alias"] = alias or None
    detail["canonical"] = canonical or None
    # 没有"叫法→概念"主张 ⇒ 试算不产生任何违规（**键恒存在**，载荷形状稳定）
    detail["trial_violations"] = []

    if alias and canonical and alias != canonical:
        registered = sorted({value for key, value in index.items() if key[1] == alias})
        detail["registered_canonicals"] = registered
        if registered and canonical not in registered:
            # 同一叫法在注册表里已经指向别的概念 ⇒ 硬冲突
            reasons.append(REASON_ALIAS_BINDING_CONFLICT)
        # 试算：**纯函数**、不传 db、零写入（唯一别名写路径的闸门原样复用）
        violations = audit_alias_mutation(
            {},
            {alias: canonical},
            origin=TRIAL_ALIAS_ORIGIN,
            resolution_id=None,
            resolver_type=TRIAL_RESOLVER_TYPE,
            authorized={alias: canonical} if canonical in registered else {},
        )
        detail["trial_violations"] = list(violations)
        if violations:
            reasons.append(REASON_ALIAS_BINDING_CONFLICT)

    groups = conflict_groups(db, tenant_id)
    conflicted_keys = {key for key in groups.keys()}
    detail["binding_conflict_groups"] = len(conflicted_keys)
    if row.doc_type is not None:
        doc_type = str(row.doc_type)
        conflicted = sorted(key for key in conflicted_keys if key[0] == doc_type)
        if conflicted:
            detail["conflicted_doc_keys"] = len(conflicted)
            reasons.append(REASON_ALIAS_BINDING_CONFLICT)
        claims = registry_claims(db, tenant_id, [doc_type])
        mismatches = sorted(
            [
                {"doc_key": str(doc_key), "registered": str(value)}
                for (claim_doc_type, doc_key), value in claims.items()
                if claim_doc_type == doc_type
                and alias
                and fold_name(doc_key) == alias
                and canonical
                and fold_name(value) != canonical
            ],
            key=lambda item: (item["doc_key"], item["registered"]),
        )
        if mismatches:
            detail["registry_mismatches"] = mismatches
            reasons.append(REASON_ALIAS_BINDING_CONFLICT)

    return GateResult(
        gate=GATE_ALIAS_BINDING,
        ok=not reasons,
        reason_codes=tuple(dict.fromkeys(reasons)),
        detail=detail,
    )


# ============================================================================
# ④ 适用范围明确（**纯机械判据，无任何按值分支**）
# ============================================================================


def evaluate_applicability(
    row: CorrectionKnowledge,
    members: Sequence[EvaluationMember],
    *,
    scope_basis: Sequence[str] = (),
) -> GateResult:
    """④：``applicability`` 非空 ∧ 指纹非空 ∧ ``scope_basis`` 非空且不越界 ∧ doc_type 一致。"""

    reasons: list[str] = []
    basis = [str(item) for item in scope_basis if str(item)]
    known = {member.event_id for member in members}
    member_doc_types = sorted(
        {normalize_fingerprint_text(member.doc_type) for member in members if member.doc_type}
    )
    row_doc_type = normalize_fingerprint_text(row.doc_type)
    detail: dict[str, Any] = {
        "applicability": row.applicability,
        "semantic_fingerprint_present": bool(row.semantic_fingerprint),
        "scope_basis": basis,
        "member_doc_types": member_doc_types,
        "doc_type": row.doc_type,
    }

    if not row.applicability:
        reasons.append(REASON_APPLICABILITY_UNCLEAR)
    if not row.semantic_fingerprint:
        reasons.append(REASON_APPLICABILITY_UNCLEAR)
    if not basis or any(event_id not in known for event_id in basis):
        reasons.append(REASON_APPLICABILITY_UNCLEAR)
    if len(member_doc_types) > 1:
        reasons.append(REASON_APPLICABILITY_UNCLEAR)
    elif member_doc_types:
        if row_doc_type != member_doc_types[0]:
            reasons.append(REASON_APPLICABILITY_UNCLEAR)

    return GateResult(
        gate=GATE_APPLICABILITY,
        ok=not reasons,
        reason_codes=tuple(dict.fromkeys(reasons)),
        detail=detail,
    )


# ============================================================================
# ⑤ 高风险知识需人工批准（**纯数据谓词 OR**）
# ============================================================================


def high_risk_predicates(
    row: CorrectionKnowledge,
    members: Sequence[EvaluationMember],
    *,
    verdict: str,
    risk_level: str | None,
    previous_verdict: str | None,
) -> dict[str, bool]:
    """⑤ 的五条谓词（**领域中立**：没有枚举映射、没有按值排序、没有业务词表）。"""

    cluster_keys = {member.cluster_key for member in members if member.cluster_key}
    return {
        # 数据不足（复发不到阈值：样本只有一次就推广，风险由数据本身给出）
        "recurrence_below_threshold": int(row.recurrence_count or 0)
        < LOW_RECURRENCE_THRESHOLD,
        # 知识自带的例外非空（有例外 = 泛化边界已知不稳定）
        "exceptions_present": bool(row.exceptions),
        # LLM 自评高风险
        "llm_risk_high": risk_level == RISK_LEVEL_HIGH,
        # 跨桶泛化（成员来自多个结构桶 = 泛化跨度大）
        "cross_bucket": len(cluster_keys) > 1,
        # 评测不稳定（上次结论与本次不同）
        "verdict_unstable": previous_verdict is not None and previous_verdict != verdict,
    }


def evaluate_risk(
    row: CorrectionKnowledge,
    members: Sequence[EvaluationMember],
    *,
    verdict: str,
    risk_level: str | None,
    previous_verdict: str | None,
) -> GateResult:
    """⑤：任一条谓词命中 ⇒ ``ok=False``（要求人工批准）+ ``high_risk_requires_human_approval``。"""

    predicates = high_risk_predicates(
        row,
        members,
        verdict=verdict,
        risk_level=risk_level,
        previous_verdict=previous_verdict,
    )
    requires = any(predicates.values())
    return GateResult(
        gate=GATE_RISK,
        ok=not requires,
        reason_codes=(REASON_HIGH_RISK_REQUIRES_HUMAN_APPROVAL,) if requires else (),
        detail={"predicates": predicates, "requires_human_approval": requires},
    )


# ============================================================================
# ⑥ 发布版本可回滚（三级锚；第三级**如实登记"无版本锚"**）
# ============================================================================


def _published_version_id(
    db: Session, tenant_id: uuid.UUID, rule_set_id: uuid.UUID
) -> uuid.UUID | None:
    """只读：规则集的 active published 版本（复用既有实现，绝不新建第二套查询语义）。"""

    from .versioned_graph_service import active_published_version

    version = active_published_version(db, tenant_id=tenant_id, rule_set_id=rule_set_id)
    return getattr(version, "id", None)


def evaluate_rollback(
    db: Session,
    tenant_id: uuid.UUID,
    row: CorrectionKnowledge,
    *,
    post_status: str,
) -> GateResult:
    """⑥：状态机回退路径（第一级）+ 版本锚（第二/三级）。"""

    reasons: list[str] = []
    flow = CORRECTION_KNOWLEDGE_STATUS_FLOW.get(post_status, frozenset())
    allowed = tuple(
        sorted(target for target in flow if can_transition_knowledge(post_status, target))
    )
    detail: dict[str, Any] = {
        "post_status": post_status,
        "allowed_targets": list(allowed),
        "rule_set_id": str(row.rule_set_id) if row.rule_set_id else None,
        "version_anchor_present": False,
        "anchor_mode": "status_only",
        "version_anchor_absent": row.rule_set_id is None,
    }
    if not allowed:
        # 终态（retired）没有回退路径 ⇒ 不许作为落点
        reasons.append(REASON_ROLLBACK_VERSION_MISSING)

    if row.rule_set_id is not None:
        version_id = _published_version_id(db, tenant_id, row.rule_set_id)
        if version_id is None:
            # 第二级硬红：声明了规则集锚，却没有可回滚的 published 版本
            detail["anchor_mode"] = "version_missing"
            reasons.append(REASON_ROLLBACK_VERSION_MISSING)
        else:
            detail["version_anchor_present"] = True
            detail["anchor_mode"] = "version+status"
            detail["rule_set_version_id"] = str(version_id)
    else:
        # 第三级：**如实登记"无版本锚"**（不是红，是把事实写进载荷）
        detail["version_anchor_absent"] = True

    return GateResult(
        gate=GATE_ROLLBACK,
        ok=not reasons,
        reason_codes=tuple(dict.fromkeys(reasons)),
        detail=detail,
    )


# ============================================================================
# 提示词（装配 / 渲染 / 快照；正文只在默认模板里，快照只有哈希与长度）
# ============================================================================


def _member_payload(member: EvaluationMember) -> dict[str, Any]:
    return {
        "event_id": member.event_id,
        "scope": member.scope,
        "field": member.field,
        "doc_type": member.doc_type,
        "check_category": member.check_category,
        "applicability": member.applicability,
        "before": _clamp(member.before, MAX_VALUE_CHARS),
        "after": _clamp(member.after, MAX_VALUE_CHARS),
        "context": _clamp(member.context or "", MAX_CONTEXT_CHARS) or None,
        "human_rationale": _clamp(member.human_rationale or "", MAX_RATIONALE_CHARS) or None,
        "cluster_key": member.cluster_key,
        "occurred_at": member.occurred_at.isoformat() if member.occurred_at else None,
    }


def render_members(members: Sequence[EvaluationMember]) -> str:
    """**逐条**渲染样本（提示词里的样本 = 真的送出去的样本；超出预算由调用方整条降级）。"""

    return canonical_json([_member_payload(member) for member in members])


def render_knowledge(row: CorrectionKnowledge) -> str:
    return canonical_json(
        {
            "knowledge_id": str(row.id),
            "status": row.status,
            "cluster_key": row.cluster_key,
            "knowledge_fingerprint": row.knowledge_fingerprint,
            "semantic_fingerprint": row.semantic_fingerprint,
            "applicability": row.applicability,
            "doc_type": row.doc_type,
            "object": row.object,
            "before": _clamp(row.before, MAX_VALUE_CHARS),
            "after": _clamp(row.after, MAX_VALUE_CHARS),
            "statement": _clamp(row.statement, MAX_VALUE_CHARS),
            "exceptions": list(row.exceptions or []),
            "recurrence_count": int(row.recurrence_count or 0),
            "member_count": int(row.member_count or 0),
        }
    )


def prompt_values(row: CorrectionKnowledge, members: Sequence[EvaluationMember]) -> dict[str, Any]:
    """模板占位符取值（**闭集从单一真源注入**，提示词里不写第二份字面量）。

    提示词正文里的每一处闭集取值都是占位符（含"哪一条 verdict 必须给依据"这类**约束里的
    举例**）⇒ 常量改名时提示词与注入值不可能自相矛盾（测试用"剥掉占位符后正文不得残留
    任何闭集取值"钉住）。
    """

    return {
        "knowledge": render_knowledge(row),
        "members": render_members(members),
        "member_count": len(members),
        "verdicts": ", ".join(EVALUATION_VERDICTS),
        "risk_levels": ", ".join(RISK_LEVELS),
        "max_basis": MAX_SCOPE_BASIS,
        # 约束里的三处举例同样走注入（否则改名后提示词会与闭集自相矛盾）
        "verdict_improved": VERDICT_IMPROVED,
        "verdict_insufficient": VERDICT_INSUFFICIENT,
        "risk_high": RISK_LEVEL_HIGH,
    }


@dataclass(frozen=True)
class EvaluationPrompts:
    """两个提示词（默认值来自 :mod:`app.prompt_templates`；租户覆盖由调用方注入）。"""

    system: str = get_prompt_default(EVALUATION_SYSTEM_KEY)
    user: str = get_prompt_default(EVALUATION_USER_KEY)

    @classmethod
    def resolve(cls, overrides: Mapping[str, str] | None = None) -> "EvaluationPrompts":
        """用租户覆盖值合并默认模板（空值 / 缺失 / 非法键一律回落默认）。"""

        values = {key: get_prompt_default(key) for key in KNOWLEDGE_EVALUATION_PROMPT_KEYS}
        for key, value in (overrides or {}).items():
            if key in values and isinstance(value, str) and value.strip():
                values[key] = value
        return cls(system=values[EVALUATION_SYSTEM_KEY], user=values[EVALUATION_USER_KEY])

    def snapshot(self) -> dict[str, Any]:
        """只含 ``sha256`` 与 ``chars`` 的快照（**绝不**含提示词正文）。"""

        return {
            "templates": {
                EVALUATION_SYSTEM_KEY: {
                    "sha256": hashlib.sha256(self.system.encode("utf-8")).hexdigest(),
                    "chars": len(self.system),
                },
                EVALUATION_USER_KEY: {
                    "sha256": hashlib.sha256(self.user.encode("utf-8")).hexdigest(),
                    "chars": len(self.user),
                },
            }
        }


def build_messages(
    prompts: EvaluationPrompts,
    row: CorrectionKnowledge,
    members: Sequence[EvaluationMember],
) -> list[dict[str, str]]:
    """渲染两条消息（复用 E7.2 的 :func:`render_template`：只替换已知占位符）。"""

    values = prompt_values(row, members)
    return [
        {"role": "system", "content": render_template(prompts.system, values)},
        {"role": "user", "content": render_template(prompts.user, values)},
    ]


# ============================================================================
# LLM 调用（失败带错误码重试 1 次后才降级；绝不把失败当"未改善"）
# ============================================================================


@dataclass(frozen=True)
class _LLMCallOutcome:
    value: KnowledgeEvaluationResponse | None = None
    calls: int = 0
    error_code: str | None = None
    error_type: str | None = None


def _output_error_code(exc: Exception) -> str:
    """LLM 异常 → 原因码（与 E2.3/E5.1/E7.2 同口径：输出不可用与调用不可用分开）。"""

    error_type = getattr(exc, "error_type", "") or ""
    if error_type == "invalid_response":
        message = str(exc).lower()
        if any(hint in message for hint in _TRUNCATION_HINTS):
            return REASON_LLM_OUTPUT_TRUNCATED
        return REASON_LLM_OUTPUT_INVALID
    return REASON_LLM_UNAVAILABLE


def _with_retry_note(
    messages: list[dict[str, str]], error_code: str | None
) -> list[dict[str, str]]:
    note = (
        f"\n\n[上一次输出不可用：{error_code or REASON_LLM_OUTPUT_INVALID}]"
        "请严格按输出契约只输出合法 JSON，不要输出任何解释文字。"
    )
    return [*messages[:-1], {**messages[-1], "content": messages[-1]["content"] + note}]


def _call_model(llm: Any, messages: list[dict[str, str]]) -> _LLMCallOutcome:
    last_code: str | None = None
    last_type: str | None = None
    calls = 0
    for attempt in range(EVALUATION_RETRY_LIMIT + 1):
        current = messages if attempt == 0 else _with_retry_note(messages, last_code)
        calls += 1
        try:
            payload = llm.chat_json(messages=current, **EVALUATION_LLM_CALL_PARAMS)
        except Exception as exc:  # noqa: BLE001 - 任何调用期异常都降级，绝不炸掉批处理
            last_code = _output_error_code(exc)
            last_type = getattr(exc, "error_type", None) or type(exc).__name__
            logger.warning("知识评测第 %d 次调用失败：%s", calls, exc)
            continue
        if not isinstance(payload, Mapping):
            last_code = REASON_LLM_OUTPUT_INVALID
            last_type = type(payload).__name__
            continue
        try:
            return _LLMCallOutcome(
                value=KnowledgeEvaluationResponse.model_validate(dict(payload)),
                calls=calls,
            )
        except Exception as exc:  # noqa: BLE001 - 出参不合契约 = 输出不可用
            last_code = REASON_LLM_OUTPUT_INVALID
            last_type = type(exc).__name__
            logger.warning("知识评测第 %d 次出参不合契约：%s", calls, exc)
    return _LLMCallOutcome(value=None, calls=calls, error_code=last_code, error_type=last_type)


# ============================================================================
# 定键投影（**raw LLM 载荷绝不整体入库**）
# ============================================================================


def project_evaluation_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """把内部载荷投影成 ``evaluation`` 列允许的**定键**结构。

    - 键集合恒为 :data:`EVALUATION_PAYLOAD_KEYS`（多出来的键**不可能**进库 ⇒
      CoT 黑名单与 DB CHECK 双陷阱都撞不上）；
    - ``verdict`` 恒为字符串（满足 ``ck_correction_knowledge_evaluation_shape``）。
    """

    projected: dict[str, Any] = {}
    for key in EVALUATION_PAYLOAD_KEYS:
        if key in payload:
            projected[key] = payload[key]
    return projected


# ============================================================================
# 评测入口
# ============================================================================


def _insufficient_payload(
    row: CorrectionKnowledge,
    members: Sequence[EvaluationMember],
    *,
    purpose: str,
    mode: str,
    reason_codes: Sequence[str],
    llm_calls: int,
    model: str | None,
    prompt_snapshot: Mapping[str, Any],
    previous_verdict: str | None,
    duplicate_of: str | None = None,
    effective_digest: str | None = None,
    effective_rows: int | None = None,
) -> dict[str, Any]:
    """如实降级载荷：``insufficient_evidence`` + 空的/明示的判据结论，**没有任何晋升意图**。"""

    return {
        "v": EVALUATION_VERSION,
        "purpose": purpose,
        "mode": mode,
        "verdict": VERDICT_INSUFFICIENT,
        "gates": {
            gate_id: {
                "ok": False,
                "reason_codes": list(reason_codes),
                "detail": {"insufficient_evidence": True},
            }
            for gate_id in GATE_IDS
        },
        "reason_codes": list(dict.fromkeys(reason_codes)),
        "requires_human_approval": False,
        "risk": {"level": None, "basis": None},
        "improved_basis": [],
        "scope_basis": [],
        "rationale": None,
        "member_count": len(members),
        "member_ids": [member.event_id for member in members],
        "previous_verdict": previous_verdict,
        "duplicate_of": duplicate_of,
        "recommended_status": None,
        "rollback": {},
        "effective_digest": effective_digest,
        "effective_rows": effective_rows,
        "llm_calls": llm_calls,
        "model": model,
        "prompt_snapshot": dict(prompt_snapshot),
        "evaluated_at": _utcnow_iso(),
    }


def evaluate_knowledge(
    db: Session,
    tenant_id: uuid.UUID,
    knowledge_id: uuid.UUID,
    *,
    llm: Any = None,
    prompts: EvaluationPrompts | None = None,
    purpose: str = PURPOSE_PROMOTION,
    previous_verdict: str | None = None,
    prompt_overrides: Mapping[str, str] | None = None,
) -> KnowledgeEvaluation | None:
    """六门评测（**只读**；写库与状态流转归 :mod:`app.services.knowledge_promotion`）。

    - 无成员 / 无 LLM / 输出非法 ⇒ ``insufficient_evidence``，``recommended_status=None``；
    - LLM 一律由调用方注入（**测试必须打桩**，本模块自身不建客户端 —— 建客户端也要
      经过 ``llm_client``，那会让"零调用"不可证）。
    """

    row = load_knowledge(db, tenant_id, knowledge_id)
    if row is None:
        return None
    members = load_members(db, tenant_id, knowledge_id)
    digest, effective_rows = effective_knowledge_digest(db, tenant_id, exclude_id=row.id)

    # ---- 预检：没有样本就没有"相关历史样本"，**绝不假装通过** ----
    if not members:
        payload = _insufficient_payload(
            row,
            members,
            purpose=purpose,
            mode=MODE_INSUFFICIENT,
            reason_codes=(REASON_INSUFFICIENT_EVIDENCE,),
            llm_calls=0,
            model=None,
            prompt_snapshot={},
            previous_verdict=previous_verdict,
            effective_digest=digest,
            effective_rows=effective_rows,
        )
        return KnowledgeEvaluation(
            knowledge_id=str(row.id),
            status=str(row.status),
            mode=MODE_INSUFFICIENT,
            verdict=VERDICT_INSUFFICIENT,
            member_count=0,
            requires_human_approval=False,
            recommended_status=None,
            gates=payload["gates"],
            reason_codes=tuple(payload["reason_codes"]),
            llm_calls=0,
            payload=project_evaluation_payload(payload),
        )

    if len(members) > MAX_MEMBERS_PER_EVALUATION:
        # **绝不悄悄截断样本**：装不下 ⇒ 如实降级（"只评一部分样本"是另一种假通过）
        payload = _insufficient_payload(
            row,
            members,
            purpose=purpose,
            mode=MODE_INSUFFICIENT,
            reason_codes=(REASON_PROMPT_TOO_LARGE,),
            llm_calls=0,
            model=None,
            prompt_snapshot={},
            previous_verdict=previous_verdict,
            effective_digest=digest,
            effective_rows=effective_rows,
        )
        return KnowledgeEvaluation(
            knowledge_id=str(row.id),
            status=str(row.status),
            mode=MODE_INSUFFICIENT,
            verdict=VERDICT_INSUFFICIENT,
            member_count=len(members),
            requires_human_approval=False,
            recommended_status=None,
            gates=payload["gates"],
            reason_codes=tuple(payload["reason_codes"]),
            llm_calls=0,
            payload=project_evaluation_payload(payload),
        )

    resolved = prompts or EvaluationPrompts.resolve(prompt_overrides)
    if llm is None:
        payload = _insufficient_payload(
            row,
            members,
            purpose=purpose,
            mode=MODE_INSUFFICIENT,
            reason_codes=(REASON_LLM_UNAVAILABLE,),
            llm_calls=0,
            model=None,
            prompt_snapshot=resolved.snapshot(),
            previous_verdict=previous_verdict,
            effective_digest=digest,
            effective_rows=effective_rows,
        )
        return KnowledgeEvaluation(
            knowledge_id=str(row.id),
            status=str(row.status),
            mode=MODE_INSUFFICIENT,
            verdict=VERDICT_INSUFFICIENT,
            member_count=len(members),
            requires_human_approval=False,
            recommended_status=None,
            gates=payload["gates"],
            reason_codes=tuple(payload["reason_codes"]),
            llm_calls=0,
            payload=project_evaluation_payload(payload),
        )

    messages = build_messages(resolved, row, members)
    prompt_chars = sum(len(item["content"]) for item in messages)
    if prompt_chars > MAX_RENDER_CHARS:
        payload = _insufficient_payload(
            row,
            members,
            purpose=purpose,
            mode=MODE_INSUFFICIENT,
            reason_codes=(REASON_PROMPT_TOO_LARGE,),
            llm_calls=0,
            model=None,
            prompt_snapshot=resolved.snapshot(),
            previous_verdict=previous_verdict,
            effective_digest=digest,
            effective_rows=effective_rows,
        )
        return KnowledgeEvaluation(
            knowledge_id=str(row.id),
            status=str(row.status),
            mode=MODE_INSUFFICIENT,
            verdict=VERDICT_INSUFFICIENT,
            member_count=len(members),
            requires_human_approval=False,
            recommended_status=None,
            gates=payload["gates"],
            reason_codes=tuple(payload["reason_codes"]),
            llm_calls=0,
            payload=project_evaluation_payload(payload),
        )

    outcome = _call_model(llm, messages)
    model = str(getattr(llm, "model", "") or "") or None
    if outcome.value is None:
        payload = _insufficient_payload(
            row,
            members,
            purpose=purpose,
            mode=MODE_INSUFFICIENT,
            reason_codes=(outcome.error_code or REASON_LLM_UNAVAILABLE,),
            llm_calls=outcome.calls,
            model=model,
            prompt_snapshot=resolved.snapshot(),
            previous_verdict=previous_verdict,
            effective_digest=digest,
            effective_rows=effective_rows,
        )
        return KnowledgeEvaluation(
            knowledge_id=str(row.id),
            status=str(row.status),
            mode=MODE_INSUFFICIENT,
            verdict=VERDICT_INSUFFICIENT,
            member_count=len(members),
            requires_human_approval=False,
            recommended_status=None,
            gates=payload["gates"],
            reason_codes=tuple(payload["reason_codes"]),
            llm_calls=outcome.calls,
            payload=project_evaluation_payload(payload),
        )

    response = outcome.value
    invalid = validate_evaluation_response(members, response)
    if invalid:
        payload = _insufficient_payload(
            row,
            members,
            purpose=purpose,
            mode=MODE_INSUFFICIENT,
            reason_codes=invalid,
            llm_calls=outcome.calls,
            model=model,
            prompt_snapshot=resolved.snapshot(),
            previous_verdict=previous_verdict,
            effective_digest=digest,
            effective_rows=effective_rows,
        )
        return KnowledgeEvaluation(
            knowledge_id=str(row.id),
            status=str(row.status),
            mode=MODE_INSUFFICIENT,
            verdict=VERDICT_INSUFFICIENT,
            member_count=len(members),
            requires_human_approval=False,
            recommended_status=None,
            gates=payload["gates"],
            reason_codes=tuple(payload["reason_codes"]),
            llm_calls=outcome.calls,
            payload=project_evaluation_payload(payload),
        )

    verdict = str(response.verdict)
    if verdict == VERDICT_INSUFFICIENT:
        # 模型自己说"证据不足" —— 与"没数据"同一条出口（**不晋升、不失败**）
        payload = _insufficient_payload(
            row,
            members,
            purpose=purpose,
            mode=MODE_INSUFFICIENT,
            reason_codes=(REASON_INSUFFICIENT_EVIDENCE,),
            llm_calls=outcome.calls,
            model=model,
            prompt_snapshot=resolved.snapshot(),
            previous_verdict=previous_verdict,
            effective_digest=digest,
            effective_rows=effective_rows,
        )
        payload["risk"] = {"level": response.risk.level, "basis": _clean_line(response.risk.basis) or None}
        payload["rationale"] = _clean_line(response.rationale)
        return KnowledgeEvaluation(
            knowledge_id=str(row.id),
            status=str(row.status),
            mode=MODE_INSUFFICIENT,
            verdict=VERDICT_INSUFFICIENT,
            member_count=len(members),
            requires_human_approval=False,
            recommended_status=None,
            gates=payload["gates"],
            reason_codes=tuple(payload["reason_codes"]),
            llm_calls=outcome.calls,
            payload=project_evaluation_payload(payload),
        )

    # ---- 六门（**同一套检查**，不随知识类型变化） ----
    gate_related = evaluate_related_samples(
        members, verdict=verdict, improved_basis=response.improved_basis
    )
    gate_key = evaluate_key_samples(db, tenant_id, row)
    gate_alias = evaluate_alias_binding(db, tenant_id, row)
    gate_scope = evaluate_applicability(row, members, scope_basis=response.scope_basis)
    gate_risk = evaluate_risk(
        row,
        members,
        verdict=verdict,
        risk_level=response.risk.level,
        previous_verdict=previous_verdict,
    )

    # 落点：只有 ①–④ 全绿才谈"往哪落"（⑤ 只决定"要不要人工批准"）
    promotable = gate_related.ok and gate_key.ok and gate_alias.ok and gate_scope.ok

    # ---- 先定"假如要落，落哪"，再按**落点状态**判第六门（锚必须锚在落点上） ----
    if purpose == PURPOSE_REEVALUATION:
        if verdict == VERDICT_WORSENED and can_transition_knowledge(row.status, "ineffective"):
            # **降级方向**（止损）：不设门 —— 判无效是"越红越该降"，
            # 给降级加门会让"已经坏了的知识"永远留在生效面上。
            landing: str | None = "ineffective"
        elif verdict == VERDICT_IMPROVED and can_transition_knowledge(row.status, "effective"):
            # **升级方向**：与晋升**同口径**（①–④ ∧ ⑥ 全绿），见下面的 `all_ok`。
            landing = "effective"
        else:
            landing = None
        post_status = landing or str(row.status)
    elif promotable:
        landing = "validated" if gate_risk.reason_codes else "active"
        post_status = landing
    else:
        landing = None
        post_status = "candidate"

    gate_rollback = evaluate_rollback(db, tenant_id, row, post_status=post_status)

    gates = {
        GATE_RELATED_SAMPLES: gate_related.as_payload(),
        GATE_KEY_SAMPLES: gate_key.as_payload(),
        GATE_ALIAS_BINDING: gate_alias.as_payload(),
        GATE_APPLICABILITY: gate_scope.as_payload(),
        GATE_RISK: gate_risk.as_payload(),
        GATE_ROLLBACK: gate_rollback.as_payload(),
    }

    # **唯一**"全绿"判据（①–④ ∧ ⑥）；:attr:`KnowledgeEvaluation.gates_ok` 是它的读面
    # ⇒ "写出来却没接线"的缺口不可能再出现（复评的升级方向与晋升共用这一条）。
    all_ok = gates_all_ok(gates)
    if purpose == PURPOSE_REEVALUATION:
        if landing == "ineffective":
            target_status: str | None = landing
        elif landing is not None and all_ok:
            target_status = landing
        else:
            target_status = None
    else:
        target_status = landing if (landing is not None and all_ok) else None
    reason_codes = tuple(
        dict.fromkeys(
            [
                *gate_related.reason_codes,
                *gate_key.reason_codes,
                *gate_alias.reason_codes,
                *gate_scope.reason_codes,
                *gate_risk.reason_codes,
                *gate_rollback.reason_codes,
            ]
        )
    )
    requires_human_approval = bool(gate_risk.detail.get("requires_human_approval"))
    payload = {
        "v": EVALUATION_VERSION,
        "purpose": purpose,
        "mode": MODE_REEVALUATION if purpose == PURPOSE_REEVALUATION else PURPOSE_PROMOTION,
        "verdict": verdict,
        "gates": gates,
        "reason_codes": list(reason_codes),
        "requires_human_approval": requires_human_approval,
        "risk": {
            "level": response.risk.level,
            "basis": _clean_line(response.risk.basis) or None,
        },
        "improved_basis": [str(item) for item in response.improved_basis],
        "scope_basis": [str(item) for item in response.scope_basis],
        "rationale": _clean_line(response.rationale),
        "member_count": len(members),
        "member_ids": [member.event_id for member in members],
        "previous_verdict": previous_verdict,
        "duplicate_of": None,
        "recommended_status": target_status,
        "rollback": dict(gate_rollback.detail),
        "effective_digest": digest,
        "effective_rows": effective_rows,
        "llm_calls": outcome.calls,
        "model": model,
        "prompt_snapshot": resolved.snapshot(),
        "evaluated_at": _utcnow_iso(),
    }
    return KnowledgeEvaluation(
        knowledge_id=str(row.id),
        status=str(row.status),
        mode=payload["mode"],
        verdict=verdict,
        member_count=len(members),
        requires_human_approval=requires_human_approval,
        recommended_status=target_status,
        gates=gates,
        reason_codes=reason_codes,
        llm_calls=outcome.calls,
        payload=project_evaluation_payload(payload),
    )


__all__ = [
    "EVALUATION_LLM_CALL_PARAMS",
    "EVALUATION_LLM_ERROR_CODES",
    "EVALUATION_PAYLOAD_KEYS",
    "EVALUATION_PURPOSES",
    "EVALUATION_REASON_CODES",
    "EVALUATION_RETRY_LIMIT",
    "EVALUATION_SYSTEM_KEY",
    "EVALUATION_USER_KEY",
    "EVALUATION_VERSION",
    "EVALUATION_VERDICTS",
    "GATE_ALIAS_BINDING",
    "GATE_APPLICABILITY",
    "GATE_IDS",
    "GATE_KEY_SAMPLES",
    "GATE_RELATED_SAMPLES",
    "GATE_RISK",
    "GATE_ROLLBACK",
    "KNOWLEDGE_CONTENT_FIELDS",
    "KNOWLEDGE_EVALUATION_PROMPT_KEYS",
    "LOW_RECURRENCE_THRESHOLD",
    "MAX_MEMBERS_PER_EVALUATION",
    "MAX_SCOPE_BASIS",
    "REEVALUABLE_STATUSES",
    "RISK_LEVELS",
    "EvaluationMember",
    "EvaluationPrompts",
    "GateResult",
    "KnowledgeEvaluation",
    "KnowledgeEvaluationResponse",
    "KnowledgeEvaluationRisk",
    "alias_registry_index",
    "build_messages",
    "effective_knowledge_digest",
    "effective_knowledge_rows",
    "evaluate_alias_binding",
    "evaluate_applicability",
    "evaluate_key_samples",
    "evaluate_knowledge",
    "evaluate_related_samples",
    "evaluate_risk",
    "evaluate_rollback",
    "gates_all_ok",
    "high_risk_predicates",
    "knowledge_content_payload",
    "load_knowledge",
    "load_members",
    "project_evaluation_payload",
    "prompt_values",
    "render_knowledge",
    "render_members",
    "reversed_direction",
    "validate_evaluation_response",
]
