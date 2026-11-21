"""异步图谱构建服务：在后台线程中构建图谱，并追踪进度。

设计：
- 使用模块级 dict 存储构建任务进度（内存中，进程重启后丢失）
- 与审查任务类似，在后台线程中执行 LLM 调用（耗时长）
- 前端通过 task_id 轮询进度
"""

from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy.orm import Session

from ..database import SessionLocal
from ..observability import (
    DEFAULT_PIPELINE_VERSION,
    correlation_context,
    current_correlation_id,
    new_correlation_id,
    normalize_correlation_id,
)
from ..tenant_scope import bind_tenant
from . import graph_builder_service
from .refactor_metrics import capture_task_context

logger = logging.getLogger(__name__)


# ============ 内存进度追踪 ============
# key: task_id, value: GraphBuildTaskState
_build_tasks: dict[str, "GraphBuildTaskState"] = {}
_build_tasks_lock = threading.Lock()


class GraphBuildTaskState:
    """图谱构建任务的内存状态。"""

    def __init__(
        self,
        task_id: str,
        tenant_id: str,
        user_id: str,
        rule_set_id: str,
        operator: str,
        auto_confirm_all: bool,
        correlation_id: str | None = None,
        pipeline_version: str = DEFAULT_PIPELINE_VERSION,
        feature_flags_snapshot: dict | None = None,
    ):
        self.task_id = task_id
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.rule_set_id: str = rule_set_id
        self.status: str = "running"  # running / completed / failed
        self.progress: int = 0  # 0-100
        self.stage: str = "初始化"
        self.operator = operator
        self.auto_confirm_all = auto_confirm_all
        self.started_at: str = datetime.now().isoformat()
        self.completed_at: Optional[str] = None
        self.error: Optional[str] = None
        # ===== Task E0.1：相关 ID / 流水线版本 / 启动时开关快照 =====
        # 只用于指标串联与留档，**不进 to_dict()**（对外 API 输出键不能变）
        self.correlation_id: str = correlation_id or new_correlation_id()
        self.pipeline_version: str = pipeline_version
        self.feature_flags_snapshot: dict = dict(feature_flags_snapshot or {})
        # 构建日志：每条规则的处理状态
        self.messages: list[dict[str, Any]] = []
        # 最终结果
        self.snapshot_id: Optional[str] = None
        self.graph_id: Optional[str] = None
        self.node_count: int = 0
        self.edge_count: int = 0
        self.rule_count: int = 0
        self.auto_confirmed_count: int = 0
        self.manual_pending_count: int = 0

    def add_message(self, level: str, stage: str, message: str) -> None:
        """添加一条进度日志。"""
        self.messages.append(
            {
                "time": datetime.now().isoformat(),
                "level": level,  # info / success / warning / error
                "stage": stage,
                "message": message,
            }
        )

    def to_dict(self) -> dict[str, Any]:
        """序列化为可返回前端的字典。"""
        return {
            "task_id": self.task_id,
            "tenant_id": self.tenant_id,
            "user_id": self.user_id,
            "rule_set_id": self.rule_set_id,
            "status": self.status,
            "progress": self.progress,
            "stage": self.stage,
            "operator": self.operator,
            "auto_confirm_all": self.auto_confirm_all,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "error": self.error,
            "messages": self.messages,
            "snapshot_id": self.snapshot_id,
            "graph_id": self.graph_id,
            "node_count": self.node_count,
            "edge_count": self.edge_count,
            "rule_count": self.rule_count,
            "auto_confirmed_count": self.auto_confirmed_count,
            "manual_pending_count": self.manual_pending_count,
        }


def get_build_task(
    task_id: str,
    tenant_id: str | uuid.UUID,
) -> Optional[GraphBuildTaskState]:
    """查询当前租户的构建任务进度。"""
    with _build_tasks_lock:
        task = _build_tasks.get(task_id)
        if task is None or task.tenant_id != str(tenant_id):
            return None
        return task


