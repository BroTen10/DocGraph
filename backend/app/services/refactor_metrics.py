# -*- coding: utf-8 -*-
"""重构指标服务（Task E0.1：重构前建立可观测基线）。

目的：让"新链路是否减少人工、提高覆盖、减少错误"这类问题有数据可答，而不是靠感觉。
本模块只做一件事——把**计数 / ID / 原因码**追加进 ``refactor_metric_events``，
再用同一套聚合函数读回来。

设计红线（docs/项目基线-智能优先原则.md + 任务拆解 E0.1）：

- **领域中立**：这里没有任何客户、单据、规则或场景专用分支，也没有业务关键词表；
  只有阶段 / 事件类型 / 原因码三组**可观测词汇**。业务语义留在 refs 的 ID 上，
  由各自的领域服务解释。
- **不写正文**：counts 只收非 bool 的 int，refs 只收白名单键 + 安全短 ID；
  规则正文、OCR 正文、客户名一律进不来（表内也没有任何 Text 列）。
- **不影响主流程**：写入失败或 Kill Switch 关闭只记日志；事件只 ``db.add``，
  commit 由调用方决定（``record_event_safely`` 例外，它自建会话）。

观测口径（E0.1，与计划 §5 成功指标对齐）：

- import：源行覆盖（expected/covered/missing）、规则总数/入库数、解析错误、缺陷分级；
- graph：节点/关系/规则数、自动确认/待确认；
- ocr：总数/完成/成功/失败；
- review：pass/fail/unverifiable + 统一判定指标（items_sent / verified / retried / escalated…）；
- human：人工改判事件（verdict_override）+ 修正账本聚合（每 100 条规则人工触达数）；
- learning（E7.2）：一次知识聚类运行的计数（planned/deferred/members/classes/knowledge/
  memberships/llm_calls/failed）——**触顶是延后不是丢失**，失败也必须留痕；
- learning（E7.3）：一次知识**评测**运行（六门判据的红/绿计数、verdict 分布、LLM 调用）
  与一次**晋升**运行（去重/评测/晋升/监测/回退计数）+ 复评判 `worsened` 的失败事件。
"""

from __future__ import annotations

import logging
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import LlmCorrection, OcrTask, RefactorMetricEvent, ReviewTask, RuleImportRun
from ..observability import (
    DEFAULT_PIPELINE_VERSION,
    PIPELINE_VERSION_LEGACY,
    current_correlation_id,
    normalize_correlation_id,
)
from .rule_validation_engine import LEGACY_DEPENDENCY_KEYS

logger = logging.getLogger(__name__)

# ============ 可观测词汇（领域中立，不含任何业务分支） ============
#: 六个阶段（E7.2 增加 ``learning``：人工修正 → 可复用知识候选的沉淀链路）。
STAGES: tuple[str, ...] = ("import", "graph", "ocr", "review", "human", "learning")

EVENT_TYPES: tuple[str, ...] = (
    "import_summary",
    "import_failure",
    "graph_summary",
    "graph_failure",
    "ocr_summary",
    "ocr_failure",
    "review_summary",
    "review_escalation",
    "human_decision",
    "human_summary",
    # 知识沉淀（E7.2）：一次聚类运行的摘要 / 失败（失败也必须可观测，绝不静默）
    "knowledge_cluster_summary",
    "knowledge_cluster_failure",
    # 知识评测与晋升（E7.3，Q8）：一次评测运行的摘要 / 失败 + 一次晋升运行的摘要 / 失败。
    # 复评判 `worsened` ⇒ `knowledge_promotion_failure`（⑧ 的事实来源；E7.3 只产事实、不产条目）。
    "knowledge_evaluation_summary",
    "knowledge_evaluation_failure",
    "knowledge_promotion_summary",
    "knowledge_promotion_failure",
    # 历史分支命中（E8.1）：一次 owner 运行的分支命中摘要 + 心跳（``branch_probe_runs``）。
    # **不新增 stage**（复用既有六阶段，门禁按 event_type + reason_code 聚合）。
    "legacy_branch_summary",
)

