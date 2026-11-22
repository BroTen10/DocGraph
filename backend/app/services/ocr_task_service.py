"""OCR 任务服务：独立触发 OCR 并跟踪进度。

支持两种粒度：
- 单文档触发 (scope=single_doc)
- 合同级批量触发 (scope=contract_batch)

OCR 调用 DeepSeek 多模态模型，单页耗时 10-60 秒，必须异步后台执行。
后台线程使用独立 SessionLocal()，不复用请求 session，避免连接冲突。
"""

from __future__ import annotations

import logging
import threading
import uuid
from datetime import datetime, timedelta
from typing import Any, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..constants import DOC_OTHER
from ..database import SessionLocal, bind_tenant
from ..models import Contract, Document, DocumentType, OcrTask, RuleSet
from ..observability import (
    correlation_context,
    current_correlation_id,
    new_correlation_id,
    normalize_correlation_id,
)
from ..tenant_scope import tenant_get
from . import evidence_ingest_service as evidence
from . import evidence_projection as projection
from . import evidence_quality_gate
from .doc_normalizer import normalize_doc_type, normalize_document_fields
from .ocr_service import (
    OCR_PROFILE_TYPE,
    build_applied_config,
    classify_ingest,
    process_document,
    render_extra_instructions,
    resolve_ocr_profile,
    resolve_field_template,
)
from .refactor_metrics import capture_task_context

logger = logging.getLogger(__name__)

# running/pending 任务超过该时长即视为中断（单页识别 10-60s，30 分钟足够宽松）
STALE_TASK_MINUTES = 30

# 本进程启动时刻（数据库时钟）。由 lifespan 在启动时写入：
# 早于本进程启动的任务不可能还活着，可立即回收，无需等满 STALE_TASK_MINUTES。
# 前提是单进程部署（本地 run.py / Dockerfile 的 uvicorn 均未使用 --workers）。
_PROCESS_STARTED_DB_TS: datetime | None = None


def set_process_start(db: Session) -> None:
    """记录本进程启动时刻（数据库时钟），供中断任务回收使用。"""
    global _PROCESS_STARTED_DB_TS
    try:
        _PROCESS_STARTED_DB_TS = db.execute(select(func.now())).scalar()
    except Exception:
        logger.warning("读取数据库时钟失败，中断任务回收将只按超时判定", exc_info=True)
        _PROCESS_STARTED_DB_TS = None


def reconcile_stale_tasks(
    db: Session,
    *,
    tenant_id: uuid.UUID | None = None,
    force_all: bool = False,
) -> int:
    """回收中断的 OCR 任务，避免任务行永久停在 running。

    背景：OCR 在进程内后台线程执行，服务重启（含 debug reload）或进程退出会让线程
    消失，但任务行仍是 running/pending；前端据此一直显示"识别中"并禁用触发按钮。

    force_all=True（服务启动时）：此时不可能有存活任务，全部置 failed；
    force_all=False（查询/触发时）：处理「超过 STALE_TASK_MINUTES」或「早于本进程
    启动时刻」的任务——后者在单进程部署下必然已中断，可让界面立刻恢复可用。

    Returns: 被回收的任务数
    """
    stmt = select(OcrTask).where(OcrTask.status.in_(("pending", "running")))
    if tenant_id is not None:
        stmt = stmt.where(OcrTask.tenant_id == tenant_id)
    if not force_all:
        conds = [OcrTask.start_time < func.now() - timedelta(minutes=STALE_TASK_MINUTES)]
        if _PROCESS_STARTED_DB_TS is not None:
            conds.append(OcrTask.start_time < _PROCESS_STARTED_DB_TS)
        stmt = stmt.where(or_(*conds))
    rows = db.execute(stmt).scalars().all()
    if not rows:
        return 0
    for t in rows:
        t.status = "failed"
        t.stage = "已中断"
        t.error = t.error or "任务中断（服务重启或识别进程退出），请重新触发 OCR"
        t.end_time = func.now()
        if t.done_count < t.total_count:
            t.failed_count = max(t.failed_count, t.total_count - t.done_count)
    # Task E4.2（Q6b）：同一批把证据层的 run 置 failed、running 页置 failed，
    # **live 档**重算文档状态 ⇒ 文档不会停在 done；off 档不碰证据层与文档。
    recovered = evidence.reconcile_evidence_state(
        db, task_ids=[t.id for t in rows], tenant_id=tenant_id
    )
    db.commit()
    logger.warning(
        "已回收 %d 个中断的 OCR 任务（证据 run %d / 页 %d / 文档 %d）",
        len(rows),
        recovered["runs"],
        recovered["pages"],
        recovered["documents"],
    )
    return len(rows)


