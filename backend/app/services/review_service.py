"""审查推理服务：执行 4 类检查并生成结果。

检查类型：
1. 齐套性：必备文件是否齐全
2. 基础判断（印章）：印章有无
3. 信息准确性：跨文档字段比对 + 一对多总额比对
4. 时间逻辑：时间顺序校验（协议⊇合同<报关<提单/签收；收≤付；入库≥出库）

三态结果：pass / fail / unverifiable
- 字段无法提取 → unverifiable
- 超容差 → fail
- 容差内 → pass
"""

from __future__ import annotations

import logging
import re
import threading
import uuid
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..config import settings
from ..database import bind_tenant
from ..constants import (
    CHECK_ACCURACY,
    CHECK_COMPLETENESS,
    CHECK_STAMP,
    CHECK_TIME_LOGIC,
    DOC_AGENCY_AGREEMENT,
    DOC_CUSTOMS_DECLARATION,
    DOC_ENTRUST_CONFIRM,
    DOC_PAY_VOUCHER,
    DOC_RECEIPT,
    DOC_RECEIVE_VOUCHER,
    DOC_VAT_INVOICE,
    DOC_WAYBILL,
    DOC_WAREHOUSE_INOUT,
    STAMP_REQUIREMENTS,
)
from ..models import Contract, Document, ReviewResult, ReviewTask, Rule, RuleSnapshot
from ..observability import (
    correlation_context,
    current_correlation_id,
    new_correlation_id,
    normalize_correlation_id,
)
from .contract_normalizer import extract_contract_numbers, normalize_contract_no
from .field_extraction_service import (
    aggregate_amount,
    cross_validate_contract_no,
    parse_date,
)
from .ocr_service import (
    OCR_PROFILE_TYPE,
    process_document,
    render_extra_instructions,
    resolve_field_template,
    resolve_ocr_profile,
)
from .doc_normalizer import normalize_document_fields, normalize_party_name
from .settings_service import get_setting, get_pipeline_flags
from .suggestion_service import build_suggestion_llm
from . import (
    correction_ledger,
    evidence_gap_resolver,
    evidence_ingest_service,
    evidence_planner,
    evidence_retriever,
    legacy_branch_probe as probe,
    ocr_task_service,
    result_meta,
    review_version_pin,
)
from .refactor_metrics import capture_task_context
from ..tenant_scope import tenant_get

logger = logging.getLogger(__name__)

# 判定结论取值（与 review_judge 一致）：人工纠正只能落到这三态
_VERDICTS = ("pass", "fail", "unverifiable")


# ============ 中断任务回收（审查任务同样跑在进程内后台线程） ============
# running 审查任务超过该时长即视为中断（单合同审查通常 < 5 分钟，30 分钟足够宽松）
REVIEW_STALE_TASK_MINUTES = 30

# 本进程启动时刻（数据库时钟），由 lifespan 启动时写入；早于该时刻的任务不可能还活着。
# 前提是单进程部署（本地 run.py / Dockerfile 的 uvicorn 均未使用 --workers）。
_PROCESS_STARTED_DB_TS: Optional[datetime] = None


def set_process_start(db: Session) -> None:
    """记录本进程启动时刻（数据库时钟），供中断审查任务回收使用。"""
    global _PROCESS_STARTED_DB_TS
    try:
        _PROCESS_STARTED_DB_TS = db.execute(select(func.now())).scalar()
    except Exception:
        logger.warning("读取数据库时钟失败，中断审查任务回收将只按超时判定", exc_info=True)
        _PROCESS_STARTED_DB_TS = None


def reconcile_stale_review_tasks(
    db: Session,
    *,
    tenant_id: uuid.UUID | None = None,
    force_all: bool = False,
) -> int:
    """回收中断的审查任务，避免任务行永久停在 running。

    与 OCR 任务同理（见 ocr_task_service.reconcile_stale_tasks）：审查管线跑在进程内
    后台线程，服务重启（含 debug reload）或进程退出会让线程消失，而任务行仍是
    running —— 前端的任务列表会一直显示"执行中"，人工也无法判断是否失败。

    force_all=True（服务启动时）：此刻不可能有存活任务，全部置 failed；
    force_all=False（查询/触发时）：只处理「超过 REVIEW_STALE_TASK_MINUTES」或
    「早于本进程启动时刻」的任务——后者在单进程部署下必然已中断。

    Returns: 被回收的任务数
    """
    stmt = select(ReviewTask).where(ReviewTask.status.in_(("pending", "running")))
    if tenant_id is not None:
        stmt = stmt.where(ReviewTask.tenant_id == tenant_id)
    if not force_all:
        conds = [ReviewTask.start_time < func.now() - timedelta(minutes=REVIEW_STALE_TASK_MINUTES)]
        if _PROCESS_STARTED_DB_TS is not None:
            conds.append(ReviewTask.start_time < _PROCESS_STARTED_DB_TS)
        stmt = stmt.where(or_(*conds))
    rows = db.execute(stmt).scalars().all()
    if not rows:
        return 0
    for t in rows:
        t.status = "failed"
        t.stage = "已中断"
        t.error = t.error or "任务中断（服务重启或审查进程退出），请重新发起审查"
        t.end_time = func.now()
    db.commit()
    logger.warning("已回收 %d 个中断的审查任务", len(rows))
    return len(rows)


# ============ 辅助函数 ============
def _docs_by_type(docs: list[Document], doc_type: str) -> list[Document]:
    return [d for d in docs if d.doc_type == doc_type]


def _get_field(doc: Document, key: str, aliases: list[str] | None = None):
    """从文档的 extracted_fields 取字段值，支持别名。"""
    fields = doc.extracted_fields or {}
    if key in fields and fields[key] is not None and str(fields[key]).strip():
        return fields[key]
    for alias in (aliases or []):
        if alias in fields and fields[alias] is not None and str(fields[alias]).strip():
            return fields[alias]
    return None


def _amount_diff_pct(actual: float, expected: float) -> float:
    """计算差额百分比。"""
    if expected == 0:
        return 0.0 if actual == 0 else 100.0
    return abs(actual - expected) / expected * 100.0


def _compare_amount(
    actual: Optional[float],
    expected: Optional[float],
    tolerance_percent: float,
) -> tuple[str, Optional[float]]:
    """比较两个金额，返回 (结果, 差额)。"""
    if actual is None or expected is None:
        return "unverifiable", None
    diff = actual - expected
    pct = _amount_diff_pct(actual, expected)
    return ("pass" if pct <= tolerance_percent else "fail"), diff


def _compare_dates(
    earlier: Optional[str],
    later: Optional[str],
    allow_same_day: bool = True,
) -> str:
    """比较两个日期：earlier 应 <= later。返回 pass/fail/unverifiable。"""
    if earlier is None or later is None:
        return "unverifiable"
    try:
        d1 = datetime.fromisoformat(earlier).date()
        d2 = datetime.fromisoformat(later).date()
    except Exception:
        return "unverifiable"
    if d1 < d2:
        return "pass"
    if d1 == d2:
        return "pass" if allow_same_day else "fail"
    return "fail"