REASON_CODES: tuple[str, ...] = (
    # 通用
    "ok",
    "unknown",
    "timeout",
    "provider_unavailable",
    # 导入：源覆盖 / 解析 / 冲突 / Finding 处理
    "import_error",
    "empty_document",
    "parse_error",
    "source_uncovered",
    "conflict_found",
    "blocking_finding",
    "self_repaired",
    "escalated",
    "auto_accepted",
    "skipped",
    # 图谱
    "graph_error",
    "no_rules",
    "build_failed",
    # OCR
    "ocr_error",
    "partial_failure",
    "no_documents",
    # 审查 / 证据缺口
    "review_error",
    "verified",
    "retried",
    "not_found",
    "illegible",
    "conflicting",
    "unprocessed",
    "unverifiable",
    # 人工
    "verdict_override",
    "status_transition",
    "manual_rejected",
    "manual_accepted",
    # 知识沉淀（E7.2）：与 ``knowledge_candidate_service.CLUSTER_REASON_CODES`` 同词表
    # （那边是集群运行的**完整**原因码；这里是被指标层接受的子集，永远同步）。
    "clustered",
    "deferred",
    "no_unclustered_events",
    "mode_off",
    "llm_unavailable",
    "llm_output_invalid",
    "llm_output_truncated",
    "llm_output_empty",
    "knowledge_candidate_code_rejected",
    "cluster_group_uncovered",
    "cluster_group_duplicated",
    "cluster_group_unknown",
    "cluster_event_unknown",
    "cluster_target_unknown",
    "cluster_target_retired",
    "cluster_write_failed",
    "cluster_prompt_too_large",
    # 知识评测与晋升（E7.3）：与 ``knowledge_evaluator.EVALUATION_REASON_CODES`` /
    # ``knowledge_promotion.PROMOTION_REASON_CODES`` **同词表**（那边是完整原因码；
    # 这里是被指标层接受的**全部**原因码，永远同步）。
    # 六门判据（①–⑥）的失败码：
    "member_direction_conflict",
    "fingerprint_version_drift",
    "samples_not_improved",
    "knowledge_semantic_regression",
    "alias_binding_conflict",
    "applicability_unclear",
    "high_risk_requires_human_approval",
    "rollback_version_missing",
    # 如实降级 / 去重 / 监测 / 空轮
    "insufficient_evidence",
    "duplicate_knowledge",
    "knowledge_promotion_failure",
    "knowledge_recurrence_growth",
    "no_candidate_knowledge",
    # 渲染超预算：如实降级为 insufficient（**绝不**只评一部分样本）
    "prompt_too_large",
    # 历史分支命中（E8.1）：6 个原因码 = ① legacy fallback 按机制拆 2 个 + 其余 4 类各 1 个。
    # 与 ``legacy_branch_probe`` 的清单一一对应（那边是完整词表，这里是被指标层接受的子集）。
    "legacy_graph_fallback",
    "legacy_review_fallback",
    "keyword_classify_hit",
    "constant_alias_hit",
    "seed_rule_hit",
    "check_category_dispatch_hit",
)

# refs 白名单：只允许"能指向某个对象"的 ID 键
REF_KEYS: tuple[str, ...] = (
    "run_id",
    "task_id",
    "rule_set_id",
    "contract_id",
    "doc_id",
    "ocr_task_id",
    "review_task_id",
    "review_result_id",
    "snapshot_id",
    "graph_id",
    "rule_id",
    "intent_id",
    "finding_id",
    "correction_id",
    "batch_id",
    "user_id",
    # E7.3（加性）：知识行的稳定身份。评测 / 晋升 / 失败三类事件都要能被 ⑧ 与 E7.4 的
    # UI 按知识行筛出来（`wi1:knowledge_promotion_failure:knowledge|<id>`）。
    "knowledge_id",
)

# 流水线开关的 10 个配置键（E0.3 落值；E0.1 只建列并记录安全默认 off，见任务拆解 §1.3）
DEFAULT_PIPELINE_FLAGS: dict[str, str] = {
    "rules.lifecycle_v2_mode": "off",
    "rules.parser_v2_mode": "off",
    "rules.publish_v2_mode": "off",
    "graph.projection_v2_mode": "off",
    "review.version_pinned_mode": "off",
    "evidence.v2_mode": "off",
    "review.evidence_plan_v2_mode": "off",
    "review.evidence_bundle_v2_mode": "off",
    "exceptions.inbox_v2_mode": "off",
    "learning.knowledge_promotion_v2_mode": "off",
}

# ============ 数据清洗上限（"不写正文"的硬保证） ============
MAX_COUNT_KEYS = 64
MAX_REF_KEYS = 20
MAX_DEDUP_KEY = 160

_COUNT_KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
_REF_VALUE_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_PIPELINE_VERSION_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,32}$")
_DEDUP_KEY_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,160}$")

_METRICS_ENV_VAR = "REFACTOR_METRICS_ENABLED"
_DISABLED_VALUES = frozenset({"0", "false", "no", "off"})
_FLAG_MODES = frozenset({"off", "shadow", "canary", "on"})

# 进程内 Kill Switch：None = 跟随环境变量
_write_override: bool | None = None
_feature_flag_providers: list[Callable[..., Any]] = []
_pipeline_version_providers: list[Callable[..., Any]] = []


# ============ Kill Switch ============
def metrics_write_enabled() -> bool:
    """指标写入是否开启（默认开启：E0.1 的目的就是先建立重构前基线）。"""
    if _write_override is not None:
        return _write_override
    raw = os.environ.get(_METRICS_ENV_VAR)
    if raw is None:
        return True
    return raw.strip().lower() not in _DISABLED_VALUES


