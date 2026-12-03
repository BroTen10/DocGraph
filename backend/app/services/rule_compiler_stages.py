# -*- coding: utf-8 -*-
"""Task E2.3 / C2：编译阶段契约与**纯函数内核**（零 DB、零 LLM、零时钟、零网络）。

本模块是"Parser → Atomic Splitter → Critic → Deterministic Validator → Self Repair → Finding"
六阶段的**唯一契约来源**：阶段/状态词表、critic 六维度、confidence 四分量与权重、
三张 Finding 映射表、响应模型（**全部 ``extra="forbid"``**）、以及全部判定逻辑。

**纯度约束**：模块级只 import stdlib / pydantic / :mod:`app.rule_ir`（E2.1 纯库）。
不 import ``app.models`` / ``app.database`` / 任何服务，因此
``python tests/test_rule_compiler_orchestration.py`` 可零 DB 运行。
唯一的"重复实现"是 :func:`ast_fingerprint`（与
``services.rule_lifecycle_hash.hash_canonical_ast`` 同口径）：为了守住本模块的纯度，
它按 ``rule_ir`` 的白名单常量就地计算，并由等价性测试逐字节锁定两者一致。

三条硬契约（计划 §1，全模块遵守）：

1. ``validate_ast`` / ``validate_batch`` 一律显式 ``mode="compiler"``（本模块只做映射，
   校验调用在 ``rule_compiler``）；
2. compiler 的 ``source_refs[]`` 只写 ``source|block|text_sha256|artifact_id|run_id|chunk_index``
   —— 响应模型里**根本没有** ``source_key`` 字段，LLM 一旦输出它就被 ``extra="forbid"``
   判为 ``llm_output_invalid``，结构上不可能落库；
3. 本模块（与 E2.3 整体）**永不**触碰发布：不 import、不调用
   ``evaluate_publish_gate`` / ``mark_ready_to_publish`` / ``create_draft_version``。

**置信度公式（Q2 裁决，全部常量 + ``formula_version``，R5）**：

- ``v = clamp01(1 - 0.4·errors - 0.1·warnings)``
- ``a = passed / (passed + failed)``（``unclear`` 既不算通过也不算失败；无判定 ⇒ 缺失）
- ``c = 命中 covered_keys 的 source_refs 比例``
- ``s = 1 / attempts``（轮数倒数，Q2b：**不是**跨运行 AST 一致性）
- 权重 ``{a: 0.30, v: 0.30, c: 0.25, s: 0.15}``；缺失分量**权重重归一**，绝不补 0.5/1.0；
- ``a`` 缺失 ⇒ ``basis="partial"`` 且硬上限 ``conf ≤ 0.60``（"critic 死了"绝不能变成自动通过）。
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..rule_ir.canonicalize import canonical_json
from ..rule_ir.schema import (
    AST_SCHEMA_VERSION,
    GROUP_KIND_TO_LOGIC,
    HASHED_AST_FIELDS,
    ORDER_INSENSITIVE_AST_FIELDS,
)

# ============================================================================
# C2-① 常量：阶段契约（单一真源）
# ============================================================================

#: 本任务标识（进 ``candidate.canonical_ast.provenance.task`` 与 stage payload）。
COMPILER_TASK_ID = "E2.3"

#: 阶段词表（顺序 = 执行顺序；E2.6 会继续追加，DB 层不设 CHECK）。
#: E2.5 追加 ``semantic_dedup``：**成对**裁决，只跑一次，必须在自修复收敛之后
#: （否则判的是会被修掉的候选），且发布门要能机械查询它（见 ``rule_lifecycle_service``）。
COMPILER_STAGES: tuple[str, ...] = (
    "parser",
    "atomic_splitter",
    "critic",
    "validator",
    "self_repair",
    "semantic_dedup",
    "ontology_resolution",
    "finding",
)

#: ① parser 阶段名（E2.7 / Q11-③：``RUN_STATS_KEYS`` 的 ``source_blocks`` /
#: ``source_blocks_covered`` 两个覆盖计数**只**从该阶段 payload 读取，避免整字典覆盖后恒为 0）。
PARSER_STAGE: Final[str] = "parser"

#: 语义去重阶段名（发布门 / 测试 / 服务层共用这一常量）。
SEMANTIC_DEDUP_STAGE: Final[str] = "semantic_dedup"

#: 本体解析阶段名（E2.6，Q9：在 ``semantic_dedup`` **之后**、``finding`` 之前）。
#: 结论是批级 + 逐 ref（与逐对语义不同源）；发布门要按 ``(run, stage)`` 机械查询；
#: 需要自己的 attempt 语义。**零 refs 也必须写 ``skipped`` 行**（阶段可观测不缺环）。
ONTOLOGY_STAGE: Final[str] = "ontology_resolution"

#: 阶段行状态（单次写入即终态，R2）。
STAGE_STATUSES: tuple[str, ...] = ("ok", "degraded", "failed", "skipped")

#: critic 六维度：语义保真 / 原子性 / 主对象 / 条件 / 例外 / 来源。
CRITIC_DIMENSIONS: tuple[str, ...] = (
    "fidelity",
    "atomicity",
    "subject",
    "condition",
    "exception",
    "source",
)

#: critic 判定词表（``unclear`` = LLM 判不了，进人工，不参与 agreement 分母）。
CRITIC_VERDICTS: tuple[str, ...] = ("pass", "fail", "unclear")

#: 置信度四分量权重（常量 + formula_version，R5：E7 有评测数据后再考虑迁 KNOB）。
CONFIDENCE_WEIGHTS: Mapping[str, float] = {
    "critic_agreement": 0.30,
    "validator_pass": 0.30,
    "source_coverage": 0.25,
    "stability": 0.15,
}

#: ``critic_agreement`` 缺失时的硬上限（Q2：critic 不可用绝不能变成自动通过）。
CONFIDENCE_PARTIAL_CAP = 0.60

#: 置信度公式版本（进 metadata 与审计）。
CONFIDENCE_FORMULA_VERSION = 1

#: KNOB 默认值（真源在 ``settings_service.KNOBS``；这里只做无 DB 时的回落）。
DEFAULT_MIN_CONFIDENCE = 0.70
DEFAULT_REPAIR_MAX_ROUNDS = 2
MAX_REPAIR_ROUNDS = 5

#: 四个 KNOB 的 key（**参与编译配置哈希**，Q3：改预算必须换幂等键）。
MIN_CONFIDENCE_KNOB = "rules.compiler_min_confidence"
REPAIR_MAX_ROUNDS_KNOB = "rules.compiler_repair_max_rounds"
#: E2.5：候选对预算与单批裁决对数（语义去重的两条**显式**超限边界）。
DEDUP_MAX_CANDIDATE_PAIRS_KNOB = "rules.dedup_max_candidate_pairs"
DEDUP_PAIRS_PER_CALL_KNOB = "rules.dedup_pairs_per_call"
#: E2.6：本体解析的**四个 KNOB**（全部参与编译配置哈希 ⇒ 改阈值/预算换幂等键）。
#: 权重 / 边际 / 上限刻意留常量（R5：有评测数据后再考虑迁 KNOB）。
ONTOLOGY_AUTO_MATCH_THRESHOLD_KNOB = "ontology.auto_match_threshold"
ONTOLOGY_RECALL_FLOOR_KNOB = "ontology.recall_floor"
ONTOLOGY_RECALL_TOP_K_KNOB = "ontology.recall_top_k"
ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS_KNOB = "ontology.promote_after_observations"
COMPILER_SETTING_KEYS: tuple[str, ...] = (
    MIN_CONFIDENCE_KNOB,
    REPAIR_MAX_ROUNDS_KNOB,
    DEDUP_MAX_CANDIDATE_PAIRS_KNOB,
    DEDUP_PAIRS_PER_CALL_KNOB,
    ONTOLOGY_AUTO_MATCH_THRESHOLD_KNOB,
    ONTOLOGY_RECALL_FLOOR_KNOB,
    ONTOLOGY_RECALL_TOP_K_KNOB,
    ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS_KNOB,
)

#: 本体解析 KNOB 的默认值与边界（真源默认值；越界一律夹到区间内，fail-closed）。
DEFAULT_ONTOLOGY_AUTO_MATCH_THRESHOLD = 0.86
ONTOLOGY_AUTO_MATCH_THRESHOLD_MIN = 0.0
ONTOLOGY_AUTO_MATCH_THRESHOLD_MAX = 1.0
DEFAULT_ONTOLOGY_RECALL_FLOOR = 0.55
ONTOLOGY_RECALL_FLOOR_MIN = 0.0
ONTOLOGY_RECALL_FLOOR_MAX = 1.0
DEFAULT_ONTOLOGY_RECALL_TOP_K = 5
ONTOLOGY_RECALL_TOP_K_MIN = 1
ONTOLOGY_RECALL_TOP_K_MAX = 20
DEFAULT_ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS = 3
ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS_MIN = 1
ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS_MAX = 100

#: 语义去重的**页数硬上限**（安全阀）：超出部分的候选对一律 undecided + incomplete
#: （``dedup_page_budget_exhausted``）——绝不静默丢弃。页数 ≈ 候选对 / 单批对数，
#: 默认 KNOB（600 对 / 12 对一批）远达不到该上限；上限只为兜住被调到极大的预算。
MAX_DEDUP_PAGES: Final[int] = 2000

#: 语义去重 KNOB 的默认值与边界（真源默认值；越界一律夹到区间内）。
DEFAULT_DEDUP_MAX_CANDIDATE_PAIRS = 600
DEDUP_MAX_CANDIDATE_PAIRS_MIN = 50
DEDUP_MAX_CANDIDATE_PAIRS_MAX = 5000
DEFAULT_DEDUP_PAIRS_PER_CALL = 12
DEDUP_PAIRS_PER_CALL_MIN = 4
DEDUP_PAIRS_PER_CALL_MAX = 40

#: 编译流水线版本（进 run.pipeline_version 与配置哈希）。
COMPILER_PIPELINE_VERSION = "compiler-v2.4"

#: v4（E2.6）：新增 ``ontology_resolution`` 阶段 —— 四个本体 KNOB（自动匹配阈值 /
#: 召回下限 / 召回 top_k / provisional 晋升观测数）与两把本体提示词模板都是配置哈希的
#: 输入 ⇒ 必须与哈希载荷改动**同批**升版，否则"同一材料同一配置"会命中用旧阈值解析出的
#: run（阈值不同、本体结论不可对账）。
#:
#: v3（E2.5）：语义去重阶段新增两个 KNOB（候选对预算 / 单批对数）与两把提示词模板。
#: v2（E2.4）：validator 阶段新增声明式字段校验，校验计划摘要进配置哈希——
#: 同一材料在同一 Skill 快照下必须命中同一 run，Skill 校验声明一变就必须换幂等键。
#: **升版契约**：``rule_validation_engine.PLAN_DIGEST_VERSION`` 与它必须**同批**升版
#: （plan digest 是配置哈希的输入，两者算法同时变才谈得上"键的含义可对账"）。
COMPILER_IDEMPOTENCY_VERSION = 4

#: 幂等键载荷的域分隔标识（Q4：与 E1.3 影子键**不碰撞**）。
COMPILER_IDEMPOTENCY_DOMAIN = "rule_compiler_v2"

#: 编译模式开关（``rules.parser_v2_mode``；只在常量与快照之间出现，绝不直读设置）。
COMPILER_MODE_KEY = "rules.parser_v2_mode"

#: LLM 失败原因码（细分：调用不可用 / 输出非法 / 输出截断 / 输出空）。
LLM_ERROR_CODES: tuple[str, ...] = (
    "llm_unavailable",
    "llm_output_invalid",
    "llm_output_truncated",
    "llm_output_empty",
)

#: Finding 严重度（DB CHECK 是最终权威，词表见 ``models.rule_lifecycle``）。
FINDING_SEVERITIES: tuple[str, ...] = ("error", "warning", "info")

#: 逐阶段每批条数（LLM 分批；**分批只影响调用次数，不影响批次完整性**——
#: validator 永远吃完整批次，否则会出假冲突/假重复）。
PARSER_BATCH_CLAUSES = 40
CRITIC_BATCH_CANDIDATES = 20
REPAIR_BATCH_CANDIDATES = 10

# ============================================================================
# C2-② 三张 Finding 映射表（Q6：全部有全兜底，未登记码不得 KeyError）
# ============================================================================

#: 表①：validator **error** 码 → Finding 类型。
#: 语义：来源不可定位 → ``source_uncovered``；组合语义冲突 → ``logical_contradiction``；
#: 其余确定性校验失败一律 ``executability_violation``（新码零改动生效）。
VALIDATOR_FINDING_TYPES: Mapping[str, str] = {
    "e21_batch_group_kind_conflict": "logical_contradiction",
    "e21_source_refs_missing": "source_uncovered",
    "e21_source_ref_not_mapping": "source_uncovered",
    "e21_source_ref_unknown_key": "source_uncovered",
    "e21_source_ref_unresolvable": "source_uncovered",
    "e21_source_ref_sha_invalid": "source_uncovered",
    "e21_clause_source_missing": "source_uncovered",
    # E2.4：声明式字段/规则值校验（Q4 映射表；词表冻结在 rule_validation_engine）
    "e24_field_value_out_of_range": "executability_violation",
    "e24_field_value_not_allowed": "format_violation",
    "e24_field_value_forbidden": "format_violation",
    "e24_field_missing": "missing_value",
    "e24_field_length_out_of_range": "format_violation",
    "e24_field_type_mismatch": "executability_violation",
    "e24_field_condition_unmet": "logical_contradiction",
}

#: 表②：validator **warning** 码 → Finding 类型。
VALIDATOR_WARNING_TYPES: Mapping[str, str] = {
    "e21_warn_batch_duplicate_structure": "duplicate",
    "e21_warn_possible_split_group": "logical_contradiction",
    "e21_warn_value_type_unknown": "uncertainty",
    "e21_warn_evidence_requirement_unmapped": "evidence_plan_unresolved",
    "e21_warn_statement_too_long": "format_violation",
    # E2.4：plan 级"未执行"出口（unsupported / 未迁移），固定**非阻塞**（R4/R5）
    "e24_field_check_unsupported": "uncertainty",
}

#: validator error / warning 的默认类型（**全兜底**：未登记码走这里，绝不 KeyError）。
VALIDATOR_ERROR_DEFAULT_TYPE = "executability_violation"
VALIDATOR_WARNING_DEFAULT_TYPE = "uncertainty"

#: 需要 blocking 的 validator warning 码（确定性拆分检测：组合语义丢了必须拦）。
VALIDATOR_BLOCKING_WARNINGS: frozenset[str] = frozenset({"e21_warn_possible_split_group"})

#: 表③：critic 维度 → Finding 类型（R7：reason_code 走 ``critic_*`` 命名空间）。
CRITIC_DIMENSION_TYPES: Mapping[str, str] = {
    "fidelity": "contradiction",
    "atomicity": "executability_violation",
    "subject": "ambiguous_reference",
    "condition": "incomplete_condition",
    "exception": "incomplete_condition",
    "source": "source_uncovered",
}

#: 表③的默认类型（维度词表外的键走这里）。
CRITIC_DIMENSION_DEFAULT_TYPE = "uncertainty"

#: 自修复停止原因码（细分码只进 stage record 与 Finding 的 ``reason_code``，Q3b）。
REPAIR_ACCEPT = "accept"
REPAIR_RETRY = "retry"
REPAIR_BUDGET_EXHAUSTED = "repair_budget_exhausted"
REPAIR_NO_PROGRESS = "repair_no_progress"
REPAIR_LOOP_DETECTED = "repair_loop_detected"
REPAIR_LLM_FAILED = "repair_llm_failed"
REPAIR_FAILED = "repair_failed"

#: 自修复停止原因码 → 候选状态机的合法原因码（``self_repairing`` / ``validating`` → ``escalated``）。
CANDIDATE_ESCALATION_REASONS: Mapping[str, str] = {
    REPAIR_BUDGET_EXHAUSTED: "repair_budget_exhausted",
    REPAIR_LLM_FAILED: "repair_failed",
    REPAIR_FAILED: "repair_failed",
    REPAIR_NO_PROGRESS: "repair_failed",
    REPAIR_LOOP_DETECTED: "repair_failed",
}

#: 低置信 / critic 不可用 / 覆盖门未通过时的候选升级原因码（``validating → escalated`` 合法集）。
LOW_CONFIDENCE_REASON = "low_confidence"
HUMAN_DECISION_REASON = "human_decision_required"

#: 由 Finding 层产生的稳定原因码。
LOW_CONFIDENCE_CODE = "low_confidence"
COVERAGE_GATE_CODE = "source_coverage_gate_failed"
COVERAGE_GATE_TYPE = "source_uncovered"
CRITIC_UNAVAILABLE_CODE = "critic_unavailable"
CANDIDATE_OMITTED_CODE = "candidate_omitted_by_splitter"
GROUP_SINGLE_MEMBER_CODE = "group_single_member"
GROUP_THRESHOLD_CODE = "group_threshold_exceeds_members"

#: 十二个提示词 key（顺序固定，便于快照与配置哈希；E2.5 追加语义去重、E2.6 追加本体解析）。
COMPILER_PROMPT_KEYS: tuple[str, ...] = (
    "rule_compiler.parser.system",
    "rule_compiler.parser.user",
    "rule_compiler.splitter.system",
    "rule_compiler.splitter.user",
    "rule_compiler.critic.system",
    "rule_compiler.critic.user",
    "rule_compiler.repair.system",
    "rule_compiler.repair.user",
    "rule_compiler.dedup.system",
    "rule_compiler.dedup.user",
    # E2.6：本体歧义带裁决（四值闭集；零歧义 ⇒ 零 LLM 调用）
    "rule_compiler.ontology.system",
    "rule_compiler.ontology.user",
)

#: ``source_refs`` 进 AST 的键顺序（硬契约；``source_key`` 永不入内）。
COMPILER_SOURCE_REF_KEYS: tuple[str, ...] = (
    "source",
    "block",
    "text_sha256",
    "artifact_id",
    "run_id",
    "chunk_index",
)


# ============================================================================
# C2-③ 模式解析（纯函数，只吃快照；语义与 E2.2 ``describe_mode_resolution`` 一致）
# ============================================================================


@dataclass(frozen=True)
class ModeResolution:
    """模式解析结果：``mode`` + 声明/生效形态 + 需要向上报告的 warning。"""

    mode: str  # off | shadow | live
    declared: str | None = None
    effective: str | None = None
    warnings: tuple[str, ...] = ()


def _flag_entry(payload: Any) -> Any:
    if payload is None:
        return None
    if hasattr(payload, "flag"):  # PipelineFlagsSnapshot（鸭子类型，不反向依赖 E0.1）
        try:
            return payload.flag(COMPILER_MODE_KEY)
        except Exception:  # pragma: no cover - 快照实现不应抛
            return None
    if isinstance(payload, Mapping):
        for container_key in ("flags", "modes", "effective"):
            inner = payload.get(container_key)
            if isinstance(inner, Mapping) and COMPILER_MODE_KEY in inner:
                return inner[COMPILER_MODE_KEY]
        if COMPILER_MODE_KEY in payload:
            return payload[COMPILER_MODE_KEY]
    return None


def _entry_text(entry: Any, keys: Sequence[str]) -> str | None:
    if entry is None:
        return None
    if isinstance(entry, str):
        return entry.strip().lower() or None
    if isinstance(entry, Mapping):
        for key in keys:
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
        return None
    for key in keys:
        value = getattr(entry, key, None)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return None


def _kill_switch_on(payload: Any) -> bool:
    if not isinstance(payload, Mapping):
        return False
    for container_key in ("global", None):
        container = payload if container_key is None else payload.get(container_key)
        if isinstance(container, Mapping):
            value = container.get("kill_switch")
            if isinstance(value, bool) and value:
                return True
            if isinstance(value, str) and value.strip().lower() in {"1", "true", "yes", "on"}:
                return True
    return False


def resolve_compiler_mode(flags_snapshot: Any) -> ModeResolution:
    """开关快照 → ``off`` / ``shadow`` / ``live``（纯函数：不读设置、不开会话、不抛异常）。

    fail-closed 顺序（与 E2.2 ``describe_mode_resolution`` 同语义）：

    1. Kill Switch / 快照缺失 / 缺 key / 非法值 → ``off``；
    2. ``shadow`` → ``shadow``；
    3. 裸 ``canary`` → ``shadow`` + warning（E1.3 先例：读路径未接入前只写影子）；
    4. ``on`` → ``live``。
    """

    entry = _flag_entry(flags_snapshot)
    declared = _entry_text(entry, ("mode",))
    effective = _entry_text(entry, ("effective", "mode", "value"))
    if _kill_switch_on(flags_snapshot):
        return ModeResolution(mode="off", declared=declared, effective=effective)
    if effective in (None, "off", "disabled", "false", "0"):
        return ModeResolution(mode="off", declared=declared, effective=effective)
    if effective == "shadow":
        return ModeResolution(mode="shadow", declared=declared, effective=effective)
    if effective == "on":
        return ModeResolution(mode="live", declared=declared, effective=effective)
    if effective == "canary":
        warning = (
            f"{COMPILER_MODE_KEY}=canary 未落在白名单内：按 E1.3 先例降级为 shadow，"
            "本次只产影子候选，不作发布依据"
        )
        return ModeResolution(
            mode="shadow",
            declared=declared or "canary",
            effective=effective,
            warnings=(warning,),
        )
    return ModeResolution(mode="off", declared=declared or effective, effective=effective)


# ============================================================================
# C2-④ 冻结数据结构（纯内存；落库由 rule_compiler 负责）
# ============================================================================


def _digest(payload: Any) -> str:
    """规范化 JSON 摘要（非 JSON 值退化为 ``repr``，**绝不抛**）。"""

    try:
        text = canonical_json(payload)
    except (TypeError, ValueError):
        text = repr(payload)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def digest_payload(payload: Any) -> str:
    """阶段输入 / 输出的规范化摘要（sha256；用于 ``input_digest`` / ``output_digest``）。"""

    return _digest(payload)


def ast_fingerprint(ast: Mapping[str, Any]) -> str:
    """AST 内容哈希（**与** ``rule_lifecycle_hash.hash_canonical_ast`` **同口径**）。

    只哈希 ``HASHED_AST_FIELDS``（``metadata`` / ``provenance`` / ``source_refs`` 等
    UNHASHED 字段不参与），顺序不敏感字段先排序。本模块为保持"纯库"就地实现，
    等价性由 ``tests/test_rule_compiler_orchestration.py`` 逐字节锁定。
    """

    payload: dict[str, Any] = {}
    for key in HASHED_AST_FIELDS:
        if key not in ast:
            continue
        value = ast[key]
        if key in ORDER_INSENSITIVE_AST_FIELDS and isinstance(value, (list, tuple)):
            value = sorted(value, key=canonical_json)
        payload[key] = value
    return _digest(payload)


@dataclass(frozen=True)
class StageRecord:
    """一个阶段一次尝试的**纯描述**（``rule_compiler`` 把它落成一行 stage record）。"""

    stage: str
    attempt: int = 1
    status: str = "ok"
    reason_code: str | None = None
    input_digest: str = ""
    output_digest: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)
    model_snapshot: Mapping[str, Any] = field(default_factory=dict)
    prompt_snapshot: Mapping[str, Any] = field(default_factory=dict)
    llm_calls: int = 0
    duration_ms: int = 0
    candidate_no: int | None = None


@dataclass(frozen=True)
class ConfidenceBreakdown:
    """校准置信度的完整分解（写进 ``canonical_ast["metadata"]["confidence"]``）。"""

    value: float
    basis: str  # full | partial
    components: Mapping[str, float | None] = field(default_factory=dict)
    weights: Mapping[str, float] = field(default_factory=dict)
    formula_version: int = CONFIDENCE_FORMULA_VERSION
    capped: bool = False

    def as_payload(self) -> dict[str, Any]:
        return {
            "value": round(float(self.value), 6),
            "basis": self.basis,
            "components": {
                key: (None if value is None else round(float(value), 6))
                for key, value in self.components.items()
            },
            "weights": {key: float(value) for key, value in self.weights.items()},
            "formula_version": int(self.formula_version),
            "capped": bool(self.capped),
        }


@dataclass(frozen=True)
class CandidateRef:
    """一个候选在纯函数层的定位信息（``candidate_id`` 只在落库后可填）。"""

    candidate_no: int
    fingerprint: str
    candidate_id: uuid.UUID | None = None
    clause_id: str | None = None
    atomic_id: str | None = None
    group_id: str | None = None
    source_refs: tuple[Mapping[str, Any], ...] = ()
    status: str | None = None

    @property
    def target_ref(self) -> str:
        """Finding 的 ``target_ref``（E1.1 口径：candidate → 候选 AST 指纹）。"""

        return self.fingerprint


@dataclass(frozen=True)
class FindingRefs:
    """Finding 归属引用：批内候选（按批次顺序）+ run 级回退目标。"""

    candidates: tuple[CandidateRef, ...] = ()
    run_ref: str = ""

    def by_no(self, candidate_no: int | None) -> CandidateRef | None:
        if candidate_no is None:
            return None
        for candidate in self.candidates:
            if candidate.candidate_no == candidate_no:
                return candidate
        return None

    def by_index(self, index: int | None) -> CandidateRef | None:
        if index is None or index < 0 or index >= len(self.candidates):
            return None
        return self.candidates[index]


def _coerce_refs(refs: Any) -> FindingRefs:
    if isinstance(refs, FindingRefs):
        return refs
    if refs is None:
        return FindingRefs()
    if isinstance(refs, CandidateRef):
        return FindingRefs(candidates=(refs,), run_ref=refs.target_ref)
    if isinstance(refs, Mapping):  # 允许 {candidate_no: CandidateRef}
        items = [value for _, value in sorted(refs.items(), key=lambda item: str(item[0]))]
        return FindingRefs(candidates=tuple(items))
    return FindingRefs(candidates=tuple(refs))


@dataclass(frozen=True)
class RuleGroupDraft:
    """规则组草稿（Q7：E2.3 **不插入** ``RuleGroupRevision``，只产出草稿进 stage payload）。"""

    group_key: str
    logic: str
    threshold: int | None
    member_fingerprints: tuple[str, ...]
    member_candidate_nos: tuple[int, ...] = ()
    group_kind: str | None = None


@dataclass(frozen=True)
class GroupConsistencyIssue:
    """规则组逻辑不一致（纯函数产物，可转 Finding）。"""

    reason_code: str
    group_key: str
    candidate_nos: tuple[int, ...]
    detail: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FindingDraft:
    """一条待落库的 Finding（纯数据；指纹由 E1.2 ``upsert_finding`` 统一计算）。"""

    finding_type: str
    reason_code: str
    severity: str
    blocking: bool
    target_kind: str
    target_ref: str
    discriminator: str | None = None
    evidence: tuple[Mapping[str, Any], ...] = ()
    impact: Mapping[str, Any] = field(default_factory=dict)
    proposals: tuple[Mapping[str, Any], ...] = ()
    recommended_action: str | None = None
    confidence_gap: float | None = None
    #: 同簇决策键（E2.5 语义去重按 reason_code + 共享键成簇；E6.2 一次决策整簇）
    cluster_key: str | None = None
    candidate_no: int | None = None
    stage: str | None = None


@dataclass(frozen=True)
class ParserOutput:
    """① parser 阶段的产物（**不建候选**，只出初始 AST）。"""

    candidates: tuple[Mapping[str, Any], ...] = ()
    omitted_clause_ids: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    llm_calls: int = 0
    error_code: str | None = None
    status: str = "ok"

    @property
    def candidate_count(self) -> int:
        return len(self.candidates)


@dataclass(frozen=True)
class CandidateDraft:
    """② splitter 阶段产出的**候选草案**（``rule_compiler`` 据此建候选行）。"""

    candidate_no: int
    canonical_ast: Mapping[str, Any]
    source_refs: tuple[Mapping[str, Any], ...] = ()
    origin: str = "compiler"
    parent_candidate_no: int | None = None
    clause_id: str | None = None
    notes: str | None = None

    @property
    def fingerprint(self) -> str:
        return ast_fingerprint(self.canonical_ast)


@dataclass(frozen=True)
class SplitterOutput:
    """② splitter 阶段的产物。"""

    candidates: tuple[CandidateDraft, ...] = ()
    groups: tuple[RuleGroupDraft, ...] = ()
    omitted_candidate_nos: tuple[int, ...] = ()
    warnings: tuple[str, ...] = ()
    llm_calls: int = 0
    error_code: str | None = None
    status: str = "ok"


@dataclass(frozen=True)
class CriticOutput:
    """③ critic 阶段的产物（未判定 ⇒ ``decided == 0``）。"""

    verdicts: tuple[Mapping[str, Any], ...] = ()
    agreement: float | None = None
    decided: int = 0
    llm_calls: int = 0
    error_code: str | None = None
    status: str = "ok"

    def verdict_for(self, candidate_no: int) -> Mapping[str, Any] | None:
        for verdict in self.verdicts:
            if int(verdict.get("candidate_no") or 0) == int(candidate_no):
                return verdict
        return None


@dataclass(frozen=True)
class RepairOutcome:
    """⑤ self_repair 阶段的产物（``candidates`` 是子候选草案）。"""

    attempt: int
    candidates: tuple[CandidateDraft, ...] = ()
    changed_paths: tuple[str, ...] = ()
    reason_code: str | None = None
    error_code: str | None = None
    llm_calls: int = 0
    status: str = "ok"
    escalated_candidate_nos: tuple[int, ...] = ()


# ============================================================================
# C2-⑤ LLM 响应模型（**全部** ``extra="forbid"``，未知键 ⇒ llm_output_invalid）
# ============================================================================

_STRICT = ConfigDict(extra="forbid")

#: 可能出现在 LLM 输出里的数值类型（literal 的值域，与 E2.1 的 side.literal 一致）。
LiteralValue = str | int | float | bool | list[str]


class CompilerSideSpec(BaseModel):
    """``subject`` / ``object`` 的 LLM 出参（子键闭集与 E2.1 ``SIDE_KEYS`` 对齐）。

    **不含** ``doc_type``（legacy 别名，compiler 产物绝不写）与任何 ``source_key``。
    """

    model_config = _STRICT

    object_type: str | None = None
    field: str | None = None
    role: str | None = None
    aggregate: str | None = None
    value_type: str | None = None
    literal: LiteralValue | None = None
    unit: str | None = None
    currency: str | None = None


class CompilerNeedSpec(BaseModel):
    """``evidence_requirements`` 条目的 LLM 出参（子键闭集与 E2.1 对齐，不含 doc_type）。"""

    model_config = _STRICT

    need_id: str
    object_type: str | None = None
    field: str | None = None
    aggregate: str | None = None
    value_type: str | None = None
    unit: str | None = None


class CompilerToleranceSpec(BaseModel):
    """``tolerance`` 的 LLM 出参。"""

    model_config = _STRICT

    type: str
    value: float


class CompilerRuleSpec(BaseModel):
    """LLM 产出的一条候选规则草案（AST 白名单投影）。

    ``condition`` / ``exceptions`` 只给**原文片段**：来源引用由引擎按条款（clause）
    的块引用确定性附加，模型无从伪造 ``source_key``。
    ``condition=None`` 表示"沿用条款自带条件"；显式 ``[]`` 表示"本条无条件"。
    """

    model_config = _STRICT

    #: parser：来源条款 id；splitter/repair：被拆分 / 被修复的候选序号（1 基）
    clause_id: str | None = None
    source_no: int | None = None
    candidate_no: int | None = None

    statement: str = Field(min_length=1)
    subject: CompilerSideSpec
    object: CompilerSideSpec | None = None
    obligation: str
    operator: str | None = None
    condition: list[str] | None = None
    exceptions: list[str] | None = None
    quantifier: str | None = None
    at_least_n: int | None = None
    aggregate: str | None = None
    currency: str | None = None
    unit: str | None = None
    tolerance: CompilerToleranceSpec | None = None
    evidence_requirements: list[CompilerNeedSpec] = Field(default_factory=list)
    intents: list[str] = Field(default_factory=list)
    execution_hint: str | None = None
    group_id: str | None = None
    group_kind: str | None = None
    notes: str | None = Field(default=None, max_length=280)
    rationale: str | None = Field(default=None, max_length=280)

    @field_validator("statement")
    @classmethod
    def _statement(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("statement 不能为空")
        return text


class ParserResponse(BaseModel):
    """① parser 的 LLM 出参（``{"candidates": [...], "omitted_clause_ids": [...]}``）。"""

    model_config = _STRICT

    candidates: list[CompilerRuleSpec] = Field(default_factory=list)
    omitted_clause_ids: list[str] = Field(default_factory=list)


class SplitterResponse(BaseModel):
    """② atomic splitter 的 LLM 出参（一条一判定；组合关系写在 ``group_*`` 上）。"""

    model_config = _STRICT

    candidates: list[CompilerRuleSpec] = Field(default_factory=list)
    omitted_candidate_nos: list[int] = Field(default_factory=list)


class CriticVerdictSpec(BaseModel):
    """③ critic 对**一个候选**的六维度判定。"""

    model_config = _STRICT

    candidate_no: int = Field(ge=1)
    verdict: str
    dimensions: dict[str, str] = Field(default_factory=dict)
    rationale: str | None = Field(default=None, max_length=280)

    @field_validator("verdict")
    @classmethod
    def _verdict(cls, value: str) -> str:
        text = str(value or "").strip().lower()
        if text not in CRITIC_VERDICTS:
            raise ValueError(f"未知 critic 判定: {value!r}（允许 {list(CRITIC_VERDICTS)}）")
        return text

    @model_validator(mode="after")
    def _dimensions_known(self) -> "CriticVerdictSpec":
        for key, value in self.dimensions.items():
            if key not in CRITIC_DIMENSIONS:
                raise ValueError(f"未知 critic 维度: {key!r}")
            if str(value).strip().lower() not in CRITIC_VERDICTS:
                raise ValueError(f"维度 {key!r} 的判定非法: {value!r}")
        return self

    def normalized_dimensions(self) -> dict[str, str]:
        return {key: str(value).strip().lower() for key, value in self.dimensions.items()}


class CriticResponse(BaseModel):
    """③ critic 的 LLM 出参。"""

    model_config = _STRICT

    verdicts: list[CriticVerdictSpec] = Field(default_factory=list)


class RepairItemSpec(BaseModel):
    """⑤ self repair 对**一个失败候选**的修复结果。"""

    model_config = _STRICT

    candidate_no: int = Field(ge=1)
    rule: CompilerRuleSpec
    changed_paths: list[str] = Field(default_factory=list)
    rationale: str | None = Field(default=None, max_length=280)


class RepairResponse(BaseModel):
    """⑤ self repair 的 LLM 出参。"""

    model_config = _STRICT

    repairs: list[RepairItemSpec] = Field(default_factory=list)


#: 四值闭集（真源在 ``services.rule_dedup_v2``；这里只做**响应模型**的最宽校验）。
DEDUP_VERDICTS: tuple[str, ...] = ("duplicate", "overlap", "conflict", "distinct")


class DedupVerdictSpec(BaseModel):
    """⑥ semantic_dedup 对**一对候选**的裁决。

    ``verdict`` 刻意声明为 ``str``（不是枚举）：未知裁决值属于**该对**的降级
    （``rule_dedup_v2.normalize_adjudication`` 判 undecided），不能让整批输出作废——
    一个坏值就把整页判成"输出不可用"等于用降级换漏检。
    """

    model_config = _STRICT

    pair_id: str = Field(min_length=1, max_length=512)
    verdict: str
    reason_code: str | None = Field(default=None, max_length=48)
    confidence: float | None = Field(default=None, ge=0, le=1)
    rationale: str | None = Field(default=None, max_length=240)
    evidence: list[str] = Field(default_factory=list)


class DedupResponse(BaseModel):
    """⑥ semantic_dedup 的 LLM 出参（``{"verdicts": [...]}``）。"""

    model_config = _STRICT

    verdicts: list[DedupVerdictSpec] = Field(default_factory=list)


#: 五个 LLM 响应模型（Q8：全 ``extra="forbid"`` ⇒ 未知键结构上无法落库）。
COMPILER_RESPONSE_MODELS: tuple[type[BaseModel], ...] = (
    ParserResponse,
    SplitterResponse,
    CriticResponse,
    RepairResponse,
    DedupResponse,
)


# ============================================================================
# C2-⑥ 置信度（四分量 + 权重重归一 + partial 硬上限）
# ============================================================================


def clamp01(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if number != number:  # NaN
        return 0.0
    return max(0.0, min(1.0, number))


def compute_validator_pass(*, errors: int, warnings: int) -> float:
    """``v = clamp01(1 - 0.4·errors - 0.1·warnings)``（Q2 批准的公式）。"""

    error_count = max(0, int(errors or 0))
    warning_count = max(0, int(warnings or 0))
    return clamp01(1.0 - 0.4 * error_count - 0.1 * warning_count)


def _verdict_text(item: Any) -> str | None:
    if item is None:
        return None
    if isinstance(item, str):
        return item.strip().lower() or None
    if isinstance(item, Mapping):
        value = item.get("verdict")
    else:
        value = getattr(item, "verdict", None)
    if isinstance(value, str) and value.strip():
        return value.strip().lower()
    return None


def compute_critic_agreement(verdicts: Iterable[Any]) -> tuple[float | None, int]:
    """``(a, decided)``：``a = passed/(passed+failed)``；``unclear`` 不计入分母。

    无任何 pass/fail 判定 ⇒ ``(None, 0)``，由 :func:`calibrate_confidence` 判为
    "分量缺失"（basis=partial + 硬上限），**绝不**默认满分。
    """

    passed = failed = 0
    for item in verdicts or ():
        verdict = _verdict_text(item)
        if verdict == "pass":
            passed += 1
        elif verdict == "fail":
            failed += 1
    decided = passed + failed
    if decided == 0:
        return None, 0
    return passed / decided, decided


def _ref_key(ref: Mapping[str, Any]) -> str | None:
    source = str(ref.get("source") or "").strip()
    block = str(ref.get("block") or "").strip()
    if not source or not block:
        return None
    return f"{source}#{block}"


def compute_source_coverage_component(
    *, source_refs: Iterable[Mapping[str, Any]] | None, covered_keys: Iterable[str] | None
) -> float:
    """``c`` = 命中 ``covered_keys`` 的 ``source_refs`` 比例（0..1）。

    没有来源引用、或调用方没有覆盖事实（``covered_keys`` 为空）一律 **0.0**：
    覆盖分绝不默认满分。``duplicate_of`` 的传递覆盖由 E2.2 的 ``covered_keys`` 负责，
    本函数只做集合命中。
    """

    refs = [ref for ref in (source_refs or ()) if isinstance(ref, Mapping)]
    if not refs:
        return 0.0
    covered = {str(key).strip() for key in (covered_keys or ()) if str(key).strip()}
    if not covered:
        return 0.0
    hits = sum(1 for ref in refs if (_ref_key(ref) or "") in covered)
    return clamp01(hits / len(refs))


def compute_stability(*, attempts: int) -> float:
    """``s = 1/attempts``（轮数倒数；Q2b：不是跨运行 AST 一致性）。"""

    try:
        rounds = int(attempts)
    except (TypeError, ValueError):
        rounds = 1
    return clamp01(1.0 / max(1, rounds))


def calibrate_confidence(
    *,
    critic_agreement: float | None,
    validator_pass: float,
    source_coverage: float,
    stability: float,
) -> ConfidenceBreakdown:
    """四分量加权 → 校准置信度（缺失分量权重重归一 + partial 硬上限）。"""

    components: dict[str, float | None] = {
        "critic_agreement": (
            None if critic_agreement is None else clamp01(critic_agreement)
        ),
        "validator_pass": clamp01(validator_pass),
        "source_coverage": clamp01(source_coverage),
        "stability": clamp01(stability),
    }
    present = {
        key: value for key, value in components.items() if value is not None
    }
    total_weight = sum(CONFIDENCE_WEIGHTS[key] for key in present)
    if total_weight <= 0:  # pragma: no cover - 权重表恒为正
        return ConfidenceBreakdown(value=0.0, basis="partial", components=components)
    raw = sum(CONFIDENCE_WEIGHTS[key] * float(value) for key, value in present.items())
    raw /= total_weight
    effective_weights = {
        key: CONFIDENCE_WEIGHTS[key] / total_weight for key in present
    }
    basis = "full" if components["critic_agreement"] is not None else "partial"
    capped = False
    value = clamp01(raw)
    if basis == "partial" and value > CONFIDENCE_PARTIAL_CAP:
        value = CONFIDENCE_PARTIAL_CAP
        capped = True
    return ConfidenceBreakdown(
        value=value,
        basis=basis,
        components=components,
        weights=effective_weights,
        capped=capped,
    )


# ============================================================================
# C2-⑦ 三张映射表的消费端：validator / critic / repair / LLM 失败的 Finding
# ============================================================================


def _validator_type(rule_id: str, severity: str) -> str:
    if severity == "warning":
        return VALIDATOR_WARNING_TYPES.get(rule_id, VALIDATOR_WARNING_DEFAULT_TYPE)
    return VALIDATOR_FINDING_TYPES.get(rule_id, VALIDATOR_ERROR_DEFAULT_TYPE)


def _validator_blocking(rule_id: str, severity: str) -> bool:
    if severity == "warning":
        return rule_id in VALIDATOR_BLOCKING_WARNINGS
    return True


_MAX_EVIDENCE_PATHS = 20


def _issue_ref(issue: Any) -> dict[str, Any]:
    ref: dict[str, Any] = {
        "rule_id": str(getattr(issue, "rule_id", "") or ""),
        "field_path": str(getattr(issue, "field_path", "") or ""),
        "message": str(getattr(issue, "message", "") or "")[:240],
    }
    details = getattr(issue, "details", None)
    if isinstance(details, Mapping):
        check_id = details.get("check_id")
        # E2.4：同一 reason_code 可由多个 check 触发 —— 证据里必须能区分
        if isinstance(check_id, str) and check_id:
            ref["check_id"] = check_id[:64]
    return ref


def _issue_discriminator(issue: Any, rule_id: str) -> str:
    """Q4b：``details["discriminator"]`` 优先（``reason_code:check_id``），否则回落 ``rule_id``。"""

    details = getattr(issue, "details", None)
    if isinstance(details, Mapping):
        value = details.get("discriminator")
        if isinstance(value, str) and value.strip():
            return value.strip()[:128]
    return rule_id


def batch_index_from_path(field_path: str) -> int | None:
    """``$.asts[3]`` → 3（批次级结论的归属下标；解析失败返回 None）。"""

    text = str(field_path or "")
    marker = "$.asts["
    if marker not in text:
        return None
    tail = text.split(marker, 1)[1]
    digits = ""
    for char in tail:
        if char.isdigit():
            digits += char
        else:
            break
    return int(digits) if digits else None


def _collect_issues(report: Any) -> list[tuple[int | None, Any]]:
    """校验报告 → ``(候选下标, issue)``（``None`` = 批次级但无法归属）。"""

    reports = getattr(report, "reports", None)
    collected: list[tuple[int | None, Any]] = []
    if reports is None:  # ValidationReport（单条）
        for issue in getattr(report, "issues", ()) or ():
            collected.append((0, issue))
        return collected
    for index, sub in enumerate(reports):
        for issue in getattr(sub, "issues", ()) or ():
            collected.append((index, issue))
    for issue in getattr(report, "issues", ()) or ():
        collected.append((batch_index_from_path(getattr(issue, "field_path", "")), issue))
    return collected


def findings_from_validator_report(report: Any, *, refs: Any) -> tuple[FindingDraft, ...]:
    """表① / 表② 的消费端：校验结论 → Finding（**reason_code 恒等于 issue.rule_id**）。

    同一候选的同一 ``rule_id`` 合并为一条 Finding（证据里保留全部 ``field_path``），
    因此"同一条硬契约在 5 个字段上同时违反"不会产生 5 条噪音 Finding；
    ``target_ref`` = 候选指纹，未登记的码走默认类型（**零 KeyError**）。

    Q4b：``discriminator`` 优先取 ``issue.details["discriminator"]``（``reason_code:check_id``），
    因此同一候选上**两条不同 check** 各自成条 Finding（e21 结论没有该键 ⇒ 行为不变）。
    """

    resolved = _coerce_refs(refs)
    grouped: dict[tuple[int | None, str, str], list[Any]] = {}
    order: list[tuple[int | None, str, str]] = []
    for index, issue in _collect_issues(report):
        rule_id = str(getattr(issue, "rule_id", "") or "")
        if not rule_id:
            continue
        key = (index, rule_id, _issue_discriminator(issue, rule_id))
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(issue)

    drafts: list[FindingDraft] = []
    for index, rule_id, discriminator in order:
        issues = grouped[(index, rule_id, discriminator)]
        severity = str(getattr(issues[0], "severity", "error") or "error")
        candidate = resolved.by_index(index)
        if candidate is None:
            target_kind, target_ref = "run", (resolved.run_ref or rule_id)
        else:
            target_kind, target_ref = "candidate", candidate.target_ref
        evidence = [
            {"kind": "validator_rule", "ref": _issue_ref(issue)}
            for issue in issues[:_MAX_EVIDENCE_PATHS]
        ]
        impact: dict[str, Any] = {
            "occurrences": len(issues),
            "field_paths": [
                str(getattr(issue, "field_path", "") or "")
                for issue in issues[:_MAX_EVIDENCE_PATHS]
            ],
            "stage": "validator",
        }
        check_ids = sorted(
            {
                str(getattr(issue, "details", {}).get("check_id"))
                for issue in issues
                if isinstance(getattr(issue, "details", None), Mapping)
                and getattr(issue, "details", {}).get("check_id")
            }
        )
        if check_ids:
            impact["check_ids"] = check_ids[:_MAX_EVIDENCE_PATHS]
        drafts.append(
            FindingDraft(
                finding_type=_validator_type(rule_id, severity),
                reason_code=rule_id,
                severity=severity,
                blocking=_validator_blocking(rule_id, severity),
                target_kind=target_kind,
                target_ref=target_ref,
                discriminator=discriminator,
                evidence=tuple(evidence),
                impact=impact,
                recommended_action="ast_patch" if severity == "error" else None,
                candidate_no=candidate.candidate_no if candidate is not None else None,
                stage="validator",
            )
        )
    return tuple(drafts)


def _normalize_verdicts(output: Any) -> list[Any]:
    if output is None:
        return []
    if isinstance(output, CriticOutput):
        return list(output.verdicts)
    if isinstance(output, Mapping):
        return list(output.get("verdicts") or ())
    verdicts = getattr(output, "verdicts", None)
    if verdicts is not None:
        return list(verdicts)
    return list(output)


def findings_from_critic_output(output: Any, *, refs: Any) -> tuple[FindingDraft, ...]:
    """表③ 的消费端：critic 六维度判定 → Finding（``reason_code = critic_{dimension}``）。

    ``fail`` 为 blocking error，``unclear`` 为**非阻塞** warning（LLM 判不了 → 交人工，
    但不把候选判死）。候选的总体 ``verdict`` 由调用方决定状态推进，本函数只出 Finding。
    """

    resolved = _coerce_refs(refs)
    drafts: list[FindingDraft] = []
    for verdict in _normalize_verdicts(output):
        if isinstance(verdict, Mapping):
            candidate_no = verdict.get("candidate_no")
            overall = str(verdict.get("verdict") or "").strip().lower()
            dimensions = dict(verdict.get("dimensions") or {})
            rationale = verdict.get("rationale")
        else:
            candidate_no = getattr(verdict, "candidate_no", None)
            overall = str(getattr(verdict, "verdict", "") or "").strip().lower()
            dimensions = dict(getattr(verdict, "dimensions", {}) or {})
            rationale = getattr(verdict, "rationale", None)
        if isinstance(candidate_no, bool) or not isinstance(candidate_no, int):
            continue
        candidate = resolved.by_no(candidate_no)
        if candidate is None:
            continue
        for dimension, value in dimensions.items():
            state = str(value or "").strip().lower()
            if state == "pass":
                continue
            if state not in CRITIC_VERDICTS:
                state = "unclear"
            reason_code = f"critic_{dimension}"
            ref: dict[str, Any] = {
                "candidate_no": candidate_no,
                "dimension": dimension,
                "verdict": state,
            }
            if rationale:
                ref["rationale"] = str(rationale)[:280]
            drafts.append(
                FindingDraft(
                    finding_type=CRITIC_DIMENSION_TYPES.get(
                        dimension, CRITIC_DIMENSION_DEFAULT_TYPE
                    ),
                    reason_code=reason_code,
                    severity="error" if state == "fail" else "warning",
                    blocking=state == "fail",
                    target_kind="candidate",
                    target_ref=candidate.target_ref,
                    discriminator=reason_code,
                    evidence=({"kind": "critic_dimension", "ref": ref},),
                    impact={
                        "dimension": dimension,
                        "verdict": state,
                        "candidate_verdict": overall or None,
                        "stage": "critic",
                    },
                    recommended_action="ast_patch" if state == "fail" else None,
                    candidate_no=candidate_no,
                    stage="critic",
                )
            )
        # 六维度全 pass，但总体判 fail：总体结论必须有载体（否则"判死"没有任何 Finding）
        if overall == "fail" and not any(
            str(value).strip().lower() == "fail" for value in dimensions.values()
        ):
            drafts.append(
                FindingDraft(
                    finding_type=CRITIC_DIMENSION_DEFAULT_TYPE,
                    reason_code="critic_overall",
                    severity="error",
                    blocking=True,
                    target_kind="candidate",
                    target_ref=candidate.target_ref,
                    discriminator="critic_overall",
                    evidence=(
                        {
                            "kind": "critic_dimension",
                            "ref": {
                                "candidate_no": candidate_no,
                                "dimension": None,
                                "verdict": "fail",
                            },
                        },
                    ),
                    impact={"candidate_verdict": "fail", "stage": "critic"},
                    recommended_action="ast_patch",
                    candidate_no=candidate_no,
                    stage="critic",
                )
            )
    return tuple(drafts)


_REPAIR_FINDING_TYPES: Mapping[str, str] = {
    REPAIR_BUDGET_EXHAUSTED: "executability_violation",
    REPAIR_NO_PROGRESS: "executability_violation",
    REPAIR_LOOP_DETECTED: "executability_violation",
    REPAIR_LLM_FAILED: "uncertainty",
}
_REPAIR_FINDING_DEFAULT_TYPE = "executability_violation"


def findings_from_repair_outcome(outcome: Any, *, refs: Any) -> tuple[FindingDraft, ...]:
    """⑤ 的消费端：自修复停止（预算 / 无进展 / 回环 / LLM 失败）→ 每个候选一条 blocking Finding。

    细分原因码进 ``reason_code``（Q3b），候选状态机的合法码映射见
    :data:`CANDIDATE_ESCALATION_REASONS`。
    """

    resolved = _coerce_refs(refs)
    reason_code = str(getattr(outcome, "reason_code", "") or "").strip()
    if not reason_code:
        return ()
    candidate_nos = tuple(getattr(outcome, "escalated_candidate_nos", ()) or ())
    changed_paths = tuple(getattr(outcome, "changed_paths", ()) or ())
    attempt = getattr(outcome, "attempt", None)
    drafts: list[FindingDraft] = []
    for candidate_no in candidate_nos:
        candidate = resolved.by_no(candidate_no)
        if candidate is None:
            continue
        drafts.append(
            FindingDraft(
                finding_type=_REPAIR_FINDING_TYPES.get(
                    reason_code, _REPAIR_FINDING_DEFAULT_TYPE
                ),
                reason_code=reason_code,
                severity="error",
                blocking=True,
                target_kind="candidate",
                target_ref=candidate.target_ref,
                discriminator=f"{reason_code}:{attempt}",
                evidence=(
                    {
                        "kind": "repair_attempt",
                        "ref": {
                            "candidate_no": candidate_no,
                            "attempt": attempt,
                            "reason_code": reason_code,
                            "error_code": getattr(outcome, "error_code", None),
                            "changed_paths": list(changed_paths[:20]),
                        },
                    },
                ),
                impact={
                    "attempt": attempt,
                    "changed_paths": list(changed_paths[:20]),
                    "stage": "self_repair",
                },
                recommended_action=(
                    "recompile" if reason_code == REPAIR_LLM_FAILED else "ast_patch"
                ),
                candidate_no=candidate_no,
                stage="self_repair",
            )
        )
    return tuple(drafts)


def findings_from_llm_failure(
    *, stage: str, error_code: str, source: Any
) -> tuple[FindingDraft, ...]:
    """LLM 失败（不可用 / 非法 JSON / 截断 / 空输出）→ **run 级** blocking Finding。

    ``reason_code = f"{stage}_{error_code}"``（细分码可追溯）；
    非 ``self_repair`` 阶段一律挂在 run 上（无法归因到单个候选），
    ``self_repair`` 用 :func:`findings_from_repair_outcome`（可归因到候选）。
    """

    resolved = _coerce_refs(source)
    code = str(error_code or "llm_unavailable").strip() or "llm_unavailable"
    reason_code = f"{str(stage or 'compiler')}_{code}"[:48]
    target_ref = resolved.run_ref or reason_code
    return (
        FindingDraft(
            finding_type="uncertainty",
            reason_code=reason_code,
            severity="error",
            blocking=True,
            target_kind="run",
            target_ref=target_ref,
            discriminator=reason_code,
            evidence=(
                {
                    "kind": "llm_failure",
                    "ref": {"stage": stage, "error_code": code},
                },
            ),
            impact={"stage": stage, "error_code": code},
            recommended_action="recompile",
            stage=stage,
        ),
    )


def findings_from_coverage_gate(
    clause_map_result: Any, *, run_failed: bool
) -> tuple[FindingDraft, ...]:
    """E2.2 的 Clause Map 结论 → Finding（**来源覆盖门不过一律 blocking**）。

    - ``clause_map_result`` 自带的 ``findings``（``ClauseMapFinding``）逐条转换，类型 /
      原因码 / 严重度 / 阻塞性**原样搬运**（E2.2 已定口径）；
    - ``run_failed=True`` 时强制 blocking + error（降级 run 绝不放行）；
    - 门未通过但没有任何自带 Finding 时，补一条 run 级 blocking
      ``source_coverage_gate_failed``（绝不静默）。
    """

    findings = list(getattr(clause_map_result, "findings", None) or ())
    run_ref = ""
    clause_map = getattr(clause_map_result, "clause_map", None)
    if clause_map is not None:
        run_ref = str(getattr(clause_map, "source", "") or "")
    drafts: list[FindingDraft] = []
    for finding in findings:
        if isinstance(finding, Mapping):
            payload = dict(finding)
        else:
            payload = {
                "finding_type": getattr(finding, "finding_type", "uncertainty"),
                "reason_code": getattr(finding, "reason_code", ""),
                "severity": getattr(finding, "severity", "warning"),
                "blocking": bool(getattr(finding, "blocking", False)),
                "target_kind": getattr(finding, "target_kind", "run"),
                "target_ref": getattr(finding, "target_ref", ""),
                "discriminator": getattr(finding, "discriminator", None),
                "evidence": list(getattr(finding, "evidence", ()) or ()),
                "impact": dict(getattr(finding, "impact", {}) or {}),
                "recommended_action": getattr(finding, "recommended_action", None),
            }
        reason_code = str(payload.get("reason_code") or "")
        if not reason_code:
            continue
        blocking = bool(payload.get("blocking")) or bool(run_failed)
        severity = str(payload.get("severity") or "warning")
        if run_failed:
            severity = "error"
        drafts.append(
            FindingDraft(
                finding_type=str(payload.get("finding_type") or "uncertainty"),
                reason_code=reason_code,
                severity=severity,
                blocking=blocking,
                target_kind=str(payload.get("target_kind") or "run"),
                target_ref=str(payload.get("target_ref") or run_ref or reason_code),
                discriminator=payload.get("discriminator"),
                evidence=tuple(
                    item for item in (payload.get("evidence") or ()) if isinstance(item, Mapping)
                ),
                impact=dict(payload.get("impact") or {}),
                recommended_action=payload.get("recommended_action"),
                stage="parser",
            )
        )
    if not gate_allows_candidates(clause_map_result, run_failed=run_failed) and not any(
        draft.reason_code == COVERAGE_GATE_CODE for draft in drafts
    ):
        evidence = dict(_coverage_view(clause_map_result))
        evidence["status"] = str(getattr(clause_map_result, "status", "") or "")
        drafts.append(
            FindingDraft(
                finding_type=COVERAGE_GATE_TYPE,
                reason_code=COVERAGE_GATE_CODE,
                severity="error",
                blocking=True,
                target_kind="run",
                target_ref=run_ref or COVERAGE_GATE_CODE,
                discriminator=COVERAGE_GATE_CODE,
                evidence=({"kind": "source_coverage", "ref": evidence},),
                impact={"run_failed": bool(run_failed), "stage": "parser"},
                recommended_action="recompile",
                stage="parser",
            )
        )
    return tuple(drafts)


def _coverage_view(clause_map_result: Any) -> dict[str, Any]:
    clause_map = getattr(clause_map_result, "clause_map", None)
    coverage = getattr(clause_map, "coverage", None) if clause_map is not None else None
    if coverage is None:
        return {"status": str(getattr(clause_map_result, "status", "") or "")}
    return {
        "source": str(getattr(coverage, "source", "") or ""),
        "blocks_total": int(getattr(coverage, "blocks_total", 0) or 0),
        "blocks_covered": int(getattr(coverage, "blocks_covered", 0) or 0),
        "ratio": float(getattr(coverage, "ratio", 0.0) or 0.0),
        "gate_passed": bool(getattr(coverage, "gate_passed", False)),
        "gate_reason": getattr(coverage, "gate_reason", None),
    }


def gate_allows_candidates(clause_map_result: Any, *, run_failed: bool) -> bool:
    """覆盖门 + ``status == "ok"`` 的**合取**（E2.2 登记给 E2.3 的硬契约）。

    裸看 ``gate_passed`` 会放过"降级 run 恰好过数值门"的情形；``run_failed`` 是前置。
    """

    if run_failed:
        return False
    if str(getattr(clause_map_result, "status", "") or "") != "ok":
        return False
    return _gate_passed(clause_map_result)


def _gate_passed(clause_map_result: Any) -> bool:
    clause_map = getattr(clause_map_result, "clause_map", None)
    coverage = getattr(clause_map, "coverage", None) if clause_map is not None else None
    if coverage is None:
        return False
    return bool(getattr(coverage, "gate_passed", False))


def findings_from_confidence(
    *, refs: Any, breakdowns: Mapping[int, ConfidenceBreakdown], threshold: float
) -> tuple[FindingDraft, ...]:
    """低置信候选 → blocking ``low_confidence`` Finding（写 ``confidence_gap``，Q2）。

    本函数是计划 §4 签名清单之外的**必要补充**：Q2 要求"低于阈值 ⇒ 候选 escalated +
    blocking Finding + 写 ``confidence_gap``"，而其余五个工厂都不产生它。
    """

    resolved = _coerce_refs(refs)
    drafts: list[FindingDraft] = []
    for candidate_no in sorted(breakdowns):
        breakdown = breakdowns[candidate_no]
        if float(breakdown.value) >= float(threshold):
            continue
        candidate = resolved.by_no(candidate_no)
        if candidate is None:
            continue
        gap = float(threshold) - float(breakdown.value)
        drafts.append(
            FindingDraft(
                finding_type="uncertainty",
                reason_code=LOW_CONFIDENCE_CODE,
                severity="error",
                blocking=True,
                target_kind="candidate",
                target_ref=candidate.target_ref,
                discriminator=LOW_CONFIDENCE_CODE,
                evidence=(
                    {
                        "kind": "confidence_breakdown",
                        "ref": {
                            "candidate_no": candidate_no,
                            "threshold": float(threshold),
                            **dict(breakdown.as_payload()),
                        },
                    },
                ),
                impact={
                    "confidence": round(float(breakdown.value), 6),
                    "threshold": float(threshold),
                    "basis": breakdown.basis,
                    "formula_version": int(breakdown.formula_version),
                    "stage": "finding",
                },
                recommended_action="recompile",
                confidence_gap=gap,
                candidate_no=candidate_no,
                stage="finding",
            )
        )
    return tuple(drafts)


# ============================================================================
# C2-⑧ 规则组草稿与一致性（Q7：只出草稿，绝不插 RuleGroupRevision）
# ============================================================================


def _ast_and_no(item: Any, index: int) -> tuple[int, Mapping[str, Any] | None]:
    if isinstance(item, (tuple, list)) and len(item) == 2:
        return int(item[0]), (item[1] if isinstance(item[1], Mapping) else None)
    if isinstance(item, Mapping):
        declared = item.get("candidate_no")
        no = int(declared) if isinstance(declared, int) and not isinstance(declared, bool) else index + 1
        return no, item
    return index + 1, None


def group_drafts_from_candidates(asts: Iterable[Any]) -> tuple[RuleGroupDraft, ...]:
    """按候选 AST 的组合声明产出 ``RuleGroupDraft``（纯函数，供 E2.7 在发布事务内重算）。

    只有显式声明 ``group_id`` + ``group_kind`` 的候选才进组；``group_key`` **就是**
    ``group_id``（R3：跨运行群身份归并交 E2.5，E2.3 只保证批内自洽）。
    成员按 ``candidate_no`` 升序，``member_fingerprints`` 是各成员 AST 的内容哈希。
    """

    items = list(asts or ())
    groups: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(items):
        candidate_no, ast = _ast_and_no(item, index)
        if ast is None:
            continue
        group_id = str(ast.get("group_id") or "").strip()
        group_kind = str(ast.get("group_kind") or "").strip()
        if not group_id or not group_kind:
            continue
        entry = groups.setdefault(group_id, {"kind": group_kind, "members": []})
        entry["members"].append((candidate_no, ast_fingerprint(ast)))
    drafts: list[RuleGroupDraft] = []
    for group_id in sorted(groups):
        entry = groups[group_id]
        kind = entry["kind"]
        logic = GROUP_KIND_TO_LOGIC.get(kind, "all")
        members = sorted(entry["members"], key=lambda item: item[0])
        threshold = _at_least_threshold(items, group_id) if logic == "at_least" else None
        drafts.append(
            RuleGroupDraft(
                group_key=group_id,
                logic=logic,
                threshold=threshold,
                member_fingerprints=tuple(fingerprint for _, fingerprint in members),
                member_candidate_nos=tuple(candidate_no for candidate_no, _ in members),
                group_kind=kind,
            )
        )
    return tuple(drafts)


def _at_least_threshold(asts: Iterable[Any], group_id: str) -> int | None:
    for index, item in enumerate(asts or ()):
        _, ast = _ast_and_no(item, index)
        if ast is None or str(ast.get("group_id") or "") != group_id:
            continue
        declared = ast.get("at_least_n")
        if isinstance(declared, int) and not isinstance(declared, bool) and declared >= 1:
            return int(declared)
    return None


def check_group_consistency(asts: Iterable[Any]) -> tuple[FindingDraft, ...]:
    """规则组**批内**一致性（只查 validator 查不到的：成员规模与阈值可达性）。

    validator 优先（R7）：同 ``group_id`` 不同 ``group_kind`` 由
    ``validate_batch`` 报 ``e21_batch_group_kind_conflict``，本函数**不重复判定**。
    """

    items = list(asts or ())
    drafts: list[FindingDraft] = []
    drafts.extend(_group_findings(items))
    return tuple(drafts)


def _group_findings(items: Sequence[Any]) -> list[FindingDraft]:
    resolved: dict[str, list[tuple[int, Mapping[str, Any]]]] = {}
    for index, item in enumerate(items):
        candidate_no, ast = _ast_and_no(item, index)
        if ast is None:
            continue
        group_id = str(ast.get("group_id") or "").strip()
        if not group_id:
            continue
        resolved.setdefault(group_id, []).append((candidate_no, ast))
    drafts: list[FindingDraft] = []
    for group_id in sorted(resolved):
        members = resolved[group_id]
        for candidate_no, ast in members:
            fingerprint = ast_fingerprint(ast)
            if len(members) < 2:
                drafts.append(
                    FindingDraft(
                        finding_type="logical_contradiction",
                        reason_code=GROUP_SINGLE_MEMBER_CODE,
                        severity="warning",
                        blocking=False,
                        target_kind="candidate",
                        target_ref=fingerprint,
                        discriminator=GROUP_SINGLE_MEMBER_CODE,
                        evidence=(
                            {
                                "kind": "rule_group",
                                "ref": {
                                    "group_key": group_id,
                                    "members": len(members),
                                    "stage": "atomic_splitter",
                                },
                            },
                        ),
                        impact={"group_key": group_id, "members": len(members)},
                        recommended_action="ast_patch",
                        candidate_no=candidate_no,
                        stage="atomic_splitter",
                    )
                )
            logic = GROUP_KIND_TO_LOGIC.get(str(ast.get("group_kind") or ""), None)
            if logic != "at_least":
                continue
            declared = ast.get("at_least_n")
            if (
                isinstance(declared, int)
                and not isinstance(declared, bool)
                and declared > len(members)
            ):
                drafts.append(
                    FindingDraft(
                        finding_type="logical_contradiction",
                        reason_code=GROUP_THRESHOLD_CODE,
                        severity="error",
                        blocking=True,
                        target_kind="candidate",
                        target_ref=fingerprint,
                        discriminator=GROUP_THRESHOLD_CODE,
                        evidence=(
                            {
                                "kind": "rule_group",
                                "ref": {
                                    "group_key": group_id,
                                    "threshold": int(declared),
                                    "members": len(members),
                                    "stage": "atomic_splitter",
                                },
                            },
                        ),
                        impact={
                            "group_key": group_id,
                            "threshold": int(declared),
                            "members": len(members),
                        },
                        recommended_action="ast_patch",
                        candidate_no=candidate_no,
                        stage="atomic_splitter",
                    )
                )
    return drafts


# ============================================================================
# C2-⑨ 自修复停止判据（五条；Q3 裁决）
# ============================================================================


def decision_after_repair(
    *,
    errors_before: int | None,
    codes_before: Iterable[str] | None,
    errors_after: int,
    codes_after: Iterable[str],
    attempt: int,
    max_rounds: int,
    seen_signatures: Iterable[str] | None,
    signature: str | None,
) -> str:
    """一轮自修复之后该做什么：``accept`` / ``retry`` / ``stop:<reason>``。

    优先级（**确定性**，与计划 §Q3 的五条判据一一对应）：

    1. **收敛**：``errors_after == 0`` → ``accept``；
    2. **预算**：``attempt >= max_rounds`` → ``stop:repair_budget_exhausted``；
    3. **回环**：``signature`` 命中 ``seen_signatures`` → ``stop:repair_loop_detected``；
    4. **无进展**：错误码集合**未严格缩小**（``codes_after ⊄ codes_before``）
       → ``stop:repair_no_progress``；首轮（``codes_before is None``）无基线可比，
       跳过本条判据；
    5. 否则 ``retry``。

    ``attempt`` = **已经做过的**修复轮数（首轮判定传 0）；``errors_before`` /
    ``codes_before`` 为 ``None`` 表示"没有上一轮基线"。
    """

    if int(errors_after or 0) <= 0:
        return REPAIR_ACCEPT
    try:
        rounds = int(attempt)
    except (TypeError, ValueError):
        rounds = 0
    try:
        limit = int(max_rounds)
    except (TypeError, ValueError):
        limit = 0
    if rounds >= max(0, limit):
        return f"stop:{REPAIR_BUDGET_EXHAUSTED}"
    seen = {str(item) for item in (seen_signatures or ()) if str(item)}
    if signature and str(signature) in seen:
        return f"stop:{REPAIR_LOOP_DETECTED}"
    if codes_before is not None:
        before_codes = {str(item) for item in codes_before if str(item)}
        after_codes = {str(item) for item in codes_after if str(item)}
        if not after_codes < before_codes:
            return f"stop:{REPAIR_NO_PROGRESS}"
    return REPAIR_RETRY


def stop_reason(decision: str) -> str | None:
    """``stop:<reason>`` → ``reason``；``accept`` / ``retry`` → ``None``。"""

    text = str(decision or "")
    return text.split("stop:", 1)[1] if text.startswith("stop:") else None


# ============================================================================
# C2-⑩ 编译配置哈希与幂等键（域分隔；两个 KNOB 参与）
# ============================================================================


def build_compiler_config_hash(
    *,
    pipeline_version: str | None,
    model_snapshot: Mapping[str, Any] | None,
    prompt_snapshot: Mapping[str, Any] | None,
    settings: Mapping[str, Any] | None,
    skill_snapshot: Sequence[Mapping[str, Any]] | None,
    validation_plan_digest: str | None = None,
) -> str:
    """编译器配置哈希（**不含** api_key、**不含** feature flags、**不含**提示词正文）。

    ``settings`` 必须由调用方只传 :data:`COMPILER_SETTING_KEYS` 四个 KNOB
    （改预算 / 改置信度阈值 / 改去重预算与单批对数 ⇒ 换幂等键，
    绝不命中用旧预算编译的缓存 run）。
    """

    model = model_snapshot if isinstance(model_snapshot, Mapping) else {}
    prompts = prompt_snapshot if isinstance(prompt_snapshot, Mapping) else {}
    templates = prompts.get("templates")
    templates = templates if isinstance(templates, Mapping) else {}

    def _template_digest(key: str) -> Any:
        entry = templates.get(key)
        if isinstance(entry, Mapping):
            return entry.get("sha256")
        return entry if isinstance(entry, str) else None

    knobs = settings if isinstance(settings, Mapping) else {}
    payload = {
        "v": COMPILER_IDEMPOTENCY_VERSION,
        "compiler": COMPILER_IDEMPOTENCY_DOMAIN,
        "pipeline_version": str(pipeline_version or ""),
        "model": {
            key: model.get(key)
            for key in (
                "client",
                "model",
                "base_url_host",
                "temperature",
                "max_tokens",
                "disable_thinking",
                "response_format",
            )
        },
        "prompts": {
            key: {"sha256": _template_digest(key)} for key in COMPILER_PROMPT_KEYS
        },
        "settings": {key: knobs.get(key) for key in COMPILER_SETTING_KEYS},
        # E2.4：字段校验计划摘要（None = 本次编译没有声明式字段校验）
        "field_validation": {"plan_digest": validation_plan_digest},
        "skills": [
            {
                "id": str(item.get("id") or ""),
                "name": str(item.get("name") or ""),
                "priority": item.get("priority"),
                "is_builtin": bool(item.get("is_builtin")),
                "scenario": item.get("scenario"),
                "content_sha256": item.get("content_sha256"),
            }
            for item in (skill_snapshot or [])
            if isinstance(item, Mapping)
        ],
    }
    return _digest(payload)


def compute_compiler_idempotency_key(
    *,
    tenant_id: uuid.UUID | str,
    rule_set_id: uuid.UUID | str,
    content_hash: str,
    compiler_config_hash: str,
) -> str:
    """幂等键：``域名 + tenant + rule_set + 材料哈希 + 编译配置哈希``（Q4 域分隔）。"""

    payload = {
        "v": COMPILER_IDEMPOTENCY_VERSION,
        "compiler": COMPILER_IDEMPOTENCY_DOMAIN,
        "tenant_id": str(tenant_id),
        "rule_set_id": str(rule_set_id),
        "source_hash": str(content_hash or ""),
        "compiler_config_hash": str(compiler_config_hash or ""),
    }
    return _digest(payload)


def _clamp_int(value: Any, *, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def _clamp_float(value: Any, *, default: float, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    if number != number:  # NaN 一律回落默认值（绝不把 NaN 写进配置哈希）
        number = default
    return max(low, min(high, number))


def normalize_settings(values: Mapping[str, Any] | None) -> dict[str, Any]:
    """把设置读值归一为"只含 :data:`COMPILER_SETTING_KEYS` 各 KNOB"的映射。

    缺失回落默认值、越界夹回区间；**绝不带自由文本**（提示词正文由模板快照单独哈希）。
    """

    raw = values if isinstance(values, Mapping) else {}
    min_confidence = raw.get(MIN_CONFIDENCE_KNOB, DEFAULT_MIN_CONFIDENCE)
    try:
        min_confidence = float(min_confidence)
    except (TypeError, ValueError):
        min_confidence = DEFAULT_MIN_CONFIDENCE
    min_confidence = max(0.0, min(1.0, min_confidence))
    rounds = raw.get(REPAIR_MAX_ROUNDS_KNOB, DEFAULT_REPAIR_MAX_ROUNDS)
    try:
        rounds = int(rounds)
    except (TypeError, ValueError):
        rounds = DEFAULT_REPAIR_MAX_ROUNDS
    rounds = max(0, min(MAX_REPAIR_ROUNDS, rounds))
    return {
        MIN_CONFIDENCE_KNOB: min_confidence,
        REPAIR_MAX_ROUNDS_KNOB: rounds,
        DEDUP_MAX_CANDIDATE_PAIRS_KNOB: _clamp_int(
            raw.get(DEDUP_MAX_CANDIDATE_PAIRS_KNOB, DEFAULT_DEDUP_MAX_CANDIDATE_PAIRS),
            default=DEFAULT_DEDUP_MAX_CANDIDATE_PAIRS,
            low=DEDUP_MAX_CANDIDATE_PAIRS_MIN,
            high=DEDUP_MAX_CANDIDATE_PAIRS_MAX,
        ),
        DEDUP_PAIRS_PER_CALL_KNOB: _clamp_int(
            raw.get(DEDUP_PAIRS_PER_CALL_KNOB, DEFAULT_DEDUP_PAIRS_PER_CALL),
            default=DEFAULT_DEDUP_PAIRS_PER_CALL,
            low=DEDUP_PAIRS_PER_CALL_MIN,
            high=DEDUP_PAIRS_PER_CALL_MAX,
        ),
        ONTOLOGY_AUTO_MATCH_THRESHOLD_KNOB: _clamp_float(
            raw.get(
                ONTOLOGY_AUTO_MATCH_THRESHOLD_KNOB,
                DEFAULT_ONTOLOGY_AUTO_MATCH_THRESHOLD,
            ),
            default=DEFAULT_ONTOLOGY_AUTO_MATCH_THRESHOLD,
            low=ONTOLOGY_AUTO_MATCH_THRESHOLD_MIN,
            high=ONTOLOGY_AUTO_MATCH_THRESHOLD_MAX,
        ),
        ONTOLOGY_RECALL_FLOOR_KNOB: _clamp_float(
            raw.get(ONTOLOGY_RECALL_FLOOR_KNOB, DEFAULT_ONTOLOGY_RECALL_FLOOR),
            default=DEFAULT_ONTOLOGY_RECALL_FLOOR,
            low=ONTOLOGY_RECALL_FLOOR_MIN,
            high=ONTOLOGY_RECALL_FLOOR_MAX,
        ),
        ONTOLOGY_RECALL_TOP_K_KNOB: _clamp_int(
            raw.get(ONTOLOGY_RECALL_TOP_K_KNOB, DEFAULT_ONTOLOGY_RECALL_TOP_K),
            default=DEFAULT_ONTOLOGY_RECALL_TOP_K,
            low=ONTOLOGY_RECALL_TOP_K_MIN,
            high=ONTOLOGY_RECALL_TOP_K_MAX,
        ),
        ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS_KNOB: _clamp_int(
            raw.get(
                ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS_KNOB,
                DEFAULT_ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS,
            ),
            default=DEFAULT_ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS,
            low=ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS_MIN,
            high=ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS_MAX,
        ),
    }


def ontology_auto_match_threshold_from(settings: Mapping[str, Any] | None) -> float:
    return float(normalize_settings(settings)[ONTOLOGY_AUTO_MATCH_THRESHOLD_KNOB])


def ontology_recall_floor_from(settings: Mapping[str, Any] | None) -> float:
    return float(normalize_settings(settings)[ONTOLOGY_RECALL_FLOOR_KNOB])


def ontology_recall_top_k_from(settings: Mapping[str, Any] | None) -> int:
    return int(normalize_settings(settings)[ONTOLOGY_RECALL_TOP_K_KNOB])


def ontology_promote_after_from(settings: Mapping[str, Any] | None) -> int:
    return int(normalize_settings(settings)[ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS_KNOB])


def dedup_max_candidate_pairs_from(settings: Mapping[str, Any] | None) -> int:
    return int(normalize_settings(settings)[DEDUP_MAX_CANDIDATE_PAIRS_KNOB])


def dedup_pairs_per_call_from(settings: Mapping[str, Any] | None) -> int:
    return int(normalize_settings(settings)[DEDUP_PAIRS_PER_CALL_KNOB])


def min_confidence_from(settings: Mapping[str, Any] | None) -> float:
    return float(normalize_settings(settings)[MIN_CONFIDENCE_KNOB])


def repair_max_rounds_from(settings: Mapping[str, Any] | None) -> int:
    return int(normalize_settings(settings)[REPAIR_MAX_ROUNDS_KNOB])


def stage_status(*, error_code: str | None, degraded: bool = False, skipped: bool = False) -> str:
    """阶段状态判定：``skipped`` > ``failed`` > ``degraded`` > ``ok``。"""

    if skipped:
        return "skipped"
    if error_code:
        return "failed"
    return "degraded" if degraded else "ok"


def source_refs_from_clause_refs(refs: Iterable[Any]) -> tuple[dict[str, Any], ...]:
    """条款块引用 → AST ``source_refs``（白名单过滤；``source_key`` 结构上不可能出现）。

    接受 :class:`app.schemas.rule_clause.ClauseBlockRef`（有 ``to_ast_source_ref``）
    或等价映射；同一 ``source#block`` 只保留一次（保序）。
    """

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for ref in refs or ():
        if hasattr(ref, "to_ast_source_ref"):
            payload = dict(ref.to_ast_source_ref())
        elif isinstance(ref, Mapping):
            payload = {key: ref[key] for key in COMPILER_SOURCE_REF_KEYS if key in ref}
        else:
            continue
        key = _ref_key(payload)
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        if not payload:
            continue
        out.append(payload)
    return tuple(out)


def default_atomic_id(*, clause_id: str | None, candidate_no: int, repair_round: int = 0) -> str:
    """确定性 ``atomic_id``（**不参与哈希**，只做人读定位）。

    ``clause_id`` 已是 ``atomic.*`` 时直接沿用（黄金集锚点），否则加前缀；
    自修复子候选追加 ``.r{round}`` 以免同 run 内两条候选重名。
    """

    base = str(clause_id or "").strip() or f"c{candidate_no}"
    atomic_id = base if base.startswith("atomic.") else f"atomic.{base}"
    if repair_round:
        atomic_id = f"{atomic_id}.r{int(repair_round)}"
    return atomic_id


def failing_codes(report: Any, *, refs: Any = None) -> frozenset[str]:
    """批次校验报告 → 涉及候选（或全批）的错误码集合（自修复停止判据的输入之一）。"""

    codes: set[str] = set()
    for index, issue in _collect_issues(report):
        if str(getattr(issue, "severity", "error")) != "error":
            continue
        if refs is None or _coerce_refs(refs).by_index(index) is not None:
            codes.add(str(getattr(issue, "rule_id", "") or ""))
    codes.discard("")
    return frozenset(codes)


def failing_error_count(report: Any) -> int:
    """批次校验报告的错误条数（与 ``BatchValidationReport.errors`` 同口径）。"""

    errors = getattr(report, "errors", None)
    if isinstance(errors, int):
        return int(errors)
    return sum(
        1
        for _, issue in _collect_issues(report)
        if str(getattr(issue, "severity", "error")) == "error"
    )


def batch_signature(*, asts: Iterable[Mapping[str, Any]], candidate_nos: Iterable[int]) -> str:
    """失败集合的**结构签名**（回环判据）：排序后的 ``ast_fingerprint`` 集合摘要。

    ``candidate_nos`` 只用于对齐入参、**不进签名**：自修复会给子候选换新序号，
    但"结构回到已见过的状态"必须仍能被判为回环（Q3 的第 3 条停止判据）。
    """

    pairs = list(zip(list(candidate_nos), list(asts)))
    payload = sorted(
        ast_fingerprint(ast) for _no, ast in pairs if isinstance(ast, Mapping)
    )
    return _digest(payload)


__all__ = [
    # 常量
    "AST_SCHEMA_VERSION",
    "COMPILER_TASK_ID",
    "COMPILER_STAGES",
    "ONTOLOGY_STAGE",
    "STAGE_STATUSES",
    "CRITIC_DIMENSIONS",
    "CRITIC_VERDICTS",
    "CONFIDENCE_WEIGHTS",
    "CONFIDENCE_PARTIAL_CAP",
    "CONFIDENCE_FORMULA_VERSION",
    "DEFAULT_MIN_CONFIDENCE",
    "DEFAULT_REPAIR_MAX_ROUNDS",
    "MAX_REPAIR_ROUNDS",
    "MIN_CONFIDENCE_KNOB",
    "REPAIR_MAX_ROUNDS_KNOB",
    "COMPILER_SETTING_KEYS",
    "DEFAULT_ONTOLOGY_AUTO_MATCH_THRESHOLD",
    "DEFAULT_ONTOLOGY_RECALL_FLOOR",
    "DEFAULT_ONTOLOGY_RECALL_TOP_K",
    "DEFAULT_ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS",
    "ONTOLOGY_AUTO_MATCH_THRESHOLD_KNOB",
    "ONTOLOGY_RECALL_FLOOR_KNOB",
    "ONTOLOGY_RECALL_TOP_K_KNOB",
    "ONTOLOGY_RECALL_TOP_K_MAX",
    "ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS_KNOB",
    "COMPILER_PIPELINE_VERSION",
    "COMPILER_IDEMPOTENCY_VERSION",
    "COMPILER_IDEMPOTENCY_DOMAIN",
    "COMPILER_MODE_KEY",
    "LLM_ERROR_CODES",
    "FINDING_SEVERITIES",
    "PARSER_BATCH_CLAUSES",
    "CRITIC_BATCH_CANDIDATES",
    "REPAIR_BATCH_CANDIDATES",
    "VALIDATOR_FINDING_TYPES",
    "VALIDATOR_WARNING_TYPES",
    "VALIDATOR_ERROR_DEFAULT_TYPE",
    "VALIDATOR_WARNING_DEFAULT_TYPE",
    "VALIDATOR_BLOCKING_WARNINGS",
    "CRITIC_DIMENSION_TYPES",
    "CRITIC_DIMENSION_DEFAULT_TYPE",
    "REPAIR_ACCEPT",
    "REPAIR_RETRY",
    "REPAIR_BUDGET_EXHAUSTED",
    "REPAIR_NO_PROGRESS",
    "REPAIR_LOOP_DETECTED",
    "REPAIR_LLM_FAILED",
    "REPAIR_FAILED",
    "CANDIDATE_ESCALATION_REASONS",
    "LOW_CONFIDENCE_REASON",
    "HUMAN_DECISION_REASON",
    "LOW_CONFIDENCE_CODE",
    "COVERAGE_GATE_CODE",
    "COVERAGE_GATE_TYPE",
    "CRITIC_UNAVAILABLE_CODE",
    "CANDIDATE_OMITTED_CODE",
    "GROUP_SINGLE_MEMBER_CODE",
    "GROUP_THRESHOLD_CODE",
    "COMPILER_PROMPT_KEYS",
    "COMPILER_SOURCE_REF_KEYS",
    "PARSER_STAGE",
    "SEMANTIC_DEDUP_STAGE",
    "MAX_DEDUP_PAGES",
    "DEDUP_VERDICTS",
    "DedupVerdictSpec",
    "DedupResponse",
    "DEDUP_MAX_CANDIDATE_PAIRS_KNOB",
    "DEDUP_PAIRS_PER_CALL_KNOB",
    "DEFAULT_DEDUP_MAX_CANDIDATE_PAIRS",
    "DEFAULT_DEDUP_PAIRS_PER_CALL",
    "dedup_max_candidate_pairs_from",
    "dedup_pairs_per_call_from",
    # 模式
    "ModeResolution",
    "resolve_compiler_mode",
    # 数据结构
    "StageRecord",
    "ConfidenceBreakdown",
    "CandidateRef",
    "FindingRefs",
    "RuleGroupDraft",
    "GroupConsistencyIssue",
    "FindingDraft",
    "ParserOutput",
    "CandidateDraft",
    "SplitterOutput",
    "CriticOutput",
    "RepairOutcome",
    # 响应模型
    "CompilerSideSpec",
    "CompilerNeedSpec",
    "CompilerToleranceSpec",
    "CompilerRuleSpec",
    "ParserResponse",
    "SplitterResponse",
    "CriticVerdictSpec",
    "CriticResponse",
    "RepairItemSpec",
    "RepairResponse",
    "COMPILER_RESPONSE_MODELS",
    # 纯函数
    "clamp01",
    "digest_payload",
    "ast_fingerprint",
    "compute_validator_pass",
    "compute_critic_agreement",
    "compute_source_coverage_component",
    "compute_stability",
    "calibrate_confidence",
    "findings_from_validator_report",
    "findings_from_critic_output",
    "findings_from_repair_outcome",
    "findings_from_llm_failure",
    "findings_from_coverage_gate",
    "findings_from_confidence",
    "gate_allows_candidates",
    "group_drafts_from_candidates",
    "check_group_consistency",
    "decision_after_repair",
    "stop_reason",
    "build_compiler_config_hash",
    "compute_compiler_idempotency_key",
    "normalize_settings",
    "min_confidence_from",
    "ontology_auto_match_threshold_from",
    "ontology_recall_floor_from",
    "ontology_recall_top_k_from",
    "ontology_promote_after_from",
    "repair_max_rounds_from",
    "stage_status",
    "source_refs_from_clause_refs",
    "default_atomic_id",
    "failing_codes",
    "failing_error_count",
    "batch_signature",
    "batch_index_from_path",
]
