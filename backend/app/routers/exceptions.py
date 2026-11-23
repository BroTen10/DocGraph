# -*- coding: utf-8 -*-
"""统一例外收件箱路由（Task E6.1 C3）。

七个端点：列表 / 详情 / 簇 / 处置 / 批量处置 / 重验 / 审计历史。

- **模式闸门**：``exceptions.inbox_v2_mode`` —— ``off`` ⇒ 503 且**零源读**；
  ``shadow`` ⇒ GET 正常（响应带 ``shadow: true``）+ **写端点 409 且零源写入**；``on`` ⇒ 全功能。
- **多租户**：一切查询以 ``ctx.tenant.id`` 收敛；跨租户 id ⇒ **404**（不泄露存在性）。
- **权限**：读 ``rules.view``，写 ``rules.manage``（与本体候选 / 规则生命周期同一批人）。
- 路由声明顺序：``/clusters`` **必须**在 ``/{work_item_id}`` 之前（否则被吞）。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder
from sqlalchemy.orm import Session

from ..auth.dependencies import AuthContext, require_permission
from ..database import get_db
from ..schemas.exception_inbox import (
    AuditHistoryResponse,
    BulkResolveRequest,
    ClusterOut,
    InboxDetailResponse,
    InboxListResponse,
    ResolveRequest,
    ResolveResponse,
    RevalidateRequest,
    InboxRevalidateResponse,
    SourceReportOut,
    WorkItemOut,
)
from ..services import exception_inbox_service as inbox
from ..services import rule_lifecycle_service as lcs

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/exceptions", tags=["例外收件箱"])


def _item_out(item: inbox.WorkItem) -> WorkItemOut:
    return WorkItemOut.model_validate(item.as_payload())


def _cluster_out(cluster: inbox.ClusterGroup | None) -> ClusterOut | None:
    return None if cluster is None else ClusterOut.model_validate(cluster.as_payload())


def _reports(snapshot: inbox.InboxSnapshot) -> list[SourceReportOut]:
    return [SourceReportOut.model_validate(report.as_payload()) for report in snapshot.sources]


def _gate(db: Session, ctx: AuthContext) -> str:
    """模式闸门（**先于任何源读**）。

    503 必须带 ``reason``（E6.3 C3）：``inbox_disabled`` 一个码不足以区分"整档关闭"与
    "某规则集把该档关了"（``rule_set_id`` 维度）——前端据此给不同处置，**不猜**。
    """

    mode = inbox.inbox_mode(db, ctx.tenant.id)
    if mode == "off":
        raise HTTPException(
            status_code=503,
            detail={
                "error": "inbox_disabled",
                "reason": inbox.inbox_mode_reason(db, ctx.tenant.id),
                "message": "收件箱开关为 off（exceptions.inbox_v2_mode）：不读任何来源",
            },
        )
    return mode


def _write_gate(mode: str) -> None:
    if mode == "shadow":
        raise HTTPException(
            status_code=409,
            detail={
                "error": "shadow_mode_read_only",
                "message": "shadow 档只读：写端点一律拒绝且零源写入",
            },
        )


def _fail(db: Session, exc: Exception) -> HTTPException:
    """把委派通道的异常映射为契约化 HTTP 错误（绝不吞掉原因）。"""

    if isinstance(exc, inbox.InboxError):
        # 收件箱自己的类型化错误：status_code 是它的契约面（404 / 409 / 422 / 503）
        return HTTPException(status_code=exc.status_code, detail=exc.as_detail())
    code = str(getattr(exc, "code", "") or type(exc).__name__)
    # **只认显式声明的服务层契约错误**（复审阻塞项：别让"服务层声明的建议状态"变成
    # 任意异常都能用的通用后门）：``field_binding_service.BindingResolutionError`` 用
    # 422 表达"引擎无法兑现的适用范围"、404 表达"归属行不存在"、409 表达"无可撤销"。
    # 其余异常一律走下面的既有映射，**不放宽**。
    from ..services import field_binding_service as fbs

    if isinstance(exc, fbs.BindingResolutionError):
        payload: dict[str, Any] = {"error": code, "message": str(exc)}
        if exc.details:
            payload["details"] = dict(exc.details)
        return HTTPException(status_code=exc.status_code, detail=payload)
    if isinstance(exc, (lcs.LifecycleEntityNotFound, LookupError)):
        return HTTPException(status_code=404, detail={"error": code, "message": str(exc)})
    if isinstance(
        exc,
        (lcs.LifecycleValidationError, lcs.IllegalStateTransition, lcs.ConcurrentStateChange),
    ):
        return HTTPException(status_code=409, detail={"error": code, "message": str(exc)})
    if isinstance(exc, ValueError):
        return HTTPException(status_code=409, detail={"error": code, "message": str(exc)})
    logger.warning("收件箱写路径失败: %s", exc, exc_info=True)
    return HTTPException(status_code=502, detail={"error": "inbox_write_failed", "message": str(exc)[:200]})


def _payload_of(payload: ResolveRequest) -> dict[str, Any]:
    """只把**给了值**的源侧参数透传（缺省不覆盖服务端推导）。"""

    body: dict[str, Any] = {
        "rationale": dict(payload.rationale),
        "patch": dict(payload.patch),
        "validation": dict(payload.validation),
        "update_has_stamp": bool(payload.update_has_stamp),
    }
    for key in (
        "source_ref",
        "fields",
        "verdict",
        "reason_code",
        "canonical",
        "rule_field",
        "scope",
        "expires_at",
        # Task E6.5（R1）：人工改判的适用范围随 ``manual_ast_patch`` 透传到
        # ``review_service.update_result_status``，绝不在这里被静默丢掉。
        "applicability",
    ):
        value = getattr(payload, key)
        if value is not None:
            body[key] = value
    if payload.has_stamp is not None:
        body["has_stamp"] = payload.has_stamp
    return body


@router.get("/inbox", response_model=InboxListResponse)
def list_work_items(
    source: str | None = Query(default=None, description="八值闭集（可按来源过滤）"),
    reason_code: str | None = Query(default=None, max_length=48),
    cluster_key: str | None = Query(default=None, max_length=64),
    blocking: bool | None = Query(default=None),
    limit: int = Query(default=inbox.DEFAULT_PAGE_SIZE, ge=1, le=inbox.MAX_PAGE_SIZE),
    cursor: str | None = Query(default=None, description="翻页游标（含 snapshot_at ⇒ 不受新插入影响）"),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> InboxListResponse:
    """列出统一 Work Item（**只读聚合**；每源 top-K，截断如实上报）。"""

    mode = _gate(db, ctx)
    if source is not None and source not in inbox.WORK_ITEM_SOURCES:
        raise HTTPException(
            status_code=422,
            detail={"error": "source_unknown", "message": f"source 闭集：{list(inbox.WORK_ITEM_SOURCES)}"},
        )
    snapshot_at = None
    last_key = None
    if cursor:
        try:
            snapshot_at, last_key = inbox.decode_cursor(cursor)
        except inbox.InboxError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.as_detail()) from exc
    snapshot = inbox.project_work_items(
        db, tenant_id=ctx.tenant.id, snapshot_at=snapshot_at, mode=mode
    )
    items = list(snapshot.items)
    if source is not None:
        items = [item for item in items if item.source == source]
    if reason_code:
        items = [item for item in items if item.reason_code == reason_code]
    if cluster_key:
        items = [item for item in items if item.cluster_key == cluster_key]
    if blocking is not None:
        items = [item for item in items if bool(item.blocking) == bool(blocking)]
    if last_key is not None:
        items = [
            item
            for item in items
            if inbox.sort_tuple_of(item) > last_key
        ]
    page = items[: int(limit)]
    next_cursor = (
        inbox.encode_cursor(page[-1].as_payload(), snapshot.snapshot_at)
        if len(items) > len(page) and page
        else None
    )
    clusters = [group for group in snapshot.clusters]
    if source is not None or cluster_key or reason_code or blocking is not None:
        kept = {item.cluster_key for item in items}
        clusters = [group for group in clusters if group.cluster_key in kept]
    return InboxListResponse(
        items=[_item_out(item) for item in page],
        clusters=[ClusterOut.model_validate(group.as_payload()) for group in clusters],
        sources=_reports(snapshot),
        counts_exact=snapshot.counts_exact,
        truncated_sources=list(snapshot.truncated_sources),
        total_projected=len(snapshot.items),
        next_cursor=next_cursor,
        snapshot_at=snapshot.snapshot_at.isoformat(),
        generated_at=snapshot.generated_at.isoformat(),
        mode=mode,
        shadow=mode == "shadow",
        notes=[
            "counts_exact=false：纯投影无法跨源精确计数/分页（每源 top-K=200）",
            "sources[] 里的 unavailable/no_producer 是**如实上报**，不是空集合的同义词",
            # F⑦（登记不改，Lead 已裁决）：E5.1 的 plan.stats.planner.findings.skipped
            # （legacy_v0 无 run ⇒ 不写 Finding 行）在收件箱完全不可见。
            "未投影：plan.stats.planner.findings.skipped（legacy_v0 无编译 run，"
            "无行身份 ⇒ 不伪造条目；登记给后续任务，另立 source 值）",
        ],
    )


@router.get("/inbox/clusters", response_model=list[ClusterOut])
def list_clusters(
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> list[ClusterOut]:
    """按簇列出"一次决策"单元（**必须先于 ``/{work_item_id}`` 声明**）。"""

    mode = _gate(db, ctx)
    snapshot = inbox.project_work_items(db, tenant_id=ctx.tenant.id, mode=mode)
    return [ClusterOut.model_validate(group.as_payload()) for group in snapshot.clusters]


@router.post("/inbox/bulk-resolve", response_model=ResolveResponse)
def bulk_resolve(
    payload: BulkResolveRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> ResolveResponse:
    """整簇一次决策：**前置校验先于任何写入**（任一不符 ⇒ 409 且零写入）。"""

    mode = _gate(db, ctx)
    _write_gate(mode)
    try:
        outcome = inbox.bulk_resolve_work_items(
            db,
            tenant_id=ctx.tenant.id,
            work_item_ids=list(payload.work_item_ids),
            action=payload.action,
            payload={**dict(payload.payload), "rationale": dict(payload.rationale)},
            actor_user_id=ctx.user.id,
            resolver_id=_resolver_id(ctx),
            bulk_mode=payload.bulk_mode,
            resolver_type="human",
            mode=mode,
        )
    except Exception as exc:  # noqa: BLE001 - 统一映射
        db.rollback()
        raise _fail(db, exc) from exc
    db.commit()
    body = outcome.as_payload()
    return ResolveResponse(shadow=False, **body)


@router.get("/inbox/{work_item_id}", response_model=InboxDetailResponse)
def get_work_item(
    work_item_id: str,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> InboxDetailResponse:
    """单条详情（**重新投影**，与列表同判据；不存在 ⇒ 404）。"""

    mode = _gate(db, ctx)
    try:
        item, snapshot = inbox.load_work_item(
            db, tenant_id=ctx.tenant.id, work_item_id_value=work_item_id, mode=mode
        )
    except inbox.InboxError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.as_detail()) from exc
    group = snapshot.cluster_of(item)
    return InboxDetailResponse(
        item=_item_out(item),
        cluster=_cluster_out(group),
        cluster_size=1 if group is None else group.size,
        counts_exact=snapshot.counts_exact,
        mode=mode,
        shadow=mode == "shadow",
    )


@router.post("/inbox/{work_item_id}/resolve", response_model=ResolveResponse)
def resolve(
    work_item_id: str,
    payload: ResolveRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> ResolveResponse:
    """处置一条 Work Item（**只委派既有写通道**；③⑧ ⇒ 409 写通道挂起）。"""

    mode = _gate(db, ctx)
    _write_gate(mode)
    try:
        outcome = inbox.resolve_work_item(
            db,
            tenant_id=ctx.tenant.id,
            work_item_id_value=work_item_id,
            action=payload.action,
            payload=_payload_of(payload),
            actor_user_id=ctx.user.id,
            resolver_id=_resolver_id(ctx),
            resolver_type="human",
            mode=mode,
        )
    except Exception as exc:  # noqa: BLE001 - 统一映射
        db.rollback()
        raise _fail(db, exc) from exc
    db.commit()
    return ResolveResponse(shadow=False, **outcome.as_payload())


@router.post(
    "/inbox/{work_item_id}/revalidate",
    response_model=InboxRevalidateResponse,
    responses={
        202: {
            "model": InboxRevalidateResponse,
            "description": "rerun 已受理（结果不在本请求内，**不假装完成**）",
        }
    },
)
def revalidate(
    work_item_id: str,
    payload: RevalidateRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> dict[str, Any]:
    """三档重验：``projection``（默认零写零 LLM）/ ``deterministic``（仅①②）/
    ``rerun``（⑤⑥⑦ ⇒ **202** + 既有 ``replay_review``，不在请求内假装完成）。

    E6.3 C3：显式 ``response_model=InboxRevalidateResponse``（同一端点三种形态，字段取不到即缺席）。
    """

    mode = _gate(db, ctx)
    _write_gate(mode)
    try:
        body, status_code = inbox.revalidate_work_item(
            db,
            tenant_id=ctx.tenant.id,
            work_item_id_value=work_item_id,
            revalidate_mode=payload.mode,
            payload={"force": payload.force, "reason": payload.reason},
            actor_user_id=ctx.user.id,
            user_id=ctx.user.id,
            mode=mode,
        )
    except Exception as exc:  # noqa: BLE001 - 统一映射
        db.rollback()
        raise _fail(db, exc) from exc
    if status_code >= 400:  # pragma: no cover - 目前只返回 200/202
        db.rollback()
        raise HTTPException(status_code=status_code, detail=body)
    db.commit()
    if status_code == 200:
        return body
    # ``rerun`` ⇒ **202 Accepted**：新任务已建，结果不在本请求内
    return JSONResponse(status_code=status_code, content=jsonable_encoder(body))


@router.get("/inbox/{work_item_id}/audit-history", response_model=AuditHistoryResponse)
def audit_history(
    work_item_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> AuditHistoryResponse:
    """审计历史：统一层（``exceptions.work_item.*``）+ 来源侧既有留痕；取不到即 ``null``。"""

    mode = _gate(db, ctx)
    try:
        body = inbox.audit_history(
            db, tenant_id=ctx.tenant.id, work_item_id_value=work_item_id, limit=limit
        )
    except inbox.InboxError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.as_detail()) from exc
    return AuditHistoryResponse.model_validate(body)


def _resolver_id(ctx: AuthContext) -> str:
    return str(
        getattr(ctx.user, "email_normalized", "")
        or getattr(ctx.user, "email", "")
        or getattr(ctx.user, "id", "")
        or "human"
    )[:128]


#: 供测试与文档引用（避免魔法字符串散落）。
WORK_ITEM_ID_EXAMPLE = f"{inbox.WORK_ITEM_ID_PREFIX}:rule_finding:00000000-0000-0000-0000-000000000000"


__all__ = ["router", "WORK_ITEM_ID_EXAMPLE"]
