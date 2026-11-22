"""规则管理路由。

E6.4 / Q5–Q6：规则四轴各有独立通道，旧的批量确认标 **deprecated**：

- ``POST /api/rules/{rule_id}/accept``：轴① 接受内容（只写 ``status`` / ``confirmed_*``）；
- ``POST /api/rules/{rule_id}/execution``：轴② 启用执行（必须属于 published version）；
- ``POST /api/rules/confirm``：**deprecated**；``rules.lifecycle_v2_mode=live`` 时 409
  ``batch_confirm_retired_in_live_mode``（不再假装一次能做完四轴）。
"""

from __future__ import annotations

import logging
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.orm import Session

from ..auth.dependencies import AuthContext, require_permission
from ..database import get_db
from ..schemas.graph import GraphSnapshotOut
from ..schemas.rule import (
    ConflictDetectionResponse,
    RuleBatchConfirmRequest,
    RuleCreate,
    RuleExecutionRequest,
    RuleImportRequest,
    RuleImportResponse,
    RuleImportRunOut,
    RuleMutationOut,
    RuleOut,
    RuleUpdate,
)
from ..services import (
    rule_conflict_detector,
    rule_import_run_service,
    rule_import_service,
    rule_service,
)
from ..services.rule_service import RuleAxisRefused

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/rules", tags=["rules"])

#: 旧批量确认的退役日（Sunset 头，HTTP-date）。
CONFIRM_SUNSET = "Wed, 31 Dec 2026 23:59:59 GMT"


def _deprecation_headers() -> dict[str, str]:
    """旧端点的四个标准头（Q5）：**可机械断言**，不靠人读文档。"""

    return {
        "Deprecation": "true",
        "Sunset": CONFIRM_SUNSET,
        "Link": '</api/rules/{rule_id}/accept>; rel="successor-version"',
        "Warning": '299 - "deprecated: use POST /api/rules/{rule_id}/accept + /execution"',
    }


def _axis_refused(exc: RuleAxisRefused) -> HTTPException:
    return HTTPException(status_code=409, detail=exc.as_detail())