def set_metrics_write_enabled(enabled: bool | None) -> None:
    """进程内 Kill Switch：True/False 强制开关，None 恢复跟随环境变量。"""
    global _write_override
    _write_override = None if enabled is None else bool(enabled)


# ============ 数据清洗 ============
def clean_counts(raw: Any) -> dict[str, int]:
    """只保留"合法计数键 → 非 bool 的 int"；其余（含任何文本）直接丢弃。"""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, int] = {}
    for key, value in raw.items():
        if len(out) >= MAX_COUNT_KEYS:
            break
        if not isinstance(key, str) or not _COUNT_KEY_PATTERN.fullmatch(key):
            continue
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        out[key] = int(value)
    return out


def clean_refs(raw: Any) -> dict[str, str]:
    """只保留白名单键 + 匹配安全短 ID 模式的值；任何正文/自由文本被丢弃。"""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for key, value in raw.items():
        if len(out) >= MAX_REF_KEYS:
            break
        if key not in REF_KEYS or value is None or isinstance(value, bool):
            continue
        text = value if isinstance(value, str) else str(value)
        text = text.strip()
        if not _REF_VALUE_PATTERN.fullmatch(text):
            continue
        out[key] = text
    return out


def normalize_pipeline_version(value: Any) -> str | None:
    text = str(value or "").strip()
    return text if _PIPELINE_VERSION_PATTERN.fullmatch(text) else None


def _clean_dedup_key(value: Any) -> str | None:
    text = str(value or "").strip()
    return text if _DEDUP_KEY_PATTERN.fullmatch(text) else None


def _int(value: Any) -> int:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else 0


def _list_len(value: Any) -> int:
    return len(value) if isinstance(value, (list, tuple, set)) else 0


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ============ 流水线版本钩子（E2/E4 注入新版本；E0.1 恒 legacy-v1） ============
def register_pipeline_version_provider(provider: Callable[[str | None], Any] | None) -> None:
    """注册版本提供者（按注册顺序倒序取第一个可用值）；None 清空。"""
    if provider is None:
        _pipeline_version_providers.clear()
        return
    if provider not in _pipeline_version_providers:
        _pipeline_version_providers.append(provider)


def resolve_pipeline_version(stage: str | None = None) -> str:
    """解析当前生效的流水线版本；无 provider 时恒为 legacy-v1，永不抛异常。"""
    for provider in reversed(list(_pipeline_version_providers)):
        try:
            value = provider(stage)
        except Exception:  # pragma: no cover - provider 异常只降级
            logger.warning("pipeline version provider 失败，回落默认版本", exc_info=True)
            continue
        normalized = normalize_pipeline_version(value)
        if normalized:
            return normalized
    return DEFAULT_PIPELINE_VERSION


# ============ 开关快照（E0.3 落地后自动生效） ============
def register_feature_flags_provider(provider: Callable[..., Any] | None) -> None:
    """注册开关快照提供者；None 清空。"""
    if provider is None:
        _feature_flag_providers.clear()
        return
    if provider not in _feature_flag_providers:
        _feature_flag_providers.append(provider)


def _flatten_flag_payload(payload: dict) -> dict | None:
    """把开关快照归一为扁平 ``{key: mode}``，认不出来返回 None（按全 off 处理）。

    兼容两种形态：

    1. ``{"flags": {key: {"effective": "shadow"}}}``——E0.3 ``to_json()`` 的嵌套结构；
    2. ``{key: "shadow"}``——旧 provider / 测试注入的扁平 dict（非字符串值忽略）。

    两者都认不出来（含**嵌套/扁平空 dict**）一律返回 None：调用方按 ``defaults``
    记录，不能让"空快照"在不同形态下打出不同的 source 标签。
    """
    nested = payload.get("flags")
    if isinstance(nested, dict):
        flat: dict[str, str] = {}
        for key, entry in nested.items():
            value = entry.get("effective") if isinstance(entry, dict) else entry
            if isinstance(value, str):
                flat[str(key)] = value
        return flat or None
    flat = {str(key): value for key, value in payload.items() if isinstance(value, str)}
    return flat or None


