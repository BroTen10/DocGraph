"""Tenant-scoped audit log API."""

from __future__ import annotations

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..auth.dependencies import AuthContext, require_permission
from ..database import get_db
from ..models import AuditLog
from ..services.doc_normalizer import doc_type_alias_sources
from ..services.ontology_resolver import (
    ALIAS_SOURCE_UNKNOWN,
    AUDIT_ACTION_ALIAS_MUTATION,
)

router = APIRouter(prefix="/api/tenant/audit-logs", tags=["tenant-audit"])


class AuditLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    actor_user_id: uuid.UUID | None
    action: str
    target_type: str | None
    target_id: uuid.UUID | None
    result: str | None
    metadata: dict
    request_id: str | None
    ip: str | None
    created_at: datetime


class AuditLogListOut(BaseModel):
    items: list[AuditLogOut]
    total: int
    offset: int
    limit: int


def _audit_metadata(row: AuditLog, alias_sources: dict[str, str] | None) -> dict:
    """审计读侧：``alias.mutation`` 的每条写入贴回**别名来源**（E8.2 I1）。

    来源取自 ``doc_normalizer.doc_type_alias_sources``：``registry``（注册表登记）/
    ``legacy_seed``（**当前仍靠遗留常量表兜底**，即 E8.4 的判据输入）；两边都查不到
    如实写 ``unknown``，绝不猜。非别名写入的行原样返回（零分叉）。
    """

    metadata = dict(row.metadata_json or {})
    if row.action != AUDIT_ACTION_ALIAS_MUTATION or alias_sources is None:
        return metadata
    added = metadata.get("added")
    if isinstance(added, dict) and added:
        metadata["alias_sources"] = {
            str(alias): str(alias_sources.get(str(alias), ALIAS_SOURCE_UNKNOWN))
            for alias in added
        }
    return metadata


@router.get("", response_model=AuditLogListOut)
def list_audit_logs(
    action: str | None = Query(default=None, max_length=128),
    actor_user_id: uuid.UUID | None = None,
    created_from: datetime | None = None,
    created_to: datetime | None = None,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    ctx: AuthContext = Depends(require_permission("audit.read")),
    db: Session = Depends(get_db),
) -> AuditLogListOut:
    assert ctx.tenant is not None
    filters = [AuditLog.tenant_id == ctx.tenant.id]
    if action:
        filters.append(AuditLog.action == action)
    if actor_user_id is not None:
        filters.append(AuditLog.actor_user_id == actor_user_id)
    if created_from is not None:
        filters.append(AuditLog.created_at >= created_from)
    if created_to is not None:
        filters.append(AuditLog.created_at <= created_to)

    total = db.execute(
        select(func.count(AuditLog.id)).where(*filters)
    ).scalar_one()
    rows = db.execute(
        select(AuditLog)
        .where(*filters)
        .order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
        .offset(offset)
        .limit(limit)
    ).scalars().all()
    # E8.2 I1：只在本次结果里真有别名写入时才算一次来源表（零别名写入 ⇒ 零额外读取）
    alias_sources: dict[str, str] | None = None
    if any(row.action == AUDIT_ACTION_ALIAS_MUTATION for row in rows):
        alias_sources = doc_type_alias_sources(db, ctx.tenant.id)
    items = [
        AuditLogOut(
            id=row.id,
            actor_user_id=row.actor_user_id,
            action=row.action,
            target_type=row.target_type,
            target_id=row.target_id,
            result=row.result,
            metadata=_audit_metadata(row, alias_sources),
            request_id=row.request_id,
            ip=row.ip,
            created_at=row.created_at,
        )
        for row in rows
    ]
    return AuditLogListOut(
        items=items,
        total=total,
        offset=offset,
        limit=limit,
    )
