"""规则导入异步任务框架。

把「上传文档 → 提取文本 → 调 LLM 解析 → 入库 → 冲突检测」这条长链路
从同步 HTTP 响应里拆出来，改为：
  1) 接口接收文件后立即落盘并返回 task_id；
  2) 后台线程执行完整流程，进度写入内存任务表；
  3) 前端通过 GET /api/rules/import-tasks/{task_id} 轮询进度。

任务存储在进程内存（单 worker 够用，进程重启会丢进行中的任务，属于可接受范围）。
"""

from __future__ import annotations

import logging
import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from ..observability import (
    DEFAULT_PIPELINE_VERSION,
    correlation_context,
    current_correlation_id,
)

logger = logging.getLogger(__name__)


@dataclass
class ImportProgress:
    """一次导入任务的进度快照。所有字段均为线程安全赋值。"""

    task_id: str
    rule_set_id: str
    tenant_id: str
    user_id: str
    status: str = "pending"  # pending|extracting|parsing|importing|conflict|done|error
    message: str = ""
    file_name: str = ""
    # 解析阶段
    total_chunks: int = 0
    parsed_chunks: int = 0
    # 入库阶段
    total_rules: int = 0
    imported_rules: int = 0
    import_errors: int = 0
    # 冲突检测阶段
    conflict_total: int = 0
    conflict_done: int = 0
    conflict_found: int = 0
    # 结果
    result: Optional[dict] = None
    error: Optional[str] = None
    created_at: str = ""
    updated_at: str = ""
    # ===== Task E0.1：相关 ID / 流水线版本 / 启动时开关快照 =====
    # 这三个字段只用于留档与指标串联，**不进 to_dict()**（对外 API 输出键不能变）
    correlation_id: str = ""
    pipeline_version: str = DEFAULT_PIPELINE_VERSION
    feature_flags_snapshot: dict = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "rule_set_id": self.rule_set_id,
            "status": self.status,
            "message": self.message,
            "file_name": self.file_name,
            "total_chunks": self.total_chunks,
            "parsed_chunks": self.parsed_chunks,
            "total_rules": self.total_rules,
            "imported_rules": self.imported_rules,
            "import_errors": self.import_errors,
            "conflict_total": self.conflict_total,
            "conflict_done": self.conflict_done,
            "conflict_found": self.conflict_found,
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


_TASKS: dict[str, ImportProgress] = {}
_TASKS_LOCK = threading.Lock()


def get_task(
    task_id: str,
    tenant_id: uuid.UUID | str,
) -> Optional[ImportProgress]:
    with _TASKS_LOCK:
        task = _TASKS.get(task_id)
        if task is None or task.tenant_id != str(tenant_id):
            return None
        return task


def create_task(
    rule_set_id: str,
    tenant_id: uuid.UUID | str,
    user_id: uuid.UUID | str,
    file_name: str,
    *,
    correlation_id: str | None = None,
    pipeline_version: str | None = None,
    feature_flags_snapshot: dict | None = None,
) -> ImportProgress:
    """创建导入任务：捕获本次请求的相关 ID、流水线版本与开关快照。

    correlation_id 未显式给出时读当前上下文（HTTP 中间件已按请求绑定）。
    pipeline_version 未显式给出时取 ``resolve_pipeline_version("import")``
    （无 provider 时恒为 legacy-v1，与历史行为一致）。
    """
    now = datetime.now(timezone.utc).isoformat()
    task = ImportProgress(
        task_id=__import__("uuid").uuid4().hex,
        rule_set_id=str(rule_set_id),
        tenant_id=str(tenant_id),
        user_id=str(user_id),
        file_name=file_name,
        created_at=now,
        updated_at=now,
        correlation_id=current_correlation_id() if correlation_id is None else correlation_id,
        pipeline_version=pipeline_version or _resolve_pipeline_version(),
        feature_flags_snapshot=(
            _capture_feature_flags_snapshot(tenant_id)
            if feature_flags_snapshot is None
            else dict(feature_flags_snapshot)
        ),
    )
    with _TASKS_LOCK:
        _TASKS[task.task_id] = task
    _persist(task)
    return task


def _resolve_pipeline_version() -> str:
    """best-effort 解析当前流水线版本：失败回退 legacy-v1，绝不影响导入任务创建。"""
    try:
        from .refactor_metrics import resolve_pipeline_version

        return resolve_pipeline_version("import")
    except Exception:  # pragma: no cover - 版本解析不影响导入
        logger.warning("解析流水线版本失败（不影响导入），回退默认版本", exc_info=True)
        return DEFAULT_PIPELINE_VERSION


def _capture_feature_flags_snapshot(tenant_id: uuid.UUID | str) -> dict:
    """best-effort 捕获开关快照：失败回退 {}，绝不影响导入任务创建。"""
    from .refactor_metrics import capture_feature_flags_snapshot

    try:
        from ..database import SessionLocal, bind_tenant

        with SessionLocal() as db:
            # 显式绑定租户：未绑定会话会跳过第二道租户过滤（fail-open）
            bind_tenant(db, uuid.UUID(str(tenant_id)))
            return capture_feature_flags_snapshot(db, uuid.UUID(str(tenant_id)))
    except Exception:  # pragma: no cover - 快照失败不影响导入
        logger.warning("捕获流水线开关快照失败（不影响导入）", exc_info=True)
        return {}