def capture_feature_flags_snapshot(
    db: Session | None,
    tenant_id: uuid.UUID | None,
    *,
    rule_set_id: uuid.UUID | None = None,
    snapshot: Any = None,
) -> dict:
    """捕获任务启动时的开关快照（10 个 key + 来源 + 捕获时刻），永不抛异常。

    E0.3 之前 ``settings_service.get_pipeline_flags`` 还不存在：惰性导入失败按
    "defaults"（全 off）记录，E0.3 落地后自动切到 provider 值（"provider"）。
    provider 缺失/异常时回落全 off，保证快照永远可复现、可 JSON 序列化。

    ``rule_set_id``（Task E3.3，R-o3 修复）：开关可以配**规则集白名单**。E0.3 起这里
    一直没把 rule_set_id 传给 ``get_pipeline_flags`` ⇒ 配了规则集白名单的租户，快照里
    永远记 ``SCOPE_MISS_RULE_SET``（与运行期真实生效值不符，"可复现当次配置"名不副实）。
    本轮把 rule_set_id 透传下去。**注册的 provider 调用形状不变**（``provider(db, tenant_id)``）：
    它是测试注入点，改签名会把既有注入用例打成 TypeError。

    ``snapshot``（Task E3.3 / Q3）：调用方已经读过一次 ``get_pipeline_flags`` 时把它传进来
    ——"启动时固定版本"与"开关快照"共用**同一次**读取，避免同一次启动读两遍设置
    （两遍之间设置被改会得到"固定版本用旧值、快照用新值"的假一致）。
    """

    flags = dict(DEFAULT_PIPELINE_FLAGS)
    source = "defaults"
    payload: Any = None

    if snapshot is not None:
        payload = snapshot
        source = "provider"
    else:
        for provider in reversed(list(_feature_flag_providers)):
            try:
                payload = provider(db, tenant_id)
            except Exception:
                logger.warning("feature flag provider 失败，按全 off 记录", exc_info=True)
                source = "unavailable"
                payload = None
                break
            source = "provider" if payload is not None else "defaults"
            break

        if payload is None and not _feature_flag_providers:
            get_pipeline_flags: Any = None
            try:  # 惰性导入：E0.3 才提供该函数
                from .settings_service import get_pipeline_flags  # type: ignore[attr-defined]
            except Exception:
                get_pipeline_flags = None
            if get_pipeline_flags is not None:
                try:
                    payload = get_pipeline_flags(db, tenant_id, rule_set_id=rule_set_id)
                    source = "provider"
                except Exception:
                    logger.warning("读取流水线开关失败，按全 off 记录", exc_info=True)
                    source = "unavailable"
                    payload = None

    # ★ E0.3：PipelineFlagsSnapshot 的快照是**嵌套**结构（flags[key].effective），
    #   而 E0.1 的 provider 契约是扁平 {key: mode}。所以必须先试 effective_map()，
    #   再试 to_json() 的嵌套结构，最后才按扁平 dict 处理——顺序颠倒会让快照
    #   静默变成全 off（最危险的一种"看起来正常"）。
    if hasattr(payload, "effective_map"):
        try:
            flat = payload.effective_map()
            payload = flat if isinstance(flat, dict) else None
        except Exception:
            logger.warning("开关快照 effective_map 失败，按全 off 记录", exc_info=True)
            source = "unavailable"
            payload = None
    elif hasattr(payload, "to_json"):
        try:
            payload = payload.to_json()
        except Exception:
            logger.warning("开关快照序列化失败，按全 off 记录", exc_info=True)
            source = "unavailable"
            payload = None

    if isinstance(payload, dict):
        flat = _flatten_flag_payload(payload)
        if flat is None:
            if source == "provider":
                source = "defaults"
        else:
            for key in flags:
                value = flat.get(key)
                if isinstance(value, str) and value.strip().lower() in _FLAG_MODES:
                    flags[key] = value.strip().lower()
    elif source == "provider":
        source = "defaults"

    return {
        "schema": 1,
        "source": source,
        "captured_at": _utc_iso(),
        "flags": flags,
    }


def capture_task_context(
    db: Session | None,
    tenant_id: uuid.UUID | None,
    stage: str,
    *,
    rule_set_id: uuid.UUID | None = None,
    snapshot: Any = None,
) -> tuple[dict, str]:
    """任务创建时的统一启动上下文：``(开关快照, 流水线版本)``。

    后台任务必须在**线程启动前**取一次快照，运行中不得再读设置（否则会出现
    "跑一半换配置"的漂移）。本函数只做两件事，且**永不抛**：

    - ``capture_feature_flags_snapshot``：E0.3 起由 settings_service 提供，
      一次读取并返回嵌套快照（见该函数 docstring）；``rule_set_id`` 透传下去
      （Task E3.3 修掉 E0.3 未传规则集导致的"规则集白名单永不命中"缺陷）；
      ``snapshot`` 允许调用方复用已读到的 ``PipelineFlagsSnapshot``；
    - ``resolve_pipeline_version(stage)``：当前生效的流水线版本。

    捕获失败一律回退 ``({}, "legacy-v1")`` 并只 warning：任务创建绝不能被
    观测设施拖垮（与导入链路 ``rule_import_task._capture_feature_flags_snapshot`` 同一约定）。
    """
    try:
        snapshot_payload = capture_feature_flags_snapshot(
            db, tenant_id, rule_set_id=rule_set_id, snapshot=snapshot
        )
    except Exception:  # pragma: no cover - 快照 provider 已内部兜底
        logger.warning("捕获开关快照失败，回退空快照（不影响任务创建）", exc_info=True)
        snapshot_payload = {}
    try:
        version = resolve_pipeline_version(stage)
    except Exception:  # pragma: no cover - 版本 provider 已内部兜底
        logger.warning("解析流水线版本失败，回退默认版本", exc_info=True)
        version = DEFAULT_PIPELINE_VERSION
    return (snapshot_payload if isinstance(snapshot_payload, dict) else {}), version


