"""系统设置路由（批次 11）。

- GET  /api/settings            全部设置（提示词 + 运行参数）
- PUT  /api/settings            批量更新（value=None 表示重置回默认）
- POST /api/settings/optimize-prompt  LLM 优化单个提示词（返回建议，不落库）
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..auth.dependencies import AuthContext, require_permission
from ..database import get_db
from ..services import settings_service

router = APIRouter(prefix="/api/settings", tags=["系统设置"])


class SettingItem(BaseModel):
    key: str
    value: object | None = None


class SettingsUpdateRequest(BaseModel):
    items: list[SettingItem] = Field(default_factory=list)


class OptimizePromptRequest(BaseModel):
    key: str
    current: str
    instruction: str = ""


@router.get("")
def list_settings(
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("settings.read")),
) -> dict:
    """返回全部可配置项（含内置默认值与 DB 覆盖值）。"""
    if ctx.tenant is None:
        raise HTTPException(status_code=403, detail="租户上下文不存在")
    return {"settings": settings_service.get_all_settings(db, ctx.tenant.id)}


@router.put("")
def update_settings(
    payload: SettingsUpdateRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("settings.update")),
) -> dict:
    """批量更新；value 为 null 表示重置回默认。

    新增 kind（mode/list）走写入端闸门：被拒收的项不落库，随 ``rejected`` 返回
    （旧客户端可以忽略该键，``settings`` 的语义不变）。
    """
    if ctx.tenant is None:
        raise HTTPException(status_code=403, detail="租户上下文不存在")
    items = [{"key": it.key, "value": it.value} for it in payload.items]
    result = settings_service.update_settings_with_report(
        db,
        ctx.tenant.id,
        items,
        actor_user_id=ctx.user.id,
    )
    return {
        "settings": result.settings,
        "rejected": [
            {
                "key": item.key,
                "reason": item.reason,
                "value_preview": item.value_preview,
            }
            for item in result.rejected
        ],
    }


@router.post("/optimize-prompt")
def optimize_prompt(
    payload: OptimizePromptRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("settings.update")),
) -> dict:
    """LLM 生成提示词优化建议（不直接应用）。"""
    return settings_service.optimize_prompt(
        db,
        payload.key,
        payload.current,
        payload.instruction,
    )
