# -*- coding: utf-8 -*-
"""Task E2.3 / C3：Parser → Atomic Splitter → Critic → Validator → Self Repair → Finding 编排。

本模块是 E2.3 里**唯一碰 DB / LLM 的模块**（另两个是纯库：``rule_compiler_stages``
契约与纯函数、``rule_compiler_prompts`` 提示词装配）。

三条硬契约（计划 §1）：

1. ``validate_batch`` 一律显式 ``mode="compiler"``，且只吃**同一 run 的完整批次**（无分页）；
2. ``source_refs`` 只写 ``source|block|text_sha256|artifact_id|run_id|chunk_index``——
   由引擎从条款（E2.2 ``ClauseBlockRef``）确定性附加，模型无从伪造 ``source_key``；
3. **永不调用发布函数**（``evaluate_publish_gate`` / ``mark_ready_to_publish`` /
   ``create_draft_version``）：run 终态最多 ``resolving``。有源码扫描测试锁定。

事务切分（计划 §4，照 E1.3 影子适配器的"独立会话 + 失败隔离"写法）：

- **TX1**（``begin_compilation``）：artifact get-or-create + 建 run + ``pending → parsing``；
- 每阶段返回后**独立小事务**写 stage 行（``ON CONFLICT DO NOTHING`` ⇒ 阶段级幂等）；
- **TX2**（``_write_candidates``）：候选批 ``parsed`` → 逐条 ``validating`` + run ``parsing → validating``；
- **TX4**（``_write_repair_children``）：父候选 ``validating → self_repairing`` + 子候选
  ``parsed → validating``（自修复轮次）；
- **TX3**（``finalize_compilation``）：终态推进（``accepted`` / ``escalated``）+ Finding +
  confidence 写回 ``canonical_ast["metadata"]``（UNHASHED ⇒ 不影响 fingerprint）+
  run ``validating → resolving`` + ``recompute_run_stats``。

``off`` ⇒ **零读文件 / 零 LLM / 零写入 / 零 Finding**（``begin_compilation`` 直接返回 ``None``，
且不打开会话）。``begin_compilation`` / ``finalize_compilation`` / ``abort_compilation``
**绝不抛**：任何异常都降级为 ``state="failed"`` + warning，绝不影响调用方。
"""

from __future__ import annotations

import copy
import logging
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from ..llm_client import ERROR_INVALID_RESPONSE, LLMError
from ..models import (
    CandidateRuleRevision,
    RuleCompilationRun,
    RuleCompilationStage,
    RuleSourceArtifact,
)
from ..rule_ir import canonicalize_ast, validate_batch
from ..schemas.rule_clause import ClauseMapResult
from . import settings_service
from .rule_compiler_prompts import (
    CompilerPrompts,
    build_repair_issues,
    render_candidate_block,
    render_clause_block,
    render_critic_user,
    render_dedup_user,
    render_parser_user,
    render_repair_user,
    render_splitter_user,
)
from .rule_dedup_v2 import (
    MAX_PAIR_CHARS,
    PAYLOAD_PAIRS_PER_CANDIDATE,
    REASON_JSON_INVALID,
    REASON_LLM_FAILED,
    VERDICT_UNDECIDED,
    deterministic_outcome,
    finding_drafts_from_outcomes,
    incomplete_findings,
    is_incomplete_reason,
    normalize_adjudication,
    page_char_budget,
    render_pair,
    render_pairs,
    undecided_outcomes,
)
from .rule_execution_compiler import (
    ExecutionPlan,
    PlanFinding,
    compile_execution_plan,
    plan_census,
    plan_set_hash,
)
from .rule_semantic_index import (
    MAX_BUCKET_RULES,
    build_index,
    plan_pages,
)
from . import ontology_resolver as onto
from .rule_compiler_stages import (
    CANDIDATE_ESCALATION_REASONS,
    CANDIDATE_OMITTED_CODE,
    DEFAULT_DEDUP_MAX_CANDIDATE_PAIRS,
    DEFAULT_ONTOLOGY_AUTO_MATCH_THRESHOLD,
    DEFAULT_ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS,
    DEFAULT_ONTOLOGY_RECALL_FLOOR,
    DEFAULT_ONTOLOGY_RECALL_TOP_K,
    MAX_DEDUP_PAGES,
    ONTOLOGY_AUTO_MATCH_THRESHOLD_KNOB,
    ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS_KNOB,
    ONTOLOGY_RECALL_FLOOR_KNOB,
    ONTOLOGY_RECALL_TOP_K_KNOB,
    ONTOLOGY_STAGE,
    DEFAULT_DEDUP_PAIRS_PER_CALL,
    DEDUP_MAX_CANDIDATE_PAIRS_KNOB,
    DEDUP_PAIRS_PER_CALL_KNOB,
    DedupResponse,
    SEMANTIC_DEDUP_STAGE,
    dedup_max_candidate_pairs_from,
    dedup_pairs_per_call_from,
    COMPILER_PIPELINE_VERSION,
    COMPILER_PROMPT_KEYS,
    COMPILER_STAGES,
    COMPILER_TASK_ID,
    CRITIC_BATCH_CANDIDATES,
    CRITIC_DIMENSIONS,
    DEFAULT_MIN_CONFIDENCE,
    DEFAULT_REPAIR_MAX_ROUNDS,
    HUMAN_DECISION_REASON,
    LOW_CONFIDENCE_REASON,
    MIN_CONFIDENCE_KNOB,
    PARSER_BATCH_CLAUSES,
    REPAIR_ACCEPT,
    REPAIR_BATCH_CANDIDATES,
    REPAIR_BUDGET_EXHAUSTED,
    REPAIR_FAILED,
    REPAIR_LLM_FAILED,
    REPAIR_LOOP_DETECTED,
    REPAIR_NO_PROGRESS,
    REPAIR_RETRY,
    REPAIR_MAX_ROUNDS_KNOB,
    CandidateDraft,
    CandidateRef,
    ConfidenceBreakdown,
    CriticOutput,
    CriticResponse,
    FindingDraft,
    FindingRefs,
    ParserOutput,
    ParserResponse,
    RepairOutcome,
    RepairResponse,
    SplitterOutput,
    SplitterResponse,
    StageRecord,
    ast_fingerprint,
    batch_index_from_path,
    batch_signature,
    build_compiler_config_hash,
    calibrate_confidence,
    check_group_consistency,
    compute_compiler_idempotency_key,
    compute_critic_agreement,
    compute_source_coverage_component,
    compute_stability,
    compute_validator_pass,
    decision_after_repair,
    default_atomic_id,
    digest_payload,
    failing_error_count,
    findings_from_confidence,
    findings_from_coverage_gate,
    findings_from_critic_output,
    findings_from_llm_failure,
    findings_from_repair_outcome,
    findings_from_validator_report,
    gate_allows_candidates,
    group_drafts_from_candidates,
    min_confidence_from,
    normalize_settings,
    repair_max_rounds_from,
    resolve_compiler_mode,
    source_refs_from_clause_refs,
    stage_status,
    stop_reason,
)
from .rule_lifecycle_hash import hash_canonical_ast
from .rule_validation_engine import (
    SHAPE_CANONICAL_AST,
    CandidateView,
    FieldValidationOutcome,
    ValidationPlan,
    compile_validation_plan,
    empty_legacy_dependency,
    evaluate_candidates,
    merge_validation_report,
)
from .rule_lifecycle_service import (
    RUN_TERMINAL_STATUSES,
    recompute_run_stats,
    transition_candidate,
    transition_run,
    upsert_finding,
)
from .rule_shadow_adapter import build_model_snapshot, skill_identity

logger = logging.getLogger(__name__)

#: 编译模式开关（与 E2.2 同一个 key；只在快照与常量之间出现，绝不直读设置）。
COMPILER_MODE_KEY = "rules.parser_v2_mode"

#: 物料版本（``rule_source_artifacts.extractor_version``）：与 E1.3 影子物料**分开**，
#: 便于 E2.7 拒绝影子 artifact 时按版本区分。
COMPILER_EXTRACTOR_VERSION = COMPILER_PIPELINE_VERSION

#: 一次 LLM 调用的固定参数（结构与温度都要稳；不保存思维链）。
LLM_CALL_PARAMS: dict[str, Any] = {
    "temperature": 0.0,
    "max_tokens": 4096,
    "disable_thinking": True,
}

#: 默认重试次数（"带错误重试 1 次"，与 E2.2 一致）。
DEFAULT_RETRY_LIMIT = 1

#: 截断类 JSON 错误的特征（``llm_client`` 只给 ``invalid_response``）。
_TRUNCATION_HINTS: tuple[str, ...] = (
    "unterminated",
    "expecting ',' delimiter",
    "expecting property name",
    "expecting ':' delimiter",
    "unexpected end of json",
)

#: run 的**观察状态** → 失败原因码（原因码必须在该状态的合法出边里，坑 #2）。
_FAILURE_REASONS: dict[str, str] = {
    "pending": "input_invalid",
    "parsing": "parse_error",
    "validating": "validation_error",
    "resolving": "resolution_error",
}

#: 阶段行 payload 里允许出现的最大列表长度（防超长 JSONB）。
_MAX_PAYLOAD_ITEMS = 50


# ============================================================================
# C3-① 请求 / 结果 / 捕获器（纯内存）
# ============================================================================


def build_validation_plan(specs: Any) -> ValidationPlan | None:
    """把冻结点快照编译成校验计划（**永不抛**：非法输入退化为"没有约束"）。

    只走纯函数：编译器不读 DB、不读 Skill 表（Q8：快照冻结、运行中不漂移）。
    """

    if not specs:
        return None
    try:
        plan = compile_validation_plan(specs, shape=SHAPE_CANONICAL_AST)
    except Exception:  # noqa: BLE001 - 计划不可用只降级，绝不影响编译终态（R8）
        logger.warning("字段校验计划编译失败（按无字段校验运行）", exc_info=True)
        return None
    return plan


@dataclass(frozen=True)
class CompileRequest:
    """一次编译请求（``clause_map_result`` 来自 E2.2；模式只从 ``flags_snapshot`` 读）。"""

    tenant_id: uuid.UUID
    rule_set_id: uuid.UUID
    content_hash: str
    file_name: str = ""
    source_type: str = "upload_file"
    clause_map_result: Any = None
    flags_snapshot: Any = None
    correlation_id: str | None = None
    pipeline_version: str = COMPILER_PIPELINE_VERSION
    task_id: str | None = None
    skill_snapshot: Sequence[Mapping[str, Any]] = ()
    #: E2.4：字段校验**声明快照**（来自 Skill validations[]，由调用方在快照时刻冻结）。
    #: 编译器内不读 DB，只按这份数据编译纯内存计划（Q8）。
    validation_specs: Sequence[Mapping[str, Any]] = ()
    source_metadata: Mapping[str, Any] = field(default_factory=dict)
    #: 上游提取 / Clause Map 失败：覆盖门前置（E2.2 登记：``gate_passed`` 必须与
    #: ``status == "ok"`` 合取，``run_failed`` 一票否决）
    run_failed: bool = False
    #: 显式强制重编译：一律建子 run（Q4）
    force: bool = False

    def clause_map(self) -> ClauseMapResult | None:
        """把 ``clause_map_result`` 归一为 :class:`ClauseMapResult`（非法 ⇒ ``None``）。"""

        raw = self.clause_map_result
        if raw is None:
            return None
        if isinstance(raw, ClauseMapResult):
            return raw
        if isinstance(raw, Mapping):
            try:
                return ClauseMapResult.model_validate(dict(raw))
            except Exception:  # noqa: BLE001 - 非法输入按"没有 Clause Map"处理
                logger.warning("ClauseMapResult 反序列化失败（按输入不可用处理）", exc_info=True)
                return None
        return None


def validation_specs_from_plan(plan: Any) -> tuple[Mapping[str, Any], ...]:
    """``ValidationPlan``（E2.4）→ ``CompileRequest.validation_specs`` 的**冻结产物**。

    E2.4 §登记 ⑦ 的生产接线桥：调用方在**快照时刻**用
    ``rule_validation_engine.load_validation_plan(db, tenant_id, rule_set_id,
    scenario=..., skill_ids=..., strict_skill_ids=True)`` 装配计划（严格档 ⇒ 缺失/停用的
    Skill 直接报 ``unknown_skill_id``，与导入链路同一错误语义），再把 ``plan.specs``
    冻结进请求；编译器内**不再读 DB**（Q8：纯内存计划）。

    非计划输入 / 非映射条目一律跳过（``compile_validation_plan`` 自己会把不可执行的条目
    记进 ``unsupported``，这里不替它做判定）。
    """

    specs = getattr(plan, "specs", None)
    if isinstance(plan, Mapping):
        raw = plan.get("specs")
        specs = raw if raw is not None else specs
    if not isinstance(specs, (list, tuple)):
        return ()
    return tuple(dict(item) for item in specs if isinstance(item, Mapping))


@dataclass(frozen=True)
class CompilerOutcome:
    """一次编译的终局（``finalize`` / ``abort`` / ``load_run_outcome`` 的返回值）。"""

    state: str  # off | duplicate | failed | resolving
    run_id: uuid.UUID | None = None
    artifact_id: uuid.UUID | None = None
    candidates: int = 0
    findings: int = 0
    blocking_open: int = 0
    confidence_min: float | None = None
    confidence_mean: float | None = None
    repair_rounds: int = 0
    stages: int = 0
    accepted: int = 0
    escalated: int = 0
    error: str | None = None


class CompilerCapture:
    """一次编译的全部内存态事实（``off`` 时调用方拿到 ``None``）。

    纯内存：除 :meth:`begin_compilation` / ``finalize`` / ``abort`` 的显式写入外，
    本对象不持有会话、不缓存 ORM 实例（避免跨事务访问过期对象）。
    """

    def __init__(
        self,
        *,
        tenant_id: uuid.UUID,
        rule_set_id: uuid.UUID,
        artifact_id: uuid.UUID,
        run_id: uuid.UUID,
        artifact_content_hash: str | None = None,
        correlation_id: str | None = None,
        pipeline_version: str | None = None,
        task_id: str | None = None,
        mode: str = "live",
        prompts: CompilerPrompts | None = None,
        settings: Mapping[str, Any] | None = None,
        model_snapshot: Mapping[str, Any] | None = None,
        prompt_snapshot: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
        duplicate: bool = False,
        run_failed: bool = False,
        clause_map_result: Any = None,
        validation_plan: ValidationPlan | None = None,
    ) -> None:
        self.tenant_id = tenant_id
        self.rule_set_id = rule_set_id
        self.artifact_id = artifact_id
        self.run_id = run_id
        self.artifact_content_hash = artifact_content_hash or ""
        self.run_ref = self.artifact_content_hash or str(artifact_id)
        self.correlation_id = correlation_id
        self.pipeline_version = str(pipeline_version or COMPILER_PIPELINE_VERSION)
        self.task_id = task_id
        self.mode = mode
        self.prompts = prompts or CompilerPrompts.resolve()
        self.settings = normalize_settings(settings)
        self.model_snapshot: dict[str, Any] = dict(model_snapshot or {})
        self.prompt_snapshot: dict[str, Any] = dict(prompt_snapshot or {})
        self.idempotency_key = idempotency_key
        self.duplicate = bool(duplicate)
        self.run_failed = bool(run_failed)
        self.clause_map_result = clause_map_result
        #: E2.4：字段校验计划（纯内存、由 validation_specs 在快照时刻编译；异常一律降级为 None）
        self.validation_plan: ValidationPlan | None = validation_plan
        self.field_validation_degraded = False

        # 阶段产物（跨轮累积）
        self.parser = ParserOutput()
        self.splitter = SplitterOutput()
        self.critic = CriticOutput()
        self.validation_report: Any = None
        self.drafts: list[CandidateDraft] = []
        self.refs: dict[int, CandidateRef] = {}
        self.stages: list[StageRecord] = []
        self.findings: list[FindingDraft] = []
        self.confidence: dict[int, ConfidenceBreakdown] = {}
        self.llm_calls = 0
        self.repair_rounds = 0
        self.current_nos: list[int] = []
        self.accepted: list[int] = []
        self.escalated: list[int] = []
        self.escalations: dict[int, str] = {}
        self.critic_llm_failed = False
        self.stop_decision: str = REPAIR_ACCEPT
        self.error: str | None = None

    # ----- 便捷访问 -----

    @property
    def min_confidence(self) -> float:
        return min_confidence_from(self.settings)

    @property
    def max_rounds(self) -> int:
        return repair_max_rounds_from(self.settings)

    @property
    def dedup_max_candidate_pairs(self) -> int:
        return dedup_max_candidate_pairs_from(self.settings)

    @property
    def pairs_per_call(self) -> int:
        return dedup_pairs_per_call_from(self.settings)

    def candidate_refs(self, candidate_nos: Iterable[int] | None = None) -> FindingRefs:
        if candidate_nos is None:
            candidates = tuple(
                self.refs[no] for no in sorted(self.refs)
            )
        else:
            candidates = tuple(
                self.refs[no] for no in candidate_nos if no in self.refs
            )
        return FindingRefs(candidates=candidates, run_ref=self.run_ref)

    def ref_for(self, candidate_no: int) -> CandidateRef | None:
        return self.refs.get(int(candidate_no))

    def draft_for(self, candidate_no: int) -> CandidateDraft | None:
        for draft in self.drafts:
            if draft.candidate_no == int(candidate_no):
                return draft
        return None