# ============ 写入 ============
def record_event(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    stage: str,
    event_type: str,
    counts: Any = None,
    refs: Any = None,
    reason_code: str | None = None,
    correlation_id: str | None = None,
    pipeline_version: str | None = None,
    dedup_key: str | None = None,
) -> Optional[RefactorMetricEvent]:
    """追加一条指标事件；只 ``db.add``，不 commit / rollback（跟随调用方事务）。

    Raises:
        ValueError: stage / event_type / reason_code 不在枚举内（编程错误，快速失败）。
    """
    if stage not in STAGES:
        raise ValueError(f"未知指标阶段: {stage!r}（允许值: {', '.join(STAGES)}）")
    if event_type not in EVENT_TYPES:
        raise ValueError(f"未知指标事件类型: {event_type!r}")
    if reason_code is not None and reason_code not in REASON_CODES:
        raise ValueError(f"未知原因码: {reason_code!r}")

    if not metrics_write_enabled():
        return None

    event = RefactorMetricEvent(
        tenant_id=tenant_id,
        correlation_id=normalize_correlation_id(correlation_id) or current_correlation_id(),
        pipeline_version=normalize_pipeline_version(pipeline_version)
        or resolve_pipeline_version(stage),
        stage=stage,
        event_type=event_type,
        reason_code=reason_code,
        counts=clean_counts(counts),
        refs=clean_refs(refs),
        dedup_key=_clean_dedup_key(dedup_key),
    )
    db.add(event)
    return event


def record_event_safely(
    *,
    tenant_id: uuid.UUID,
    stage: str,
    event_type: str,
    counts: Any = None,
    refs: Any = None,
    reason_code: str | None = None,
    correlation_id: str | None = None,
    pipeline_version: str | None = None,
    dedup_key: str | None = None,
) -> Optional[RefactorMetricEvent]:
    """自建会话写入并提交；任何异常只 warning，返回 None（后台线程用）。"""
    if not metrics_write_enabled():
        return None
    from ..database import SessionLocal, bind_tenant

    db = SessionLocal()
    try:
        bind_tenant(db, tenant_id)
        event = record_event(
            db,
            tenant_id=tenant_id,
            stage=stage,
            event_type=event_type,
            counts=counts,
            refs=refs,
            reason_code=reason_code,
            correlation_id=correlation_id,
            pipeline_version=pipeline_version,
            dedup_key=dedup_key,
        )
        db.commit()
        if event is not None:
            db.refresh(event)
        return event
    except Exception:
        logger.warning(
            "指标事件写入失败（不影响主流程）: stage=%s event_type=%s",
            stage,
            event_type,
            exc_info=True,
        )
        try:
            db.rollback()
        except Exception:  # pragma: no cover
            pass
        return None
    finally:
        db.close()


def _dedup(stage: str, event_type: str, object_id: Any) -> str:
    return f"{stage}:{event_type}:{object_id}"[:MAX_DEDUP_KEY]


def _already_recorded(db: Session, tenant_id: uuid.UUID, dedup_key: str | None) -> bool:
    """先 SELECT 预查去重（不靠 IntegrityError：那会毒化调用方事务）。"""
    if not dedup_key:
        return False
    row = db.execute(
        select(RefactorMetricEvent.id)
        .where(
            RefactorMetricEvent.tenant_id == tenant_id,
            RefactorMetricEvent.dedup_key == dedup_key,
        )
        .limit(1)
    ).first()
    return row is not None


