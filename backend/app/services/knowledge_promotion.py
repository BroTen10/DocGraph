# -*- coding: utf-8 -*-
"""Task E7.3 / C2：知识**晋升**与**监测**（唯一写 ``evaluation`` 与推进状态的模块）。

**一句话**：C1（:mod:`app.services.knowledge_evaluator`）只判不写；本模块拿它的结论落库——
候选行 ``candidate → validated``（高风险 ⇒ 停在这里等人工批准）/ ``validated → active``
（人工批准，或评测全绿且无高风险时的自动晋升），已生效行的复发监测与复评
（``active → monitored`` / ``monitored → effective`` / ``→ ineffective``），以及全部观测事件。

五条不变量（被 ``tests/test_knowledge_promotion.py`` 机械钉住）：

1. **先评测、再生效**：状态流转**只**由 :class:`~app.services.knowledge_evaluator.KnowledgeEvaluation`
   的 ``recommended_status`` 驱动（且必须过 :func:`can_transition_knowledge`），
   绝不"因为写了行就顺手生效"；
2. **无数据绝不写成通过**（Q2b）：``verdict="insufficient_evidence"`` ⇒
   ``recommended_status=None`` ⇒ 保持 ``candidate``、**不写** ``promoted_*``、不进 ⑧；
3. **shadow 只写 ``evaluation``**（Q9）：绝不改 ``status``、绝不写 ``promoted_*``、
   绝不进人工队列；且**必须真的写了** ``evaluation``（防空转：测试断言其非空且含 verdict）；
4. **去重**（Q9b）：按 ``knowledge_fingerprint`` 分组，只评测/晋升 ``(created_at, id)``
   最早的**非** :data:`~app.services.knowledge_candidate_service.MERGE_BLOCKING_STATUSES`
   成员（``retired``/``ineffective`` **不得作 canonical**）；其余行**零 LLM 调用**、
   只写 ``{"verdict": "insufficient_evidence", "duplicate_of": …}``、永不晋升；
   ``with_for_update()`` 防并发双写；
5. **失败可观测**（Q8）：每次运行两条摘要事件（评测 / 晋升）+ 失败事件；
   复发增长 ⇒ ``knowledge_recurrence_growth``（**不改状态**）；增长超阈值 ⇒
   ``active → monitored``；复评 ``worsened`` ⇒ ``→ ineffective`` + ``knowledge_promotion_failure``
   （**E7.3 只产事实、不产 ⑧ 条目** —— 条目与 UI 归 E7.4，见模块末"登记"）。

**零迁移 / 零新开关 / 零新写入口**：只用既有的 9 值状态机（:func:`can_transition_knowledge`
执法）、既有的 ``learning.knowledge_promotion_v2_mode``（``MODE_KEYS`` 恒 10）与既有的
``evaluation``/``promoted_at``/``promoted_by``/``rule_set_version_id`` 四列
（E7.3 起从"零写者"转为有写者，登记同步在 :mod:`app.models.correction_knowledge`）。
**本模块只做 UPDATE，绝不构造知识行/归属行**（表级写者登记因此**有意不变**，
见 ``KNOWLEDGE_TABLE_WRITERS`` 的注释；列级登记见 ``KNOWLEDGE_COLUMN_WRITERS``）。

**人工批准入口 = 同一个 CLI 的扩展**（``scripts/promote_knowledge.py`` 的
``--approve-knowledge-id/--approved-by/--approve-reason``）：``validated → active`` +
``promoted_by``/``promoted_at`` + :func:`audit_service.record`（**不新增 API / 路由 / 前端**）。
自动晋升**绝不编造** ``promoted_by``（没有人工就不写用户 id ⇒ 保持 ``NULL``）。

**登记（如实，不在本任务做）**：

- **⑧ 的条目生产者**仍不存在 ⇒ E7.4 必办：读者 =
  ``correction_knowledge WHERE status='ineffective'``（本模块写的事实）∪
  ``refactor_metric_events.event_type='knowledge_promotion_failure'``；条目身份
  ``wi1:knowledge_promotion_failure:knowledge|<id>``；同时订正前端注记
  ``KNOWLEDGE_PROMOTION_SEMANTIC_STRETCH`` 并把本事件移出 ``WRITE_CHANNEL_PENDING_SOURCES``；
- **R1 每事件退避**（需状态列 = DDL）本轮不做；**R7 重判/撤销**仍只能走 ``retire``/``ineffective``
  （撤销 = 状态回退，**不删归属行**）。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import CorrectionKnowledge, can_transition_knowledge
from . import audit_service, refactor_metrics
from .correction_clusterer import MODE_LIVE, MODE_OFF, resolve_knowledge_mode
from .knowledge_candidate_service import MERGE_BLOCKING_STATUSES
from .knowledge_evaluator import (
    EVALUATION_REASON_CODES,
    EVALUATION_VERSION,
    PURPOSE_PROMOTION,
    PURPOSE_REEVALUATION,
    REEVALUABLE_STATUSES,
    VERDICT_INSUFFICIENT,
    KnowledgeEvaluation,
    evaluate_knowledge,
)

logger = logging.getLogger(__name__)

# ============================================================================
# 常量
# ============================================================================

#: 监测阈值：复发增长达到这条线 ⇒ ``active → monitored`` 并进复评集。
#: **结构常量，不是 KNOB**（Q8 裁决写死；要改就改代码 + 用例，不引入第三个开关）。
MAX_UNREVIEWED_RECURRENCE: Final[int] = 2

#: 一次运行最多处理多少条候选行 / 多少条已生效行（最旧优先；其余自然留到下一轮）。
DEFAULT_MAX_KNOWLEDGE_PER_RUN: Final[int] = 12
DEFAULT_MAX_MONITORED_PER_RUN: Final[int] = 12

#: 晋升运行的原因码（六门失败码来自评测层，**同一词表**；全部进 refactor_metrics.REASON_CODES）。
REASON_NO_CANDIDATE_KNOWLEDGE: Final[str] = "no_candidate_knowledge"
REASON_DUPLICATE_KNOWLEDGE: Final[str] = "duplicate_knowledge"
REASON_KNOWLEDGE_RECURRENCE_GROWTH: Final[str] = "knowledge_recurrence_growth"
REASON_KNOWLEDGE_PROMOTION_FAILURE: Final[str] = "knowledge_promotion_failure"
REASON_HIGH_RISK_REQUIRES_HUMAN_APPROVAL: Final[str] = "high_risk_requires_human_approval"
REASON_INSUFFICIENT_EVIDENCE: Final[str] = "insufficient_evidence"
REASON_MODE_OFF: Final[str] = "mode_off"

PROMOTION_REASON_CODES: Final[tuple[str, ...]] = tuple(
    dict.fromkeys(
        (
            *EVALUATION_REASON_CODES,
            REASON_NO_CANDIDATE_KNOWLEDGE,
            REASON_DUPLICATE_KNOWLEDGE,
            REASON_KNOWLEDGE_RECURRENCE_GROWTH,
            REASON_KNOWLEDGE_PROMOTION_FAILURE,
            REASON_HIGH_RISK_REQUIRES_HUMAN_APPROVAL,
            REASON_INSUFFICIENT_EVIDENCE,
            REASON_MODE_OFF,
        )
    )
)

#: 状态常量（**语义由状态机决定**，本模块不写第二份流转表）。
STATUS_CANDIDATE: Final[str] = "candidate"
STATUS_VALIDATED: Final[str] = "validated"
STATUS_ACTIVE: Final[str] = "active"
STATUS_MONITORED: Final[str] = "monitored"
STATUS_EFFECTIVE: Final[str] = "effective"
STATUS_INEFFECTIVE: Final[str] = "ineffective"

#: 审计动作名（append-only ``audit_logs``；E7.3 是它的新调用方，**不改表结构**）。
AUDIT_ACTION_PROMOTED: Final[str] = "knowledge_promotion_promoted"
AUDIT_ACTION_VALIDATED: Final[str] = "knowledge_promotion_validated"
AUDIT_ACTION_APPROVED: Final[str] = "knowledge_promotion_approved"
AUDIT_ACTION_MONITORED: Final[str] = "knowledge_promotion_monitored"
AUDIT_ACTION_DEMOTED: Final[str] = "knowledge_promotion_demoted"
AUDIT_TARGET_TYPE: Final[str] = "correction_knowledge"

#: ``evaluation`` 里晋升时**冻结**的字段（复发增长的基线；一经写入不被复评覆盖）。
FROZEN_MEMBER_COUNT_KEY: Final[str] = "member_count_at_promotion"
PROMOTION_FACTS_KEY: Final[str] = "promotion"


# ============================================================================
# 运行摘要
# ============================================================================


@dataclass(frozen=True)
class PromotionRunReport:
    """一次运行的摘要（进 CLI 报告与指标；**只含计数与 ID**）。"""

    mode: str
    tenant_id: str
    applied: bool = False
    candidates_scanned: int = 0
    duplicates: int = 0
    evaluated: int = 0
    insufficient_evidence: int = 0
    validated: int = 0
    promoted: int = 0
    awaiting_approval: int = 0
    monitored: int = 0
    effective: int = 0
    ineffective: int = 0
    recurrence_growth: int = 0
    monitor_scanned: int = 0
    llm_calls: int = 0
    reason_codes: tuple[str, ...] = ()
    incomplete_reasons: tuple[str, ...] = ()
    model: str | None = None
    prompt_snapshot: Mapping[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "tenant_id": self.tenant_id,
            "applied": self.applied,
            "candidates_scanned": self.candidates_scanned,
            "duplicates": self.duplicates,
            "evaluated": self.evaluated,
            "insufficient_evidence": self.insufficient_evidence,
            "validated": self.validated,
            "promoted": self.promoted,
            "awaiting_approval": self.awaiting_approval,
            "monitored": self.monitored,
            "effective": self.effective,
            "ineffective": self.ineffective,
            "recurrence_growth": self.recurrence_growth,
            "monitor_scanned": self.monitor_scanned,
            "llm_calls": self.llm_calls,
            "reason_codes": list(self.reason_codes),
            "incomplete_reasons": list(self.incomplete_reasons),
            "model": self.model,
            "prompt_snapshot": dict(self.prompt_snapshot),
        }


# ============================================================================
# 只读：canonical 解析（Q9b 去重）与复发基线
# ============================================================================


def plan_canonical_knowledge(
    db: Session,
    tenant_id: uuid.UUID,
    fingerprints: Sequence[str | None],
) -> dict[str, uuid.UUID]:
    """给每个 ``knowledge_fingerprint`` 选出 canonical 行 id（只读）。

    canonical = 同指纹全部行里 ``(created_at, id)`` 最早的**非**
    :data:`MERGE_BLOCKING_STATUSES` 成员（``retired``/``ineffective`` **不得作 canonical**
    —— 否则"人工否决过的行"会一直被当作代表，新候选永远拿不到评测机会）。
    """

    wanted = sorted({str(item) for item in fingerprints if item})
    mapping: dict[str, uuid.UUID] = {}
    if not wanted:
        return mapping
    rows = db.execute(
        select(
            CorrectionKnowledge.knowledge_fingerprint,
            CorrectionKnowledge.id,
            CorrectionKnowledge.status,
        )
        .where(
            CorrectionKnowledge.tenant_id == tenant_id,
            CorrectionKnowledge.knowledge_fingerprint.in_(wanted),
        )
        .order_by(CorrectionKnowledge.created_at.asc(), CorrectionKnowledge.id.asc())
    ).all()
    for fingerprint, row_id, status in rows:
        if status in MERGE_BLOCKING_STATUSES:
            continue
        mapping.setdefault(str(fingerprint), row_id)
    return mapping


def frozen_member_count(row: CorrectionKnowledge) -> int | None:
    """晋升时冻结的复发基线（``evaluation.member_count_at_promotion``）。"""

    payload = row.evaluation if isinstance(row.evaluation, Mapping) else {}
    value = payload.get(FROZEN_MEMBER_COUNT_KEY)
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else None


def recurrence_growth(row: CorrectionKnowledge) -> int:
    """复发增长 = 当前 ``recurrence_count`` − 晋升时冻结的成员数（未冻结 ⇒ 0）。"""

    frozen = frozen_member_count(row)
    if frozen is None:
        return 0
    return max(0, int(row.recurrence_count or 0) - frozen)


def previous_verdict_of(row: CorrectionKnowledge) -> str | None:
    payload = row.evaluation if isinstance(row.evaluation, Mapping) else {}
    verdict = payload.get("verdict")
    return str(verdict) if isinstance(verdict, str) and verdict else None


def count_unreviewed_candidates(db: Session, tenant_id: uuid.UUID) -> int:
    """未评测候选数（只读；CLI 的 ``--list`` 与运维看板用）。"""

    return int(
        db.execute(
            select(func.count())
            .select_from(CorrectionKnowledge)
            .where(
                CorrectionKnowledge.tenant_id == tenant_id,
                CorrectionKnowledge.status == STATUS_CANDIDATE,
            )
        ).scalar_one()
    )


# ============================================================================
# 写入：``evaluation``（本模块唯一的"内容"列）与状态流转
# ============================================================================


def _apply_status(db: Session, row: CorrectionKnowledge, target: str) -> bool:
    """按状态机流转（非法 ⇒ 记日志并放弃，**绝不硬写**）。"""

    current = str(row.status)
    if current == target:
        return False
    if not can_transition_knowledge(current, target):
        logger.warning("知识状态流转被状态机拒绝：%s → %s（%s）", current, target, row.id)
        return False
    row.status = target
    db.flush()
    return True


def _audit(
    db: Session,
    row: CorrectionKnowledge,
    action: str,
    *,
    actor_user_id: uuid.UUID | None,
    metadata: Mapping[str, Any],
) -> None:
    audit_service.record(
        db,
        row.tenant_id,
        actor_user_id,
        action,
        AUDIT_TARGET_TYPE,
        row.id,
        metadata={"knowledge_id": str(row.id), **dict(metadata)},
    )


def _frozen_value(row: CorrectionKnowledge, *, moving_to_active: bool) -> int | None:
    """首次晋升时冻结成员数；此后**永不覆盖**（复评也要带着它走）。"""

    frozen = frozen_member_count(row)
    if frozen is not None:
        return frozen
    if moving_to_active:
        return int(row.member_count or 0)
    return None


def _store_evaluation(
    db: Session,
    row: CorrectionKnowledge,
    evaluation: KnowledgeEvaluation,
    *,
    frozen: int | None = None,
) -> dict[str, Any]:
    """把定键投影合并进 ``evaluation``（保留冻结基线与既有的审批/晋升事实）。"""

    payload = dict(evaluation.payload)
    existing = row.evaluation if isinstance(row.evaluation, Mapping) else {}
    value = frozen if frozen is not None else frozen_member_count(row)
    if value is not None:
        payload[FROZEN_MEMBER_COUNT_KEY] = int(value)
    if PROMOTION_FACTS_KEY in existing:
        payload[PROMOTION_FACTS_KEY] = existing[PROMOTION_FACTS_KEY]
    for key in ("approval",):
        if key in existing:
            payload[key] = existing[key]
    row.evaluation = payload
    db.flush()
    return payload


def _move_to_active(
    db: Session,
    row: CorrectionKnowledge,
    evaluation: KnowledgeEvaluation,
    *,
    actor_user_id: uuid.UUID | None,
    reason: str | None,
    publish_version: uuid.UUID | None,
    audit_action: str,
) -> bool:
    """``candidate → validated → active``（**逐跳**过状态机）+ 晋升痕迹 + 审计。

    自动路径（``actor_user_id is None``）**绝不编造** ``promoted_by``；写 ``promoted_at``
    与审计（actor 为空）即"系统晋升"的事实。
    """

    if str(row.status) == STATUS_CANDIDATE:
        if not _apply_status(db, row, STATUS_VALIDATED):
            return False
    if str(row.status) != STATUS_ACTIVE:
        if not _apply_status(db, row, STATUS_ACTIVE):
            return False
    _store_evaluation(db, row, evaluation, frozen=_frozen_value(row, moving_to_active=True))
    row.promoted_at = datetime.now()
    if actor_user_id is not None:
        row.promoted_by = actor_user_id
    if publish_version is not None and row.rule_set_version_id is None:
        # 版本锚（⑥ 第二级通过时才可能非空）：把"可回滚的那一版"钉在知识行上
        row.rule_set_version_id = publish_version
    payload = dict(row.evaluation or {})
    facts = dict(payload.get(PROMOTION_FACTS_KEY) or {})
    facts.update(
        {
            "at": row.promoted_at.isoformat() if row.promoted_at else None,
            "status": str(row.status),
            "by": str(actor_user_id) if actor_user_id else None,
            "reason": reason,
            "automatic": actor_user_id is None,
        }
    )
    payload[PROMOTION_FACTS_KEY] = facts
    row.evaluation = payload
    db.flush()
    _audit(
        db,
        row,
        audit_action,
        actor_user_id=actor_user_id,
        metadata={
            "status": str(row.status),
            "automatic": actor_user_id is None,
            "reason": reason,
        },
    )
    return True


def approve_knowledge(
    db: Session,
    tenant_id: uuid.UUID,
    knowledge_id: uuid.UUID,
    *,
    approved_by: uuid.UUID,
    reason: str,
) -> CorrectionKnowledge | None:
    """**人工批准**：``validated → active``（Q6 的零迁移落点）。

    - 只接受 ``validated``（已 ``active`` 幂等返回；``candidate`` ⇒ 还没评测，必须先跑评测）；
    - 写 ``promoted_by``/``promoted_at`` + ``evaluation.promotion`` 审批事实 +
      :func:`audit_service.record`（append-only 审计）；
    - **绝不**改 ``statement``/``applicability``/``exceptions``（批准是"同意生效"，不是"改写它"）。
    """

    row = (
        db.execute(
            select(CorrectionKnowledge).where(
                CorrectionKnowledge.tenant_id == tenant_id,
                CorrectionKnowledge.id == knowledge_id,
            )
        )
        .scalars()
        .first()
    )
    if row is None:
        return None
    if str(row.status) == STATUS_ACTIVE:
        return row
    if str(row.status) != STATUS_VALIDATED:
        raise ValueError(
            f"知识行状态 {row.status!r} 不允许人工批准（需先通过评测落到 validated）"
        )

    existing = row.evaluation if isinstance(row.evaluation, Mapping) else {}
    payload = dict(existing)
    now = datetime.now()
    reason_text = str(reason or "").strip() or None
    payload["approval"] = {
        "approved_by": str(approved_by),
        "reason": reason_text,
        "at": now.isoformat(),
    }
    payload[FROZEN_MEMBER_COUNT_KEY] = int(_frozen_value(row, moving_to_active=True) or 0)
    facts = dict(payload.get(PROMOTION_FACTS_KEY) or {})
    facts.update(
        {
            "at": now.isoformat(),
            "status": STATUS_ACTIVE,
            "by": str(approved_by),
            "reason": reason_text,
            "automatic": False,
        }
    )
    payload[PROMOTION_FACTS_KEY] = facts
    # ★ 一次性赋值：JSONB 列**不跟踪就地变更**，先 flush 再改同一个 dict 会被当成"没改"
    row.evaluation = payload
    row.promoted_at = now
    row.promoted_by = approved_by
    db.flush()
    moved = _apply_status(db, row, STATUS_ACTIVE)
    if not moved and str(row.status) != STATUS_ACTIVE:
        raise ValueError("状态机拒绝 validated → active")
    _audit(
        db,
        row,
        AUDIT_ACTION_APPROVED,
        actor_user_id=approved_by,
        metadata={
            "status": str(row.status),
            "reason": str(reason or "").strip() or None,
        },
    )
    return row


# ============================================================================
# 指标（**绝不影响主流程**：自建 SAVEPOINT，失败只记日志）
# ============================================================================


def _metric_counts(report: PromotionRunReport) -> dict[str, int]:
    return {
        "candidates_scanned": report.candidates_scanned,
        "duplicates": report.duplicates,
        "evaluated": report.evaluated,
        "insufficient_evidence": report.insufficient_evidence,
        "validated": report.validated,
        "promoted": report.promoted,
        "awaiting_approval": report.awaiting_approval,
        "monitored": report.monitored,
        "effective": report.effective,
        "ineffective": report.ineffective,
        "recurrence_growth": report.recurrence_growth,
        "monitor_scanned": report.monitor_scanned,
        "llm_calls": report.llm_calls,
    }


def _summary_reason_code(report: PromotionRunReport) -> str:
    """摘要事件的 reason_code（**刻意不等于** ``report.reason_codes[0]``）。

    运行摘要的原因码必须是"这一轮整体如何"，而 ``report.reason_codes`` 是**逐条事实**
    （复发增长 / 高风险 / 六门失败…）。两者混用会让"按原因码筛复发增长"筛出一堆摘要事件。
    """

    if report.ineffective:
        return REASON_KNOWLEDGE_PROMOTION_FAILURE
    if report.insufficient_evidence:
        return REASON_INSUFFICIENT_EVIDENCE
    if report.mode == MODE_OFF:
        return REASON_MODE_OFF
    return "ok"


def _record_metrics(
    db: Session,
    tenant_id: uuid.UUID,
    report: PromotionRunReport,
    *,
    failed_knowledge_ids: Sequence[uuid.UUID] = (),
) -> None:
    """两条摘要事件 + 失败事件（**失败必须能被单独筛出来**）。"""

    reason_code = _summary_reason_code(report)
    if reason_code not in refactor_metrics.REASON_CODES:  # pragma: no cover - 常量来自本模块
        reason_code = "unknown"
    try:
        with db.begin_nested():
            refactor_metrics.record_event(
                db,
                tenant_id=tenant_id,
                stage="learning",
                event_type="knowledge_evaluation_summary",
                counts=_metric_counts(report),
                refs={"run_id": uuid.uuid4().hex},
                reason_code=reason_code,
            )
            refactor_metrics.record_event(
                db,
                tenant_id=tenant_id,
                stage="learning",
                event_type="knowledge_promotion_summary",
                counts=_metric_counts(report),
                refs={"run_id": uuid.uuid4().hex},
                reason_code=reason_code,
            )
            for knowledge_id in failed_knowledge_ids:
                # ⑧ 的事实来源：**只产事实、不产条目**（条目与 UI 归 E7.4）
                refactor_metrics.record_event(
                    db,
                    tenant_id=tenant_id,
                    stage="learning",
                    event_type="knowledge_promotion_failure",
                    counts={"knowledge_promotion_failure": 1},
                    refs={"knowledge_id": str(knowledge_id)},
                    reason_code=REASON_KNOWLEDGE_PROMOTION_FAILURE,
                )
            if report.insufficient_evidence:
                refactor_metrics.record_event(
                    db,
                    tenant_id=tenant_id,
                    stage="learning",
                    event_type="knowledge_evaluation_failure",
                    counts={"insufficient_evidence": report.insufficient_evidence},
                    refs={"run_id": uuid.uuid4().hex},
                    reason_code=REASON_INSUFFICIENT_EVIDENCE,
                )
    except Exception:  # pragma: no cover - 观测设施绝不拖垮批处理
        logger.warning("知识晋升指标写入失败（不影响结果）", exc_info=True)


def _record_recurrence_metric(
    db: Session, tenant_id: uuid.UUID, row: CorrectionKnowledge, growth: int
) -> None:
    """复发增长**不改状态**，只发指标（可观测、不静默）。"""

    try:
        with db.begin_nested():
            refactor_metrics.record_event(
                db,
                tenant_id=tenant_id,
                stage="learning",
                event_type="knowledge_promotion_summary",
                counts={
                    "recurrence_growth": int(growth),
                    "recurrence_count": int(row.recurrence_count or 0),
                },
                refs={"knowledge_id": str(row.id)},
                reason_code=REASON_KNOWLEDGE_RECURRENCE_GROWTH,
            )
    except Exception:  # pragma: no cover - 观测设施绝不拖垮批处理
        logger.warning("复发增长指标写入失败（不影响结果）", exc_info=True)


# ============================================================================
# 编排
# ============================================================================


def _flags_snapshot_for(db: Session, tenant_id: uuid.UUID, supplied: Any) -> Any:
    """快照只取一次（运行中不漂移）；读取失败 ⇒ ``None`` ⇒ 模式解析 fail-closed 到 off。"""

    if supplied is not None:
        return supplied
    try:
        from .settings_service import get_pipeline_flags

        return get_pipeline_flags(db, tenant_id)
    except Exception:  # pragma: no cover - 配置不可读一律按 off（fail-closed）
        logger.warning("读取流水线开关失败：按 off 处理", exc_info=True)
        return None


def _duplicate_payload(row: CorrectionKnowledge, canonical_id: uuid.UUID) -> dict[str, Any]:
    """Q9b 规定的重复行载荷（**最小事实**：verdict + duplicate_of）。"""

    return {
        "v": EVALUATION_VERSION,
        "purpose": PURPOSE_PROMOTION,
        "mode": "duplicate",
        "verdict": VERDICT_INSUFFICIENT,
        "duplicate_of": str(canonical_id),
        "recommended_status": None,
        "requires_human_approval": False,
        "reason_codes": [REASON_INSUFFICIENT_EVIDENCE, REASON_DUPLICATE_KNOWLEDGE],
        "previous_verdict": previous_verdict_of(row),
        "evaluated_at": datetime.now().isoformat(),
    }


def _duplicate_evaluation(
    row: CorrectionKnowledge, canonical_id: uuid.UUID
) -> KnowledgeEvaluation:
    payload = _duplicate_payload(row, canonical_id)
    return KnowledgeEvaluation(
        knowledge_id=str(row.id),
        status=str(row.status),
        mode="duplicate",
        verdict=VERDICT_INSUFFICIENT,
        member_count=int(row.member_count or 0),
        requires_human_approval=False,
        recommended_status=None,
        gates={},
        reason_codes=(REASON_INSUFFICIENT_EVIDENCE, REASON_DUPLICATE_KNOWLEDGE),
        llm_calls=0,
        payload=payload,
    )


def _publish_anchor(evaluation: KnowledgeEvaluation) -> uuid.UUID | None:
    """⑥ 第二级通过时记下的 published 版本 id（没有版本锚 ⇒ ``None``，如实）。"""

    rollback = evaluation.payload.get("rollback")
    if not isinstance(rollback, Mapping):
        return None
    value = rollback.get("rule_set_version_id")
    if not value:
        return None
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):  # pragma: no cover - 值来自本仓自己的实现
        return None


def run_promotion(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    apply: bool = True,
    llm: Any = None,
    flags_snapshot: Any = None,
    max_knowledge: int = DEFAULT_MAX_KNOWLEDGE_PER_RUN,
    max_monitored: int = DEFAULT_MAX_MONITORED_PER_RUN,
    prompt_overrides: Mapping[str, str] | None = None,
) -> PromotionRunReport:
    """评测 + 晋升 + 监测（``apply=False`` ⇒ 只报数：零 LLM、零写入）。

    - ``off``（含 Kill Switch / 快照缺失 / 非法）⇒ **零调用零写入**；
    - ``shadow`` ⇒ 评测 + **只写 ``evaluation``**（影子数据）；
    - ``live`` ⇒ 评测 + 晋升（**每次都重跑评测，不信任 shadow 的旧 verdict**）+ 监测。
    """

    snapshot = _flags_snapshot_for(db, tenant_id, flags_snapshot)
    mode = resolve_knowledge_mode(snapshot)
    if mode == MODE_OFF:
        return PromotionRunReport(
            mode=MODE_OFF,
            tenant_id=str(tenant_id),
            applied=False,
            reason_codes=(REASON_MODE_OFF,),
        )

    candidates = list(
        db.execute(
            select(CorrectionKnowledge)
            .where(
                CorrectionKnowledge.tenant_id == tenant_id,
                CorrectionKnowledge.status == STATUS_CANDIDATE,
            )
            .order_by(CorrectionKnowledge.created_at.asc(), CorrectionKnowledge.id.asc())
            .limit(max(1, int(max_knowledge)))
            .with_for_update()
        )
        .scalars()
        .all()
    )

    canonical_plan = plan_canonical_knowledge(
        db, tenant_id, [row.knowledge_fingerprint for row in candidates]
    )
    duplicates_planned = sum(
        1
        for row in candidates
        if row.knowledge_fingerprint
        and canonical_plan.get(str(row.knowledge_fingerprint)) not in (None, row.id)
    )

    if not apply:
        return PromotionRunReport(
            mode=mode,
            tenant_id=str(tenant_id),
            applied=False,
            candidates_scanned=len(candidates),
            duplicates=duplicates_planned,
            reason_codes=() if candidates else (REASON_NO_CANDIDATE_KNOWLEDGE,),
        )

    evaluated = duplicates = insufficient = 0
    validated = promoted = awaiting = 0
    llm_calls = 0
    model: str | None = None
    prompt_snapshot: Mapping[str, Any] = {}
    reason_codes: list[str] = []
    failed_ids: list[uuid.UUID] = []

    for row in candidates:
        fingerprint = row.knowledge_fingerprint
        canonical_id = canonical_plan.get(str(fingerprint)) if fingerprint else None
        if canonical_id is not None and canonical_id != row.id:
            # ---- Q9b：重复行零 LLM 调用、只写 duplicate_of 事实、永不晋升 ----
            _store_evaluation(db, row, _duplicate_evaluation(row, canonical_id))
            duplicates += 1
            reason_codes.append(REASON_DUPLICATE_KNOWLEDGE)
            continue

        evaluation = evaluate_knowledge(
            db,
            tenant_id,
            row.id,
            llm=llm,
            purpose=PURPOSE_PROMOTION,
            previous_verdict=previous_verdict_of(row),
            prompt_overrides=prompt_overrides,
        )
        if evaluation is None:  # pragma: no cover - 行来自本查询，必存在
            continue
        evaluated += 1
        llm_calls += evaluation.llm_calls
        model = model or evaluation.payload.get("model")
        prompt_snapshot = prompt_snapshot or evaluation.payload.get("prompt_snapshot") or {}
        reason_codes.extend(evaluation.reason_codes)

        if evaluation.verdict == VERDICT_INSUFFICIENT:
            insufficient += 1
            reason_codes.append(REASON_INSUFFICIENT_EVIDENCE)

        target = evaluation.recommended_status
        if target is None:
            # 未通过（或证据不足）⇒ 只写 evaluation，状态原样（**绝不晋升**）
            _store_evaluation(db, row, evaluation)
            continue

        if mode != MODE_LIVE:
            # shadow：**只写 evaluation**（不落 recommended_status 对应的状态）
            _store_evaluation(db, row, evaluation)
            continue

        if str(target) == STATUS_VALIDATED:
            moved = _apply_status(db, row, STATUS_VALIDATED)
            _store_evaluation(db, row, evaluation)
            if moved:
                validated += 1
                awaiting += 1
                reason_codes.append(REASON_HIGH_RISK_REQUIRES_HUMAN_APPROVAL)
                _audit(
                    db,
                    row,
                    AUDIT_ACTION_VALIDATED,
                    actor_user_id=None,
                    metadata={
                        "status": str(row.status),
                        "requires_human_approval": True,
                    },
                )
            continue

        if _move_to_active(
            db,
            row,
            evaluation,
            actor_user_id=None,
            reason="evaluation_passed",
            publish_version=_publish_anchor(evaluation),
            audit_action=AUDIT_ACTION_PROMOTED,
        ):
            promoted += 1

    # ---- 监测：复发增长 / 超阈值 ⇒ monitored / 复评集（status == monitored） ----
    monitor_scanned = monitored_count = effective = ineffective = growth_hits = 0
    monitored_rows = list(
        db.execute(
            select(CorrectionKnowledge)
            .where(
                CorrectionKnowledge.tenant_id == tenant_id,
                CorrectionKnowledge.status.in_(REEVALUABLE_STATUSES),
            )
            .order_by(CorrectionKnowledge.updated_at.asc(), CorrectionKnowledge.id.asc())
            .limit(max(1, int(max_monitored)))
            .with_for_update()
        )
        .scalars()
        .all()
    )
    for row in monitored_rows:
        monitor_scanned += 1
        growth = recurrence_growth(row)
        if growth > 0:
            growth_hits += 1
            reason_codes.append(REASON_KNOWLEDGE_RECURRENCE_GROWTH)
            _record_recurrence_metric(db, tenant_id, row, growth)

        if str(row.status) == STATUS_MONITORED:
            # 复评集：只有 live 才复判（shadow 绝不改状态，只写 evaluation）
            evaluation = evaluate_knowledge(
                db,
                tenant_id,
                row.id,
                llm=llm,
                purpose=PURPOSE_REEVALUATION,
                previous_verdict=previous_verdict_of(row),
                prompt_overrides=prompt_overrides,
            )
            if evaluation is None:  # pragma: no cover
                continue
            llm_calls += evaluation.llm_calls
            reason_codes.extend(evaluation.reason_codes)
            target = evaluation.recommended_status
            if mode == MODE_LIVE and target == STATUS_INEFFECTIVE:
                if _apply_status(db, row, STATUS_INEFFECTIVE):
                    ineffective += 1
                    failed_ids.append(row.id)
                    reason_codes.append(REASON_KNOWLEDGE_PROMOTION_FAILURE)
                    _audit(
                        db,
                        row,
                        AUDIT_ACTION_DEMOTED,
                        actor_user_id=None,
                        metadata={
                            "status": str(row.status),
                            "verdict": evaluation.verdict,
                            "reason": "recurrence_reevaluation_worsened",
                        },
                    )
            elif mode == MODE_LIVE and target == STATUS_EFFECTIVE:
                if _apply_status(db, row, STATUS_EFFECTIVE):
                    effective += 1
            _store_evaluation(db, row, evaluation)
            continue

        if (
            growth >= MAX_UNREVIEWED_RECURRENCE
            and can_transition_knowledge(str(row.status), STATUS_MONITORED)
        ):
            if mode == MODE_LIVE and _apply_status(db, row, STATUS_MONITORED):
                monitored_count += 1
                _audit(
                    db,
                    row,
                    AUDIT_ACTION_MONITORED,
                    actor_user_id=None,
                    metadata={
                        "status": str(row.status),
                        "recurrence_growth": int(growth),
                    },
                )

    report = PromotionRunReport(
        mode=mode,
        tenant_id=str(tenant_id),
        applied=True,
        candidates_scanned=len(candidates),
        duplicates=duplicates,
        evaluated=evaluated,
        insufficient_evidence=insufficient,
        validated=validated,
        promoted=promoted,
        awaiting_approval=awaiting,
        monitored=monitored_count,
        effective=effective,
        ineffective=ineffective,
        recurrence_growth=growth_hits,
        monitor_scanned=monitor_scanned,
        llm_calls=llm_calls,
        reason_codes=tuple(
            dict.fromkeys(
                reason_codes if candidates else [*reason_codes, REASON_NO_CANDIDATE_KNOWLEDGE]
            )
        ),
        model=str(model) if model else None,
        prompt_snapshot=dict(prompt_snapshot),
    )
    _record_metrics(db, tenant_id, report, failed_knowledge_ids=failed_ids)
    return report


__all__ = [
    "AUDIT_ACTION_APPROVED",
    "AUDIT_ACTION_DEMOTED",
    "AUDIT_ACTION_MONITORED",
    "AUDIT_ACTION_PROMOTED",
    "AUDIT_ACTION_VALIDATED",
    "AUDIT_TARGET_TYPE",
    "DEFAULT_MAX_KNOWLEDGE_PER_RUN",
    "DEFAULT_MAX_MONITORED_PER_RUN",
    "FROZEN_MEMBER_COUNT_KEY",
    "MAX_UNREVIEWED_RECURRENCE",
    "PROMOTION_FACTS_KEY",
    "PROMOTION_REASON_CODES",
    "PromotionRunReport",
    "STATUS_ACTIVE",
    "STATUS_CANDIDATE",
    "STATUS_EFFECTIVE",
    "STATUS_INEFFECTIVE",
    "STATUS_MONITORED",
    "STATUS_VALIDATED",
    "approve_knowledge",
    "count_unreviewed_candidates",
    "frozen_member_count",
    "plan_canonical_knowledge",
    "previous_verdict_of",
    "recurrence_growth",
    "run_promotion",
]
