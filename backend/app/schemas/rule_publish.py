# -*- coding: utf-8 -*-
"""Task E2.7 / C4：发布与版本 API 的**入参 / 出参契约**（纯 pydantic，零业务逻辑）。

只做三件事：

1. 形状校验（非法请求体 ⇒ FastAPI 422）；
2. 词表校验（``action`` / ``gate_scope`` 等闭集，非法值 ⇒ 422）；
3. 序列化默认值（新增字段一律带默认值 ⇒ 老客户端零破坏，§G）。

业务判定全部在 :mod:`app.services.rule_publish_service` 与
:mod:`app.services.rule_lifecycle_service`；本模块**不**做任何"该不该发布"的判断。
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..models.rule_lifecycle import REASON_CODE_PATTERN_TEXT
from ..rule_ir.schema import OBLIGATIONS
from ..services.rule_lifecycle_service import GATE_SCOPES
from .rule_lifecycle import RESOLUTION_DECISION_ACTIONS

__all__ = [
    "CompilationCreateRequest",
    "CompilationCreateResponse",
    "CompilationDetailResponse",
    "CompilationStageOut",
    "CoverageOut",
    "FindingListResponse",
    "FindingBulkResolveRequest",
    "FindingBulkResolveResponse",
    "FindingOut",
    "FindingResolveRequest",
    "FindingResolveResponse",
    "InvariantViolationOut",
    "PublishInvariantsOut",
    "PublishRequest",
    "PublishResponse",
    "RevalidateRequest",
    "RevalidateResponse",
    "RuleSetVersionItemOut",
    "RuleSetVersionListResponse",
    "RuleSetVersionOut",
    "ShadowPublishResponse",
    "VersionDiffResponse",
    "VersionDiffSide",
]

_STRICT = ConfigDict(extra="forbid")

_REASON_CODE_RE = re.compile(REASON_CODE_PATTERN_TEXT)

#: 处置动作闭集（``waive`` / ``undo`` 由各自入口负责，不经本端点）。
RESOLVE_ACTIONS: tuple[str, ...] = RESOLUTION_DECISION_ACTIONS

#: 分页上限（§Q5：``limit≤200`` / ``≤100`` / ``≤500``）。
MAX_FINDINGS_PAGE = 200
MAX_VERSIONS_PAGE = 100
MAX_DIFF_ITEMS = 500
MAX_GATE_FINDING_IDS = 50


def _one_of(field: str, value: str, vocabulary: tuple[str, ...]) -> str:
    if value not in vocabulary:
        raise ValueError(f"{field} 必须是 {list(vocabulary)} 之一，实际 {value!r}")
    return value


# ============================================================================
# ① 编译运行
# ============================================================================


class CompilationCreateRequest(BaseModel):
    """``POST /api/rule-sets/{id}/compilations`` 的请求体。"""

    model_config = _STRICT

    source_artifact_id: str | None = Field(default=None, max_length=64)
    skill_ids: list[str] = Field(default_factory=list, max_length=64)
    scenario: str | None = Field(default=None, max_length=64)
    force: bool = False

    @field_validator("skill_ids")
    @classmethod
    def _skill_ids(cls, value: list[str]) -> list[str]:
        return [str(item) for item in value]


class CompilationCreateResponse(BaseModel):
    """受理结果：``state`` 是**响应时点** run 的真实状态（``parsing`` 起，随后由后台线程推进）。"""

    run_id: str
    state: str = "parsing"
    duplicate: bool = False


class CompilationStageOut(BaseModel):
    id: str
    stage: str
    attempt: int
    status: str
    candidate_id: str | None = None
    reason_code: str | None = None
    input_digest: str | None = None
    output_digest: str | None = None
    llm_calls: int = 0
    duration_ms: int = 0
    payload: dict = {}
    created_at: str | None = None


class CoverageOut(BaseModel):
    """来源覆盖（来自最新批级 ``parser`` 阶段行 payload）。"""

    available: bool = False
    source: str | None = None
    blocks_total: int = 0
    blocks_covered: int = 0
    ratio: float = 0.0
    gate_passed: bool = False
    gate_reason: str | None = None
    run_failed: bool = False
    clause_map_status: str | None = None


class CompilationDetailResponse(BaseModel):
    run: dict
    stages: list[CompilationStageOut] = []
    candidates: dict = {}
    coverage: CoverageOut = CoverageOut()
    flags_snapshot: dict = {}
    findings: dict = {}


# ============================================================================
# ② Finding 列表 / 处置
# ============================================================================


class FindingOut(BaseModel):
    id: str
    type: str
    severity: str
    blocking: bool
    status: str
    reason_code: str
    target_kind: str
    target_ref: str
    candidate_id: str | None = None
    cluster_key: str | None = None
    impact: dict = {}
    reopen_count: int = 0
    attempt_count: int = 0
    created_at: str | None = None
    updated_at: str | None = None
    resolved_at: str | None = None


class FindingListResponse(BaseModel):
    items: list[FindingOut] = []
    next_cursor: str | None = None
    total: int = 0
    truncated: bool = False
    run_id: str | None = None
    rule_set_id: str | None = None
    facets: dict[str, dict[str, int]] = Field(default_factory=dict)


class FindingBulkResolveRequest(BaseModel):
    """规则现场批量处置；筛选条件只用于服务端重验与审计，不代替显式 ID。"""

    model_config = _STRICT

    finding_ids: list[str] = Field(min_length=1, max_length=200)
    action: Literal["accept_auto_fix", "reject"]
    filters: dict[str, str] = Field(default_factory=dict)

    @field_validator("finding_ids")
    @classmethod
    def _finding_ids(cls, value: list[str]) -> list[str]:
        normalized = list(dict.fromkeys(str(item).strip() for item in value if str(item).strip()))
        if not normalized:
            raise ValueError("finding_ids 不得为空")
        if len(normalized) != len(value):
            raise ValueError("finding_ids 不得包含空值或重复值")
        return normalized


class FindingBulkResolveResponse(BaseModel):
    rule_set_id: str
    run_id: str
    action: str
    resolved: int
    finding_ids: list[str] = Field(default_factory=list)


class FindingResolveRequest(BaseModel):
    """人工/LLM 处置：**只给结论与理由**，AST 补丁进 ``patch``（审计只留哈希）。"""

    model_config = _STRICT

    action: str
    rationale: dict
    patch: dict = {}
    validation: dict = {}
    reason_code: str | None = Field(default=None, max_length=48)
    resolver_id: str | None = Field(default=None, max_length=128)

    @field_validator("action")
    @classmethod
    def _action(cls, value: str) -> str:
        return _one_of("action", value, RESOLVE_ACTIONS)

    @field_validator("reason_code")
    @classmethod
    def _reason_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not _REASON_CODE_RE.fullmatch(str(value)):
            raise ValueError(f"reason_code 必须匹配 {REASON_CODE_PATTERN_TEXT}")
        return str(value)


class FindingResolveResponse(BaseModel):
    finding_id: str
    status: str
    action: str
    resolution_id: str
    reason_code: str | None = None


# ============================================================================
# ③ revalidate
# ============================================================================


class RevalidateRequest(BaseModel):
    model_config = _STRICT

    force: bool = False


class RevalidateResponse(BaseModel):
    run_id: str
    attempt: int
    stages: list[CompilationStageOut] = []
    revalidated_at: str
    status: str
    checked_candidates: int = 0
    errors: int = 0
    warnings: int = 0
    #: 字段校验结论（本次**未**重算，按上一 attempt 结转；``None`` = 本次没有该结论）。
    #: **结转结论会被发布门当作本次结论使用**（不变量⑨），因此必须随响应可见。
    field_validation_status: str | None = None
    #: 结转来源 attempt（``None`` = 无结转或本次无结论）。
    field_validation_carried_from: int | None = None
    #: 本次**未**重跑的确定性层（如实上报，绝不静默；见路由文档）。
    not_rerun: list[str] = []
    notes: list[str] = []


# ============================================================================
# ④ 发布
# ============================================================================


class PublishRequest(BaseModel):
    model_config = _STRICT

    label: str | None = Field(default=None, max_length=64)
    gate_scope: str = "run_only"

    @field_validator("gate_scope")
    @classmethod
    def _gate_scope(cls, value: str) -> str:
        return _one_of("gate_scope", value, GATE_SCOPES)


class InvariantViolationOut(BaseModel):
    invariant: str
    code: str
    details: dict = {}


class PublishInvariantsOut(BaseModel):
    passed: bool
    checked: list[str] = []
    violations: list[InvariantViolationOut] = []
    warnings: list[dict] = []
    gate: dict | None = None


class ShadowPublishResponse(BaseModel):
    """``rules.publish_v2_mode=shadow`` 的只读结论（**不写版本、不投影**）。"""

    shadow: bool = True
    run_id: str
    rule_set_id: str
    would_publish: bool = False
    violations: list[InvariantViolationOut] = []
    warnings: list[dict] = []
    checked: list[str] = []
    #: 影子档没有版本 ⇒ 没有可投影的事实（恒 ``skipped`` 且零 Neo4j 调用）；
    #: 字段与 :class:`PublishResponse` 同名同形，客户端只需一套分支。
    shadow_projection: dict = {}


class PublishResponse(BaseModel):
    version_id: str
    version_no: int
    status: str
    content_hash: str
    item_total: int
    label: str | None = None
    superseded_version_ids: list[str] = []
    projection: dict = {}
    #: 发布后不变量的**逐条**证据（``preflight`` / ``snapshot`` 两段）。用 dict 直通，
    #: 以免 pydantic 把新增的取证字段静默丢掉（契约只保证 ``passed``）。
    invariants: dict = {}
    counts: dict = {}
    #: E3.1 / C6 的 **post-commit 影子投影**结果（在 ``db.commit()`` **之后**做，
    #: 外部 I/O 失败只 warning，绝不影响发布结果）：``{status, reason_code?, graph_id?,
    #: node_count?, edge_count?, plan_count?, projection_hash?}``。默认空 dict =
    #: "本次没有执行影子投影"（老客户端不感知）；``status ∈ {projected, skipped, failed}``。
    shadow_projection: dict = {}


class RuleSetVersionItemOut(BaseModel):
    ordinal: int
    kind: Literal["rule", "group"]
    enabled: bool = True
    revision_id: str | None = None
    group_id: str | None = None
    ast_summary: dict = {}


class RuleSetVersionOut(BaseModel):
    id: str
    rule_set_id: str
    version_no: int
    status: str
    source: str
    label: str | None = None
    content_hash: str
    schema_version: str = "2.0"
    parent_version_id: str | None = None
    publish_run_id: str | None = None
    published_at: str | None = None
    published_by: str | None = None
    superseded_at: str | None = None
    superseded_by_version_id: str | None = None
    stats: dict = {}
    created_at: str | None = None
    items: list[RuleSetVersionItemOut] = []
    projection_drift: dict | None = None


class RuleSetVersionListResponse(BaseModel):
    items: list[RuleSetVersionOut] = []
    next_cursor: str | None = None
    total: int = 0


class VersionDiffSide(BaseModel):
    version_id: str
    version_no: int
    content_hash: str
    status: str


class VersionDiffResponse(BaseModel):
    base: VersionDiffSide
    target: VersionDiffSide
    content_hash_equal: bool = False
    items: dict = {}
    revisions: dict = {}
    truncated: bool = False


# ============================================================================
# E3.2 / C2–C3、C6：版本化图谱（投影台账 / reconcile / plan-census）
# ============================================================================


class GraphProjectionOut(BaseModel):
    """一行投影台账事实（``rule_graph_projections`` 的对外投影）。"""

    projection_id: str | None = None
    graph_id: str | None = None
    version_id: str | None = None
    projector_version: str | None = None
    status: str | None = None  # projected / failed / skipped
    attempt: int = 0
    node_count: int = 0
    edge_count: int = 0
    plan_count: int = 0
    compat_edge_count: int = 0
    plan_set_hash: str | None = None
    projection_hash: str | None = None
    projection_fingerprint: str | None = None
    reason_code: str | None = None
    last_error: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


class VersionGraphStatusOut(BaseModel):
    """``GET /api/rule-set-versions/{id}/graph``（版本图的读侧事实）。"""

    version_id: str
    version_no: int
    version_status: str
    rule_set_id: str
    graph_id: str
    graph_read_only: bool = True
    projector_version: str
    projection: GraphProjectionOut | None = None
    #: 读侧解析结果（开关四态 / 回退 / 原因码）；不可解析时为空 dict
    resolution: dict = {}


class GraphReconcileOut(BaseModel):
    """``POST /api/rule-set-versions/{id}/graph/reconcile``（Q3 判据 + 修复报告）。

    ``graph_consistent`` **只涵盖图侧三条**（``checks`` 里的 digest / counts /
    plan_set_hash）；台账判据另列 ``ledger_projected``（写侧事实）。四条判据不是四个
    独立维度：``counts_equal`` 是 ``digest_equal`` 的严格弱化。
    """

    version_id: str
    graph_id: str
    dry_run: bool = True
    graph_consistent: bool = False
    ledger_projected: bool = False
    repaired: bool = False
    reason_code: str | None = None
    checks: dict = {}
    expected_digest: str = ""
    actual: dict = {}
    actual_after: dict | None = None
    missing_nodes: list[str] = []
    extra_nodes: list[str] = []
    missing_edges: list[list[str]] = []
    extra_edges: list[list[str]] = []
    expected_node_count: int = 0
    expected_edge_count: int = 0
    expected_compat_edge_count: int = 0
    plan_set_hash_stored: str | None = None
    plan_set_hash_recomputed: str | None = None
    plan_set_hash_matches: bool = False
    ledger_status: str | None = None
    ledger_attempt: int | None = None
    warnings: list[str] = []


class PlanCensusOut(BaseModel):
    """``GET /api/rule-set-versions/{id}/plan-census``（R10：E3.4 只做搬运）。

    ``legacy_incompatible`` 是**显式不兼容清单**：计划在旧图谱引擎里不可表达的逐条事实，
    E3.4 用它把"少审"从门禁分母里显式扣除，而不是藏起来。
    """

    version_id: str
    plan_total: int = 0
    plan_set_hash_recomputed: str | None = None
    plan_set_hash_stored: str | None = None
    plan_set_hash_matches: bool = False
    census: dict = {}
    legacy_incompatible: list[dict] = []
    legacy_incompatible_total: int = 0
    compat_edge_total: int = 0


# ============================================================================
# ⑪ E3.4：双图 shadow 对比与切换门禁
# ============================================================================


class ProjectionCompareOut(BaseModel):
    """``GET/POST /api/rule-set-versions/{id}/projection-compare``。

    ``stored=false`` 表示**还没有落库结论**（先 POST 一次）；此时 ``gate_status`` 一律
    ``insufficient_data``——门禁只认 ``passed``，**不放行**。
    """

    version_id: str
    stored: bool = False
    comparison_id: str | None = None
    gate_status: str = "insufficient_data"
    reason_code: str | None = None
    reason_codes: list[str] = []
    boundary: str | None = None
    manifest_digest: str | None = None
    report_hash: str | None = None
    summary: dict = {}
    report: dict | None = None


class ProjectionComparisonConfirmationRequest(BaseModel):
    """人工确认（E1.2 Resolution 决策词表；结论**落数据**，不是备注）。"""

    diff_id: str = Field(min_length=1, max_length=64)
    decision: str = Field(min_length=1, max_length=32)
    reason_code: str = Field(default="manual_review", min_length=1, max_length=48)
    rationale: str = Field(default="", max_length=1000)
    evidence_refs: list[dict] = Field(default_factory=list)

    @field_validator("decision")
    @classmethod
    def _decision_in_vocabulary(cls, value: str) -> str:
        decision = (value or "").strip()
        if decision not in RESOLUTION_DECISION_ACTIONS:
            raise ValueError(
                f"decision 必须落在 E1.2 决策词表 {list(RESOLUTION_DECISION_ACTIONS)} 内"
            )
        return decision

    @field_validator("reason_code")
    @classmethod
    def _reason_code_shape(cls, value: str) -> str:
        text = (value or "").strip()
        if not REASON_CODE_PATTERN_TEXT:
            return text
        if not re.match(REASON_CODE_PATTERN_TEXT, text):
            raise ValueError("reason_code 形态非法")
        return text


class ProjectionComparisonConfirmationResponse(BaseModel):
    version_id: str
    comparison_id: str
    gate_status: str
    reason_codes: list[str] = []
    unexplained_diff_total: int = 0
    confirmations_total: int = 0
    report_hash: str | None = None
    report: dict | None = None


#: 词表再导出（测试对账用；真源在 models / services）。
PUBLISH_OBLIGATIONS = OBLIGATIONS