# ============ 汇总 emitter ============
def record_import_summary(
    db: Session,
    run: Any,
    *,
    correlation_id: str | None = None,
    pipeline_version: str | None = None,
    result: Any = None,
) -> Optional[RefactorMetricEvent]:
    """导入终态汇总事件（按 run.id 去重）。

    ``result`` 可传导入结果 dict（可选，兼容签名默认 None）：用于把
    ``source_coverage`` / ``conflict_report`` 折算成计数，便于与导入报告对账。
    """
    run_id = getattr(run, "id", None)
    tenant_id = getattr(run, "tenant_id", None)
    if run_id is None or tenant_id is None:
        return None
    if not metrics_write_enabled():
        return None
    dedup_key = _dedup("import", "import_summary", run_id)
    if _already_recorded(db, tenant_id, dedup_key):
        return None

    status = str(getattr(run, "status", "") or "")
    counts: dict[str, Any] = {
        "chunk_total": _int(getattr(run, "total_chunks", 0)),
        "chunk_parsed": _int(getattr(run, "parsed_chunks", 0)),
        "rule_total": _int(getattr(run, "total_rules", 0)),
        "rule_imported": _int(getattr(run, "imported_rules", 0)),
        "parse_error": _int(getattr(run, "import_errors", 0)),
        "conflict_found": _int(getattr(run, "conflict_found", 0)),
    }
    payload = result if isinstance(result, dict) else None
    coverage = (payload or {}).get("source_coverage")
    if isinstance(coverage, dict):
        counts["source_row_expected"] = _int(coverage.get("expected_rows"))
        counts["source_row_covered"] = _int(coverage.get("covered_rows"))
        counts["source_row_missing"] = _list_len(coverage.get("missing_rows"))
        counts["source_row_unexpected"] = _list_len(coverage.get("unexpected_rows"))
    # E2.4：人工 Skill 依赖度（8 键）。**不新增** reason_code / event_type：
    # 折算进既有的 import_summary 事件，键名与 rule_validation_engine 的词表一一对应。
    dependency = (payload or {}).get("legacy_dependency")
    if isinstance(dependency, dict):
        for key in LEGACY_DEPENDENCY_KEYS:
            value = dependency.get(key)
            if isinstance(value, bool) or not isinstance(value, int):
                continue
            counts[key] = max(0, int(value))
    report = (payload or {}).get("conflict_report")
    if isinstance(report, dict):
        counts["defect_total"] = _int(report.get("total_defects"))
        by_severity = report.get("by_severity")
        if isinstance(by_severity, dict):
            for severity in ("error", "warning", "info"):
                if severity in by_severity:
                    counts[f"defect_{severity}"] = _int(by_severity.get(severity))

    event_type = "import_failure" if status == "error" else "import_summary"
    return record_event(
        db,
        tenant_id=tenant_id,
        stage="import",
        event_type=event_type,
        counts=counts,
        refs={
            "run_id": run_id,
            "task_id": getattr(run, "task_id", None),
            "rule_set_id": getattr(run, "rule_set_id", None),
            "user_id": getattr(run, "user_id", None),
        },
        reason_code="import_error" if status == "error" else "ok",
        correlation_id=correlation_id or getattr(run, "correlation_id", None),
        pipeline_version=pipeline_version or getattr(run, "pipeline_version", None),
        dedup_key=dedup_key,
    )


def record_review_summary(
    db: Session,
    task: Any,
    *,
    correlation_id: str | None = None,
    pipeline_version: str | None = None,
) -> Optional[RefactorMetricEvent]:
    """审查任务终态汇总事件（按 task.id 去重），含统一判定指标。"""
    task_id = getattr(task, "id", None)
    tenant_id = getattr(task, "tenant_id", None)
    if task_id is None or tenant_id is None:
        return None
    if not metrics_write_enabled():
        return None
    dedup_key = _dedup("review", "review_summary", task_id)
    if _already_recorded(db, tenant_id, dedup_key):
        return None

    summary = getattr(task, "summary", None)
    summary = summary if isinstance(summary, dict) else {}
    counts: dict[str, Any] = {
        "review_total": _int(summary.get("total")),
        "review_pass": _int(summary.get("pass")),
        "review_fail": _int(summary.get("fail")),
        "review_unverifiable": _int(summary.get("unverifiable")),
    }
    judge = summary.get("judge")
    if isinstance(judge, dict):
        for key, value in judge.items():
            if isinstance(key, str) and _COUNT_KEY_PATTERN.fullmatch(f"judge_{key}"):
                if isinstance(value, int) and not isinstance(value, bool):
                    counts[f"judge_{key}"] = int(value)

    status = str(getattr(task, "status", "") or "")
    failed = status == "failed"
    return record_event(
        db,
        tenant_id=tenant_id,
        stage="review",
        event_type="review_summary",
        counts=counts,
        refs={
            "review_task_id": task_id,
            "contract_id": getattr(task, "contract_id", None),
            "snapshot_id": getattr(task, "snapshot_id", None),
        },
        reason_code="review_error" if failed else "ok",
        correlation_id=correlation_id or getattr(task, "correlation_id", None),
        pipeline_version=pipeline_version or getattr(task, "pipeline_version", None),
        dedup_key=dedup_key,
    )