def update_task(task: ImportProgress, **kwargs: Any) -> None:
    """线程安全地更新任务字段并刷新 updated_at。

    状态变化与终态时把快照落进 rule_import_runs（持久留档）：
    解析进度这类高频更新只改内存，避免把 DB 写爆；落档失败不影响导入。
    """
    status_before = task.status
    for k, v in kwargs.items():
        if hasattr(task, k):
            setattr(task, k, v)
    task.updated_at = datetime.now(timezone.utc).isoformat()
    if task.status != status_before or task.status in _PERSIST_STATUSES:
        _persist(task)


def _persist(task: ImportProgress) -> None:
    from .rule_import_run_service import persist_task

    try:
        persist_task(task)
    except Exception:  # pragma: no cover - 留档失败不影响导入
        logger.warning("导入运行记录落档失败: task=%s", task.task_id, exc_info=True)


_PERSIST_STATUSES = frozenset({"done", "error"})


def run_import_task(
    task: ImportProgress,
    file_path: str,
    filename: str,
    skill_ids: list | None = None,
    scenario: str | None = None,
) -> None:
    """后台线程入口：绑定本次导入的相关 ID 后执行完整流程。

    裸线程不继承 contextvar，因此这里用任务上捕获的 correlation_id 显式绑定，
    让导入链路内的指标事件、日志都挂在同一个 correlation 上。
    异常会被捕获并写入 task.error，不会导致进程崩溃。
    """
    with correlation_context(task.correlation_id):
        _run_import_task(task, file_path, filename, skill_ids, scenario)


def _run_import_task(
    task: ImportProgress,
    file_path: str,
    filename: str,
    skill_ids: list | None = None,
    scenario: str | None = None,
) -> None:
    from ..database import SessionLocal
    from ..tenant_scope import bind_tenant
    from .rule_document_import_service import (
        build_import_context,
        extract_document_from_file,
    )
    from .rule_import_service import import_rules_with_skills
    from .rule_shadow_adapter import build_shadow_request_from_document

    db = SessionLocal()
    try:
        bind_tenant(db, uuid.UUID(task.tenant_id))
        # 阶段 1：提取文本
        update_task(task, status="extracting", message="正在提取文档文本…")
        document = extract_document_from_file(file_path, filename)
        if not document.text or not document.text.strip():
            detail = "；".join(document.warnings) if document.warnings else ""
            update_task(
                task,
                status="error",
                error="文件内容为空，无法提取规则文本" + (f"（{detail}）" if detail else ""),
            )
            return

        metadata = document.metadata or {}
        declared_scenario = metadata.get("scenario")
        effective_scenario = scenario or declared_scenario

        # Task E1.3：影子请求（用**任务启动时捕获**的开关快照，运行中不漂移；
        # off 时返回 None —— 不读文件字节、不开会话、不写行）
        shadow_request = build_shadow_request_from_document(
            tenant_id=uuid.UUID(task.tenant_id),
            rule_set_id=uuid.UUID(task.rule_set_id),
            file_path=file_path,
            filename=filename,
            document=document,
            flags_snapshot=task.feature_flags_snapshot,
            correlation_id=task.correlation_id or None,
            pipeline_version=task.pipeline_version,
            task_id=task.task_id,
        )

        # 阶段 2+3：解析 → 入库 → 冲突检测（带进度）
        update_task(task, status="parsing", message="正在调用大模型解析规则…")
        result = import_rules_with_skills(
            db,
            uuid.UUID(task.tenant_id),
            uuid.UUID(task.rule_set_id),
            document.text,
            skill_ids=skill_ids,
            progress=task,
            source_rows=document.source_rows,
            source_meta={"filename": filename, **metadata},
            scenario=effective_scenario,
            import_context=build_import_context(metadata),
            shadow_request=shadow_request,
            # Task E2.7 / C6：V2 编译链路的生产接线。
            # 两个入参都来自**任务启动时的开关快照**与本次提取结果：
            # - flags_snapshot：off 时 service 侧立刻返回（零 LLM、零写入、零读文件）；
            # - compile_source：E2.2 的来源块层要读原始文件字节与介质坐标。
            flags_snapshot=task.feature_flags_snapshot,
            compile_source={"file_path": file_path, "filename": filename},
        )
        result["scenario"] = result.get("scenario") or effective_scenario
        warnings = list(result.get("import_warnings") or [])
        if declared_scenario and scenario and str(declared_scenario) != str(scenario):
            warnings.append(
                f"文档声明的场景 {declared_scenario} 与本次指定的场景 {scenario} 不一致，"
                f"已按 {scenario} 处理"
            )
        if metadata.get("skipped_sheets"):
            warnings.append("已跳过非规则工作表：" + "、".join(metadata["skipped_sheets"]))
        result["import_warnings"] = list(dict.fromkeys(warnings + document.warnings))
        update_task(
            task,
            status="done",
            message="导入完成",
            total_rules=result.get("total", 0),
            imported_rules=result.get("imported", 0),
            import_errors=len(result.get("errors", [])),
            result=result,
        )
        logger.info(
            "导入任务 %s 完成: total=%s imported=%s",
            task.task_id,
            result.get("total"),
            result.get("imported"),
        )
    except Exception as e:  # noqa: BLE001
        logger.exception("导入任务 %s 失败", task.task_id)
        update_task(task, status="error", error=f"{type(e).__name__}: {e}")
    finally:
        db.close()
        try:
            os.unlink(file_path)
        except OSError:
            pass
