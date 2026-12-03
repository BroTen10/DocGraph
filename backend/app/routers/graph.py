"""图谱构建与确认路由。"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..auth.dependencies import AuthContext, require_permission
from ..database import get_db
from ..neo4j_client import GraphReadOnlyError, get_neo4j_client
from ..schemas.graph import (
    GraphConfirmRequest,
    GraphData,
)
from ..schemas.rule import RuleImportResponse
from ..services import (
    graph_builder_service,
    graph_build_progress,
    settings_service,
    rule_service,
    rule_import_task,
    versioned_graph_service,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/rules", tags=["graph"])


# ============ 异步图谱构建（带进度追踪） ============


class AsyncBuildResponse(BaseModel):
    """异步构建启动响应。"""
    task_id: str
    message: str = "图谱构建已启动"


class BuildTaskStatus(BaseModel):
    """构建任务状态。"""
    task_id: str
    rule_set_id: str | None = None
    status: str  # running / completed / failed
    progress: int
    stage: str
    operator: str
    auto_confirm_all: bool
    started_at: str
    completed_at: str | None = None
    error: str | None = None
    messages: list[dict[str, Any]] = []
    snapshot_id: str | None = None
    graph_id: str | None = None
    node_count: int = 0
    edge_count: int = 0
    rule_count: int = 0
    auto_confirmed_count: int = 0
    manual_pending_count: int = 0


@router.post("/build-graph-async", response_model=AsyncBuildResponse)
def build_graph_async(
    rule_set_id: uuid.UUID = Query(..., description="规则集 ID"),
    auto_confirm_all: bool = False,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("graph.manage")),
) -> AsyncBuildResponse:
    """异步启动图谱构建（后台线程执行），返回 task_id 用于轮询进度。

    适合规则较多、LLM 调用耗时较长的场景。
    rule_set_id 用于按规则集隔离规则与快照。
    """
    if rule_service.get_rule_set(db, ctx.tenant.id, rule_set_id) is None:
        raise HTTPException(status_code=404, detail="规则集不存在")
    operator = f"{ctx.user.name} <{ctx.user.id}>"
    task_id = graph_build_progress.start_async_build(
        tenant_id=ctx.tenant.id,
        user_id=ctx.user.id,
        rule_set_id=str(rule_set_id),
        operator=operator,
        auto_confirm_all=auto_confirm_all,
        # E0.3：用请求会话在线程启动前取一次开关快照（图谱链路没有 DB 行，快照随状态留档）
        db=db,
    )
    return AsyncBuildResponse(task_id=task_id, message="图谱构建已启动，请通过 task_id 轮询进度")


@router.get("/build-graph-status/{task_id}", response_model=BuildTaskStatus)
def get_build_status(
    task_id: str,
    ctx: AuthContext = Depends(require_permission("graph.view")),
) -> BuildTaskStatus:
    """查询异步图谱构建任务进度。"""
    state = graph_build_progress.get_build_task(task_id, ctx.tenant.id)
    if state is None:
        raise HTTPException(status_code=404, detail="构建任务不存在")
    return BuildTaskStatus(**state.to_dict())


@router.get("/build-graph-tasks", response_model=list[BuildTaskStatus])
def list_build_tasks(
    limit: int = Query(default=20, ge=1, le=100),
    ctx: AuthContext = Depends(require_permission("graph.view")),
) -> list[BuildTaskStatus]:
    """列出最近的图谱构建任务。"""
    tasks = graph_build_progress.list_build_tasks(ctx.tenant.id, limit=limit)
    return [BuildTaskStatus(**t) for t in tasks]


# ============ 规则文档导入 ============


class RuleDocumentImportResponse(RuleImportResponse):
    """规则文档导入响应。"""
    extracted_text_preview: str = ""
    extracted_text_length: int = 0
    source_filename: str = ""


@router.post("/import-document")
async def import_rules_from_document(
    rule_set_id: uuid.UUID = Query(..., description="所属规则集 ID"),
    file: UploadFile = File(...),
    skill_ids: str | None = Query(None, description="逗号分隔的 Skill ID 列表"),
    scenario: str | None = Query(
        None,
        description="业务场景键（如 trade/expense/supplier）；不传则用文档声明或规则集默认场景",
    ),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> dict:
    """从上传的规则描述文档（PDF/EXCEL/WORD/MD）导入规则，归到指定规则集下。

    该流程（提取文本 → LLM 解析 → 入库 → 冲突检测）较长，故改为异步任务：
    立即落盘文件并返回 task_id，前端通过 GET /import-tasks/{task_id} 轮询进度。
    skill_ids 参数传逗号分隔的 Skill UUID，不传则使用该规则集默认配置。
    业务场景优先取 scenario 参数，其次取文档内声明，最后取规则集默认场景。
    """
    if rule_service.get_rule_set(db, ctx.tenant.id, rule_set_id) is None:
        raise HTTPException(status_code=404, detail="规则集不存在")
    if not file.filename:
        raise HTTPException(status_code=400, detail="文件名为空")

    parsed_skill_ids = None
    if skill_ids:
        try:
            parsed_skill_ids = [uuid.UUID(s.strip()) for s in skill_ids.split(",") if s.strip()]
        except ValueError:
            raise HTTPException(status_code=400, detail="skill_ids 格式错误，应为逗号分隔的 UUID")

    import os
    import tempfile

    suffix = os.path.splitext(file.filename)[1].lower()
    if suffix not in {".pdf", ".xlsx", ".xls", ".docx", ".md", ".txt"}:
        raise HTTPException(
            status_code=400,
            detail="仅支持 PDF、Excel、Word、Markdown 或 TXT 规则文档",
        )

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp_path = tmp.name
            content = await file.read()
            tmp.write(content)

        task = rule_import_task.create_task(
            str(rule_set_id),
            ctx.tenant.id,
            ctx.user.id,
            file.filename,
            feature_flags_snapshot=settings_service.finalized_product_flags_snapshot(
                settings_service.get_pipeline_flags(
                    db, ctx.tenant.id, rule_set_id=rule_set_id
                ),
                "rules.parser_v2_mode",
            ),
        )

        import threading

        t = threading.Thread(
            target=rule_import_task.run_import_task,
            args=(task, tmp_path, file.filename, parsed_skill_ids, scenario),
            daemon=True,
        )
        t.start()
    except Exception:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise

    logger.info("已启动导入任务 %s (rule_set=%s, file=%s)", task.task_id, rule_set_id, file.filename)

    return {
        "task_id": task.task_id,
        "rule_set_id": str(rule_set_id),
        "status": task.status,
        "message": "已接收文件，正在后台解析…",
    }


class ImportTaskOut(BaseModel):
    task_id: str
    rule_set_id: str
    status: str
    message: str = ""
    file_name: str = ""
    total_chunks: int = 0
    parsed_chunks: int = 0
    total_rules: int = 0
    imported_rules: int = 0
    import_errors: int = 0
    conflict_total: int = 0
    conflict_done: int = 0
    conflict_found: int = 0
    result: dict | None = None
    error: str | None = None
    created_at: str = ""
    updated_at: str = ""


@router.get("/import-tasks/{task_id}", response_model=ImportTaskOut)
def get_import_task(
    task_id: str,
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> ImportTaskOut:
    """查询导入任务的进度与结果。前端轮询此接口。"""
    task = rule_import_task.get_task(task_id, ctx.tenant.id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在或已过期")
    return ImportTaskOut(**task.to_dict())


# ============ 图谱查询与确认 ============


@router.get("/graph", response_model=GraphData)
def get_latest_graph(
    rule_set_id: uuid.UUID = Query(..., description="规则集 ID"),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("graph.view")),
) -> GraphData:
    """查看指定规则集的最新规则图谱（E3.2：读侧按开关四态选图）。

    ``resolve_active_graph`` **永不抛**：开关 off/shadow / 无 published 版本 /
    投影未就绪 / 读失败一律回退 legacy（最近快照的图），把 ``reason_code`` 记进日志。
    这张图可能是**版本图（V2）**——修掉了"E3.1 写的 V2 图对所有读端点 404"的缺口。
    """
    resolution = versioned_graph_service.resolve_active_graph(
        db, ctx.tenant.id, rule_set_id
    )
    if not resolution.usable:
        raise HTTPException(
            status_code=404,
            detail="暂无图谱，请先构建",
        )
    logger.info(
        "读取规则集 %s 的图谱: graph=%s source=%s fallback=%s reason=%s",
        rule_set_id,
        resolution.graph_id,
        resolution.status,
        resolution.fallback,
        resolution.reason_code,
    )
    return graph_builder_service.get_graph(None, ctx.tenant.id, resolution.graph_id)


def _require_graph_owner(db: Session, tenant_id: uuid.UUID, graph_id: str):
    """graph_id → 归属证明（V2 台账优先，其次 legacy 快照）；查不到 404。

    ``graph_id`` 本身不授权（既有纪律）；V2 图今天能被读端点解析，靠的是投影台账
    在 PG 里的租户归属行。
    """
    owner = versioned_graph_service.resolve_graph_owner(db, tenant_id, graph_id)
    if owner is None:
        raise HTTPException(status_code=404, detail="图谱不存在")
    return owner


@router.get("/graph/ontology")
def get_graph_ontology(
    graph_id: str = Query(...),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("graph.view")),
) -> dict:
    """查询图谱本体层（批次 10 Phase D）：文档类型（含字段）、检查意图（含规则数）、规则清单。"""
    _require_graph_owner(db, ctx.tenant.id, graph_id)
    return get_neo4j_client().get_ontology(graph_id, ctx.tenant.id)


@router.get("/graph/{graph_id}", response_model=GraphData)
def get_graph(
    graph_id: str,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("graph.view")),
) -> GraphData:
    """查看指定图谱（legacy 与 V2 版本图都可读；跨租户一律 404）。"""
    _require_graph_owner(db, ctx.tenant.id, graph_id)
    return graph_builder_service.get_graph(None, ctx.tenant.id, graph_id)


@router.put("/graph/confirm", response_model=GraphData)
def confirm_graph(
    payload: GraphConfirmRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("graph.manage")),
) -> GraphData:
    """人工确认/编辑图谱后写入生效。

    E3.2 / Q8：**V2 版本图只读**（403 ``v2_graph_readonly``，带 hint 指向
    findings / resolutions / 新版本）；legacy 图行为逐字不变（仍可编辑并写回规则数据）。
    """
    owner = _require_graph_owner(db, ctx.tenant.id, payload.graph_id)
    if owner.read_only:
        raise HTTPException(
            status_code=403,
            detail={
                "error": "v2_graph_readonly",
                "graph_id": payload.graph_id,
                "version_id": owner.version_id,
                "projection_id": owner.projection_id,
                "hint": (
                    "版本化图谱是 RuleSetVersion 的派生视图，只能由投影或 "
                    f"POST /api/rule-set-versions/{owner.version_id}/graph/reconcile 重放；"
                    "规则修改请走 Finding / Resolution / 新版本发布。"
                ),
            },
        )
    try:
        return graph_builder_service.apply_graph_edits(
            None,
            ctx.tenant.id,
            payload.graph_id,
            payload.edits,
            db=db,
            rule_set_id=uuid.UUID(owner.rule_set_id),
            by_user_id=ctx.user.id,
        )
    except GraphReadOnlyError as exc:
        # 机械兜底：即使上面的归属判定被绕过，写方法自身也拒绝 V2（第二道闸门）
        raise HTTPException(status_code=403, detail=exc.as_detail()) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