def record_ocr_summary(
    db: Session,
    task: Any,
    *,
    reason_code: str | None = None,
    correlation_id: str | None = None,
    pipeline_version: str | None = None,
) -> Optional[RefactorMetricEvent]:
    """OCR 任务终态汇总事件（按 task.id + 事件类型去重）。"""
    task_id = getattr(task, "id", None)
    tenant_id = getattr(task, "tenant_id", None)
    if task_id is None or tenant_id is None:
        return None
    if not metrics_write_enabled():
        return None

    status = str(getattr(task, "status", "") or "")
    failed = status == "failed"
    failed_count = _int(getattr(task, "failed_count", 0))
    event_type = "ocr_failure" if failed else "ocr_summary"
    if reason_code is None:
        reason_code = "ocr_error" if failed else ("partial_failure" if failed_count else "ok")

    dedup_key = _dedup("ocr", event_type, task_id)
    if _already_recorded(db, tenant_id, dedup_key):
        return None

    return record_event(
        db,
        tenant_id=tenant_id,
        stage="ocr",
        event_type=event_type,
        counts={
            "ocr_total": _int(getattr(task, "total_count", 0)),
            "ocr_done": _int(getattr(task, "done_count", 0)),
            "ocr_success": _int(getattr(task, "success_count", 0)),
            "ocr_failed": failed_count,
        },
        refs={
            "ocr_task_id": task_id,
            "doc_id": getattr(task, "doc_id", None),
            "contract_id": getattr(task, "contract_id", None),
            "rule_set_id": getattr(task, "rule_set_id", None),
        },
        reason_code=reason_code,
        correlation_id=correlation_id or getattr(task, "correlation_id", None),
        pipeline_version=pipeline_version or getattr(task, "pipeline_version", None),
        dedup_key=dedup_key,
    )


def record_human_decision(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    correlation_id: str | None,
    reason_code: str,
    counts: Any = None,
    refs: Any = None,
    dedup_key: str | None = None,
) -> Optional[RefactorMetricEvent]:
    """人工决策事件（人只在 LLM 判不了时介入；介入本身要被观测）。"""
    if not metrics_write_enabled():
        return None
    return record_event(
        db,
        tenant_id=tenant_id,
        stage="human",
        event_type="human_decision",
        counts=counts,
        refs=refs,
        reason_code=reason_code,
        correlation_id=correlation_id,
        dedup_key=dedup_key,
    )


# ============ 聚合（只读） ============
def aggregate_events(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    stage: str | None = None,
    event_type: str | None = None,
    correlation_id: str | None = None,
    rule_set_id: uuid.UUID | str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
) -> dict:
    """按维度聚合指标事件：事件数、计数求和、原因码/阶段/类型分布、refs 合并。"""
    stmt = select(RefactorMetricEvent).where(RefactorMetricEvent.tenant_id == tenant_id)
    if stage is not None:
        stmt = stmt.where(RefactorMetricEvent.stage == stage)
    if event_type is not None:
        stmt = stmt.where(RefactorMetricEvent.event_type == event_type)
    if correlation_id is not None:
        stmt = stmt.where(RefactorMetricEvent.correlation_id == correlation_id)
    if rule_set_id is not None:
        stmt = stmt.where(
            RefactorMetricEvent.refs["rule_set_id"].astext == str(rule_set_id)
        )
    if since is not None:
        stmt = stmt.where(RefactorMetricEvent.created_at >= since)
    if until is not None:
        stmt = stmt.where(RefactorMetricEvent.created_at <= until)
    rows = list(db.execute(stmt.order_by(RefactorMetricEvent.created_at)).scalars().all())

    counts: dict[str, int] = {}
    reason_codes: dict[str, int] = {}
    stages: dict[str, int] = {}
    event_types: dict[str, int] = {}
    refs: dict[str, str] = {}
    for row in rows:
        stages[row.stage] = stages.get(row.stage, 0) + 1
        event_types[row.event_type] = event_types.get(row.event_type, 0) + 1
        if row.reason_code:
            reason_codes[row.reason_code] = reason_codes.get(row.reason_code, 0) + 1
        for key, value in (row.counts or {}).items():
            if isinstance(value, int) and not isinstance(value, bool):
                counts[key] = counts.get(key, 0) + int(value)
        for key, value in (row.refs or {}).items():
            refs.setdefault(key, value)

    return {
        "event_count": len(rows),
        "counts": counts,
        "reason_codes": reason_codes,
        "stages": stages,
        "event_types": event_types,
        "refs": refs,
        "first_at": rows[0].created_at.isoformat() if rows and rows[0].created_at else None,
        "last_at": rows[-1].created_at.isoformat() if rows and rows[-1].created_at else None,
    }


def aggregate_by_correlation(
    db: Session, tenant_id: uuid.UUID, correlation_id: str
) -> dict:
    """按 correlation_id 聚合（一次导入/审查链路的全阶段视图）。"""
    result = aggregate_events(db, tenant_id, correlation_id=correlation_id)
    result["correlation_id"] = correlation_id
    return result


