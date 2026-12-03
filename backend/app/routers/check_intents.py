"""检查项（检查意图）管理路由。

把检查项从「rule_sets.check_categories 字符串数组」升级为可治理的注册表：
列表 / 新建 / 改名 / 合并 / 启停 / 删除。规则导入发现的新检查项为 pending_review，
人工确认后才参与规则矩阵分列与执行分派。
"""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from ..auth.dependencies import AuthContext, require_permission
from ..database import get_db
from ..services import check_intent_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/check-intents", tags=["检查项管理"])


class CheckIntentOut(BaseModel):
    id: str
    name: str
    description: str | None = None
    aliases: list[str] = []
    sort_order: int = 100
    source: str
    status: str
    rule_count: int = 0
    created_at: str | None = None
    updated_at: str | None = None
    rule_set_id: str | None = None

    class Config:
        from_attributes = True


class CheckIntentCreate(BaseModel):
    """新建检查项（**不含** ``aliases``：人不可直接维护全局别名表，传了即 422）。"""

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str | None = None
    sort_order: int = 100
    status: str = "active"


class CheckIntentUpdate(BaseModel):
    """更新检查项（同样不接受 ``aliases``，传了即 422）。"""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    description: str | None = None
    sort_order: int | None = None
    status: str | None = None


class CheckIntentMergeRequest(BaseModel):
    target_id: uuid.UUID


def _to_out(row, rule_counts: dict[str, int]) -> CheckIntentOut:
    return CheckIntentOut(
        id=str(row.id),
        name=row.name,
        description=row.description,
        aliases=list(row.aliases or []),
        sort_order=row.sort_order,
        source=row.source,
        status=row.status,
        rule_count=rule_counts.get(row.name, 0),
        created_at=row.created_at.isoformat() if row.created_at else None,
        updated_at=row.updated_at.isoformat() if row.updated_at else None,
        rule_set_id=str(row.rule_set_id) if getattr(row, "rule_set_id", None) else None,
    )


@router.get("", response_model=list[CheckIntentOut])
def list_check_intents(
    rule_set_id: uuid.UUID = Query(..., description="当前规则集；成员与状态按此隔离"),
    status: str | None = Query(
        default=None, description="按状态过滤：active / pending_review / rejected"
    ),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> list[CheckIntentOut]:
    """列出检查项注册表（含每个检查项被多少条规则使用）。"""
    try:
        rows = check_intent_service.list_intents(
            db, ctx.tenant.id, status=status, rule_set_id=rule_set_id
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    counts = check_intent_service.count_rules_by_intent(db, ctx.tenant.id, rule_set_id)
    return [_to_out(row, counts) for row in rows]


@router.post("", response_model=CheckIntentOut, status_code=201)
def create_check_intent(
    payload: CheckIntentCreate,
    rule_set_id: uuid.UUID = Query(...),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> CheckIntentOut:
    """手动新建检查项。"""
    try:
        row = check_intent_service.create_intent(
            db,
            ctx.tenant.id,
            name=payload.name,
            description=payload.description,
            sort_order=payload.sort_order,
            status=payload.status,
            rule_set_id=rule_set_id,
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    counts = check_intent_service.count_rules_by_intent(
        db, ctx.tenant.id, rule_set_id
    )
    return _to_out(row, counts)


@router.put("/{intent_id}", response_model=CheckIntentOut)
def update_check_intent(
    intent_id: uuid.UUID,
    payload: CheckIntentUpdate,
    rule_set_id: uuid.UUID = Query(...),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> CheckIntentOut:
    """更新检查项（改名会同步改写存量规则的引用；别名用于后续导入写时归一）。"""
    try:
        row = check_intent_service.update_intent(
            db,
            ctx.tenant.id,
            intent_id,
            name=payload.name,
            description=payload.description,
            sort_order=payload.sort_order,
            status=payload.status,
            rule_set_id=rule_set_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if row is None:
        raise HTTPException(status_code=404, detail="检查项不存在")
    counts = check_intent_service.count_rules_by_intent(
        db, ctx.tenant.id, rule_set_id
    )
    return _to_out(row, counts)


@router.post("/{intent_id}/merge", response_model=CheckIntentOut)
def merge_check_intent(
    intent_id: uuid.UUID,
    payload: CheckIntentMergeRequest,
    rule_set_id: uuid.UUID = Query(...),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> CheckIntentOut:
    """把本检查项合并进目标检查项。

    E2.6 起这是**人工裁决路径**：动作写成 Resolution（``ontology_candidates`` 收据），
    由服务经唯一写入器 ``apply_alias_mutation`` 生成别名数据变更；
    请求体不接收裸别名清单（``aliases`` 传入即 422）。
    """
    try:
        row = check_intent_service.merge_intent(
            db,
            ctx.tenant.id,
            intent_id,
            payload.target_id,
            rule_set_id=rule_set_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if row is None:
        raise HTTPException(status_code=404, detail="检查项不存在")
    counts = check_intent_service.count_rules_by_intent(
        db, ctx.tenant.id, rule_set_id
    )
    return _to_out(row, counts)


@router.delete("/{intent_id}")
def delete_check_intent(
    intent_id: uuid.UUID,
    rule_set_id: uuid.UUID = Query(...),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> dict:
    """删除检查项（仍被规则引用时拒绝，需先改名或合并）。"""
    try:
        ok = check_intent_service.delete_intent(
            db, ctx.tenant.id, intent_id, rule_set_id=rule_set_id
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not ok:
        raise HTTPException(status_code=404, detail="检查项不存在")
    return {"success": True}