# ============ 主流程 ============
def start_review(
    db: Session,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    contract_id: uuid.UUID,
    snapshot_id: Optional[uuid.UUID] = None,
    *,
    correlation_id: str | None = None,
    rule_set_version_id: Optional[uuid.UUID] = None,
    pin_source: str | None = None,
    snapshot_extra: Optional[dict] = None,
    force_legacy: bool = False,
) -> ReviewTask:
    """启动审查任务（异步后台线程执行，立即返回任务）。

    完整流程：OCR → 字段提取 → 4 类检查 → 生成建议 → 持久化结果。
    correlation_id 未给出时读当前请求上下文；线程内显式重新绑定（裸线程不继承）。

    Task E3.3（Q3）：在**同一请求事务内、建任务行之前**解析一次"active published 版本"
    并固定（``rule_set_version_id`` / ``graph_projection_id`` / ``pipeline_snapshot``），
    与任务行**同一次 commit**（原子可见）。只读解析 + 一条 INSERT，不引入新事务、不加锁
    ——版本行不可变 + ``uq_rule_set_versions_published`` 保证解析与提交之间发布不会使 pin 失效。
    """
    contract = tenant_get(db, Contract, contract_id, tenant_id)
    if contract is None:
        raise LookupError(f"合同不存在: {contract_id}")
    if snapshot_id is not None:
        snapshot = tenant_get(db, RuleSnapshot, snapshot_id, tenant_id)
        if snapshot is None or snapshot.rule_set_id != contract.rule_set_id:
            raise LookupError(f"图谱快照不存在: {snapshot_id}")

    # 先回收中断的旧任务，避免任务列表被陈旧 running 行污染
    reconcile_stale_review_tasks(db, tenant_id=tenant_id)

    effective_correlation = (
        normalize_correlation_id(correlation_id)
        or current_correlation_id()
        or new_correlation_id()
    )
    # E0.3 + E3.3：线程启动前用请求会话取**一次**开关快照与流水线版本。E3.3 起同一次
    # 读取既作为任务启动上下文、也作为版本固定（pin）的开关来源（R-o3：修掉未传 rule_set_id
    # 导致"规则集白名单永不命中"的既有缺陷），并与任务行同一次 commit 落库。
    flags = get_pipeline_flags(db, tenant_id, rule_set_id=contract.rule_set_id)
    # v0.6.1 最终产品入口固定使用版本 pin + 版本图读径，不再让历史 off/shadow/canary
    # 配置把已发布版本静默降回 legacy 审查。
    from .settings_service import finalized_product_flags

    flags = finalized_product_flags(
        flags,
        "review.version_pinned_mode",
        "graph.projection_v2_mode",
        "evidence.v2_mode",
        "review.evidence_plan_v2_mode",
        "review.evidence_bundle_v2_mode",
    )
    flags_snapshot, pipeline_version = capture_task_context(
        db, tenant_id, "review", rule_set_id=contract.rule_set_id, snapshot=flags
    )
    # 版本固定（只读解析；失败按严格档语义抛 ReviewVersionError ⇒ 路由 409）
    pin = review_version_pin.resolve_review_pin(
        db,
        tenant_id,
        contract.rule_set_id,
        flags=flags,
        pipeline_version=pipeline_version,
        explicit_version_id=rule_set_version_id,
        # 显式指定版本 ⇒ pin 来源是 explicit（不是"解析到的 active"），重放另给 replay
        pin_source=pin_source
        or (
            review_version_pin.PIN_SOURCE_EXPLICIT
            if rule_set_version_id is not None
            else review_version_pin.PIN_SOURCE_ACTIVE
        ),
        snapshot_id=snapshot_id,
        snapshot_extra=snapshot_extra,
        force_legacy=force_legacy,
        # 不在产品入口强制覆盖严格档：当前构图链路的发布物仍是
        # RuleSnapshot，因此无 V2 published version 时需保留显式 legacy 兼容语义。
        # 需要强制 V2 版本的部署仍可通过
        # review.version_pinned_require_version=true 拒绝启动。
        require_version=None,
    )
    # “图谱构建完成即生效”的兼容契约：如果尚无 V2 发布版本，
    # 将本规则集最近一次成功构建的 legacy 图谱快照固定到任务。
    # 这防止 worker 执行期间再次构图而读到另一张图，也不会把快照伪装成
    # 具有完整执行计划的 V2 published version。
    effective_snapshot_id = snapshot_id
    pin_snapshot = dict(pin.snapshot)
    if (
        effective_snapshot_id is None
        and pin.legacy_version_mode
        and pin.legacy_reason == review_version_pin.REASON_NO_PUBLISHED
    ):
        latest_snapshot = db.execute(
            select(RuleSnapshot)
            .where(
                RuleSnapshot.tenant_id == tenant_id,
                RuleSnapshot.rule_set_id == contract.rule_set_id,
                RuleSnapshot.graph_id.is_not(None),
            )
            .order_by(RuleSnapshot.snapshot_time.desc())
            .limit(1)
        ).scalars().first()
        if latest_snapshot is not None:
            effective_snapshot_id = latest_snapshot.id
            pin_snapshot["legacy_snapshot_id"] = str(latest_snapshot.id)

    # 创建任务（pin 与任务行同一次 commit）
    task = ReviewTask(
        tenant_id=tenant_id,
        contract_id=contract_id,
        snapshot_id=effective_snapshot_id,
        status="running",
        progress=0,
        stage="初始化",
        start_time=datetime.now(),
        summary={},
        correlation_id=effective_correlation,
        pipeline_version=pipeline_version,
        feature_flags_snapshot=flags_snapshot,
        rule_set_version_id=pin.version_id,
        graph_projection_id=pin.projection_id,
        pipeline_snapshot=pin_snapshot,
        legacy_version_mode=pin.legacy_version_mode,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    task_id = task.id

    # 后台线程：使用独立的 DB Session 执行管线（避免请求结束后 session 被关闭）。
    # pin 已经落库 ⇒ 线程只从任务行读（"运行中发布不影响任务"的机械保证）。
    from ..database import SessionLocal as SessionFactory

    def _run_in_thread():
        with correlation_context(effective_correlation):
            _run_review_thread(
                SessionFactory,
                tenant_id,
                task_id,
                contract_id,
                effective_snapshot_id,
            )

    t = threading.Thread(target=_run_in_thread, name=f"review-{task_id}", daemon=True)
    t.start()

    return task


def replay_review(
    db: Session,
    tenant_id: uuid.UUID,
    user_id: uuid.UUID,
    task_id: uuid.UUID,
) -> ReviewTask:
    """历史重放：用一个**新任务**复现源任务的规则 / 图谱读径（Q5 裁决）。

    复制源任务的 **pin**（``rule_set_version_id`` / ``graph_projection_id`` 的语义），
    **不复制**结果与状态（重放产生新结果行）；``pin_source="replay"``、
    ``summary["replay_of"]`` 留痕。

    "找不到"的优先级（Q5）：

    - **版本事实缺失 ⇒ 明确失败**（``ReviewVersionError`` ⇒ 409）：无法从原文重建同一个
      版本语义，绝不静默换用当前规则；
    - **版本在但图缺 ⇒ 先重建一次**（复用 E3.2 的 ``reconcile_version_graph``，不新增写点），
      失败 ⇒ 任务 ``failed`` + ``version_graph_unavailable`` + **零结果行、零 live 回退**；
    - **legacy 源任务 ⇒ 保持 snapshot_id + live 规则**（忠实复现源任务的读法），
      此时不做任何版本固定。

    prompt / model 漂移只**如实标注**（``replay_drift``），不假装确定。

    Raises:
        LookupError: 源任务不存在 / 不属于本租户（路由 404）。
        ReviewVersionError: 源任务的版本事实已不存在（路由 409）。
    """

    source = tenant_get(db, ReviewTask, task_id, tenant_id)
    if source is None:
        raise LookupError(f"审查任务不存在: {task_id}")
    contract = tenant_get(db, Contract, source.contract_id, tenant_id)
    if contract is None:  # pragma: no cover - 任务随合同级联删除，正常读不到
        raise LookupError(f"合同不存在: {source.contract_id}")

    source_snapshot = source.pipeline_snapshot if isinstance(source.pipeline_snapshot, dict) else {}
    drift = review_version_pin.replay_drift(db, tenant_id, source_snapshot)
    extra = {
        "replay_of": str(source.id),
        "replay_drift": drift,
        "replay_source": {
            "legacy_version_mode": bool(source.legacy_version_mode),
            "legacy_reason": source_snapshot.get("legacy_reason"),
            "pin_source": source_snapshot.get("pin_source"),
            "snapshot_id": str(source.snapshot_id) if source.snapshot_id else None,
        },
    }

    version_id = source.rule_set_version_id
    if version_id is not None:
        # 版本事实必须仍在：不在就明确失败（无法重建同一版本语义）
        facts = review_version_pin.load_version_facts(
            db, tenant_id=tenant_id, version_id=version_id
        )
        if facts is None:
            # Q5 / Lead 裁决：**pin 无法复现就显式失败**，绝不静默改用当前 live 规则。
            # 机读码统一为 ``replay_pin_unavailable``（路由 409），原始原因码进 details。
            raise review_version_pin.ReviewVersionError(
                f"源任务的规则版本事实已不存在，无法重放: {version_id}",
                code=review_version_pin.REASON_REPLAY_PIN_UNAVAILABLE,
                details={
                    "reason_code": review_version_pin.REASON_VERSION_FACTS_MISSING,
                    "version_id": str(version_id),
                    "source_task_id": str(source.id),
                },
            )
        return start_review(
            db,
            tenant_id,
            user_id,
            source.contract_id,
            snapshot_id=None if not source.legacy_version_mode else source.snapshot_id,
            rule_set_version_id=version_id,
            pin_source=review_version_pin.PIN_SOURCE_REPLAY,
            snapshot_extra=extra,
            # 源任务是 legacy（含 shadow）执行读径 ⇒ 重放也走 legacy，忠实复现
            force_legacy=bool(source.legacy_version_mode),
        )

    # legacy 源任务：保持 snapshot_id + live 规则
    return start_review(
        db,
        tenant_id,
        user_id,
        source.contract_id,
        snapshot_id=source.snapshot_id,
        pin_source=review_version_pin.PIN_SOURCE_REPLAY,
        snapshot_extra=extra,
        force_legacy=True,
    )


def _run_review_thread(
    session_factory,
    tenant_id: uuid.UUID,
    task_id: uuid.UUID,
    contract_id: uuid.UUID,
    snapshot_id: Optional[uuid.UUID],
) -> None:
    """后台线程体：执行审查管线并留档终态指标（相关 ID 已在线程入口绑定）。

    Task E3.3：pin 从**任务行**读（``pipeline_snapshot`` / 三列），线程内不重新解析版本、
    不重新读开关（"运行中发布不影响任务"的机械保证）。
    """
    thread_db = session_factory()
    try:
        bind_tenant(thread_db, tenant_id)
        thread_task = tenant_get(thread_db, ReviewTask, task_id, tenant_id)
        thread_contract = tenant_get(thread_db, Contract, contract_id, tenant_id)
        if thread_task is None or thread_contract is None:
            logger.error("后台审查任务 %s: 任务或合同不存在", task_id)
            return
        docs = list(thread_contract.documents)
        _run_review_pipeline(
            thread_db,
            tenant_id,
            thread_task,
            thread_contract,
            docs,
            snapshot_id,
        )
        thread_db.commit()
        _emit_review_summary(thread_db, thread_task)
    except Exception as e:
        logger.error("审查任务 %s 失败: %s", task_id, e, exc_info=True)
        try:
            thread_task = tenant_get(thread_db, ReviewTask, task_id, tenant_id)
            if thread_task is not None:
                thread_task.status = "failed"
                if isinstance(e, review_version_pin.ReviewVersionError):
                    # E3.3：版本事实缺失 / 版本图不可用 ⇒ 显式失败（零结果行、零 live 回退），
                    # 原因码既进 error 也进 summary（机读），不让运维去猜为什么没结果。
                    thread_task.error = f"[{e.code}] {e}"
                    summary = dict(thread_task.summary or {})
                    summary["version"] = {
                        **(summary.get("version") or {}),
                        "failure_reason": e.code,
                        "failure_details": e.details,
                    }
                    thread_task.summary = summary
                else:
                    thread_task.error = str(e)
                thread_task.end_time = datetime.now()
                thread_db.commit()
                _emit_review_summary(thread_db, thread_task)
        except Exception:
            logger.error("回写审查失败状态时出错", exc_info=True)
    finally:
        thread_db.close()


def _emit_review_summary(db: Session, task: ReviewTask) -> None:
    """审查终态写一条指标汇总事件（best-effort：失败只 warning，不影响审查）。"""
    from .refactor_metrics import record_review_summary

    try:
        probe.flush(
            db,
            stage="review",
            scope_id=str(task.id),
            refs={"review_task_id": task.id, "contract_id": task.contract_id},
        )
        record_review_summary(db, task, correlation_id=task.correlation_id)
        db.commit()
    except Exception:  # pragma: no cover - 指标失败不影响审查
        logger.warning("审查指标事件写入失败（不影响审查）: task=%s", task.id, exc_info=True)
        db.rollback()


def ocr_stage_for_doc(
    db: Session,
    tenant_id: uuid.UUID,
    task: ReviewTask,
    doc: Document,
    *,
    evidence_mode: str,
    index: int = 0,
    total: int = 1,
) -> None:
    """审查链路阶段1 的单文档 OCR（off / live / shadow 三条分支都在这里）。

    - ``off``：旧链路写点（与引入前逐字节一致）；
    - ``live``：证据层（页级 checkpoint）；旧列由**投影**统一落；
    - ``shadow``：旧链路写官方结果 + 影子证据（影子失败只记标记）。
    """

    # 一期：审查链路内的漏补 OCR 同样使用该文档类型的 OCR 增强点
    pdata = resolve_ocr_profile(db, tenant_id, doc.doc_type, OCR_PROFILE_TYPE)
    key_fields = pdata["field_list"] or resolve_field_template(db, tenant_id, doc.doc_type)
    extra_instructions = render_extra_instructions(db, tenant_id, doc.doc_type, pdata)
    if evidence_mode != evidence_ingest_service.MODE_OFF:
        if evidence_mode == evidence_ingest_service.MODE_SHADOW:
            # shadow：旧链路写官方结果 + 影子证据（同一份识别结果，失败只记标记）
            try:
                shadow = ocr_task_service.run_shadow_ocr(
                    db,
                    tenant_id=tenant_id,
                    doc=doc,
                    task=task,
                    key_fields=key_fields,
                    extra_instructions=extra_instructions,
                    idempotency_key=evidence_ingest_service.task_run_key(
                        "review-task", task.id, doc.id
                    ),
                    fields_transform=lambda fields: cross_validate_contract_no(
                        doc.file_name, fields
                    ),
                    runs_as="review_pipeline",
                )
                r = shadow["result"]
            except Exception as exc:
                logger.warning("文档 %s 影子采集失败: %s", doc.file_name, exc, exc_info=True)
                doc.ocr_status = "failed"
                db.commit()
                return
            if not r.get("success"):
                doc.ocr_status = "failed"
                logger.warning("文档 %s OCR 失败: %s", doc.file_name, r.get("error"))
            db.commit()
            return
        try:
            outcome = ocr_task_service.run_evidence_ocr(
                db,
                tenant_id=tenant_id,
                doc=doc,
                task=task,
                mode=evidence_mode,
                key_fields=key_fields,
                extra_instructions=extra_instructions,
                idempotency_key=evidence_ingest_service.task_run_key(
                        "review-task", task.id, doc.id
                    ),
                runs_as="review_pipeline",
                fields_transform=lambda fields: cross_validate_contract_no(
                    doc.file_name, fields
                ),
            )
        except Exception as exc:
            logger.warning("文档 %s 证据采集失败: %s", doc.file_name, exc, exc_info=True)
            ocr_task_service.mark_evidence_failed(db, tenant_id, doc.id, str(exc))
            db.commit()
            return
        r = outcome["result"]
        if not r.get("success"):
            # live 档文档状态由证据层状态机决定（这里不直接写 ocr_status）
            logger.warning("文档 %s OCR 失败: %s", doc.file_name, r.get("error"))
        db.commit()
        return

    r = process_document(
        doc,
        key_fields=key_fields,
        db=db,
        extra_instructions=extra_instructions,
        tenant_id=tenant_id,
    )
    if r.get("success"):
        doc.ocr_status = "done"
        doc.ocr_text = r.get("text", "")
        doc.has_stamp = r.get("has_stamp")
        doc.ocr_confidence = r.get("confidence", 0.0)
        doc.ocr_layout = r.get("layout", {}) or {}
        # 规范化字段（值 + 字段键：别名/单位限定后缀）+ 文件名 ground truth 交叉校验
        # （防 OCR 合同号末位误识假阳性）
        doc.extracted_fields = cross_validate_contract_no(
            doc.file_name,
            normalize_document_fields(
                db,
                doc.doc_type,
                r.get("fields", {}),
                tenant_id=tenant_id,
            ),
        )
        doc.extracted_at = datetime.now()
    else:
        doc.ocr_status = "failed"
        doc.ocr_confidence = 0.0
        logger.warning("文档 %s OCR 失败: %s", doc.file_name, r.get("error"))
    db.commit()


def _plan_evidence_for_task(
    db: Session, tenant_id: uuid.UUID, task: ReviewTask
) -> Optional[evidence_planner.PlanResult]:
    """Task E5.1 的**唯一接线点**：按任务启动快照的模式编译一次抽取计划。

    - 模式只读 ``task.feature_flags_snapshot``（运行期绝不读设置）；
    - ``off`` / ``legacy_version_mode`` / 无 ``version_id`` ⇒ ``plan_for_review_task``
      第一步就返回 ``None``（零 LLM / 零写 / 零 Finding）——闸门在计划器里，接线不判模式；
    - 计划失败**只降级**（保存点回滚 + warning）：证据规划不得把审查任务打挂。
    """

    mode = evidence_planner.resolve_planner_mode(task.feature_flags_snapshot)
    try:
        with db.begin_nested():
            result = evidence_planner.plan_for_review_task(
                db, tenant_id=tenant_id, task=task, mode=mode
            )
        return result
    except Exception:  # noqa: BLE001 - 规划是加性能力：失败退回"没有计划"
        logger.warning(
            "证据规划失败（任务继续，本条按无计划处理）: task=%s", task.id, exc_info=True
        )
        return None


def _retrieve_evidence_for_task(
    db: Session,
    tenant_id: uuid.UUID,
    task: ReviewTask,
    docs: list[Document],
    plan_result: Optional[evidence_planner.PlanResult],
) -> Optional[evidence_retriever.TaskOutcome]:
    """Task E5.2 的**唯一接线点**：阶段1 之后、阶段2 之前做一次基础证据检索与定向重读。

    - 模式只读 ``task.feature_flags_snapshot``（与 E5.1 同一个键，``MODE_KEYS`` 恒 10）；
      ``off`` ⇒ ``retrieve_for_task`` 第一步就返回 ``None``（零读 / 零写 / 零 LLM）；
    - ``shadow`` ⇒ 只读 dry-run：零 run / 零候选 / 零 LLM / 零 VLM，只把"将读的页/区域/
      预估成本"并入 ``plan.stats["retrieval"]``；
    - **注入 LLM/VLM 客户端**（③⑤⑥ 的唯一模型通道）：拿不到 client 时**不传**
      （``llm=None``）⇒ 检索器如实标注 ``client_unavailable`` 并跳过这三层，
      **绝不**把"没接线"冒充成供应商故障（``provider_failure``）；
    - 失败**只降级**（保存点回滚 + warning）：证据检索不得把审查任务打挂（E5.1 同口径）。
    """

    mode = evidence_retriever.resolve_retriever_mode(task.feature_flags_snapshot)
    llm = None
    if mode != evidence_retriever.MODE_OFF:
        # ``off`` 档连 client 都不取（零副作用）；取不到就是 None（如实降级，不抛）
        llm = ocr_task_service.get_llm_client_safe()
    try:
        with db.begin_nested():
            return evidence_retriever.retrieve_for_task(
                db,
                tenant_id=tenant_id,
                task=task,
                documents=list(docs),
                plan_result=plan_result,
                mode=mode,
                llm=llm,
            )
    except Exception:  # noqa: BLE001 - 检索是加性能力：失败退回"没有检索"
        logger.warning(
            "证据检索失败（任务继续，本条按无检索处理）: task=%s", task.id, exc_info=True
        )
        return None


def _resolve_evidence_gaps_for_task(
    db: Session,
    tenant_id: uuid.UUID,
    task: ReviewTask,
    plan_result: Optional[evidence_planner.PlanResult],
    retrieval: Optional[evidence_retriever.TaskOutcome],
    docs: list[Document],
) -> Optional[evidence_gap_resolver.GapReport]:
    """Task E5.4 的**唯一接线点**：检索之后、判定之前把缺口收敛成三态并写终态。

    - 模式只读 ``task.feature_flags_snapshot``（与 E5.1/E5.2 同一个键，``MODE_KEYS`` 恒 10）；
      ``off`` ⇒ ``resolve_gaps`` 第一步返回 ``None``（零读 / 零写 / 零 LLM，``detail`` 无新键）；
    - ``shadow`` ⇒ 只算三态并写 ``plan.stats``（**零 canonical / 零 need 写**、不影响 judge）；
    - ``live|canary`` ⇒ 写 canonical（先 flush）+ need 终态（**同一保存点**）+ 供 judge 的 gate；
    - 失败**只降级**（保存点回滚 + warning）：缺口闭环不得把审查任务打挂（E5.1/E5.2 同口径）。
    """

    mode = None
    try:
        with db.begin_nested():
            # mode=None ⇒ 由 resolver 自己从 ``task.feature_flags_snapshot`` 解析
            # （``off`` 在 resolver 的第一步返回 None：零读 / 零写 / 零 LLM）
            return evidence_gap_resolver.resolve_gaps(
                db,
                tenant_id=tenant_id,
                task=task,
                plan_result=plan_result,
                retrieval=retrieval,
                documents=list(docs),
                mode=mode,
            )
    except Exception:  # noqa: BLE001 - 缺口闭环是加性能力：失败退回"没有缺口报告"
        logger.warning(
            "证据缺口闭环失败（任务继续，本条按无缺口报告处理）: task=%s",
            task.id,
            exc_info=True,
        )
        return None


def _run_review_pipeline(
    db: Session,
    tenant_id: uuid.UUID,
    task: ReviewTask,
    contract: Contract,
    docs: list[Document],
    snapshot_id: Optional[uuid.UUID] = None,
) -> None:
    """执行审查管线。

    Task E3.3：本函数**只从任务行上的 pin 快照读事实**（版本 / 图 / 开关），
    运行期一次 ``resolve_active_graph`` 都不调（pinned 档）；legacy 档行为与引入前一致。
    """
    probe.begin(
        tenant_id,
        scope_id=str(task.id),
        refs={"review_task_id": task.id, "contract_id": contract.id},
    )
    # pin 来自任务行（不是重新解析）：运行中发布不可能改变在跑任务的口径
    pin = review_version_pin.pin_from_snapshot(task.pipeline_snapshot)
    pinned = bool(not pin.legacy_version_mode and pin.version is not None)
    # Task E4.2：模式只来自任务启动快照（运行期绝不读设置）；off 档本分支一次都不进。
    evidence_mode = evidence_ingest_service.resolve_evidence_mode(
        task.feature_flags_snapshot
    )
    # Task E5.1：pin 解析之后、阶段1 之前编译一次抽取计划（规则决定找什么信息）。
    # off / legacy / 无版本 ⇒ None（零 LLM / 零写 / 零 Finding）；失败只降级，不打断审查。
    plan_result = _plan_evidence_for_task(db, tenant_id, task)

    total = len(docs)
    results: list[ReviewResult] = []

    # ============ 阶段1：OCR + 字段提取 ============
    task.stage = "OCR 与字段提取中"
    task.progress = 5
    db.commit()

    for i, doc in enumerate(docs):
        if doc.ocr_status == "done" and doc.extracted_fields:
            # 已处理过，跳过
            continue
        ocr_stage_for_doc(
            db, tenant_id, task, doc,
            evidence_mode=evidence_mode, index=i, total=total,
        )
        task.progress = 5 + int((i + 1) / max(total, 1) * 50)  # 5%-55%
        db.commit()

    # Task E5.2：阶段1 之后、阶段2 之前做一次基础证据检索与定向多模态重读。
    # 顺序即语义：先检索已有证据（①②③④），只有缺失/低置信/冲突才重读原图（⑤⑥），
    # 最后才 escalated（⑦）；失败只降级，不打断审查。
    retrieval = _retrieve_evidence_for_task(db, tenant_id, task, docs, plan_result)

    # Task E5.4：检索之后、判定之前把"缺口"收敛成三态（ready / awaiting_evidence /
    # escalated）并落 need 终态与 canonical 裁决。必须在阶段 2.5 **之前**：
    # 判定侧 load_case_evidence 要能看到本轮写入的 canonical。
    gap_report = _resolve_evidence_gaps_for_task(
        db, tenant_id, task, plan_result, retrieval, docs
    )

    # ============ 阶段2：规则比对（图谱优先 + 旧逻辑 fallback） ============
    task.stage = "规则比对中（图谱审查）"
    task.progress = 60
    db.commit()

    # pinned 档：图来自快照里的 graph_id（缺失/跨版本回退 ⇒ 重建一次 / 显式失败）
    pinned_graph_id: Optional[str] = None
    graph_after_rebuild: Optional[review_version_pin.GraphPin] = None
    rebuilt = False
    rebuild_reason: Optional[str] = None
    if pinned:
        pinned_graph_id, rebuilt, rebuild_reason, graph_after_rebuild = _ensure_pinned_graph(
            db, tenant_id, pin
        )

    results_from_graph: list[ReviewResult] = []
    graph_used = False
    try:
        from .graph_review_service import run_graph_review_with_contract

        results_from_graph = run_graph_review_with_contract(
            db,
            tenant_id,
            contract,
            docs,
            # pinned 档**只**用 pin 的 graph_id：既不传 legacy snapshot，也不做任何解析
            snapshot_id=(None if pinned else snapshot_id),
            graph_id=pinned_graph_id,
        )
        if results_from_graph:
            graph_used = True
            logger.info("审查任务 %s: 使用图谱驱动，生成 %d 条结果", task.id, len(results_from_graph))
        else:
            logger.info("审查任务 %s: 图谱返回空结果，fallback 到旧逻辑", task.id)
            probe.note("review_graph_empty_fallback")
    except ValueError as e:
        # 无图谱快照，fallback
        logger.info("审查任务 %s: 图谱不可用（%s），fallback 到旧逻辑", task.id, e)
        probe.note("review_graph_value_error_fallback")
    except Exception as e:
        # 图谱查询异常，fallback
        logger.warning("审查任务 %s: 图谱驱动审查失败（%s），fallback 到旧逻辑", task.id, e, exc_info=True)
        probe.note("review_graph_exception_fallback")

    checks_source: str
    if graph_used:
        results.extend(results_from_graph)
        checks_source = "graph"
    elif pinned:
        # v0.6.1 主路径允许“有执行计划、无 legacy 兼容边”的版本图。旧图消费者在这种
        # 图上返回空结果时，不回退 live 规则，也不调用按检查类别分派的旧四类硬编码；
        # 继续交给下方统一判定，让 LLM 读取固定版本启用成员与证据包形成可验证结论。
        checks_source = "version_plan_unified_judge"
    else:
        # legacy 档：live enabled 规则 + 旧 4 类检查（今天的行为，逐字节不变）
        rules_by_key: dict[tuple[str, str], list[Rule]] = {}
        for rule in _load_enabled_rules(db, contract.rule_set_id):
            rules_by_key.setdefault((rule.doc_type, rule.check_category), []).append(rule)
        checks_source = "legacy_checks_with_live_rules"
        probe.note("review_legacy_checks_with_live_rules")

        # 检查1：齐套性
        results.extend(_check_completeness(db, docs, rules_by_key, contract))
        probe.note("review_legacy_check_completeness")

        # 检查2：印章
        results.extend(_check_stamp(db, docs, rules_by_key))
        probe.note("review_legacy_check_stamp")

        # 检查3：信息准确性
        results.extend(
            _check_accuracy(db, tenant_id, docs, rules_by_key, contract)
        )
        probe.note("review_legacy_check_accuracy")

        # 检查4：时间逻辑
        results.extend(
            _check_time_logic(db, tenant_id, docs, rules_by_key, contract)
        )
        probe.note("review_legacy_check_time_logic")

    # ============ 阶段2.5：统一判定（证据包 + 大模型判定 + 机器验证） ============
    # 一条判定路径：意图编译 → 大模型带引用判定 → Python 验证门 → 绑定沉淀。
    # 判定失败/验证不通过 → 显性标「需人工确认」；任何异常都不影响确定性结果（护栏）。
    judge_metrics: dict = {}
    intents_total: Optional[int] = None
    intents_with_prelim: Optional[int] = None
    prompt_drift: dict = {}
    try:
        from .review_judge import run_unified_judgement

        # pinned 档只送**启用**的版本成员（与 legacy 档 `_load_enabled_rules` 口径一致）
        enabled_rules = _task_rules(db, tenant_id, contract, pin, pinned)
        graph_data = _load_graph_data(
            db, tenant_id, contract, snapshot_id, graph_id=pinned_graph_id
        )

        def _judge_progress(done_batches: int, total_batches: int) -> None:
            """统一判定逐批上报进度：60% → 88%。

            判定是整条管线里最耗时的一段（数百条规则 = 数十批串行 LLM 调用），
            原先这里一直停在 60% 直到阶段三，前端看起来像卡死；把批次数写进
            stage 并线性推进百分比，轮询即可看到细粒度反馈。
            """
            task.stage = f"规则比对中（统一判定 {done_batches}/{total_batches} 批）"
            pct = 60 + int(done_batches / max(total_batches, 1) * 28)
            task.progress = min(88, max(task.progress, pct))
            db.commit()

        report = run_unified_judgement(
            db,
            tenant_id,
            docs,
            enabled_rules,
            results,
            graph_data=graph_data,
            progress_callback=_judge_progress,
            # Task E5.3：档位与案件作用域从**任务启动快照 + 本合同**来
            # （``review.evidence_bundle_v2_mode`` 已在 MODE_KEYS 内，零新开关）
            contract=contract,
            flags_snapshot=task.feature_flags_snapshot,
            # Task E5.4：缺口三态（awaiting_evidence 不送审；escalated 送审但不采信）
            gap_report=gap_report,
        )
        judge_metrics = report.as_dict()
        intents_total = int(report.items_total)
        intents_with_prelim = int(report.items_total) - int(report.items_skipped)
        if report.enabled:
            logger.info(
                "审查任务 %s: 统一判定 送审 %d/%d 项，验证通过 %d，覆盖确定性结论 %d，"
                "重试 %d，交人工 %d，新增 %d，绑定沉淀 %d（升级 %d）",
                task.id, report.items_sent, report.items_total, report.verified,
                report.overrides, report.retried, report.escalated, report.created,
                report.bindings_recorded, report.bindings_promoted,
            )
    except review_version_pin.ReviewVersionError:
        # pinned 档的事实读取失败**不允许**被"判定失败不影响确定性结果"这条护栏吞掉：
        # 那会退化成"任务 completed 但判定从未发生"的静默少审（legacy 档不会走到这里）。
        raise
    except Exception as e:
        logger.warning("审查任务 %s: 统一判定失败（不影响确定性结果）: %s", task.id, e, exc_info=True)

    # 运行期只**校验**提示词 / 模型是否与启动时一致（漂移只留痕，不改判定行为）
    if pinned:
        prompt_drift = review_version_pin.detect_prompt_drift(db, tenant_id, pin.snapshot)

    # ============ 阶段3：生成建议 + 持久化 ============
    task.stage = "生成报告中（结果落库）"
    task.progress = 90
    db.commit()

    # 每条结果都带版本 provenance（E8.3 的"规则与图谱版本一致率"要能逐条核对）。
    # 图 id 用**实际服务**的那张（重建后可能不同于启动快照里的 graph_id）。
    effective_graph_id = pinned_graph_id or pin.graph_id
    _apply_version_provenance(results, pin, graph_id=effective_graph_id)

    total_results = len(results)
    # 失败项要逐条调用 LLM 生成整改建议，这一段同样可能跑很久；按约 20 次提交流水
    # 推进 90% → 98%，避免又出现"停在 90% 不动然后直接 100%"。
    progress_step = max(1, total_results // 20)
    for idx, r in enumerate(results):
        r.task_id = task.id
        if r.result == "fail" and not r.suggestion:
            r.suggestion = build_suggestion_llm(
                check_category=r.check_category or "",
                doc_type=r.doc_type or "",
                issue_desc=r.issue_desc or "",
                detail=r.detail or {},
                rule_text=r.rule_text or "",
                db=db,
                tenant_id=tenant_id,
            )
        db.add(r)
        if total_results and ((idx + 1) % progress_step == 0 or idx + 1 == total_results):
            task.stage = f"生成报告中（{idx + 1}/{total_results} 条结果）"
            task.progress = min(98, max(task.progress, 90 + int((idx + 1) / total_results * 8)))
            db.commit()

    # 汇总
    summary = {
        "total": len(results),
        "pass": sum(1 for r in results if r.result == "pass"),
        "fail": sum(1 for r in results if r.result == "fail"),
        "unverifiable": sum(1 for r in results if r.result == "unverifiable"),
    }
    if judge_metrics:
        summary["judge"] = judge_metrics
    # Task E5.4：缺口账进任务摘要（R1：sent/skipped_awaiting/skipped_escalated；
    # ``off`` 档 gap_report 为 None ⇒ 该键**缺席**，与引入前逐字节相同）
    gap_summary = (judge_metrics or {}).get("gap") or (
        None if gap_report is None else gap_report.as_stats()
    )
    if gap_summary:
        summary["gap"] = gap_summary
    summary["version"] = _version_summary(
        pin, pinned=pinned, graph_id=effective_graph_id
    )
    task.summary = summary
    task.status = "completed"
    task.progress = 100
    task.stage = "完成"
    task.end_time = datetime.now()
    # 运行期事实只**追加**在 pipeline_snapshot.runtime（启动时冻结的键不被重写）
    _append_runtime_block(
        task,
        pin,
        graph_after_rebuild=graph_after_rebuild,
        rebuilt=rebuilt,
        rebuild_reason=rebuild_reason,
        checks_source=checks_source,
        intents_total=intents_total,
        intents_with_prelim=intents_with_prelim,
        results_total=len(results),
        prompt_drift=prompt_drift,
    )
    db.commit()


def _ensure_pinned_graph(
    db: Session,
    tenant_id: uuid.UUID,
    pin: review_version_pin.ReviewPin,
) -> tuple[str, bool, Optional[str], Optional[review_version_pin.GraphPin]]:
    """pinned 档取图：**只接受同版本自己的成功投影**，缺失/跨版本回退时重建**一次**。

    R-critical：``resolve_version_graph`` 会回退"同规则集最近一次成功投影"（可能是别的
    版本）。那正是 E3.3 要消灭的"旧图 + 新规则"撕裂 ⇒ 这里要求
    ``served_version_id == rule_set_version_id``，否则视为 ``active_projection_not_ready``，
    用 E3.2 的既有白名单入口（``reconcile_version_graph``）重建一次。

    R-rebuild：重建放在 **worker**（pin 已在请求内落库），不引入新写点、不新增事务语义。

    Raises:
        ReviewVersionError: 版本事实缺失 / 重建后仍不可用（**显式失败，零 live 回退**）。
    """

    graph = pin.graph
    if graph is not None and graph.usable and graph.graph_id:
        return str(graph.graph_id), False, None, None

    version = pin.version
    # 失败码按 pin 来源分派：replay 的失败对调用方是"这次重放复现不了"（409 语义），
    # 不是泛化的"版本图不可用"。
    unavailable_code = (
        review_version_pin.REASON_REPLAY_PIN_UNAVAILABLE
        if pin.pin_source == review_version_pin.PIN_SOURCE_REPLAY
        else review_version_pin.REASON_GRAPH_REBUILD_FAILED
    )
    if version is None:
        raise review_version_pin.ReviewVersionError(
            "pinned 任务缺少版本事实，无法确定图谱",
            code=(
                unavailable_code
                if pin.pin_source == review_version_pin.PIN_SOURCE_REPLAY
                else review_version_pin.REASON_VERSION_FACTS_MISSING
            ),
            details={"task_pin_source": pin.pin_source},
        )
    reason = (graph.reason_code if graph is not None else None) or (
        review_version_pin.REASON_GRAPH_NOT_READY
    )
    logger.warning(
        "审查任务 pinned 图不可用（reason=%s），按 E3.2 路径重建一次: version=%s",
        reason,
        version.version_id,
    )
    try:
        from . import versioned_graph_service as vgs

        report = vgs.reconcile_version_graph(
            db,
            tenant_id=tenant_id,
            version_id=version.version_id,
            dry_run=False,
        )
    except Exception as exc:  # noqa: BLE001 - 重建失败 ⇒ 显式失败（绝不回退 live）
        raise review_version_pin.ReviewVersionError(
            f"版本图重建失败: {exc}",
            code=unavailable_code,
            details={"version_id": str(version.version_id), "reason_code": reason},
        ) from exc

    refreshed = review_version_pin.resolve_graph_pin(
        db,
        tenant_id=tenant_id,
        version_id=version.version_id,
        rule_set_id=version.rule_set_id,
    )
    if refreshed.usable and refreshed.graph_id:
        return str(refreshed.graph_id), True, reason, refreshed

    # 台账行没被 heal 的情形：图内容**本来就与应有投影逐字节一致**时，
    # ``reconcile_version_graph`` 早返回（dry_run=False 也只报告，因为无项可修），
    # 不会把 ``failed`` 台账改回 ``projected``。此时"重建一次"已经完成且结论是
    # "图正确"——服务它是可证的（digest / counts / plan_set_hash 全部相等），
    # 但有一个**硬条件**：``compat_edge_count > 0``。没有兼容边的版本图会让旧消费者
    # **静默少审**（R2），那种情况宁可显式失败。
    expected_compat = int(report.get("expected_compat_edge_count") or 0)
    if (
        bool(report.get("graph_consistent"))
        and expected_compat > 0
        and report.get("graph_id")
    ):
        accepted = review_version_pin.GraphPin(
            graph_id=str(report["graph_id"]),
            asked_version_id=str(version.version_id),
            served_version_id=str(version.version_id),
            projection_id=(
                refreshed.projection_id
                or (graph.projection_id if graph is not None else None)
            ),
            projector_version=refreshed.projector_version
            or (graph.projector_version if graph is not None else ""),
            status="projected_verified",
            fallback=False,
            reason_code=None,
            read_mode="version",
            node_count=int(report.get("expected_node_count") or 0),
            edge_count=int(report.get("expected_edge_count") or 0),
            plan_count=int(report.get("expected_plan_count") or 0),
            compat_edge_count=expected_compat,
            needs_rebuild=False,
        )
        return str(report["graph_id"]), True, reason, accepted

    raise review_version_pin.ReviewVersionError(
        "版本图在重建后仍不可用（零 live 回退）",
        code=unavailable_code,
        details={
            "version_id": str(version.version_id),
            "reason_code": refreshed.reason_code or reason,
            "status": refreshed.status,
            "compat_edge_count": int(refreshed.compat_edge_count),
            "rebuild": {
                k: report.get(k)
                for k in (
                    "graph_consistent",
                    "ledger_projected",
                    "reason_code",
                    "expected_compat_edge_count",
                )
            },
        },
    )


def _task_rules(
    db: Session,
    tenant_id: uuid.UUID,
    contract: Contract,
    pin: review_version_pin.ReviewPin,
    pinned: bool,
) -> list[Rule]:
    """本次任务的规则来源（pinned = 版本 AST；legacy = live enabled 规则）。"""

    if pinned and pin.version is not None:
        try:
            loaded = review_version_pin.load_pinned_rules(
                db, tenant_id=tenant_id, version=pin.version
            )
        except review_version_pin.ReviewVersionError:
            raise
        except Exception as exc:  # noqa: BLE001 - 版本事实读不出来 ⇒ 明确失败，不用 live 兜
            raise review_version_pin.ReviewVersionError(
                f"读取固定版本的规则事实失败: {exc}",
                code=review_version_pin.REASON_VERSION_FACTS_MISSING,
                details={"version_id": str(pin.version.version_id)},
            ) from exc
        logger.info(
            "审查任务规则来源＝固定版本 %s：启用 %d / 成员 %d（身份映射缺失 %d 条）",
            pin.version.version_id,
            len(loaded.enabled_rules),
            len(loaded.rules),
            loaded.missing_rule_rows,
        )
        # 与 legacy 档 `_load_enabled_rules` 口径一致：只送**启用**的版本成员
        # （``RuleSetVersionItem.enabled`` 的语义对齐 live ``Rule.enabled``）
        return list(loaded.enabled_rules)
    # legacy 档：今天的行为（live enabled 规则），逐字节一致
    return _load_enabled_rules(db, contract.rule_set_id)


def _version_summary(
    pin: review_version_pin.ReviewPin,
    *,
    pinned: bool,
    graph_id: Optional[str] = None,
) -> dict:
    """写进 ``task.summary.version`` 的版本摘要（人读；机读事实在 pipeline_snapshot）。

    ``graph_id`` 必须是**实际服务**的那张图（重建后可能不同于启动冻结值）——否则
    摘要与每条结果的 ``detail.version.graph_id`` 会互相打脸（E3.3 审查修复）。
    """

    effective_graph_id = graph_id if graph_id is not None else pin.graph_id
    return {
        "legacy_version_mode": bool(pin.legacy_version_mode),
        "legacy_reason": pin.legacy_reason,
        "pin_source": pin.pin_source,
        "mode": pin.mode,
        "execution": pin.execution,
        "rule_set_version_id": str(pin.version_id) if pin.version_id else None,
        "graph_id": effective_graph_id if pinned else None,
        "projection_id": str(pin.projection_id) if pin.projection_id else None,
    }


def _apply_version_provenance(
    results: list[ReviewResult],
    pin: review_version_pin.ReviewPin,
    *,
    graph_id: Optional[str] = None,
) -> None:
    """给每条结果写 ``detail.version``（E8.3 的版本一致率要能逐条核对）。"""

    payload = {
        "rule_set_version_id": str(pin.version_id) if pin.version_id else None,
        "served_version_id": (
            str(pin.version_id)
            if pin.version_id is not None
            else (pin.graph.served_version_id if pin.graph is not None else None)
        ),
        "graph_id": graph_id if graph_id is not None else pin.graph_id,
        "projector_version": (
            pin.graph.projector_version if pin.graph is not None else None
        ),
        "legacy_version_mode": bool(pin.legacy_version_mode),
    }
    for r in results:
        detail = dict(r.detail or {})
        detail[review_version_pin.RESULT_VERSION_KEY] = payload
        r.detail = detail


def _append_runtime_block(
    task: ReviewTask,
    pin: review_version_pin.ReviewPin,
    *,
    graph_after_rebuild: Optional[review_version_pin.GraphPin],
    rebuilt: bool,
    rebuild_reason: Optional[str],
    checks_source: str,
    intents_total: Optional[int],
    intents_with_prelim: Optional[int],
    results_total: int,
    prompt_drift: dict,
) -> None:
    """把运行期事实**追加**到 ``pipeline_snapshot.runtime``（启动时冻结的键不被重写）。

    为什么不是就地改启动快照：``pipeline_snapshot.version`` / ``.graph`` / ``.flags`` 是
    "任务启动那一瞬"的事实，worker 重写它们就等于把 E3.3 要消灭的漂移重新引回快照。
    """

    snapshot = dict(task.pipeline_snapshot or {})
    graph = graph_after_rebuild if graph_after_rebuild is not None else pin.graph
    snapshot["runtime"] = review_version_pin.runtime_block(
        graph=graph,
        rebuilt=rebuilt,
        rebuild_reason=rebuild_reason,
        checks_source=checks_source,
        intents_total=intents_total,
        intents_with_prelim=intents_with_prelim,
        results_total=results_total,
        prompt_drift=prompt_drift,
    )
    task.pipeline_snapshot = snapshot


def _load_graph_data(
    db: Session,
    tenant_id: uuid.UUID,
    contract: Contract,
    snapshot_id: Optional[uuid.UUID],
    *,
    graph_id: Optional[str] = None,
) -> Optional[dict]:
    """读取本次审查所用图谱的节点与边，供意图编译使用（失败返回 None，不阻塞审查）。

    E3.2：与 ``run_graph_review`` 走**同一条**读侧解析（开关四态 + 回退），
    否则"审查用版本图、意图编译读 legacy 图"会出现两张图混用的静默撕裂。

    E3.3（Q4）：pinned 档传入 ``graph_id``（来自任务快照），**运行期零次**
    ``resolve_active_graph``——意图编译与确定性判定必然读同一张图。
    """
    try:
        from ..neo4j_client import get_neo4j_client
        from . import versioned_graph_service

        if graph_id:
            return get_neo4j_client().get_graph_data(graph_id, tenant_id)

        resolved: Optional[str] = None
        if snapshot_id is not None:
            snapshot = tenant_get(db, RuleSnapshot, snapshot_id, tenant_id)
            resolved = snapshot.graph_id if snapshot is not None else None
        else:
            resolution = versioned_graph_service.resolve_active_graph(
                db, tenant_id, contract.rule_set_id
            )
            resolved = resolution.graph_id
        if not resolved:
            return None
        return get_neo4j_client().get_graph_data(resolved, tenant_id)
    except Exception as e:
        logger.info("图谱数据读取失败（意图编译将退化到规则结构/条款）: %s", e)
        return None


def _load_enabled_rules(db: Session, rule_set_id: uuid.UUID) -> list[Rule]:
    """加载指定规则集下的启用规则（按 priority 排序）。"""
    from sqlalchemy import select

    stmt = (
        select(Rule)
        .where(Rule.rule_set_id == rule_set_id)
        .where(Rule.enabled.is_(True))
        .order_by(Rule.priority)
    )
    return list(db.execute(stmt).scalars().all())


def _make_result(
    rule: Optional[Rule],
    doc: Optional[Document],
    result: str,
    issue_desc: str = "",
    detail: Optional[dict] = None,
    suggestion: str = "",
    source: str = "legacy",
) -> ReviewResult:
    # 批次 9：结果闭环（C1/C2）——问题状态 + 严重度/偏离度
    status = result_meta.default_status(result)
    severity, deviation = result_meta.compute_severity(
        result, rule.check_category if rule else None, detail or {}
    )
    return ReviewResult(
        rule_id=rule.id if rule else None,
        rule_text=rule.rule_text if rule else None,
        doc_type=rule.doc_type if rule else (doc.doc_type if doc else None),
        check_category=rule.check_category if rule else None,
        doc_id=doc.id if doc else None,
        result=result,
        status=status,
        status_history=[
            {
                "status": status,
                "at": datetime.now().isoformat(timespec="seconds"),
                "by": "system",
                "note": "审查生成",
            }
        ],
        severity=severity,
        deviation=deviation,
        source=source,
        issue_desc=issue_desc or None,
        detail=detail or {},
        suggestion=suggestion or None,
    )


def _primary_doc_for_rule(rule: Rule, docs: list[Document]) -> Optional[Document]:
    """为规则类结果选择一个可打开原件的文档。

    优先规则 doc_type；若为空，则仅在 scope.doc_types 恰好声明单一文件类型时
    使用该类型。整批/多文件类型规则仍保持未绑定，避免误指到某一份文件。
    """
    doc_type = rule.doc_type
    if not doc_type:
        scope = rule.scope or {}
        scope_types = scope.get("doc_types")
        if isinstance(scope_types, list) and len(scope_types) == 1:
            doc_type = scope_types[0]
    if not doc_type:
        return None
    typed = _docs_by_type(docs, doc_type)
    return typed[0] if typed else None


def _find_rule(
    rules_by_key: dict[tuple[str, str], list[Rule]],
    doc_type: str,
    check_category: str,
) -> Optional[Rule]:
    rules = rules_by_key.get((doc_type, check_category), [])
    return rules[0] if rules else None


# ============ 检查1：齐套性 ============
def _check_completeness(
    db: Session,
    docs: list[Document],
    rules_by_key: dict[tuple[str, str], list[Rule]],
    contract: Contract,
) -> list[ReviewResult]:
    """齐套性检查：从启用的齐套性规则推导必备文件类型，检查是否齐全。多余文件不报错。"""
    results: list[ReviewResult] = []
    present_types = {d.doc_type for d in docs}

    # 从���套性规则中提取"必备"文件类型
    required_types = set()
    for (doc_type, cat), rules in rules_by_key.items():
        if cat == CHECK_COMPLETENESS:
            if not doc_type:
                # 批次 10：整批/无类型规则暂不走旧回退逻辑（图引擎同样跳过）
                continue
            for rule in rules:
                if rule.enabled and rule.status == 'confirmed':
                    required_types.add(doc_type)

    if not required_types:
        logger.warning("未找到启用的齐套性规则，跳过齐套性检查")
        return results

    for doc_type in sorted(required_types):
        rule = _find_rule(rules_by_key, doc_type, CHECK_COMPLETENESS)
        if doc_type in present_types:
            results.append(_make_result(rule, None, "pass", detail={"doc_type": doc_type}))
        else:
            results.append(
                _make_result(
                    rule,
                    None,
                    "fail",
                    issue_desc=f"缺失必备文件：{doc_type}",
                    detail={"missing_doc_type": doc_type},
                )
            )
    return results


# ============ 检查2：基础判断（印章） ============
def _check_stamp(
    db: Session,
    docs: list[Document],
    rules_by_key: dict[tuple[str, str], list[Rule]],
) -> list[ReviewResult]:
    """印章有无检查。三态：有(pass) / 无(fail) / 无法核验(unverifiable)。"""
    results: list[ReviewResult] = []
    for doc in docs:
        req = STAMP_REQUIREMENTS.get(doc.doc_type)
        if not req:
            continue  # 该文件类型不要求用印
        rule = _find_rule(rules_by_key, doc.doc_type, CHECK_STAMP)
        if doc.ocr_status == "failed":
            results.append(
                _make_result(
                    rule, doc, "unverifiable",
                    issue_desc=f"{doc.file_name} OCR 失败，无法判断印章",
                    detail={"reason": "ocr_failed"},
                )
            )
        elif doc.has_stamp is True:
            results.append(_make_result(rule, doc, "pass", detail={"has_stamp": True}))
        elif doc.has_stamp is False:
            results.append(
                _make_result(
                    rule, doc, "fail",
                    issue_desc=f"{doc.file_name} 未检测到印章（要求：{req}）",
                    detail={"has_stamp": False, "required": req},
                )
            )
        else:
            results.append(
                _make_result(
                    rule, doc, "unverifiable",
                    issue_desc=f"{doc.file_name} 印章无法判断（OCR 置信度低）",
                    detail={"has_stamp": None, "reason": "low_confidence"},
                )
            )
    return results


# ============ 检查3：信息准确性 ============
def _check_accuracy(
    db: Session,
    tenant_id: uuid.UUID,
    docs: list[Document],
    rules_by_key: dict[tuple[str, str], list[Rule]],
    contract: Contract,
) -> list[ReviewResult]:
    """信息准确性检查：跨文档字段比对 + 一对多总额比对。"""
    results: list[ReviewResult] = []
    tolerance_pct = (
        get_setting(db, tenant_id, "review.amount_tolerance_percent")
        or settings.amount_tolerance_percent
    )

    # 3.1 合同号归一化：所有文档的合同号应归一到 contract.contract_no
    for doc in docs:
        contract_no = _get_field(doc, "合同号", ["合同协议号"])
        if contract_no is None:
            continue
        candidates = extract_contract_numbers(str(contract_no))
        if not candidates:
            continue
        canonical, _ = normalize_contract_no(candidates)
        rule = _find_rule(rules_by_key, doc.doc_type, CHECK_ACCURACY)
        if canonical and canonical != contract.contract_no and canonical not in (contract.alias_list or []):
            results.append(
                _make_result(
                    rule, doc, "fail",
                    issue_desc=f"{doc.file_name} 合同号 {canonical} 与主合同号 {contract.contract_no} 不一致",
                    detail={"actual": canonical, "expected": contract.contract_no, "aliases": contract.alias_list},
                )
            )

    # 3.2 协议方 = 委托方
    agency_docs = _docs_by_type(docs, DOC_AGENCY_AGREEMENT)
    entrust_docs = _docs_by_type(docs, DOC_ENTRUST_CONFIRM)
    if agency_docs and entrust_docs:
        a_party = _get_field(agency_docs[0], "协议方", ["委托方"])
        e_party = _get_field(entrust_docs[0], "委托方")
        rule = _find_rule(rules_by_key, DOC_AGENCY_AGREEMENT, CHECK_ACCURACY)
        if a_party is None or e_party is None:
            results.append(_make_result(rule, None, "unverifiable", issue_desc="协议方/委托方字段无法提取"))
        elif str(a_party).strip() != str(e_party).strip():
            results.append(
                _make_result(
                    rule, None, "fail",
                    issue_desc=f"代理协议协议方 [{a_party}] 与委托单委托方 [{e_party}] 不一致",
                    detail={"agency_party": a_party, "entrust_party": e_party},
                )
            )
        else:
            results.append(_make_result(rule, None, "pass"))

    # 3.3 报关单数量/金额 ≤ 委托单（容差内）
    customs_docs = _docs_by_type(docs, DOC_CUSTOMS_DECLARATION)
    if customs_docs and entrust_docs:
        entrust_qty = _get_field(entrust_docs[0], "数量")
        customs_qty = _get_field(customs_docs[0], "数量")
        rule = _find_rule(rules_by_key, DOC_CUSTOMS_DECLARATION, CHECK_ACCURACY)
        if entrust_qty is None or customs_qty is None:
            results.append(_make_result(rule, customs_docs[0], "unverifiable", issue_desc="数量字段无法提取"))
        else:
            try:
                cq, eq = float(customs_qty), float(entrust_qty)
                if cq > eq and _amount_diff_pct(cq, eq) > tolerance_pct:
                    results.append(
                        _make_result(
                            rule, customs_docs[0], "fail",
                            issue_desc=f"报关单数量 {cq} 大于委托单数量 {eq}（超容差 {tolerance_pct}%）",
                            detail={"customs_qty": cq, "entrust_qty": eq, "diff_pct": _amount_diff_pct(cq, eq)},
                        )
                    )
                else:
                    results.append(_make_result(rule, customs_docs[0], "pass"))
            except (TypeError, ValueError):
                results.append(_make_result(rule, customs_docs[0], "unverifiable", issue_desc="数量字段无法解析为数值"))

    # 3.4 一对多总额比对：收款总额 / 付款总额 / 增值税发票价税合计
    receive_docs = _docs_by_type(docs, DOC_RECEIVE_VOUCHER)
    pay_docs = _docs_by_type(docs, DOC_PAY_VOUCHER)
    vat_docs = _docs_by_type(docs, DOC_VAT_INVOICE)

    # aggregate_amount 期望入参形如 [{"fields": {...}}, ...]，
    # 而 document.extracted_fields 本身就是扁平字段 dict，需包一层 fields，否则解析恒为 None。
    receive_total = aggregate_amount(DOC_RECEIVE_VOUCHER, [{"fields": d.extracted_fields} for d in receive_docs]) if receive_docs else None
    pay_total = aggregate_amount(DOC_PAY_VOUCHER, [{"fields": d.extracted_fields} for d in pay_docs]) if pay_docs else None
    vat_total = aggregate_amount(DOC_VAT_INVOICE, [{"fields": d.extracted_fields} for d in vat_docs]) if vat_docs else None

    rule_pay = _find_rule(rules_by_key, DOC_PAY_VOUCHER, CHECK_ACCURACY)

    # 付款总额 vs 增值税发票总额
    if pay_total is not None and vat_total is not None:
        diff = pay_total - vat_total
        pct = _amount_diff_pct(pay_total, vat_total)
        if pct > tolerance_pct:
            results.append(
                _make_result(
                    rule_pay, None, "fail",
                    issue_desc=(
                        f"付款总额 ¥{pay_total:,.2f} 与增值税发票价税合计 ¥{vat_total:,.2f} "
                        f"差额 ¥{diff:,.2f}（{pct:.1f}%），超出 {tolerance_pct}% 容差"
                    ),
                    detail={
                        "pay_total": pay_total, "vat_total": vat_total,
                        "diff": diff, "diff_pct": pct,
                        "pay_count": len(pay_docs), "vat_count": len(vat_docs),
                    },
                )
            )
        else:
            results.append(_make_result(rule_pay, None, "pass", detail={"pay_total": pay_total, "vat_total": vat_total}))

    # 收款总额 vs 付款总额（收 ≤ 付原则，收款不应大于付款）
    if receive_total is not None and pay_total is not None:
        if receive_total > pay_total and _amount_diff_pct(receive_total, pay_total) > tolerance_pct:
            results.append(
                _make_result(
                    rule_pay, None, "fail",
                    issue_desc=f"收款总额 ¥{receive_total:,.2f} 大于付款总额 ¥{pay_total:,.2f}，违反收≤付原则",
                    detail={"receive_total": receive_total, "pay_total": pay_total},
                )
            )

    # 3.5 孤立付款检测：无对应收款的付款
    if pay_docs and not receive_docs:
        results.append(
            _make_result(
                rule_pay, None, "fail",
                issue_desc=f"存在 {len(pay_docs)} 笔付款水单但无收款水单，疑似孤立付款",
                detail={"pay_count": len(pay_docs), "receive_count": 0},
            )
        )

    # 3.6 收货方一致：委托单.客户 == 运单/签收单.收货方
    entrust_customer = _get_field(entrust_docs[0], "客户") if entrust_docs else None
    for dt in (DOC_WAYBILL, DOC_RECEIPT):
        d_list = _docs_by_type(docs, dt)
        if not d_list or not entrust_customer:
            continue
        receiver = _get_field(d_list[0], "收货方", ["收货人"])
        rule = _find_rule(rules_by_key, dt, CHECK_ACCURACY)
        if receiver is None:
            results.append(_make_result(rule, d_list[0], "unverifiable", issue_desc=f"{dt} 收货方字段无法提取"))
        elif str(receiver).strip() != str(entrust_customer).strip():
            # 主体类字段归一：地址/法律形式后缀详略不同视为同一收货主体（与图谱引擎一致）
            receiver_core = normalize_party_name(receiver)
            customer_core = normalize_party_name(entrust_customer)
            if receiver_core and customer_core and receiver_core == customer_core:
                results.append(
                    _make_result(
                        rule, d_list[0], "pass",
                        detail={
                            "receiver": receiver,
                            "customer": entrust_customer,
                            "party_name_norm": receiver_core,
                        },
                    )
                )
            else:
                results.append(
                    _make_result(
                        rule, d_list[0], "fail",
                        issue_desc=f"{dt} 收货方 [{receiver}] 与委托单客户 [{entrust_customer}] 不一致",
                        detail={"receiver": receiver, "customer": entrust_customer},
                    )
                )
        else:
            results.append(_make_result(rule, d_list[0], "pass"))

    return results


# ============ 检查4：时间逻辑 ============
def _check_time_logic(
    db: Session,
    tenant_id: uuid.UUID,
    docs: list[Document],
    rules_by_key: dict[tuple[str, str], list[Rule]],
    contract: Contract,
) -> list[ReviewResult]:
    """时间逻辑检查。"""
    results: list[ReviewResult] = []
    allow_same_day = (
        get_setting(db, tenant_id, "review.allow_same_day_receive_pay")
        if get_setting(db, tenant_id, "review.allow_same_day_receive_pay") is not None
        else settings.allow_same_day_receive_pay
    )

    agency_docs = _docs_by_type(docs, DOC_AGENCY_AGREEMENT)
    entrust_docs = _docs_by_type(docs, DOC_ENTRUST_CONFIRM)
    customs_docs = _docs_by_type(docs, DOC_CUSTOMS_DECLARATION)
    receipt_docs = _docs_by_type(docs, DOC_RECEIPT)
    receive_docs = _docs_by_type(docs, DOC_RECEIVE_VOUCHER)
    pay_docs = _docs_by_type(docs, DOC_PAY_VOUCHER)
    warehouse_docs = _docs_by_type(docs, DOC_WAREHOUSE_INOUT)

    # 4.1 协议时间 ⊇ 合同时间
    if agency_docs and entrust_docs:
        a_start = _get_field(agency_docs[0], "协议开始日期")
        a_end = _get_field(agency_docs[0], "协议结束日期")
        e_date = _get_field(entrust_docs[0], "签订日期")
        rule = _find_rule(rules_by_key, DOC_AGENCY_AGREEMENT, CHECK_TIME_LOGIC)
        if a_start and a_end and e_date:
            r1 = _compare_dates(a_start, e_date, allow_same_day=True)
            r2 = _compare_dates(e_date, a_end, allow_same_day=True)
            if r1 == "pass" and r2 == "pass":
                results.append(_make_result(rule, None, "pass"))
            elif r1 == "unverifiable" or r2 == "unverifiable":
                results.append(_make_result(rule, None, "unverifiable", issue_desc="协议/合同日期无法解析"))
            else:
                results.append(
                    _make_result(
                        rule, None, "fail",
                        issue_desc=f"委托单签订日期 {e_date} 不在协议期 [{a_start}, {a_end}] 内",
                        detail={"agree_start": a_start, "agree_end": a_end, "sign_date": e_date},
                    )
                )
        else:
            results.append(_make_result(rule, None, "unverifiable", issue_desc="协议/合同日期字段无法提取"))

    # 4.2 合同 < 报关 < 提单/签收
    e_date = _get_field(entrust_docs[0], "签订日期") if entrust_docs else None
    c_date = _get_field(customs_docs[0], "出口日期", ["申报日期"]) if customs_docs else None
    r_date = _get_field(receipt_docs[0], "签收日期") if receipt_docs else None

    rule_c = _find_rule(rules_by_key, DOC_CUSTOMS_DECLARATION, CHECK_TIME_LOGIC)
    if e_date and c_date:
        res = _compare_dates(e_date, c_date, allow_same_day=True)
        if res == "fail":
            results.append(
                _make_result(
                    rule_c, customs_docs[0] if customs_docs else None, "fail",
                    issue_desc=f"报关日期 {c_date} 早于合同签订日期 {e_date}",
                    detail={"contract_date": e_date, "customs_date": c_date},
                )
            )
        elif res == "pass":
            results.append(_make_result(rule_c, customs_docs[0] if customs_docs else None, "pass"))
        else:
            results.append(_make_result(rule_c, customs_docs[0] if customs_docs else None, "unverifiable", issue_desc="日期无法解析"))

    if c_date and r_date:
        rule_r = _find_rule(rules_by_key, DOC_RECEIPT, CHECK_TIME_LOGIC)
        res = _compare_dates(c_date, r_date, allow_same_day=True)
        if res == "fail":
            results.append(
                _make_result(
                    rule_r, receipt_docs[0], "fail",
                    issue_desc=f"签收日期 {r_date} 早于报关日期 {c_date}",
                    detail={"customs_date": c_date, "receipt_date": r_date},
                )
            )

    # 4.3 收 ≤ 付（允许同日 T+0）
    if receive_docs and pay_docs:
        rule_p = _find_rule(rules_by_key, DOC_PAY_VOUCHER, CHECK_TIME_LOGIC)
        # 取最早的收款日期与最早的付款日期比较
        recv_dates = [_get_field(d, "收款日期") for d in receive_docs]
        pay_dates = [_get_field(d, "付款日期") for d in pay_docs]
        recv_dates = [d for d in recv_dates if d]
        pay_dates = [d for d in pay_dates if d]
        if recv_dates and pay_dates:
            earliest_recv = min(recv_dates)
            earliest_pay = min(pay_dates)
            res = _compare_dates(earliest_recv, earliest_pay, allow_same_day=allow_same_day)
            if res == "fail":
                results.append(
                    _make_result(
                        rule_p, None, "fail",
                        issue_desc=(
                            f"最早付款日期 {earliest_pay} 早于最早收款日期 {earliest_recv}，"
                            f"违反收≤付原则{'（允许同日）' if allow_same_day else '（严格模式）'}"
                        ),
                        detail={"earliest_recv": earliest_recv, "earliest_pay": earliest_pay, "allow_same_day": allow_same_day},
                    )
                )
            elif res == "pass":
                results.append(_make_result(rule_p, None, "pass"))
            else:
                results.append(_make_result(rule_p, None, "unverifiable", issue_desc="收付日期无法解析"))
        else:
            results.append(_make_result(rule_p, None, "unverifiable", issue_desc="收付日期字段无法提取"))

    # 4.4 入库 ≥ 出库（出入仓单）
    if warehouse_docs:
        rule_w = _find_rule(rules_by_key, DOC_WAREHOUSE_INOUT, CHECK_TIME_LOGIC)
        in_dates = [parse_date(str(_get_field(d, "日期") or "")) for d in warehouse_docs]
        # 简化：多张出入仓单时取所有日期判断是否有逆序
        in_dates_sorted = [d for d in in_dates if d]
        if len(in_dates_sorted) >= 2:
            # 检查是否非递减
            ok = all(in_dates_sorted[i] <= in_dates_sorted[i + 1] for i in range(len(in_dates_sorted) - 1))
            if not ok:
                results.append(
                    _make_result(
                        rule_w, warehouse_docs[0], "fail",
                        issue_desc="出入仓日期顺序异常（出库早于入库）",
                        detail={"dates": in_dates_sorted},
                    )
                )

    return results


# ============ 结果过滤 ============

# "数据缺失/无法核验"类 unverifiable 的典型模式（批次 8-3：字段级缺失统一并入摘要）
_UNEXTRACTABLE_PATTERN = re.compile(
    r"字段无法提取|日期字段无法提取|日期无法解析|字段无法解析|字段数据缺失|日期字段数据缺失|条件字段缺失|币别无法核验"
)


def _dedup_key(item: dict) -> tuple:
    """生成去重键：同一 (result, check_category, doc_type, issue_desc, doc_id) 且
    规则身份一致（rule_id / 图谱节点 / 规则文本）才视为重复。

    修复：不同规则（如多条"两个订单文档的 X 必须一致"）即使结果/类目/文档类型/
    issue_desc/doc_id 相同，也不能互相折叠——否则 pass 项会被去重吞掉。
    """
    rule_identity = (
        item.get("rule_id") or item.get("graph_source") or "",
        item.get("graph_target") or "",
        item.get("rule_text") or "",
    )
    return (
        item.get("result"),
        item.get("check_category"),
        item.get("doc_type"),
        item.get("issue_desc"),
        str(item.get("doc_id") or ""),
        rule_identity,
    )


def _filter_results(items: list[dict]) -> list[dict]:
    """过滤审查结果：
    1. 去除完全重复项（同一结果/类型/描述/doc_id）
    2. 将同类"字段无法提取"的 unverifiable 合并为一条摘要，
       避免几十条"X.字段 与 Y.字段 字段无法提取"淹没真正的 fail
    """
    # ---- 去重 ----
    seen: set[tuple] = set()
    deduped: list[dict] = []
    for item in items:
        key = _dedup_key(item)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)

    # ---- 合并"字段无法提取"类 unverifiable ----
    unextractable: list[dict] = []   # 需要合并的项
    kept: list[dict] = []            # 保留的项
    for item in deduped:
        if (
            item.get("result") == "unverifiable"
            and item.get("issue_desc")
            and _UNEXTRACTABLE_PATTERN.search(item["issue_desc"])
        ):
            unextractable.append(item)
        else:
            kept.append(item)

    if not unextractable:
        return kept

    # 按 check_category 分组合并
    groups: dict[str, list[dict]] = {}
    for item in unextractable:
        cat = item.get("check_category") or "其他"
        groups.setdefault(cat, []).append(item)

    for cat, group in groups.items():
        if len(group) == 1:
            kept.append(group[0])
            continue
        # 合并为摘要项：doc_type 列出涉及的文件类型
        doc_types = sorted({it.get("doc_type") or "" for it in group})
        # 按 doc_type 维度统计规则跳过数，而非简单取 issue_desc 前 N 条
        dt_counts: dict[str, int] = {}
        for it in group:
            d = it.get("doc_type") or ""
            dt_counts[d] = dt_counts.get(d, 0) + 1
        # 按跳过数量降序排列，取前 5
        sorted_dts = sorted(dt_counts.items(), key=lambda x: -x[1])
        examples = [f"{dt}（涉及 {cnt} 条规则）" for dt, cnt in sorted_dts[:5]]
        # 8-3：聚合字段级缺失清单（按 doc_type+field+reason 去重并合并 doc_files）
        missing_by_key: dict[tuple, dict] = {}
        for it in group:
            for mf in (it.get("detail") or {}).get("missing_fields") or []:
                key = (mf.get("doc_type"), mf.get("field"), mf.get("reason"))
                if key not in missing_by_key:
                    missing_by_key[key] = dict(mf)
                else:
                    existing = missing_by_key[key]
                    files = set(existing.get("doc_files") or []) | set(mf.get("doc_files") or [])
                    existing["doc_files"] = sorted(files)
        related_docs: list[dict] = []
        seen_related: set[str] = set()
        for it in group:
            for rd in it.get("related_docs") or []:
                key = rd.get("doc_id")
                if key and key not in seen_related:
                    seen_related.add(key)
                    related_docs.append(rd)
        merged = {
            "id": group[0]["id"],
            "rule_id": None,
            "rule_text": None,
            "doc_type": "、".join(dt for dt in doc_types if dt) or None,
            "check_category": cat,
            "doc_id": None,
            "doc_name": None,
            "related_docs": related_docs,
            "result": "unverifiable",
            "status": group[0].get("status") or "open",
            "status_history": group[0].get("status_history") or [],
            "severity": group[0].get("severity") or result_meta.SEVERITY_LOW,
            "deviation": group[0].get("deviation"),
        "graph_source": group[0].get("graph_source"),
        "graph_target": group[0].get("graph_target"),
        "source": group[0].get("source"),
        "confidence": group[0].get("confidence"),
        "issue_desc": f"共 {len(group)} 条规则核验项被跳过，涉及: {'、'.join(dt for dt in doc_types if dt)}",
            "detail": {
                "skipped_rule_count": len(group),
                "doc_types": doc_types,
                "examples": examples,
                "missing_fields": [missing_by_key[k] for k in missing_by_key],
            },
            "suggestion": "请补充上传相关文件或确认文件 OCR 质量后重新审查",
        }
        kept.append(merged)

    # 保持排序：fail > unverifiable > pass
    priority = {"fail": 0, "unverifiable": 1, "pass": 2}
    kept.sort(key=lambda r: (priority.get(r.get("result", ""), 3), r.get("check_category") or "", r.get("doc_type") or ""))
    return kept


def _recompute_summary(items: list[dict]) -> dict:
    """根据过滤后的结果重算汇总。"""
    return {
        "total": len(items),
        "pass": sum(1 for r in items if r.get("result") == "pass"),
        "fail": sum(1 for r in items if r.get("result") == "fail"),
        "unverifiable": sum(1 for r in items if r.get("result") == "unverifiable"),
    }


# ============ 结果查询 ============
def get_task_status(
    db: Session,
    tenant_id: uuid.UUID,
    task_id: uuid.UUID,
) -> Optional[ReviewTask]:
    return tenant_get(db, ReviewTask, task_id, tenant_id)


def _load_document_lookup(
    db: Session,
    tenant_id: uuid.UUID,
    contract_id: uuid.UUID,
) -> tuple[dict[str, Document], dict[str, Document]]:
    """加载合同下的文档，构造 file_name / id 索引。"""
    from sqlalchemy import select

    docs = list(
        db.execute(
            select(Document).where(
                Document.tenant_id == tenant_id,
                Document.contract_id == contract_id,
            )
        ).scalars().all()
    )
    by_name = {d.file_name: d for d in docs}
    by_id = {str(d.id): d for d in docs}
    return by_name, by_id


def _evidence_docs(detail: dict | None) -> list[dict]:
    """从结果证据中提取所有参与比对的文档名/ID。

    “字段缺失”也是证据事实，不能因为文档落在 ``missing_fields`` 或 Judge 引用里，
    就从原件对照中消失。兼容旧证据只记录文件名，以及 V2 引用只记录 document_id。
    """
    if not isinstance(detail, dict):
        return []
    out: list[dict] = []

    def add_ref(value: object) -> None:
        if isinstance(value, str) and value.strip():
            out.append({"file_name": value.strip()})
            return
        if not isinstance(value, dict):
            return
        doc_id = value.get("doc_id") or value.get("document_id")
        name = value.get("doc_name") or value.get("file_name") or value.get("doc")
        if doc_id or name:
            out.append({
                "doc_id": str(doc_id) if doc_id else None,
                "file_name": str(name) if name else None,
            })

    def add_missing_fields(value: object) -> None:
        if not isinstance(value, list):
            return
        for missing in value:
            if not isinstance(missing, dict):
                continue
            files = missing.get("doc_files") or []
            if isinstance(files, list):
                for file_ref in files:
                    add_ref(file_ref)

    evidence = detail.get("evidence") or {}
    if isinstance(evidence, dict):
        for side in ("source", "target"):
            entry = evidence.get(side) or {}
            if not isinstance(entry, dict):
                continue
            docs = entry.get("docs")
            if isinstance(docs, list):
                for doc in docs:
                    add_ref(doc)
            add_missing_fields(entry.get("missing_fields"))

    # 一些 legacy 结果把缺口直接放在 detail 顶层。
    add_missing_fields(detail.get("missing_fields"))

    judge = detail.get("judge") or {}
    if isinstance(judge, dict):
        for key in ("citations", "citation_resolution"):
            refs = judge.get(key)
            if isinstance(refs, list):
                for ref in refs:
                    add_ref(ref)
    citations = detail.get("citations")
    if isinstance(citations, list):
        for ref in citations:
            add_ref(ref)
    return out


def _correction_evidence_refs(result: ReviewResult) -> list[dict]:
    """给人工修正事件保存可追溯的文档证据引用（领域中立、去重）。"""

    refs: list[dict] = []
    seen_ids: set[str] = set()
    seen_names: set[str] = set()
    if result.doc_id:
        refs.append({"document_id": str(result.doc_id), "role": "primary"})
        seen_ids.add(str(result.doc_id))
    for item in _evidence_docs(result.detail):
        doc_id = str(item.get("doc_id") or "")
        file_name = str(item.get("file_name") or "")
        if not doc_id and not file_name:
            continue
        if (doc_id and doc_id in seen_ids) or (file_name and file_name in seen_names):
            continue
        if doc_id:
            seen_ids.add(doc_id)
        if file_name:
            seen_names.add(file_name)
        ref: dict = {"role": "review_evidence"}
        if doc_id:
            ref["document_id"] = doc_id
        if file_name:
            ref["file_name"] = file_name
        refs.append(ref)
    return refs


def _result_to_item(
    r: ReviewResult,
    docs_by_name: Optional[dict[str, Document]] = None,
    docs_by_id: Optional[dict[str, Document]] = None,
) -> dict:
    """ReviewResult → 结果条目 dict（含批次 9 新增字段：status/severity/deviation/图谱实体）。"""
    related_docs: list[dict] = []
    seen_doc_ids: set[str] = set()

    def add_doc(doc: Optional[Document]) -> None:
        if doc is None:
            return
        doc_id = str(doc.id)
        if doc_id in seen_doc_ids:
            return
        seen_doc_ids.add(doc_id)
        related_docs.append({
            "doc_id": doc_id,
            "file_name": doc.file_name,
            "doc_type": doc.doc_type,
        })

    # 主绑定文档优先，保证单文档规则仍只出现一个“原件对照”入口。
    primary = None
    if docs_by_id and r.doc_id:
        primary = docs_by_id.get(str(r.doc_id))
    if primary is None:
        primary = r.document
    add_doc(primary)

    # 跨文件比对：从证据链中补齐 source/target 文档。
    for entry in _evidence_docs(r.detail):
        doc_id = entry.get("doc_id")
        doc = None
        if doc_id and docs_by_id:
            doc = docs_by_id.get(str(doc_id))
        if doc is None:
            name = entry.get("doc_name") or entry.get("file_name")
            if name and docs_by_name:
                doc = docs_by_name.get(str(name))
        add_doc(doc)

    return {
        "id": str(r.id),
        "rule_id": str(r.rule_id) if r.rule_id else None,
        "rule_text": r.rule_text,
        "doc_type": r.doc_type,
        "check_category": r.check_category,
        "doc_id": str(r.doc_id) if r.doc_id else None,
        "doc_name": r.document.file_name if r.document else None,
        "related_docs": related_docs,
        "result": r.result,
        "status": r.status,
        "status_history": r.status_history or [],
        "severity": r.severity,
        "deviation": r.deviation,
        "graph_source": r.graph_source,
        "graph_target": r.graph_target,
        "source": r.source,
        "confidence": r.confidence,
        "issue_desc": r.issue_desc,
        "detail": r.detail,
        "suggestion": r.suggestion,
    }


def _attach_review_escalation_projection(
    db: Session,
    tenant_id: uuid.UUID,
    items: list[dict],
    summary: dict,
) -> None:
    """Task E6.5：把人工决策分类投影**委派**给收件箱服务（唯一定义处）。

    分类判据（``classify_review_escalation``）与档位读取（``inbox_mode``）都只定义在
    ``exception_inbox_service``；本模块与收件箱页因此**不可能**各算一套。
    """

    from . import exception_inbox_service as inbox

    inbox.attach_review_escalation_projection(db, tenant_id, items, summary)


def get_results_by_rule(
    db: Session,
    tenant_id: uuid.UUID,
    task_id: uuid.UUID,
) -> dict:
    """按规则维度视图：所有结果列表 + 汇总。"""
    from sqlalchemy import select

    task = tenant_get(db, ReviewTask, task_id, tenant_id)
    if task is None:
        raise LookupError(f"审查任务不存在: {task_id}")

    stmt = (
        select(ReviewResult)
        .where(
            ReviewResult.tenant_id == tenant_id,
            ReviewResult.task_id == task_id,
        )
        .order_by(ReviewResult.check_category, ReviewResult.doc_type)
    )
    results = list(db.execute(stmt).scalars().all())

    docs_by_name, docs_by_id = _load_document_lookup(db, tenant_id, task.contract_id)
    items = [_result_to_item(r, docs_by_name, docs_by_id) for r in results]

    # 过滤：去重 + 合并 unverifiable 字段缺失噪声
    items = _filter_results(items)
    summary = _recompute_summary(items)
    # Task E6.5：非 off 档附加人工决策分类（off ⇒ 零新键）
    _attach_review_escalation_projection(db, tenant_id, items, summary)

    return {"task_id": str(task_id), "results": items, "summary": summary}


def get_results_by_doc(
    db: Session,
    tenant_id: uuid.UUID,
    task_id: uuid.UUID,
) -> dict:
    """按文档维度视图：每个文件参与的所有检查结果。"""
    from sqlalchemy import select

    task = tenant_get(db, ReviewTask, task_id, tenant_id)
    if task is None:
        raise LookupError(f"审查任务不存在: {task_id}")

    stmt = (
        select(ReviewResult)
        .where(
            ReviewResult.tenant_id == tenant_id,
            ReviewResult.task_id == task_id,
        )
        .order_by(ReviewResult.doc_id)
    )
    results = list(db.execute(stmt).scalars().all())

    # 先构造全部 items 列表，便于统一过滤
    docs_by_name, docs_by_id = _load_document_lookup(db, tenant_id, task.contract_id)
    all_items = [_result_to_item(r, docs_by_name, docs_by_id) for r in results]

    # 过滤：去重 + 合并 unverifiable 字段缺失噪声
    filtered_items = _filter_results(all_items)
    summary = _recompute_summary(filtered_items)
    # Task E6.5：非 off 档附加人工决策分类（与 by-rule **同一函数同一口径** ⇒ 计数相等）
    _attach_review_escalation_projection(db, tenant_id, filtered_items, summary)

    # 按文档分组
    docs_map: dict[str, dict] = {}
    no_doc_results: list[dict] = []
    for item in filtered_items:
        # 过滤后合并项的 doc_id 被置空，归到"未绑定文件"组
        doc_id_str = item.get("doc_id")
        if not doc_id_str:
            no_doc_results.append(item)
            continue
        if doc_id_str not in docs_map:
            # 从原始结果中找文档元信息
            orig = next((r for r in results if str(r.id) == item["id"]), None)
            doc = orig.document if orig else None
            docs_map[doc_id_str] = {
                "doc_id": doc_id_str,
                "file_name": doc.file_name if doc else item.get("doc_name"),
                "doc_type": item.get("doc_type") or (doc.doc_type if doc else None),
                "results": [],
            }
        docs_map[doc_id_str]["results"].append(item)

    docs_list = list(docs_map.values())
    # 有问题的文件置顶
    docs_list.sort(
        key=lambda d: (
            0 if any(r["result"] in ("fail", "unverifiable") for r in d["results"]) else 1,
            d.get("file_name") or "",
        )
    )
    if no_doc_results:
        docs_list.insert(0, {"file_name": None, "doc_type": None, "results": no_doc_results})

    return {"task_id": str(task_id), "docs": docs_list, "summary": summary}


def update_result_status(
    db: Session,
    tenant_id: uuid.UUID,
    result_id: uuid.UUID,
    status: Optional[str] = None,
    note: Optional[str] = None,
    *,
    verdict: Optional[str] = None,
    by_user_id: uuid.UUID | None = None,
    by_display_name: str | None = None,
    applicability: str | None = None,
    action: str | None = None,
) -> ReviewResult:
    """问题状态流转（9-1，C1）+ 人工纠正判定结论。

    - status：open/confirmed/fixed/closed 状态机流转，带审计历史；
    - verdict：人工纠正模型判错的结论（pass/fail/unverifiable）。纠正会留痕
      （detail.human_override）、清掉"需人工确认"标记，并写进人工修正账本
      （scope=review_judge），由判定提示词回灌给模型——同一类判错不再找人第二次。
    - applicability（Task E6.5 / Q5）：人工改判的**适用范围**（闭集
      ``result_meta.REVIEW_APPLICABILITY_VALUES``），逐字落
      ``detail.human_override.applicability`` 并**逐字进纠正账本 context**
      （既有消费者 ``judge_corrections_digest`` 会读到 ⇒ 不是死数据）。
      **只在真的发生改判时才有落点**：没有改判却传了它 ⇒ 报错（绝不静默丢弃，
      也绝不新建一个没人读的字段）。
    - action（Task E6.5 / Q4）：调用方动作串（收件箱的 ``accept_auto_fix`` /
      ``manual_ast_patch`` / ``waive``）**逐字**写进本次 ``status_history`` 末条的
      ``"action"`` 键 ⇒ 前端可如实显示"关闭路径=waive"，取不到就显示"关闭路径未记录"。
      本模块**不做 action → 文案映射表**。

    Raises:
        ValueError: 结果不存在、状态流转非法，或未给出任何要改的内容。
    """
    result = tenant_get(db, ReviewResult, result_id, tenant_id)
    if result is None:
        raise LookupError(f"审查结果不存在: {result_id}")
    if status is None and verdict is None:
        raise ValueError("status 与 result 至少提供一个")
    if applicability is not None and verdict is None:
        raise ValueError("applicability 只在人工改判（result）时有效")
    if action is not None and status is None:
        raise ValueError("action 只在状态流转（status）时有效：它记录的是关闭路径")

    overridden = False  # 本次是否真的发生了人工改判（决定是否写 human 指标事件）

    if status is not None:
        if not result_meta.can_transition(result.status, status):
            raise ValueError(f"非法状态流转: {result.status} → {status}")
        history = list(result.status_history or [])
        entry: dict = {
            "status": status,
            "at": datetime.now().isoformat(timespec="seconds"),
            "by": str(by_user_id) if by_user_id else "system",
            "by_name": by_display_name,
            "note": note,
        }
        if action is not None:
            # 逐字记录**调用方**的动作串（无映射表）；无此键 = 关闭路径未记录。
            entry["action"] = str(action)
        history.append(entry)
        result.status = status
        result.status_history = history

    if verdict is not None:
        verdict = str(verdict).strip()
        if verdict not in _VERDICTS:
            raise ValueError(f"非法判定结论: {verdict}（应为 pass/fail/unverifiable）")
        if applicability is not None:
            applicability = str(applicability).strip()
            if applicability not in result_meta.REVIEW_APPLICABILITY_VALUES:
                raise ValueError(
                    f"非法适用范围: {applicability}"
                    f"（应为 {list(result_meta.REVIEW_APPLICABILITY_VALUES)}）"
                )
        if verdict != result.result:
            overridden = True
            old_result = result.result
            detail = dict(result.detail or {})
            override: dict = {
                "from": old_result,
                "to": verdict,
                "reason": note or "",
                "at": datetime.now().isoformat(timespec="seconds"),
                "by": str(by_user_id) if by_user_id else "system",
                "by_name": by_display_name,
            }
            if applicability is not None:
                # 只在**真的改判**且调用方给了适用范围时加这个键 ⇒ 不传时
                # ``human_override`` 的键集与今天逐字相同（Q5）。
                override["applicability"] = applicability
            detail["human_override"] = override
            # 人工已经给出结论，就不必再挂着"需人工确认"
            detail.pop("manual_review_required", None)
            detail.pop("manual_review_reason", None)
            result.detail = detail
            result.result = verdict
            result.source = "human"
            result.severity, result.deviation = result_meta.compute_severity(
                verdict, result.check_category, detail
            )
            try:
                correction_ledger.record_correction(
                    db,
                    tenant_id,
                    scope="review_judge",
                    field="result",
                    before=old_result,
                    after=verdict,
                    target_type="review_result",
                    target_id=result.id,
                    doc_type=result.doc_type,
                    check_category=result.check_category,
                    # Task E7.1 / Q4：适用范围**作为实参**传进账本（不解析 context 文本）；
                    # 事件行把它落成**结构化列**（旧行 context 仍逐字保留，E6.5 承重不变）。
                    applicability=applicability,
                    context=_judge_correction_context(result),
                    note=note,
                    evidence_refs=_correction_evidence_refs(result),
                    by_user_id=by_user_id,
                )
            except Exception:  # pragma: no cover - 记账失败不影响结论落库
                logger.warning("判定纠正记账失败（不影响结论落库）", exc_info=True)

    db.add(result)
    db.commit()
    db.refresh(result)
    if overridden:
        # 改判已落库后再写指标（独立会话）：指标失败绝不会回滚人工结论
        _record_human_override(tenant_id, result, by_user_id=by_user_id)
    return result


def _record_human_override(
    tenant_id: uuid.UUID,
    result: ReviewResult,
    *,
    by_user_id: uuid.UUID | None = None,
) -> None:
    """人工改判写一条 human/human_decision 指标事件（独立会话，绝不影响改判）。

    相关 ID 优先取当前上下文，其次取所属审查任务上的 correlation_id，
    这样"人为什么介入"能和这次审查（以及触发它的导入/OCR/图谱）串在同一条链路上。
    """
    from ..database import SessionLocal, bind_tenant
    from .refactor_metrics import record_human_decision

    db = None
    try:
        db = SessionLocal()
        bind_tenant(db, tenant_id)
        correlation_id = current_correlation_id()
        if correlation_id is None and result.task_id is not None:
            review_task = tenant_get(db, ReviewTask, result.task_id, tenant_id)
            if review_task is not None:
                correlation_id = review_task.correlation_id
        record_human_decision(
            db,
            tenant_id=tenant_id,
            correlation_id=correlation_id,
            reason_code="verdict_override",
            counts={"human_decision": 1},
            refs={
                "review_result_id": result.id,
                "review_task_id": result.task_id,
                "rule_id": result.rule_id,
                "user_id": by_user_id,
            },
        )
        db.commit()
    except Exception:  # pragma: no cover - 指标失败不影响人工改判
        logger.warning("人工改判指标事件写入失败（不影响改判）", exc_info=True)
        if db is not None:
            db.rollback()
    finally:
        if db is not None:
            db.close()


def _judge_correction_context(result: ReviewResult) -> str:
    """人工判定纠正的上下文摘要（进修正账本，供判定提示词理解这条纠正）。

    Task E6.5 / Q5：``detail.human_override.applicability`` **逐字**放在**最前面**——
    既有消费者 ``correction_ledger.judge_corrections_digest`` 默认只取 context 的前
    ``context_chars=60`` 字符，放在末尾会被截掉（那就成了死数据）。
    """

    override = result.detail.get("human_override") if isinstance(result.detail, dict) else None
    applicability = (
        str(override.get("applicability") or "").strip()
        if isinstance(override, dict)
        else ""
    )
    parts = []
    if applicability:
        parts.append(f"适用范围：{applicability}")
    if result.rule_text:
        parts.append(f"规则：{result.rule_text}")
    if result.issue_desc:
        parts.append(f"模型原判：{result.issue_desc}")
    return "；".join(parts)