def aggregate_human_metrics(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    rule_total: int | None = None,
) -> dict:
    """人工负担指标：只读聚合人工修正账本（LlmCorrection）。

    - human_correction_count：修正触达次数（SUM(hit_count)，同类修正按复发累加）；
    - human_cluster_count：不同修正簇数（COUNT(*)）；
    - human_repeat_correction_count：复发簇数（hit_count > 1）；
    - human_touch_per_100_rules：每 100 条规则的人工触达数；分母由调用方传入，
      缺省（None / 0）时不给比值。
    """
    stmt = select(
        func.count(LlmCorrection.id),
        func.count(LlmCorrection.id).filter(LlmCorrection.hit_count > 1),
        func.coalesce(func.sum(LlmCorrection.hit_count), 0),
    ).where(LlmCorrection.tenant_id == tenant_id)
    if since is not None:
        stmt = stmt.where(LlmCorrection.first_seen >= since)
    if until is not None:
        stmt = stmt.where(LlmCorrection.first_seen <= until)
    cluster_count, repeat_count, touch_count = db.execute(stmt).one()

    ratio: float | None = None
    if isinstance(rule_total, int) and rule_total > 0:
        ratio = round(100.0 * int(touch_count or 0) / rule_total, 4)
    return {
        "human_correction_count": int(touch_count or 0),
        "human_cluster_count": int(cluster_count or 0),
        "human_repeat_correction_count": int(repeat_count or 0),
        "human_touch_per_100_rules": ratio,
        "rule_total": int(rule_total) if isinstance(rule_total, int) and rule_total > 0 else None,
    }


def _empty_trail() -> dict:
    return {
        "import_runs": [],
        "ocr_tasks": [],
        "review_tasks": [],
        "events": [],
        "counts": {},
        "refs": {},
    }


def correlation_trail(db: Session, tenant_id: uuid.UUID, correlation_id: str | None) -> dict:
    """串起一条链路的全部留痕：导入 / OCR / 审查任务行 + 指标事件。

    图谱链路没有 DB 行，通过 graph_summary 事件的 snapshot_id 参与串联。
    correlation_id 为空时返回空链路（避免 NULL 匹配到历史任务）。
    """
    normalized = normalize_correlation_id(correlation_id)
    if not normalized:
        return _empty_trail()

    import_runs = db.execute(
        select(RuleImportRun).where(
            RuleImportRun.tenant_id == tenant_id,
            RuleImportRun.correlation_id == normalized,
        )
    ).scalars().all()
    ocr_tasks = db.execute(
        select(OcrTask).where(
            OcrTask.tenant_id == tenant_id,
            OcrTask.correlation_id == normalized,
        )
    ).scalars().all()
    review_tasks = db.execute(
        select(ReviewTask).where(
            ReviewTask.tenant_id == tenant_id,
            ReviewTask.correlation_id == normalized,
        )
    ).scalars().all()
    agg = aggregate_events(db, tenant_id, correlation_id=normalized)

    return {
        "import_runs": [{"id": str(row.id), "status": row.status} for row in import_runs],
        "ocr_tasks": [
            {"id": str(row.id), "status": row.status, "scope": row.scope} for row in ocr_tasks
        ],
        "review_tasks": [{"id": str(row.id), "status": row.status} for row in review_tasks],
        "events": [
            {
                "stage": event["stage"],
                "event_type": event["event_type"],
                "reason_code": event["reason_code"],
                "counts": event["counts"],
                "created_at": event["created_at"],
            }
            for event in _event_rows(db, tenant_id, normalized)
        ],
        "counts": agg["counts"],
        "refs": agg["refs"],
    }


def _event_rows(db: Session, tenant_id: uuid.UUID, correlation_id: str) -> list[dict]:
    rows = db.execute(
        select(RefactorMetricEvent)
        .where(
            RefactorMetricEvent.tenant_id == tenant_id,
            RefactorMetricEvent.correlation_id == correlation_id,
        )
        .order_by(RefactorMetricEvent.created_at)
    ).scalars().all()
    return [
        {
            "stage": row.stage,
            "event_type": row.event_type,
            "reason_code": row.reason_code,
            "counts": dict(row.counts or {}),
            "created_at": row.created_at.isoformat() if row.created_at else None,
        }
        for row in rows
    ]


__all__ = [
    "STAGES",
    "EVENT_TYPES",
    "REASON_CODES",
    "REF_KEYS",
    "DEFAULT_PIPELINE_FLAGS",
    "MAX_COUNT_KEYS",
    "MAX_REF_KEYS",
    "PIPELINE_VERSION_LEGACY",
    "DEFAULT_PIPELINE_VERSION",
    "metrics_write_enabled",
    "set_metrics_write_enabled",
    "clean_counts",
    "clean_refs",
    "normalize_pipeline_version",
    "register_pipeline_version_provider",
    "resolve_pipeline_version",
    "register_feature_flags_provider",
    "capture_feature_flags_snapshot",
    "capture_task_context",
    "record_event",
    "record_event_safely",
    "record_import_summary",
    "record_review_summary",
    "record_ocr_summary",
    "record_human_decision",
    "aggregate_events",
    "aggregate_by_correlation",
    "aggregate_human_metrics",
    "correlation_trail",
]