@router.get("", response_model=list[RuleOut])
def list_rules(
    rule_set_id: uuid.UUID = Query(..., description="规则集 ID"),
    doc_type: Optional[str] = Query(None),
    check_category: Optional[str] = Query(None),
    enabled_only: bool = Query(False),
    defect_severity: Optional[str] = Query(
        None,
        description=(
            "按缺陷归桶过滤（每个规则只属于一个桶，均为未处理缺陷）: "
            "none(正常规则) / conflict / error / warning / info"
        ),
    ),
    only_confirmed: bool = Query(False),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> list[RuleOut]:
    """规则列表，支持按规则集 / 文件类型 / 检查项 / 启用状态 / 缺陷归桶过滤。"""
    try:
        return rule_service.list_rules(
            db, ctx.tenant.id, rule_set_id, doc_type, check_category, enabled_only,
            defect_severity=defect_severity,
            only_confirmed=only_confirmed,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


@router.post("", response_model=RuleMutationOut, status_code=201)
def create_rule(
    payload: RuleCreate,
    rule_set_id: uuid.UUID = Query(..., description="所属规则集 ID"),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> RuleMutationOut:
    """创建规则（挂在指定规则集下）。

    ``live`` 档拒收 ``status='confirmed'`` 与非空 ``defects``（409，整体零写入）：
    创建即成"已确认并已关闭缺陷"是旧语义；内容接受请走 ``POST /{rule_id}/accept``。
    """
    refusals = rule_service.creation_shadow_refusals(
        db, ctx.tenant.id, rule_set_id, payload
    )
    try:
        rule_service.assert_creation_axes_allowed(
            db, ctx.tenant.id, rule_set_id, payload
        )
        out = rule_service.create_rule(db, ctx.tenant.id, rule_set_id, payload)
    except RuleAxisRefused as e:
        raise _axis_refused(e) from e
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return RuleMutationOut(**out.model_dump(), would_refuse=refusals)


@router.post("/import-batch", response_model=RuleImportResponse)
def import_rules_batch(
    payload: RuleImportRequest,
    rule_set_id: uuid.UUID = Query(..., description="所属规则集 ID"),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> RuleImportResponse:
    """批量导入自然语言规则清单（LLM 解析后入库），归到指定规则集下。

    两条互斥通道：
    - **出厂场景**（不传 skill_ids）：通用契约包 + scenario 指定的场景知识包 +
      规则集自定义 Skill；scenario 优先级 = 导入参数 > 导入文件声明 > 规则集默认 > 兜底 trade。
    - **自定义场景**（传了 skill_ids）：系统预设（通用契约包）+ 勾选的 Skill，
      **不加载场景包**，避免出厂领域知识与客户自定义场景混用（导入弹窗会禁用场景下拉）。
    """
    if rule_service.get_rule_set(db, ctx.tenant.id, rule_set_id) is None:
        raise HTTPException(status_code=404, detail="规则集不存在")
    try:
        result = rule_import_service.import_rules_with_skills(
            db,
            ctx.tenant.id,
            rule_set_id,
            payload.raw_text,
            skill_ids=payload.skill_ids,
            scenario=payload.scenario,
        )
        return RuleImportResponse(**result)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/import-runs", response_model=list[RuleImportRunOut])
def list_import_runs(
    rule_set_id: uuid.UUID = Query(..., description="规则集 ID"),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> list[RuleImportRunOut]:
    """规则导入记录（持久留档）：状态、计数，以及 **LLM 没解析出来的部分**。

    导入实时进度仍走 GET /api/rules/import-tasks/{task_id}（内存任务表）；
    这里回答的是"上次导入到底哪些没成、为什么"，重启后依然可查。

    注意：必须注册在 /{rule_id} 之前，否则会被路径参数路由截获。
    """
    if rule_service.get_rule_set(db, ctx.tenant.id, rule_set_id) is None:
        raise HTTPException(status_code=404, detail="规则集不存在")
    rows = rule_import_run_service.list_runs(
        db, ctx.tenant.id, rule_set_id, limit=limit
    )
    return [RuleImportRunOut.model_validate(row) for row in rows]


@router.put("/{rule_id}", response_model=RuleMutationOut)
def update_rule(
    rule_id: uuid.UUID,
    payload: RuleUpdate,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> RuleMutationOut:
    """更新规则；``live`` 档拒收 ``status`` / ``enabled`` / ``defects`` 三键（409，整体零写入）。"""
    # shadow 的只读上报必须在写入之前算（写完之后旧链路已把缺陷标记为 resolved）
    refusals = rule_service.shadow_refusals(
        db,
        ctx.tenant.id,
        rule_id,
        keys=payload.model_dump(exclude_unset=True).keys(),
    )
    try:
        rule = rule_service.update_rule(
            db, ctx.tenant.id, rule_id, payload, by_user_id=ctx.user.id
        )
    except RuleAxisRefused as e:
        raise _axis_refused(e) from e
    if rule is None:
        raise HTTPException(status_code=404, detail="规则不存在")

    # E3.2 / Q8（E2 入口）：**规则状态不再直接改图**。
    # 旧实现在 `enabled=false` 时调用 `neo4j.remove_nodes_by_rule_id(...)` 从"最新快照图"
    # 里删节点——那是"构图时决定规则状态"的反面：一次规则开关会让历史图谱永久失真，
    # 且对 V2 版本图是越权写入。现在只改规则数据；图谱是版本的派生视图，
    # 下次发布（新版本 → 新图）自然反映状态。保留一条 info 让行为变化可观测
    # （测试钉住"零图写调用"，见 tests/test_versioned_graph_projection.py）。
    if payload.enabled is False:
        logger.info(
            "规则 %s 已禁用：不再改动图谱（图谱由 RuleSetVersion 派生，见 E3.2）", rule_id
        )

    return RuleMutationOut(**rule.model_dump(), would_refuse=refusals)


@router.delete("/{rule_id}")
def delete_rule(
    rule_id: uuid.UUID,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> dict:
    if not rule_service.delete_rule(db, ctx.tenant.id, rule_id):
        raise HTTPException(status_code=404, detail="规则不存在")
    return {"success": True, "message": "规则已删除"}


@router.delete("")
def delete_rules_batch(
    rule_set_id: uuid.UUID = Query(..., description="规则集 ID"),
    ids: Optional[str] = Query(
        None, description="逗号分隔的规则 ID 列表；不提供则清空该规则集全部规则"
    ),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> dict:
    """批量删除规则。提供 ids 则仅删除指定规则；否则清空该规则集下所有规则。"""
    id_list: Optional[list[uuid.UUID]] = None
    if ids:
        try:
            id_list = [uuid.UUID(x.strip()) for x in ids.split(",") if x.strip()]
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"非法规则 ID: {e}")
    try:
        deleted = rule_service.delete_rules_batch(
            db,
            ctx.tenant.id,
            rule_set_id,
            id_list,
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return {"success": True, "deleted": deleted}


# ============ 轴①：接受内容 ============
@router.post("/{rule_id}/accept")
def accept_rule(
    rule_id: uuid.UUID,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> dict:
    """**轴①：接受内容**（候选语义正确）——只写 ``status`` / ``confirmed_*``。

    幂等：已 ``confirmed`` ⇒ ``changed=false`` 且 ``confirmed_at`` / ``confirmed_by``
    保持原值。**不碰** ``enabled``（轴②）与 ``defects``（轴③/④）。
    """
    try:
        outcome = rule_service.accept_rule(
            db, ctx.tenant.id, rule_id, confirmed_by=str(ctx.user.id)
        )
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    rule = outcome.rule
    return {
        "success": True,
        "deprecated": False,
        "rule_id": str(rule.id),
        "rule_code": rule.rule_code,
        "status": rule.status,
        "confirmed_at": rule.confirmed_at.isoformat() if rule.confirmed_at else None,
        "confirmed_by": rule.confirmed_by,
        "changed": outcome.changed,
        "axes": {"content": "accepted", "execution": "unchanged", "defects": "unchanged"},
    }


# ============ 轴②：启用执行 ============
@router.post("/{rule_id}/execution")
def set_rule_execution(
    rule_id: uuid.UUID,
    payload: RuleExecutionRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> dict:
    """**轴②：启用执行**——``enabled=false`` 恒放行；``enabled=true`` 必须属于 published version。

    三个 409 码逐字：``axis_write_blocked_by_open_defect``（未处理阻塞缺陷）、
    ``execution_requires_published_version``、``execution_disabled_by_published_version``。
    """
    try:
        outcome = rule_service.set_rule_execution(
            db, ctx.tenant.id, rule_id, enabled=bool(payload.enabled)
        )
    except RuleAxisRefused as e:
        raise _axis_refused(e) from e
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return {
        "success": True,
        "rule_id": str(outcome.rule_id),
        "enabled": outcome.enabled,
        "changed": outcome.changed,
        "mode": outcome.mode,
        "reason": outcome.reason,
        "axes": {
            "content": "unchanged",
            "execution": "enabled" if outcome.enabled else "disabled",
            "defects": "unchanged",
        },
    }


# ============ 批量确认（deprecated）============
@router.post("/confirm", deprecated=True)
def confirm_rules_batch(
    payload: RuleBatchConfirmRequest,
    response: Response,
    rule_set_id: uuid.UUID = Query(..., description="规则集 ID"),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> dict:
    """**deprecated**：批量确认规则（一次写四轴的旧语义）。

    ``rules.lifecycle_v2_mode`` 三档：

    - ``off`` / ``shadow``：逐字节旧行为（``shadow`` 只加性上报 ``would_refuse[]``）；
    - ``live``：**409** ``batch_confirm_retired_in_live_mode``，整体零写入。替代通道 =
      ``POST /api/rules/{rule_id}/accept``（轴①）+ ``POST /api/rules/{rule_id}/execution``（轴②）。
    """
    for key, value in _deprecation_headers().items():
        response.headers[key] = value
    try:
        outcome = rule_service.confirm_rules_batch(
            db,
            ctx.tenant.id,
            rule_set_id,
            str(ctx.user.id),
            payload.ids,
        )
    except RuleAxisRefused as e:
        raise HTTPException(
            status_code=409, detail=e.as_detail(), headers=_deprecation_headers()
        ) from e
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return {
        "success": True,
        "confirmed": outcome.confirmed,
        "message": f"已确认 {outcome.confirmed} 条规则",
        # ----- E6.4 / Q5：加性事实（旧客户端零破坏）-----
        "deprecated": True,
        "deprecation": _deprecation_headers(),
        "successors": [
            "POST /api/rules/{rule_id}/accept",
            "POST /api/rules/{rule_id}/execution",
        ],
        "mode": outcome.mode,
        "would_refuse": [dict(item) for item in outcome.would_refuse],
    }


# ============ 缺陷概览 ============
@router.get("/defect-summary")
def get_defect_summary(
    rule_set_id: uuid.UUID = Query(..., description="规则集 ID"),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> dict:
    """获取规则集缺陷概览统计：正常/冲突/错误/警告/提示各有多少**条规则**（互斥且穷尽）。"""
    try:
        return rule_service.get_defect_summary(db, ctx.tenant.id, rule_set_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e


# ============ 规则快照 ============
@router.get("/snapshots", response_model=list[GraphSnapshotOut])
def list_snapshots(
    rule_set_id: uuid.UUID = Query(..., description="规则集 ID"),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> list[GraphSnapshotOut]:
    """规则快照列表（按规则集过滤、按时间倒序）。"""
    try:
        snaps = rule_service.list_snapshots(db, ctx.tenant.id, rule_set_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return [GraphSnapshotOut.model_validate(s) for s in snaps]


@router.get("/snapshots/{snapshot_id}", response_model=GraphSnapshotOut)
def get_snapshot(
    snapshot_id: uuid.UUID,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> GraphSnapshotOut:
    snap = rule_service.get_snapshot(db, ctx.tenant.id, snapshot_id)
    if snap is None:
        raise HTTPException(status_code=404, detail="快照不存在")
    return GraphSnapshotOut.model_validate(snap)


# ============ 语义冲突检测 ============
@router.post("/detect-conflicts", response_model=ConflictDetectionResponse)
def detect_conflicts(
    rule_set_id: uuid.UUID = Query(..., description="规则集 ID"),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> ConflictDetectionResponse:
    """检测指定规则集内所有规则的语义冲突。

    按适用范围（业务对象）分组后逐组用 LLM 检测矛盾关系，结果写入各规则的
    defects 字段，并将受影响规则回落到待确认/禁用，返回冲突报告。
    若部分分组检测失败，响应中的 detection_incomplete 为 true，且这些分组的
    既有冲突与规则状态保持不变（不会因"没检出"而被误清除或误启用）。
    """
    try:
        result = rule_conflict_detector.run_conflict_detection(
            db,
            ctx.tenant.id,
            str(rule_set_id),
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return ConflictDetectionResponse(**result)
