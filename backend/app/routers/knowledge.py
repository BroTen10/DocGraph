# -*- coding: utf-8 -*-
"""修正知识读/写路由（Task E7.4 C2，Lead Q9 裁决）。

四个端点：

- ``GET  /api/knowledge``：知识行列表 + **9 值** ``counts_by_status`` + 档位；
- ``GET  /api/knowledge/lifecycle``：按**实例**（``subject_type`` + ``subject_id``）读修正事件、
  捕获态与归属知识（步骤④ 的唯一服务端读面）；
- ``POST /api/knowledge/{id}/approve``：人工批准（``rules.manage``，``rationale`` 必填）；
  六门未全绿 ⇒ 409 ``promotion_gate_failed``（判据 = ``knowledge_evaluator.gates_all_ok``）；
- ``POST /api/knowledge/{id}/retire``：退役/否决（委派 ``retire_knowledge_candidate``）。

**模式闸门**（复用既有 ``learning.knowledge_promotion_v2_mode``，**零新 mode 键**）：

- ``off`` ⇒ **503 + ``knowledge_disabled``**，且**零行读**（闸门先于任何查询）；
- ``shadow`` ⇒ GET 200 且响应带 ``shadow: true``；**写端点 409 且零状态变更**；
- ``live`` ⇒ 可写。

**前端必须从响应读 ``mode``**（照 E6.4 ``defect-summary.mode`` 先例）⇒ 本路由的
四个响应**都**带 ``mode`` 与 ``shadow``，前端**禁止自算**档位（否则新增第二条真源）。

权限：读 ``rules.view``，写 ``rules.manage``（与本体候选 / 规则生命周期 / 收件箱同一批人）。
"""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from ..auth.dependencies import AuthContext, require_permission
from ..database import get_db
from ..schemas.knowledge import (
    KnowledgeApproveRequest,
    KnowledgeLifecycleResponse,
    KnowledgeListResponse,
    KnowledgeMutationResponse,
    KnowledgeRetireRequest,
    KnowledgeRowOut,
)
from ..services import knowledge_read_service as krs

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/knowledge", tags=["修正知识"])


def _gate(db: Session, ctx: AuthContext) -> str:
    """模式闸门（**先于任何源读**）：``off`` ⇒ 503 + ``knowledge_disabled``。

    ``reason`` 逐字取开关解析结果（``MODE_OFF`` / ``KILL_SWITCH`` / …），一个码不足以说明
    "为什么是 off"，前端据此给不同处置、**不猜**。
    """

    mode = krs.knowledge_mode(db, ctx.tenant.id)
    if mode == "off":
        raise HTTPException(
            status_code=503,
            detail={
                "error": "knowledge_disabled",
                "reason": krs.knowledge_mode_reason(db, ctx.tenant.id),
                "message": "知识晋升开关为 off（learning.knowledge_promotion_v2_mode）：不读任何修正知识",
            },
        )
    return mode


def _write_gate(mode: str) -> None:
    if mode == "shadow":
        raise HTTPException(
            status_code=409,
            detail={
                "error": "shadow_mode_read_only",
                "message": "shadow 档只读：写端点一律拒绝且零状态变更",
            },
        )


def _row(row: object, mode: str) -> KnowledgeRowOut:
    return KnowledgeRowOut.model_validate(
        krs.knowledge_payload(row)  # type: ignore[arg-type]
    )


@router.get("", response_model=KnowledgeListResponse)
def list_knowledge(
    status: str | None = Query(default=None, description="按 9 值状态过滤；缺省全部"),
    limit: int = Query(default=krs.MAX_LIST_ITEMS, ge=1, le=krs.MAX_LIST_ITEMS),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> KnowledgeListResponse:
    """知识行只读列表（含 9 值计数；**不含**任何"已生效"字样字段）。"""

    mode = _gate(db, ctx)
    counts, total = krs.count_by_status(db, ctx.tenant.id)
    if status is not None and status not in counts:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "status_invalid",
                "message": "status 必须是 9 值状态之一",
                "allowed": sorted(counts),
            },
        )
    rows, truncated = krs.list_knowledge(db, ctx.tenant.id, status=status, limit=limit)
    return KnowledgeListResponse(
        items=[_row(row, mode) for row in rows],
        counts_by_status=counts,
        status_labels=dict(krs.KNOWLEDGE_STATUS_LABELS),
        total=total,
        truncated=truncated,
        mode=mode,
        shadow=mode == "shadow",
    )


@router.get("/lifecycle", response_model=KnowledgeLifecycleResponse)
def knowledge_lifecycle(
    subject_type: str = Query(description="rule / review_result / document_type"),
    subject_id: str = Query(description="实例标识（事件表存的是字符串，不做 UUID 强制转换）"),
    limit: int = Query(default=krs.MAX_LIFECYCLE_ENTRIES, ge=1, le=krs.MAX_LIFECYCLE_ENTRIES),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> KnowledgeLifecycleResponse:
    """按实例读"这条修正现在到哪一步了"（``captured`` 的定义在本响应里机读给出）。"""

    mode = _gate(db, ctx)
    try:
        payload = krs.load_lifecycle(
            db, ctx.tenant.id, subject_type=subject_type, subject_id=subject_id, limit=limit
        )
    except krs.KnowledgeReadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.as_detail()) from exc
    return KnowledgeLifecycleResponse.model_validate(
        {**payload, "mode": mode, "shadow": mode == "shadow"}
    )


@router.post("/{knowledge_id}/approve", response_model=KnowledgeMutationResponse)
def approve_knowledge(
    knowledge_id: uuid.UUID,
    payload: KnowledgeApproveRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> KnowledgeMutationResponse:
    """人工批准（``validated → active``）；六门未全绿 ⇒ 409 且零状态变更。"""

    mode = _gate(db, ctx)
    _write_gate(mode)
    try:
        row = krs.approve_knowledge_row(
            db,
            ctx.tenant.id,
            knowledge_id,
            approved_by=ctx.user.id,
            rationale=payload.rationale,
        )
    except krs.KnowledgeReadError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.as_detail()) from exc
    db.commit()
    db.refresh(row)
    return KnowledgeMutationResponse(
        knowledge=_row(row, mode), mode=mode, shadow=mode == "shadow"
    )


@router.post("/{knowledge_id}/retire", response_model=KnowledgeMutationResponse)
def retire_knowledge(
    knowledge_id: uuid.UUID,
    payload: KnowledgeRetireRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> KnowledgeMutationResponse:
    """退役/否决（委派既有入口；终态不可复活由状态机执法）。"""

    mode = _gate(db, ctx)
    _write_gate(mode)
    try:
        row = krs.retire_knowledge_row(
            db,
            ctx.tenant.id,
            knowledge_id,
            retired_by=ctx.user.id,
            rationale=payload.rationale,
        )
    except krs.KnowledgeReadError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=exc.as_detail()) from exc
    db.commit()
    db.refresh(row)
    return KnowledgeMutationResponse(
        knowledge=_row(row, mode), mode=mode, shadow=mode == "shadow"
    )
