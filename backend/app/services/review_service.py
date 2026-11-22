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
from .settings_service import get_setting
from .suggestion_service import build_suggestion_llm
from . import correction_ledger, result_meta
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
) -> ReviewTask:
    """启动审查任务（异步后台线程执行，立即返回任务）。

    完整流程：OCR → 字段提取 → 4 类检查 → 生成建议 → 持久化结果。
    correlation_id 未给出时读当前请求上下文；线程内显式重新绑定（裸线程不继承）。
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
    # E0.3：线程启动前用请求会话取一次开关快照与流水线版本，与任务行同一次 commit
    # 落库；线程内不再读设置，保证运行中不漂移（失败回退 {} + legacy-v1，不阻断创建）。
    flags_snapshot, pipeline_version = capture_task_context(db, tenant_id, "review")
    # 创建任务
    task = ReviewTask(
        tenant_id=tenant_id,
        contract_id=contract_id,
        snapshot_id=snapshot_id,
        status="running",
        progress=0,
        stage="初始化",
        start_time=datetime.now(),
        summary={},
        correlation_id=effective_correlation,
        pipeline_version=pipeline_version,
        feature_flags_snapshot=flags_snapshot,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    task_id = task.id

    # 后台线程：使用独立的 DB Session 执行管线（避免请求结束后 session 被关闭）
    from ..database import SessionLocal as SessionFactory

    def _run_in_thread():
        with correlation_context(effective_correlation):
            _run_review_thread(
                SessionFactory,
                tenant_id,
                task_id,
                contract_id,
                snapshot_id,
            )

    t = threading.Thread(target=_run_in_thread, name=f"review-{task_id}", daemon=True)
    t.start()

    return task


def _run_review_thread(
    session_factory,
    tenant_id: uuid.UUID,
    task_id: uuid.UUID,
    contract_id: uuid.UUID,
    snapshot_id: Optional[uuid.UUID],
) -> None:
    """后台线程体：执行审查管线并留档终态指标（相关 ID 已在线程入口绑定）。"""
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
        record_review_summary(db, task, correlation_id=task.correlation_id)
        db.commit()
    except Exception:  # pragma: no cover - 指标失败不影响审查
        logger.warning("审查指标事件写入失败（不影响审查）: task=%s", task.id, exc_info=True)
        db.rollback()


def _run_review_pipeline(
    db: Session,
    tenant_id: uuid.UUID,
    task: ReviewTask,
    contract: Contract,
    docs: list[Document],
    snapshot_id: Optional[uuid.UUID] = None,
) -> None:
    """执行审查管线。"""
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
        # 一期：审查链路内的漏补 OCR 同样使用该文档类型的 OCR 增强点
        pdata = resolve_ocr_profile(db, tenant_id, doc.doc_type, OCR_PROFILE_TYPE)
        r = process_document(
            doc,
            key_fields=pdata["field_list"]
            or resolve_field_template(db, tenant_id, doc.doc_type),
            db=db,
            extra_instructions=render_extra_instructions(
                db,
                tenant_id,
                doc.doc_type,
                pdata,
            ),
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
        task.progress = 5 + int((i + 1) / max(total, 1) * 50)  # 5%-55%
        db.commit()

    # ============ 阶段2：规则比对（图谱优先 + 旧逻辑 fallback） ============
    task.stage = "规则比对中（图谱审查）"
    task.progress = 60
    db.commit()

    results_from_graph: list[ReviewResult] = []
    graph_used = False
    try:
        from .graph_review_service import run_graph_review_with_contract
        results_from_graph = run_graph_review_with_contract(
            db,
            tenant_id,
            contract,
            docs,
            snapshot_id=snapshot_id,
        )
        if results_from_graph:
            graph_used = True
            logger.info("审查任务 %s: 使用图谱驱动，生成 %d 条结果", task.id, len(results_from_graph))
        else:
            logger.info("审查任务 %s: 图谱返回空结果，fallback 到旧逻辑", task.id)
    except ValueError as e:
        # 无图谱快照，fallback
        logger.info("审查任务 %s: 图谱不可用（%s），fallback 到旧逻辑", task.id, e)
    except Exception as e:
        # 图谱查询异常，fallback
        logger.warning("审查任务 %s: 图谱驱动审查失败（%s），fallback 到旧逻辑", task.id, e, exc_info=True)

    if graph_used:
        results.extend(results_from_graph)
    else:
        # 旧逻辑：加载该合同所属规则集下的启用规则（按 doc_type + check_category 索引）
        rules_by_key: dict[tuple[str, str], list[Rule]] = {}
        for rule in _load_enabled_rules(db, contract.rule_set_id):
            rules_by_key.setdefault((rule.doc_type, rule.check_category), []).append(rule)

        # 检查1：齐套性
        results.extend(_check_completeness(db, docs, rules_by_key, contract))

        # 检查2：印章
        results.extend(_check_stamp(db, docs, rules_by_key))

        # 检查3：信息准确性
        results.extend(
            _check_accuracy(db, tenant_id, docs, rules_by_key, contract)
        )

        # 检查4：时间逻辑
        results.extend(
            _check_time_logic(db, tenant_id, docs, rules_by_key, contract)
        )

    # ============ 阶段2.5：统一判定（证据包 + 大模型判定 + 机器验证） ============
    # 一条判定路径：意图编译 → 大模型带引用判定 → Python 验证门 → 绑定沉淀。
    # 判定失败/验证不通过 → 显性标「需人工确认」；任何异常都不影响确定性结果（护栏）。
    judge_metrics: dict = {}
    try:
        from .review_judge import run_unified_judgement

        enabled_rules = _load_enabled_rules(db, contract.rule_set_id)
        graph_data = _load_graph_data(db, tenant_id, contract, snapshot_id)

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
        )
        judge_metrics = report.as_dict()
        if report.enabled:
            logger.info(
                "审查任务 %s: 统一判定 送审 %d/%d 项，验证通过 %d，覆盖确定性结论 %d，"
                "重试 %d，交人工 %d，新增 %d，绑定沉淀 %d（升级 %d）",
                task.id, report.items_sent, report.items_total, report.verified,
                report.overrides, report.retried, report.escalated, report.created,
                report.bindings_recorded, report.bindings_promoted,
            )
    except Exception as e:
        logger.warning("审查任务 %s: 统一判定失败（不影响确定性结果）: %s", task.id, e, exc_info=True)

    # ============ 阶段3：生成建议 + 持久化 ============
    task.stage = "生成报告中（结果落库）"
    task.progress = 90
    db.commit()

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
    task.summary = summary
    task.status = "completed"
    task.progress = 100
    task.stage = "完成"
    task.end_time = datetime.now()
    db.commit()


def _load_graph_data(
    db: Session,
    tenant_id: uuid.UUID,
    contract: Contract,
    snapshot_id: Optional[uuid.UUID],
) -> Optional[dict]:
    """读取本次审查所用图谱的节点与边，供意图编译使用（失败返回 None，不阻塞审查）。

    E3.2：与 ``run_graph_review`` 走**同一条**读侧解析（开关四态 + 回退），
    否则"审查用版本图、意图编译读 legacy 图"会出现两张图混用的静默撕裂。
    """
    try:
        from ..neo4j_client import get_neo4j_client
        from . import versioned_graph_service

        graph_id: Optional[str] = None
        if snapshot_id is not None:
            snapshot = tenant_get(db, RuleSnapshot, snapshot_id, tenant_id)
            graph_id = snapshot.graph_id if snapshot is not None else None
        else:
            resolution = versioned_graph_service.resolve_active_graph(
                db, tenant_id, contract.rule_set_id
            )
            graph_id = resolution.graph_id
        if not graph_id:
            return None
        return get_neo4j_client().get_graph_data(graph_id, tenant_id)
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
    """从 result.detail.evidence 中提取参与比对的文档名/ID。

    兼容旧证据只记录 doc_name 的情况；新证据会同时记录 doc_id。
    """
    if not isinstance(detail, dict):
        return []
    evidence = detail.get("evidence") or {}
    if not isinstance(evidence, dict):
        return []
    out: list[dict] = []
    for side in ("source", "target"):
        entry = evidence.get(side) or {}
        docs = entry.get("docs") if isinstance(entry, dict) else None
        if isinstance(docs, list):
            out.extend(d for d in docs if isinstance(d, dict))
    return out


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
) -> ReviewResult:
    """问题状态流转（9-1，C1）+ 人工纠正判定结论。

    - status：open/confirmed/fixed/closed 状态机流转，带审计历史；
    - verdict：人工纠正模型判错的结论（pass/fail/unverifiable）。纠正会留痕
      （detail.human_override）、清掉"需人工确认"标记，并写进人工修正账本
      （scope=review_judge），由判定提示词回灌给模型——同一类判错不再找人第二次。

    Raises:
        ValueError: 结果不存在、状态流转非法，或未给出任何要改的内容。
    """
    result = tenant_get(db, ReviewResult, result_id, tenant_id)
    if result is None:
        raise LookupError(f"审查结果不存在: {result_id}")
    if status is None and verdict is None:
        raise ValueError("status 与 result 至少提供一个")

    overridden = False  # 本次是否真的发生了人工改判（决定是否写 human 指标事件）

    if status is not None:
        if not result_meta.can_transition(result.status, status):
            raise ValueError(f"非法状态流转: {result.status} → {status}")
        history = list(result.status_history or [])
        history.append(
            {
                "status": status,
                "at": datetime.now().isoformat(timespec="seconds"),
                "by": str(by_user_id) if by_user_id else "system",
                "by_name": by_display_name,
                "note": note,
            }
        )
        result.status = status
        result.status_history = history

    if verdict is not None:
        verdict = str(verdict).strip()
        if verdict not in _VERDICTS:
            raise ValueError(f"非法判定结论: {verdict}（应为 pass/fail/unverifiable）")
        if verdict != result.result:
            overridden = True
            old_result = result.result
            detail = dict(result.detail or {})
            detail["human_override"] = {
                "from": old_result,
                "to": verdict,
                "reason": note or "",
                "at": datetime.now().isoformat(timespec="seconds"),
                "by": str(by_user_id) if by_user_id else "system",
                "by_name": by_display_name,
            }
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
                    context=_judge_correction_context(result),
                    note=note,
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
    """人工判定纠正的上下文摘要（进修正账本，供判定提示词理解这条纠正）。"""
    parts = []
    if result.rule_text:
        parts.append(f"规则：{result.rule_text}")
    if result.issue_desc:
        parts.append(f"模型原判：{result.issue_desc}")
    return "；".join(parts)
