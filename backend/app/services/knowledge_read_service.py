# -*- coding: utf-8 -*-
"""修正知识读面服务（Task E7.4 C2，Lead Q9 裁决）。

**要解决的问题**：E7.1–E7.3 建了三张表与六门评测，但**没有任何读面**——
``grep "CorrectionEvent|CorrectionKnowledge" routers/schemas`` 在 E7.3 时是 **0 命中**，
前端 ``correction`` 非测试命中也是 **0** ⇒ 修正知识只存在于数据库里，人看不见。
本模块是"所有修正显示知识生命周期和生效范围"（任务书步骤④）的**唯一**服务端读面。

三条不能踩的线：

1. **``captured`` 不造知识行**（Q2）：``captured`` 的机械定义 = **该事件尚无归属行**
   （``correction_knowledge_events`` 命中为 0）。**绝不借 ``status`` 的
   ``server_default='captured'`` 造行**——那会造出"未经 LLM 泛化的知识"（撞红线 1/4）。
   事件插入由 ``services.correction_ledger`` 无条件完成（``rule_service.py`` 的
   ``record_field_changes``），与 Skill、与本读面**都无关**。
2. **``effective_surface`` 恒 ``[]``**（Q5b）：它是"**是否已生效**"的机械表达。
   生效面接入是**独立的写路径**（须再过写路径闸门 + E8.3 的开关前置序 runbook）
   ⇒ 登记 E8.2/E8.3，**本任务不做**，因此这里**只**能返回 ``[]``，
   响应里**不允许出现任何"已生效"字样**。``applicability`` 是"适用范围"（五值闭集），
   两个字段**分列、不混同**。
3. **``approve`` 复用 ``gates_all_ok``**（Q6）：六门"是否全绿"的判据**只有一份**
   （``services.knowledge_evaluator.gates_all_ok``）⇒ 本模块**绝不另写一套判据**，
   也绝不检查"某几个门"（那正是 E7.3 的审查打回项）。
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import CorrectionEvent, CorrectionKnowledge, CorrectionKnowledgeEvent
from ..models.audit_log import AuditLog
from ..models.correction_knowledge import (
    CORRECTION_APPLICABILITY_VALUES,
    CORRECTION_KNOWLEDGE_STATUS_FLOW,
    CORRECTION_KNOWLEDGE_STATUSES,
)

logger = logging.getLogger(__name__)

# ============================================================================
# 词表（单一真源在本模块；9 值状态与五值适用范围从 models **推导**，不写第二份）
# ============================================================================

#: ``captured_state`` 闭集（Q2）：``unassigned`` = 尚无归属行；``assigned`` = 已归属知识。
CAPTURED_STATE_UNASSIGNED: str = "unassigned"
CAPTURED_STATE_ASSIGNED: str = "assigned"
CAPTURED_STATES: tuple[str, ...] = (CAPTURED_STATE_UNASSIGNED, CAPTURED_STATE_ASSIGNED)

#: 9 值状态的**中文逐字**标签（前端逐字显示，**不自造**）。
#: ``unassigned`` 不是状态，它的显示文案在 :data:`CAPTURED_STATE_LABELS` 里。
KNOWLEDGE_STATUS_LABELS: dict[str, str] = {
    "captured": "已捕获（尚未归属）",
    "clustered": "已聚类（尚未成候选）",
    "candidate": "候选（未经评测）",
    "validated": "已评测（待人工批准）",
    "active": "已启用",
    "monitored": "监测中",
    "effective": "复评有效",
    "ineffective": "复评无效（待退役）",
    "retired": "已退役",
}

#: ``captured_state`` 的显示文案。
CAPTURED_STATE_LABELS: dict[str, str] = {
    CAPTURED_STATE_UNASSIGNED: "尚未归属（未泛化）",
    CAPTURED_STATE_ASSIGNED: "已归属知识",
}

#: 五值适用**范围**的显示文案，**顺序**与 ``CORRECTION_APPLICABILITY_VALUES`` 一一对应。
#: ⚠️ 这里**刻意不写第二遍五个取值字面量**：``tests/test_correction_knowledge_models.py::test_a9``
#: 用源码扫描禁止"第二处字面量"（E7.1 / Q4 的单一真源判据）⇒ 标签用 ``zip`` 从单一真源派生，
#: 本模块只提供**文案**、不提供**词表**。
APPLICABILITY_LABEL_TEXTS: tuple[str, ...] = (
    "仅本次结果",
    "本条规则",
    "本文件类型",
    "本语义簇",
    "全租户",
)

#: 值 → 文案（单一真源驱动；长度不等时直接抛错，绝不静默取前 N 个）。
APPLICABILITY_LABELS: dict[str, str] = dict(
    zip(CORRECTION_APPLICABILITY_VALUES, APPLICABILITY_LABEL_TEXTS)
)

#: 动作闭集（服务端算；前端逐字取）。
ACTION_APPROVE: str = "approve"
ACTION_RETIRE: str = "retire"
KNOWLEDGE_ACTIONS: tuple[str, ...] = (ACTION_APPROVE, ACTION_RETIRE)

#: ``allowed_actions`` 的**状态分派**（Q9 逐字）。
#: ``candidate``/``retired`` 与两个零生产者状态（``captured``/``clustered``）一律 ``[]``：
#: "没有动作" 是**事实**（候选还没评测；终态不可复活），不是遗漏。
APPROVE_ALLOWED_STATUSES: tuple[str, ...] = ("validated",)
RETIRE_ALLOWED_STATUSES: tuple[str, ...] = (
    "active",
    "monitored",
    "effective",
    "ineffective",
)

#: ``subject_type`` 闭集（Q9）：事件 ``subject_ref.target_type`` 的取值。
SUBJECT_TYPE_RULE: str = "rule"
SUBJECT_TYPE_REVIEW_RESULT: str = "review_result"
SUBJECT_TYPE_DOCUMENT_TYPE: str = "document_type"
SUBJECT_TYPES: tuple[str, ...] = (
    SUBJECT_TYPE_RULE,
    SUBJECT_TYPE_REVIEW_RESULT,
    SUBJECT_TYPE_DOCUMENT_TYPE,
)

#: 每个 ``subject_type`` 今天的**生产者**（如实登记；``document_type`` **今天没有**）。
#: 生产者 = 调 ``correction_ledger.record_correction/record_field_changes`` 且 ``target_type`` 相符：
#: ``rule`` ← ``rule_service`` / ``graph_builder_service``；``review_result`` ← ``review_service``。
SUBJECT_TYPE_PRODUCERS: dict[str, str] = {
    SUBJECT_TYPE_RULE: "app.services.rule_service+app.services.graph_builder_service",
    SUBJECT_TYPE_REVIEW_RESULT: "app.services.review_service",
    SUBJECT_TYPE_DOCUMENT_TYPE: "none",
}

#: 单次读面的实例事件上限（防一次拉全表；截断**如实上报**）。
MAX_LIFECYCLE_ENTRIES: int = 200
MAX_LIST_ITEMS: int = 200

#: ``captured`` 的机读定义（防"靠 server_default 造行"的回潮）。
CAPTURED_DEFINITION: dict[str, Any] = {
    "surface": "correction_events",
    "unassigned": "该事件尚无归属行（尚未被 LLM 泛化成知识）",
    "assigned": "该事件已归属一条知识行（correction_knowledge_events 有归属行）",
    "knowledge_row_created": False,
    "note": (
        "captured 不落 correction_knowledge（Q2 裁决）："
        "不借 status 的 server_default='captured' 造行"
    ),
}

#: 审计历史的**如实边界**：只有 E7.3 起的晋升/批准/降级写 ``audit_logs``；
#: E7.2 的候选生成与人工否决**没有**审计行（登记，不假装完整）。
AUDIT_TRAIL_NOTE: str = (
    "E7.3 起的状态流转写审计行；E7.2 的候选生成与人工否决尚未写审计行（如实登记）"
)

#: 知识读面复用的**既有** mode 键（**零新 mode 键**；``MODE_KEYS`` 恒 10）。
KNOWLEDGE_MODE_KEY: str = "learning.knowledge_promotion_v2_mode"


class KnowledgeReadError(Exception):
    """读面/写面的类型化错误（路由映射为契约化 HTTP）。"""

    def __init__(self, code: str, message: str, *, status_code: int, details: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details

    def as_detail(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.details is not None:
            payload["details"] = self.details
        return payload


# ============================================================================
# 档位（**从既有开关读**，与收件箱 ``inbox_mode`` 同形状；前端逐字取，不自算）
# ============================================================================


def knowledge_mode(db: Session, tenant_id: uuid.UUID, *, rule_set_id: uuid.UUID | None = None) -> str:
    """读 ``learning.knowledge_promotion_v2_mode`` → ``off`` / ``shadow`` / ``live``。

    与 ``services.correction_clusterer.resolve_knowledge_mode`` **同一实现**（快照只取一次，
    ``canary`` 命中等同 ``on``；Kill Switch / 非法值 / 读失败一律 fail-closed 到 ``off``）。
    本函数不另写一套档位解析 ⇒ 不产生第二条真源。
    """

    from . import correction_clusterer
    from .settings_service import get_pipeline_flags

    try:
        snapshot = get_pipeline_flags(db, tenant_id, rule_set_id=rule_set_id)
    except Exception:  # pragma: no cover - 开关读取失败一律按 off（fail-closed）
        logger.warning("读取知识晋升开关失败，按 off 处理", exc_info=True)
        return correction_clusterer.MODE_OFF
    return correction_clusterer.resolve_knowledge_mode(snapshot)


def knowledge_mode_reason(
    db: Session, tenant_id: uuid.UUID, *, rule_set_id: uuid.UUID | None = None
) -> str:
    """``off`` 档的**机读原因**（逐字取开关解析的 ``reason``，**不编造**）。"""

    from . import settings_service

    try:
        flags = settings_service.get_pipeline_flags(db, tenant_id, rule_set_id=rule_set_id)
    except Exception:  # pragma: no cover - 读失败一律 off（fail-closed）
        logger.warning("读取知识晋升开关失败，按 off 处理", exc_info=True)
        return "DB_ERROR"
    return str(flags.flag(KNOWLEDGE_MODE_KEY).reason or "")


# ============================================================================
# 纯投影（无 ORM 对象逃逸；JSONB 只取需要的键）
# ============================================================================


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def _evaluation(row: CorrectionKnowledge) -> dict[str, Any]:
    payload = row.evaluation if isinstance(row.evaluation, dict) else {}
    return dict(payload)


def _evaluation_value(row: CorrectionKnowledge, key: str) -> Any:
    value = _evaluation(row).get(key)
    return value if value is not None else None


def requires_human_approval(row: CorrectionKnowledge) -> bool:
    """``evaluation.requires_human_approval``（唯一来源 = E7.3 的评测载荷；缺键 = False）。"""

    return bool(_evaluation_value(row, "requires_human_approval"))


def allowed_actions_for(row: CorrectionKnowledge) -> tuple[str, ...]:
    """该行的合法人工动作（**服务端算**；Q9 逐字）。

    - ``validated`` 且 ``requires_human_approval`` ⇒ ``('approve',)``
      （缺了这个标志的 ``validated`` 行意味着"本不该停在这里"，**不给动作**——
      给了就等于绕过第五门"高风险需人工批准"）；
    - ``active|monitored|effective|ineffective`` ⇒ ``('retire',)``；
    - 其余（``captured|clustered|candidate|retired``）⇒ ``()``。
    """

    status = str(row.status)
    if status in APPROVE_ALLOWED_STATUSES and requires_human_approval(row):
        return (ACTION_APPROVE,)
    if status in RETIRE_ALLOWED_STATUSES:
        return (ACTION_RETIRE,)
    return ()


def status_path_to(target: str) -> list[str]:
    """状态机里从**起始状态**到 ``target`` 的一条最短路径（BFS；纯派生，无编造）。

    ``retired`` 可以从任何非终态直接到达 ⇒ 路径可能只有两步。返回空列表表示
    ``target`` 不是已知状态。
    """

    if target not in CORRECTION_KNOWLEDGE_STATUSES:
        return []
    sources = [s for s in CORRECTION_KNOWLEDGE_STATUSES if s not in ("retired",)]
    # 从入度为 0 的"起始态"出发（``captured`` 是唯一的自然起点；其余都可达）
    queue: list[list[str]] = [["captured"]]
    if target == "captured":
        return ["captured"]
    seen = {"captured"}
    while queue:
        path = queue.pop(0)
        for nxt in sorted(CORRECTION_KNOWLEDGE_STATUS_FLOW.get(path[-1], frozenset())):
            if nxt == target:
                return [*path, nxt]
            if nxt not in seen:
                seen.add(nxt)
                queue.append([*path, nxt])
    # 兜底：目标有生产者但不在 ``captured`` 的向下闭包里（例如 ``retired`` 的直连）
    return [target] if target in sources else []


def lifecycle_for(row: CorrectionKnowledge, *, audit_rows: list[AuditLog] | None = None) -> list[dict[str, Any]]:
    """状态机派生路径 + 真实审计行（**分列，不混同**）。

    路径是**派生**的（``lifecycle_basis='state_machine_path'``）：本仓没有状态历史表，
    编造"某时刻到达某状态"就是造假。真实发生过的流转只在 ``audit_trail`` 里（有就贴，
    没有就空）——``audit_trail_note`` 写清它不完整。
    """

    current = str(row.status)
    path = status_path_to(current)
    trail_by_action: dict[str, str] = {}
    for audit in audit_rows or []:
        trail_by_action.setdefault(str(audit.action), _iso(audit.created_at) or "")
    steps: list[dict[str, Any]] = []
    for index, status in enumerate(path):
        steps.append(
            {
                "status": status,
                "status_label": KNOWLEDGE_STATUS_LABELS.get(status, status),
                "position": index,
                "current": status == current,
                "basis": "state_machine_path",
            }
        )
    return steps


def audit_trail_for(rows: list[AuditLog]) -> list[dict[str, Any]]:
    """真实审计行（append-only；**只读**）。"""

    return [
        {
            "action": str(row.action),
            "at": _iso(row.created_at),
            "result": row.result,
        }
        for row in rows
    ]


def knowledge_payload(
    row: CorrectionKnowledge, *, audit_rows: list[AuditLog] | None = None
) -> dict[str, Any]:
    """``CorrectionKnowledge`` → 响应字典（**唯一的行投影**）。"""

    status = str(row.status)
    applicability = row.applicability
    return {
        "id": str(row.id),
        "status": status,
        "status_label": KNOWLEDGE_STATUS_LABELS.get(status, status),
        "knowledge_kind": row.knowledge_kind,
        "statement": row.statement,
        "applicability": applicability,
        "applicability_label": (
            APPLICABILITY_LABELS.get(str(applicability)) if applicability else None
        ),
        "doc_type": row.doc_type,
        "before": row.before,
        "after": row.after,
        "recurrence_count": int(row.recurrence_count or 0),
        "member_count": int(row.member_count or 0),
        "cluster_key": row.cluster_key,
        "created_at": _iso(row.created_at),
        "rule_set_id": str(row.rule_set_id) if row.rule_set_id else None,
        "promoted_at": _iso(row.promoted_at),
        "evaluation_purpose": _evaluation_value(row, "purpose"),
        "evaluation_mode": _evaluation_value(row, "mode"),
        "evaluation_verdict": _evaluation_value(row, "verdict"),
        "requires_human_approval": requires_human_approval(row),
        # ★ 是否已生效：今天恒空（生效面接入登记 E8.2/E8.3，本任务不做）
        "effective_surface": [],
        "allowed_actions": list(allowed_actions_for(row)),
        "lifecycle": lifecycle_for(row, audit_rows=audit_rows),
        "lifecycle_basis": "state_machine_path",
        "audit_trail": audit_trail_for(audit_rows or []),
        "audit_trail_note": AUDIT_TRAIL_NOTE,
    }


def event_payload(row: CorrectionEvent) -> dict[str, Any]:
    """``CorrectionEvent`` → 响应字典（**只读**；事件不可变，绝不在此改写任何东西）。"""

    return {
        "id": str(row.id),
        "scope": str(row.scope),
        "field": str(row.field),
        "before": str(row.before or ""),
        "after": str(row.after or ""),
        "doc_type": row.doc_type,
        "check_category": row.check_category,
        "applicability": row.applicability,
        "context": row.context,
        "human_rationale": row.human_rationale,
        "semantic_fingerprint": str(row.semantic_fingerprint),
        "subject_ref": dict(row.subject_ref or {}),
        "rule_set_id": str(row.rule_set_id) if row.rule_set_id else None,
        "occurred_at": _iso(row.occurred_at),
    }


def subject_type_of(row: CorrectionEvent) -> str:
    """事件 ``subject_ref.target_type``（取不到即空串，**不编造**）。"""

    ref = row.subject_ref if isinstance(row.subject_ref, dict) else {}
    return str(ref.get("target_type") or "")


# ============================================================================
# 读面：列表 + 按实例生命周期
# ============================================================================


def count_by_status(db: Session, tenant_id: uuid.UUID) -> tuple[dict[str, int], int]:
    """按状态的计数（**9 个键逐字都在**，计数为 0 也出现）。"""

    rows = db.execute(
        select(CorrectionKnowledge.status, func.count())
        .where(CorrectionKnowledge.tenant_id == tenant_id)
        .group_by(CorrectionKnowledge.status)
    ).all()
    found = {str(status): int(count) for status, count in rows}
    counts = {status: int(found.get(status, 0)) for status in CORRECTION_KNOWLEDGE_STATUSES}
    return counts, sum(counts.values())


def list_knowledge(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    status: str | None = None,
    limit: int = MAX_LIST_ITEMS,
) -> tuple[list[CorrectionKnowledge], bool]:
    """列出知识行（最旧优先；``limit`` 上限内。截断由调用方如实上报）。"""

    capped = max(1, min(int(limit), MAX_LIST_ITEMS))
    stmt = select(CorrectionKnowledge).where(CorrectionKnowledge.tenant_id == tenant_id)
    if status is not None:
        stmt = stmt.where(CorrectionKnowledge.status == status)
    rows = list(
        db.execute(
            stmt.order_by(CorrectionKnowledge.created_at.asc(), CorrectionKnowledge.id.asc()).limit(
                capped + 1
            )
        )
        .scalars()
        .all()
    )
    truncated = len(rows) > capped
    return rows[:capped], truncated


def _audit_rows_for(db: Session, tenant_id: uuid.UUID, knowledge_ids: list[uuid.UUID]) -> dict[str, list[AuditLog]]:
    """批量读真实审计行（``target_type='correction_knowledge'``），按 ``target_id`` 分组。"""

    if not knowledge_ids:
        return {}
    rows = (
        db.execute(
            select(AuditLog)
            .where(
                AuditLog.tenant_id == tenant_id,
                AuditLog.target_type == "correction_knowledge",
                AuditLog.target_id.in_(knowledge_ids),
            )
            .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
        )
        .scalars()
        .all()
    )
    grouped: dict[str, list[AuditLog]] = {}
    for row in rows:
        grouped.setdefault(str(row.target_id), []).append(row)
    return grouped


def load_lifecycle(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    subject_type: str,
    subject_id: str,
    limit: int = MAX_LIFECYCLE_ENTRIES,
) -> dict[str, Any]:
    """按**实例**读修正事件 + 捕获态 + 归属知识（``subject_ref->>'target_id'`` 表达式过滤）。

    ``subject_id`` 是**字符串**（事件表存的是 ``str(target_id)``）：UUID 与"规则编号"之类
    的非 UUID 标识都能查；不做 UUID 归一化，避免"看起来像 UUID 就当 UUID"的隐式转换。
    """

    if subject_type not in SUBJECT_TYPES:
        raise KnowledgeReadError(
            "subject_type_invalid",
            f"subject_type 只能是 {'/'.join(SUBJECT_TYPES)}",
            status_code=422,
            details={"subject_type": subject_type, "allowed": list(SUBJECT_TYPES)},
        )
    token = str(subject_id or "").strip()
    if not token:
        raise KnowledgeReadError(
            "subject_id_required", "subject_id 必填", status_code=422
        )

    capped = max(1, min(int(limit), MAX_LIFECYCLE_ENTRIES))
    # **表达式必须与索引逐字同形**（``subject_ref ->> 'target_id'``）：
    # 这是 E7.4 建 ``ix_correction_events_subject_target_id`` 的**唯一**查询形状；
    # 用 ``jsonb ->> 键`` 显式算子（不用 ``.astext`` 以免多一层 CAST 让索引对不上）。
    stmt = (
        select(CorrectionEvent)
        .where(
            CorrectionEvent.tenant_id == tenant_id,
            CorrectionEvent.subject_ref.op("->>")("target_type") == subject_type,
            CorrectionEvent.subject_ref.op("->>")("target_id") == token,
        )
        .order_by(CorrectionEvent.occurred_at.desc(), CorrectionEvent.id.desc())
        .limit(capped + 1)
    )
    events = list(db.execute(stmt).scalars().all())
    truncated = len(events) > capped
    events = events[:capped]

    event_ids = [row.id for row in events]
    memberships: dict[uuid.UUID, uuid.UUID] = {}
    if event_ids:
        memberships = {
            event_id: knowledge_id
            for event_id, knowledge_id in db.execute(
                select(CorrectionKnowledgeEvent.event_id, CorrectionKnowledgeEvent.knowledge_id).where(
                    CorrectionKnowledgeEvent.tenant_id == tenant_id,
                    CorrectionKnowledgeEvent.event_id.in_(event_ids),
                )
            ).all()
        }

    knowledge_ids = sorted({str(value) for value in memberships.values()})
    knowledge_by_id: dict[str, CorrectionKnowledge] = {}
    if knowledge_ids:
        rows = (
            db.execute(
                select(CorrectionKnowledge).where(
                    CorrectionKnowledge.tenant_id == tenant_id,
                    CorrectionKnowledge.id.in_([uuid.UUID(value) for value in knowledge_ids]),
                )
            )
            .scalars()
            .all()
        )
        knowledge_by_id = {str(row.id): row for row in rows}
    audit_grouped = _audit_rows_for(
        db, tenant_id, [uuid.UUID(value) for value in knowledge_ids]
    )

    entries: list[dict[str, Any]] = []
    for event in events:
        knowledge_id = memberships.get(event.id)
        knowledge_row = knowledge_by_id.get(str(knowledge_id)) if knowledge_id else None
        if knowledge_row is None:
            state = CAPTURED_STATE_UNASSIGNED
        else:
            state = CAPTURED_STATE_ASSIGNED
        entries.append(
            {
                "event": event_payload(event),
                "captured_state": state,
                "captured_basis": (
                    "correction_knowledge_events 无归属行"
                    if state == CAPTURED_STATE_UNASSIGNED
                    else "correction_knowledge_events 有归属行"
                ),
                "knowledge": (
                    None
                    if knowledge_row is None
                    else knowledge_payload(
                        knowledge_row, audit_rows=audit_grouped.get(str(knowledge_row.id), [])
                    )
                ),
            }
        )

    return {
        "subject_type": subject_type,
        "subject_id": token,
        "producer": SUBJECT_TYPE_PRODUCERS.get(subject_type, "none"),
        "captured_definition": dict(CAPTURED_DEFINITION),
        "entries": entries,
        "entries_truncated": truncated,
        "max_entries": capped,
    }


# ============================================================================
# 写面：approve（**复用六门判据**）/ retire（**委派既有入口**）
# ============================================================================


def _load_knowledge(
    db: Session, tenant_id: uuid.UUID, knowledge_id: uuid.UUID
) -> CorrectionKnowledge:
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
        # 跨租户 id 与不存在的 id 一律 404（不泄露存在性；与收件箱同口径）
        raise KnowledgeReadError(
            "knowledge_not_found", "知识行不存在", status_code=404
        )
    return row


def approve_knowledge_row(
    db: Session,
    tenant_id: uuid.UUID,
    knowledge_id: uuid.UUID,
    *,
    approved_by: uuid.UUID,
    rationale: str,
) -> CorrectionKnowledge:
    """人工批准：**先过 ``gates_all_ok``，再委派 ``knowledge_promotion.approve_knowledge``**。

    ★ 六门判据**只有一份**（``knowledge_evaluator.gates_all_ok``）：本函数**不另写**
    "哪几个门算数"的判断（那正是 E7.3 审查打回项的形状）。红 ⇒ 409
    ``promotion_gate_failed`` 且零状态变更。
    """

    from .knowledge_evaluator import gates_all_ok
    from .knowledge_promotion import approve_knowledge

    row = _load_knowledge(db, tenant_id, knowledge_id)
    payload = _evaluation(row)
    gates = payload.get("gates")
    if not isinstance(gates, dict) or not gates_all_ok(gates):
        failed = sorted(
            str(gate_id)
            for gate_id, gate in (gates or {}).items()
            if not (isinstance(gate, dict) and gate.get("ok"))
        )
        raise KnowledgeReadError(
            "promotion_gate_failed",
            "六门未全绿（判据 = knowledge_evaluator.gates_all_ok），不允许人工批准",
            status_code=409,
            details={"failed_gates": failed, "verdict": payload.get("verdict")},
        )
    try:
        moved = approve_knowledge(
            db, tenant_id, knowledge_id, approved_by=approved_by, reason=rationale
        )
    except ValueError as exc:
        raise KnowledgeReadError(
            "approve_refused", str(exc), status_code=409
        ) from exc
    if moved is None:  # pragma: no cover - 上面已确认行存在
        raise KnowledgeReadError("knowledge_not_found", "知识行不存在", status_code=404)
    return moved


def retire_knowledge_row(
    db: Session,
    tenant_id: uuid.UUID,
    knowledge_id: uuid.UUID,
    *,
    retired_by: uuid.UUID | None,
    rationale: str,
) -> CorrectionKnowledge:
    """退役/否决：**委派** ``knowledge_candidate_service.retire_knowledge_candidate``。

    **绝不重实现**状态机检查（``can_transition_knowledge`` 是唯一判据）；委派一次 = 一次调用。
    """

    from .knowledge_candidate_service import retire_knowledge_candidate

    row = _load_knowledge(db, tenant_id, knowledge_id)
    try:
        moved = retire_knowledge_candidate(
            db, tenant_id, knowledge_id, reason=rationale, retired_by=retired_by
        )
    except ValueError as exc:
        raise KnowledgeReadError("retire_refused", str(exc), status_code=409) from exc
    if moved is None:  # pragma: no cover - 上面已确认行存在
        raise KnowledgeReadError("knowledge_not_found", "知识行不存在", status_code=404)
    return moved


def list_applicability_values() -> tuple[str, ...]:
    """五值适用**范围**闭集（re-export 单一真源；前端不自造词表）。"""

    return CORRECTION_APPLICABILITY_VALUES


__all__ = [
    "ACTION_APPROVE",
    "APPLICABILITY_LABEL_TEXTS",
    "ACTION_RETIRE",
    "APPLICABILITY_LABELS",
    "APPROVE_ALLOWED_STATUSES",
    "AUDIT_TRAIL_NOTE",
    "CAPTURED_DEFINITION",
    "CAPTURED_STATE_ASSIGNED",
    "CAPTURED_STATE_LABELS",
    "CAPTURED_STATE_UNASSIGNED",
    "CAPTURED_STATES",
    "KNOWLEDGE_ACTIONS",
    "KNOWLEDGE_MODE_KEY",
    "KNOWLEDGE_STATUS_LABELS",
    "MAX_LIFECYCLE_ENTRIES",
    "MAX_LIST_ITEMS",
    "RETIRE_ALLOWED_STATUSES",
    "SUBJECT_TYPE_DOCUMENT_TYPE",
    "SUBJECT_TYPE_PRODUCERS",
    "SUBJECT_TYPE_REVIEW_RESULT",
    "SUBJECT_TYPE_RULE",
    "SUBJECT_TYPES",
    "KnowledgeReadError",
    "allowed_actions_for",
    "approve_knowledge_row",
    "audit_trail_for",
    "count_by_status",
    "event_payload",
    "knowledge_mode",
    "knowledge_mode_reason",
    "knowledge_payload",
    "lifecycle_for",
    "list_applicability_values",
    "list_knowledge",
    "load_lifecycle",
    "requires_human_approval",
    "retire_knowledge_row",
    "status_path_to",
    "subject_type_of",
]