def _apply_inferred_doc_type(
    db: Session,
    tenant_id: uuid.UUID,
    doc: Document,
    fields: dict,
) -> None:
    """OCR 完成后自动关联模型推测的文档类型（仅当当前类型为「其他」时）。

    规则：把模型推测的类型名（含显式别名）与已定义且激活（status=active）的
    文档类型做精确匹配，命中则更新 doc.doc_type 并同步 is_required；
    未命中任何已激活类型则保持原值，留给用户人工修改。
    """
    if doc.doc_type != DOC_OTHER:
        return
    inferred = (fields or {}).get("__inferred_doc_type__")
    if not inferred:
        return
    # 轻量清洗：去掉常见 LLM 输出尾巴（句号/顿号/空白等），再做规范名映射
    inferred_clean = str(inferred).strip().rstrip("。.，,、:：;； ")
    if not inferred_clean:
        return
    canonical = normalize_doc_type(db, inferred_clean, tenant_id=tenant_id)
    if not canonical:
        return
    active = db.execute(
        select(DocumentType.name, DocumentType.is_required).where(
            DocumentType.tenant_id == tenant_id,
            DocumentType.status == "active"
        )
    ).all()
    active_map = {name: bool(is_required) for name, is_required in active}
    if canonical in active_map and canonical != doc.doc_type:
        doc.doc_type = canonical
        doc.is_required = active_map[canonical]
        logger.info(
            "文档 %s 模型推测类型「%s」命中已激活类型，自动更新为「%s」",
            doc.file_name,
            inferred_clean,
            canonical,
        )


# ============ 触发入口 ============
def _prepare_profile(
    db: Session,
    tenant_id: uuid.UUID,
    doc_type: str,
    profile: str,
) -> dict:
    """解析某类型的生效增强点，并预渲染专属指令（任务启动时取快照）。"""
    data = resolve_ocr_profile(db, tenant_id, doc_type, profile)
    data["rendered_instructions"] = render_extra_instructions(
        db,
        tenant_id,
        doc_type,
        data,
    )
    return data