def list_build_tasks(
    tenant_id: str | uuid.UUID,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """列出最近且属于指定租户的构建任务。"""
    with _build_tasks_lock:
        tasks = sorted(
            [
                task
                for task in _build_tasks.values()
                if task.tenant_id == str(tenant_id)
            ],
            key=lambda t: t.started_at,
            reverse=True,
        )[:limit]
        return [t.to_dict() for t in tasks]


def start_async_build(
    tenant_id: str | uuid.UUID,
    user_id: str | uuid.UUID,
    rule_set_id: str,
    operator: str = "system",
    auto_confirm_all: bool = False,
    *,
    correlation_id: str | None = None,
    pipeline_version: str | None = None,
    feature_flags_snapshot: dict | None = None,
    db: Session | None = None,
) -> str:
    """启动异步图谱构建，返回 task_id。

    在后台线程中执行 build_graph，通过状态对象追踪进度。
    rule_set_id 用于按规则集隔离规则与快照。
    correlation_id 未给出时读当前请求上下文；线程内显式重新绑定（裸线程不继承）。

    E0.3：图谱链路没有 DB 行，启动上下文（开关快照 + 流水线版本）放进内存状态
    供指标留档。未显式传入时在这里于**线程启动前**取一次（优先用调用方给的请求
    会话 ``db``）；捕获失败回退 ``{}`` + ``legacy-v1``，绝不影响任务创建。
    """
    effective_correlation = (
        normalize_correlation_id(correlation_id)
        or current_correlation_id()
        or new_correlation_id()
    )
    if feature_flags_snapshot is None or pipeline_version is None:
        captured_snapshot, captured_version = capture_task_context(db, tenant_id, "graph")
        if feature_flags_snapshot is None:
            feature_flags_snapshot = captured_snapshot
        if pipeline_version is None:
            pipeline_version = captured_version
    task_id = str(uuid.uuid4())
    state = GraphBuildTaskState(
        task_id,
        str(tenant_id),
        str(user_id),
        rule_set_id,
        operator,
        auto_confirm_all,
        correlation_id=effective_correlation,
        pipeline_version=pipeline_version,
        feature_flags_snapshot=feature_flags_snapshot,
    )
    with _build_tasks_lock:
        _build_tasks[task_id] = state

    # 清理过旧的任务（保留最近 50 个）
    _cleanup_old_tasks()

    thread = threading.Thread(
        target=_run_async_build,
        args=(
            task_id,
            str(tenant_id),
            rule_set_id,
            operator,
            auto_confirm_all,
            effective_correlation,
            pipeline_version,
            dict(feature_flags_snapshot or {}),
        ),
        name=f"graph-build-{task_id}",
        daemon=True,
    )
    thread.start()

    return task_id


def _cleanup_old_tasks(max_keep: int = 50) -> None:
    """清理过旧的构建任务记录（保留最近完成的 + 正在运行的）。"""
    with _build_tasks_lock:
        if len(_build_tasks) <= max_keep:
            return
        # 按 started_at 排序，保留最新的 max_keep 个
        sorted_tasks = sorted(
            _build_tasks.items(),
            key=lambda x: x[1].started_at,
            reverse=True,
        )
        to_remove = sorted_tasks[max_keep:]
        for task_id, _ in to_remove:
            # 不删除正在运行的任务
            if _build_tasks[task_id].status == "running":
                continue
            del _build_tasks[task_id]


def _run_async_build(
    task_id: str,
    tenant_id: str,
    rule_set_id: str,
    operator: str,
    auto_confirm_all: bool,
    correlation_id: str | None = None,
    pipeline_version: str | None = None,
    feature_flags_snapshot: dict | None = None,
) -> None:
    """线程入口：绑定相关 ID 后执行图谱构建。

    E0.3：启动上下文作为参数传入，线程内不再读设置（运行中不漂移）。
    """
    with correlation_context(correlation_id):
        _process_async_build(
            task_id,
            tenant_id,
            rule_set_id,
            operator,
            auto_confirm_all,
            pipeline_version=pipeline_version,
            feature_flags_snapshot=feature_flags_snapshot,
        )


def _process_async_build(
    task_id: str,
    tenant_id: str,
    rule_set_id: str,
    operator: str,
    auto_confirm_all: bool,
    *,
    pipeline_version: str | None = None,
    feature_flags_snapshot: dict | None = None,
) -> None:
    """后台线程执行图谱构建。"""
    state = get_build_task(task_id, tenant_id)
    if state is None:
        logger.error("构建任务 %s 不存在", task_id)
        return

    # 以线程入口传入的启动上下文为准（内存状态可能被其他路径改写）
    if pipeline_version is not None:
        state.pipeline_version = pipeline_version
    if feature_flags_snapshot is not None:
        state.feature_flags_snapshot = dict(feature_flags_snapshot)

    db: Session = SessionLocal()
    try:
        bind_tenant(db, uuid.UUID(tenant_id))
        state.progress = 3
        state.stage = "初始化"
        state.add_message("info", "开始", "开始图谱构建任务")

        # 进度回调：由 build_graph 内部调用，追踪每条规则
        def _progress_callback(stage: str, progress: int, message: str) -> None:
            state.stage = stage
            state.progress = progress
            # 只记录关键阶段消息，避免日志过多
            if (
                stage != state.messages[-1].get("stage")
                if state.messages
                else True
            ) or progress % 10 == 0 or "失败" in message:
                level = "info"
                if "完成" in message or "成功" in message:
                    level = "success"
                elif "失败" in message or "异常" in message:
                    level = "error"
                state.add_message(level, stage, message)

        # 调用 build_graph（在后台线程中执行，传入 rule_set_id 与进度回调）
        result = graph_builder_service.build_graph(
            db=db,
            tenant_id=uuid.UUID(tenant_id),
            rule_set_id=uuid.UUID(rule_set_id),
            auto_confirm_all=auto_confirm_all,
            operator=operator,
            progress_callback=_progress_callback,
        )

        # 更新最终状态
        state.progress = 100
        state.status = "completed"
        state.stage = "完成"
        state.completed_at = datetime.now().isoformat()
        state.snapshot_id = str(result.snapshot_id)
        state.graph_id = result.graph_id
        state.node_count = result.node_count
        state.edge_count = result.edge_count
        state.rule_count = result.rule_count
        state.auto_confirmed_count = result.auto_confirmed_count
        state.manual_pending_count = result.manual_pending_count

        state.add_message(
            "success",
            "完成",
            f"图谱构建完成：{result.node_count} 节点 / {result.edge_count} 关系 "
            f"（自动确认 {result.auto_confirmed_count}，待确认 {result.manual_pending_count}）",
        )
        _emit_graph_event(
            state,
            event_type="graph_summary",
            reason_code="ok",
            counts={
                "node_count": int(result.node_count or 0),
                "edge_count": int(result.edge_count or 0),
                "rule_count": int(result.rule_count or 0),
                "auto_confirmed_count": int(result.auto_confirmed_count or 0),
                "manual_pending_count": int(result.manual_pending_count or 0),
            },
        )

        logger.info("异步图谱构建任务 %s 完成", task_id)

    except ValueError as e:
        state.status = "failed"
        state.error = str(e)
        state.completed_at = datetime.now().isoformat()
        state.stage = "失败"
        state.add_message("error", "失败", str(e))
        _emit_graph_event(
            state, event_type="graph_failure", reason_code="build_failed"
        )
        logger.warning("异步图谱构建任务 %s 失败: %s", task_id, e)
    except Exception as e:
        state.status = "failed"
        state.error = str(e)
        state.completed_at = datetime.now().isoformat()
        state.stage = "失败"
        state.add_message("error", "失败", f"构建异常: {e}")
        _emit_graph_event(state, event_type="graph_failure", reason_code="graph_error")
        logger.error(
            "异步图谱构建任务 %s 异常: %s", task_id, e, exc_info=True
        )
    finally:
        db.close()


def _emit_graph_event(
    state: GraphBuildTaskState,
    *,
    event_type: str,
    reason_code: str,
    counts: dict | None = None,
) -> None:
    """图谱链路没有 DB 行：用事件 + snapshot_id 参与串联（best-effort）。"""
    from .refactor_metrics import record_event_safely

    try:
        record_event_safely(
            tenant_id=uuid.UUID(state.tenant_id),
            stage="graph",
            event_type=event_type,
            counts=counts or {},
            refs={
                "task_id": state.task_id,
                "rule_set_id": state.rule_set_id,
                "snapshot_id": state.snapshot_id,
                "graph_id": state.graph_id,
                "user_id": state.user_id,
            },
            reason_code=reason_code,
            correlation_id=state.correlation_id,
            pipeline_version=state.pipeline_version,
            dedup_key=f"graph:{event_type}:{state.task_id}",
        )
    except Exception:  # pragma: no cover - 指标失败不影响构图
        logger.warning("图谱指标事件写入失败（不影响构图）: task=%s", state.task_id, exc_info=True)


def create_state_for_test(
    *,
    tenant_id: str | uuid.UUID,
    user_id: str | uuid.UUID = "test-user",
    rule_set_id: str = "test-rule-set",
    operator: str = "pytest",
    auto_confirm_all: bool = True,
) -> GraphBuildTaskState:
    """Create a deterministic in-memory state for tenant-scope tests."""
    state = GraphBuildTaskState(
        task_id=str(uuid.uuid4()),
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        rule_set_id=rule_set_id,
        operator=operator,
        auto_confirm_all=auto_confirm_all,
    )
    with _build_tasks_lock:
        _build_tasks[state.task_id] = state
    return state