# ============================================================================
# C3-② 会话 / 阶段行 / 失败标记（独立会话 + 绝不抛）
# ============================================================================


def _compiler_session(tenant_id: uuid.UUID):
    """编译器写入的**独立会话**：显式 ``bind_tenant``（未绑定会跳过第二道租户过滤）。"""

    from ..database import SessionLocal, bind_tenant

    db = SessionLocal()
    bind_tenant(db, tenant_id)
    return db


def _close(session: Any) -> None:
    if session is None:
        return
    try:
        session.close()
    except Exception:  # pragma: no cover - 关闭失败不应影响调用方
        logger.debug("关闭编译器会话失败", exc_info=True)


def _flat_flags(flags_snapshot: Any) -> dict[str, Any]:
    if isinstance(flags_snapshot, Mapping):
        return copy.deepcopy(dict(flags_snapshot))
    return {}


def _write_stage(capture: CompilerCapture, record: StageRecord) -> bool:
    """独立小事务写一条阶段行（``ON CONFLICT DO NOTHING`` ⇒ 阶段级幂等）。绝不抛。"""

    session = None
    try:
        session = _compiler_session(capture.tenant_id)
        candidate_id = None
        if record.candidate_no is not None:
            ref = capture.ref_for(record.candidate_no)
            candidate_id = ref.candidate_id if ref is not None else None
        values = {
            "tenant_id": capture.tenant_id,
            "rule_set_id": capture.rule_set_id,
            "run_id": capture.run_id,
            "candidate_id": candidate_id,
            "stage": str(record.stage),
            "attempt": max(1, int(record.attempt or 1)),
            "status": str(record.status),
            "reason_code": (str(record.reason_code)[:48] if record.reason_code else None),
            "input_digest": str(record.input_digest or digest_payload({}))[:64],
            "output_digest": (
                str(record.output_digest)[:64] if record.output_digest else None
            ),
            "payload": copy.deepcopy(dict(record.payload or {})),
            "model_snapshot": copy.deepcopy(dict(record.model_snapshot or {})),
            "prompt_snapshot": copy.deepcopy(dict(record.prompt_snapshot or {})),
            "llm_calls": max(0, int(record.llm_calls or 0)),
            "duration_ms": max(0, int(record.duration_ms or 0)),
        }
        session.execute(
            pg_insert(RuleCompilationStage).values(**values).on_conflict_do_nothing()
        )
        session.commit()
        capture.stages.append(record)
        return True
    except Exception:
        logger.warning(
            "阶段行写入失败（已忽略）: run=%s stage=%s", capture.run_id, record.stage, exc_info=True
        )
        if session is not None:
            try:
                session.rollback()
            except Exception:  # pragma: no cover
                pass
        return False
    finally:
        _close(session)


def _artifact_metadata(
    *,
    request: CompileRequest,
    mode: str,
    pipeline_version: str | None,
    idempotency_key: str | None,
) -> dict[str, Any]:
    metadata = copy.deepcopy(dict(request.source_metadata or {}))
    block = metadata.get("compiler")
    block = dict(block) if isinstance(block, Mapping) else {}
    block.update(
        {
            "task": COMPILER_TASK_ID,
            "mode": mode,
            "pipeline_version": str(pipeline_version or COMPILER_PIPELINE_VERSION),
            "idempotency_key": idempotency_key,
        }
    )
    metadata["compiler"] = block
    return metadata


def _get_or_create_artifact(session: Any, request: CompileRequest) -> Any:
    """按 ``(rule_set, content_hash, extractor_version)`` get-or-create；命中即复用，永不 UPDATE。"""

    def _query():
        return (
            session.execute(
                select(RuleSourceArtifact).where(
                    RuleSourceArtifact.tenant_id == request.tenant_id,
                    RuleSourceArtifact.rule_set_id == request.rule_set_id,
                    RuleSourceArtifact.content_hash == request.content_hash,
                    RuleSourceArtifact.extractor_version == COMPILER_EXTRACTOR_VERSION,
                )
            )
            .scalars()
            .first()
        )

    existing = _query()
    if existing is not None:
        return existing
    artifact = RuleSourceArtifact(
        tenant_id=request.tenant_id,
        rule_set_id=request.rule_set_id,
        source_type=str(request.source_type or "upload_file"),
        file_name=str(request.file_name or "")[:512],
        content_hash=str(request.content_hash),
        storage_ref=None,  # 临时文件会被 unlink：指向它就是假引用（E1.3 先例）
        extractor_version=COMPILER_EXTRACTOR_VERSION,
        source_metadata=copy.deepcopy(dict(request.source_metadata or {})),
        correlation_id=request.correlation_id,
    )
    try:
        with session.begin_nested():
            session.add(artifact)
            session.flush()
    except IntegrityError:
        existing = _query()
        if existing is not None:
            return existing
        raise
    return artifact


def _find_run_by_key(session: Any, tenant_id: uuid.UUID, idempotency_key: str) -> Any:
    return (
        session.execute(
            select(RuleCompilationRun).where(
                RuleCompilationRun.tenant_id == tenant_id,
                RuleCompilationRun.idempotency_key == idempotency_key,
            )
        )
        .scalars()
        .first()
    )


