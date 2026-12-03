# -*- coding: utf-8 -*-
"""Task E2.7 / C4：**原子发布服务**（八条发布不变量 + 一次事务）。

职责（计划 §Q1–§Q4 的可执行版本）：

1. :func:`evaluate_publish_invariants` —— 发布**前**可机械判定的六条不变量（①②③④⑤ + 
   ``shadow_artifact_run`` / 组成员 / 重复身份）**只读**求值，返回
   :class:`InvariantReport`（逐条违例 = 一个 ``code`` + 八值 ``invariant`` 之一）；
2. :func:`publish_run` —— 一次发布 = **一个数据库事务**（事务归路由，本服务只 ``flush``、
   **永不 commit**）：预检 → 规则集行锁 → 叶子候选 → identity/revision/group 建行 →
   draft 版本 + 成员 → ``content_hash`` 定稿 → 版本 stats → 门禁 → 两步法发布 →
   **兼容投影** → 快照断言；
3. :func:`assert_version_snapshot` —— 发布**后**的两条不变量（⑥ 事务快照与哈希、
   ⑧ 投影行的来源标记），失败即抛 :class:`VersionSnapshotMismatch`（整个事务回滚）。

边界与硬约束（逐条对应任务书的"特别容易踩的坑"）：

- **只 flush、绝不 commit**：``db.commit`` 在本模块出现即为缺陷（AST 扫描用例钉住）；
- ``content_hash`` 与版本 ``stats`` 都在 ``draft → publishing`` **之前**定稿
  （``published`` 之后守卫与触发器都会拒改）；
- ``metadata.execution_route`` / ``metadata.published_from`` 在**建 ``RuleRevision`` 之前**
  注入 AST：``metadata`` 在 :data:`~app.rule_ir.schema.UNHASHED_AST_FIELDS` ⇒ 内容哈希不变，
  且不可变表只 INSERT、永不需要事后 UPDATE；
- 不可变表（``rule_revisions`` / ``rule_group_revisions`` / ``rule_group_revision_items``）
  **只 INSERT**；回滚走 ROLLBACK，不触发不可变触发器，因此**不需要**
  ``rule_lifecycle_maintenance``；
- **投影失败 = 整个发布回滚**（:class:`ProjectionFailed`），不做 degraded；
- ``rule_no`` 只走 :func:`~app.services.rule_service.allocate_rule_no`；
- **发布只认叶子候选**（``parent_candidate_id`` 无子 且 ``status='accepted'``）；
- 四态开关（off / shadow / canary / on）由调用方（路由）解析成 ``mode`` 传入：
  ``off`` ⇒ :class:`PublishDisabled`（路由 503，零写入）；``shadow`` ⇒ 只跑预检 + 门禁并
  返回 :class:`ShadowPublishOutcome`（**不写版本、不投影**）。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, aliased

from ..models.execution_plan import (
    COMPILER_VERSION as PLAN_COMPILER_VERSION,
    PLAN_SCHEMA_VERSION,
    RuleExecutionPlan,
)
from ..rule_ir import canonical_json
from ..models.rule_lifecycle import (
    CandidateRuleRevision,
    RuleCompilationRun,
    RuleCompilationStage,
    RuleFinding,
    RuleGroupRevision,
    RuleGroupRevisionItem,
    RuleIdentity,
    RuleRevision,
    RuleSetVersion,
    RuleSetVersionItem,
    RuleSourceArtifact,
)
from ..rule_ir.schema import EXECUTION_HINTS, GROUP_KIND_TO_LOGIC
from ..rule_ir.validators import validate_ast, validate_batch
from ..schemas.rule_lifecycle import FindingUpsertInput
from . import rule_projection as projection
from . import rule_service
from .rule_compiler import PLAN_CENSUS_PAYLOAD_KEY, plan_census_payload
from .rule_compiler_stages import PARSER_STAGE
from .rule_execution_compiler import (
    PLAN_HASHED_FIELDS,
    ExecutionPlan,
    compile_execution_plan,
)
from .rule_graph_projector import PlanRef, plan_ref_from_row
from .rule_lifecycle_hash import hash_canonical_ast
from .rule_candidate_disposition import (
    CandidateDispositionFacts,
    finalize_candidate_disposition,
)
from .rule_lifecycle_service import (
    GATE_SCOPES,
    ConcurrentStateChange,
    IllegalStateTransition,
    LifecycleEntityNotFound,
    LifecycleError,
    LifecycleValidationError,
    PublishGateResult,
    add_version_item,
    create_draft_version,
    evaluate_publish_gate,
    mark_ready_to_publish,
    publish_version,
    recompute_version_stats,
    refresh_version_content_hash,
    recompute_run_stats,
    transition_run as lcs_transition_run,
    upsert_finding,
)
from .rule_shadow_adapter import SHADOW_EXTRACTOR_VERSION, SHADOW_TASK_ID

__all__ = [
    "CODE_INVARIANT",
    "INVARIANT_CODES",
    "INVARIANT_NAMES",
    "PLAN_ALIAS_CODES",
    "PLAN_CENSUS_DRIFT_CODE",
    "PLAN_NOT_EXECUTABLE_CODE",
    "PLAN_STATS_KEYS",
    "REGISTRY_ONLY_CODES",
    "ROUTE_DOWNGRADED_CODE",
    "PUBLISH_EFFECTIVE_MODES",
    "InvariantReport",
    "InvariantViolation",
    "PlanCensusDrift",
    "PlanCompilationFailed",
    "ProjectionFailed",
    "PublishDisabled",
    "PublishError",
    "PublishMember",
    "PublishOutcome",
    "PublishPreflightFailed",
    "ShadowArtifactNotPublishable",
    "ShadowPublishOutcome",
    "VersionSnapshotMismatch",
    "REVALIDATE_NOT_RERUN",
    "RevalidateOutcome",
    "VersionDiffOutcome",
    "assert_version_snapshot",
    "diff_versions",
    "evaluate_publish_invariants",
    "latest_stage_payload",
    "member_plans",
    "plan_census_payload",
    "plan_refs_for_version",
    "plan_rows_for_version",
    "revalidate_run",
    "is_shadow_artifact",
    "shadow_artifact_run",
    "publish_run",
    "route_for_hint",
]

#: 发布开关的**生效**形态（``canary`` 已由 E0.3 的稳定分桶解析成 on/off，故不在此列）。
PUBLISH_EFFECTIVE_MODES: tuple[str, ...] = ("off", "shadow", "on")

#: 版本 ``stats`` 里的**计划事实**键（E3.1 / Q2b）：发布前定稿、发布后冻结。
#: 它们不是 ``recompute_version_stats`` 的列计数（那是成员行的函数），而是"这一版执行的
#: 是哪些计划"的版本级事实；``assert_version_snapshot`` 只对列计数比全集，对本组键
#: 逐键校验（见 :func:`_plan_fact_violations`）。
PLAN_STATS_KEYS: tuple[str, ...] = ("plan_set_hash", "plan_census")

#: M4：候选级处置事实不是成员行计数，但同样必须在发布前定稿并冻结。
CANDIDATE_DISPOSITION_STATS_KEYS: tuple[str, ...] = (
    "candidate_total",
    "candidate_enabled",
    "candidate_disabled",
    "coverage_ratio",
    "disabled_by_reason",
)

#: 计划编译失败（``non_executable``）⇒ 整个发布回滚。
#: 原因码是 ``e31_*`` 命名空间，与编译器 Finding 同一词表。
PLAN_NOT_EXECUTABLE_CODE: str = "e31_plan_not_executable"

#: run 侧 census 与发布侧 census 不等 ⇒ 整个发布回滚（**不容忍**：执行事实对不上）。
PLAN_CENSUS_DRIFT_CODE: str = "e31_plan_census_drift"

#: 计划路由与声明路由不一致时的**非阻塞** Finding 原因码（预检同时给 warning）。
ROUTE_DOWNGRADED_CODE: str = "e31_route_downgraded"

#: 八条不变量的**固定枚举**（API 契约里 ``violations[].invariant`` 的取值域）。
INVARIANT_NAMES: tuple[str, ...] = (
    "source_coverage",
    "blocking_findings",
    "ast_validation",
    "ontology_refs",
    "execution_route",
    "version_snapshot",
    "transaction_rollback",
    "compat_projection",
)

#: **可发出**违例码闭集（≤48 字符稳定 ASCII；测试锁定）。
#:
#: 语义边界：本元组是"服务**真的会发出**的 code 全集"，客户端可以据此穷举处理分支。
#: 别名（计划书里的同义写法）与"只登记不发出"的守卫码**不在**这里，见
#: :data:`PLAN_ALIAS_CODES` / :data:`REGISTRY_ONLY_CODES`。
#:
#: 与计划 §Q2 的差异（如实登记，不静默）：
#:
#: - 计划列的 ``ontology_collision_escalated`` 是 E2.6 常量 ``ontology_ref_escalated`` 的
#:   同义写法（§Q11-⑬ 要求"原样搬运"E2.6 的三个 code，故**实际发出**的是后者）；
#:   前者只作别名登记，不发出；
#: - 新增三个 waiver 码（``waiver_missing_resolution`` / ``waiver_expired`` /
#:   ``waiver_not_applicable``）：它们是 ``evaluate_publish_gate`` 的**真实**输出，
#:   丢掉就等于把"豁免失效"从 API 契约里抹掉；
#: - 新增 ``no_publishable_candidates``（无叶子候选）与 ``duplicate_identity_in_batch``
#:   （同批次 ``atomic_id`` 撞车），它们是发布入口的确定性拒绝理由（§Q1 步骤 3 / R2）。
INVARIANT_CODES: tuple[str, ...] = (
    # ① source coverage
    "source_coverage_gate_failed",
    "source_uncovered_finding_open",
    # ② blocking findings（含语义去重未完成与豁免核验）
    "open_blocking_finding",
    "semantic_dedup_incomplete",
    "waiver_missing_resolution",
    "waiver_expired",
    "waiver_not_applicable",
    # ③ AST validation
    "ast_validation_failed",
    "requires_recompile",
    "legacy_uncompiled_member",
    "field_validation_degraded",
    # ④ ontology refs
    "ontology_ref_unresolved",
    "ontology_ref_provisional_deterministic",
    "ontology_ref_escalated",
    # ⑤ execution route
    "execution_route_missing",
    # ⑥ version snapshot
    "version_has_no_items",
    "no_publishable_candidates",
    "duplicate_identity_in_batch",
    "group_membership_invalid",
    "content_hash_mismatch",
    "version_snapshot_mismatch",
    # ⑧ compat projection
    "projection_failed",
    # E1.3 ⑭：影子材料所属 run 不得发布
    "shadow_artifact_run",
)

#: 计划书里的写法 → 实际发出的 code（只登记、不发出；两者语义等价）。
PLAN_ALIAS_CODES: Mapping[str, str] = {
    "ontology_collision_escalated": "ontology_ref_escalated",
}

#: **只登记不发出**的守卫码：它们对应的不变量由"行为"证明而不是由某条违例证明
#: （⑦ 事务回滚 = 失败后零新行，见 ``test_invariant_rollback_leaves_zero_new_rows``）。
#: 客户端不应对它们做穷举分支。
REGISTRY_ONLY_CODES: tuple[str, ...] = ("rollback_incomplete",)

#: 违例码 → 八条不变量之一（机械映射，测试逐条锁定；键集与 :data:`INVARIANT_CODES` 相等）。
CODE_INVARIANT: Mapping[str, str] = {
    "source_coverage_gate_failed": "source_coverage",
    "source_uncovered_finding_open": "source_coverage",
    "shadow_artifact_run": "source_coverage",
    "open_blocking_finding": "blocking_findings",
    "semantic_dedup_incomplete": "blocking_findings",
    "waiver_missing_resolution": "blocking_findings",
    "waiver_expired": "blocking_findings",
    "waiver_not_applicable": "blocking_findings",
    "ast_validation_failed": "ast_validation",
    "requires_recompile": "ast_validation",
    "legacy_uncompiled_member": "ast_validation",
    "field_validation_degraded": "ast_validation",
    "ontology_ref_unresolved": "ontology_refs",
    "ontology_ref_provisional_deterministic": "ontology_refs",
    "ontology_ref_escalated": "ontology_refs",
    "execution_route_missing": "execution_route",
    "version_has_no_items": "version_snapshot",
    "no_publishable_candidates": "version_snapshot",
    "duplicate_identity_in_batch": "version_snapshot",
    "group_membership_invalid": "version_snapshot",
    "content_hash_mismatch": "version_snapshot",
    "version_snapshot_mismatch": "version_snapshot",
    "projection_failed": "compat_projection",
}

#: 内部旧名（历史引用；语义同 :data:`CODE_INVARIANT`）。
_CODE_INVARIANT: Mapping[str, str] = CODE_INVARIANT

#: 门禁（E1.2）原因码 → 本服务的违例码（未登记的门禁原因**fail-closed**归到 ②）。
_GATE_CODE_MAP: dict[str, str] = {
    reason: reason
    for reason in (
        "open_blocking_finding",
        "semantic_dedup_incomplete",
        "waiver_missing_resolution",
        "waiver_expired",
        "waiver_not_applicable",
        "ontology_ref_unresolved",
        "ontology_ref_provisional_deterministic",
        "ontology_ref_escalated",
    )
}

#: 叶子候选的审计细节里最多列的 id 数（防审计写正文/超长列表）。
_MAX_VIOLATION_IDS: Final[int] = 50


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _text(value: Any) -> str:
    return str(value or "").strip()


def _jsonable(value: Any) -> Any:
    """UUID / datetime / 元组递归转成 JSON 可序列化形态（响应体与审计共用同一口径）。"""

    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    return value


def route_for_hint(hint: Any) -> str | None:
    """``execution_hint`` → 静态路由标签（**唯一取用处**是 :data:`projection.ROUTE_BY_HINT`）。"""

    return projection.execution_route_of({"execution_hint": hint})


# ============================================================================
# ① 违例 / 报告
# ============================================================================


@dataclass(frozen=True)
class InvariantViolation:
    """一条不变量违例：``invariant`` ∈ :data:`INVARIANT_NAMES`，``code`` ∈ :data:`INVARIANT_CODES`。"""

    code: str
    invariant: str
    details: Mapping[str, Any] = field(default_factory=dict)

    def as_payload(self) -> dict[str, Any]:
        return {
            "invariant": self.invariant,
            "code": self.code,
            "details": _jsonable(dict(self.details)),
        }


@dataclass(frozen=True)
class PublishMember:
    """一个**叶子候选**（发布的唯一成员来源）。"""

    candidate_id: uuid.UUID
    candidate_no: int
    rule_key: str
    atomic_id: str | None
    ast: Mapping[str, Any]
    fingerprint: str = ""
    enabled: bool = True
    disposition_reason_codes: tuple[str, ...] = ()

    @property
    def disposition(self) -> str:
        return "enabled" if self.enabled else "disabled"

    @property
    def disposition_facts_hash(self) -> str:
        return hashlib.sha256(
            canonical_json(
                {
                    "disposition": self.disposition,
                    "reason_codes": list(self.disposition_reason_codes),
                }
            ).encode("utf-8")
        ).hexdigest()

    @property
    def execution_hint(self) -> str:
        return _text(self.ast.get("execution_hint")) if isinstance(self.ast, Mapping) else ""

    @property
    def execution_route(self) -> str | None:
        return route_for_hint(self.execution_hint)

    @property
    def group_id(self) -> str | None:
        value = self.ast.get("group_id") if isinstance(self.ast, Mapping) else None
        return _text(value) or None

    @property
    def group_kind(self) -> str | None:
        value = self.ast.get("group_kind") if isinstance(self.ast, Mapping) else None
        return _text(value) or None

    @property
    def at_least_n(self) -> int | None:
        value = self.ast.get("at_least_n") if isinstance(self.ast, Mapping) else None
        return int(value) if isinstance(value, int) and not isinstance(value, bool) else None

    def as_summary(self) -> dict[str, Any]:
        return {
            "candidate_id": str(self.candidate_id),
            "candidate_no": int(self.candidate_no),
            "rule_key": self.rule_key,
            "atomic_id": self.atomic_id,
            "execution_hint": self.execution_hint or None,
            "execution_route": self.execution_route,
            "disposition": self.disposition,
            "reason_codes": list(self.disposition_reason_codes),
            "statement": _text(self.ast.get("statement"))[:240] if isinstance(self.ast, Mapping) else "",
        }


@dataclass(frozen=True)
class InvariantReport:
    """一次预检（或快照断言）的结果。"""

    tenant_id: uuid.UUID
    run_id: uuid.UUID | None
    rule_set_id: uuid.UUID | None
    violations: tuple[InvariantViolation, ...] = ()
    warnings: tuple[Mapping[str, Any], ...] = ()
    members: tuple[PublishMember, ...] = ()
    gate: PublishGateResult | None = None
    checked: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return not self.violations

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(item.code for item in self.violations))

    @property
    def invariants(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(item.invariant for item in self.violations))

    def by_invariant(self) -> dict[str, list[dict[str, Any]]]:
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in self.violations:
            grouped.setdefault(item.invariant, []).append(item.as_payload())
        return grouped

    def as_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "passed": self.passed,
            "checked": list(self.checked),
            "violations": [item.as_payload() for item in self.violations],
            "warnings": _jsonable([dict(item) for item in self.warnings]),
        }
        if self.gate is not None:
            payload["gate"] = _jsonable(self.gate.as_details())
        return payload

    def summary(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id) if self.run_id else None,
            "rule_set_id": str(self.rule_set_id) if self.rule_set_id else None,
            "violations": [item.as_payload() for item in self.violations],
        }

    def as_json(self) -> dict[str, Any]:
        """``as_payload()`` 的 JSON 安全形态（双保险：UUID/datetime 一律字符串化）。"""

        return _jsonable(self.as_payload())


# ============================================================================
# ② 错误类型（路由据此映射 HTTP 码）
# ============================================================================


class PublishError(LifecycleError):
    """发布链路错误基类。"""

    code = "publish_failed"


class PublishDisabled(PublishError):
    """``rules.publish_v2_mode=off``（路由 503，**零写入**）。"""

    code = "publish_v2_mode_off"


class ShadowArtifactNotPublishable(PublishError):
    """影子材料（E1.3）所属 run 不得发布（路由 409）。"""

    code = "shadow_artifact_not_publishable"


class PublishPreflightFailed(PublishError):
    """预检未通过：逐条不变量违例（路由 409 + 逐条违例）。"""

    code = "publish_preflight_failed"

    def __init__(self, report: InvariantReport):
        self.report = report
        super().__init__(
            f"rule_publish.{self.code}: {len(report.violations)} 条不变量违例",
            details=report.summary(),
        )


class ProjectionFailed(PublishError):
    """兼容投影失败 ⇒ **整个发布回滚**（不做 degraded）。"""

    code = "projection_failed"

    def __init__(self, message: str, *, report: InvariantReport | None = None, details=None):
        self.report = report
        super().__init__(f"rule_publish.{self.code}: {message}", details=details)


class VersionSnapshotMismatch(PublishError):
    """不变量⑥/⑧ 的快照断言未通过（整个事务回滚）。"""

    code = "version_snapshot_mismatch"

    def __init__(self, report: InvariantReport):
        self.report = report
        super().__init__(
            f"rule_publish.{self.code}: 发布后快照与版本不一致",
            details=report.summary(),
        )


class PlanCompilationFailed(PublishError, LifecycleValidationError):
    """任一叶子修订的计划判 ``non_executable`` ⇒ **整个发布回滚**（E3.1 / C5）。

    继承两条链是有意的：语义上它是发布链路错误（:class:`PublishError`），HTTP 上必须是
    **409**（``LifecycleValidationError`` 是路由既有的 409 分支，路由本轮零改动）。
    """

    code = PLAN_NOT_EXECUTABLE_CODE

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None):
        LifecycleValidationError.__init__(self, message, code=self.code, details=details)


class PlanCensusDrift(PublishError, LifecycleValidationError):
    """run 侧计划 census 与发布侧重算的 census **不等** ⇒ 整个发布回滚。

    不等即回滚（Q8）：census 是"这一批 AST 编译出来的是什么"的内容指纹，对不上就说明
    执行事实在两处之间变过（AST 被改、编译器版本变了、成员集合变了），此时发布等于把
    未经编译验证的内容写成正式规则。
    """

    code = PLAN_CENSUS_DRIFT_CODE

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None):
        LifecycleValidationError.__init__(self, message, code=self.code, details=details)


# ============================================================================
# ③ 叶子成员（发布只认叶子候选）
# ============================================================================


def _load_run(
    db: Session, *, tenant_id: uuid.UUID, run_id: uuid.UUID, for_update: bool = False
) -> RuleCompilationRun:
    stmt = select(RuleCompilationRun).where(
        RuleCompilationRun.tenant_id == tenant_id, RuleCompilationRun.id == run_id
    )
    if for_update:
        stmt = stmt.with_for_update()
    run = db.execute(stmt).scalar_one_or_none()
    if run is None:
        raise LifecycleEntityNotFound("rule_compilation_runs", run_id)
    return run


def is_shadow_artifact(artifact: RuleSourceArtifact | None) -> bool:
    """这份材料是不是 E1.3 的影子材料（``extractor_version`` 或 ``metadata.shadow.task``）。"""

    if artifact is None:
        return False
    if _text(getattr(artifact, "extractor_version", "")) == SHADOW_EXTRACTOR_VERSION:
        return True
    metadata = getattr(artifact, "source_metadata", None)
    if isinstance(metadata, Mapping):
        shadow = metadata.get("shadow")
        if isinstance(shadow, Mapping) and _text(shadow.get("task")) == SHADOW_TASK_ID:
            return True
    return False


def shadow_artifact_run(db: Session, *, tenant_id: uuid.UUID, run_id: uuid.UUID) -> RuleSourceArtifact | None:
    """run 的材料是影子材料时返回它（否则 ``None``）——"影子 run 不得发布"的唯一判据。"""

    artifact = db.execute(
        select(RuleSourceArtifact).where(
            RuleSourceArtifact.tenant_id == tenant_id,
            RuleSourceArtifact.id
            == select(RuleCompilationRun.source_artifact_id)
            .where(
                RuleCompilationRun.tenant_id == tenant_id,
                RuleCompilationRun.id == run_id,
            )
            .scalar_subquery(),
        )
    ).scalar_one_or_none()
    return artifact if is_shadow_artifact(artifact) else None


def _leaf_members(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID, run_id: uuid.UUID
) -> tuple[PublishMember, ...]:
    """叶子候选的完整版本覆盖（enabled + disabled）。

    只有叶子才是"最终结论"：父候选在自修复链上已被子候选取代（E2.3 的 R1 裁决），
    发布父候选会把被取代的中间产物变成正式规则。
    """

    child = aliased(CandidateRuleRevision)
    has_child = (
        select(child.id)
        .where(child.tenant_id == tenant_id)
        .where(child.parent_candidate_id == CandidateRuleRevision.id)
        .exists()
    )
    rows = list(
        db.execute(
            select(CandidateRuleRevision)
            .where(
                CandidateRuleRevision.tenant_id == tenant_id,
                CandidateRuleRevision.rule_set_id == rule_set_id,
                CandidateRuleRevision.run_id == run_id,
                ~has_child,
            )
            .order_by(CandidateRuleRevision.candidate_no.asc(), CandidateRuleRevision.id.asc())
        )
        .scalars()
        .all()
    )
    candidate_ids = [row.id for row in rows]
    active_findings = list(
        db.execute(
            select(RuleFinding).where(
                RuleFinding.tenant_id == tenant_id,
                RuleFinding.rule_set_id == rule_set_id,
                RuleFinding.run_id == run_id,
                RuleFinding.candidate_id.in_(candidate_ids) if candidate_ids else False,
                RuleFinding.status.in_(("open", "auto_repairing", "escalated")),
            )
        ).scalars().all()
    )
    findings_by_candidate: dict[uuid.UUID, list[RuleFinding]] = {}
    for finding in active_findings:
        if finding.candidate_id is not None:
            findings_by_candidate.setdefault(finding.candidate_id, []).append(finding)

    outcomes: dict[uuid.UUID, Any] = {}
    for row in rows:
        ast = row.canonical_ast if isinstance(row.canonical_ast, Mapping) else {}
        plan = compile_execution_plan(ast)
        validation = validate_ast(ast, mode="compiler")
        findings = findings_by_candidate.get(row.id, [])
        outcomes[row.id] = finalize_candidate_disposition(
            CandidateDispositionFacts(
                candidate_id=row.id,
                rule_set_id=row.rule_set_id,
                lifecycle_status=str(row.status),
                validation_passed=not validation.errors and not validation.requires_recompile,
                execution_plan_status=str(plan.status),
                unresolved_blocking=any(bool(item.blocking) for item in findings),
                model_disposition=(
                    "enable"
                    if row.status == "accepted"
                    else "disable"
                    if row.status == "rejected"
                    else "uncertain"
                ),
                reason_codes=tuple(
                    dict.fromkeys(
                        [item.reason_code for item in findings]
                        + [item.reason_code for item in plan.findings]
                        + [item.rule_id for item in validation.error_issues]
                    )
                ),
            )
        )

    # 本体问题与其它候选局部 Finding 采用同一“坏候选隔离”边界：确定性叶子引用
    # provisional / unresolved / collision ref 时，禁用该叶子，而不是把可用子集整批拦住。
    # 发布门随后仍按 enabled 子集复核，形成 fail-closed 的双重检查。
    from ..models import OntologyCandidate
    from .ontology_resolver import ast_object_refs, fold_name

    ontology_rows = list(
        db.execute(
            select(OntologyCandidate).where(
                OntologyCandidate.tenant_id == tenant_id,
                OntologyCandidate.last_run_id == run_id,
            )
        ).scalars()
    )
    ontology_status = {
        (row.kind, fold_name(row.owner_name), fold_name(row.observed_name)): str(row.status)
        for row in ontology_rows
    }
    resolved_ontology_statuses = {"matched_existing", "active", "merged", "new"}
    for row in rows:
        outcome = outcomes[row.id]
        if not outcome.enabled:
            continue
        ast = row.canonical_ast if isinstance(row.canonical_ast, Mapping) else {}
        reason_codes: list[str] = []
        for object_type, field_name in ast_object_refs(ast):
            refs = [("doc_type", "", fold_name(object_type))]
            if field_name:
                refs.append(("field", fold_name(object_type), fold_name(field_name)))
            for ref in refs:
                status = ontology_status.get(ref)
                if status in resolved_ontology_statuses or status is None:
                    continue
                reason_codes.append(
                    "ontology_ref_escalated"
                    if status == "escalated_collision"
                    else "ontology_ref_provisional_deterministic"
                    if status == "provisional_active"
                    else "ontology_ref_unresolved"
                )
        if reason_codes:
            outcomes[row.id] = replace(
                outcome,
                disposition="disabled",
                reason_codes=tuple(
                    dict.fromkeys((*outcome.reason_codes, *reason_codes))
                ),
            )

    # 组语义不能通过删掉坏成员来猜：任一成员禁用时，整组叶子候选禁用。
    group_rows: dict[str, list[CandidateRuleRevision]] = {}
    for row in rows:
        ast = row.canonical_ast if isinstance(row.canonical_ast, Mapping) else {}
        group_id = _text(ast.get("group_id"))
        if group_id:
            group_rows.setdefault(group_id, []).append(row)
    for group_id, grouped in group_rows.items():
        # 未拆分的原子候选也会携带来源 group_id；单叶子不是组合规则，不应因
        # “组成员不足”被误判为坏规则。只有真实多成员组才做整组一致性处置。
        if len(grouped) == 1:
            continue
        asts = [
            row.canonical_ast if isinstance(row.canonical_ast, Mapping) else {}
            for row in grouped
        ]
        kinds = {_text(ast.get("group_kind")) for ast in asts}
        hints = {_text(ast.get("execution_hint")) for ast in asts}
        structure_valid = len(grouped) >= 2 and len(kinds) == 1 and next(iter(kinds)) in GROUP_KIND_TO_LOGIC
        if structure_valid and next(iter(kinds)) == "at_least":
            thresholds = {
                ast.get("at_least_n")
                for ast in asts
                if isinstance(ast.get("at_least_n"), int)
                and not isinstance(ast.get("at_least_n"), bool)
            }
            structure_valid = (
                len(thresholds) == 1 and 1 <= next(iter(thresholds)) <= len(grouped)
            )
        structure_valid = structure_valid and len(hints) == 1
        if structure_valid and all(outcomes[row.id].enabled for row in grouped):
            continue
        group_reason = "group_member_disabled" if structure_valid else "group_structure_invalid"
        for row in grouped:
            outcome = outcomes[row.id]
            reasons = tuple(dict.fromkeys((*outcome.reason_codes, group_reason)))
            outcomes[row.id] = replace(
                outcome,
                disposition="disabled",
                reason_codes=reasons,
            )

    # atomic_id 是版本内唯一身份。LLM 偶发给两个叶子同一身份时，稳定保留排序最前的
    # 可用候选，其余作为局部重复禁用；不允许重复身份穿透到版本快照。
    enabled_by_atomic: dict[str, list[CandidateRuleRevision]] = {}
    for row in rows:
        ast = row.canonical_ast if isinstance(row.canonical_ast, Mapping) else {}
        atomic_id = _text(ast.get("atomic_id"))
        if atomic_id and outcomes[row.id].enabled:
            enabled_by_atomic.setdefault(atomic_id, []).append(row)
    for grouped in enabled_by_atomic.values():
        for row in grouped[1:]:
            outcome = outcomes[row.id]
            outcomes[row.id] = replace(
                outcome,
                disposition="disabled",
                reason_codes=tuple(
                    dict.fromkeys((*outcome.reason_codes, "duplicate_identity_in_batch"))
                ),
            )

    members: list[PublishMember] = []
    for row in rows:
        ast = row.canonical_ast if isinstance(row.canonical_ast, Mapping) else {}
        outcome = outcomes[row.id]
        atomic_id = _text(ast.get("atomic_id")) or None
        rule_key = (
            f"v2.{atomic_id}"
            if outcome.enabled and atomic_id
            else f"v2.candidate.{row.id}"
            if outcome.enabled
            else f"v2.disabled.candidate.{row.id}"
        )
        members.append(
            PublishMember(
                candidate_id=row.id,
                candidate_no=int(row.candidate_no),
                rule_key=rule_key,
                atomic_id=atomic_id,
                ast=ast,
                fingerprint=_text(row.fingerprint),
                enabled=bool(outcome.enabled),
                disposition_reason_codes=tuple(outcome.reason_codes),
            )
        )
    return tuple(members)


def latest_stage_payload(
    db: Session, *, tenant_id: uuid.UUID, run_id: uuid.UUID, stage: str
) -> dict[str, Any] | None:
    """最新一条**批级**阶段行的 payload（``candidate_id IS NULL``；缺行 ⇒ ``None``）。"""

    row = db.execute(
        select(RuleCompilationStage.payload)
        .where(
            RuleCompilationStage.tenant_id == tenant_id,
            RuleCompilationStage.run_id == run_id,
            RuleCompilationStage.stage == stage,
            RuleCompilationStage.candidate_id.is_(None),
        )
        .order_by(
            RuleCompilationStage.attempt.desc(), RuleCompilationStage.created_at.desc()
        )
        .limit(1)
    ).first()
    if row is None:
        return None
    payload = row[0]
    return dict(payload) if isinstance(payload, Mapping) else None


# ============================================================================
# ③b 执行计划（E3.1 / C5，Q8：publish 侧的**第二次**纯编译）
# ============================================================================
#
# 三次判定都在**同一个发布事务内、写版本之前**完成，因此任何一条判死都是"零版本、零计划
# 行、零投影"的整体回滚：
#   1. 任一叶子修订的计划 ``non_executable`` ⇒ :class:`PlanCompilationFailed`；
#   2. run 侧 ``finding`` 阶段 payload 的 census 与本次 census 不等 ⇒ :class:`PlanCensusDrift`
#      （run 侧没有该 payload 时**无法比较**，登记预检 warning，不假装相等也不假装漂移）；
#   3. 计划行与版本 stats 在 ``draft → publishing`` **之前**写入（stats 发布后冻结）。


def member_plans(members: Sequence[PublishMember]) -> dict[uuid.UUID, ExecutionPlan]:
    """叶子成员 AST → 执行计划（纯函数；**不写库**、不改变任何输入）。"""

    return {
        member.candidate_id: compile_execution_plan(member.ast) for member in members
    }


def _member_census(
    members: Sequence[PublishMember], plans: Mapping[uuid.UUID, ExecutionPlan]
) -> dict[str, Any]:
    """成员 + 计划 → census 载荷（身份键 = ``member.rule_key``，与 run 侧同公式）。"""

    return plan_census_payload(
        [
            (member.rule_key, plans[member.candidate_id])
            for member in members
            if member.candidate_id in plans
        ]
    )


def _run_side_census(
    db: Session, *, tenant_id: uuid.UUID, run_id: uuid.UUID
) -> dict[str, Any] | None:
    """run 侧 ``finding`` 阶段 payload 里的 census（缺 ⇒ ``None``，由调用方记 warning）。"""

    payload = latest_stage_payload(db, tenant_id=tenant_id, run_id=run_id, stage="finding")
    if payload is None:
        return None
    census = payload.get(PLAN_CENSUS_PAYLOAD_KEY)
    return dict(census) if isinstance(census, Mapping) else None


def plan_refs_for_version(
    db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID
) -> tuple[PlanRef, ...]:
    """版本的**规则成员**计划 → 投影引用（E3.1/C6 的 post-commit 入口用它；只读）。

    - 组计划**不落库**（Q2b）：这里只给规则成员；组关系由 E3.2 读时经
      ``compose_group_plan`` 派生；
    - 缺计划行的成员**跳过**（不猜）：这种不一致已由 ``assert_version_snapshot`` 的
      不变量⑤ 判为违例，投影侧不重复裁决、也不伪造计划。
    """

    rows = plan_rows_for_version(db, tenant_id=tenant_id, version_id=version_id)
    return tuple(
        plan_ref_from_row(
            str(row.rule_key),
            {
                "plan": row.plan,
                "plan_hash": row.plan_hash,
                "status": row.status,
                "planner": row.planner,
                "rule_revision_id": row.rule_revision_id,
            },
        )
        for row in rows
    )


def plan_rows_for_version(
    db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID
) -> tuple[RuleExecutionPlan, ...]:
    """版本的规则成员计划行（按成员 ``ordinal``；缺行不补）。

    E3.2 的投影与 plan-census 都要"版本的**冻结计划事实**"，因此把"版本成员 →
    计划行"这段查询**收敛到这一处**（``plan_refs_for_version`` 也走它），
    避免投影侧与 census 侧各写一遍过滤器而漂移。
    """

    revision_ids = list(
        db.execute(
            select(RuleSetVersionItem.rule_revision_id)
            .where(
                RuleSetVersionItem.tenant_id == tenant_id,
                RuleSetVersionItem.rule_set_version_id == version_id,
                RuleSetVersionItem.rule_revision_id.isnot(None),
                RuleSetVersionItem.enabled.is_(True),
            )
            .order_by(RuleSetVersionItem.ordinal.asc())
        )
        .scalars()
        .all()
    )
    rows = _plan_rows_for_revisions(db, tenant_id=tenant_id, revision_ids=revision_ids)
    return tuple(rows[revision_id] for revision_id in revision_ids if revision_id in rows)


def _plan_rows_for_revisions(
    db: Session, *, tenant_id: uuid.UUID, revision_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, RuleExecutionPlan]:
    """本编译器版本下、逐修订的计划行（``{revision_id: row}``）。

    唯一索引 ``uq_rule_execution_plans_revision_version`` 保证同一 (修订, schema, 编译器)
    至多一行；``setdefault`` 只是防御性写法（真出现多行时以最早一行为准并继续校验）。
    """

    if not revision_ids:
        return {}
    rows = list(
        db.execute(
            select(RuleExecutionPlan)
            .where(
                RuleExecutionPlan.tenant_id == tenant_id,
                RuleExecutionPlan.rule_revision_id.in_(list(revision_ids)),
                RuleExecutionPlan.plan_schema_version == PLAN_SCHEMA_VERSION,
                RuleExecutionPlan.compiler_version == PLAN_COMPILER_VERSION,
            )
            .order_by(RuleExecutionPlan.created_at.asc())
        )
        .scalars()
        .all()
    )
    out: dict[uuid.UUID, RuleExecutionPlan] = {}
    for row in rows:
        out.setdefault(row.rule_revision_id, row)
    return out


def _plan_body_facts(plan: Mapping[str, Any]) -> dict[str, Any]:
    """从库里的计划体**重算**列上的事实（``root_primitive`` / ``node_count`` / 直方图）。

    ``ExecutionPlan`` 的派生口径（C2）是 ``root.walk()``：``node_count`` 与
    ``primitive_histogram`` 都只数 **root 子树**（``deterministic_core`` 不重复计）。
    这里逐字复刻同一口径，防"列与体各说一套"。
    """

    def walk(node: Any) -> list[Mapping[str, Any]]:
        if not isinstance(node, Mapping):
            return []
        out: list[Mapping[str, Any]] = [node]
        for child in node.get("children") or ():
            out.extend(walk(child))
        return out

    nodes = walk(plan.get("root"))
    histogram: dict[str, int] = {}
    for node in nodes:
        primitive = node.get("primitive")
        if isinstance(primitive, str) and primitive:
            histogram[primitive] = histogram.get(primitive, 0) + 1
    root = plan.get("root")
    return {
        "root_primitive": root.get("primitive") if isinstance(root, Mapping) else None,
        "node_count": len(nodes),
        "primitive_histogram": {key: histogram[key] for key in sorted(histogram)},
    }


def _plan_body_hash(plan: Mapping[str, Any]) -> str:
    """库中计划体 → ``plan_hash``（与 C2 ``plan_hash(ExecutionPlan)`` 同一口径）。"""

    payload = {key: plan.get(key) for key in PLAN_HASHED_FIELDS}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _plan_body_mismatches(row: RuleExecutionPlan) -> dict[str, Any]:
    """计划**列**与计划**体**的逐字段差异（``{列名: (列值, 体值)}``，空 dict = 自洽）。"""

    plan = row.plan if isinstance(row.plan, Mapping) else {}
    derived = _plan_body_facts(plan)
    legacy = plan.get("legacy") if isinstance(plan.get("legacy"), Mapping) else {}
    mismatches: dict[str, Any] = {}
    for column, body_value in (
        ("status", plan.get("status")),
        ("planner", plan.get("planner")),
        ("root_primitive", derived["root_primitive"]),
        ("node_count", derived["node_count"]),
        ("primitive_histogram", derived["primitive_histogram"]),
        ("compat", legacy),
    ):
        stored = getattr(row, column)
        if column == "compat":
            stored = stored if isinstance(stored, Mapping) else {}
        if stored != body_value:
            mismatches[column] = {"stored": stored, "in_plan_body": body_value}
    return mismatches


def _plan_fact_violations(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version: RuleSetVersion,
    revision_members: Sequence[tuple[Any, RuleRevision]],
    plan_stats: Mapping[str, Any],
) -> tuple[list[InvariantViolation], list[dict[str, Any]]]:
    """不变量⑤收紧后的合取判定（发布后只读校验）。

    ① 每个成员修订**恰有一行**计划（本 schema + 本编译器版本，唯一索引保证至多一行）；
    ② 计划行的 ``plan_hash`` 可由该修订的 AST **复算**（``content_hash`` 与修订对账）；
    ③ ``metadata.execution_route`` **等于** ``plan.planner``（不再等于 ``ROUTE_BY_HINT[hint]``：
       路由的事实源是计划，不是提示词的静态映射）；
    ④ 版本 stats 的计划事实（``plan_set_hash`` / ``plan_census``）与计划行逐键一致。

    任一条不成立都进 ``violations``（复用既有 code：路由 → ``execution_route_missing``；
    计划事实 → ``version_snapshot_mismatch`` + ``reason``），因此**不扩违例码闭集**。
    """

    violations: list[InvariantViolation] = []
    warnings: list[dict[str, Any]] = []
    plans: list[ExecutionPlan] = []
    identities: list[str] = []
    rows = _plan_rows_for_revisions(
        db, tenant_id=tenant_id, revision_ids=[revision.id for _item, revision in revision_members]
    )
    for _item, revision in revision_members:
        row = rows.get(revision.id)
        if row is None:
            violations.append(
                InvariantViolation(
                    code="version_snapshot_mismatch",
                    invariant="version_snapshot",
                    details={
                        "version_id": str(version.id),
                        "revision_id": str(revision.id),
                        "reason": "plan_row_missing",
                        "plan_schema_version": PLAN_SCHEMA_VERSION,
                        "compiler_version": PLAN_COMPILER_VERSION,
                    },
                )
            )
            continue
        ast = revision.canonical_ast if isinstance(revision.canonical_ast, Mapping) else {}
        recomputed = compile_execution_plan(ast)
        plans.append(recomputed)
        identities.append(str(row.rule_key))
        if _text(row.content_hash) != _text(revision.content_hash):
            violations.append(
                InvariantViolation(
                    code="version_snapshot_mismatch",
                    invariant="version_snapshot",
                    details={
                        "version_id": str(version.id),
                        "revision_id": str(revision.id),
                        "reason": "plan_content_hash_mismatch",
                        "plan_content_hash": _text(row.content_hash),
                        "revision_content_hash": _text(revision.content_hash),
                    },
                )
            )
        if _text(row.plan_hash) != recomputed.plan_hash:
            violations.append(
                InvariantViolation(
                    code="version_snapshot_mismatch",
                    invariant="version_snapshot",
                    details={
                        "version_id": str(version.id),
                        "revision_id": str(revision.id),
                        "reason": "plan_hash_not_recomputable",
                        "stored": _text(row.plan_hash),
                        "recomputed": recomputed.plan_hash,
                    },
                )
            )
        # ①b 库中**计划体**必须与列上事实自洽：从 ``row.plan`` 重算 ``plan_hash``，
        # 再逐字段比对 status / planner / root_primitive / node_count /
        # primitive_histogram / compat。只查"体 ↔ 修订 AST"会漏掉"改了体或改了列"的篡改
        # （唯一索引只防重复行，不防 DELETE+INSERT 换掉整行）。
        body_hash = _plan_body_hash(row.plan if isinstance(row.plan, Mapping) else {})
        if body_hash != _text(row.plan_hash):
            violations.append(
                InvariantViolation(
                    code="version_snapshot_mismatch",
                    invariant="version_snapshot",
                    details={
                        "version_id": str(version.id),
                        "revision_id": str(revision.id),
                        "reason": "plan_body_hash_mismatch",
                        "stored": _text(row.plan_hash),
                        "recomputed_from_body": body_hash,
                    },
                )
            )
        mismatches = _plan_body_mismatches(row)
        if mismatches:
            violations.append(
                InvariantViolation(
                    code="version_snapshot_mismatch",
                    invariant="version_snapshot",
                    details={
                        "version_id": str(version.id),
                        "revision_id": str(revision.id),
                        "reason": "plan_body_mismatch",
                        "columns": sorted(mismatches)[:_MAX_VIOLATION_IDS],
                        "diff": mismatches,
                    },
                )
            )
        metadata = ast.get("metadata")
        actual = _text(metadata.get("execution_route")) if isinstance(metadata, Mapping) else ""
        if not actual or actual != _text(row.planner):
            violations.append(
                InvariantViolation(
                    code="execution_route_missing",
                    invariant="execution_route",
                    details={
                        "revision_id": str(revision.id),
                        "reason": "route_not_from_plan",
                        "expected": _text(row.planner) or None,
                        "actual": actual or None,
                    },
                )
            )
    # ④ 版本级计划事实：stats 里的两个键必须能由计划行（= 修订 AST 的复算结果）重建
    recomputed_census = plan_census_payload(list(zip(identities, plans)))
    stored_set_hash = _text(plan_stats.get("plan_set_hash"))
    if stored_set_hash != recomputed_census["plan_set_hash"]:
        violations.append(
            InvariantViolation(
                code="version_snapshot_mismatch",
                invariant="version_snapshot",
                details={
                    "version_id": str(version.id),
                    "reason": "plan_set_hash_mismatch",
                    "stored": stored_set_hash or None,
                    "recomputed": recomputed_census["plan_set_hash"],
                },
            )
        )
    stored_census = plan_stats.get("plan_census")
    if not isinstance(stored_census, Mapping) or dict(stored_census) != recomputed_census:
        violations.append(
            InvariantViolation(
                code="version_snapshot_mismatch",
                invariant="version_snapshot",
                details={
                    "version_id": str(version.id),
                    "reason": "plan_census_mismatch",
                    "stored_keys": sorted(
                        (stored_census or {}).keys()
                        if isinstance(stored_census, Mapping)
                        else []
                    )[:_MAX_VIOLATION_IDS],
                    "expected_keys": sorted(recomputed_census.keys())[:_MAX_VIOLATION_IDS],
                },
            )
        )
    return violations, warnings


def _emit_route_downgraded(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    run_id: uuid.UUID,
    members: Sequence[PublishMember],
    plans: Mapping[uuid.UUID, ExecutionPlan],
) -> tuple[str, ...]:
    """``plan.planner != ROUTE_BY_HINT[hint]`` ⇒ 非阻塞 ``e31_route_downgraded`` Finding。

    只登记事实、不拦发布：降级（声明确定性、计划根却是 ``semantic``）是"谁消费计划"的
    标签事实，消费者（E5）据此选裁决通道。返回被登记降级的 ``rule_key``。
    """

    downgraded: list[str] = []
    for member in members:
        plan = plans.get(member.candidate_id)
        if plan is None:
            continue
        hint = _text(member.execution_hint)
        declared = projection.ROUTE_BY_HINT.get(hint)
        if declared is None or declared == plan.planner:
            continue
        downgraded.append(member.rule_key)
        upsert_finding(
            db,
            tenant_id=tenant_id,
            incoming=FindingUpsertInput(
                rule_set_id=rule_set_id,
                run_id=run_id,
                finding_type="executability_violation",
                reason_code=ROUTE_DOWNGRADED_CODE,
                target_kind="candidate",
                target_ref=_text(member.fingerprint) or member.rule_key,
                severity="warning",
                blocking=False,
                candidate_id=member.candidate_id,
                discriminator=ROUTE_DOWNGRADED_CODE,
                recommended_action="recompile",
                cluster_key="plan.semantic",
                evidence=[
                    {
                        "kind": "execution_plan",
                        "ref": {
                            "rule_key": member.rule_key,
                            "execution_hint": hint,
                            "declared_route": declared,
                            "planner": plan.planner,
                            "plan_hash": plan.plan_hash,
                            "status": plan.status,
                        },
                    }
                ],
                impact={"stage": "publish", "plan_status": plan.status},
            ),
        )
    return tuple(downgraded)


def _classify_gate_reason(reason: str) -> tuple[str, str]:
    """门禁原因码 → ``(invariant, code)``；未登记的一律 fail-closed 归到 ②。"""

    code = _GATE_CODE_MAP.get(str(reason))
    if code is None:
        return "blocking_findings", "open_blocking_finding"
    invariant = _CODE_INVARIANT.get(code, "blocking_findings")
    return invariant, code


def _group_members(
    members: Sequence[PublishMember],
) -> dict[str, list[PublishMember]]:
    groups: dict[str, list[PublishMember]] = {}
    for member in members:
        group_id = member.group_id
        if group_id:
            groups.setdefault(group_id, []).append(member)
    return groups


def _group_membership_violations(members: Sequence[PublishMember]) -> list[InvariantViolation]:
    """E2.3 ⑲：多成员 RuleGroup 的逻辑一致性。

    编译器会给未拆分的原子候选保留来源 ``group_id``。它只有一个叶子时并不构成
    跨候选组合，按普通原子规则发布；只有同一组出现两个及以上叶子时才校验组合
    逻辑、阈值与执行提示。
    """

    violations: list[InvariantViolation] = []
    for group_id, group in sorted(_group_members(members).items()):
        if len(group) == 1:
            continue
        kinds = sorted({member.group_kind or "" for member in group})
        if len(kinds) != 1 or kinds[0] not in GROUP_KIND_TO_LOGIC:
            violations.append(
                InvariantViolation(
                    code="group_membership_invalid",
                    invariant="version_snapshot",
                    details={
                        "group_id": group_id,
                        "reason": "group_kind_inconsistent",
                        "group_kinds": kinds,
                    },
                )
            )
            continue
        group_kind = kinds[0]
        logic = GROUP_KIND_TO_LOGIC[group_kind]
        if logic == "at_least":
            thresholds = sorted(
                {member.at_least_n for member in group if member.at_least_n is not None}
            )
            if len(thresholds) != 1 or not (1 <= thresholds[0] <= len(group)):
                violations.append(
                    InvariantViolation(
                        code="group_membership_invalid",
                        invariant="version_snapshot",
                        details={
                            "group_id": group_id,
                            "reason": "group_threshold_invalid",
                            "thresholds": thresholds,
                            "member_count": len(group),
                        },
                    )
                )
        hints = sorted({member.execution_hint for member in group})
        if len(hints) != 1:
            violations.append(
                InvariantViolation(
                    code="group_membership_invalid",
                    invariant="version_snapshot",
                    details={
                        "group_id": group_id,
                        "reason": "group_execution_hint_inconsistent",
                        "execution_hints": hints,
                    },
                )
            )
    return violations


# ============================================================================
# ④ 预检：发布前可机械判定的不变量（只读）
# ============================================================================


def evaluate_publish_invariants(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID,
    rule_set_id: uuid.UUID | None = None,
    members: Sequence[PublishMember] | None = None,
    gate_scope: str = "run_only",
) -> InvariantReport:
    """发布前预检（**只读**）：① ② ③ ④ ⑤ + 影子材料 / 组成员 / 重复身份。

    - ``members`` 为空 ⇒ 现算叶子候选（:func:`_leaf_members`）；
    - ``gate_scope`` 必须是 :data:`~app.services.rule_lifecycle_service.GATE_SCOPES` 之一；
    - ⑥（快照与哈希）与 ⑧（投影标记）只能在**建版本之后**判定，见
      :func:`assert_version_snapshot`：预检把它登记为"未检查"而不是假装通过。
    """

    if gate_scope not in GATE_SCOPES:
        raise LifecycleValidationError(
            f"未知门禁范围 {gate_scope!r}（允许 {list(GATE_SCOPES)}）", code="gate_scope_invalid"
        )
    run = _load_run(db, tenant_id=tenant_id, run_id=run_id)
    target_rule_set_id = rule_set_id or run.rule_set_id

    violations: list[InvariantViolation] = []
    warnings: list[dict[str, Any]] = []
    if members is None:
        members = _leaf_members(
            db, tenant_id=tenant_id, rule_set_id=target_rule_set_id, run_id=run_id
        )
    members = tuple(members)
    enabled_members = tuple(member for member in members if member.enabled)
    enabled_candidate_ids = {member.candidate_id for member in enabled_members}
    ignored_candidate_ids = tuple(
        candidate_id
        for candidate_id in db.execute(
            select(CandidateRuleRevision.id).where(
                CandidateRuleRevision.tenant_id == tenant_id,
                CandidateRuleRevision.rule_set_id == target_rule_set_id,
                CandidateRuleRevision.run_id == run_id,
            )
        ).scalars()
        if candidate_id not in enabled_candidate_ids
    )

    # ---- ⑭ 影子材料（E1.3）：在其它不变量之前判（材料都不该发布，别的结论无意义）----
    artifact = db.execute(
        select(RuleSourceArtifact).where(
            RuleSourceArtifact.tenant_id == tenant_id,
            RuleSourceArtifact.id == run.source_artifact_id,
        )
    ).scalar_one_or_none()
    if artifact is None or is_shadow_artifact(artifact):
        violations.append(
            InvariantViolation(
                code="shadow_artifact_run",
                invariant="source_coverage",
                details={
                    "run_id": str(run_id),
                    "artifact_id": str(run.source_artifact_id),
                    "artifact_missing": artifact is None,
                    "extractor_version": getattr(artifact, "extractor_version", None),
                },
            )
        )

    # ---- ① source coverage：最新批级 parser 阶段行（合取 run_failed） ----
    parser_payload = latest_stage_payload(db, tenant_id=tenant_id, run_id=run_id, stage=PARSER_STAGE)
    if parser_payload is None:
        violations.append(
            InvariantViolation(
                code="source_coverage_gate_failed",
                invariant="source_coverage",
                details={"reason": "parser_stage_missing", "run_id": str(run_id)},
            )
        )
    else:
        run_failed = parser_payload.get("run_failed")
        if run_failed is True or _text(run_failed).lower() == "true":
            violations.append(
                InvariantViolation(
                    code="source_coverage_gate_failed",
                    invariant="source_coverage",
                    details={"reason": "run_failed", "run_id": str(run_id)},
                )
            )
        if _text(parser_payload.get("coverage_gate_passed")).lower() != "true":
            violations.append(
                InvariantViolation(
                    code="source_coverage_gate_failed",
                    invariant="source_coverage",
                    details={
                        "reason": "coverage_gate_not_passed",
                        "gate_reason": parser_payload.get("coverage_gate_reason"),
                        "source_coverage_ratio": parser_payload.get("source_coverage_ratio"),
                        "source_blocks": parser_payload.get("source_blocks"),
                        "source_blocks_covered": parser_payload.get("source_blocks_covered"),
                    },
                )
            )
    uncovered = _open_source_uncovered_ids(db, tenant_id=tenant_id, run_id=run_id)
    if uncovered:
        violations.append(
            InvariantViolation(
                code="source_uncovered_finding_open",
                invariant="source_coverage",
                details={
                    "finding_ids": [str(item) for item in uncovered],
                    "count": len(uncovered),
                },
            )
        )

    # ---- ② ④ 门禁（未决 blocking Finding / 语义去重 / 本体阻塞 / 豁免核验）----
    gate = evaluate_publish_gate(
        db,
        tenant_id=tenant_id,
        run_id=run_id,
        rule_set_id=target_rule_set_id,
        scope=gate_scope,
        ignored_candidate_ids=ignored_candidate_ids,
    )
    seen_codes: set[str] = set()
    for reason in gate.violations:
        invariant, code = _classify_gate_reason(reason)
        if code in seen_codes:
            continue
        seen_codes.add(code)
        violations.append(
            InvariantViolation(
                code=code,
                invariant=invariant,
                details={
                    "gate_reason": reason,
                    "scope": gate.scope,
                    "blocking_finding_ids": [str(item) for item in gate.blocking_finding_ids][
                        :_MAX_VIOLATION_IDS
                    ],
                    # E3.1/C4：未决 blocking Finding 的**原因码**（``e31_*`` 计划裁决会出现在
                    # 这里）。发布被拒时调用方据此把"为什么不能发"一路指到编译器裁决。
                    "blocking_finding_reason_codes": _reason_codes_of(
                        db, tenant_id=tenant_id, finding_ids=gate.blocking_finding_ids
                    ),
                    "counts_by_type": dict(gate.counts_by_type),
                    "ontology_blockers": [dict(item) for item in gate.ontology_blockers][
                        :_MAX_VIOLATION_IDS
                    ],
                },
            )
        )

    # ---- ⑨ 字段校验：最新批级 validator 阶段行 payload.field_validation.status ----
    validator_payload = latest_stage_payload(
        db, tenant_id=tenant_id, run_id=run_id, stage="validator"
    )
    field_validation = (
        validator_payload.get("field_validation") if isinstance(validator_payload, Mapping) else None
    )
    if isinstance(field_validation, Mapping):
        status = _text(field_validation.get("status"))
        # 空计划的 ``skipped`` 是“没有可执行字段检查”，不是执行降级。编译器会明确写出
        # plan_nodes/checks/unsupported/unmigrated 全零；缺少这些证明的旧 ``skipped`` 仍按
        # 保守策略阻塞，避免把真正未执行的校验误当通过。
        empty_plan_skipped = status == "skipped" and all(
            int(field_validation.get(key, -1) or 0) == 0
            for key in ("plan_nodes", "checks", "unsupported", "unmigrated")
        ) and all(key in field_validation for key in ("plan_nodes", "checks", "unsupported", "unmigrated"))
        if status and status != "ok" and not empty_plan_skipped:
            violations.append(
                InvariantViolation(
                    code="field_validation_degraded",
                    invariant="ast_validation",
                    details={
                        "status": status,
                        "attempt": validator_payload.get("attempt"),
                        "plan_digest": field_validation.get("plan_digest"),
                    },
                )
            )

    # ---- ③ 每条规则通过 AST 校验（纯函数，零 DB）----
    for member in enabled_members:
        report = validate_ast(member.ast, mode="compiler")
        if report.errors:
            violations.append(
                InvariantViolation(
                    code="ast_validation_failed",
                    invariant="ast_validation",
                    details={
                        "rule_key": member.rule_key,
                        "candidate_no": member.candidate_no,
                        "errors": int(report.errors),
                        "error_codes": sorted(
                            {issue.rule_id for issue in report.error_issues}
                        )[:_MAX_VIOLATION_IDS],
                    },
                )
            )
        if report.requires_recompile:
            violations.append(
                InvariantViolation(
                    code="requires_recompile",
                    invariant="ast_validation",
                    details={
                        "rule_key": member.rule_key,
                        "candidate_no": member.candidate_no,
                        "mode": report.mode,
                    },
                )
            )
        if member.ast.get("legacy_uncompiled") is True:
            violations.append(
                InvariantViolation(
                    code="legacy_uncompiled_member",
                    invariant="ast_validation",
                    details={"rule_key": member.rule_key, "candidate_no": member.candidate_no},
                )
            )

    # ---- ⑤ 每条规则有 execution route（事实源 = 计划；静态映射只用于对账降级）----
    plans = member_plans(enabled_members)
    for member in enabled_members:
        hint = member.execution_hint
        if hint not in EXECUTION_HINTS:
            violations.append(
                InvariantViolation(
                    code="execution_route_missing",
                    invariant="execution_route",
                    details={
                        "rule_key": member.rule_key,
                        "reason": "execution_hint_invalid",
                        "execution_hint": hint or None,
                    },
                )
            )
            continue
        declared = projection.ROUTE_BY_HINT[hint]
        plan = plans[member.candidate_id]
        expected = plan.planner
        if expected != declared:
            # Q8b：`planner != ROUTE_BY_HINT[hint]` ⇒ 预检给 warning（非阻塞），
            # 非阻塞 Finding `e31_route_downgraded` 由发布事务登记（这里只读）。
            warnings.append(
                {
                    "code": ROUTE_DOWNGRADED_CODE,
                    "rule_key": member.rule_key,
                    "execution_hint": hint,
                    "declared_route": declared,
                    "planner": expected,
                    "plan_status": plan.status,
                    "plan_hash": plan.plan_hash,
                }
            )
        metadata = member.ast.get("metadata")
        actual = _text(metadata.get("execution_route")) if isinstance(metadata, Mapping) else ""
        if not actual:
            # 候选 AST 上还没有路由标签是**正常态**：发布服务在建 RuleRevision 之前按计划
            # 注入（Q3/Q8b）。这里登记一条 warning，真正的"必须存在"由 assert_version_snapshot 判。
            warnings.append(
                {
                    "code": "execution_route_injected_at_publish",
                    "rule_key": member.rule_key,
                    "execution_hint": hint,
                    "expected_route": expected,
                }
            )
        elif actual != expected:
            violations.append(
                InvariantViolation(
                    code="execution_route_missing",
                    invariant="execution_route",
                    details={
                        "rule_key": member.rule_key,
                        "reason": "route_mismatch",
                        "execution_hint": hint,
                        "expected": expected,
                        "actual": actual,
                    },
                )
            )

    # ---- ⑤b 计划 census 对账（**只读**：不等由发布事务硬拒，这里只给 warning）----
    # run 侧没有 census（旧 run / 手搓 run）⇒ ``plan_census_unavailable``：不假装相等，
    # 也不假装漂移——"缺事实"与"事实不等"必须可区分。
    if enabled_members:
        run_census = _run_side_census(db, tenant_id=tenant_id, run_id=run_id)
        publish_census = _member_census(enabled_members, plans)
        if run_census is None:
            warnings.append(
                {
                    "code": "plan_census_unavailable",
                    "run_id": str(run_id),
                    "publish_side_plan_set_hash": publish_census["plan_set_hash"],
                    "plan_total": publish_census["plan_total"],
                    "hint": "run 侧 finding 阶段没有 plan_census（非本编译器路径产出）",
                }
            )
        elif run_census != publish_census:
            warnings.append(
                {
                    "code": PLAN_CENSUS_DRIFT_CODE,
                    "run_id": str(run_id),
                    "run_side_plan_set_hash": _text(run_census.get("plan_set_hash")) or None,
                    "publish_side_plan_set_hash": publish_census["plan_set_hash"],
                    "run_side_plan_total": run_census.get("plan_total"),
                    "publish_side_plan_total": publish_census.get("plan_total"),
                }
            )

    # ---- ⑥ 版本成员（叶子候选 + 组一致性 + 批次内身份唯一）----
    if not enabled_members:
        disabled_reason_codes = sorted(
            {
                reason
                for member in members
                for reason in member.disposition_reason_codes
            }
        )
        violations.append(
            InvariantViolation(
                code="no_publishable_candidates",
                invariant="version_snapshot",
                details={
                    "run_id": str(run_id),
                    "rule_set_id": str(target_rule_set_id),
                    "hint": "叶子候选已完整记账，但没有 enabled 可用子集",
                    "disabled_reason_codes": disabled_reason_codes,
                },
            )
        )
    atomic_ids = [_text(member.atomic_id) for member in enabled_members]
    duplicates = sorted({item for item in atomic_ids if item and atomic_ids.count(item) > 1})
    if duplicates:
        violations.append(
            InvariantViolation(
                code="duplicate_identity_in_batch",
                invariant="version_snapshot",
                details={"atomic_ids": duplicates[:_MAX_VIOLATION_IDS], "count": len(duplicates)},
            )
        )
    violations.extend(_group_membership_violations(enabled_members))

    return InvariantReport(
        tenant_id=tenant_id,
        run_id=run_id,
        rule_set_id=target_rule_set_id,
        violations=tuple(violations),
        warnings=tuple(warnings),
        members=members,
        gate=gate,
        checked=(
            "source_coverage",
            "blocking_findings",
            "ast_validation",
            "ontology_refs",
            "execution_route",
            "shadow_artifact",
            "group_membership",
        ),
    )


def _finding_model():
    from ..models.rule_lifecycle import RuleFinding

    return RuleFinding


def _reason_codes_of(
    db: Session, *, tenant_id: uuid.UUID, finding_ids: Sequence[uuid.UUID]
) -> list[str]:
    """一组 Finding 的**去重原因码**（只读；给违例详情用，缺行不报错）。"""

    ids = [item for item in finding_ids if item is not None]
    if not ids:
        return []
    model = _finding_model()
    rows = db.execute(
        select(model.reason_code).where(
            model.tenant_id == tenant_id, model.id.in_(ids[:_MAX_VIOLATION_IDS])
        )
    ).scalars().all()
    return sorted({_text(item) for item in rows if _text(item)})


def _open_source_uncovered_ids(
    db: Session, *, tenant_id: uuid.UUID, run_id: uuid.UUID
) -> tuple[uuid.UUID, ...]:
    """本 run 未决且 blocking 的 ``source_uncovered`` Finding（走部分索引同形谓词）。"""

    model = _finding_model()
    return tuple(
        db.execute(
            select(model.id)
            .where(
                model.tenant_id == tenant_id,
                model.run_id == run_id,
                model.blocking == True,  # noqa: E712 - PG 归一化后命中部分索引
                model.status == "open",
                model.type == "source_uncovered",
                model.candidate_id.is_(None),
            )
            .limit(_MAX_VIOLATION_IDS)
        )
        .scalars()
        .all()
    )


# ============================================================================
# ⑤ 建行：identity / revision / group（只 INSERT、只 flush）
# ============================================================================


def _inject_publish_metadata(
    ast: Mapping[str, Any], *, member: PublishMember, run_id: uuid.UUID, route: str | None
) -> dict[str, Any]:
    """在建 ``RuleRevision`` **之前**把执行路由与出处注入 AST（``metadata`` 不参与哈希）。

    ``route`` 由调用方从**计划**（``plan.planner``）传入，而不是 ``ROUTE_BY_HINT[hint]``：
    E3.1/Q8b 之后"谁消费计划"的事实源是计划本身，静态映射只用于**对账降级**
    （:func:`_emit_route_downgraded`）。
    """

    if member.enabled and not _text(route):
        raise LifecycleValidationError(
            f"候选 {member.candidate_no} 的计划没有路由标签",
            code="execution_route_missing",
            details={"rule_key": member.rule_key},
        )
    payload = dict(ast)
    metadata = payload.get("metadata")
    metadata = dict(metadata) if isinstance(metadata, Mapping) else {}
    if member.enabled:
        metadata["execution_route"] = route
    else:
        metadata.pop("execution_route", None)
    metadata["published_from"] = {
        "run_id": str(run_id),
        "candidate_id": str(member.candidate_id),
        "candidate_no": int(member.candidate_no),
        "disposition": member.disposition,
        "disposition_reason_codes": list(member.disposition_reason_codes),
        "disposition_facts_hash": member.disposition_facts_hash,
    }
    payload["metadata"] = metadata
    return payload


def _get_or_create_identity(
    db: Session, *, tenant_id: uuid.UUID, rule_set: Any, member: PublishMember
) -> RuleIdentity:
    """``rule_key = f"v2.{atomic_id}"``；新身份经**既有** ``allocate_rule_no`` 取流水号。"""

    identity = db.execute(
        select(RuleIdentity).where(
            RuleIdentity.tenant_id == tenant_id,
            RuleIdentity.rule_set_id == rule_set.id,
            RuleIdentity.rule_key == member.rule_key,
        )
    ).scalar_one_or_none()
    if identity is not None:
        return identity
    rule_no = rule_service.allocate_rule_no(db, tenant_id, rule_set.id)
    identity = RuleIdentity(
        tenant_id=tenant_id,
        rule_set_id=rule_set.id,
        rule_key=member.rule_key,
        rule_no=int(rule_no),
        origin="compiler",
    )
    db.add(identity)
    db.flush()
    return identity


def _max_revision_no(db: Session, *, tenant_id: uuid.UUID, identity_id: uuid.UUID) -> int:
    return int(
        db.execute(
            select(func.max(RuleRevision.revision_no)).where(
                RuleRevision.tenant_id == tenant_id,
                RuleRevision.rule_identity_id == identity_id,
            )
        ).scalar_one_or_none()
        or 0
    )


def _get_or_create_revision(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    identity: RuleIdentity,
    member: PublishMember,
    ast: Mapping[str, Any],
    actor: str | None,
) -> tuple[RuleRevision, bool]:
    """同内容（``content_hash``）的修订**复用**，内容变了才追加 ``revision_no``（不可变追加）。"""

    content_hash = hash_canonical_ast(ast)
    existing_rows = db.execute(
        select(RuleRevision).where(
            RuleRevision.tenant_id == tenant_id,
            RuleRevision.rule_identity_id == identity.id,
            RuleRevision.content_hash == content_hash,
        )
    ).scalars().all()
    metadata = ast.get("metadata") if isinstance(ast, Mapping) else None
    published_from = metadata.get("published_from") if isinstance(metadata, Mapping) else None
    expected_facts_hash = (
        _text(published_from.get("disposition_facts_hash"))
        if isinstance(published_from, Mapping)
        else ""
    )
    for existing in existing_rows:
        existing_ast = (
            existing.canonical_ast if isinstance(existing.canonical_ast, Mapping) else {}
        )
        existing_metadata = existing_ast.get("metadata")
        existing_published_from = (
            existing_metadata.get("published_from")
            if isinstance(existing_metadata, Mapping)
            else None
        )
        existing_facts_hash = (
            _text(existing_published_from.get("disposition_facts_hash"))
            if isinstance(existing_published_from, Mapping)
            else ""
        )
        if existing_facts_hash == expected_facts_hash:
            return existing, False
    revision = RuleRevision(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        rule_identity_id=identity.id,
        revision_no=_max_revision_no(db, tenant_id=tenant_id, identity_id=identity.id) + 1,
        canonical_ast=dict(ast),
        content_hash=content_hash,
        created_from_candidate_id=member.candidate_id,
        origin="compiler",
        legacy_uncompiled=False,
        created_by=actor,
    )
    db.add(revision)
    db.flush()
    return revision, True


def _group_digest(logic: str, threshold: int | None, member_hashes: Sequence[str]) -> tuple:
    return (str(logic), int(threshold) if threshold is not None else None, tuple(member_hashes))


def _get_or_create_group_revision(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    group_id: str,
    group_kind: str,
    threshold: int | None,
    member_revisions: Sequence[RuleRevision],
    actor: str | None,
) -> tuple[RuleGroupRevision, bool]:
    """按 ``(group_key)`` 定位；内容（逻辑 + 阈值 + 成员哈希）相同则复用，否则追加修订号。"""

    logic = GROUP_KIND_TO_LOGIC[group_kind]
    group_key = f"v2.group.{group_id}"
    member_hashes = [revision.content_hash for revision in member_revisions]
    rows = list(
        db.execute(
            select(RuleGroupRevision)
            .where(
                RuleGroupRevision.tenant_id == tenant_id,
                RuleGroupRevision.rule_set_id == rule_set_id,
                RuleGroupRevision.group_key == group_key,
            )
            .order_by(RuleGroupRevision.revision_no.desc())
        )
        .scalars()
        .all()
    )
    for row in rows:
        existing_members = list(
            db.execute(
                select(RuleGroupRevisionItem.rule_revision_id)
                .where(
                    RuleGroupRevisionItem.tenant_id == tenant_id,
                    RuleGroupRevisionItem.group_revision_id == row.id,
                )
                .order_by(RuleGroupRevisionItem.ordinal.asc())
            )
            .scalars()
            .all()
        )
        hashes = []
        for member_id in existing_members:
            revision = db.execute(
                select(RuleRevision.content_hash).where(
                    RuleRevision.tenant_id == tenant_id, RuleRevision.id == member_id
                )
            ).scalar_one_or_none()
            if revision is None:
                hashes = []
                break
            hashes.append(str(revision))
        if hashes and _group_digest(row.logic, row.threshold, hashes) == _group_digest(
            logic, threshold, member_hashes
        ):
            return row, False
    revision_no = (
        int(db.execute(
            select(func.max(RuleGroupRevision.revision_no)).where(
                RuleGroupRevision.tenant_id == tenant_id,
                RuleGroupRevision.rule_set_id == rule_set_id,
                RuleGroupRevision.group_key == group_key,
            )
        ).scalar_one_or_none()
        or 0)
        + 1
    )
    group = RuleGroupRevision(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        group_key=group_key,
        revision_no=revision_no,
        logic=logic,
        threshold=threshold if logic == "at_least" else None,
        provenance=[
            {
                "origin": "compiler",
                "group_id": group_id,
                "group_kind": group_kind,
                "member_count": len(member_revisions),
            }
        ],
        origin="compiler",
        created_by=actor,
    )
    db.add(group)
    db.flush()
    for index, revision in enumerate(member_revisions, start=1):
        db.add(
            RuleGroupRevisionItem(
                tenant_id=tenant_id,
                rule_set_id=rule_set_id,
                group_revision_id=group.id,
                rule_revision_id=revision.id,
                ordinal=index,
            )
        )
    db.flush()
    return group, True


# ============================================================================
# ⑥ 发布后快照断言（⑥ 事务快照与哈希 + ⑧ 兼容投影）
# ============================================================================


def _load_live_rows(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID, rule_nos: Iterable[int]
) -> dict[int, Any]:
    from ..models.rule import Rule

    numbers = [int(item) for item in rule_nos]
    if not numbers:
        return {}
    rows = db.execute(
        select(Rule).where(
            Rule.tenant_id == tenant_id,
            Rule.rule_set_id == rule_set_id,
            Rule.rule_no.in_(numbers),
        )
    ).scalars().all()
    return {int(row.rule_no): row for row in rows}


def assert_version_snapshot(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
    members: Sequence[PublishMember] | None = None,
    created_revision_ids: Iterable[uuid.UUID] | None = None,
    created_group_revision_ids: Iterable[uuid.UUID] | None = None,
) -> InvariantReport:
    """发布后快照断言（**只读**）：不变量⑥（事务快照与哈希）与⑧（兼容投影标记）。

    - ⑥：``content_hash`` 与成员摘要一致、``stats`` 与重算一致、成员数与版本行数一致、
      每个成员修订的行存在；``revision_no == 1 + max(其它修订)`` 这条**追加规则**只对
      ``created_revision_ids`` 里**本次新建**的行强制（复用既有修订是合法语义：E8.3 的
      "重发旧内容"正是 `parent_version_id` 指向被回滚版本、成员指向旧修订）；
    - ⑧：每个成员投影出的 live ``rules`` 行带 ``provenance.source_type='rule_set_version'``、
      ``source_version_id == version.id``、``content_hash == version.content_hash``。
    """

    version = db.execute(
        select(RuleSetVersion).where(
            RuleSetVersion.tenant_id == tenant_id, RuleSetVersion.id == version_id
        )
    ).scalar_one_or_none()
    if version is None:
        raise LifecycleEntityNotFound("rule_set_versions", version_id)

    violations: list[InvariantViolation] = []
    warnings: list[dict[str, Any]] = []
    created_revisions = (
        {uuid.UUID(str(item)) for item in created_revision_ids}
        if created_revision_ids is not None
        else None
    )
    created_groups = (
        {uuid.UUID(str(item)) for item in created_group_revision_ids}
        if created_group_revision_ids is not None
        else None
    )
    items = list(
        db.execute(
            select(RuleSetVersionItem)
            .where(
                RuleSetVersionItem.tenant_id == tenant_id,
                RuleSetVersionItem.rule_set_version_id == version_id,
            )
            .order_by(RuleSetVersionItem.ordinal.asc())
        )
        .scalars()
        .all()
    )
    if not items:
        violations.append(
            InvariantViolation(
                code="version_has_no_items",
                invariant="version_snapshot",
                details={"version_id": str(version_id)},
            )
        )

    # ⑥-1 content_hash 与 stats（重算只读，绝不落库）
    recomputed = recompute_version_stats(db, version_id, tenant_id=tenant_id, persist=False)
    if recomputed.content_hash_computed != version.content_hash:
        violations.append(
            InvariantViolation(
                code="content_hash_mismatch",
                invariant="version_snapshot",
                details={
                    "version_id": str(version_id),
                    "stored": str(version.content_hash),
                    "computed": str(recomputed.content_hash_computed),
                },
            )
        )
    stored_stats = dict(version.stats or {})
    # 计划事实（``plan_set_hash`` / ``plan_census``）不是成员行的计数，而是"这一版执行的是
    # 哪些计划"的版本级事实——从计数字典里**显式摘出**后逐键校验（见下），任何**未登记**的
    # 额外键仍然是漂移（不许往 stats 里塞无人校验的事实）。
    plan_stats = {key: stored_stats.pop(key, None) for key in PLAN_STATS_KEYS}
    disposition_stats = {
        key: stored_stats.pop(key, None) for key in CANDIDATE_DISPOSITION_STATS_KEYS
    }
    unknown_stats = sorted(set(stored_stats) - set(recomputed.counts))
    if dict(recomputed.counts) != stored_stats or unknown_stats:
        drifted = sorted(
            key
            for key in set(stored_stats) | set(recomputed.counts) | set(unknown_stats)
            if stored_stats.get(key) != recomputed.counts.get(key)
        )
        violations.append(
            InvariantViolation(
                code="version_snapshot_mismatch",
                invariant="version_snapshot",
                details={
                    "version_id": str(version_id),
                    "reason": "stats_drift",
                    "columns": drifted[:_MAX_VIOLATION_IDS],
                },
            )
        )

    expected_disabled_by_reason: dict[str, int] = {}
    for member in members or ():
        if member.enabled:
            continue
        for reason_code in member.disposition_reason_codes:
            expected_disabled_by_reason[reason_code] = (
                expected_disabled_by_reason.get(reason_code, 0) + 1
            )
    expected_disposition_stats = {
        "candidate_total": len(members or ()),
        "candidate_enabled": sum(1 for member in members or () if member.enabled),
        "candidate_disabled": sum(1 for member in members or () if not member.enabled),
        "coverage_ratio": (
            sum(1 for member in members or () if member.enabled) / len(members or ())
            if members
            else 0.0
        ),
        "disabled_by_reason": dict(sorted(expected_disabled_by_reason.items())),
    }
    if members is not None and disposition_stats != expected_disposition_stats:
        violations.append(
            InvariantViolation(
                code="version_snapshot_mismatch",
                invariant="version_snapshot",
                details={
                    "version_id": str(version_id),
                    "reason": "candidate_disposition_stats_drift",
                    "stored": disposition_stats,
                    "expected": expected_disposition_stats,
                },
            )
        )

    revision_members: list[tuple[RuleSetVersionItem, RuleRevision]] = []
    for item in items:
        if item.rule_revision_id is None:
            group = db.execute(
                select(RuleGroupRevision).where(
                    RuleGroupRevision.tenant_id == tenant_id,
                    RuleGroupRevision.id == item.rule_group_revision_id,
                )
            ).scalar_one_or_none()
            if group is None:
                violations.append(
                    InvariantViolation(
                        code="version_snapshot_mismatch",
                        invariant="version_snapshot",
                        details={
                            "version_id": str(version_id),
                            "reason": "group_revision_missing",
                            "ordinal": int(item.ordinal),
                        },
                    )
                )
                continue
            others = int(
                db.execute(
                    select(func.max(RuleGroupRevision.revision_no)).where(
                        RuleGroupRevision.tenant_id == tenant_id,
                        RuleGroupRevision.rule_set_id == version.rule_set_id,
                        RuleGroupRevision.group_key == group.group_key,
                        RuleGroupRevision.id != group.id,
                    )
                ).scalar_one_or_none()
                or 0
            )
            group_verify = (
                group.id in created_groups
                if created_groups is not None
                else int(group.revision_no) == max(others, int(group.revision_no))
            )
            if not group_verify:
                warnings.append(
                    {
                        "code": "group_revision_reused",
                        "group_revision_id": str(group.id),
                        "revision_no": int(group.revision_no),
                    }
                )
            if group_verify and int(group.revision_no) != others + 1:
                violations.append(
                    InvariantViolation(
                        code="version_snapshot_mismatch",
                        invariant="version_snapshot",
                        details={
                            "version_id": str(version_id),
                            "reason": "group_revision_no_not_append",
                            "group_key": group.group_key,
                            "revision_no": int(group.revision_no),
                            "expected": others + 1,
                        },
                    )
                )
            continue
        revision = db.execute(
            select(RuleRevision).where(
                RuleRevision.tenant_id == tenant_id,
                RuleRevision.id == item.rule_revision_id,
            )
        ).scalar_one_or_none()
        if revision is None:
            violations.append(
                InvariantViolation(
                    code="version_snapshot_mismatch",
                    invariant="version_snapshot",
                    details={
                        "version_id": str(version_id),
                        "reason": "revision_missing",
                        "ordinal": int(item.ordinal),
                    },
                )
            )
            continue
        revision_members.append((item, revision))
        others = int(
            db.execute(
                select(func.max(RuleRevision.revision_no)).where(
                    RuleRevision.tenant_id == tenant_id,
                    RuleRevision.rule_identity_id == revision.rule_identity_id,
                    RuleRevision.id != revision.id,
                )
            ).scalar_one_or_none()
            or 0
        )
        verify_append = (
            revision.id in created_revisions
            if created_revisions is not None
            # 未给创建集（独立调用）：只能对"当前最新修订"验证追加规则；
            # 非最新的成员是**复用**既有修订，不适用该规则（登记 warning，不静默）。
            else int(revision.revision_no) == max(others, int(revision.revision_no))
        )
        if not verify_append:
            warnings.append(
                {
                    "code": "revision_reused",
                    "revision_id": str(revision.id),
                    "revision_no": int(revision.revision_no),
                }
            )
        if verify_append and int(revision.revision_no) != others + 1:
            violations.append(
                InvariantViolation(
                    code="version_snapshot_mismatch",
                    invariant="version_snapshot",
                    details={
                        "version_id": str(version_id),
                        "reason": "revision_no_not_append",
                        "revision_id": str(revision.id),
                        "revision_no": int(revision.revision_no),
                        "expected": others + 1,
                    },
                )
            )
        if not item.enabled:
            continue
        # ⑤ 落库后的"路由必须存在且来自计划"：事实源是 ``plan.planner``（E3.1/Q8b），
        # 静态映射 ``ROUTE_BY_HINT[hint]`` 只用于对账降级（非阻塞 Finding），不再定义路由。
        ast = revision.canonical_ast if isinstance(revision.canonical_ast, Mapping) else {}
        hint = _text(ast.get("execution_hint"))
        metadata = ast.get("metadata")
        actual = _text(metadata.get("execution_route")) if isinstance(metadata, Mapping) else ""
        if not actual:
            violations.append(
                InvariantViolation(
                    code="execution_route_missing",
                    invariant="execution_route",
                    details={
                        "revision_id": str(revision.id),
                        "execution_hint": hint or None,
                        "expected": projection.ROUTE_BY_HINT.get(hint),
                        "actual": None,
                    },
                )
            )
        elif not (
            isinstance(metadata, Mapping) and isinstance(metadata.get("published_from"), Mapping)
        ):
            warnings.append(
                {
                    "code": "published_from_missing",
                    "revision_id": str(revision.id),
                }
            )

    enabled_revision_members = [
        (item, revision) for item, revision in revision_members if item.enabled
    ]

    # ⑧ 兼容投影标记（只对 enabled 成员要求 live 行）
    identity_rows = {
        identity.id: identity
        for identity in db.execute(
            select(RuleIdentity).where(
                RuleIdentity.tenant_id == tenant_id,
                RuleIdentity.id.in_(
                    [revision.rule_identity_id for _, revision in enabled_revision_members]
                ),
            )
        )
        .scalars()
        .all()
    } if enabled_revision_members else {}
    live_rows = _load_live_rows(
        db,
        tenant_id=tenant_id,
        rule_set_id=version.rule_set_id,
        rule_nos=[
            int(identity_rows[revision.rule_identity_id].rule_no)
            for _, revision in enabled_revision_members
            if revision.rule_identity_id in identity_rows
            and identity_rows[revision.rule_identity_id].rule_no is not None
        ],
    )
    for item, revision in enabled_revision_members:
        identity = identity_rows.get(revision.rule_identity_id)
        if identity is None or identity.rule_no is None:
            violations.append(
                InvariantViolation(
                    code="projection_failed",
                    invariant="compat_projection",
                    details={
                        "revision_id": str(revision.id),
                        "reason": "identity_without_rule_no",
                    },
                )
            )
            continue
        rule = live_rows.get(int(identity.rule_no))
        if rule is None:
            violations.append(
                InvariantViolation(
                    code="projection_failed",
                    invariant="compat_projection",
                    details={
                        "revision_id": str(revision.id),
                        "rule_no": int(identity.rule_no),
                        "reason": "projected_rule_missing",
                    },
                )
            )
            continue
        provenance = rule.provenance if isinstance(rule.provenance, Mapping) else {}
        source_version_id = _text(provenance.get("source_version_id"))
        content_hash = _text(provenance.get("content_hash"))
        if (
            _text(provenance.get("source_type")) != projection.PROJECTION_SOURCE_TYPE
            or source_version_id != str(version.id)
            or content_hash != str(version.content_hash)
        ):
            violations.append(
                InvariantViolation(
                    code="projection_failed",
                    invariant="compat_projection",
                    details={
                        "rule_no": int(identity.rule_no),
                        "reason": "projection_marker_mismatch",
                        "source_type": provenance.get("source_type"),
                        "source_version_id": source_version_id or None,
                        "content_hash": content_hash or None,
                    },
                )
            )
        if bool(rule.enabled) != bool(item.enabled):
            violations.append(
                InvariantViolation(
                    code="projection_failed",
                    invariant="compat_projection",
                    details={
                        "rule_no": int(identity.rule_no),
                        "reason": "enabled_mismatch",
                        "expected": bool(item.enabled),
                        "actual": bool(rule.enabled),
                    },
                )
            )

    # ⑤b E3.1/C5：不变量⑤收紧后的计划事实（每条修订恰有一行计划、plan_hash 可复算、
    # route == plan.planner、版本 stats 的计划事实可重建）。只读、逐条可机械判定。
    plan_violations, plan_warnings = _plan_fact_violations(
        db,
        tenant_id=tenant_id,
        version=version,
        revision_members=enabled_revision_members,
        plan_stats=plan_stats,
    )
    violations.extend(plan_violations)
    warnings.extend(plan_warnings)

    return InvariantReport(
        tenant_id=tenant_id,
        run_id=version.publish_run_id,
        rule_set_id=version.rule_set_id,
        violations=tuple(violations),
        warnings=tuple(warnings),
        members=tuple(members or ()),
        gate=None,
        checked=(
            "version_snapshot",
            "compat_projection",
            "execution_route",
            "execution_plan",
        ),
    )


# ============================================================================
# ⑦ 发布主编排（一次事务；只 flush，绝不 commit）
# ============================================================================


@dataclass(frozen=True)
class PublishOutcome:
    """一次发布的结果（``projection`` 只在真正发布时非空）。"""

    mode: str
    run_id: uuid.UUID
    rule_set_id: uuid.UUID
    version_id: uuid.UUID
    version_no: int
    status: str
    content_hash: str
    item_total: int
    label: str | None
    superseded_version_ids: tuple[uuid.UUID, ...]
    projection: projection.ProjectionResult
    preflight: InvariantReport
    snapshot: InvariantReport
    candidates: int
    groups: int
    revisions_created: int
    groups_created: int
    enabled_candidates: int | None = None
    disabled_candidates: int | None = None

    @property
    def enabled_count(self) -> int:
        return self.candidates if self.enabled_candidates is None else self.enabled_candidates

    @property
    def disabled_count(self) -> int:
        return 0 if self.disabled_candidates is None else self.disabled_candidates

    @property
    def created_rules(self) -> int:
        return int(self.projection.created)

    @property
    def updated_rules(self) -> int:
        return int(self.projection.updated)

    @property
    def disabled_rules(self) -> int:
        return int(self.projection.disabled)

    def as_payload(self) -> dict[str, Any]:
        return {
            "version_id": str(self.version_id),
            "version_no": int(self.version_no),
            "status": self.status,
            "content_hash": self.content_hash,
            "item_total": int(self.item_total),
            "label": self.label,
            "superseded_version_ids": [str(item) for item in self.superseded_version_ids],
            "projection": {
                "created": int(self.projection.created),
                "updated": int(self.projection.updated),
                "unchanged": int(self.projection.unchanged),
                "disabled": int(self.projection.disabled),
                "groups_skipped": int(self.projection.groups_skipped),
            },
            "invariants": {
                "passed": True,
                "preflight": self.preflight.as_payload(),
                "snapshot": self.snapshot.as_payload(),
            },
            "counts": {
                "candidates": int(self.candidates),
                "enabled": int(self.enabled_count),
                "disabled": int(self.disabled_count),
                "coverage_ratio": (
                    self.enabled_count / self.candidates if self.candidates else 0.0
                ),
                "groups": int(self.groups),
                "revisions_created": int(self.revisions_created),
                "groups_created": int(self.groups_created),
            },
        }


@dataclass(frozen=True)
class ShadowPublishOutcome:
    """``shadow`` 档的只读结论（**不写版本、不投影**）。"""

    run_id: uuid.UUID
    rule_set_id: uuid.UUID
    would_publish: bool
    report: InvariantReport

    def as_payload(self) -> dict[str, Any]:
        return {
            "shadow": True,
            "run_id": str(self.run_id),
            "rule_set_id": str(self.rule_set_id),
            "would_publish": bool(self.would_publish),
            "violations": [item.as_payload() for item in self.report.violations],
            "warnings": [dict(item) for item in self.report.warnings],
            "checked": list(self.report.checked),
        }


def _already_running_version(
    db: Session, *, tenant_id: uuid.UUID, run_id: uuid.UUID
) -> RuleSetVersion | None:
    return db.execute(
        select(RuleSetVersion)
        .where(
            RuleSetVersion.tenant_id == tenant_id,
            RuleSetVersion.publish_run_id == run_id,
            RuleSetVersion.status.in_(("publishing", "published")),
        )
        .order_by(RuleSetVersion.version_no.desc())
        .limit(1)
    ).scalar_one_or_none()


def _current_published(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID
) -> RuleSetVersion | None:
    return db.execute(
        select(RuleSetVersion).where(
            RuleSetVersion.tenant_id == tenant_id,
            RuleSetVersion.rule_set_id == rule_set_id,
            RuleSetVersion.status == "published",
        )
    ).scalar_one_or_none()


def publish_run(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    run_id: uuid.UUID,
    mode: str = "on",
    label: str | None = None,
    actor: str | None = None,
    actor_user_id: uuid.UUID | None = None,
    gate_scope: str = "run_only",
    correlation_id: str | None = None,
) -> PublishOutcome | ShadowPublishOutcome:
    """原子发布一个 run（§Q1 的 15 步；``mode='shadow'`` 时只读预检）。

    **不 commit**：事务归路由（唯一一次 ``db.commit()``）。任何异常都不留半批次数据
    （调用方 rollback）；不可变表只 INSERT，回滚不触发不可变触发器。
    """

    if mode not in PUBLISH_EFFECTIVE_MODES:
        raise LifecycleValidationError(
            f"未知发布档位 {mode!r}（允许 {list(PUBLISH_EFFECTIVE_MODES)}）",
            code="publish_mode_invalid",
        )
    if mode == "off":
        raise PublishDisabled(
            "rules.publish_v2_mode=off：发布写入口已关闭",
            details={"run_id": str(run_id), "rule_set_id": str(rule_set_id)},
        )
    if gate_scope not in GATE_SCOPES:
        raise LifecycleValidationError(
            f"未知门禁范围 {gate_scope!r}（允许 {list(GATE_SCOPES)}）", code="gate_scope_invalid"
        )

    run = _load_run(db, tenant_id=tenant_id, run_id=run_id)
    if run.rule_set_id != rule_set_id:
        raise LifecycleValidationError(
            "run 不属于该规则集（跨规则集发布被拒）",
            code="run_rule_set_mismatch",
            details={"run_rule_set_id": str(run.rule_set_id), "rule_set_id": str(rule_set_id)},
        )
    artifact = db.execute(
        select(RuleSourceArtifact).where(
            RuleSourceArtifact.tenant_id == tenant_id,
            RuleSourceArtifact.id == run.source_artifact_id,
        )
    ).scalar_one_or_none()
    if is_shadow_artifact(artifact) or artifact is None:
        raise ShadowArtifactNotPublishable(
            "影子材料（E1.3）所属 run 不得发布",
            details={
                "run_id": str(run_id),
                "artifact_id": str(run.source_artifact_id),
                "extractor_version": getattr(artifact, "extractor_version", None),
            },
        )

    members = _leaf_members(
        db, tenant_id=tenant_id, rule_set_id=rule_set_id, run_id=run_id
    )
    preflight = evaluate_publish_invariants(
        db,
        tenant_id=tenant_id,
        run_id=run_id,
        rule_set_id=rule_set_id,
        members=members,
        gate_scope=gate_scope,
    )

    # ---- shadow 档：只跑预检 + 门禁，零版本写入（§Q6）----
    if mode == "shadow":
        return ShadowPublishOutcome(
            run_id=run_id,
            rule_set_id=rule_set_id,
            would_publish=preflight.passed,
            report=preflight,
        )

    if not preflight.passed:
        raise PublishPreflightFailed(preflight)

    # ---- ① 规则集行锁：串行化同规则集的并发发布 ----
    rule_set = rule_service.get_rule_set(db, tenant_id, rule_set_id, for_update=True)
    if rule_set is None:
        raise LifecycleEntityNotFound("rule_sets", rule_set_id)
    # ---- ② 锁内重读 run：状态与"每 run 至多发布一次" ----
    run = _load_run(db, tenant_id=tenant_id, run_id=run_id, for_update=True)
    if run.status not in ("resolving", "ready_to_publish"):
        raise IllegalStateTransition(
            code="run_not_publishable",
            entity="run",
            entity_id=run_id,
            current_status=run.status,
            target_status="ready_to_publish",
            allowed=("resolving", "ready_to_publish"),
        )
    running = _already_running_version(db, tenant_id=tenant_id, run_id=run_id)
    if running is not None:
        raise ConcurrentStateChange(
            "another_publish_in_progress",
            entity="run",
            entity_id=run_id,
            current_status=run.status,
            target_status="published",
            details={
                "version_id": str(running.id),
                "version_status": running.status,
                "rule_set_id": str(rule_set_id),
            },
        )
    # 锁内**重读**叶子成员（§Q1 步骤 3）：把"预检读了成员、锁前有人补了子候选"的 TOCTOU
    # 窗口关掉——成员集合变了就按新集合重跑一次预检（预检报告是 API 契约的一部分，
    # 不能拿旧集合的结论发布新集合）。
    fresh_members = _leaf_members(
        db, tenant_id=tenant_id, rule_set_id=rule_set_id, run_id=run_id
    )
    if [
        (item.candidate_id, item.enabled, item.disposition_reason_codes)
        for item in fresh_members
    ] != [
        (item.candidate_id, item.enabled, item.disposition_reason_codes)
        for item in members
    ]:
        members = fresh_members
        preflight = evaluate_publish_invariants(
            db,
            tenant_id=tenant_id,
            run_id=run_id,
            rule_set_id=rule_set_id,
            members=members,
            gate_scope=gate_scope,
        )
        if not preflight.passed:
            raise PublishPreflightFailed(preflight)

    enabled_members = tuple(member for member in members if member.enabled)
    disabled_members = tuple(member for member in members if not member.enabled)
    disabled_candidate_ids = tuple(member.candidate_id for member in disabled_members)
    enabled_candidate_ids = {member.candidate_id for member in enabled_members}
    ignored_candidate_ids = tuple(
        candidate_id
        for candidate_id in db.execute(
            select(CandidateRuleRevision.id).where(
                CandidateRuleRevision.tenant_id == tenant_id,
                CandidateRuleRevision.rule_set_id == rule_set_id,
                CandidateRuleRevision.run_id == run_id,
            )
        ).scalars()
        if candidate_id not in enabled_candidate_ids
    )

    # ---- ③a 执行计划：对**同一批 AST** 再编译一次（纯函数；同输入 ⇒ 同 plan_hash）----
    #   - 任一 ``non_executable`` ⇒ 整体回滚（此处尚未写任何行，拒绝是"零写入"的）；
    #   - census 与 run 侧对账：不等即回滚；run 侧缺 census（旧 run / 手搓 run）时无法比较，
    #     登记 warning（不假装相等，也不假装漂移）。
    plans = member_plans(enabled_members)
    not_executable = sorted(
        member.rule_key
        for member in enabled_members
        if plans[member.candidate_id].status == "non_executable"
    )
    if not_executable:
        reason_codes = sorted(
            {
                item.reason_code
                for member in enabled_members
                for item in plans[member.candidate_id].findings
                if item.blocking
            }
        )
        raise PlanCompilationFailed(
            "计划编译判 non_executable，发布被拒"
            f"（{len(not_executable)} 条；reason_codes={reason_codes}）",
            details={
                "run_id": str(run_id),
                "rule_set_id": str(rule_set_id),
                "rule_keys": not_executable[:_MAX_VIOLATION_IDS],
                "reason_codes": reason_codes[:_MAX_VIOLATION_IDS],
            },
        )
    census = _member_census(enabled_members, plans)
    run_census = _run_side_census(db, tenant_id=tenant_id, run_id=run_id)
    run_plans = run_census.get("plans") if isinstance(run_census, Mapping) else None
    publish_plans = census.get("plans") if isinstance(census, Mapping) else None
    drifted_enabled_rule_keys = sorted(
        key
        for key, value in dict(publish_plans or {}).items()
        if not isinstance(run_plans, Mapping) or run_plans.get(key) != value
    )
    same_plan_keys = isinstance(run_plans, Mapping) and set(run_plans) == set(
        dict(publish_plans or {})
    )
    census_drift = bool(drifted_enabled_rule_keys) or (
        same_plan_keys and run_census is not None and run_census != census
    )
    if run_census is not None and census_drift:
        drifted_rule_keys = sorted(
            key for key in drifted_enabled_rule_keys
        )
        run_set_hash = _text(run_census.get("plan_set_hash")) or "<missing>"
        publish_set_hash = str(census["plan_set_hash"])
        raise PlanCensusDrift(
            "run 侧计划 census 与发布侧重算的 census 不一致，发布被拒"
            f"（run_side={run_set_hash} publish_side={publish_set_hash}）",
            details={
                "run_id": str(run_id),
                "rule_set_id": str(rule_set_id),
                "run_side_plan_set_hash": run_set_hash,
                "publish_side_plan_set_hash": publish_set_hash,
                "run_side_plan_total": run_census.get("plan_total"),
                "publish_side_plan_total": census.get("plan_total"),
                "drifted_rule_keys": drifted_rule_keys[:_MAX_VIOLATION_IDS],
            },
        )
    # 路由降级：非阻塞 Finding（预检的 warning 由 ``evaluate_publish_invariants`` 给出）。
    # 返回值只用于把"哪几条被降级"带进审计可见的 Finding 证据（见 `_emit_route_downgraded`）。
    _emit_route_downgraded(
        db,
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        run_id=run_id,
        members=enabled_members,
        plans=plans,
    )

    # ---- ③④⑤ identity + revision（先注入 metadata，再算哈希）----
    identities: dict[uuid.UUID, RuleIdentity] = {}
    revisions: dict[uuid.UUID, RuleRevision] = {}
    revisions_created = 0
    created_revision_ids: set[uuid.UUID] = set()
    for member in members:
        identity = _get_or_create_identity(
            db, tenant_id=tenant_id, rule_set=rule_set, member=member
        )
        identities[member.candidate_id] = identity
        ast = _inject_publish_metadata(
            member.ast,
            member=member,
            run_id=run_id,
            route=(plans[member.candidate_id].planner if member.enabled else None),
        )
        revision, created = _get_or_create_revision(
            db,
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            identity=identity,
            member=member,
            ast=ast,
            actor=actor,
        )
        revisions[member.candidate_id] = revision
        if created:
            revisions_created += 1
            created_revision_ids.add(revision.id)

    # ---- ⑥ 组修订（按 group_id 分组；成员 = 本批次叶子候选）----
    groups: dict[str, RuleGroupRevision] = {}
    groups_created = 0
    created_group_revision_ids: set[uuid.UUID] = set()
    for group_id, group_members in sorted(_group_members(members).items()):
        if _group_membership_violations(group_members):
            continue
        group_revision, created = _get_or_create_group_revision(
            db,
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            group_id=group_id,
            group_kind=_text(group_members[0].group_kind),
            threshold=group_members[0].at_least_n,
            member_revisions=[revisions[item.candidate_id] for item in group_members],
            actor=actor,
        )
        groups[group_id] = group_revision
        if created:
            groups_created += 1
            created_group_revision_ids.add(group_revision.id)

    # ---- ⑦⑧ draft 版本 + 成员 ----
    parent = _current_published(db, tenant_id=tenant_id, rule_set_id=rule_set_id)
    version = create_draft_version(
        db,
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        source="compiler",
        label=label,
        created_by=actor,
        publish_run_id=run_id,
        parent_version_id=parent.id if parent is not None else None,
    )
    ordinal = 0
    for member in members:
        ordinal += 1
        add_version_item(
            db,
            tenant_id=tenant_id,
            version_id=version.id,
            rule_revision_id=revisions[member.candidate_id].id,
            ordinal=ordinal,
            enabled=member.enabled,
        )
    grouped_members = _group_members(members)
    for group_id in sorted(groups):
        ordinal += 1
        add_version_item(
            db,
            tenant_id=tenant_id,
            version_id=version.id,
            rule_group_revision_id=groups[group_id].id,
            ordinal=ordinal,
            enabled=all(item.enabled for item in grouped_members[group_id]),
        )

    # ---- ⑨⑩ content_hash 与 stats 必须在 draft→publishing 之前定稿 ----
    refresh_version_content_hash(db, tenant_id=tenant_id, version_id=version.id)
    stats_result = recompute_version_stats(db, version.id, tenant_id=tenant_id, persist=True)
    disabled_by_reason: dict[str, int] = {}
    for member in disabled_members:
        for reason_code in member.disposition_reason_codes:
            disabled_by_reason[reason_code] = disabled_by_reason.get(reason_code, 0) + 1
    version.stats = {
        **dict(version.stats or {}),
        "candidate_total": len(members),
        "candidate_enabled": len(enabled_members),
        "candidate_disabled": len(disabled_members),
        "coverage_ratio": len(enabled_members) / len(members) if members else 0.0,
        "disabled_by_reason": dict(sorted(disabled_by_reason.items())),
    }
    db.flush()
    # **显式断言，而不是靠调用顺序**：``recompute_version_stats`` 对已发布版本只返回
    # ``persisted=False`` **不抛**，所以一旦将来有人把发布与 stats 的顺序调换，这里会静默
    # 产出空 stats（版本冻结后永远补不回来）。两条断言把它变成发布前的硬门：
    #   ① stats 必须真的落库（persisted=True）；
    #   ② 落库结果必须与只读重算逐键一致、content_hash 也和成员摘要一致。
    if not stats_result.persisted:
        raise LifecycleValidationError(
            "版本 stats 未能在发布前定稿（persist=False）",
            code="version_stats_not_finalized",
            details={"version_id": str(version.id)},
        )
    verify_stats = recompute_version_stats(
        db, version.id, tenant_id=tenant_id, persist=False
    )
    if dict(verify_stats.counts) != dict(stats_result.counts):
        raise LifecycleValidationError(
            "版本 stats 在发布前不稳定（落库值与重算值不一致）",
            code="version_stats_not_finalized",
            details={
                "version_id": str(version.id),
                "drifted": sorted(
                    key
                    for key in set(stats_result.counts) | set(verify_stats.counts)
                    if stats_result.counts.get(key) != verify_stats.counts.get(key)
                )[:_MAX_VIOLATION_IDS],
            },
        )
    if verify_stats.content_hash_computed != str(version.content_hash):
        raise LifecycleValidationError(
            "版本 content_hash 与成员摘要不一致（发布前必须定稿）",
            code="content_hash_mismatch",
            details={
                "version_id": str(version.id),
                "stored": str(version.content_hash),
                "computed": str(verify_stats.content_hash_computed),
            },
        )

    # ---- ⑩a E3.1/C5：对**已建 RuleRevision** 的同批 AST 再编译一次 ----
    # 同输入必然同 ``plan_hash``（纯函数）；不一致说明"注入 metadata 改变了计划"这类缺陷，
    # 此时宁可整个回滚也不能把对不上的计划写成事实。之后的行与 stats 都用**修订侧**计划。
    for member in enabled_members:
        revision = revisions[member.candidate_id]
        revision_plan = compile_execution_plan(
            revision.canonical_ast if isinstance(revision.canonical_ast, Mapping) else {}
        )
        if revision_plan.plan_hash != plans[member.candidate_id].plan_hash:
            raise PlanCompilationFailed(
                "计划哈希在候选 AST 与修订 AST 之间不稳定（同一输入必须同哈希）",
                details={
                    "run_id": str(run_id),
                    "rule_set_id": str(rule_set_id),
                    "rule_key": member.rule_key,
                    "reason_codes": ["e31_plan_hash_unstable"],
                },
            )
        plans[member.candidate_id] = revision_plan
    census = _member_census(enabled_members, plans)

    # ---- ⑩b E3.1/C5：计划行 + 版本级计划事实（**必须在 publishing 之前**）----
    # 计划行只 INSERT（不可变表：UPDATE/DELETE 由 ORM 守卫 + DB 触发器双拒）。同一修订 +
    # 同一编译器重复发布是**幂等冲突**（同内容必然同 plan_hash），故 ON CONFLICT DO NOTHING
    # ——"重发旧内容"复用旧修订时不得因此炸掉整个发布。
    for member in enabled_members:
        revision = revisions[member.candidate_id]
        plan = plans[member.candidate_id]
        db.execute(
            pg_insert(RuleExecutionPlan)
            .values(
                tenant_id=tenant_id,
                rule_set_id=rule_set_id,
                rule_revision_id=revision.id,
                rule_key=member.rule_key,
                atomic_id=member.atomic_id,
                content_hash=revision.content_hash,
                **plan.as_row(),
            )
            .on_conflict_do_nothing(
                index_elements=[
                    "tenant_id",
                    "rule_revision_id",
                    "plan_schema_version",
                    "compiler_version",
                ]
            )
        )
    db.flush()
    version.stats = {
        **dict(version.stats or {}),
        "plan_set_hash": census["plan_set_hash"],
        PLAN_CENSUS_PAYLOAD_KEY: census,
    }
    db.flush()

    # ---- ⑪⑫ 门禁 + 两步法发布（publish_version 内部再查一次门禁，防 TOCTOU）----
    if run.status == "resolving":
        mark_ready_to_publish(
            db,
            tenant_id=tenant_id,
            run_id=run_id,
            rule_set_id=rule_set_id,
            scope=gate_scope,
            actor_user_id=actor_user_id,
            correlation_id=correlation_id,
            ignored_candidate_ids=ignored_candidate_ids,
        )
    result = publish_version(
        db,
        tenant_id=tenant_id,
        version_id=version.id,
        actor_user_id=actor_user_id,
        published_by=actor,
        gate_scope=gate_scope,
        gate_rule_set_id=rule_set_id,
        refresh_hash=False,
        correlation_id=correlation_id,
        ignored_candidate_ids=ignored_candidate_ids,
    )

    # ---- ⑬ 兼容投影：失败 ⇒ 整个发布回滚（不做 degraded）----
    try:
        projected = projection.project_version(
            db, tenant_id=tenant_id, version_id=version.id, actor=actor
        )
    except Exception as exc:  # noqa: BLE001 - 投影失败必须让整个事务回滚
        raise ProjectionFailed(
            f"{type(exc).__name__}: {exc}",
            details={"version_id": str(version.id), "error_type": type(exc).__name__},
        ) from exc

    # ---- ⑭ 发布后快照断言（不变量⑥⑧）----
    snapshot = assert_version_snapshot(
        db,
        tenant_id=tenant_id,
        version_id=version.id,
        members=members,
        created_revision_ids=created_revision_ids,
        created_group_revision_ids=created_group_revision_ids,
    )
    if not snapshot.passed:
        raise VersionSnapshotMismatch(snapshot)

    return PublishOutcome(
        mode=mode,
        run_id=run_id,
        rule_set_id=rule_set_id,
        version_id=version.id,
        version_no=int(result.version_no),
        status=str(result.status),
        content_hash=str(result.content_hash),
        item_total=len(members) + len(groups),
        label=label,
        superseded_version_ids=tuple(result.superseded_version_ids),
        projection=projected,
        preflight=preflight,
        snapshot=snapshot,
        candidates=len(members),
        enabled_candidates=len(enabled_members),
        disabled_candidates=len(disabled_members),
        groups=len(groups),
        revisions_created=revisions_created,
        groups_created=groups_created,
    )


# ============================================================================
# ⑧ revalidate：只重跑**可重入的确定性层**（不新建 run、不重跑 LLM）
# ============================================================================

#: 本批 revalidate **不**重跑的层（如实上报，绝不静默；理由见 :func:`revalidate_run`）。
REVALIDATE_NOT_RERUN: tuple[str, ...] = (
    "field_validation",
    "semantic_dedup",
    "ontology_resolution",
    "findings",
)


@dataclass(frozen=True)
class RevalidateOutcome:
    """一次 revalidate 的结果。"""

    run_id: uuid.UUID
    attempt: int
    status: str
    candidates: int
    errors: int
    warnings: int
    error_codes: tuple[str, ...]
    field_validation_status: str | None
    revalidated_at: datetime
    #: 结转来源：字段校验结论来自**哪一个 attempt**（``None`` = 本次没有字段校验结论）。
    #: 前端/运维据此区分"本次重算"与"上一 attempt 结转"；结转结论**会被发布门
    #: 当作本次结论使用**（不变量⑨），所以必须可见。
    field_validation_carried_from: int | None = None
    not_rerun: tuple[str, ...] = REVALIDATE_NOT_RERUN
    notes: tuple[str, ...] = ()

    def as_payload(self) -> dict[str, Any]:
        return {
            "run_id": str(self.run_id),
            "attempt": int(self.attempt),
            "status": self.status,
            "checked_candidates": int(self.candidates),
            "errors": int(self.errors),
            "warnings": int(self.warnings),
            "error_codes": list(self.error_codes),
            "field_validation_status": self.field_validation_status,
            "field_validation_carried_from": self.field_validation_carried_from,
            "revalidated_at": self.revalidated_at.isoformat(),
            "not_rerun": list(self.not_rerun),
            "notes": list(self.notes),
        }


def _write_revalidate_stage(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    run_id: uuid.UUID,
    attempt: int,
    stage: str,
    status: str,
    payload: Mapping[str, Any],
    input_digest: str,
    output_digest: str | None = None,
    reason_code: str | None = None,
    candidate_id: uuid.UUID | None = None,
) -> RuleCompilationStage:
    """新增一条阶段行（**只 INSERT**；不可变表永不 UPDATE）。"""

    row = RuleCompilationStage(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        run_id=run_id,
        candidate_id=candidate_id,
        stage=stage,
        attempt=int(attempt),
        status=status,
        reason_code=reason_code,
        input_digest=str(input_digest)[:64],
        output_digest=str(output_digest)[:64] if output_digest else None,
        payload=dict(payload),
        model_snapshot={},
        prompt_snapshot={},
    )
    db.add(row)
    db.flush()
    return row


def revalidate_run(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID,
    force: bool = False,
    actor_user_id: uuid.UUID | None = None,
) -> RevalidateOutcome:
    """重跑**确定性 AST 校验**并追加新 ``attempt`` 的阶段行（不新建 run、不重跑 LLM）。

    范围裁决（**与计划 §Q7 的偏离，如实登记**）：计划列的"重跑集合"是
    ``validator`` / ``field_validation`` / ``semantic_dedup 确定性层`` /
    ``ontology_resolution 确定性层`` / ``finding 重算``。本轮**只重跑 validator**，
    理由是可复现性而不是省事：

    - ``field_validation`` 需要 run 快照里的**校验计划**，而计划只在 ``CompileRequest``
      内冻结点进 config hash，**未落库**（run 只存 skill 身份摘要）。按当前 Skill 表现算
      会得到与本次 run 不同的计划 ⇒ 用"新计划"的结论冒充"本 run 的计划结论"是伪造。
      故本轮**原样结转**上一 attempt 的 ``field_validation`` 块（带 ``carried_from_attempt``），
      并在 AST 摘要变化时降级为 ``stale``（只可能更阻塞，绝不静默放行）；
    - ``semantic_dedup`` / ``ontology_resolution`` 的确定性层输入是**本轮解析草案与原子的
      内存态**（``CompilerCapture`` 的 drafts / refs / clause map），run 表里没有这些快照；
      重建它们只能靠再解析（= 重跑 LLM），那正是 ``POST …/compilations?force=true`` 的语义；
    - ``finding`` 重算同理：Finding 的指纹来自上面的结论，而不是候选 AST 的纯函数。

    状态守卫：``resolving`` 直接重跑；``ready_to_publish`` 未 ``force`` ⇒
    ``run_already_ready``；``force=true`` 时经 ``INTERNAL_TRANSITIONS`` 的合法边降回
    ``resolving`` 再重算（run 的 `ready` 结论已因重算而失效）。
    """

    run = _load_run(db, tenant_id=tenant_id, run_id=run_id)
    if run.status == "ready_to_publish":
        if not force:
            raise IllegalStateTransition(
                code="run_already_ready",
                entity="run",
                entity_id=run_id,
                current_status=run.status,
                target_status="resolving",
                allowed=("resolving",),
                details={"hint": "已就绪的 run 需显式 force=true 才会重算"},
            )
        lcs_transition_run(
            db,
            tenant_id=tenant_id,
            run_id=run_id,
            target_status="resolving",
            reason_code="ready_invalidated_by_open_blocking_finding",
            expected_statuses=("ready_to_publish",),
            allow_internal=True,
            actor_user_id=actor_user_id,
        )
        run = _load_run(db, tenant_id=tenant_id, run_id=run_id)
    elif run.status != "resolving":
        raise IllegalStateTransition(
            code="run_not_revalidatable",
            entity="run",
            entity_id=run_id,
            current_status=run.status,
            target_status="resolving",
            allowed=("resolving", "ready_to_publish"),
        )

    rule_set_id = run.rule_set_id
    members = _leaf_members(db, tenant_id=tenant_id, rule_set_id=rule_set_id, run_id=run_id)
    attempt = (
        int(
            db.execute(
                select(func.max(RuleCompilationStage.attempt)).where(
                    RuleCompilationStage.tenant_id == tenant_id,
                    RuleCompilationStage.run_id == run_id,
                )
            ).scalar_one_or_none()
            or 0
        )
        + 1
    )
    asts = [dict(member.ast) for member in members]
    digest_payload = {
        "stage": "validator",
        "attempt": attempt,
        "revalidate": True,
        "asts": sorted(hash_canonical_ast(ast) for ast in asts),
    }
    asts_digest = hashlib.sha256(
        json.dumps(digest_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()

    report = validate_batch(asts, mode="compiler")
    previous = latest_stage_payload(db, tenant_id=tenant_id, run_id=run_id, stage="validator")
    field_block: dict[str, Any] | None = None
    field_status: str | None = None
    field_carried_from: int | None = None
    if isinstance(previous, Mapping) and isinstance(previous.get("field_validation"), Mapping):
        field_block = dict(previous["field_validation"])
        previous_digest = _text(previous.get("asts_digest"))
        if previous_digest and previous_digest != asts_digest:
            field_block["status"] = "degraded"
            field_block["stale_reason"] = "ast_changed_since_field_validation"
        field_block["carried_from_attempt"] = previous.get("attempt")
        raw_carried = field_block.get("carried_from_attempt")
        field_carried_from = (
            int(raw_carried) if isinstance(raw_carried, int) and not isinstance(raw_carried, bool) else None
        )
        field_status = _text(field_block.get("status")) or None

    status = "ok" if report.errors == 0 else "degraded"
    payload: dict[str, Any] = {
        "attempt": attempt,
        "revalidate": True,
        "candidates": len(asts),
        "errors": int(report.errors),
        "warnings": int(report.warnings),
        "mode": report.mode,
        "asts_digest": asts_digest,
        "error_codes": sorted({issue.rule_id for issue in report.error_issues})[
            :_MAX_VIOLATION_IDS
        ],
        "warning_codes": sorted({issue.rule_id for issue in report.warning_issues})[
            :_MAX_VIOLATION_IDS
        ],
    }
    if field_block is not None:
        payload["field_validation"] = field_block
    now = _utcnow()
    _write_revalidate_stage(
        db,
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        run_id=run_id,
        attempt=attempt,
        stage="validator",
        status=status,
        payload=payload,
        input_digest=asts_digest,
        output_digest=hashlib.sha256(
            json.dumps(
                {"digest": asts_digest, "errors": int(report.errors)},
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest(),
    )
    for index, member in enumerate(members):
        per_candidate_errors = sum(
            1
            for issue in report.reports[index].issues
            if issue.severity == "error"
        ) if index < len(report.reports) else 0
        per_candidate_warnings = sum(
            1
            for issue in report.reports[index].issues
            if issue.severity == "warning"
        ) if index < len(report.reports) else 0
        _write_revalidate_stage(
            db,
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            run_id=run_id,
            attempt=attempt,
            stage="validator",
            status="ok" if per_candidate_errors == 0 else "degraded",
            reason_code=None if per_candidate_errors == 0 else "validation_failed",
            payload={
                "attempt": attempt,
                "revalidate": True,
                "errors": per_candidate_errors,
                "warnings": per_candidate_warnings,
                "error_codes": sorted(
                    {
                        issue.rule_id
                        for issue in report.reports[index].error_issues
                    }
                )[:_MAX_VIOLATION_IDS]
                if index < len(report.reports)
                else [],
            },
            input_digest=hashlib.sha256(
                json.dumps(
                    {"revision": member.rule_key, "digest": asts_digest}, sort_keys=True
                ).encode("utf-8")
            ).hexdigest(),
            candidate_id=member.candidate_id,
        )
    recompute_run_stats(db, run_id, tenant_id=tenant_id, persist=True, actor_user_id=actor_user_id)

    return RevalidateOutcome(
        run_id=run_id,
        attempt=attempt,
        status=status,
        candidates=len(asts),
        errors=int(report.errors),
        warnings=int(report.warnings),
        error_codes=tuple(sorted({issue.rule_id for issue in report.error_issues})),
        field_validation_status=field_status,
        field_validation_carried_from=field_carried_from,
        revalidated_at=now,
        notes=(
            "只重跑确定性 AST 校验；字段校验结论按上一 attempt 结转（AST 变化时降级为 stale）；"
            "**结转结论会被发布门当作本次结论使用**（不变量⑨：status≠ok 即阻塞发布）",
            "需要重跑 LLM 阶段（parser/splitter/critic/self_repair）请用 POST …/compilations?force=true",
        ),
    )


# ============================================================================
# ⑨ 版本 diff（按**规则身份**比对，不按版本成员行 id）
# ============================================================================


def _version_item_index(
    db: Session, *, tenant_id: uuid.UUID, version: RuleSetVersion
) -> dict[str, dict[str, Any]]:
    """``rule_key`` → 成员摘要（规则按 identity.rule_key，组按 group_key）。"""

    index: dict[str, dict[str, Any]] = {}
    items = list(
        db.execute(
            select(RuleSetVersionItem)
            .where(
                RuleSetVersionItem.tenant_id == tenant_id,
                RuleSetVersionItem.rule_set_version_id == version.id,
            )
            .order_by(RuleSetVersionItem.ordinal.asc())
        )
        .scalars()
        .all()
    )
    for item in items:
        if item.rule_revision_id is not None:
            revision = db.execute(
                select(RuleRevision).where(
                    RuleRevision.tenant_id == tenant_id,
                    RuleRevision.id == item.rule_revision_id,
                )
            ).scalar_one_or_none()
            if revision is None:
                continue
            identity = db.execute(
                select(RuleIdentity).where(
                    RuleIdentity.tenant_id == tenant_id,
                    RuleIdentity.id == revision.rule_identity_id,
                )
            ).scalar_one_or_none()
            if identity is None:
                continue
            ast = revision.canonical_ast if isinstance(revision.canonical_ast, Mapping) else {}
            index[str(identity.rule_key)] = {
                "kind": "rule",
                "ordinal": int(item.ordinal),
                "enabled": bool(item.enabled),
                "revision_id": str(revision.id),
                "group_id": None,
                "content_hash": str(revision.content_hash),
                "ast": dict(ast),
            }
            continue
        group = db.execute(
            select(RuleGroupRevision).where(
                RuleGroupRevision.tenant_id == tenant_id,
                RuleGroupRevision.id == item.rule_group_revision_id,
            )
        ).scalar_one_or_none()
        if group is None:
            continue
        index[str(group.group_key)] = {
            "kind": "group",
            "ordinal": int(item.ordinal),
            "enabled": bool(item.enabled),
            "revision_id": str(group.id),
            "group_id": str(group.id),
            "content_hash": None,
            "ast": {},
            "logic": group.logic,
            "threshold": group.threshold,
        }
    return index


def _field_changes(
    base: Any, target: Any, *, path: str = "$", limit: int = 200
) -> list[dict[str, Any]]:
    """规范化 AST 的递归逐字段差异（路径语法 ``$.a.b[0]``，与 E2.1 ``field_path`` 同形）。"""

    changes: list[dict[str, Any]] = []
    if len(changes) >= limit:
        return changes
    if isinstance(base, Mapping) and isinstance(target, Mapping):
        for key in sorted(set(base) | set(target)):
            if key not in base:
                changes.append({"field_path": f"{path}.{key}", "from": None, "to": target[key]})
            elif key not in target:
                changes.append({"field_path": f"{path}.{key}", "from": base[key], "to": None})
            else:
                changes.extend(
                    _field_changes(base[key], target[key], path=f"{path}.{key}", limit=limit)
                )
            if len(changes) >= limit:
                return changes
        return changes
    if isinstance(base, (list, tuple)) and isinstance(target, (list, tuple)):
        for index in range(max(len(base), len(target))):
            left = base[index] if index < len(base) else None
            right = target[index] if index < len(target) else None
            changes.extend(
                _field_changes(left, right, path=f"{path}[{index}]", limit=limit)
            )
            if len(changes) >= limit:
                return changes
        return changes
    if base != target:
        changes.append({"field_path": path, "from": base, "to": target})
    return changes[:limit]


@dataclass(frozen=True)
class VersionDiffOutcome:
    """两个版本的差异（``base`` = 参照版，``target`` = 目标版）。"""

    base: RuleSetVersion
    target: RuleSetVersion
    content_hash_equal: bool
    items: Mapping[str, Any]
    revisions: Mapping[str, Any]
    truncated: bool

    def as_payload(self) -> dict[str, Any]:
        def side(version: RuleSetVersion) -> dict[str, Any]:
            return {
                "version_id": str(version.id),
                "version_no": int(version.version_no),
                "content_hash": str(version.content_hash),
                "status": version.status,
            }

        return _jsonable(
            {
                "base": side(self.base),
                "target": side(self.target),
                "content_hash_equal": self.content_hash_equal,
                "items": dict(self.items),
                "revisions": dict(self.revisions),
                "truncated": self.truncated,
            }
        )


def diff_versions(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    base_version_id: uuid.UUID,
    target_version_id: uuid.UUID,
    limit: int = 500,
) -> VersionDiffOutcome:
    """按规则身份比对两个版本（``a == b`` ⇒ 空集合；成员 > ``limit`` ⇒ ``truncated``）。"""

    def _load(version_id: uuid.UUID) -> RuleSetVersion:
        row = db.execute(
            select(RuleSetVersion).where(
                RuleSetVersion.tenant_id == tenant_id, RuleSetVersion.id == version_id
            )
        ).scalar_one_or_none()
        if row is None:
            raise LifecycleEntityNotFound("rule_set_versions", version_id)
        return row

    base = _load(base_version_id)
    target = _load(target_version_id)
    base_index = _version_item_index(db, tenant_id=tenant_id, version=base)
    target_index = _version_item_index(db, tenant_id=tenant_id, version=target)

    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    reordered: list[dict[str, Any]] = []
    toggled: list[dict[str, Any]] = []
    changed: list[dict[str, Any]] = []
    for key in sorted(set(base_index) | set(target_index)):
        left = base_index.get(key)
        right = target_index.get(key)
        if left is None and right is not None:
            added.append(
                {
                    "rule_key": key,
                    "ordinal": right["ordinal"],
                    "kind": right["kind"],
                    "revision_id": right["revision_id"],
                    "statement": _text((right.get("ast") or {}).get("statement")),
                }
            )
            continue
        if right is None and left is not None:
            removed.append(
                {
                    "rule_key": key,
                    "ordinal": left["ordinal"],
                    "kind": left["kind"],
                    "revision_id": left["revision_id"],
                    "statement": _text((left.get("ast") or {}).get("statement")),
                }
            )
            continue
        assert left is not None and right is not None
        if int(left["ordinal"]) != int(right["ordinal"]):
            reordered.append(
                {
                    "rule_key": key,
                    "from_ordinal": int(left["ordinal"]),
                    "to_ordinal": int(right["ordinal"]),
                }
            )
        if bool(left["enabled"]) != bool(right["enabled"]):
            toggled.append(
                {
                    "rule_key": key,
                    "enabled_from": bool(left["enabled"]),
                    "enabled_to": bool(right["enabled"]),
                }
            )
        if str(left.get("content_hash") or "") != str(right.get("content_hash") or ""):
            from ..rule_ir.canonicalize import canonicalize_ast

            left_ast = canonicalize_ast(left.get("ast") or {"schema_version": "2.0"})
            right_ast = canonicalize_ast(right.get("ast") or {"schema_version": "2.0"})
            changed.append(
                {
                    "rule_key": key,
                    "from_revision_id": left["revision_id"],
                    "to_revision_id": right["revision_id"],
                    "from_hash": left.get("content_hash"),
                    "to_hash": right.get("content_hash"),
                    "field_changes": _field_changes(left_ast, right_ast),
                }
            )

    total = len(added) + len(removed) + len(reordered) + len(toggled) + len(changed)
    truncated = total > int(limit)
    return VersionDiffOutcome(
        base=base,
        target=target,
        content_hash_equal=str(base.content_hash) == str(target.content_hash),
        items={
            "added": added[:limit],
            "removed": removed[:limit],
            "reordered": reordered[:limit],
            "toggled": toggled[:limit],
        },
        revisions={"changed": changed[:limit]},
        truncated=truncated,
    )