def start_ocr_for_doc(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    doc_id: uuid.UUID,
    profile: str = OCR_PROFILE_TYPE,
    *,
    correlation_id: str | None = None,
) -> OcrTask:
    """对单个文档启动 OCR（异步）。

    创建 OcrTask(scope=single_doc)，起后台线程处理，立即返回任务对象。
    profile="type" 使用该文档类型的 OCR 增强点（默认）；"base" 仅基础字段模板。
    correlation_id 未给出时读当前请求上下文；线程内显式重新绑定（裸线程不继承）。
    """
    doc = tenant_get(db, Document, doc_id, tenant_id)
    if doc is None:
        raise LookupError("文档不存在")
    rule_set = tenant_get(db, RuleSet, rule_set_id, tenant_id)
    contract = tenant_get(db, Contract, doc.contract_id, tenant_id)
    if rule_set is None or contract is None or contract.rule_set_id != rule_set_id:
        raise LookupError("文档不存在")

    # 先回收中断的旧任务，避免前端因陈旧 running 状态禁用触发按钮
    reconcile_stale_tasks(db, tenant_id=tenant_id)

    effective_correlation = _resolve_correlation(correlation_id)
    profile_data = _prepare_profile(db, tenant_id, doc.doc_type, profile)
    # E0.3：线程启动前用请求会话取一次开关快照与流水线版本，与任务行同一次 commit
    # 落库；线程内不再读设置（失败回退 {} + legacy-v1，不阻断创建）。
    flags_snapshot, pipeline_version = capture_task_context(db, tenant_id, "ocr")
    task = OcrTask(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        scope="single_doc",
        doc_id=doc_id,
        contract_id=doc.contract_id,
        total_count=1,
        stage="准备中",
        applied_config=build_applied_config(profile, {doc.doc_type: profile_data}),
        correlation_id=effective_correlation,
        pipeline_version=pipeline_version,
        feature_flags_snapshot=flags_snapshot,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    task_id = task.id

    # 起后台线程：使用独立 Session，不复用请求 session
    t = threading.Thread(
        target=_run_single_doc,
        args=(task_id, tenant_id, doc_id, profile_data, effective_correlation),
        name=f"ocr-single-{task_id}",
        daemon=True,
    )
    t.start()
    return task


def start_ocr_for_contract(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    contract_id: uuid.UUID,
    force: bool = False,
    profile: str = OCR_PROFILE_TYPE,
    *,
    correlation_id: str | None = None,
) -> OcrTask:
    """对合同下文档批量启动 OCR（异步）。

    force=False（默认）：仅处理 ocr_status=pending 的未识别文档；
    force=True：重置式重新识别，覆盖该合同下全部文档（含已 done/failed 的）。
    profile="type" 使用各文档类型的 OCR 增强点（默认）；"base" 仅基础字段模板。
    """
    contract = tenant_get(db, Contract, contract_id, tenant_id)
    if contract is None:
        raise LookupError("合同不存在")
    rule_set = tenant_get(db, RuleSet, rule_set_id, tenant_id)
    if rule_set is None or contract.rule_set_id != rule_set_id:
        raise LookupError("合同不存在")

    reconcile_stale_tasks(db, tenant_id=tenant_id)

    # E0.3：任务启动前取一次开关快照（与任务行同一次 commit 落库；线程内不再读设置）
    flags_snapshot, pipeline_version = capture_task_context(db, tenant_id, "ocr")
    mode = evidence.resolve_evidence_mode(flags_snapshot)

    stmt = select(Document).where(
        Document.tenant_id == tenant_id,
        Document.contract_id == contract_id,
    )
    if not force:
        # R2 裁决：**仅 live 档**把 partial 也当作"待识别"（有页没跑完的文档要能续跑）；
        # off 档逐字节不变（仍只挑 pending）。
        pending_statuses = ("pending", "partial") if mode == evidence.MODE_LIVE else ("pending",)
        stmt = stmt.where(Document.ocr_status.in_(pending_statuses))
    docs = db.execute(stmt).scalars().all()
    if not docs:
        raise ValueError("没有待识别的文档" if not force else "该合同下没有可重新识别的文档")

    # 按文档类型解析增强点（同一合同下可能含多种类型），并在任务启动时取快照
    profiles_by_type: dict[str, dict] = {}
    profiles_by_doc: dict[str, dict] = {}
    for d in docs:
        if d.doc_type not in profiles_by_type:
            profiles_by_type[d.doc_type] = _prepare_profile(
                db,
                tenant_id,
                d.doc_type,
                profile,
            )
        profiles_by_doc[str(d.id)] = profiles_by_type[d.doc_type]

    effective_correlation = _resolve_correlation(correlation_id)
    task = OcrTask(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        scope="contract_batch",
        contract_id=contract_id,
        total_count=len(docs),
        stage="准备中",
        applied_config=build_applied_config(profile, profiles_by_type),
        correlation_id=effective_correlation,
        pipeline_version=pipeline_version,
        feature_flags_snapshot=flags_snapshot,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    task_id = task.id
    doc_ids = [d.id for d in docs]

    t = threading.Thread(
        target=_run_batch,
        args=(task_id, tenant_id, doc_ids, profiles_by_doc, effective_correlation),
        name=f"ocr-batch-{task_id}",
        daemon=True,
    )
    t.start()
    return task


def _resolve_correlation(correlation_id: str | None) -> str:
    """解析本次任务的相关 ID：显式值 → 当前上下文 → 新生成（保证任务可串联）。"""
    return (
        normalize_correlation_id(correlation_id)
        or current_correlation_id()
        or new_correlation_id()
    )


# ============ 写入：旧链路写点 与 证据链路写点 ============


def _write_legacy_result(
    db: Session,
    tenant_id: uuid.UUID,
    doc: Document,
    r: dict,
    *,
    fields_transform: "callable | None" = None,
) -> dict:
    """旧链路写点（off / shadow 档用；语句顺序与重构前**逐字一致**）。

    ``evidence.v2_mode=off`` 时这是**唯一**写路径；``shadow`` 时它是"官方结果"，
    证据层另写一份影子数据（失败也不回改这里）。
    ``fields_transform`` 供审查链路保留既有的"文件名 ground truth 交叉校验"。
    """

    fields = r.get("fields", {})
    _apply_inferred_doc_type(db, tenant_id, doc, fields)
    normalized = normalize_document_fields(
        db, doc.doc_type, fields, tenant_id=tenant_id
    )
    if fields_transform is not None and isinstance(normalized, dict):
        normalized = fields_transform(normalized)
    doc.ocr_status = "done"
    doc.ocr_text = r.get("text", "")
    doc.has_stamp = r.get("has_stamp")
    doc.ocr_confidence = r.get("confidence", 0.0)
    doc.ocr_layout = r.get("layout", {}) or {}
    doc.extracted_fields = normalized
    doc.extracted_at = datetime.now()
    return {"ocr_status": doc.ocr_status, "fields": doc.extracted_fields}


def run_evidence_ocr(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    doc: Document,
    task: OcrTask,
    mode: str,
    key_fields: list[str] | None,
    extra_instructions: str | None,
    idempotency_key: str,
    runs_as: str = "ocr",
    fields_transform: "callable | None" = None,
) -> dict:
    """**live 档**编排：claim → 逐页 OCR（页级 checkpoint）→ 收尾 → 投影。

    **只重跑未完成页**：``resumable_page_numbers`` 给出页面清单，``process_document``
    带 ``page_scope`` 只处理这些页；``done`` 页不重读、不重跑（判据是页状态，不是 span 数）。

    shadow 档走 :func:`evidence_ingest_service.ingest_after_legacy`（旧结果先提交、
    影子一次性写入，失败不回改官方结果）。
    """

    if mode != evidence.MODE_LIVE:
        raise RuntimeError("本入口只服务 live 档（off 不进证据链路；shadow 走 ingest_after_legacy）")
    page_count = 1
    try:
        page_count = evidence.page_count_of(doc.file_path, doc.file_type)
    except Exception:
        logger.warning("读取页数失败（按 1 页处理）: %s", doc.file_path, exc_info=True)
    prompt_snapshot = evidence.build_prompt_identity(
        db, tenant_id, keys=evidence.prompt_keys_for(doc.file_type)
    )
    # 一次判定同时写进修订（不可变）与 run（run_kind 用冻结 5 值）
    ingest_source, run_kind = classify_ingest(doc.file_type, doc.file_path)
    ctx = evidence.begin_ingest(
        db,
        document=doc,
        mode=mode,
        ingest_source=ingest_source,
        run_kind=run_kind,
        page_count=page_count,
        flags_snapshot=task.feature_flags_snapshot,
        engine=getattr(get_ocr_client_safe(), "name", None) or "vlm_ocr",
        model_name=getattr(get_llm_client_safe(), "model", None),
        prompt_snapshot=prompt_snapshot,
        config={
            "dpi": 200,
            "profile": (getattr(task, "applied_config", None) or {}).get("profile"),
        },
        idempotency_key=idempotency_key,
    )
    db.commit()  # run + 页 claim 落库：中断后 reconcile / 续跑都看得见

    def _persist_page(material) -> None:
        evidence.ingest_page_material(db, ctx, material)
        db.commit()  # 页级 checkpoint：每页处理完立刻落库

    result: dict
    if not ctx.resume_scope:
        # 所有页都已 done：不重读、不重跑，只收尾（run 记为 done）
        result = {"success": True, "text": "", "fields": {}, "has_stamp": None,
                  "confidence": 0.0, "page_materials": []}
    else:
        result = process_document(
            doc,
            key_fields=key_fields,
            db=db,
            extra_instructions=extra_instructions,
            tenant_id=tenant_id,
            collect_materials=True,
            page_scope=ctx.resume_scope,
            on_page=_persist_page,
            windowed_text=True,
        )

    materials = [
        evidence.material_from_dict(item)
        for item in list(result.get("page_materials") or [])
    ]
    if result.get("page_materials") is not None and not any(
        material.fields for material in materials
    ):
        # 文本 PDF / DOCX：字段是**文档级**的（page_no=None）；扫描件逐页各自成候选
        document_fields = dict(result.get("document_fields") or result.get("fields") or {})
        if document_fields:
            evidence.persist_document_fields(
                db,
                ctx,
                document_fields,
                normalized_fields=normalize_document_fields(
                    db, doc.doc_type, document_fields, tenant_id=tenant_id
                ),
                origin="native_text" if ingest_source == "native_text" else "llm_field_extract",
            )
            db.commit()
    normalized = normalize_document_fields(
        db, doc.doc_type, result.get("fields", {}) or {}, tenant_id=tenant_id
    )
    if fields_transform is not None and isinstance(normalized, dict):
        # 审查链路的文件名 ground truth 交叉校验（防合同号末位误识）：仍由投影统一落列
        normalized = fields_transform(normalized)
    replace_fields = len(ctx.resume_scope) >= int(ctx.expected_page_count or 0)
    truncated = bool(result.get("truncated"))
    if not result.get("success"):
        final_status = "failed"
    elif truncated:
        # Q7⑤：抽取仍有窗口失败 ⇒ 该次抽取**不完整**，绝不静默截断、绝不标 done
        final_status = "partial"
    else:
        final_status = "done"
    outcome = evidence.finish_ingest(
        db,
        ctx,
        materials=materials,
        run_status=final_status,
        error=None if result.get("success") else str(result.get("error") or "OCR 失败"),
        stats={
            "pages": len(materials),
            "spans": sum(len(material.lines or []) for material in materials),
            "fields": len(normalized or {}),
            "confidence": result.get("confidence"),
            "has_stamp": result.get("has_stamp"),
            "resumed": len(ctx.resume_scope) < int(ctx.expected_page_count or 0),
            "runs_as": runs_as,
            "prompt_output_truncated": truncated,
            "prompt_windows": result.get("windows"),
        },
        run_fields=normalized if result.get("success") else None,
        has_stamp=result.get("has_stamp"),
        confidence=result.get("confidence"),
        replace_fields=replace_fields,
        run_page_texts={
            int(material.page_no): str(material.text or "")
            for material in materials
            if material.text
        },
    )
    if result.get("success"):
        _apply_inferred_doc_type(db, tenant_id, doc, result.get("fields", {}) or {})
        doc.extracted_at = datetime.now()
    db.commit()
    # E4.3 质量门：**已提交后**、独立事务、绝不 raise；逐页 VLM 原文由本次 run 传入
    # （证据表按 E4.2 的设计只落原文哈希与页区间，不留正文）。
    _record_quality_gate(
        db,
        document=doc,
        revision=ctx.revision,
        run=ctx.run,
        mode=mode,
        page_texts={
            int(material.page_no): str(material.text or "") for material in materials
        },
    )
    return {"result": result, "outcome": outcome, "ctx": ctx}


def run_shadow_ocr(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    doc: Document,
    task: Any,
    key_fields: list[str] | None,
    extra_instructions: str | None,
    idempotency_key: str,
    fields_transform: "callable | None" = None,
    runs_as: str = "shadow",
) -> dict:
    """**shadow 档**统一入口：只识别一次，先写官方结果（旧链路）再写影子证据。

    顺序是关键：``_write_legacy_result`` + ``commit`` 之后才动证据层 ⇒ 影子写失败
    **不可能**回改官方结果（只落 shadow failure 标记）。单文档、批量、审查链路共用本函数。
    """

    result = process_document(
        doc,
        key_fields=key_fields,
        db=db,
        extra_instructions=extra_instructions,
        tenant_id=tenant_id,
        collect_materials=True,
        windowed_text=True,
    )
    if not result.get("success"):
        return {"result": result, "shadow": None}
    _write_legacy_result(
        db, tenant_id, doc, result, fields_transform=fields_transform
    )
    db.commit()
    _run_shadow_ingest(
        db,
        tenant_id=tenant_id,
        doc=doc,
        task=task,
        key_fields=key_fields,
        extra_instructions=extra_instructions,
        idempotency_key=idempotency_key,
        result=result,
        runs_as=runs_as,
    )
    return {"result": result, "shadow": True}


def get_ocr_client_safe():
    """取 OCR 客户端（只为 run 记录引擎名；取不到就返回 None，不阻断识别）。"""

    try:
        from ..ocr_client import get_ocr_client

        return get_ocr_client()
    except Exception:  # pragma: no cover
        return None


def get_llm_client_safe():
    try:
        from ..llm_client import get_llm_client

        return get_llm_client()
    except Exception:  # pragma: no cover
        return None


def mark_evidence_failed(
    db: Session, tenant_id: uuid.UUID, doc_id: uuid.UUID, error: str
) -> None:
    """live 档异常收尾：run 置 failed、running 页置 failed、重算文档状态（**非 done**）。

    这是 live 档异常路径上唯一改文档状态的地方（``apply_document_ocr_status`` 仍在其内部）。
    """

    doc = tenant_get(db, Document, doc_id, tenant_id)
    if doc is None:
        return
    revision = projection.current_revision(db, doc)
    if revision is None:
        return
    run = evidence.latest_run(db, revision)
    pages = list(evidence.pages_of_revision(db, revision).values())
    if run is not None and run.status in ("pending", "running"):
        evidence.finish_run(db, run, status="failed", error=str(error)[:500])
    for page in pages:
        if page.ingest_status == "running":
            evidence.mark_page(db, page, "failed", error=evidence.PAGE_ERROR_INTERRUPTED)
    if run is not None and evidence.resolve_evidence_mode(run.feature_flags_snapshot) == evidence.MODE_LIVE:
        evidence.apply_document_ocr_status(
            db, doc, pages, run, getattr(revision, "page_count", None)
        )
    db.commit()


# ============ 后台线程 ============
def _run_single_doc(
    task_id: uuid.UUID,
    tenant_id: uuid.UUID,
    doc_id: uuid.UUID,
    profile_data: dict | None = None,
    correlation_id: str | None = None,
) -> None:
    """线程入口：绑定相关 ID 后处理单个文档 OCR。"""
    with correlation_context(correlation_id):
        _process_single_doc(task_id, tenant_id, doc_id, profile_data)


def _process_single_doc(
    task_id: uuid.UUID,
    tenant_id: uuid.UUID,
    doc_id: uuid.UUID,
    profile_data: dict | None = None,
) -> None:
    """后台线程：处理单个文档 OCR。独立 db session。"""
    db = SessionLocal()
    mode = evidence.MODE_OFF
    try:
        bind_tenant(db, tenant_id)
        task = tenant_get(db, OcrTask, task_id, tenant_id)
        doc = tenant_get(db, Document, doc_id, tenant_id)
        if task is None or doc is None:
            logger.error("OCR 任务 %s: 任务或文档不存在", task_id)
            return
        mode = evidence.resolve_evidence_mode(task.feature_flags_snapshot)

        task.status = "running"
        task.stage = f"识别中: {doc.file_name}"
        db.commit()

        field_list = (profile_data or {}).get("field_list") or resolve_field_template(
            db, tenant_id, doc.doc_type
        )
        extra = (profile_data or {}).get("rendered_instructions")

        if mode == evidence.MODE_OFF:
            r = process_document(
                doc, key_fields=field_list, db=db,
                extra_instructions=extra, tenant_id=tenant_id,
            )
            if r.get("success"):
                _write_legacy_result(db, tenant_id, doc, r)
                task.success_count = 1
                task.done_count = 1
            else:
                doc.ocr_status = "failed"
                task.failed_count = 1
                task.done_count = 1
                task.failures = [
                    {
                        "doc_id": str(doc_id),
                        "file_name": doc.file_name,
                        "error": r.get("error", "未知错误"),
                    }
                ]
        elif mode == evidence.MODE_SHADOW:
            shadow = run_shadow_ocr(
                db, tenant_id=tenant_id, doc=doc, task=task,
                key_fields=field_list, extra_instructions=extra,
                idempotency_key=evidence.task_run_key("ocr-task", task_id),
            )
            if shadow["result"].get("success"):
                task.success_count = 1
                task.done_count = 1
            else:
                doc.ocr_status = "failed"
                task.failed_count = 1
                task.done_count = 1
                task.failures = [
                    {
                        "doc_id": str(doc_id),
                        "file_name": doc.file_name,
                        "error": shadow["result"].get("error", "未知错误"),
                    }
                ]
        else:
            outcome = run_evidence_ocr(
                db,
                tenant_id=tenant_id,
                doc=doc,
                task=task,
                mode=mode,
                key_fields=field_list,
                extra_instructions=extra,
                idempotency_key=evidence.task_run_key("ocr-task", task_id),
            )
            if outcome["result"].get("success"):
                task.success_count = 1
                task.done_count = 1
            else:
                task.failed_count = 1
                task.done_count = 1
                task.failures = [
                    {
                        "doc_id": str(doc_id),
                        "file_name": doc.file_name,
                        "error": outcome["result"].get("error", "未知错误"),
                    }
                ]

        task.progress = 100
        task.status = "completed"
        task.stage = "完成"
        task.end_time = datetime.now()
        db.commit()
        _emit_ocr_summary(db, task)
    except Exception as e:
        db.rollback()
        logger.error("OCR 任务 %s 失败: %s", task_id, e, exc_info=True)
        try:
            task = tenant_get(db, OcrTask, task_id, tenant_id)
            if task is not None:
                task.status = "failed"
                task.error = str(e)
                task.end_time = datetime.now()
                db.commit()
                if mode != evidence.MODE_OFF:
                    mark_evidence_failed(db, tenant_id, doc_id, str(e))
                _emit_ocr_summary(db, task, reason_code="ocr_error")
        except Exception:
            logger.error("回写 OCR 失败状态时出错", exc_info=True)
    finally:
        db.close()


def _run_shadow_ingest(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    doc: Document,
    task: OcrTask,
    key_fields: list[str] | None,
    extra_instructions: str | None,
    idempotency_key: str,
    result: dict | None = None,
    runs_as: str = "shadow",
) -> None:
    """shadow 档：旧结果**已提交**后写影子证据；失败只记 shadow failure，绝不回改旧结果。"""

    # 官方结果已在上一步 commit ⇒ 这里任何失败都**不可能**回改旧结果（两个独立事务）。
    try:
        payload = dict(result or {})
        ingest_source, run_kind = classify_ingest(doc.file_type, doc.file_path)
        normalized = normalize_document_fields(
            db, doc.doc_type, payload.get("fields", {}) or {}, tenant_id=tenant_id
        )
        evidence.ingest_after_legacy(
            db,
            doc,
            payload,
            mode=evidence.MODE_SHADOW,
            ingest_source=ingest_source,
            run_kind=run_kind,
            flags_snapshot=task.feature_flags_snapshot,
            engine="vlm_ocr",
            model_name=getattr(get_llm_client_safe(), "model", None),
            prompt_snapshot=evidence.build_prompt_identity(
                db, tenant_id, keys=evidence.prompt_keys_for(doc.file_type)
            ),
            config={"dpi": 200, "runs_as": runs_as},
            idempotency_key=idempotency_key,
            page_count=evidence.page_count_of(doc.file_path, doc.file_type),
            run_fields=normalized,
            normalized_fields=normalized,
        )
        db.commit()
    except Exception as exc:
        db.rollback()
        fresh = tenant_get(db, Document, doc.id, tenant_id)
        if fresh is not None:
            # 影子失败也不改官方结果：run 标 failed + 只写标记列 + 日志
            try:
                revision = projection.current_revision(db, fresh)
                if revision is not None:
                    shadow_run = evidence.latest_run(db, revision)
                    if shadow_run is not None and shadow_run.status in ("pending", "running"):
                        evidence.finish_run(db, shadow_run, status="failed", error=str(exc)[:500])
                        db.commit()
                projection.record_shadow_failure(
                    db, fresh, error=str(exc), mode=evidence.MODE_SHADOW
                )
                db.commit()
            except Exception:  # pragma: no cover - 标记写不进去也不能影响主流程
                db.rollback()
                logger.error("shadow failure 标记写入失败", exc_info=True)
        return
    # E4.3 质量门：影子写入**已提交后**、独立事务、只写影子 run 的 stats（不写 canonical）；
    # 门失败只记录，绝不回改官方结果。
    _record_quality_gate(
        db,
        document=doc,
        mode=evidence.MODE_SHADOW,
        page_texts={
            int(material.get("page_no")): str(material.get("text") or "")
            for material in list(payload.get("page_materials") or [])
            if material.get("page_no") is not None
        },
    )


def _record_quality_gate(
    db: Session,
    *,
    document: Document,
    mode: str,
    page_texts: dict | None = None,
    revision: Any = None,
    run: Any = None,
) -> dict | None:
    """E4.3 质量门调用点（两处共用）。

    ``off`` 档**一次都不会走到这里**（调用点前置判断，旧链路逐字节不变）；
    ``shadow`` 只写影子 run 的 ``stats["quality"]``；``live`` 额外落 canonical
    ``conflicting``。门契约是**绝不 raise**，这里再兜一层，保证质量门永远不会改变
    OCR / 影子结果。
    """

    try:
        return evidence_quality_gate.evaluate_and_record(
            db,
            document=document,
            revision=revision,
            run=run,
            mode=mode,
            page_texts=page_texts,
        )
    except Exception:  # pragma: no cover - 门内部已兜底，这是最后一道
        logger.warning("质量门调用失败（忽略，不影响 OCR 结果）", exc_info=True)
        try:
            db.rollback()
        except Exception:  # pragma: no cover
            pass
        return None


def _run_batch(
    task_id: uuid.UUID,
    tenant_id: uuid.UUID,
    doc_ids: list[uuid.UUID],
    profiles_by_doc: dict[str, dict] | None = None,
    correlation_id: str | None = None,
) -> None:
    """线程入口：绑定相关 ID 后批量处理多个文档。"""
    with correlation_context(correlation_id):
        _process_batch(task_id, tenant_id, doc_ids, profiles_by_doc)


def _process_batch(
    task_id: uuid.UUID,
    tenant_id: uuid.UUID,
    doc_ids: list[uuid.UUID],
    profiles_by_doc: dict[str, dict] | None = None,
) -> None:
    """后台线程：批量处理多个文档。独立 db session。"""
    db = SessionLocal()
    mode = evidence.MODE_OFF
    try:
        bind_tenant(db, tenant_id)
        task = tenant_get(db, OcrTask, task_id, tenant_id)
        if task is None:
            logger.error("OCR 任务 %s: 任务不存在", task_id)
            return
        mode = evidence.resolve_evidence_mode(task.feature_flags_snapshot)

        task.status = "running"
        db.commit()

        total = len(doc_ids)
        failures: list[dict] = []
        success = 0
        failed = 0

        for i, doc_id in enumerate(doc_ids):
            doc = tenant_get(db, Document, doc_id, tenant_id)
            if doc is None:
                failed += 1
                failures.append(
                    {
                        "doc_id": str(doc_id),
                        "file_name": "(已删除)",
                        "error": "文档不存在",
                    }
                )
                continue

            task.stage = f"识别中 ({i + 1}/{total}): {doc.file_name}"
            db.commit()

            try:
                pdata = (profiles_by_doc or {}).get(str(doc_id)) or {}
                field_list = pdata.get("field_list") or resolve_field_template(
                    db, tenant_id, doc.doc_type
                )
                extra = pdata.get("rendered_instructions")
                if mode == evidence.MODE_OFF:
                    r = process_document(
                        doc, key_fields=field_list, db=db,
                        extra_instructions=extra, tenant_id=tenant_id,
                    )
                    if r.get("success"):
                        _write_legacy_result(db, tenant_id, doc, r)
                        success += 1
                    else:
                        doc.ocr_status = "failed"
                        failed += 1
                        failures.append(
                            {
                                "doc_id": str(doc_id),
                                "file_name": doc.file_name,
                                "error": r.get("error", "未知错误"),
                            }
                        )
                elif mode == evidence.MODE_SHADOW:
                    shadow = run_shadow_ocr(
                        db, tenant_id=tenant_id, doc=doc, task=task,
                        key_fields=field_list, extra_instructions=extra,
                        idempotency_key=evidence.task_run_key("ocr-task", task_id, doc_id),
                        runs_as="shadow",
                    )
                    if shadow["result"].get("success"):
                        success += 1
                    else:
                        failed += 1
                        failures.append(
                            {
                                "doc_id": str(doc_id),
                                "file_name": doc.file_name,
                                "error": shadow["result"].get("error", "未知错误"),
                            }
                        )
                else:
                    outcome = run_evidence_ocr(
                        db,
                        tenant_id=tenant_id,
                        doc=doc,
                        task=task,
                        mode=mode,
                        key_fields=field_list,
                        extra_instructions=extra,
                        idempotency_key=evidence.task_run_key("ocr-task", task_id, doc_id),
                    )
                    if outcome["result"].get("success"):
                        success += 1
                    else:
                        failed += 1
                        failures.append(
                            {
                                "doc_id": str(doc_id),
                                "file_name": doc.file_name,
                                "error": outcome["result"].get("error", "未知错误"),
                            }
                        )
            except Exception as e:
                if mode == evidence.MODE_LIVE:
                    logger.warning("文档 %s 证据采集失败: %s", doc_id, e, exc_info=True)
                    mark_evidence_failed(db, tenant_id, doc_id, str(e))
                else:
                    doc.ocr_status = "failed"
                failed += 1
                failures.append(
                    {
                        "doc_id": str(doc_id),
                        "file_name": doc.file_name,
                        "error": str(e),
                    }
                )

            db.commit()
            task.done_count = i + 1
            task.success_count = success
            task.failed_count = failed
            task.failures = failures
            task.progress = int((i + 1) / max(total, 1) * 100)
            db.commit()

        task.status = "completed"
        task.stage = f"完成: 成功 {success}/{total}, 失败 {failed}"
        task.end_time = datetime.now()
        db.commit()
        _emit_ocr_summary(db, task, reason_code="partial_failure" if failed else "ok")
    except Exception as e:
        db.rollback()
        logger.error("OCR 任务 %s 失败: %s", task_id, e, exc_info=True)
        try:
            task = tenant_get(db, OcrTask, task_id, tenant_id)
            if task is not None:
                task.status = "failed"
                task.error = str(e)
                task.end_time = datetime.now()
                db.commit()
                _emit_ocr_summary(db, task, reason_code="ocr_error")
        except Exception:
            logger.error("回写 OCR 失败状态时出错", exc_info=True)
    finally:
        db.close()


def _emit_ocr_summary(db: Session, task: OcrTask, *, reason_code: str | None = None) -> None:
    """OCR 终态写一条指标汇总事件（best-effort：失败只 warning，不影响识别）。"""
    from .refactor_metrics import record_ocr_summary

    try:
        record_ocr_summary(
            db, task, reason_code=reason_code, correlation_id=task.correlation_id
        )
        db.commit()
    except Exception:  # pragma: no cover - 指标失败不影响识别
        logger.warning("OCR 指标事件写入失败（不影响识别）: task=%s", task.id, exc_info=True)
        db.rollback()


# ============ 查询 ============
def list_ocr_tasks(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    contract_id: Optional[uuid.UUID] = None,
    limit: int = 50,
) -> list[OcrTask]:
    """查询 OCR 任务列表（按 rule_set_id 过滤，可按 contract_id 二次过滤）。"""
    if tenant_get(db, RuleSet, rule_set_id, tenant_id) is None:
        raise LookupError("规则集不存在")
    if contract_id is not None:
        contract = tenant_get(db, Contract, contract_id, tenant_id)
        if contract is None or contract.rule_set_id != rule_set_id:
            raise LookupError("合同不存在")
    q = select(OcrTask).where(
        OcrTask.tenant_id == tenant_id,
        OcrTask.rule_set_id == rule_set_id,
    )
    if contract_id is not None:
        q = q.where(OcrTask.contract_id == contract_id)
    q = q.order_by(OcrTask.created_at.desc()).limit(limit)
    return list(db.execute(q).scalars().all())


def get_ocr_task(
    db: Session,
    tenant_id: uuid.UUID,
    task_id: uuid.UUID,
) -> Optional[OcrTask]:
    """查询单个 OCR 任务。"""
    return tenant_get(db, OcrTask, task_id, tenant_id)