def _latest_attempt(session: Any, *, tenant_id: uuid.UUID, artifact_id: uuid.UUID, holder: Any) -> Any:
    """同一条重试链上的最近一次尝试（沿 ``parent_run_id`` 向下走完整棵重试树）。"""

    latest = holder
    frontier = [holder.id]
    seen = {holder.id}
    for _ in range(32):  # 防御性上限：重试链不会无限长
        rows = (
            session.execute(
                select(RuleCompilationRun).where(
                    RuleCompilationRun.tenant_id == tenant_id,
                    RuleCompilationRun.source_artifact_id == artifact_id,
                    RuleCompilationRun.parent_run_id.in_(frontier),
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            break
        next_frontier = [row.id for row in rows if row.id not in seen]
        if not next_frontier:
            break
        seen.update(next_frontier)
        frontier = next_frontier
        for row in rows:
            if (row.created_at, str(row.id)) > (latest.created_at, str(latest.id)):
                latest = row
    return latest


# ============================================================================
# C3-③ LLM 调用（带错误重试 1 次；只留结构化结果）
# ============================================================================


@dataclass(frozen=True)
class _CallOutcome:
    value: Any = None
    retry_count: int = 0
    error_code: str | None = None
    error_type: str | None = None
    calls: int = 0


def _output_error_code(exc: Exception) -> str:
    """LLM 异常 → 原因码：输出不可用（invalid / truncated）与调用不可用分开。"""

    if isinstance(exc, LLMError) and getattr(exc, "error_type", "") == ERROR_INVALID_RESPONSE:
        message = str(exc).lower()
        if any(hint in message for hint in _TRUNCATION_HINTS):
            return "llm_output_truncated"
        return "llm_output_invalid"
    return "llm_unavailable"


def _with_retry_note(messages: list[dict[str, str]], error_code: str | None) -> list[dict[str, str]]:
    note = (
        f"\n\n[上一次输出不可用：{error_code or 'llm_output_invalid'}]"
        "请严格按输出契约只输出合法 JSON，不要输出任何解释文字。"
    )
    return [*messages[:-1], {**messages[-1], "content": messages[-1]["content"] + note}]


def _call_model(
    llm: Any,
    messages: list[dict[str, str]],
    model_cls: Any,
    *,
    stage: str,
    retry_limit: int = DEFAULT_RETRY_LIMIT,
) -> _CallOutcome:
    """调一次 LLM 并把出参校验成 ``model_cls``；失败**带错误重试 1 次**后降级。"""

    last_code: str | None = None
    last_type: str | None = None
    calls = 0
    for attempt in range(retry_limit + 1):
        current = messages if attempt == 0 else _with_retry_note(messages, last_code)
        calls += 1
        try:
            payload = llm.chat_json(messages=current, **LLM_CALL_PARAMS)
        except Exception as exc:  # noqa: BLE001 - 任何调用期异常都必须降级而不是炸掉编译
            last_code = _output_error_code(exc)
            last_type = getattr(exc, "error_type", None) or type(exc).__name__
            logger.warning("规则编译 %s 第 %d 次调用失败：%s", stage, calls, exc)
            continue
        if not isinstance(payload, dict):
            last_code = "llm_output_invalid"
            last_type = type(payload).__name__
            continue
        try:
            return _CallOutcome(
                value=model_cls.model_validate(payload),
                retry_count=attempt,
                error_code=None,
                error_type=None,
                calls=calls,
            )
        except Exception as exc:  # noqa: BLE001 - 出参不合契约 = 输出不可用
            last_code = "llm_output_invalid"
            last_type = type(exc).__name__
            logger.warning("规则编译 %s 第 %d 次出参不合契约：%s", stage, calls, exc)
    return _CallOutcome(
        value=None, retry_count=retry_limit, error_code=last_code, error_type=last_type, calls=calls
    )


def _messages(system: str, user: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def _batched(items: Sequence[Any], size: int) -> list[list[Any]]:
    if size <= 0:
        return [list(items)] if items else []
    return [list(items[index : index + size]) for index in range(0, len(items), size)]


def _resolve_llm(llm: Any) -> Any:
    if llm is not None:
        return llm
    from ..llm_client import get_llm_client

    return get_llm_client()


# ============================================================================
# C3-④ AST 构造（引擎附加来源；模型只给语义）
# ============================================================================


def _clean_scalar_map(payload: Mapping[str, Any]) -> dict[str, Any]:
    """丢 None 与空串/空列表/空字典（但保留 0 / False 这类合法字面量）。"""

    out: dict[str, Any] = {}
    for key, value in payload.items():
        if value is None:
            continue
        if isinstance(value, (str, list, tuple, dict, set)) and len(value) == 0:
            continue
        out[key] = value
    return out


def _segment_index(segments: Iterable[Any]) -> dict[str, tuple[dict[str, Any], ...]]:
    index: dict[str, tuple[dict[str, Any], ...]] = {}
    for segment in segments or ():
        text = str(getattr(segment, "text", "") or "")
        key = _normalize_text(text)
        if not key or key in index:
            continue
        index[key] = source_refs_from_clause_refs(getattr(segment, "source_refs", ()) or ())
    return index


def _normalize_text(text: str) -> str:
    return " ".join(str(text or "").split())


def _clause_segments(
    declared: Sequence[str] | None,
    *,
    segments: Iterable[Any],
    fallback_refs: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """LLM 的片段的原文 → AST ``condition`` / ``exceptions``（来源由引擎附加）。

    ``declared is None`` ⇒ 沿用条款自带片段（含各自的来源引用，绝不丢来源）；
    显式给出片段时按**精确文本**匹配条款片段取来源，匹配不上回落条款正文块引用
    （仍在同一条款内可定位，绝不写 ``source_key``）。
    """

    available = list(segments or ())
    if declared is None:
        out: list[dict[str, Any]] = []
        for segment in available:
            entry: dict[str, Any] = {"text": str(getattr(segment, "text", "") or "")}
            refs = source_refs_from_clause_refs(getattr(segment, "source_refs", ()) or ())
            if refs:
                entry["source_refs"] = list(refs)
            out.append(entry)
        return out
    index = _segment_index(available)
    out = []
    for text in declared:
        entry = {"text": str(text)}
        refs = index.get(_normalize_text(str(text))) or tuple(fallback_refs)
        if refs:
            entry["source_refs"] = [dict(ref) for ref in refs]
        out.append(entry)
    return out


def _clause_primary_refs(clause: Any) -> tuple[dict[str, Any], ...]:
    return source_refs_from_clause_refs(getattr(clause, "source_refs", ()) or ())


def _ast_from_spec(
    spec: Any,
    *,
    clause: Any,
    atomic_id: str,
) -> dict[str, Any]:
    """LLM 草案 → 候选 AST（引擎补 ``schema_version`` / ``atomic_id`` / ``source_refs`` / ``provenance``）。"""

    primary = _clause_primary_refs(clause)
    ast: dict[str, Any] = {
        "schema_version": "2.0",
        "statement": str(getattr(spec, "statement", "") or ""),
        "subject": _clean_scalar_map(
            spec.subject.model_dump(exclude_none=True) if spec.subject is not None else {}
        ),
        "obligation": str(getattr(spec, "obligation", "") or ""),
    }
    obj = getattr(spec, "object", None)
    if obj is not None:
        payload = _clean_scalar_map(obj.model_dump(exclude_none=True))
        if payload:
            ast["object"] = payload
    operator = getattr(spec, "operator", None)
    if operator:
        ast["operator"] = str(operator)
    condition = _clause_segments(
        getattr(spec, "condition", None),
        segments=getattr(clause, "condition", ()) or (),
        fallback_refs=primary,
    )
    exceptions = _clause_segments(
        getattr(spec, "exceptions", None),
        segments=getattr(clause, "exceptions", ()) or (),
        fallback_refs=primary,
    )
    ast["condition"] = condition
    ast["exceptions"] = exceptions
    for key in (
        "quantifier",
        "at_least_n",
        "aggregate",
        "currency",
        "unit",
        "execution_hint",
        "group_id",
        "group_kind",
    ):
        value = getattr(spec, key, None)
        if value is not None:
            ast[key] = value
    tolerance = getattr(spec, "tolerance", None)
    if tolerance is not None:
        ast["tolerance"] = _clean_scalar_map(tolerance.model_dump(exclude_none=True))
    needs = [
        _clean_scalar_map(need.model_dump(exclude_none=True))
        for need in (getattr(spec, "evidence_requirements", None) or [])
    ]
    ast["evidence_requirements"] = needs
    intents = [str(item) for item in (getattr(spec, "intents", None) or []) if str(item).strip()]
    if intents:
        ast["intents"] = intents
    ast["atomic_id"] = atomic_id
    ast["source_refs"] = [dict(ref) for ref in primary]
    ast["provenance"] = {"origin": "compiler", "task": COMPILER_TASK_ID}
    return ast


def _canonical(ast: Mapping[str, Any]) -> dict[str, Any] | None:
    """规范化 AST（未知顶层键 / 非法结构 ⇒ ``None``，由调用方降级）。"""

    try:
        return dict(canonicalize_ast(dict(ast)))
    except Exception:  # noqa: BLE001 - 非法结构按候选构造失败处理（绝不落库）
        logger.warning("候选 AST 规范化失败（该候选不落库）", exc_info=True)
        return None


def _draft_from_spec(
    spec: Any,
    *,
    candidate_no: int,
    clause: Any,
    clause_id: str | None,
    repair_round: int = 0,
    origin: str = "compiler",
    parent_candidate_no: int | None = None,
) -> CandidateDraft | None:
    atomic_id = default_atomic_id(
        clause_id=clause_id, candidate_no=candidate_no, repair_round=repair_round
    )
    raw = _ast_from_spec(spec, clause=clause, atomic_id=atomic_id)
    canonical = _canonical(raw)
    if canonical is None:
        return None
    return CandidateDraft(
        candidate_no=candidate_no,
        canonical_ast=canonical,
        source_refs=tuple(canonical.get("source_refs") or ()),
        origin=origin,
        parent_candidate_no=parent_candidate_no,
        clause_id=clause_id,
        notes=getattr(spec, "notes", None),
    )


# ============================================================================
# C3-⑤ ① parser 阶段
# ============================================================================


def _clauses_of(clause_map: ClauseMapResult | None) -> list[Any]:
    if clause_map is None or clause_map.clause_map is None:
        return []
    return list(clause_map.clause_map.clauses or [])


def _coverage_payload(capture: CompilerCapture, clause_map: ClauseMapResult | None) -> dict[str, Any]:
    """覆盖事实（R6：写进 parser stage payload，**不进** ``RUN_STATS_KEYS``）。"""

    payload: dict[str, Any] = {"clause_map_status": getattr(clause_map, "status", None)}
    coverage = None
    if clause_map is not None and clause_map.clause_map is not None:
        coverage = clause_map.clause_map.coverage
    if coverage is not None:
        payload.update(
            {
                "source": str(getattr(coverage, "source", "") or ""),
                "source_blocks": int(getattr(coverage, "blocks_total", 0) or 0),
                "source_blocks_covered": int(getattr(coverage, "blocks_covered", 0) or 0),
                "source_coverage_ratio": float(getattr(coverage, "ratio", 0.0) or 0.0),
                "coverage_gate_passed": bool(getattr(coverage, "gate_passed", False)),
                "coverage_gate_reason": getattr(coverage, "gate_reason", None),
            }
        )
    payload["run_failed"] = bool(capture.run_failed)
    return payload


def _run_parser_stage(capture: CompilerCapture, llm: Any) -> None:
    """① Parser：clauses → 初始 AST（每 40 条 clause 一批；**不建候选**）。"""

    started = time.monotonic()
    clause_map = capture.clause_map_result
    clauses = _clauses_of(clause_map)
    coverage = _coverage_payload(capture, clause_map)
    base_input = digest_payload(
        {
            "stage": "parser",
            "clauses": [str(getattr(clause, "clause_id", "")) for clause in clauses],
            "clause_map_status": coverage.get("clause_map_status"),
        }
    )
    if not clauses:
        capture.parser = ParserOutput(
            status="failed", error_code="clause_map_empty", llm_calls=0
        )
        capture.findings.append(
            FindingDraft(
                finding_type="source_uncovered",
                reason_code="clause_map_empty",
                severity="error",
                blocking=True,
                target_kind="run",
                target_ref=capture.run_ref,
                discriminator="clause_map_empty",
                evidence=(
                    {"kind": "coverage_gate", "ref": coverage},
                ),
                impact={"stage": "parser"},
                recommended_action="recompile",
                stage="parser",
            )
        )
        _write_stage(
            capture,
            StageRecord(
                stage="parser",
                attempt=1,
                status="failed",
                reason_code="clause_map_empty",
                input_digest=base_input,
                output_digest=digest_payload({"candidates": 0}),
                payload={**coverage, "clauses": 0, "candidates": 0},
                model_snapshot=capture.model_snapshot,
                prompt_snapshot=capture.prompt_snapshot,
                duration_ms=int((time.monotonic() - started) * 1000),
            ),
        )
        return

    by_id = {str(getattr(clause, "clause_id", "")): clause for clause in clauses}
    produced: dict[str, dict[str, Any]] = {}
    omitted: list[str] = []
    warnings: list[str] = []
    error_code: str | None = None
    batches = _batched(clauses, PARSER_BATCH_CLAUSES)
    document_context = render_clause_block(clauses, limit=None)
    calls = 0
    failed_batches = 0
    for index, batch in enumerate(batches, start=1):
        user = render_parser_user(
            capture.prompts,
            file_name=str(getattr(clause_map.clause_map, "file_name", "") or ""),
            file_type=str(getattr(clause_map.clause_map, "file_type", "") or ""),
            clauses_text=render_clause_block(batch),
            document_context=document_context,
            batch_index=index,
            batch_total=len(batches),
        )
        outcome = _call_model(
            llm,
            _messages(capture.prompts.parser_system, user),
            ParserResponse,
            stage="parser",
        )
        calls += outcome.calls
        if outcome.value is None:
            error_code = error_code or outcome.error_code
            failed_batches += 1
            continue
        response: ParserResponse = outcome.value
        if not response.candidates and not response.omitted_clause_ids:
            error_code = error_code or "llm_output_empty"
            failed_batches += 1
            continue
        for spec in response.candidates:
            clause_id = str(spec.clause_id or "").strip()
            clause = by_id.get(clause_id)
            if clause is None:
                warnings.append(f"unknown_clause_id:{clause_id}")
                continue
            draft = _draft_from_spec(
                spec, candidate_no=len(produced) + 1, clause=clause, clause_id=clause_id
            )
            if draft is None:
                error_code = error_code or "llm_output_invalid"
                continue
            produced[clause_id] = {
                "clause_id": clause_id,
                "ast": dict(draft.canonical_ast),
                "source_refs": [dict(ref) for ref in draft.source_refs],
                "notes": draft.notes,
            }
        omitted.extend(str(item) for item in response.omitted_clause_ids)

    declared_omitted = [item for item in omitted if item in by_id]
    unknown_omitted = [item for item in omitted if item not in by_id]
    if unknown_omitted:
        warnings.append(f"unknown_omitted_clause_ids:{len(unknown_omitted)}")
    missing = [
        clause_id
        for clause_id in by_id
        if clause_id not in produced and clause_id not in set(declared_omitted)
    ]
    if missing:
        # LLM 漏项 ≠ 没有内容：漏掉的条款一律留痕并**阻塞**（绝不静默丢规则）
        capture.findings.append(
            FindingDraft(
                finding_type="missing_value",
                reason_code="clause_without_candidate",
                severity="error",
                blocking=True,
                target_kind="run",
                target_ref=capture.run_ref,
                discriminator="clause_without_candidate",
                evidence=(
                    {
                        "kind": "clause_map",
                        "ref": {
                            "stage": "parser",
                            "omitted_clause_ids": missing[:_MAX_PAYLOAD_ITEMS],
                            "clauses": len(clauses),
                        },
                    },
                ),
                impact={
                    "clauses": len(clauses),
                    "missing": len(missing),
                    "clause_ids": missing[:_MAX_PAYLOAD_ITEMS],
                },
                recommended_action="recompile",
                stage="parser",
            )
        )
    if declared_omitted:
        capture.findings.append(
            FindingDraft(
                finding_type="uncertainty",
                reason_code="clause_omitted_by_parser",
                severity="info",
                blocking=False,
                target_kind="run",
                target_ref=capture.run_ref,
                discriminator="clause_omitted_by_parser",
                evidence=(
                    {
                        "kind": "clause_map",
                        "ref": {
                            "omitted_clause_ids": declared_omitted[:_MAX_PAYLOAD_ITEMS],
                            "stage": "parser",
                        },
                    },
                ),
                impact={"omitted": len(declared_omitted)},
                recommended_action="recompile",
                stage="parser",
            )
        )

    capture.llm_calls += calls
    status = stage_status(error_code=error_code, degraded=failed_batches > 0)
    capture.parser = ParserOutput(
        candidates=tuple(produced.values()),
        omitted_clause_ids=tuple([*declared_omitted, *missing]),
        warnings=tuple(warnings),
        llm_calls=calls,
        error_code=error_code,
        status=status,
    )
    payload = {
        **coverage,
        "clauses": len(clauses),
        "candidates": len(produced),
        "omitted_clause_ids": [*declared_omitted, *missing][:_MAX_PAYLOAD_ITEMS],
        "batches": len(batches),
        "failed_batches": failed_batches,
        "warnings": warnings[:_MAX_PAYLOAD_ITEMS],
        "covered_keys": list(
            getattr(
                getattr(getattr(clause_map, "clause_map", None), "coverage", None),
                "covered_keys",
                [],
            )
            or []
        )[:_MAX_PAYLOAD_ITEMS],
    }
    if error_code:
        capture.findings.extend(
            findings_from_llm_failure(
                stage="parser", error_code=error_code, source=capture.candidate_refs(())
            )
        )
    _write_stage(
        capture,
        StageRecord(
            stage="parser",
            attempt=1,
            status=status,
            reason_code=error_code,
            input_digest=base_input,
            output_digest=digest_payload(
                {
                    "candidates": [item["clause_id"] for item in produced.values()],
                    "omitted_clause_ids": [*declared_omitted, *missing],
                }
            ),
            payload=payload,
            model_snapshot=capture.model_snapshot,
            prompt_snapshot=capture.prompt_snapshot,
            llm_calls=calls,
            duration_ms=int((time.monotonic() - started) * 1000),
        ),
    )


# ============================================================================
# C3-⑥ ② atomic splitter 阶段（建候选 + 组草稿）
# ============================================================================


def _parser_draft_items(capture: CompilerCapture, clause_map: ClauseMapResult | None) -> list[dict[str, Any]]:
    by_id = {str(getattr(clause, "clause_id", "")): clause for clause in _clauses_of(clause_map)}
    items: list[dict[str, Any]] = []
    for index, candidate in enumerate(capture.parser.candidates, start=1):
        clause_id = str(candidate.get("clause_id") or "")
        items.append(
            {
                "no": index,
                "clause_id": clause_id,
                "ast": dict(candidate.get("ast") or {}),
                "clause": by_id.get(clause_id),
            }
        )
    return items


def _run_splitter_stage(capture: CompilerCapture, llm: Any) -> None:
    """② Atomic Splitter：一条一判定 + 组合建组（建候选行由 TX2 完成）。"""

    started = time.monotonic()
    clause_map = capture.clause_map_result
    items = _parser_draft_items(capture, clause_map)
    base_input = digest_payload(
        {"stage": "atomic_splitter", "candidates": [item["clause_id"] for item in items]}
    )
    if not items:
        capture.splitter = SplitterOutput(status="skipped")
        _write_stage(
            capture,
            StageRecord(
                stage="atomic_splitter",
                attempt=1,
                status="skipped",
                input_digest=base_input,
                payload={"candidates": 0, "reason": "no_parser_candidates"},
                model_snapshot=capture.model_snapshot,
                prompt_snapshot=capture.prompt_snapshot,
                duration_ms=int((time.monotonic() - started) * 1000),
            ),
        )
        return

    renders = [
        (
            item["no"],
            item["ast"],
            str(getattr(item["clause"], "text", "") or ""),
        )
        for item in items
    ]
    user = render_splitter_user(
        capture.prompts,
        file_name=str(getattr(getattr(clause_map, "clause_map", None), "file_name", "") or ""),
        file_type=str(getattr(getattr(clause_map, "clause_map", None), "file_type", "") or ""),
        candidates_text=render_candidate_block(renders, limit=None),
        clauses_text=render_clause_block(
            [item["clause"] for item in items if item["clause"]], limit=None
        ),
        document_context=render_clause_block(_clauses_of(clause_map), limit=None),
    )
    outcome = _call_model(
        llm,
        _messages(capture.prompts.splitter_system, user),
        SplitterResponse,
        stage="atomic_splitter",
    )
    calls = outcome.calls
    capture.llm_calls += calls
    warnings: list[str] = []
    drafts: list[CandidateDraft] = []
    error_code = outcome.error_code
    used_sources: set[int] = set()

    if outcome.value is None:
        # 拆分失败**不丢**解析结果：原样降级为候选（status=degraded + 原因码）
        for item in items:
            raw = dict(item["ast"])
            canonical = _canonical(raw)
            if canonical is None:
                continue
            drafts.append(
                CandidateDraft(
                    candidate_no=len(drafts) + 1,
                    canonical_ast=canonical,
                    source_refs=tuple(canonical.get("source_refs") or ()),
                    origin="compiler",
                    clause_id=item["clause_id"],
                )
            )
            used_sources.add(int(item["no"]))
    else:
        response: SplitterResponse = outcome.value
        if not response.candidates:
            error_code = error_code or "llm_output_empty"
        for spec in response.candidates:
            source_no = spec.source_no
            item = (
                items[source_no - 1]
                if isinstance(source_no, int) and 0 < source_no <= len(items)
                else None
            )
            clause_id = str(spec.clause_id or (item["clause_id"] if item else "") or "")
            clause = item["clause"] if item is not None else None
            draft = _draft_from_spec(
                spec,
                candidate_no=len(drafts) + 1,
                clause=clause,
                clause_id=clause_id or None,
            )
            if draft is None:
                error_code = error_code or "llm_output_invalid"
                continue
            if item is None:
                warnings.append(f"unknown_source_no:{source_no}")
            else:
                used_sources.add(int(item["no"]))
            drafts.append(draft)
        declared = {int(no) for no in response.omitted_candidate_nos}
        declared = {no for no in declared if 0 < no <= len(items)}
        if declared:
            capture.findings.append(
                FindingDraft(
                    finding_type="uncertainty",
                    reason_code=CANDIDATE_OMITTED_CODE,
                    severity="info",
                    blocking=False,
                    target_kind="run",
                    target_ref=capture.run_ref,
                    discriminator=CANDIDATE_OMITTED_CODE,
                    evidence=(
                        {
                            "kind": "clause_map",
                            "ref": {
                                "omitted_candidate_nos": sorted(declared)[:_MAX_PAYLOAD_ITEMS],
                                "stage": "atomic_splitter",
                            },
                        },
                    ),
                    impact={"omitted": len(declared)},
                    recommended_action="recompile",
                    stage="atomic_splitter",
                )
            )
        undeclared = [
            int(item["no"])
            for item in items
            if int(item["no"]) not in used_sources and int(item["no"]) not in declared
        ]
        if undeclared:
            # 输出缺项：未声明的丢弃 = 规则静默消失 —— 保留原候选并**阻塞**
            for item in items:
                if int(item["no"]) not in undeclared:
                    continue
                canonical = _canonical(dict(item["ast"]))
                if canonical is None:
                    continue
                drafts.append(
                    CandidateDraft(
                        candidate_no=len(drafts) + 1,
                        canonical_ast=canonical,
                        source_refs=tuple(canonical.get("source_refs") or ()),
                        origin="compiler",
                        clause_id=item["clause_id"],
                    )
                )
            capture.findings.append(
                FindingDraft(
                    finding_type="missing_value",
                    reason_code="candidate_without_splitter_output",
                    severity="error",
                    blocking=True,
                    target_kind="run",
                    target_ref=capture.run_ref,
                    discriminator="candidate_without_splitter_output",
                    evidence=(
                        {
                            "kind": "clause_map",
                            "ref": {
                                "undeclared_candidate_nos": undeclared[:_MAX_PAYLOAD_ITEMS],
                                "stage": "atomic_splitter",
                            },
                        },
                    ),
                    impact={"undeclared": len(undeclared), "candidates": len(items)},
                    recommended_action="recompile",
                    stage="atomic_splitter",
                )
            )

    asts = [(draft.candidate_no, draft.canonical_ast) for draft in drafts]
    groups = group_drafts_from_candidates(asts)
    for finding in check_group_consistency(asts):
        capture.findings.append(finding)
    capture.drafts = drafts
    status = stage_status(error_code=error_code, degraded=bool(warnings))
    capture.splitter = SplitterOutput(
        candidates=tuple(drafts),
        groups=groups,
        omitted_candidate_nos=tuple(sorted(declared) if outcome.value is not None else ()),
        warnings=tuple(warnings),
        llm_calls=calls,
        error_code=error_code,
        status=status,
    )
    if error_code:
        capture.findings.extend(
            findings_from_llm_failure(
                stage="atomic_splitter", error_code=error_code, source=capture.candidate_refs(())
            )
        )
    _write_stage(
        capture,
        StageRecord(
            stage="atomic_splitter",
            attempt=1,
            status=status,
            reason_code=error_code,
            input_digest=base_input,
            output_digest=digest_payload(
                {
                    "candidates": [draft.clause_id for draft in drafts],
                    "groups": [
                        {
                            "group_key": group.group_key,
                            "logic": group.logic,
                            "threshold": group.threshold,
                            "members": list(group.member_candidate_nos),
                        }
                        for group in groups
                    ],
                }
            ),
            payload={
                "candidates": len(drafts),
                "parser_candidates": len(items),
                "groups": len(groups),
                "group_drafts": [
                    {
                        "group_key": group.group_key,
                        "logic": group.logic,
                        "threshold": group.threshold,
                        "members": list(group.member_candidate_nos),
                    }
                    for group in groups
                ][:_MAX_PAYLOAD_ITEMS],
                "warnings": warnings[:_MAX_PAYLOAD_ITEMS],
            },
            model_snapshot=capture.model_snapshot,
            prompt_snapshot=capture.prompt_snapshot,
            llm_calls=calls,
            duration_ms=int((time.monotonic() - started) * 1000),
        ),
    )


# ============================================================================
# C3-⑦ TX2 / TX4：候选与自修复子候选（状态机唯一入口）
# ============================================================================


def _write_candidates(capture: CompilerCapture) -> None:
    """TX2：候选批（``parsed``）+ 逐条 ``parsed → validating`` + run ``parsing → validating``。"""

    session = _compiler_session(capture.tenant_id)
    try:
        rows: list[CandidateRuleRevision] = []
        for draft in capture.drafts:
            rows.append(
                CandidateRuleRevision(
                    tenant_id=capture.tenant_id,
                    rule_set_id=capture.rule_set_id,
                    run_id=capture.run_id,
                    candidate_no=int(draft.candidate_no),
                    schema_version=str(
                        draft.canonical_ast.get("schema_version") or "2.0"
                    ),
                    canonical_ast=copy.deepcopy(dict(draft.canonical_ast)),
                    source_refs=[dict(ref) for ref in draft.source_refs],
                    fingerprint=hash_canonical_ast(draft.canonical_ast),
                    status="parsed",
                    origin="compiler",
                )
            )
        session.add_all(rows)
        session.flush()
        for row in rows:
            capture.refs[int(row.candidate_no)] = CandidateRef(
                candidate_no=int(row.candidate_no),
                fingerprint=str(row.fingerprint),
                candidate_id=row.id,
                clause_id=capture.draft_for(int(row.candidate_no)).clause_id
                if capture.draft_for(int(row.candidate_no))
                else None,
                atomic_id=str(row.canonical_ast.get("atomic_id") or "") or None,
                group_id=str(row.canonical_ast.get("group_id") or "") or None,
                source_refs=tuple(row.source_refs or ()),
                status="parsed",
            )
            transition_candidate(
                session,
                tenant_id=capture.tenant_id,
                candidate_id=row.id,
                target_status="validating",
                reason_code="candidate_validation_started",
                expected_statuses=("parsed",),
            )
        transition_run(
            session,
            tenant_id=capture.tenant_id,
            run_id=capture.run_id,
            target_status="validating",
            reason_code="parse_stage_completed",
            expected_statuses=("parsing",),
            correlation_id=capture.correlation_id,
        )
        session.commit()
    except Exception:
        try:
            session.rollback()
        except Exception:  # pragma: no cover
            pass
        raise
    finally:
        _close(session)


def _write_repair_children(
    capture: CompilerCapture, *, round_no: int, parents: Sequence[int], children: Sequence[CandidateDraft]
) -> None:
    """TX4：父候选 ``validating → self_repairing`` + 子候选 ``parsed → validating``。"""

    session = _compiler_session(capture.tenant_id)
    try:
        for candidate_no in parents:
            ref = capture.ref_for(int(candidate_no))
            if ref is None or ref.candidate_id is None:
                continue
            transition_candidate(
                session,
                tenant_id=capture.tenant_id,
                candidate_id=ref.candidate_id,
                target_status="self_repairing",
                reason_code="self_repair_requested",
                expected_statuses=("validating",),
            )
        rows: list[CandidateRuleRevision] = []
        for draft in children:
            rows.append(
                CandidateRuleRevision(
                    tenant_id=capture.tenant_id,
                    rule_set_id=capture.rule_set_id,
                    run_id=capture.run_id,
                    candidate_no=int(draft.candidate_no),
                    schema_version=str(draft.canonical_ast.get("schema_version") or "2.0"),
                    canonical_ast=copy.deepcopy(dict(draft.canonical_ast)),
                    source_refs=[dict(ref) for ref in draft.source_refs],
                    fingerprint=hash_canonical_ast(draft.canonical_ast),
                    status="parsed",
                    origin="self_repair",
                    parent_candidate_id=(
                        capture.ref_for(int(draft.parent_candidate_no)).candidate_id
                        if draft.parent_candidate_no is not None
                        and capture.ref_for(int(draft.parent_candidate_no)) is not None
                        else None
                    ),
                )
            )
        session.add_all(rows)
        session.flush()
        for row, draft in zip(rows, children):
            parent_ref = capture.ref_for(int(draft.parent_candidate_no or 0))
            capture.refs[int(row.candidate_no)] = CandidateRef(
                candidate_no=int(row.candidate_no),
                fingerprint=str(row.fingerprint),
                candidate_id=row.id,
                clause_id=draft.clause_id,
                atomic_id=str(row.canonical_ast.get("atomic_id") or "") or None,
                group_id=str(row.canonical_ast.get("group_id") or "") or None,
                source_refs=tuple(row.source_refs or ()),
                status="parsed",
            )
            transition_candidate(
                session,
                tenant_id=capture.tenant_id,
                candidate_id=row.id,
                target_status="validating",
                reason_code="candidate_validation_started",
                expected_statuses=("parsed",),
            )
            if parent_ref is not None:
                capture.refs[parent_ref.candidate_no] = CandidateRef(
                    candidate_no=parent_ref.candidate_no,
                    fingerprint=parent_ref.fingerprint,
                    candidate_id=parent_ref.candidate_id,
                    clause_id=parent_ref.clause_id,
                    atomic_id=parent_ref.atomic_id,
                    group_id=parent_ref.group_id,
                    source_refs=parent_ref.source_refs,
                    status="self_repairing",
                )
        session.commit()
        capture.drafts.extend(children)
    except Exception:
        try:
            session.rollback()
        except Exception:  # pragma: no cover
            pass
        raise
    finally:
        _close(session)


# ============================================================================
# C3-⑧ ③ critic / ④ validator / ⑤ self repair（每轮）
# ============================================================================


def _critic_targets(capture: CompilerCapture, candidate_nos: Sequence[int]) -> list[tuple[Any, Any, str]]:
    targets = []
    for candidate_no in candidate_nos:
        draft = capture.draft_for(int(candidate_no))
        if draft is None:
            continue
        targets.append((int(candidate_no), dict(draft.canonical_ast), ""))
    return targets


def _run_critic_stage(
    capture: CompilerCapture, llm: Any, *, round_no: int, candidate_nos: Sequence[int], attempt: int
) -> None:
    """③ Critic：六维度语义审查（每 20 候选一批；批级 + 每候选各一行 stage record）。"""

    started = time.monotonic()
    targets = _critic_targets(capture, candidate_nos)
    base_input = digest_payload({"stage": "critic", "attempt": attempt, "candidates": list(candidate_nos)})
    if not targets:
        _write_stage(
            capture,
            StageRecord(
                stage="critic",
                attempt=attempt,
                status="skipped",
                input_digest=base_input,
                payload={"candidates": 0},
                model_snapshot=capture.model_snapshot,
                prompt_snapshot=capture.prompt_snapshot,
                duration_ms=int((time.monotonic() - started) * 1000),
            ),
        )
        return

    verdicts: list[dict[str, Any]] = []
    error_code: str | None = None
    calls = 0
    failed_batches = 0
    batches = _batched(targets, CRITIC_BATCH_CANDIDATES)
    for index, batch in enumerate(batches, start=1):
        user = render_critic_user(
            capture.prompts,
            file_name=str(getattr(getattr(capture.clause_map_result, "clause_map", None), "file_name", "") or ""),
            candidates_text=render_candidate_block(batch),
        )
        outcome = _call_model(
            llm, _messages(capture.prompts.critic_system, user), CriticResponse, stage="critic"
        )
        calls += outcome.calls
        if outcome.value is None:
            error_code = error_code or outcome.error_code
            failed_batches += 1
            continue
        response: CriticResponse = outcome.value
        if not response.verdicts:
            error_code = error_code or "llm_output_empty"
            failed_batches += 1
            continue
        for verdict in response.verdicts:
            payload = verdict.model_dump()
            dimensions = {
                dimension: payload["dimensions"].get(dimension, "unclear")
                for dimension in CRITIC_DIMENSIONS
            }
            verdicts.append(
                {
                    "candidate_no": int(payload["candidate_no"]),
                    "verdict": payload["verdict"],
                    "dimensions": dimensions,
                    "rationale": payload.get("rationale"),
                }
            )

    capture.llm_calls += calls
    if error_code:
        capture.critic_llm_failed = True
    known = {int(item[0]) for item in targets}
    missing = sorted(no for no in known if no not in {int(v["candidate_no"]) for v in verdicts})
    agreement, decided = compute_critic_agreement(verdicts)
    status = stage_status(error_code=error_code, degraded=bool(missing) or failed_batches > 0)
    capture.critic = CriticOutput(
        verdicts=tuple(verdicts),
        agreement=agreement,
        decided=decided,
        llm_calls=calls,
        error_code=error_code,
        status=status,
    )

    payload = {
        "attempt": attempt,
        "round": round_no,
        "candidates": len(targets),
        "verdicts": len(verdicts),
        "missing_verdicts": missing[:_MAX_PAYLOAD_ITEMS],
        "batches": len(batches),
        "failed_batches": failed_batches,
        "agreement": agreement,
        "decided": decided,
    }
    _write_stage(
        capture,
        StageRecord(
            stage="critic",
            attempt=attempt,
            status=status,
            reason_code=error_code,
            input_digest=base_input,
            output_digest=digest_payload(
                {"verdicts": [v["verdict"] for v in verdicts], "missing": missing}
            ),
            payload=payload,
            model_snapshot=capture.model_snapshot,
            prompt_snapshot=capture.prompt_snapshot,
            llm_calls=calls,
            duration_ms=int((time.monotonic() - started) * 1000),
        ),
    )
    for candidate_no in known:
        verdict = next(
            (item for item in verdicts if int(item["candidate_no"]) == candidate_no), None
        )
        _write_stage(
            capture,
            StageRecord(
                stage="critic",
                attempt=attempt,
                status="ok" if verdict is not None else "degraded",
                reason_code=None if verdict is not None else (error_code or "critic_verdict_missing"),
                input_digest=digest_payload({"stage": "critic", "candidate_no": candidate_no}),
                output_digest=(
                    digest_payload(verdict.get("dimensions") if verdict else None)
                ),
                payload={
                    "verdict": verdict.get("verdict") if verdict else None,
                    "dimensions": verdict.get("dimensions") if verdict else {},
                    "rationale": (verdict or {}).get("rationale"),
                    "round": round_no,
                },
                model_snapshot=capture.model_snapshot,
                prompt_snapshot=capture.prompt_snapshot,
                duration_ms=0,
                candidate_no=candidate_no,
            ),
        )

    if error_code:
        capture.findings.extend(
            findings_from_llm_failure(
                stage="critic", error_code=error_code, source=capture.candidate_refs(known)
            )
        )
    if missing:
        # 缺失 verdict 是候选级不确定性：该候选默认禁用，但不能伪装成运行级
        # 故障去阻塞同批已经判清的候选。每个缺失项独立落 Finding，发布时可按
        # enabled/disabled 子集精确隔离。
        capture.findings.extend(
            FindingDraft(
                finding_type="uncertainty",
                reason_code="critic_verdict_missing",
                severity="error",
                blocking=True,
                target_kind="candidate",
                target_ref=(
                    capture.ref_for(candidate_no).target_ref
                    if capture.ref_for(candidate_no) is not None
                    else capture.run_ref
                ),
                discriminator=f"critic_verdict_missing:{candidate_no}",
                evidence=(
                    {
                        "kind": "critic_dimension",
                        "ref": {"candidate_no": candidate_no, "stage": "critic"},
                    },
                ),
                impact={"missing": 1, "candidates": len(targets)},
                recommended_action="recompile",
                candidate_no=candidate_no,
                stage="critic",
            )
            for candidate_no in missing
        )
    critic_drafts = findings_from_critic_output(
        {"verdicts": verdicts}, refs=capture.candidate_refs(known)
    )
    if critic_drafts:
        _write_findings(capture, critic_drafts)


def _candidate_issue_counts(report: Any, index: int) -> tuple[int, int]:
    """某一候选的 ``(errors, warnings)``（批次级结论按 ``$.asts[i]`` 归属）。"""

    sub = report.reports[index] if index < len(report.reports) else None
    errors = sub.errors if sub is not None else 0
    warnings = sub.warnings if sub is not None else 0
    for issue in getattr(report, "issues", ()) or ():
        if batch_index_from_path(getattr(issue, "field_path", "")) != index:
            continue
        if str(getattr(issue, "severity", "error")) == "error":
            errors += 1
        else:
            warnings += 1
    return int(errors), int(warnings)


def _candidate_codes(report: Any, index: int) -> set[str]:
    codes: set[str] = set()
    sub = report.reports[index] if index < len(report.reports) else None
    if sub is not None:
        codes |= {
            str(issue.rule_id) for issue in sub.issues if str(issue.severity) == "error"
        }
    for issue in getattr(report, "issues", ()) or ():
        if str(getattr(issue, "severity", "error")) != "error":
            continue
        if batch_index_from_path(getattr(issue, "field_path", "")) == index:
            codes.add(str(getattr(issue, "rule_id", "") or ""))
    codes.discard("")
    return codes


def _candidate_warning_codes(report: Any, index: int) -> set[str]:
    codes: set[str] = set()
    sub = report.reports[index] if index < len(report.reports) else None
    if sub is not None:
        codes |= {
            str(issue.rule_id) for issue in sub.issues if str(issue.severity) == "warning"
        }
    for issue in getattr(report, "issues", ()) or ():
        if str(getattr(issue, "severity", "")) != "warning":
            continue
        if batch_index_from_path(getattr(issue, "field_path", "")) == index:
            codes.add(str(getattr(issue, "rule_id", "") or ""))
    codes.discard("")
    return codes


def _run_validator_stage(
    capture: CompilerCapture, *, round_no: int, candidate_nos: Sequence[int], attempt: int
) -> None:
    """④ Deterministic Validator：**完整批次** + 显式 ``mode="compiler"``（无分页）。"""

    started = time.monotonic()
    asts: list[Any] = []
    for candidate_no in candidate_nos:
        draft = capture.draft_for(int(candidate_no))
        asts.append(dict(draft.canonical_ast) if draft is not None else None)
    base_input = digest_payload(
        {
            "stage": "validator",
            "attempt": attempt,
            "asts": [ast_fingerprint(ast) for ast in asts if isinstance(ast, Mapping)],
        }
    )
    if not asts:
        _write_stage(
            capture,
            StageRecord(
                stage="validator",
                attempt=attempt,
                status="skipped",
                input_digest=base_input,
                payload={"candidates": 0},
                model_snapshot=capture.model_snapshot,
                prompt_snapshot=capture.prompt_snapshot,
                duration_ms=int((time.monotonic() - started) * 1000),
            ),
        )
        return
    # 硬契约：显式 compiler 模式 + 完整批次（绝不按页拆）
    report = validate_batch(asts, mode="compiler")
    # E2.4：同一 validator 阶段内执行声明式字段校验（**不新增 stage**，Q8），
    # 结论以批次级形状并入报告；plan 级"未执行"提示只在 attempt==1 发一条。
    outcome = _run_field_validation(capture, asts, attempt=attempt)
    if outcome is not None and outcome.issues:
        report = merge_validation_report(report, outcome)
    capture.validation_report = report
    refs = capture.candidate_refs(candidate_nos)
    per_candidate = {
        int(candidate_no): _candidate_issue_counts(report, index)
        for index, candidate_no in enumerate(candidate_nos)
    }
    status = "ok" if outcome is None or outcome.status != "degraded" else "degraded"
    payload: dict[str, Any] = {
        "attempt": attempt,
        "round": round_no,
        "candidates": len(asts),
        "errors": int(report.errors),
        "warnings": int(report.warnings),
        "mode": report.mode,
        "error_codes": sorted(
            {issue.rule_id for issue in report.error_issues}
        )[:_MAX_PAYLOAD_ITEMS],
        "warning_codes": sorted(
            {issue.rule_id for issue in report.warning_issues}
        )[:_MAX_PAYLOAD_ITEMS],
    }
    if outcome is not None:
        # Q6①：字段校验结论与人工 Skill 依赖度只落 validator 阶段行 payload，
        # **绝不**写 run.stats（recompute_run_stats 会整字典覆盖）。
        payload["field_validation"] = outcome.as_payload()
        payload["legacy_dependency"] = dict(outcome.counts)
    _write_stage(
        capture,
        StageRecord(
            stage="validator",
            attempt=attempt,
            status=status,
            reason_code=None,
            input_digest=base_input,
            output_digest=digest_payload(report.as_dict()),
            payload=payload,
            model_snapshot=capture.model_snapshot,
            prompt_snapshot=capture.prompt_snapshot,
            duration_ms=int((time.monotonic() - started) * 1000),
        ),
    )
    for index, candidate_no in enumerate(candidate_nos):
        errors, warnings = per_candidate[int(candidate_no)]
        _write_stage(
            capture,
            StageRecord(
                stage="validator",
                attempt=attempt,
                status="ok" if errors == 0 else "degraded",
                reason_code=(
                    None
                    if errors == 0
                    else "validation_failed"
                ),
                input_digest=digest_payload(
                    {"stage": "validator", "candidate_no": candidate_no}
                ),
                output_digest=digest_payload(
                    {"errors": errors, "warnings": warnings, "codes": sorted(_candidate_codes(report, index))}
                ),
                payload={
                    "round": round_no,
                    "errors": errors,
                    "warnings": warnings,
                    "error_codes": sorted(_candidate_codes(report, index))[:_MAX_PAYLOAD_ITEMS],
                    "warning_codes": sorted(_candidate_warning_codes(report, index))[
                        :_MAX_PAYLOAD_ITEMS
                    ],
                },
                model_snapshot=capture.model_snapshot,
                prompt_snapshot=capture.prompt_snapshot,
                duration_ms=0,
                candidate_no=int(candidate_no),
            ),
        )
    drafts = findings_from_validator_report(report, refs=refs)
    if drafts:
        _write_findings(capture, drafts)


def _run_field_validation(
    capture: CompilerCapture,
    asts: Sequence[Any],
    *,
    attempt: int,
) -> FieldValidationOutcome | None:
    """E2.4：在既有 validator 阶段内执行字段校验（**异常只降级**，绝不改 run 终态）。

    - 计划为空 ⇒ ``None``（零额外 payload、零行为变化）；
    - 候选下标**按 AST 位置**书写（与 ``capture.current_nos`` 一一对齐；缺失候选跳位
      但下标不压缩，否则批次级结论会挂到错误的候选上）；
    - ``attempt == 1`` 才携带 plan 级"未执行"提示（每 run 一条）。
    """

    plan = getattr(capture, "validation_plan", None)
    if plan is None:
        return None
    views: list[CandidateView] = []
    for index, ast in enumerate(asts):
        if isinstance(ast, Mapping):
            views.append(CandidateView.from_canonical_ast(ast, index=index))
    try:
        return evaluate_candidates(
            views, plan, include_plan_issues=(attempt == 1)
        )
    except Exception:  # noqa: BLE001 - 引擎异常只降级，绝不打断编译（R8）
        capture.field_validation_degraded = True
        logger.warning("字段校验执行失败（降级为 degraded）", exc_info=True)
        return FieldValidationOutcome(
            status="degraded",
            counts=empty_legacy_dependency(),
            plan_digest=str(getattr(plan, "digest", "") or ""),
            candidates=len(views),
            unsupported=tuple(getattr(plan, "unsupported", ()) or ()),
            unmigrated=tuple(getattr(plan, "unmigrated", ()) or ()),
            check_ids=tuple(getattr(plan, "check_ids", ()) or ()),
        )


def _write_findings(capture: CompilerCapture, drafts: Sequence[FindingDraft]) -> int:
    """独立小事务写 Finding（``upsert_finding`` 幂等：同指纹 touch / reopen）。绝不抛。"""

    if not drafts:
        return 0
    session = None
    written = 0
    try:
        session = _compiler_session(capture.tenant_id)
        for draft in drafts:
            candidate_id = None
            if draft.candidate_no is not None:
                ref = capture.ref_for(int(draft.candidate_no))
                candidate_id = ref.candidate_id if ref is not None else None
            upsert_finding(
                session,
                tenant_id=capture.tenant_id,
                incoming=_finding_input(capture, draft, candidate_id=candidate_id),
            )
            written += 1
        session.commit()
    except Exception:
        logger.warning(
            "Finding 写入失败（已回滚）: run=%s count=%d", capture.run_id, len(drafts), exc_info=True
        )
        if session is not None:
            try:
                session.rollback()
            except Exception:  # pragma: no cover
                pass
        return 0
    finally:
        _close(session)
    return written


def _finding_input(capture: CompilerCapture, draft: FindingDraft, *, candidate_id: Any) -> Any:
    from ..schemas.rule_lifecycle import FindingUpsertInput

    return FindingUpsertInput(
        rule_set_id=capture.rule_set_id,
        run_id=capture.run_id,
        finding_type=draft.finding_type,
        reason_code=draft.reason_code,
        target_kind=draft.target_kind,
        target_ref=draft.target_ref,
        severity=draft.severity,
        blocking=bool(draft.blocking),
        candidate_id=candidate_id,
        discriminator=draft.discriminator,
        proposals=[dict(item) for item in draft.proposals],
        recommended_action=draft.recommended_action,
        impact=dict(draft.impact),
        evidence=[dict(item) for item in draft.evidence],
        cluster_key=draft.cluster_key,
        confidence_gap=draft.confidence_gap,
    )


def _covered_keys(capture: CompilerCapture) -> tuple[str, ...]:
    clause_map = getattr(capture.clause_map_result, "clause_map", None)
    if clause_map is None or clause_map.coverage is None:
        return ()
    return tuple(str(key) for key in (clause_map.coverage.covered_keys or ()))


def _confidence_for(
    capture: CompilerCapture, candidate_no: int, *, attempt: int, index: int
) -> ConfidenceBreakdown:
    """某候选的四分量校准置信度（critic 判定缺失 ⇒ partial + 硬上限）。"""

    draft = capture.draft_for(int(candidate_no))
    verdict = capture.critic.verdict_for(int(candidate_no))
    if verdict is None:
        agreement: float | None = None
    else:
        dimensions = dict(verdict.get("dimensions") or {})
        agreement, _decided = compute_critic_agreement(dimensions.values())
    errors = warnings = 0
    if capture.validation_report is not None and index >= 0:
        errors, warnings = _candidate_issue_counts(capture.validation_report, index)
    covered_keys = _covered_keys(capture)
    return calibrate_confidence(
        critic_agreement=agreement,
        validator_pass=compute_validator_pass(errors=errors, warnings=warnings),
        source_coverage=compute_source_coverage_component(
            source_refs=draft.source_refs if draft is not None else (),
            covered_keys=covered_keys,
        ),
        stability=compute_stability(attempts=attempt),
    )


def _run_repair_stage(
    capture: CompilerCapture,
    llm: Any,
    *,
    round_no: int,
    failed_nos: Sequence[int],
    issues: Sequence[Any],
    verdicts: Sequence[Any],
) -> RepairOutcome:
    """⑤ Self Repair：带错误码修复（每 10 候选一批）。返回子候选草案（未落库）。"""

    started = time.monotonic()
    attempt = round_no + 1
    targets: list[tuple[Any, Any, str]] = []
    by_no: dict[int, CandidateDraft] = {}
    for candidate_no in failed_nos:
        draft = capture.draft_for(int(candidate_no))
        if draft is None:
            continue
        by_no[int(candidate_no)] = draft
        clause = _clause_for(capture, draft.clause_id)
        targets.append(
            (int(candidate_no), dict(draft.canonical_ast), str(getattr(clause, "text", "") or ""))
        )
    issues_text = build_repair_issues(issues=issues, verdicts=verdicts)
    base_input = digest_payload(
        {
            "stage": "self_repair",
            "attempt": attempt,
            "candidates": [no for no, _, _ in targets],
            "issues": [str(getattr(issue, "rule_id", "")) for issue in issues],
        }
    )
    children: list[CandidateDraft] = []
    changed_paths: list[str] = []
    error_code: str | None = None
    calls = 0
    produced: set[int] = set()
    batches = _batched(targets, REPAIR_BATCH_CANDIDATES)
    for index, batch in enumerate(batches, start=1):
        user = render_repair_user(
            capture.prompts,
            attempt=attempt,
            max_rounds=capture.max_rounds,
            targets_text=render_candidate_block(batch),
            issues_text=issues_text,
        )
        outcome = _call_model(
            llm,
            _messages(capture.prompts.repair_system, user),
            RepairResponse,
            stage="self_repair",
        )
        calls += outcome.calls
        if outcome.value is None:
            error_code = error_code or outcome.error_code
            continue
        response: RepairResponse = outcome.value
        if not response.repairs:
            error_code = error_code or "llm_output_empty"
            continue
        for repair in response.repairs:
            candidate_no = int(repair.candidate_no)
            parent = by_no.get(candidate_no)
            if parent is None:
                continue
            clause = _clause_for(capture, parent.clause_id)
            draft = _draft_from_spec(
                repair.rule,
                candidate_no=0,  # 占位：TX4 前统一分配
                clause=clause,
                clause_id=parent.clause_id,
                repair_round=attempt,
                origin="self_repair",
                parent_candidate_no=candidate_no,
            )
            if draft is None:
                error_code = error_code or "llm_output_invalid"
                continue
            produced.add(candidate_no)
            children.append(
                CandidateDraft(
                    candidate_no=draft.candidate_no,
                    canonical_ast=draft.canonical_ast,
                    source_refs=draft.source_refs,
                    origin="self_repair",
                    parent_candidate_no=candidate_no,
                    clause_id=draft.clause_id,
                    notes=draft.notes,
                )
            )
            changed_paths.extend(str(path) for path in repair.changed_paths)

    missing = [int(no) for no in failed_nos if int(no) not in produced]
    # candidate_no 在 TX4 前统一按"已有候选之后"确定性分配
    offset = max(capture.refs) if capture.refs else 0
    assigned: list[CandidateDraft] = []
    for child in children:
        offset += 1
        assigned.append(
            CandidateDraft(
                candidate_no=offset,
                canonical_ast=child.canonical_ast,
                source_refs=child.source_refs,
                origin=child.origin,
                parent_candidate_no=child.parent_candidate_no,
                clause_id=child.clause_id,
                notes=child.notes,
            )
        )
    capture.llm_calls += calls
    status = stage_status(error_code=error_code, degraded=bool(missing))
    outcome_payload = {
        "attempt": attempt,
        "round": round_no,
        "failed_candidates": [int(no) for no in failed_nos],
        "repaired_candidates": sorted(produced),
        "missing_candidates": missing,
        "changed_paths": changed_paths[: _MAX_PAYLOAD_ITEMS],
    }
    reason_code = error_code or ("repair_output_missing" if missing else None)
    if missing and error_code is None:
        # 修复漏项是候选局部失败：逐候选留账并让 disposition 禁用它，不能把一个
        # LLM 漏项升级成整批 run 阻塞，从而拖死已经可执行的其它候选。
        for candidate_no in missing:
            ref = capture.ref_for(int(candidate_no))
            capture.findings.append(
                FindingDraft(
                    finding_type="missing_value",
                    reason_code="repair_output_missing",
                    severity="error",
                    blocking=True,
                    target_kind="candidate",
                    target_ref=ref.target_ref if ref is not None else f"candidate.{candidate_no}",
                    discriminator=f"repair_output_missing:{attempt}:{candidate_no}",
                    evidence=(
                        {
                            "kind": "repair_attempt",
                            "ref": {
                                "candidate_no": int(candidate_no),
                                "attempt": attempt,
                                "stage": "self_repair",
                            },
                        },
                    ),
                    impact={"missing": 1, "attempt": attempt},
                    recommended_action="recompile",
                    stage="self_repair",
                    candidate_no=int(candidate_no),
                )
            )
    _write_stage(
        capture,
        StageRecord(
            stage="self_repair",
            attempt=attempt,
            status=status,
            reason_code=reason_code,
            input_digest=base_input,
            output_digest=digest_payload(
                {"children": [child.parent_candidate_no for child in assigned]}
            ),
            payload=outcome_payload,
            model_snapshot=capture.model_snapshot,
            prompt_snapshot=capture.prompt_snapshot,
            llm_calls=calls,
            duration_ms=int((time.monotonic() - started) * 1000),
        ),
    )
    for candidate_no in failed_nos:
        _write_stage(
            capture,
            StageRecord(
                stage="self_repair",
                attempt=attempt,
                status="ok" if int(candidate_no) in produced else status,
                reason_code=reason_code,
                input_digest=digest_payload(
                    {"stage": "self_repair", "candidate_no": candidate_no, "attempt": attempt}
                ),
                payload={
                    "round": round_no,
                    "changed_paths": changed_paths[: _MAX_PAYLOAD_ITEMS],
                    "repaired": int(candidate_no) in produced,
                },
                model_snapshot=capture.model_snapshot,
                prompt_snapshot=capture.prompt_snapshot,
                candidate_no=int(candidate_no),
            ),
        )
    return RepairOutcome(
        attempt=attempt,
        candidates=tuple(assigned),
        changed_paths=tuple(changed_paths),
        reason_code=reason_code,
        error_code=error_code,
        llm_calls=calls,
        status=status,
        escalated_candidate_nos=tuple(missing),
    )


def _clause_for(capture: CompilerCapture, clause_id: str | None) -> Any:
    by_id = {
        str(getattr(clause, "clause_id", "")): clause
        for clause in _clauses_of(capture.clause_map_result)
    }
    return by_id.get(str(clause_id or ""))


# ============================================================================
# C3-⑨ run_compilation：六阶段主循环
# ============================================================================


def _issues_for_candidates(capture: CompilerCapture, candidate_nos: Sequence[int]) -> list[dict[str, Any]]:
    """校验结论 → 逐候选的修复输入（``rule_id/field_path/message`` 逐字复制）。"""

    report = capture.validation_report
    out: list[dict[str, Any]] = []
    if report is None:
        return out
    wanted = {int(no) for no in candidate_nos}
    for index, issue in enumerate(getattr(report, "reports", ()) or ()):
        candidate_no = capture.current_nos[index] if index < len(capture.current_nos) else None
        if candidate_no is None or int(candidate_no) not in wanted:
            continue
        for item in issue.issues:
            out.append(
                {
                    "candidate_no": int(candidate_no),
                    "rule_id": str(item.rule_id),
                    "field_path": str(item.field_path),
                    "message": str(item.message),
                }
            )
    for issue in getattr(report, "issues", ()) or ():
        index = batch_index_from_path(getattr(issue, "field_path", ""))
        candidate_no = capture.current_nos[index] if index is not None and index < len(capture.current_nos) else None
        if candidate_no is None or int(candidate_no) not in wanted:
            continue
        out.append(
            {
                "candidate_no": int(candidate_no),
                "rule_id": str(getattr(issue, "rule_id", "")),
                "field_path": str(getattr(issue, "field_path", "")),
                "message": str(getattr(issue, "message", "")),
            }
        )
    return out


def run_compilation(capture: CompilerCapture, *, llm: Any = None) -> CompilerOutcome:
    """执行阶段流水线（TX2/TX4 落库；Finding 在 validator 阶段即时落库，其余在 finalize）。"""

    client = _resolve_llm(llm)
    if not capture.model_snapshot:
        capture.model_snapshot = build_model_snapshot(client, LLM_CALL_PARAMS)
    _run_parser_stage(capture, client)
    _run_splitter_stage(capture, client)
    capture.findings.extend(
        findings_from_coverage_gate(capture.clause_map_result, run_failed=capture.run_failed)
    )
    # 即使零候选也要走 TX2：run 必须沿 parsing → validating 前进（原因码按观察状态取）
    _write_candidates(capture)
    capture.current_nos = [draft.candidate_no for draft in capture.drafts]
    coverage_ok = gate_allows_candidates(
        capture.clause_map_result, run_failed=capture.run_failed
    )

    attempt = 0
    errors_before: int | None = None
    codes_before: set[str] | None = None
    seen_signatures: set[str] = set()
    stop = REPAIR_ACCEPT
    while True:
        _run_critic_stage(
            capture,
            client,
            round_no=attempt,
            candidate_nos=list(capture.current_nos),
            attempt=attempt + 1,
        )
        _run_validator_stage(
            capture,
            round_no=attempt,
            candidate_nos=list(capture.current_nos),
            attempt=attempt + 1,
        )
        report = capture.validation_report
        errors_after = failing_error_count(report)
        failing = _decide_round(capture, coverage_ok=coverage_ok)
        signature = batch_signature(
            asts=[
                dict(capture.draft_for(no).canonical_ast)
                for no in failing
                if capture.draft_for(no) is not None
            ],
            candidate_nos=failing,
        )
        codes_after = {
            code
            for index, candidate_no in enumerate(capture.current_nos)
            if int(candidate_no) in set(failing)
            for code in _candidate_codes(report, index)
        }
        if not failing:
            stop = REPAIR_ACCEPT
            break
        decision = decision_after_repair(
            errors_before=errors_before,
            codes_before=codes_before,
            errors_after=errors_after,
            codes_after=codes_after,
            attempt=attempt,
            max_rounds=capture.max_rounds,
            seen_signatures=seen_signatures,
            signature=signature,
        )
        if decision == REPAIR_ACCEPT:
            # 校验零错误但 critic 判 fail/unclear：不得自动通过（交人工）
            stop = f"stop:{HUMAN_DECISION_REASON}"
            _escalate_failures(capture, failing, stop=stop)
            break
        if decision == REPAIR_RETRY:
            repair = _run_repair_stage(
                capture,
                client,
                round_no=attempt,
                failed_nos=failing,
                issues=_issues_for_candidates(capture, failing),
                verdicts=[
                    capture.critic.verdict_for(no)
                    for no in failing
                    if capture.critic.verdict_for(no) is not None
                ],
            )
            if repair.error_code is not None or not repair.candidates:
                reason = REPAIR_LLM_FAILED if repair.error_code else REPAIR_FAILED
                stop = f"stop:{reason}"
                capture.repair_rounds = attempt + 1
                capture.findings.extend(
                    findings_from_repair_outcome(
                        RepairOutcome(
                            attempt=repair.attempt,
                            changed_paths=repair.changed_paths,
                            reason_code=reason,
                            error_code=repair.error_code,
                            escalated_candidate_nos=tuple(failing),
                        ),
                        refs=capture.candidate_refs(failing),
                    )
                )
                _escalate_failures(capture, failing, stop=stop)
                break
            seen_signatures.add(signature)
            _write_repair_children(
                capture,
                round_no=attempt,
                parents=failing,
                children=repair.candidates,
            )
            capture.repair_rounds = attempt + 1
            capture.current_nos = [child.candidate_no for child in repair.candidates]
            attempt += 1
            errors_before = errors_after
            codes_before = codes_after
            continue
        stop = decision  # stop:<reason>
        capture.repair_rounds = attempt
        reason = stop_reason(decision) or REPAIR_FAILED
        capture.findings.extend(
            findings_from_repair_outcome(
                RepairOutcome(
                    attempt=attempt,
                    reason_code=reason,
                    escalated_candidate_nos=tuple(failing),
                ),
                refs=capture.candidate_refs(failing),
            )
        )
        _escalate_failures(capture, failing, stop=stop)
        break

    capture.stop_decision = stop
    # ⑥ semantic_dedup：**成对**裁决，只跑一次，作用于自修复收敛后的**叶子候选**
    # （E2.3 的三阶段循环已结束 ⇒ 判的不是会被修掉的候选）
    _run_semantic_dedup_stage(capture, client)
    # ⑦ ontology_resolution（E2.6，Q9）：批级 + 逐 ref 的本体结论，在语义去重之后、
    # finding 之前；零 refs 也写 skipped 行（阶段可观测不缺环）
    _run_ontology_resolution_stage(capture, client)
    return CompilerOutcome(state="resolving", run_id=capture.run_id, artifact_id=capture.artifact_id)


# ============================================================================
# C3-⑨b ⑥ semantic_dedup：成对裁决 + Finding + proposal/impact（**绝不物理合并**）
# ============================================================================


def _dedup_inputs(
    capture: CompilerCapture, candidate_nos: Sequence[int]
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, str]]:
    """叶子候选 → ``(asts, targets, fingerprints)``（索引 ref 用 ``c{candidate_no}``）。

    只取**叶子候选**（``current_nos``）：自修复中间轮次的父候选不参与，否则会对
    "马上会被子候选替代"的中间态做裁决。
    """

    asts: dict[str, dict[str, Any]] = {}
    targets: dict[str, dict[str, Any]] = {}
    fingerprints: dict[str, str] = {}
    for candidate_no in candidate_nos:
        draft = capture.draft_for(int(candidate_no))
        ref = capture.ref_for(int(candidate_no))
        if draft is None or ref is None:  # pragma: no cover - 落库后 refs 必然齐备
            continue
        key = f"c{int(candidate_no)}"
        asts[key] = copy.deepcopy(dict(draft.canonical_ast))
        fingerprints[key] = str(ref.fingerprint)
        targets[key] = {
            "fingerprint": str(ref.fingerprint),
            "candidate_no": int(candidate_no),
            "candidate_id": ref.candidate_id,
            "status": ref.status,
        }
    return asts, targets, fingerprints


def _dedup_candidate_hits(
    outcomes: Sequence[Any], targets: Mapping[str, Mapping[str, Any]]
) -> dict[int, list[Mapping[str, Any]]]:
    """命中**非 distinct** 判决的候选 → 其 pair 明细（漏项也命中：它是 blocking 的）。"""

    hits: dict[int, list[Mapping[str, Any]]] = {}
    for outcome in outcomes:
        if outcome.finding_type is None:
            continue
        for ref in (outcome.left, outcome.right):
            target = targets.get(ref)
            if target is None:
                continue
            hits.setdefault(int(target["candidate_no"]), []).append(
                {
                    "pair_id": outcome.pair_id,
                    "verdict": outcome.verdict,
                    "reason_code": outcome.reason_code,
                    "severity": outcome.severity,
                    "blocking": bool(outcome.blocking),
                    "decided_by": outcome.decided_by,
                    "target_ref": outcome.target_ref,
                }
            )
    return hits


def _run_semantic_dedup_stage(capture: CompilerCapture, llm: Any) -> None:
    """⑥ semantic_dedup：结构索引 → 确定性判定 → LLM 精排 → Finding + proposal/impact。

    只做判定与留痕：**不合并、不改候选、不写状态**（Q10）；只为**实际裁决过**的对产
    Finding（``upsert_finding`` 幂等 ⇒ "没写"在结构上不可能关闭旧 Finding，Q8）。
    """

    started = time.monotonic()
    leaf_nos = [int(no) for no in capture.current_nos if capture.draft_for(int(no)) is not None]
    asts, targets, fingerprints = _dedup_inputs(capture, leaf_nos)
    input_digest = digest_payload(
        {"stage": SEMANTIC_DEDUP_STAGE, "candidates": leaf_nos}
    )
    if not targets:
        _write_stage(
            capture,
            StageRecord(
                stage=SEMANTIC_DEDUP_STAGE,
                attempt=1,
                status="skipped",
                reason_code="dedup_no_candidates",
                input_digest=input_digest,
                output_digest=digest_payload({"candidates": 0}),
                payload={
                    "reason": "no_leaf_candidates",
                    "pairs_total": 0,
                    "incomplete": False,
                    "incomplete_reasons": [],
                },
                model_snapshot=capture.model_snapshot,
                prompt_snapshot=capture.prompt_snapshot,
                duration_ms=int((time.monotonic() - started) * 1000),
            ),
        )
        return

    index = build_index(
        asts,
        max_pairs=capture.dedup_max_candidate_pairs,
        max_bucket_rules=MAX_BUCKET_RULES,
    )
    outcomes: list[Any] = []
    pending: list[Any] = []
    for pair in index.pairs:
        decided = deterministic_outcome(
            pair, asts[pair.left], asts[pair.right], fingerprints=fingerprints
        )
        if decided is not None:
            outcomes.append(decided)
        else:
            pending.append(pair)

    reasons: list[str] = list(index.incomplete_reasons)
    diagnostics: list[str] = []
    # 分页同时受"单批对数"与"渲染预算"约束：页面里出现的每一对都真的送进了提示词。
    # 页预算 = 单对上限 × 单批对数（计划 §5），否则每页只装 1–2 对，调用次数被放大数倍。
    page_budget = page_char_budget(capture.pairs_per_call)
    pages = plan_pages(
        pending,
        capture.pairs_per_call,
        max_chars=page_budget,
        render=lambda pair: render_pair(
            pair, asts=asts, fingerprints=fingerprints, max_chars=MAX_PAIR_CHARS
        ),
    )
    # 页数安全阀：超出部分的候选对**显式降级**为 undecided + incomplete（绝不静默丢弃）
    overflow_pages = pages[MAX_DEDUP_PAGES:]
    if overflow_pages:
        pages = pages[:MAX_DEDUP_PAGES]
        reasons.append("dedup_page_budget_exhausted")
        for leftover in overflow_pages:
            outcomes.extend(
                undecided_outcomes(
                    list(leftover),
                    "dedup_page_budget_exhausted",
                    asts=asts,
                    fingerprints=fingerprints,
                )
            )
    page_summaries: list[dict[str, Any]] = []
    llm_calls = 0
    for page_no, page in enumerate(pages, start=1):
        pairs_text = render_pairs(list(page), asts=asts, fingerprints=fingerprints)
        call = _call_model(
            llm,
            _messages(
                capture.prompts.dedup_system,
                render_dedup_user(capture.prompts, pairs_text=pairs_text, pair_count=len(page)),
            ),
            DedupResponse,
            stage=SEMANTIC_DEDUP_STAGE,
        )
        llm_calls += call.calls
        capture.llm_calls += call.calls
        summary: dict[str, Any] = {
            "page": page_no,
            "pairs": len(page),
            "llm_calls": call.calls,
            "error_code": call.error_code,
        }
        if call.error_code is not None:
            # LLM 失败：该页每一对都是 undecided（**绝不是 distinct**）+ incomplete
            reason = (
                REASON_LLM_FAILED
                if call.error_code == "llm_unavailable"
                else REASON_JSON_INVALID
            )
            reasons.append(reason)
            summary["reason_code"] = reason
            outcomes.extend(
                undecided_outcomes(
                    list(page), reason, asts=asts, fingerprints=fingerprints
                )
            )
        else:
            page_outcomes, page_reasons = normalize_adjudication(
                call.value.model_dump(),
                list(page),
                asts=asts,
                fingerprints=fingerprints,
            )
            for reason in page_reasons:
                (reasons if is_incomplete_reason(reason) else diagnostics).append(reason)
            summary["undecided"] = sum(
                1 for item in page_outcomes if not item.determined
            )
            outcomes.extend(page_outcomes)
        # 注意：**不在这里 break**。``_MAX_PAYLOAD_ITEMS`` 只管载荷列表长度；
        # 用它中断裁决循环会让后面的候选对既没送进提示词、也不计入 incomplete
        # （正是审查抓到的"整页候选对被静默丢弃"）。
        page_summaries.append(summary)

    unique_reasons = list(dict.fromkeys(reasons))
    incomplete = bool(unique_reasons)
    drafts = finding_drafts_from_outcomes(outcomes, targets=targets, run_ref=capture.run_ref)
    if incomplete:
        drafts = drafts + incomplete_findings(unique_reasons, run_ref=capture.run_ref)
    capture.findings.extend(drafts)

    verdict_counts: dict[str, int] = {}
    for outcome in outcomes:
        verdict_counts[outcome.verdict] = verdict_counts.get(outcome.verdict, 0) + 1
    distinct_pairs = [outcome.pair_id for outcome in outcomes if outcome.verdict == "distinct"]
    llm_decided = sum(1 for outcome in outcomes if outcome.decided_by == "llm")
    deterministic_decided = sum(
        1 for outcome in outcomes if outcome.decided_by == "deterministic"
    )
    batch_payload = {
        **index.to_payload(),
        "incomplete": incomplete,
        "incomplete_reasons": unique_reasons,
        "adjudication_warnings": list(dict.fromkeys(diagnostics)),
        "pairs_adjudicated": len(outcomes),
        "pairs_unadjudicated": max(0, index.pairs_total - len(outcomes)),
        "deterministic_decided": deterministic_decided,
        "llm_decided": llm_decided,
        "llm_pages": len(pages),
        "llm_calls": llm_calls,
        "verdict_counts": verdict_counts,
        "distinct_pairs": distinct_pairs[:PAYLOAD_PAIRS_PER_CANDIDATE],
        "distinct_pairs_truncated": len(distinct_pairs) > PAYLOAD_PAIRS_PER_CANDIDATE,
        "findings": len(drafts),
        # pages 只是**载荷明细**：截断必须显式标注（裁决本身已完成，见 pairs_adjudicated）
        "pages": page_summaries[:_MAX_PAYLOAD_ITEMS],
        "pages_total": len(page_summaries),
        "pages_truncated": len(page_summaries) > _MAX_PAYLOAD_ITEMS,
        "page_char_budget": page_budget,
        "max_dedup_pages": MAX_DEDUP_PAGES,
        "max_candidate_pairs": capture.dedup_max_candidate_pairs,
        "pairs_per_call": capture.pairs_per_call,
    }
    _write_stage(
        capture,
        StageRecord(
            stage=SEMANTIC_DEDUP_STAGE,
            attempt=1,
            status=stage_status(error_code=None, degraded=incomplete),
            reason_code=(unique_reasons[0] if unique_reasons else None),
            input_digest=input_digest,
            output_digest=digest_payload(
                {
                    "pairs": len(outcomes),
                    "verdict_counts": verdict_counts,
                    "incomplete_reasons": unique_reasons,
                }
            ),
            payload=batch_payload,
            model_snapshot=capture.model_snapshot,
            prompt_snapshot=capture.prompt_snapshot,
            llm_calls=llm_calls,
            duration_ms=int((time.monotonic() - started) * 1000),
        ),
    )

    hits = _dedup_candidate_hits(outcomes, targets)
    for candidate_no in leaf_nos:
        rows = hits.get(int(candidate_no))
        if not rows:
            continue
        bounded = rows[:PAYLOAD_PAIRS_PER_CANDIDATE]
        candidate_reasons = list(
            dict.fromkeys(
                str(row["reason_code"])
                for row in rows
                if row["reason_code"] is not None
            )
        )
        _write_stage(
            capture,
            StageRecord(
                stage=SEMANTIC_DEDUP_STAGE,
                attempt=1,
                status=stage_status(
                    error_code=None,
                    degraded=any(row["verdict"] == VERDICT_UNDECIDED for row in rows),
                ),
                reason_code=(candidate_reasons[0] if candidate_reasons else None),
                input_digest=digest_payload(
                    {"stage": SEMANTIC_DEDUP_STAGE, "candidate": int(candidate_no)}
                ),
                output_digest=digest_payload(
                    {"pairs": len(rows), "bounded": len(bounded)}
                ),
                payload={
                    "pairs": bounded,
                    "pair_count": len(rows),
                    "truncated": len(rows) > len(bounded),
                    "incomplete": incomplete,
                    "verdicts": sorted({str(row["verdict"]) for row in rows}),
                },
                model_snapshot=capture.model_snapshot,
                prompt_snapshot=capture.prompt_snapshot,
                candidate_no=int(candidate_no),
                duration_ms=int((time.monotonic() - started) * 1000),
            ),
        )


# ============================================================================
# C3-⑨c ⑦ ontology_resolution：批级 + 逐 ref 的本体结论（E2.6）
# ============================================================================


def _leaf_refs(capture: CompilerCapture) -> list[tuple[str, str]]:
    """叶子候选 AST 里的 ``(object_type, field)`` 对（保序去重）。"""

    out: list[tuple[str, str]] = []
    for candidate_no in capture.current_nos:
        draft = capture.draft_for(int(candidate_no))
        if draft is None:
            continue
        for pair in onto.ast_object_refs(draft.canonical_ast):
            if pair not in out:
                out.append(pair)
    return out


def _ontology_observations(capture: CompilerCapture) -> list[Any]:
    """叶子候选 → 逐 ref 观察项（同一 ref 每次 run 只算一次观察）。

    - ``doc_type`` ref：``(object_type, '')``；``field`` ref：``(object_type, field)``；
    - ``check_intent`` ref：AST ``intents[]``（E2.1 契约内字段，LLM 产出）；**绝不逐条
      ``pending_review``**：能自动匹配就沉淀别名，匹配不上就 provisional/交裁决；
    - 邻域 = 该 run 里同一 object_type 下共现的字段集合（E2.5 ``ontology_gap`` 由
      调用方经 ``extra_neighborhood`` 并入，见 ``_run_ontology_resolution_stage``）；
    - 上下文 = 候选来源标识；谱系 = ``compiler_ast``（数据驱动，无业务字面量）。
    """

    pairs = _leaf_refs(capture)
    fields_by_owner: dict[str, set[str]] = {}
    for object_type, field_name in pairs:
        if field_name:
            fields_by_owner.setdefault(object_type, set()).add(field_name)
    contexts: dict[str, list[str]] = {}
    statements: dict[str, list[str]] = {}
    intent_statements: dict[str, list[str]] = {}
    intent_sources: dict[str, list[str]] = {}
    for candidate_no in capture.current_nos:
        draft = capture.draft_for(int(candidate_no))
        if draft is None:
            continue
        statement = str((draft.canonical_ast or {}).get("statement") or "")
        for intent in (draft.canonical_ast or {}).get("intents") or ():
            name = str(intent or "").strip()
            if not name:
                continue
            intent_statements.setdefault(name, [])
            if statement and statement not in intent_statements[name]:
                intent_statements[name].append(statement)
        sources = [
            str(ref.get("source") or "")
            for ref in (draft.source_refs or ())
            if isinstance(ref, Mapping)
        ]
        for object_type, _field in onto.ast_object_refs(draft.canonical_ast):
            contexts.setdefault(object_type, [])
            for source in sources:
                if source and source not in contexts[object_type]:
                    contexts[object_type].append(source)
            statements.setdefault(object_type, [])
            if statement and statement not in statements[object_type]:
                statements[object_type].append(statement)
        for intent in (draft.canonical_ast or {}).get("intents") or ():
            name = str(intent or "").strip()
            if not name:
                continue
            intent_sources.setdefault(name, [])
            for source in sources:
                if source and source not in intent_sources[name]:
                    intent_sources[name].append(source)

    observations: list[Any] = []
    seen: set[tuple[str, str, str]] = set()
    source_kind = "compiler_ast"
    for object_type, field_name in pairs:
        for kind, owner, name in (
            ("doc_type", "", object_type),
            ("field", object_type, field_name),
        ):
            if not name:
                continue
            key = (kind, onto.fold_name(owner), onto.fold_name(name))
            if key in seen:
                continue
            seen.add(key)
            observations.append(
                onto.ObservedRef(
                    kind=kind,
                    observed_name=name,
                    owner_name=owner,
                    description=" ".join(statements.get(object_type, ()))[:400],
                    context=tuple(contexts.get(object_type, ())),
                    neighborhood=tuple(sorted(fields_by_owner.get(object_type, ()))),
                    pedigree=(source_kind,),
                    source_kind=source_kind,
                    source_ref=capture.run_ref,
                    ref_id=f"r{len(observations) + 1}",
                )
            )
    for intent in sorted(intent_statements):
        key = ("check_intent", "", onto.fold_name(intent))
        if key in seen:
            continue
        seen.add(key)
        observations.append(
            onto.ObservedRef(
                kind="check_intent",
                observed_name=intent,
                description=" ".join(intent_statements[intent])[:400],
                context=tuple(intent_sources.get(intent, ())),
                pedigree=(source_kind,),
                source_kind=source_kind,
                source_ref=capture.run_ref,
                ref_id=f"r{len(observations) + 1}",
            )
        )
    return observations


def _run_ontology_resolution_stage(capture: CompilerCapture, llm: Any) -> None:
    """⑦ ontology_resolution：**绝不抛**；零 refs 也写 ``skipped`` 行。

    ``live`` 写注册行与别名（唯一写入器）；``shadow`` 只写候选行与阶段载荷
    （``payload.shadow_findings``），**零知识资产写入**（§1.3 硬约束）；
    歧义带**单次** LLM 调用，失败/漏答一律 blocking。
    """

    started = time.monotonic()
    observations = _ontology_observations(capture)
    input_digest = digest_payload(
        {"stage": ONTOLOGY_STAGE, "refs": len(observations)}
    )
    if not observations:
        _write_stage(
            capture,
            StageRecord(
                stage=ONTOLOGY_STAGE,
                attempt=1,
                status="skipped",
                reason_code="ontology_no_refs",
                input_digest=input_digest,
                output_digest=digest_payload({"refs": 0}),
                payload={
                    "mode": capture.mode,
                    "refs_total": 0,
                    "auto_matched": 0,
                    "provisional": 0,
                    "escalated": 0,
                    "tombstoned": 0,
                    "llm_calls": 0,
                    "incomplete": False,
                    "incomplete_reasons": [],
                    "usage_risk_refs": 0,
                    "shadow": capture.mode != "live",
                    "no_registry_writes": capture.mode != "live",
                    "shadow_findings": [],
                    "refs": [],
                    "refs_truncated": False,
                },
                model_snapshot=capture.model_snapshot,
                prompt_snapshot=capture.prompt_snapshot,
                duration_ms=int((time.monotonic() - started) * 1000),
            ),
        )
        return

    mode = "live" if capture.mode == "live" else "shadow"
    outcome = None
    session = None
    try:
        session = _compiler_session(capture.tenant_id)
        # E2.5 ``ontology_gap`` 的**只读**消费：共现字段作邻域输入（绝不改其 Finding）
        try:
            gap_pairs = onto.ontology_gap_neighborhood(
                session, tenant_id=capture.tenant_id, run_id=capture.run_id
            )
        except Exception:  # pragma: no cover - 读不到就按无缺口继续
            logger.debug("读取 ontology_gap 邻域失败（按无邻域继续）", exc_info=True)
            gap_pairs = ()
        outcome = onto.resolve_observations(
            session,
            tenant_id=capture.tenant_id,
            rule_set_id=capture.rule_set_id,
            run_id=capture.run_id,
            observations=observations,
            mode=mode,
            llm=llm,
            prompts=capture.prompts,
            knobs=capture.settings,
            call_params=LLM_CALL_PARAMS,
            extra_neighborhood=gap_pairs,
        )
        session.commit()
    except Exception:
        logger.warning(
            "本体解析阶段失败（降级为 failed 阶段行）: run=%s", capture.run_id, exc_info=True
        )
        if session is not None:
            try:
                session.rollback()
            except Exception:  # pragma: no cover
                pass
    finally:
        _close(session)

    if outcome is None:
        _write_stage(
            capture,
            StageRecord(
                stage=ONTOLOGY_STAGE,
                attempt=1,
                status="failed",
                reason_code="ontology_resolution_failed",
                input_digest=input_digest,
                payload={"refs_total": len(observations), "mode": mode},
                model_snapshot=capture.model_snapshot,
                prompt_snapshot=capture.prompt_snapshot,
                duration_ms=int((time.monotonic() - started) * 1000),
            ),
        )
        return

    capture.llm_calls += int(outcome.llm_calls or 0)
    if mode == "live" and outcome.findings:
        capture.findings.extend(
            FindingDraft(**dict(item)) for item in outcome.findings
        )
    payload = outcome.to_payload()
    _write_stage(
        capture,
        StageRecord(
            stage=ONTOLOGY_STAGE,
            attempt=1,
            status=stage_status(error_code=None, degraded=outcome.incomplete),
            reason_code=(
                outcome.incomplete_reasons[0] if outcome.incomplete_reasons else None
            ),
            input_digest=input_digest,
            output_digest=digest_payload(
                {
                    "refs": outcome.refs_total,
                    "auto_matched": outcome.auto_matched,
                    "provisional": outcome.provisional,
                    "escalated": outcome.escalated,
                    "tombstoned": outcome.tombstoned,
                }
            ),
            payload=payload,
            model_snapshot=capture.model_snapshot,
            prompt_snapshot=capture.prompt_snapshot,
            llm_calls=int(outcome.llm_calls or 0),
            duration_ms=int((time.monotonic() - started) * 1000),
        ),
    )


def _candidate_escalation_reason(capture: CompilerCapture, candidate_no: int, *, stop: str) -> str:
    """候选升级的**合法**状态机原因码（坑 #1：细分码只进 stage record 与 Finding）。"""

    ref = capture.ref_for(int(candidate_no))
    observed = str((ref.status if ref is not None else "") or "validating")
    reason = stop_reason(stop)
    if observed == "self_repairing":
        return CANDIDATE_ESCALATION_REASONS.get(reason or "", REPAIR_FAILED)
    if reason == REPAIR_BUDGET_EXHAUSTED:
        return "repair_budget_exhausted"
    if reason in (
        REPAIR_NO_PROGRESS,
        REPAIR_LOOP_DETECTED,
        REPAIR_LLM_FAILED,
        REPAIR_FAILED,
    ):
        return "repair_failed"
    return HUMAN_DECISION_REASON


def _decide_round(capture: CompilerCapture, *, coverage_ok: bool) -> list[int]:
    """判定本轮每个候选：通过的立即定终局；失败的返回给调用方决定是否修复。

    - 通过 = 校验零错误 + critic 有判定且非 fail/unclear + 覆盖门放行 + critic 未整体不可用；
    - 置信度低于 KNOB 阈值 ⇒ ``escalated(low_confidence)`` + 阻塞 Finding（Q2）；
    - 失败候选**不在这里**定终局（可能进入下一轮自修复），由 :func:`_escalate_failures` 收尾。
    """

    llm_failed = bool(capture.critic_llm_failed)
    failing: list[int] = []
    for index, candidate_no in enumerate(capture.current_nos):
        candidate_no = int(candidate_no)
        ref = capture.ref_for(candidate_no)
        if ref is None:  # pragma: no cover - refs 在 TX2/TX4 建齐
            continue
        breakdown = _confidence_for(
            capture, candidate_no, attempt=capture.repair_rounds + 1, index=index
        )
        capture.confidence[candidate_no] = breakdown
        verdict = capture.critic.verdict_for(candidate_no)
        verdict_text = str((verdict or {}).get("verdict") or "")
        errors = 0
        if capture.validation_report is not None:
            errors, _warnings = _candidate_issue_counts(capture.validation_report, index)
        if errors > 0 or verdict is None or verdict_text in ("fail", "unclear"):
            failing.append(candidate_no)
            continue
        if capture.run_failed or not coverage_ok or llm_failed:
            capture.escalated.append(candidate_no)
            capture.escalations[candidate_no] = HUMAN_DECISION_REASON
            continue
        if breakdown.value < capture.min_confidence:
            capture.escalated.append(candidate_no)
            capture.escalations[candidate_no] = LOW_CONFIDENCE_REASON
            capture.findings.extend(
                findings_from_confidence(
                    refs=capture.candidate_refs([candidate_no]),
                    breakdowns={candidate_no: breakdown},
                    threshold=capture.min_confidence,
                )
            )
            continue
        capture.accepted.append(candidate_no)
    return failing


def _escalate_failures(capture: CompilerCapture, failing: Iterable[int], *, stop: str) -> None:
    """停止修复：给本轮失败候选定终局 ``escalated``（原因码合法）。"""

    for candidate_no in failing:
        candidate_no = int(candidate_no)
        if candidate_no in capture.escalations:
            continue
        capture.escalated.append(candidate_no)
        capture.escalations[candidate_no] = _candidate_escalation_reason(
            capture, candidate_no, stop=stop
        )


# ============================================================================
# C3-⑩ TX3 / 入口（绝不抛）
# ============================================================================


def _write_confidence(capture: CompilerCapture, session: Any) -> None:
    """confidence 写进 ``canonical_ast["metadata"]``（UNHASHED ⇒ 不影响 fingerprint）。"""

    for candidate_no, breakdown in capture.confidence.items():
        ref = capture.ref_for(int(candidate_no))
        if ref is None or ref.candidate_id is None:
            continue
        row = session.execute(
            select(CandidateRuleRevision).where(
                CandidateRuleRevision.id == ref.candidate_id,
                CandidateRuleRevision.tenant_id == capture.tenant_id,
            )
        ).scalars().one_or_none()
        if row is None:  # pragma: no cover - 行被并发删除
            continue
        ast = copy.deepcopy(dict(row.canonical_ast or {}))
        metadata = ast.get("metadata")
        metadata = dict(metadata) if isinstance(metadata, Mapping) else {}
        metadata["confidence"] = breakdown.as_payload()
        compiler_block = metadata.get("compiler")
        compiler_block = dict(compiler_block) if isinstance(compiler_block, Mapping) else {}
        compiler_block.update(
            {
                "task": COMPILER_TASK_ID,
                "pipeline_version": capture.pipeline_version,
                "repair_round": int(capture.repair_rounds),
            }
        )
        metadata["compiler"] = compiler_block
        ast["metadata"] = metadata
        # 哈希不变性：metadata 是 UNHASHED 字段，写前写后必须相等（不变量测试锁定）
        if hash_canonical_ast(ast) != str(row.fingerprint):
            logger.error(
                "confidence 写回改变了 AST 指纹（已拒绝写入）: run=%s candidate=%s",
                capture.run_id,
                candidate_no,
            )
            continue
        row.canonical_ast = ast
    session.flush()


# ============================================================================
# C3-⑨c 执行计划（E3.1 / C4，Q8：run 侧的**第一次**纯编译）
# ============================================================================
#
# 集成方式（Q8 裁决的落地）：**不新增 stage、不新增开关、不新增门禁**——
#   - 编译发生在既有的 ``finding`` 阶段内（终局判定之后、Finding 落库之前）；
#   - ``non_executable`` ⇒ 计划里的阻塞 Finding 追加进 ``capture.findings``，走既有
#     ``upsert_finding`` 与既有发布门（② 未决 blocking Finding）；
#   - ``downgraded_semantic`` ⇒ 非阻塞 Finding 同样入库（可观测，不拦发布）；
#   - 该阶段 payload 记 ``plan_census``，发布侧（C5）按**同一形状**再算一次并对账。
#
# 只编译 ``current_nos ∩ accepted``（= 发布侧 ``_leaf_members`` 的同一集合）：被升级
# （escalated）的叶子候选不会成为版本成员，把它们算进 census 会让两侧**必然**不等。

#: ``finding`` 阶段 payload 里的计划 census 键（C5 的镜像实现按同一形状对账）。
PLAN_CENSUS_PAYLOAD_KEY = "plan_census"

#: 计划 census 的身份键前缀（与 ``rule_publish_service._leaf_members`` 的 ``rule_key``
#: **同一公式**：``v2.{atomic_id}`` / ``v2.candidate.{candidate_id}``）。
#: 用规则身份键而不是裸 ``atomic_id``：无 ``atomic_id`` 的候选也必须有一致可对账的键，
#: 且该键在发布行（``rule_execution_plans.rule_key``）上原样可读。
PLAN_RULE_KEY_PREFIX = "v2."


def plan_rule_key(ast: Any, candidate_id: Any) -> str:
    """候选 AST + 候选 id → 计划身份键（与发布侧逐字一致；对账测试钉住）。"""

    atomic_id = ""
    if isinstance(ast, Mapping):
        raw = ast.get("atomic_id")
        atomic_id = str(raw).strip() if isinstance(raw, str) else ""
    if atomic_id:
        return f"{PLAN_RULE_KEY_PREFIX}{atomic_id}"
    return f"{PLAN_RULE_KEY_PREFIX}candidate.{candidate_id}"


def plan_census_payload(entries: Sequence[tuple[str, ExecutionPlan]]) -> dict[str, Any]:
    """``[(身份键, 计划)]`` → 可对账的 census 载荷（run 侧与 publish 侧**同一形状**）。

    - 内容部分直接取纯函数 :func:`plan_census`（身份/时间无关 ⇒ 同批 AST 两次编译必然相等）；
    - ``plans`` 按身份键排序（键序不影响相等性，但让落库载荷可 diff）；
    - ``plan_set_hash`` 是 :func:`plan_set_hash` 的值（版本 stats 的同一口径）。
    """

    ordered = sorted(entries, key=lambda item: str(item[0]))
    plans = [plan for _key, plan in ordered]
    census: dict[str, Any] = dict(plan_census(plans))
    census["plans"] = {
        str(key): {
            "plan_hash": plan.plan_hash,
            "status": plan.status,
            "planner": plan.planner,
            "node_count": plan.node_count,
        }
        for key, plan in ordered
    }
    census["plan_set_hash"] = plan_set_hash(plans)
    return census


def _plan_finding_draft(
    item: PlanFinding, *, candidate_no: int, target_ref: str
) -> FindingDraft:
    """计划 Finding → 既有 Finding 通道的草稿（blocking 由编译器裁决，这里不改写）。"""

    return FindingDraft(
        finding_type=item.finding_type,
        reason_code=item.reason_code,
        severity=item.severity,
        blocking=bool(item.blocking),
        target_kind="candidate",
        target_ref=target_ref or item.target_ref or item.reason_code,
        discriminator=item.reason_code,
        evidence=({"kind": "execution_plan", "ref": item.as_dict()},),
        impact={
            "stage": "finding",
            "plan_reason_code": item.reason_code,
            "plan_blocking": bool(item.blocking),
        },
        recommended_action=item.recommended_action,
        cluster_key=item.cluster_key,
        candidate_no=int(candidate_no),
        stage="finding",
    )


def _leaf_plan_asts(
    capture: CompilerCapture, session: Any, candidate_ids: Sequence[Any]
) -> dict[Any, Mapping[str, Any]]:
    """叶子候选的最新 AST（读 DB，读不到再退回内存草案；**只读**）。"""

    asts: dict[Any, Mapping[str, Any]] = {}
    if candidate_ids:
        rows = session.execute(
            select(CandidateRuleRevision.id, CandidateRuleRevision.canonical_ast).where(
                CandidateRuleRevision.tenant_id == capture.tenant_id,
                CandidateRuleRevision.id.in_(list(candidate_ids)),
            )
        ).all()
        for candidate_id, ast in rows:
            if isinstance(ast, Mapping):
                asts[candidate_id] = ast
    return asts


def _write_leaf_plans(capture: CompilerCapture, session: Any) -> dict[str, Any]:
    """叶子候选 AST → 执行计划；把计划 Finding 追加进 ``capture.findings``。

    返回该 run 的 ``plan_census`` 载荷（写进 ``finding`` 阶段 payload）。**绝不新增写入
    目标**：Finding 仍由 ``_finalize`` 的既有循环 ``upsert_finding``；这里只读候选 AST
    并做纯编译。``compile_execution_plan`` 对任何输入都不抛（敌意 AST 落 ``non_executable``）。
    """

    accepted = {int(no) for no in capture.accepted}
    leaf_nos = sorted({int(no) for no in capture.current_nos} & accepted)
    if not leaf_nos:
        return plan_census_payload(())
    refs = {
        no: ref
        for no in leaf_nos
        if (ref := capture.ref_for(no)) is not None and ref.candidate_id is not None
    }
    asts = _leaf_plan_asts(capture, session, [ref.candidate_id for ref in refs.values()])
    entries: list[tuple[str, ExecutionPlan]] = []
    for candidate_no in sorted(refs):
        ref = refs[candidate_no]
        ast = asts.get(ref.candidate_id)
        if not isinstance(ast, Mapping):
            draft = capture.draft_for(candidate_no)
            ast = draft.canonical_ast if draft is not None else {}
        plan = compile_execution_plan(ast)
        entries.append((plan_rule_key(ast, ref.candidate_id), plan))
        for item in plan.findings:
            if plan.status == "non_executable" and item.blocking:
                capture.findings.append(
                    _plan_finding_draft(
                        item, candidate_no=candidate_no, target_ref=ref.target_ref
                    )
                )
            elif plan.status == "downgraded_semantic" and not item.blocking:
                capture.findings.append(
                    _plan_finding_draft(
                        item, candidate_no=candidate_no, target_ref=ref.target_ref
                    )
                )
    return plan_census_payload(entries)


def _finalize(capture: CompilerCapture) -> CompilerOutcome:
    session = _compiler_session(capture.tenant_id)
    try:
        _write_confidence(capture, session)
        for candidate_no in [*capture.accepted, *capture.escalated]:
            ref = capture.ref_for(int(candidate_no))
            if ref is None or ref.candidate_id is None:
                continue
            observed = (
                session.execute(
                    select(CandidateRuleRevision.status).where(
                        CandidateRuleRevision.id == ref.candidate_id,
                        CandidateRuleRevision.tenant_id == capture.tenant_id,
                    )
                ).scalar_one_or_none()
            )
            if observed is None:  # pragma: no cover
                continue
            if int(candidate_no) in set(capture.accepted):
                if observed in ("accepted", "escalated", "rejected"):
                    continue
                transition_candidate(
                    session,
                    tenant_id=capture.tenant_id,
                    candidate_id=ref.candidate_id,
                    target_status="accepted",
                    reason_code="candidate_validated",
                    expected_statuses=(observed,),
                )
                continue
            reason = capture.escalations.get(int(candidate_no), HUMAN_DECISION_REASON)
            if observed == "validating" and reason in ("repair_failed", "repair_budget_exhausted"):
                if reason == "repair_failed":
                    transition_candidate(
                        session,
                        tenant_id=capture.tenant_id,
                        candidate_id=ref.candidate_id,
                        target_status="self_repairing",
                        reason_code="self_repair_requested",
                        expected_statuses=("validating",),
                    )
                    observed = "self_repairing"
            if observed not in ("validating", "self_repairing"):
                continue
            transition_candidate(
                session,
                tenant_id=capture.tenant_id,
                candidate_id=ref.candidate_id,
                target_status="escalated",
                reason_code=reason,
                expected_statuses=(observed,),
            )
        # 自修复失败但没有子候选可升级时的父候选（停在 self_repairing）留在原状态（R1）

        # E3.1/C4：叶子候选 AST → 执行计划（纯编译）。计划里的阻塞 Finding 在这里追加进
        # ``capture.findings``，因此下面既有的 ``upsert_finding`` 循环会把它落库、既有
        # 发布门会据此拦住发布——**没有新增写入路径，也没有新增门禁**。
        plan_census_block = _write_leaf_plans(capture, session)
        pending = [draft for draft in capture.findings]
        for draft in pending:
            candidate_id = None
            if draft.candidate_no is not None:
                ref = capture.ref_for(int(draft.candidate_no))
                candidate_id = ref.candidate_id if ref is not None else None
            upsert_finding(
                session,
                tenant_id=capture.tenant_id,
                incoming=_finding_input(capture, draft, candidate_id=candidate_id),
            )
        capture.findings = []

        if capture.repair_rounds == 0:
            # 六阶段可观测：首轮即通过（无需修复）也留一条 skipped 阶段行
            _write_stage(
                capture,
                StageRecord(
                    stage="self_repair",
                    attempt=1,
                    status="skipped",
                    reason_code="repair_not_needed",
                    input_digest=digest_payload({"stage": "self_repair", "rounds": 0}),
                    payload={"round": 0, "reason": "first_round_passed"},
                    model_snapshot=capture.model_snapshot,
                    prompt_snapshot=capture.prompt_snapshot,
                ),
            )
        stops = (
            [capture.stop_decision]
            if capture.stop_decision and capture.stop_decision != REPAIR_ACCEPT
            else []
        )
        _write_stage(
            capture,
            StageRecord(
                stage="finding",
                attempt=capture.repair_rounds + 1,
                status="ok",
                reason_code=None,
                input_digest=digest_payload(
                    {"stage": "finding", "candidates": list(capture.current_nos)}
                ),
                output_digest=digest_payload(
                    {
                        "accepted": capture.accepted,
                        "escalated": capture.escalated,
                        "stops": stops,
                        "plan_set_hash": plan_census_block.get("plan_set_hash"),
                    }
                ),
                payload={
                    "accepted": len(capture.accepted),
                    "escalated": len(capture.escalated),
                    "repair_rounds": int(capture.repair_rounds),
                    "stop_reasons": stops,
                    PLAN_CENSUS_PAYLOAD_KEY: plan_census_block,
                    "confidence_min": (
                        min(item.value for item in capture.confidence.values())
                        if capture.confidence
                        else None
                    ),
                    "confidence_mean": (
                        sum(item.value for item in capture.confidence.values())
                        / len(capture.confidence)
                        if capture.confidence
                        else None
                    ),
                },
                model_snapshot=capture.model_snapshot,
                prompt_snapshot=capture.prompt_snapshot,
            ),
        )
        transition_run(
            session,
            tenant_id=capture.tenant_id,
            run_id=capture.run_id,
            target_status="resolving",
            reason_code="validation_stage_completed",
            expected_statuses=("validating",),
            correlation_id=capture.correlation_id,
        )
        stats = recompute_run_stats(
            session, capture.run_id, tenant_id=capture.tenant_id, persist=True
        ).counts
        run = session.execute(
            select(RuleCompilationRun).where(
                RuleCompilationRun.id == capture.run_id,
                RuleCompilationRun.tenant_id == capture.tenant_id,
            )
        ).scalars().one()
        model_snapshot = dict(capture.model_snapshot or {})
        model_snapshot["llm_calls"] = int(capture.llm_calls)
        run.model_snapshot = model_snapshot
        run.prompt_snapshot = copy.deepcopy(dict(capture.prompt_snapshot or {}))
        session.flush()
        session.commit()
        confidence_values = [item.value for item in capture.confidence.values()]
        return CompilerOutcome(
            state="resolving",
            run_id=capture.run_id,
            artifact_id=capture.artifact_id,
            candidates=int(stats.get("candidate_total", 0)),
            findings=int(stats.get("finding_total", 0)),
            blocking_open=int(stats.get("finding_blocking_open", 0)),
            confidence_min=min(confidence_values) if confidence_values else None,
            confidence_mean=(
                sum(confidence_values) / len(confidence_values) if confidence_values else None
            ),
            repair_rounds=int(capture.repair_rounds),
            stages=len(capture.stages),
            accepted=len(capture.accepted),
            escalated=len(capture.escalated),
        )
    except Exception:
        try:
            session.rollback()
        except Exception:  # pragma: no cover
            pass
        raise
    finally:
        _close(session)


def finalize_compilation(capture: CompilerCapture | None) -> CompilerOutcome:
    """TX3 + 指标。**绝不抛**：失败即按观察状态把 run 标 ``failed``。"""

    if capture is None:
        return CompilerOutcome(state="off")
    if capture.duplicate:
        return CompilerOutcome(
            state="duplicate",
            run_id=capture.run_id,
            artifact_id=capture.artifact_id,
            stages=len(capture.stages),
        )
    try:
        return _finalize(capture)
    except Exception as exc:
        logger.warning("编译终局写入失败（已回滚）: run=%s", capture.run_id, exc_info=True)
        _mark_run_failed(capture, error=exc)
        return CompilerOutcome(
            state="failed",
            run_id=capture.run_id,
            artifact_id=capture.artifact_id,
            error=f"{type(exc).__name__}: {exc}"[:2000],
        )


def abort_compilation(capture: CompilerCapture | None, *, error: Any = None) -> CompilerOutcome:
    """调用方异常 → run 标 ``failed``（原因码按**观察到的**状态取）。**绝不抛**。"""

    if capture is None:
        return CompilerOutcome(state="off")
    if capture.duplicate:
        return CompilerOutcome(
            state="duplicate", run_id=capture.run_id, artifact_id=capture.artifact_id
        )
    if error is None:
        message = ""
    elif isinstance(error, BaseException):
        message = f"{type(error).__name__}: {error}"
    else:
        message = str(error)
    _mark_run_failed(capture, error=error)
    return CompilerOutcome(
        state="failed",
        run_id=capture.run_id,
        artifact_id=capture.artifact_id,
        error=message[:2000] or None,
    )


def _mark_run_failed(capture: CompilerCapture, *, error: Any) -> bool:
    """新会话把 run 标 ``failed``（按观察状态映射原因码）+ stats 重算。绝不抛。"""

    message = f"{type(error).__name__}: {error}" if isinstance(error, BaseException) else str(error)
    session = None
    try:
        session = _compiler_session(capture.tenant_id)
        row = session.execute(
            select(RuleCompilationRun).where(
                RuleCompilationRun.id == capture.run_id,
                RuleCompilationRun.tenant_id == capture.tenant_id,
            )
        ).scalars().first()
        if row is None:
            return False
        status = str(row.status)
        if status in RUN_TERMINAL_STATUSES:
            return True  # 已是终态：不重复转换（原因码会与事实不符）
        reason = _FAILURE_REASONS.get(status)
        if reason is not None:
            transition_run(
                session,
                tenant_id=capture.tenant_id,
                run_id=capture.run_id,
                target_status="failed",
                reason_code=reason,
                expected_statuses=(status,),
                error=message[:2000] or None,
                correlation_id=capture.correlation_id,
            )
        else:  # pragma: no cover - E2.3 的 run 不会停在 ready_to_publish（R2）
            logger.warning("run 停在 %s，无法标 failed（仅记录）", status)
        recompute_run_stats(session, capture.run_id, tenant_id=capture.tenant_id, persist=True)
        session.commit()
        return True
    except Exception:
        logger.warning("标记 run 失败态时再次出错（已忽略）: run=%s", capture.run_id, exc_info=True)
        if session is not None:
            try:
                session.rollback()
            except Exception:  # pragma: no cover
                pass
        return False
    finally:
        _close(session)


# ============================================================================
# C3-⑪ TX1：begin_compilation（off ⇒ None；绝不抛）
# ============================================================================


def _resolve_prompts(session: Any, tenant_id: uuid.UUID, prompts: Any) -> CompilerPrompts:
    if isinstance(prompts, CompilerPrompts):
        return prompts
    if isinstance(prompts, Mapping):
        return CompilerPrompts.resolve(prompts)
    overrides: dict[str, str] = {}
    for key in COMPILER_PROMPT_KEYS:
        overrides[key] = settings_service.get_prompt(session, tenant_id, key)
    return CompilerPrompts.resolve(overrides)


def _read_settings(session: Any, tenant_id: uuid.UUID) -> dict[str, Any]:
    """读两个 KNOB（**唯一**直读设置的地方；失败一律回落默认值）。"""

    values: dict[str, Any] = {}
    for key, default in (
        (MIN_CONFIDENCE_KNOB, DEFAULT_MIN_CONFIDENCE),
        (REPAIR_MAX_ROUNDS_KNOB, DEFAULT_REPAIR_MAX_ROUNDS),
        (DEDUP_MAX_CANDIDATE_PAIRS_KNOB, DEFAULT_DEDUP_MAX_CANDIDATE_PAIRS),
        (DEDUP_PAIRS_PER_CALL_KNOB, DEFAULT_DEDUP_PAIRS_PER_CALL),
        (ONTOLOGY_AUTO_MATCH_THRESHOLD_KNOB, DEFAULT_ONTOLOGY_AUTO_MATCH_THRESHOLD),
        (ONTOLOGY_RECALL_FLOOR_KNOB, DEFAULT_ONTOLOGY_RECALL_FLOOR),
        (ONTOLOGY_RECALL_TOP_K_KNOB, DEFAULT_ONTOLOGY_RECALL_TOP_K),
        (
            ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS_KNOB,
            DEFAULT_ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS,
        ),
    ):
        try:
            values[key] = settings_service.get_setting(session, tenant_id, key, default)
        except Exception:  # pragma: no cover - 设置读取失败一律回落默认值
            values[key] = default
    return values


def begin_compilation(
    db: Any,
    request: CompileRequest | None,
    *,
    llm: Any = None,
    prompts: Any = None,
) -> CompilerCapture | None:
    """TX1：artifact get-or-create + 建 run + ``pending → parsing``。

    - ``request`` 为空 / 模式 ``off`` → ``None``（**不开会话、零读文件、零 LLM、零写入**）；
    - 命中同幂等键且未终结 → ``duplicate``（零新增零 LLM）；已终结 → 子 run（``parent_run_id``
      指最近一次尝试、``idempotency_key=NULL``）；``force=True`` → 一律建子 run（Q4）；
    - **绝不抛**：任何异常都 rollback + warning + 返回 ``None``。

    参数 ``db`` 刻意不使用（写入必须在独立会话 / 独立事务里，与调用方彻底隔离）；
    保留该参数以对齐计划签名。
    """

    if request is None:
        return None
    resolution = resolve_compiler_mode(request.flags_snapshot)
    if resolution.mode == "off":
        return None

    session = None
    try:
        client = _resolve_llm(llm)
        session = _compiler_session(request.tenant_id)
        settings = _read_settings(session, request.tenant_id)
        resolved_prompts = _resolve_prompts(session, request.tenant_id, prompts)
        model_snapshot = build_model_snapshot(client, LLM_CALL_PARAMS)
        prompt_snapshot = resolved_prompts.snapshot()
        skills = [
            skill_identity(item) for item in (request.skill_snapshot or ())
        ]
        validation_plan = build_validation_plan(request.validation_specs)
        config_hash = build_compiler_config_hash(
            pipeline_version=request.pipeline_version,
            model_snapshot=model_snapshot,
            prompt_snapshot=prompt_snapshot,
            settings=settings,
            skill_snapshot=skills,
            validation_plan_digest=(
                validation_plan.digest if validation_plan is not None else None
            ),
        )
        idempotency_key = compute_compiler_idempotency_key(
            tenant_id=request.tenant_id,
            rule_set_id=request.rule_set_id,
            content_hash=request.content_hash,
            compiler_config_hash=config_hash,
        )
        artifact = _get_or_create_artifact(session, request)
        existing = _find_run_by_key(session, request.tenant_id, idempotency_key)
        if existing is not None and existing.status not in RUN_TERMINAL_STATUSES and not request.force:
            duplicate = (existing.id, artifact.id, artifact.content_hash)
            session.rollback()
            return CompilerCapture(
                tenant_id=request.tenant_id,
                rule_set_id=request.rule_set_id,
                artifact_id=duplicate[1],
                run_id=duplicate[0],
                artifact_content_hash=duplicate[2],
                correlation_id=request.correlation_id,
                pipeline_version=request.pipeline_version,
                task_id=request.task_id,
                mode=resolution.mode,
                prompts=resolved_prompts,
                settings=settings,
                model_snapshot=model_snapshot,
                prompt_snapshot=prompt_snapshot,
                idempotency_key=idempotency_key,
                duplicate=True,
                run_failed=request.run_failed,
                validation_plan=validation_plan,
            )
        retry_of = (
            _latest_attempt(
                session,
                tenant_id=request.tenant_id,
                artifact_id=artifact.id,
                holder=existing,
            )
            if existing is not None
            else None
        )
        run = RuleCompilationRun(
            tenant_id=request.tenant_id,
            rule_set_id=request.rule_set_id,
            source_artifact_id=artifact.id,
            parent_run_id=retry_of.id if retry_of is not None else None,
            status="pending",
            model_snapshot=copy.deepcopy(model_snapshot),
            prompt_snapshot=copy.deepcopy(prompt_snapshot),
            feature_flags_snapshot=_flat_flags(request.flags_snapshot),
            skill_snapshot=copy.deepcopy(skills),
            pipeline_version=str(request.pipeline_version or COMPILER_PIPELINE_VERSION),
            stats={},
            correlation_id=request.correlation_id,
            idempotency_key=None if retry_of is not None else idempotency_key,
        )
        session.add(run)
        session.flush()
        transition_run(
            session,
            tenant_id=request.tenant_id,
            run_id=run.id,
            target_status="parsing",
            reason_code="run_started",
            expected_statuses=("pending",),
            correlation_id=request.correlation_id,
        )
        # artifact 的 compiler 标记需要 run/幂等键信息，这里补一次（artifact 非不可变表）
        artifact.source_metadata = _artifact_metadata(
            request=request,
            mode=resolution.mode,
            pipeline_version=request.pipeline_version,
            idempotency_key=idempotency_key,
        )
        session.flush()
        session.commit()
        capture = CompilerCapture(
            tenant_id=request.tenant_id,
            rule_set_id=request.rule_set_id,
            artifact_id=artifact.id,
            run_id=run.id,
            artifact_content_hash=artifact.content_hash,
            correlation_id=request.correlation_id,
            pipeline_version=request.pipeline_version,
            task_id=request.task_id,
            mode=resolution.mode,
            prompts=resolved_prompts,
            settings=settings,
            model_snapshot=model_snapshot,
            prompt_snapshot=prompt_snapshot,
            idempotency_key=idempotency_key,
            run_failed=request.run_failed,
            clause_map_result=request.clause_map(),
            validation_plan=validation_plan,
        )
        return capture
    except Exception:
        logger.warning(
            "编译初始化失败（不抛）: rule_set=%s", getattr(request, "rule_set_id", None), exc_info=True
        )
        if session is not None:
            try:
                session.rollback()
            except Exception:  # pragma: no cover
                pass
        return None
    finally:
        _close(session)


def compile_document(
    db: Any,
    request: CompileRequest | None,
    *,
    llm: Any = None,
    prompts: Any = None,
) -> CompilerOutcome:
    """一次完整编译（``begin`` → ``run`` → ``finalize``）。**绝不抛**。"""

    capture = begin_compilation(db, request, llm=llm, prompts=prompts)
    if capture is None:
        return CompilerOutcome(state="off")
    if capture.duplicate:
        return CompilerOutcome(
            state="duplicate",
            run_id=capture.run_id,
            artifact_id=capture.artifact_id,
        )
    try:
        run_compilation(capture, llm=llm)
    except Exception as exc:  # noqa: BLE001 - 任何阶段异常都必须降级为 failed
        logger.warning("编译阶段异常（转 failed）: run=%s", capture.run_id, exc_info=True)
        return abort_compilation(capture, error=exc)
    return finalize_compilation(capture)


# ============================================================================
# C3-⑫ 读侧
# ============================================================================


def load_run_stages(
    db: Any, *, tenant_id: uuid.UUID, run_id: uuid.UUID
) -> tuple[RuleCompilationStage, ...]:
    """一次 run 的全部阶段行（按 ``created_at, attempt, stage`` 稳定排序）。"""

    rows = (
        db.execute(
            select(RuleCompilationStage)
            .where(
                RuleCompilationStage.tenant_id == tenant_id,
                RuleCompilationStage.run_id == run_id,
            )
            .order_by(
                RuleCompilationStage.created_at,
                RuleCompilationStage.attempt,
                RuleCompilationStage.stage,
                RuleCompilationStage.candidate_id,
            )
        )
        .scalars()
        .all()
    )
    return tuple(rows)


def load_run_outcome(
    db: Any, *, tenant_id: uuid.UUID, run_id: uuid.UUID
) -> CompilerOutcome:
    """读侧：run 终态 + 统计 + 置信度（``stats`` 是计数唯一真源）。"""

    run = (
        db.execute(
            select(RuleCompilationRun).where(
                RuleCompilationRun.id == run_id,
                RuleCompilationRun.tenant_id == tenant_id,
            )
        )
        .scalars()
        .one_or_none()
    )
    if run is None:
        return CompilerOutcome(state="failed", error="run_not_found")
    stats = dict(run.stats or {})
    values = [
        float(value)
        for (value,) in db.execute(
            select(
                CandidateRuleRevision.canonical_ast["metadata"]["confidence"]["value"].astext
            ).where(
                CandidateRuleRevision.tenant_id == tenant_id,
                CandidateRuleRevision.run_id == run_id,
            )
        ).all()
        if value not in (None, "")
    ]
    stage_count = int(
        db.execute(
            select(func.count()).where(
                RuleCompilationStage.tenant_id == tenant_id,
                RuleCompilationStage.run_id == run_id,
            )
        ).scalar_one()
    )
    state = "resolving" if run.status == "resolving" else (
        "failed" if run.status in RUN_TERMINAL_STATUSES else run.status
    )
    return CompilerOutcome(
        state=state,
        run_id=run.id,
        artifact_id=run.source_artifact_id,
        candidates=int(stats.get("candidate_total", 0)),
        findings=int(stats.get("finding_total", 0)),
        blocking_open=int(stats.get("finding_blocking_open", 0)),
        confidence_min=min(values) if values else None,
        confidence_mean=(sum(values) / len(values)) if values else None,
        repair_rounds=int(stats.get("repair_rounds", 0)),
        stages=stage_count,
        accepted=int(stats.get("candidate_accepted", 0)),
        escalated=int(stats.get("candidate_escalated", 0)),
        error=run.error,
    )


__all__ = [
    "COMPILER_MODE_KEY",
    "COMPILER_STAGES",
    "SEMANTIC_DEDUP_STAGE",
    "COMPILER_EXTRACTOR_VERSION",
    "LLM_CALL_PARAMS",
    "PLAN_CENSUS_PAYLOAD_KEY",
    "PLAN_RULE_KEY_PREFIX",
    "CompileRequest",
    "validation_specs_from_plan",
    "CompilerOutcome",
    "CompilerCapture",
    "begin_compilation",
    "run_compilation",
    "finalize_compilation",
    "abort_compilation",
    "compile_document",
    "load_run_stages",
    "load_run_outcome",
    "plan_census_payload",
    "plan_rule_key",
]
