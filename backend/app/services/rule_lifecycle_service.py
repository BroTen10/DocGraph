# -*- coding: utf-8 -*-
"""规则生命周期仓储与状态机（Task E1.2）。

本模块是 E1.1 数据底座（11 张表 + ORM/DB 双层守卫）**唯一的状态写入通道**：
路由与其它服务不得直接改 ``status`` 字段，一律经这里的转换函数 / 写路径。

四件事：

1. **四个状态机**（``RUN_TRANSITIONS`` / ``CANDIDATE_TRANSITIONS`` / ``FINDING_TRANSITIONS`` /
   ``VERSION_TRANSITIONS``）：每条边都带**允许的原因码**，非法转换一律
   :class:`IllegalStateTransition`。状态词表只在 ``models.rule_lifecycle``（单一真源），
   本模块的转换表是唯一副本，自检测试锁定 ``set(表) == set(词表)``。
2. **并发控制 = CAS（compare-and-set）**：``UPDATE ... WHERE status IN (期望集合) RETURNING id``
   + ``synchronize_session="fetch"``，**不加列**（D12）；发布另加规则集行锁串行化。
3. **blocking 门禁唯一入口**：``open_blocking_findings`` / ``evaluate_publish_gate``，
   主查询显式写 ``blocking IS TRUE AND status = 'open'`` 以命中部分索引
   ``ix_rule_findings_open_blocking``。
4. **可审计、无正文**：状态变化写 ``audit_logs``，``metadata`` 只放枚举 / 短标量 / sha256
   （``_safe_metadata`` 在代码层强制，正文进不来）。
5. **状态只能经服务层改**：``RuleCompilationRun`` / ``CandidateRuleRevision`` / ``RuleFinding``
   的 ``status`` 属性变更由 ``before_flush`` 守卫拦住（``status_change_requires_service``），
   只有生命周期转换上下文（本模块公开入口自动开启）或 E1.1 的
   ``rule_lifecycle_maintenance`` 维护上下文放行。

事务约定（D7）：**本模块的函数一律不 commit**，事务归调用方；``publish_version`` 用两次
``flush()`` 满足"先腾位再上位"的两步法（部分唯一索引不可延迟）。

**已知边界**（与 E1.1 的思维链守卫同级）：ORM 守卫拦不住 raw SQL / Core ``update()``
（服务自身的 CAS 正走 Core，所以天然不受影响）；``INSERT`` 一条初始状态也不在守卫范围内。
"所有状态变化经过服务层"目前是**ORM 层强制 + 约定**，DB 触发器属后续硬化任务。
"""

from __future__ import annotations

import functools
import hashlib
import re
import uuid
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from sqlalchemy import Select, event, func, select, true, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from ..models import (
    AuditLog,
    CandidateRuleRevision,
    FindingResolution,
    RuleCompilationRun,
    RuleCompilationStage,
    RuleFinding,
    RuleGroupRevision,
    RuleGroupRevisionItem,
    RuleRevision,
    RuleSetVersion,
    RuleSetVersionItem,
)
from ..models.rule_lifecycle import (
    CANDIDATE_STATUSES,
    COMPILATION_RUN_STATUSES,
    FINDING_STATUSES,
    REASON_CODE_PATTERN_TEXT,
    VERSION_STATUSES,
)
from ..models.rule_lifecycle_guards import (
    MAINTENANCE_INFO_KEY,
    find_chain_of_thought_key,
)
from ..schemas.rule_lifecycle import (
    APPLICABILITY_SCOPES,
    MAX_APPLICABILITY_REFS,
    ApplicabilitySpec,
    FindingUpsertInput,
    RationaleSpec,
    ResolutionRequest,
    RunStatsClaim,
    UndoResolutionRequest,
    WaiverRequest,
)
from . import audit_service, refactor_metrics, rule_service
from .rule_compiler_stages import PARSER_STAGE, SEMANTIC_DEDUP_STAGE
from .rule_lifecycle_hash import (
    ACTIVE_FINDING_STATUSES,
    REOPEN_FINDING_STATUSES,
    FindingSnapshot,
    VersionItemDigest,
    canonical_json,
    compute_finding_fingerprint,
    hash_group_revision,
    hash_version_content,
    plan_finding_upsert,
)

# ============================================================================
# C1-① 转换表（唯一副本；词表真源在 models.rule_lifecycle）
# ============================================================================

#: 取消原因码（三条流水线共用的同一组）。
_RUN_CANCEL_REASONS: tuple[str, ...] = ("cancelled_by_request", "superseded_by_new_run")

#: RuleCompilationRun：``from -> {to: (原因码...)}``。终态 ``failed`` / ``cancelled`` 无出边。
RUN_TRANSITIONS: dict[str, dict[str, tuple[str, ...]]] = {
    "pending": {
        "parsing": ("run_started",),
        "cancelled": _RUN_CANCEL_REASONS,
        "failed": ("source_artifact_unavailable", "input_invalid"),
    },
    "parsing": {
        "validating": ("parse_stage_completed",),
        "failed": ("parse_error", "provider_unavailable", "timeout"),
        "cancelled": _RUN_CANCEL_REASONS,
    },
    "validating": {
        "resolving": ("validation_stage_completed",),
        "failed": ("validation_error", "provider_unavailable", "timeout"),
        "cancelled": _RUN_CANCEL_REASONS,
    },
    "resolving": {
        "ready_to_publish": ("publish_gate_passed",),
        "failed": ("resolution_error", "provider_unavailable", "timeout"),
        "cancelled": _RUN_CANCEL_REASONS,
    },
    # D2：新 blocking Finding 让"已就绪"的 run 退回 resolving（仅服务内部触发）
    "ready_to_publish": {"resolving": ("ready_invalidated_by_open_blocking_finding",)},
    "failed": {},
    "cancelled": {},
}

#: CandidateRuleRevision：D3 ``accepted`` 非终态；唯一终态是 ``rejected``。
CANDIDATE_TRANSITIONS: dict[str, dict[str, tuple[str, ...]]] = {
    "parsed": {"validating": ("candidate_validation_started",)},
    "validating": {
        "self_repairing": ("self_repair_requested",),
        "accepted": ("candidate_validated",),
        "escalated": (
            "repair_budget_exhausted",
            "human_decision_required",
            "low_confidence",
        ),
        "rejected": (
            "candidate_invalid",
            "duplicate_of_existing_rule",
            "conflict_unresolvable",
        ),
    },
    "self_repairing": {
        "validating": ("self_repair_completed",),
        "escalated": ("repair_budget_exhausted", "repair_failed"),
        "rejected": ("candidate_invalid",),
    },
    "escalated": {
        "accepted": ("escalation_resolved_accept",),
        "rejected": ("escalation_resolved_reject",),
        "self_repairing": ("recompile_requested",),
    },
    # 仅 undo_resolution 触发（E6.2 撤销处置 → 候选退回重编译）
    "accepted": {
        "escalated": ("resolution_undone",),
        "self_repairing": ("recompile_requested",),
    },
    "rejected": {},
}

#: Finding 的 reopen 原因码（4 个稳定终态 → open）。
FINDING_REOPEN_REASONS: tuple[str, ...] = (
    "finding_reopened_by_refind",
    "resolution_undone",
    "waiver_revoked",
    "waiver_expired",
)

#: RuleFinding：``open/auto_repairing/escalated`` 是在办；4 个稳定终态只能经 reopen 回 ``open``。
FINDING_TRANSITIONS: dict[str, dict[str, tuple[str, ...]]] = {
    "open": {
        "auto_repairing": ("auto_repair_started",),
        "escalated": (
            "escalation_requested",
            "repair_budget_exhausted",
            "blocking_unresolved",
        ),
        "verified_resolved": ("verification_passed",),
    },
    "auto_repairing": {
        "verified_resolved": ("self_repair_verified",),
        # 计划表只列了 repair_budget_exhausted / verification_failed；处置入口在自动修复
        # 进行中收到人工/LLM 决定时，语义是"请求升级"，故补 escalation_requested 这一条。
        "escalated": (
            "repair_budget_exhausted",
            "verification_failed",
            "escalation_requested",
        ),
        "open": ("auto_repair_unavailable",),
    },
    "escalated": {
        "human_resolved": (
            "human_accepted_fix",
            "human_manual_patch",
            "human_edited_source",
            "human_provided_term",
        ),
        "waived": ("waiver_granted",),
        "rejected": (
            "human_rejected",
            "false_positive_confirmed",
            "duplicate_confirmed",
        ),
        "auto_repairing": ("recompile_requested",),
    },
    "verified_resolved": {"open": FINDING_REOPEN_REASONS},
    "human_resolved": {"open": FINDING_REOPEN_REASONS},
    "waived": {"open": FINDING_REOPEN_REASONS},
    "rejected": {"open": FINDING_REOPEN_REASONS},
}

#: RuleSetVersion：D4 ``failed`` / ``superseded`` 是终态（重发 = 新建版本）。
VERSION_TRANSITIONS: dict[str, dict[str, tuple[str, ...]]] = {
    "draft": {
        "publishing": ("publish_started",),
        "failed": ("publish_precheck_failed",),
    },
    "publishing": {
        "published": ("publish_completed",),
        "failed": ("publish_failed", "publish_stale_recovered"),
    },
    "published": {"superseded": ("superseded_by_new_version",)},
    "failed": {},
    "superseded": {},
}

#: 终态（无出边）。
RUN_TERMINAL_STATUSES: frozenset[str] = frozenset({"failed", "cancelled"})
CANDIDATE_TERMINAL_STATUSES: frozenset[str] = frozenset({"rejected"})
VERSION_TERMINAL_STATUSES: frozenset[str] = frozenset({"failed", "superseded"})
#: Finding 的"稳定终态"：只能经 ``upsert_finding`` / ``undo_resolution`` 回 ``open``。
#: 从 E1.1 的公开词表派生（``waived`` 需要看豁免是否生效，故单列）。
FINDING_CLOSED_STATUSES: frozenset[str] = frozenset(
    set(REOPEN_FINDING_STATUSES) | {"waived"}
)
#: Finding 允许被处置的源状态（resolve / waive）= E1.1 的"在办"状态集合（公开名）。
FINDING_DECISION_SOURCES: tuple[str, ...] = tuple(sorted(ACTIVE_FINDING_STATUSES))

#: 实体种类 → (转换表, 词表)。
_TRANSITION_TABLES: dict[str, dict[str, dict[str, tuple[str, ...]]]] = {
    "run": RUN_TRANSITIONS,
    "candidate": CANDIDATE_TRANSITIONS,
    "finding": FINDING_TRANSITIONS,
    "version": VERSION_TRANSITIONS,
}
ENTITY_VOCABULARIES: dict[str, tuple[str, ...]] = {
    "run": COMPILATION_RUN_STATUSES,
    "candidate": CANDIDATE_STATUSES,
    "finding": FINDING_STATUSES,
    "version": VERSION_STATUSES,
}
TERMINAL_STATUSES: dict[str, frozenset[str]] = {
    "run": RUN_TERMINAL_STATUSES,
    "candidate": CANDIDATE_TERMINAL_STATUSES,
    "finding": FINDING_CLOSED_STATUSES,
    "version": VERSION_TERMINAL_STATUSES,
}

#: **仅服务内部**允许的转换边 ``(实体, 源, 目标, 原因码)``。公开的 ``transition_*``
#: 撞上它们会抛 ``internal_transition_denied``：门禁、发布两步法、撤销处置都必须经
#: 对应的高层入口（``mark_ready_to_publish`` / ``publish_version`` / ``undo_resolution``）。
INTERNAL_TRANSITIONS: frozenset[tuple[str, str, str, str]] = frozenset(
    {
        ("run", "resolving", "ready_to_publish", "publish_gate_passed"),
        (
            "run",
            "ready_to_publish",
            "resolving",
            "ready_invalidated_by_open_blocking_finding",
        ),
        ("candidate", "accepted", "escalated", "resolution_undone"),
        ("version", "publishing", "published", "publish_completed"),
        ("version", "published", "superseded", "superseded_by_new_version"),
        ("version", "publishing", "failed", "publish_stale_recovered"),
    }
)

#: 处置动作 → (目标状态, 默认原因码)。``waive`` / ``undo`` 由各自入口负责。
RESOLUTION_ACTION_TARGETS: dict[str, tuple[str, str]] = {
    "accept_auto_fix": ("human_resolved", "human_accepted_fix"),
    "manual_ast_patch": ("human_resolved", "human_manual_patch"),
    "edit_source": ("human_resolved", "human_edited_source"),
    "provide_term": ("human_resolved", "human_provided_term"),
    "waive": ("waived", "waiver_granted"),
    "reject": ("rejected", "human_rejected"),
    "undo": ("open", "resolution_undone"),
}

#: 拒绝类动作允许的原因码（<-> FINDING_TRANSITIONS["escalated"]["rejected"]）。
REJECT_REASON_CODES: tuple[str, ...] = (
    "human_rejected",
    "false_positive_confirmed",
    "duplicate_confirmed",
)

#: 门禁范围（D5 默认 ``run_and_rule_set``；``run_only`` 是显式降级；
#: 版本没有 ``publish_run_id`` 时退化为 ``rule_set_only``，见 ``publish_version``）。
GATE_SCOPES: tuple[str, ...] = ("run_and_rule_set", "run_only", "rule_set_only")

#: 门禁 / 审计里返回的 ID 上限（防"审计写正文/超长列表"）。
MAX_GATE_IDS = 50

#: 卡死 ``publishing`` 回收的默认阈值（分钟），E2.7 接 lifespan 与发布入口。
STALE_PUBLISHING_MINUTES = 30

#: E6.4 / Q8-b：``resolve_finding`` 对 blocking Finding 的策略（闭集）。
#: ``allow`` = 历史行为（默认 ⇒ 内部调用与既有用例逐字节不变）；
#: ``verified_only`` = **用户面入口**在 ``rules.lifecycle_v2_mode=live`` 时必须传的档：
#: blocking Finding **不得由普通处置关闭**（唯一人类出口是带有效期的 waiver）。
BLOCKING_POLICY_ALLOW: str = "allow"
BLOCKING_POLICY_VERIFIED_ONLY: str = "verified_only"
BLOCKING_POLICIES: tuple[str, ...] = (BLOCKING_POLICY_ALLOW, BLOCKING_POLICY_VERIFIED_ONLY)

#: ``verified_only`` 下对 blocking Finding **仍然允许**的动作集合。
#: **空集是有意的、也是 R6 的机械登记**：``resolve_finding`` 的 5 个动作全部是"关闭"，
#: 而"验证通过 ⇒ verified_resolved"被明确否决（``FindingResolution.patch`` 不落到 AST，
#: 那样会把"验证通过"变成橡皮图章）⇒ live 档阻塞 Finding 今天**只有** waiver 一条出口。
#: （``waive`` 归 :func:`waive_finding`，``undo`` 归 :func:`undo_resolution`，都不在本函数。）
BLOCKING_POLICY_EXEMPT_ACTIONS: tuple[str, ...] = ()

#: E6.4 / Q7：live 档 waiver 第 5 要素（有效期）缺失时的原因码。
WAIVER_REQUIRES_EXPIRY_CODE: str = "waiver_requires_expiry"
#: E6.4 / Q8-b：blocking Finding 被普通处置关闭时的原因码。
BLOCKING_FINDING_POLICY_CODE: str = "blocking_finding_requires_waiver_or_verified_resolution"

#: 原因码形态（真源在 ``models.rule_lifecycle``；服务层每个入口据此校验，
#: 防止把自由文本写进审计）。
REASON_CODE_RE = re.compile(REASON_CODE_PATTERN_TEXT)
#: 原因码长度上限（与 ``rule_findings.reason_code`` VARCHAR(48) 对齐）。
MAX_REASON_CODE_CHARS = 48
#: 关联 ID 上限（``*_correlation_id`` 列 VARCHAR(64)；入口一律截断，绝不因超长炸审计）。
MAX_CORRELATION_ID_CHARS = 64


# ============================================================================
# C1-② 错误类型
# ============================================================================


class LifecycleError(Exception):
    """生命周期服务层错误基类。"""

    code = "lifecycle_error"

    def __init__(self, message: str | None = None, *, details: Mapping[str, Any] | None = None):
        self.details: dict[str, Any] = dict(details or {})
        super().__init__(message or self.code)


class IllegalStateTransition(LifecycleError):
    """状态机不允许的转换（含原因码不合法、内部专用边被外部调用）。"""

    def __init__(
        self,
        *,
        code: str = "illegal_state_transition",
        entity: str,
        entity_id: uuid.UUID | str | None,
        current_status: str | None,
        target_status: str | None,
        allowed: Iterable[str] = (),
        details: Mapping[str, Any] | None = None,
    ):
        self.code = code
        self.entity = entity
        self.entity_id = entity_id
        self.current_status = current_status
        self.target_status = target_status
        self.allowed = tuple(sorted(allowed))
        message = (
            f"rule_lifecycle.{code}: {entity} {entity_id} 状态 {current_status!r} "
            f"不允许转换到 {target_status!r}（允许: {sorted(self.allowed)}）"
        )
        super().__init__(message, details=details)


class ConcurrentStateChange(LifecycleError):
    """CAS 未命中：行已被其它事务改动（``cas_lost`` / ``already_transitioned``）。"""

    def __init__(
        self,
        code: str,
        *,
        entity: str,
        entity_id: uuid.UUID | str | None,
        current_status: str | None = None,
        target_status: str | None = None,
        details: Mapping[str, Any] | None = None,
    ):
        self.code = code
        self.entity = entity
        self.entity_id = entity_id
        self.current_status = current_status
        self.target_status = target_status
        super().__init__(
            f"rule_lifecycle.{code}: {entity} {entity_id} 并发状态变更"
            f"（当前 {current_status!r}，目标 {target_status!r}）",
            details=details,
        )


class LifecycleEntityNotFound(LifecycleError):
    """实体不存在**或不属于本租户**（跨租户不泄露存在性）。"""

    def __init__(self, entity: str, entity_id: uuid.UUID | str | None):
        self.code = "entity_not_found"
        self.entity = entity
        self.entity_id = entity_id
        super().__init__(f"rule_lifecycle.entity_not_found: {entity} {entity_id} 不存在")


class PublishGateBlocked(LifecycleError):
    """发布门禁未通过：run 状态不变，写 ``result="denied"`` 审计。"""

    def __init__(self, *, details: Mapping[str, Any] | None = None):
        self.code = "publish_gate_blocked"
        super().__init__("rule_lifecycle.publish_gate_blocked: 存在未决 blocking Finding", details=details)


class LifecycleValidationError(LifecycleError, ValueError):
    """入参 / 不变量校验失败。

    **故意多继承 ``ValueError``**：E1.1 既有用例用 ``pytest.raises(ValueError)``
    锁定计划器行为，服务层错误必须保持同一语义（见 tests/test_rule_lifecycle_models.py）。
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = "lifecycle_validation_error",
        details: Mapping[str, Any] | None = None,
    ):
        self.code = code
        super().__init__(f"rule_lifecycle.{code}: {message}", details=details)


class WaiverIncomplete(LifecycleValidationError):
    """waiver 四要素不齐（理由空洞 / 范围无意义 / 操作者不可追溯）。"""

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None):
        super().__init__(message, code="waiver_incomplete", details=details)


class FingerprintMismatch(LifecycleValidationError):
    """现有行与上报的 Finding 指纹不一致（调用方用错了身份）。"""

    def __init__(self, message: str, *, details: Mapping[str, Any] | None = None):
        super().__init__(message, code="fingerprint_mismatch", details=details)


# ============================================================================
# C1-③ 审计（只放枚举 / 短标量 / sha256）与指标
# ============================================================================

#: 审计 ``metadata`` 允许的键白名单（**没有**任何正文键）。
AUDIT_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "status_from",
        "status_to",
        "reason_code",
        "correlation_id",
        "rule_set_id",
        "run_id",
        "version_id",
        "version_no",
        "candidate_no",
        "finding_id",
        "finding_type",
        "finding_reason_code",
        "blocking",
        "resolution_id",
        "resolution_action",
        "resolver_type",
        "scope",
        "counts",
        "counts_by_type",
        "gate_scope",
        "denied_reasons",
        "blocking_finding_ids",
        "waiver_missing_resolution_ids",
        "rationale_sha256",
        "rationale_keys",
        "impact_snapshot_sha256",
        "evidence_sha256",
        "client_count_mismatch_keys",
        "hash_sha256",
        "superseded_version_ids",
        "stale_minutes",
        "reopen_count",
    }
)

#: 审计标量长度上限（sha256 = 64，UUID = 36，枚举与状态码都很短）。
MAX_AUDIT_SCALAR_CHARS = 64
#: 审计里列表 / 计数字典的规模上限。
MAX_AUDIT_ITEMS = 64

_AUDIT_TARGET_TYPES: tuple[str, ...] = (
    "rule_compilation_run",
    "candidate_rule_revision",
    "rule_finding",
    "finding_resolution",
    "rule_set_version",
)

#: 审计动作名（``rule_lifecycle.<entity>.<verb>``，计划 §7 的"必须审计"清单）。
AUDIT_RUN_READY = "rule_lifecycle.run.ready_to_publish"
AUDIT_RUN_DEMOTED = "rule_lifecycle.run.demoted"
AUDIT_RUN_FAILED = "rule_lifecycle.run.failed"
AUDIT_RUN_CANCELLED = "rule_lifecycle.run.cancelled"
AUDIT_VERSION_STARTED = "rule_lifecycle.version.publishing"
AUDIT_VERSION_PUBLISHED = "rule_lifecycle.version.published"
AUDIT_VERSION_SUPERSEDED = "rule_lifecycle.version.superseded"
AUDIT_VERSION_FAILED = "rule_lifecycle.version.failed"
AUDIT_VERSION_STALE_RECOVERED = "rule_lifecycle.version.stale_recovered"
AUDIT_FINDING_REOPENED = "rule_lifecycle.finding.reopened"
AUDIT_FINDING_ESCALATED = "rule_lifecycle.finding.escalated"
AUDIT_FINDING_RESOLVED = "rule_lifecycle.finding.resolved"
AUDIT_FINDING_REJECTED = "rule_lifecycle.finding.rejected"
AUDIT_FINDING_WAIVED = "rule_lifecycle.finding.waived"
AUDIT_FINDING_WAIVER_REVOKED = "rule_lifecycle.finding.waiver_revoked"
AUDIT_RESOLUTION_UNDONE = "rule_lifecycle.resolution.undone"
AUDIT_PUBLISH_DENIED = "rule_lifecycle.publish.denied"
AUDIT_PUBLISH_UNGATED = "rule_lifecycle.publish.ungated"
AUDIT_STATS_MISMATCH = "rule_lifecycle.stats.mismatch"
AUDIT_CANDIDATE_DEMOTED = "rule_lifecycle.candidate.demoted"


def _is_short_scalar(value: Any) -> bool:
    if value is None or isinstance(value, (bool, int, float)):
        return True
    if isinstance(value, str):
        return len(value) <= MAX_AUDIT_SCALAR_CHARS
    if isinstance(value, uuid.UUID):
        return True
    return False


def _check_metadata_value(key: str, value: Any) -> None:
    if _is_short_scalar(value):
        return
    if isinstance(value, (list, tuple)):
        if len(value) > MAX_AUDIT_ITEMS:
            raise LifecycleValidationError(
                f"审计 metadata[{key}] 列表过长（{len(value)}）", code="audit_payload_too_large"
            )
        for item in value:
            if not _is_short_scalar(item):
                raise LifecycleValidationError(
                    f"审计 metadata[{key}] 只允许短标量列表", code="audit_payload_rejected"
                )
        return
    if isinstance(value, Mapping):
        if len(value) > MAX_AUDIT_ITEMS:
            raise LifecycleValidationError(
                f"审计 metadata[{key}] 字典过大（{len(value)}）", code="audit_payload_too_large"
            )
        for sub_key, sub_value in value.items():
            if not isinstance(sub_key, str) or not sub_key or len(sub_key) > 48:
                raise LifecycleValidationError(
                    f"审计 metadata[{key}] 的子键非法: {sub_key!r}", code="audit_payload_rejected"
                )
            if not _is_short_scalar(sub_value):
                raise LifecycleValidationError(
                    f"审计 metadata[{key}].{sub_key} 只允许短标量", code="audit_payload_rejected"
                )
        return
    raise LifecycleValidationError(
        f"审计 metadata[{key}] 类型不允许: {type(value).__name__}", code="audit_payload_rejected"
    )


def _safe_metadata(payload: Mapping[str, Any]) -> dict[str, Any]:
    """审计载荷硬保证：白名单键 + 短标量（**正文根本进不来**）。"""

    result: dict[str, Any] = {}
    for key, value in payload.items():
        if key not in AUDIT_METADATA_KEYS:
            raise LifecycleValidationError(
                f"审计 metadata 不允许键 {key!r}（只放枚举与短标量 + sha256）",
                code="audit_key_not_allowed",
            )
        if value is None:
            continue
        _check_metadata_value(key, value)
        result[key] = value
    return result


def _sha256(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _short_correlation_id(value: Any) -> str | None:
    """关联 ID 在**入口**截断到 64 字符（列宽），绝不让超长值在 CAS 之后炸审计。"""

    if value is None:
        return None
    text = str(value).strip()
    return text[:MAX_CORRELATION_ID_CHARS] if text else None


def _check_reason_code(reason_code: str, *, entity: str, entity_id: Any = None) -> str:
    """原因码只允许 ``^[a-z][a-z0-9_]*$``（≤48）：它是审计与指标的有界枚举入口。"""

    text = str(reason_code or "")
    if not REASON_CODE_RE.fullmatch(text):
        raise LifecycleValidationError(
            f"原因码形态非法: {text[:64]!r}（要求 ^[a-z][a-z0-9_]{{0,{MAX_REASON_CODE_CHARS - 1}}}$）",
            code="reason_code_invalid",
            details={"entity": entity, "entity_id": str(entity_id) if entity_id else None},
        )
    return text


def _in_maintenance(session: Session) -> bool:
    return bool(session.info.get(MAINTENANCE_INFO_KEY))


def _audit(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    actor_user_id: uuid.UUID | None,
    action: str,
    target_type: str,
    target_id: uuid.UUID | None,
    result: str = "success",
    metadata: Mapping[str, Any] | None = None,
) -> AuditLog:
    if target_type not in _AUDIT_TARGET_TYPES:
        raise LifecycleValidationError(
            f"未知审计 target_type: {target_type!r}", code="audit_target_type_invalid"
        )
    return audit_service.record(
        db,
        tenant_id,
        actor_user_id,
        action,
        target_type=target_type,
        target_id=target_id,
        result=result,
        metadata=_safe_metadata(metadata or {}),
    )


def _run_metrics_view(run: RuleCompilationRun, counts: Mapping[str, int]) -> SimpleNamespace:
    """把 E1.2 词表的计数**映射**到 E0.1 ``record_import_summary`` 的既有键（D9）。"""

    return SimpleNamespace(
        id=run.id,
        tenant_id=run.tenant_id,
        rule_set_id=run.rule_set_id,
        task_id=None,
        user_id=None,
        status="error" if run.status in RUN_TERMINAL_STATUSES else run.status,
        correlation_id=run.correlation_id,
        pipeline_version=run.pipeline_version,
        total_chunks=int(counts.get("candidate_total", 0)),
        parsed_chunks=int(counts.get("candidate_parsed", 0)),
        total_rules=int(counts.get("candidate_total", 0)),
        imported_rules=int(counts.get("candidate_accepted", 0)),
        import_errors=int(counts.get("candidate_rejected", 0)),
        conflict_found=int(counts.get("finding_total", 0)),
    )


def _emit_run_terminal_metric(db: Session, run: RuleCompilationRun) -> None:
    """run 到达终态：复用 E0.1 的 import 汇总事件（按 run.id 去重）。"""

    try:
        counts = recompute_run_stats(db, run.id, tenant_id=run.tenant_id, persist=False).counts
        refactor_metrics.record_import_summary(
            db, _run_metrics_view(run, counts), correlation_id=run.correlation_id
        )
    except Exception:  # pragma: no cover - 指标永不阻断状态推进
        import logging

        logging.getLogger(__name__).warning("run 终态指标写入失败", exc_info=True)


def _emit_gate_denied_metric(db: Session, *, tenant_id: uuid.UUID, gate: "PublishGateResult") -> None:
    try:
        refactor_metrics.record_event(
            db,
            tenant_id=tenant_id,
            stage="import",
            event_type="import_failure",
            reason_code="blocking_finding",
            counts={"blocking_finding": len(gate.blocking_finding_ids)},
            refs={"run_id": gate.run_id, "rule_set_id": gate.rule_set_id},
        )
    except Exception:  # pragma: no cover - 指标永不阻断门禁拒绝
        import logging

        logging.getLogger(__name__).warning("门禁拒绝指标写入失败", exc_info=True)


def _emit_human_decision_metric(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    reason_code: str,
    refs: Mapping[str, Any],
    counts: Mapping[str, int] | None = None,
) -> None:
    try:
        refactor_metrics.record_human_decision(
            db,
            tenant_id=tenant_id,
            correlation_id=None,
            reason_code=reason_code,
            counts=dict(counts or {}),
            refs=dict(refs),
        )
    except Exception:  # pragma: no cover - 指标永不阻断人工决策
        import logging

        logging.getLogger(__name__).warning("人工决策指标写入失败", exc_info=True)


# ============================================================================
# C1-④ CAS 原语 + 载入
# ============================================================================


def _load_entity(
    db: Session,
    model: type,
    tenant_id: uuid.UUID,
    entity_id: uuid.UUID,
    *,
    for_update: bool = False,
):
    """按租户载入单行（总是回读数据库，避免 identity map 陈旧读）。"""

    stmt = (
        select(model)
        .where(model.id == entity_id, model.tenant_id == tenant_id)
        .execution_options(populate_existing=True)
    )
    if for_update:
        stmt = stmt.with_for_update()
    row = db.execute(stmt).scalars().one_or_none()
    if row is None:
        raise LifecycleEntityNotFound(model.__tablename__, entity_id)
    return row


def _scalar_status(db: Session, model: type, tenant_id: uuid.UUID, entity_id: uuid.UUID):
    return db.execute(
        select(model.status).where(model.id == entity_id, model.tenant_id == tenant_id)
    ).scalar_one_or_none()


def _cas_transition(
    db: Session,
    *,
    model: type,
    tenant_id: uuid.UUID,
    entity_id: uuid.UUID,
    expected_statuses: Sequence[str],
    target_status: str,
    extra_values: Mapping[str, Any] | None = None,
) -> int:
    """compare-and-set：期望状态命中才改；返回受影响行数（0 = 冲突）。

    ``synchronize_session="fetch"`` 让 identity map 里的对象同步到新状态
    （E1.2-T7 冒烟用例锁定；不成立时调用方按需 ``db.refresh``）。
    """

    values: dict[str, Any] = {"status": target_status}
    for key, value in (extra_values or {}).items():
        if key in ("id", "tenant_id", "status"):
            raise LifecycleValidationError(
                f"CAS 不允许改写 {key!r}", code="cas_value_rejected"
            )
        values[key] = value
    stmt = (
        update(model)
        .where(
            model.id == entity_id,
            model.tenant_id == tenant_id,
            model.status.in_(tuple(expected_statuses)),
        )
        .values(**values)
        .returning(model.id)
        .execution_options(synchronize_session="fetch")
    )
    return len(db.execute(stmt).scalars().all())


def _raise_cas_conflict(
    db: Session,
    *,
    kind: str,
    model: type,
    table: Mapping[str, Mapping[str, tuple[str, ...]]],
    tenant_id: uuid.UUID,
    entity_id: uuid.UUID,
    expected_statuses: Sequence[str],
    target_status: str,
) -> None:
    """CAS 0 行时按"重读当前状态"分类（计划 §6）。

    - 当前 == 目标 → ``ConcurrentStateChange("already_transitioned")``：另一个事务已经做完了同一件事；
    - 当前 ∈ 期望集合 → ``ConcurrentStateChange("cas_lost")``：**只在真正的写-写竞态里出现**
      （CAS 语句执行前状态还是期望值，执行时已被改走）；调用方声明的期望集合与实际不符的
      情况由 :func:`_transition_entity` 提前拦截，不走这里；
    - 其它 → ``IllegalStateTransition``：重读到的状态根本不允许转换到目标。
    """

    current = _scalar_status(db, model, tenant_id, entity_id)
    if current is None:
        raise LifecycleEntityNotFound(model.__tablename__, entity_id)
    if current == target_status:
        raise ConcurrentStateChange(
            "already_transitioned",
            entity=kind,
            entity_id=entity_id,
            current_status=current,
            target_status=target_status,
        )
    if current in expected_statuses:
        raise ConcurrentStateChange(
            "cas_lost",
            entity=kind,
            entity_id=entity_id,
            current_status=current,
            target_status=target_status,
        )
    raise IllegalStateTransition(
        entity=kind,
        entity_id=entity_id,
        current_status=current,
        target_status=target_status,
        allowed=sorted((table.get(current) or {}).keys()),
    )


def _cas_or_raise(
    db: Session,
    *,
    kind: str,
    model: type,
    tenant_id: uuid.UUID,
    entity_id: uuid.UUID,
    expected_statuses: Sequence[str],
    target_status: str,
    extra_values: Mapping[str, Any] | None = None,
) -> None:
    """CAS + 0 行分类；**先校验转换表里存在合法边**（内部路径不得绕过状态机）。"""

    table = _TRANSITION_TABLES[kind]
    legal_sources = [
        source
        for source in expected_statuses
        if target_status in (table.get(source) or {})
    ]
    if not legal_sources:
        raise IllegalStateTransition(
            entity=kind,
            entity_id=entity_id,
            current_status=tuple(expected_statuses),
            target_status=target_status,
            allowed=(table.get(expected_statuses[0]) or {}).keys() if expected_statuses else (),
            details={"expected_statuses": list(expected_statuses)},
        )
    if _cas_transition(
        db,
        model=model,
        tenant_id=tenant_id,
        entity_id=entity_id,
        expected_statuses=expected_statuses,
        target_status=target_status,
        extra_values=extra_values,
    ):
        return
    _raise_cas_conflict(
        db,
        kind=kind,
        model=model,
        table=table,
        tenant_id=tenant_id,
        entity_id=entity_id,
        expected_statuses=expected_statuses,
        target_status=target_status,
    )


@contextmanager
def _savepoint(db: Session):
    """把"写处置行 + CAS 状态"绑成一个可回滚单元（CAS 失败不留孤儿豁免行）。"""

    nested = db.begin_nested()
    try:
        yield nested
    except Exception:
        nested.rollback()
        raise
    else:
        nested.commit()


# ============================================================================
# C1-⑦ 状态写入守卫（"所有状态变化经过服务层"的 ORM 强制）
# ============================================================================

#: 生命周期转换上下文：本模块公开写路径自动开启；守卫只在这个窗口内放行。
_TRANSITION_CONTEXT: ContextVar[bool] = ContextVar(
    "rule_lifecycle_transition_context", default=False
)

#: 受状态机管辖的三张表（版本表另有 E1.1 的不可变守卫）。
STATUS_GUARDED_MODELS: tuple[type, ...] = (
    RuleCompilationRun,
    CandidateRuleRevision,
    RuleFinding,
)


@contextmanager
def lifecycle_transition_context():
    """生命周期转换上下文（嵌套安全）：服务层公开入口包裹自身，守卫据此放行。"""

    token = _TRANSITION_CONTEXT.set(True)
    try:
        yield
    finally:
        _TRANSITION_CONTEXT.reset(token)


def in_transition_context() -> bool:
    return bool(_TRANSITION_CONTEXT.get())


def _status_transition_entry(func):
    """把公开写路径标成"生命周期转换入口"（守卫放行的唯一常规通道）。"""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with lifecycle_transition_context():
            return func(*args, **kwargs)

    return wrapper


def status_change_watcher(session: Session, flush_context, instances) -> None:
    """``before_flush`` 守卫：拦住裸 ORM 改 run/candidate/finding 的 ``status``。

    - 放行条件：生命周期转换上下文（服务层入口）**或** E1.1 的
      ``rule_lifecycle_maintenance`` 维护上下文；
    - 只查 ``session.dirty``（既行更新）；``INSERT`` 初始状态、Core ``update()``
      （服务自身的 CAS）与 raw SQL 不在守卫范围内（模块 docstring 已写明边界）。
    """

    if in_transition_context() or _in_maintenance(session):
        return
    for obj in session.dirty:
        if type(obj) not in STATUS_GUARDED_MODELS:
            continue
        history = sa_inspect(obj).attrs.status.history
        if not history.has_changes():
            continue
        deleted = history.deleted[0] if history.deleted else None
        added = history.added[0] if history.added else None
        raise IllegalStateTransition(
            code="status_change_requires_service",
            entity=type(obj).__tablename__,
            entity_id=getattr(obj, "id", None),
            current_status=deleted,
            target_status=added,
            allowed=(),
            details={
                "hint": (
                    "状态只能经 rule_lifecycle_service 的转换函数 / 写路径修改；"
                    "维护窗口请显式使用 rule_lifecycle_maintenance(session)"
                )
            },
        )


#: 计划书 §5 导出的处理器名（与 E1.1 守卫同风格）。
STATUS_CHANGE_HANDLER = status_change_watcher


def register_status_guard() -> None:
    """幂等注册状态写入守卫（import 即注册）。"""

    if not event.contains(Session, "before_flush", STATUS_CHANGE_HANDLER):
        event.listen(Session, "before_flush", STATUS_CHANGE_HANDLER)


def status_guard_registered() -> bool:
    return event.contains(Session, "before_flush", STATUS_CHANGE_HANDLER)


register_status_guard()


# ============================================================================
# C1-⑤ 转换校验与通用推进
# ============================================================================


def _allowed_targets(table: Mapping[str, Mapping[str, tuple[str, ...]]], current: str | None):
    return sorted((table.get(current or "") or {}).keys())


def _resolve_reason(
    *,
    kind: str,
    table: Mapping[str, Mapping[str, tuple[str, ...]]],
    source_status: str,
    target_status: str,
    reason_code: str | None,
    entity_id: uuid.UUID | None,
    allow_internal: bool,
) -> str:
    """校验一条边 + 原因码；返回最终原因码。"""

    targets = table.get(source_status) or {}
    if target_status not in targets:
        raise IllegalStateTransition(
            entity=kind,
            entity_id=entity_id,
            current_status=source_status,
            target_status=target_status,
            allowed=targets.keys(),
        )
    allowed_reasons = targets[target_status]
    if reason_code is None:
        if len(allowed_reasons) != 1:
            raise IllegalStateTransition(
                code="reason_code_required",
                entity=kind,
                entity_id=entity_id,
                current_status=source_status,
                target_status=target_status,
                allowed=allowed_reasons,
            )
        reason_code = allowed_reasons[0]
    if reason_code not in allowed_reasons:
        raise IllegalStateTransition(
            code="reason_code_not_allowed",
            entity=kind,
            entity_id=entity_id,
            current_status=source_status,
            target_status=target_status,
            allowed=allowed_reasons,
        )
    if (
        kind,
        source_status,
        target_status,
        reason_code,
    ) in INTERNAL_TRANSITIONS and not allow_internal:
        raise IllegalStateTransition(
            code="internal_transition_denied",
            entity=kind,
            entity_id=entity_id,
            current_status=source_status,
            target_status=target_status,
            allowed=allowed_reasons,
            details={"hint": "该转换只允许由 mark_ready_to_publish / publish_version / undo_resolution 触发"},
        )
    return reason_code


def _transition_entity(
    db: Session,
    *,
    kind: str,
    model: type,
    tenant_id: uuid.UUID,
    entity_id: uuid.UUID,
    target_status: str,
    reason_code: str | None,
    expected_statuses: Sequence[str] | None = None,
    extra_values: Mapping[str, Any] | None = None,
    allow_internal: bool = False,
    actor_user_id: uuid.UUID | None = None,
    audit_action: str | None = None,
    audit_metadata: Mapping[str, Any] | None = None,
) -> str:
    """通用状态推进：校验转换表 → CAS → （可选）审计。

    ``expected_statuses``（调用方声明的观察源状态）语义：**先回读真实状态**，
    只有真实状态落在声明集合内才继续（原因码按真实状态校验、审计 ``status_from``
    记真实状态），否则立刻按并发冲突分类——绝不写出与事实不符的 ``status_from``。
    """

    table = _TRANSITION_TABLES[kind]
    if expected_statuses is None:
        row = _load_entity(db, model, tenant_id, entity_id)
        current: str | None = row.status
        reason_code = _resolve_reason(
            kind=kind,
            table=table,
            source_status=current,
            target_status=target_status,
            reason_code=reason_code,
            entity_id=entity_id,
            allow_internal=allow_internal,
        )
        expected: tuple[str, ...] = (current,)
    else:
        declared = tuple(expected_statuses)
        if not declared:
            raise LifecycleValidationError(
                "expected_statuses 不能为空", code="expected_statuses_empty"
            )
        observed = _scalar_status(db, model, tenant_id, entity_id)
        if observed is None:
            raise LifecycleEntityNotFound(model.__tablename__, entity_id)
        if observed not in declared:
            if observed == target_status:
                raise ConcurrentStateChange(
                    "already_transitioned",
                    entity=kind,
                    entity_id=entity_id,
                    current_status=observed,
                    target_status=target_status,
                    details={"expected_statuses": list(declared)},
                )
            raise ConcurrentStateChange(
                "cas_lost",
                entity=kind,
                entity_id=entity_id,
                current_status=observed,
                target_status=target_status,
                details={"expected_statuses": list(declared)},
            )
        current = observed
        reason_code = _resolve_reason(
            kind=kind,
            table=table,
            source_status=current,
            target_status=target_status,
            reason_code=reason_code,
            entity_id=entity_id,
            allow_internal=allow_internal,
        )
        expected = (current,)

    assert reason_code is not None
    _check_reason_code(reason_code, entity=kind, entity_id=entity_id)

    _cas_or_raise(
        db,
        kind=kind,
        model=model,
        tenant_id=tenant_id,
        entity_id=entity_id,
        expected_statuses=expected,
        target_status=target_status,
        extra_values=extra_values,
    )
    if audit_action:
        metadata = {
            "status_from": current,
            "status_to": target_status,
            "reason_code": reason_code,
        }
        metadata.update(audit_metadata or {})
        _audit(
            db,
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            action=audit_action,
            target_type=_AUDIT_TARGET_TYPE_BY_KIND[kind],
            target_id=entity_id,
            metadata=metadata,
        )
    return reason_code


_AUDIT_TARGET_TYPE_BY_KIND: dict[str, str] = {
    "run": "rule_compilation_run",
    "candidate": "candidate_rule_revision",
    "finding": "rule_finding",
    "version": "rule_set_version",
}


@_status_transition_entry
def transition_run(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID,
    target_status: str,
    reason_code: str | None = None,
    expected_statuses: Sequence[str] | None = None,
    error: str | None = None,
    actor_user_id: uuid.UUID | None = None,
    correlation_id: str | None = None,
    allow_internal: bool = False,
) -> str:
    """推进编译运行状态（``allow_internal`` 仅供本模块门禁/降级路径使用）。"""

    extra: dict[str, Any] = {}
    if error is not None:
        extra["error"] = error[:2000]
    if target_status in RUN_TERMINAL_STATUSES:
        extra["finished_at"] = _utcnow()
    reason = _transition_entity(
        db,
        kind="run",
        model=RuleCompilationRun,
        tenant_id=tenant_id,
        entity_id=run_id,
        target_status=target_status,
        reason_code=reason_code,
        expected_statuses=expected_statuses,
        extra_values=extra or None,
        allow_internal=allow_internal,
        actor_user_id=actor_user_id,
        audit_action=_RUN_AUDIT_ACTIONS.get(target_status),
        audit_metadata={
            "run_id": run_id,
            "correlation_id": _short_correlation_id(correlation_id),
        },
    )
    if target_status in RUN_TERMINAL_STATUSES:
        run = _load_entity(db, RuleCompilationRun, tenant_id, run_id)
        _emit_run_terminal_metric(db, run)
    return reason


_RUN_AUDIT_ACTIONS: dict[str, str] = {
    "ready_to_publish": AUDIT_RUN_READY,
    "failed": AUDIT_RUN_FAILED,
    "cancelled": AUDIT_RUN_CANCELLED,
}


@_status_transition_entry
def transition_candidate(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    candidate_id: uuid.UUID,
    target_status: str,
    reason_code: str | None = None,
    expected_statuses: Sequence[str] | None = None,
    actor_user_id: uuid.UUID | None = None,
    allow_internal: bool = False,
) -> str:
    """推进候选修订状态（candidate 的全部转换**不必审计**，D13 防噪音）。"""

    return _transition_entity(
        db,
        kind="candidate",
        model=CandidateRuleRevision,
        tenant_id=tenant_id,
        entity_id=candidate_id,
        target_status=target_status,
        reason_code=reason_code,
        expected_statuses=expected_statuses,
        allow_internal=allow_internal,
        actor_user_id=actor_user_id,
    )


@_status_transition_entry
def transition_finding(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    finding_id: uuid.UUID,
    target_status: str,
    reason_code: str | None = None,
    expected_statuses: Sequence[str] | None = None,
    actor_user_id: uuid.UUID | None = None,
    allow_internal: bool = False,
    _audit: bool = True,
) -> str:
    """推进 Finding 状态（``resolved_at`` 随状态自动维护）。

    ``expected_statuses`` 显式给出时表示"调用方观察到的源状态"：此时不再回读当前状态，
    完全交给 CAS 判定（0 行 → ``ConcurrentStateChange`` / ``IllegalStateTransition``）。
    """

    extra: dict[str, Any] = {}
    if target_status in FINDING_CLOSED_STATUSES:
        extra["resolved_at"] = _utcnow()
    elif target_status == "open":
        extra["resolved_at"] = None

    audit_action = None
    if _audit:
        if target_status == "open":
            audit_action = AUDIT_FINDING_REOPENED
        elif target_status == "rejected":
            audit_action = AUDIT_FINDING_REJECTED
        elif target_status == "waived":
            audit_action = AUDIT_FINDING_WAIVED
        elif target_status in ("human_resolved", "verified_resolved"):
            audit_action = AUDIT_FINDING_RESOLVED

    return _transition_entity(
        db,
        kind="finding",
        model=RuleFinding,
        tenant_id=tenant_id,
        entity_id=finding_id,
        target_status=target_status,
        reason_code=reason_code,
        expected_statuses=expected_statuses,
        extra_values=extra or None,
        allow_internal=allow_internal,
        actor_user_id=actor_user_id,
        audit_action=audit_action,
    )


@_status_transition_entry
def transition_version(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
    target_status: str,
    reason_code: str | None = None,
    expected_statuses: Sequence[str] | None = None,
    actor_user_id: uuid.UUID | None = None,
    error: str | None = None,
    allow_internal: bool = False,
) -> str:
    """推进版本状态（发布两步法与卡死回收**只能**走上层入口）。"""

    extra: dict[str, Any] = {}
    if error is not None:
        extra["error"] = error[:512]
    audit_action = {
        "failed": AUDIT_VERSION_FAILED,
        "publishing": AUDIT_VERSION_STARTED,
    }.get(target_status)
    return _transition_entity(
        db,
        kind="version",
        model=RuleSetVersion,
        tenant_id=tenant_id,
        entity_id=version_id,
        target_status=target_status,
        reason_code=reason_code,
        expected_statuses=expected_statuses,
        extra_values=extra or None,
        allow_internal=allow_internal,
        actor_user_id=actor_user_id,
        audit_action=audit_action,
    )


@_status_transition_entry
def mark_version_failed(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
    reason_code: str = "publish_failed",
    error: str | None = None,
    actor_user_id: uuid.UUID | None = None,
) -> str:
    """把版本显式判失败（``draft→failed`` 预检放弃 / ``publishing→failed`` 发布失败）。"""

    return transition_version(
        db,
        tenant_id=tenant_id,
        version_id=version_id,
        target_status="failed",
        reason_code=reason_code,
        actor_user_id=actor_user_id,
        error=error,
    )


# ============================================================================
# C1-⑥ 门禁只读查询（唯一入口）
# ============================================================================


@dataclass(frozen=True)
class FindingGateHit:
    """门禁命中的一条未决 Finding（只读投影）。"""

    id: uuid.UUID
    rule_set_id: uuid.UUID
    run_id: uuid.UUID
    type: str
    severity: str
    blocking: bool
    status: str
    reason_code: str
    target_kind: str
    target_ref: str
    candidate_id: uuid.UUID | None


@dataclass(frozen=True)
class PublishGateResult:
    """发布门禁结果。"""

    passed: bool
    scope: str
    run_id: uuid.UUID | None
    rule_set_id: uuid.UUID | None
    violations: tuple[str, ...]
    blocking_finding_ids: tuple[uuid.UUID, ...]
    counts_by_status: dict[str, int] = field(default_factory=dict)
    counts_by_type: dict[str, int] = field(default_factory=dict)
    waiver_missing_resolution_ids: tuple[uuid.UUID, ...] = ()
    #: E2.7（Q11-⑬）：本 run 观察到的本体 ref 里**不能**作为高风险执行依据的那些
    #: （E2.6 :func:`~app.services.ontology_resolver.ontology_publish_blockers_for_run`）。
    #: 每个元素是 ``{"code", "kind", "owner", "ref", "status", "candidate_id"}``；
    #: 三个 ``code`` 同时**原样**进 :attr:`violations`（`ontology_ref_unresolved` /
    #: `ontology_ref_provisional_deterministic` / `ontology_ref_escalated`）。
    #: 只读、只报告：门禁绝不修改本体候选（别名写入器唯一在 E2.6）。
    ontology_blockers: tuple[dict[str, Any], ...] = ()
    truncated: bool = False

    def as_details(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "rule_set_id": self.rule_set_id,
            "scope": self.scope,
            "blocking_finding_ids": [str(item) for item in self.blocking_finding_ids],
            "counts_by_type": dict(self.counts_by_type),
            "ontology_blockers": [dict(item) for item in self.ontology_blockers],
            "reasons": list(self.violations),
        }


def _scope_filter(stmt: Select, *, run_id: uuid.UUID | None, rule_set_id: uuid.UUID | None) -> Select:
    if run_id is None and rule_set_id is None:
        raise LifecycleValidationError(
            "门禁查询必须给出 run_id 或 rule_set_id", code="gate_scope_missing"
        )
    if run_id is not None:
        stmt = stmt.where(RuleFinding.run_id == run_id)
    if rule_set_id is not None:
        stmt = stmt.where(RuleFinding.rule_set_id == rule_set_id)
    return stmt


def _blocking_open_statement(
    *,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID | None = None,
    rule_set_id: uuid.UUID | None = None,
) -> Select:
    """主查询：``blocking = true AND status = 'open'``。

    **写法是刻意的**：部分索引 ``ix_rule_findings_open_blocking(run_id) WHERE blocking
    AND status = 'open'`` 只有在谓词与索引谓词可归一化到同一形式时才可能命中；PG 会把
    ``blocking = true`` 归一成 ``blocking``，而 ``blocking IS true`` 命不中
    （回归用例 ``test_blocking_open_query_uses_partial_index`` 用 EXPLAIN 钉住）。
    """

    return _scope_filter(
        select(RuleFinding).where(
            RuleFinding.tenant_id == tenant_id,
            RuleFinding.blocking == true(),
            RuleFinding.status == "open",
        ),
        run_id=run_id,
        rule_set_id=rule_set_id,
    )


def open_blocking_findings(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID | None = None,
    rule_set_id: uuid.UUID | None = None,
) -> tuple[FindingGateHit, ...]:
    """未决 blocking Finding：``open``（走部分索引）+ ``auto_repairing/escalated``（在办/已升级）。

    两条查询都**显式写** ``blocking = true`` 与状态等值条件（见
    :func:`_blocking_open_statement`）；在办/已升级那条走 ``ix_rule_findings_status``。
    """

    if run_id is None and rule_set_id is None:
        raise LifecycleValidationError(
            "open_blocking_findings 必须给出 run_id 或 rule_set_id", code="gate_scope_missing"
        )

    primary = _blocking_open_statement(
        tenant_id=tenant_id, run_id=run_id, rule_set_id=rule_set_id
    )
    pending = _scope_filter(
        select(RuleFinding).where(
            RuleFinding.tenant_id == tenant_id,
            RuleFinding.blocking == true(),
            RuleFinding.status.in_(("auto_repairing", "escalated")),
        ),
        run_id=run_id,
        rule_set_id=rule_set_id,
    )
    # populate_existing：门禁必须看到**数据库现况**（raw SQL / 并发事务改过的状态不能被
    # identity map 里的陈旧对象掩盖）
    fresh = {"populate_existing": True}
    rows = list(db.execute(primary.execution_options(**fresh)).scalars().all()) + list(
        db.execute(pending.execution_options(**fresh)).scalars().all()
    )
    rows.sort(key=lambda row: (str(row.created_at), str(row.id)))
    return tuple(
        FindingGateHit(
            id=row.id,
            rule_set_id=row.rule_set_id,
            run_id=row.run_id,
            type=row.type,
            severity=row.severity,
            blocking=bool(row.blocking),
            status=row.status,
            reason_code=row.reason_code,
            target_kind=row.target_kind,
            target_ref=row.target_ref,
            candidate_id=row.candidate_id,
        )
        for row in rows
    )


def _scope_counts(
    db: Session, *, tenant_id: uuid.UUID, run_id: uuid.UUID | None, rule_set_id: uuid.UUID | None
) -> tuple[dict[str, int], dict[str, int]]:
    stmt = _scope_filter(
        select(RuleFinding.status, RuleFinding.type, func.count()).where(
            RuleFinding.tenant_id == tenant_id
        ),
        run_id=run_id,
        rule_set_id=rule_set_id,
    ).group_by(RuleFinding.status, RuleFinding.type)
    by_status: Counter[str] = Counter()
    by_type: Counter[str] = Counter()
    for status, finding_type, count in db.execute(stmt).all():
        by_status[status] += int(count)
        by_type[finding_type] += int(count)
    return dict(sorted(by_status.items())), dict(sorted(by_type.items()))


def _latest_run_id(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID | None
) -> uuid.UUID | None:
    """规则集内**最新一次编译运行**（阶段行的 rule_set 支路只认它，防历史行永久毒化）。"""

    if rule_set_id is None:
        return None
    return db.execute(
        select(RuleCompilationRun.id)
        .where(
            RuleCompilationRun.tenant_id == tenant_id,
            RuleCompilationRun.rule_set_id == rule_set_id,
        )
        .order_by(RuleCompilationRun.created_at.desc(), RuleCompilationRun.id.desc())
        .limit(1)
    ).scalar_one_or_none()


def evaluate_publish_gate(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID | None = None,
    rule_set_id: uuid.UUID | None = None,
    scope: str = "run_and_rule_set",
    ignored_candidate_ids: Iterable[uuid.UUID] = (),
) -> PublishGateResult:
    """发布门禁：未决 blocking Finding + ``waived`` 行的豁免核验 + 本体阻塞事实。

    - 默认 ``run_and_rule_set``：先查 run，再追加一次同构的规则集查询（``ix_rule_findings_rule_set_id``）；
    - ``run_only``：显式降级，只看本 run；
    - ``rule_set_only``：版本没有 ``publish_run_id`` 时的退化路径（**不查本体**：
      没有 run 就没有"本 run 观察到的 ref"这一事实）；
    - 给出 ``run_id`` 时追加 E2.6 的本体阻塞事实（:attr:`PublishGateResult.ontology_blockers`），
      其三个 code 原样进 ``violations``。
    """

    if scope not in GATE_SCOPES:
        raise LifecycleValidationError(
            f"未知门禁范围 {scope!r}（允许 {list(GATE_SCOPES)}）", code="gate_scope_invalid"
        )
    if scope in ("run_and_rule_set", "run_only") and run_id is None:
        raise LifecycleValidationError(
            f"scope={scope} 必须给出 run_id", code="gate_scope_missing"
        )
    if scope == "rule_set_only" and rule_set_id is None:
        raise LifecycleValidationError("scope=rule_set_only 必须给出 rule_set_id", code="gate_scope_missing")

    ignored_candidates = {uuid.UUID(str(item)) for item in ignored_candidate_ids}
    violations: list[str] = []
    hits: list[FindingGateHit] = []
    missing_waiver_ids: list[uuid.UUID] = []

    scopes: list[tuple[uuid.UUID | None, uuid.UUID | None]] = []
    if scope == "run_only":
        scopes.append((run_id, None))
    elif scope == "rule_set_only":
        scopes.append((None, rule_set_id))
    else:
        scopes.append((run_id, rule_set_id))
        if rule_set_id is not None:
            scopes.append((None, rule_set_id))

    seen: set[uuid.UUID] = set()
    for scope_run, scope_rule_set in scopes:
        for hit in open_blocking_findings(
            db, tenant_id=tenant_id, run_id=scope_run, rule_set_id=scope_rule_set
        ):
            if hit.candidate_id is not None and hit.candidate_id in ignored_candidates:
                continue
            # 本体 Finding 是现场展示/处置账本；发布门以同一解析器下方的
            # ontology_publish_blockers_for_run 为唯一事实源，并按 enabled 子集过滤。
            # 否则 candidate_id=NULL 的旧本体 Finding 会再次把坏候选升级成整批阻塞。
            if hit.candidate_id is None and hit.target_kind == "ontology":
                continue
            if hit.id in seen:
                continue
            seen.add(hit.id)
            hits.append(hit)

    if hits:
        violations.append("open_blocking_finding")

    # E2.5（Q7）：``semantic_dedup`` 阶段行的 ``payload.incomplete=true`` 是**独立事实源**——
    # 它与"无 open blocking Finding"并列而非替代：即使 run 级 ``dedup_incomplete`` Finding
    # 被 resolve/waive，阶段行仍然成立（去重的"没看完"不可能靠关掉一条 Finding 洗白）。
    #
    # **作用域**（E2.5 审查修复）：阶段行必须按 **run** 限定。若按 rule_set 泛查，一次历史
    # incomplete 会永久毒化整个规则集（新 run 全检完也发不出去，且阶段行没有 resolve 通道）。
    # rule_set 支路只取该规则集**最新一次 run** 的语义去重行 ⇒ 新的完整 run 自然 supersede 旧的。
    stage_targets: list[uuid.UUID] = []
    if scope == "rule_set_only":
        latest_run_id = _latest_run_id(db, tenant_id=tenant_id, rule_set_id=rule_set_id)
        if latest_run_id is not None:
            stage_targets.append(latest_run_id)
    else:
        if run_id is not None:
            stage_targets.append(run_id)
        if rule_set_id is not None:
            latest_run_id = _latest_run_id(db, tenant_id=tenant_id, rule_set_id=rule_set_id)
            if latest_run_id is not None and latest_run_id not in stage_targets:
                stage_targets.append(latest_run_id)
    for stage_run_id in stage_targets:
        stage_stmt = select(RuleCompilationStage.id).where(
            RuleCompilationStage.tenant_id == tenant_id,
            RuleCompilationStage.run_id == stage_run_id,
            RuleCompilationStage.stage == SEMANTIC_DEDUP_STAGE,
            RuleCompilationStage.payload["incomplete"].astext == "true",
        )
        if rule_set_id is not None:
            stage_stmt = stage_stmt.where(
                RuleCompilationStage.rule_set_id == rule_set_id
            )
        if db.execute(stage_stmt.limit(1)).first() is not None:
            violations.append("semantic_dedup_incomplete")
            break

    # E2.7（Q11-⑬）：E2.6 的 ``ontology_publish_blockers_for_run`` 接入发布门。
    #
    # 门禁在这里只做一件事：**原样搬运** E2.6 的阻塞事实，并让违例码可机械判定。三个 code
    # （``ontology_ref_unresolved`` / ``ontology_ref_provisional_deterministic`` /
    # ``ontology_ref_escalated``）是 E2.6 的常量，门禁不重新解释、不降级、不写别名。
    #
    # **作用域**：只有给出 ``run_id`` 才查询——本体候选按 ``last_run_id`` 归属某一次编译运行，
    # 没有 run 就没有"本 run 观察到的 ref"这一事实（``rule_set_only`` 的退化路径不猜）。
    ontology_blockers: tuple[dict[str, Any], ...] = ()
    if run_id is not None:
        from .ontology_resolver import (  # 延迟 import：避免服务层与本体层模块级互相引用
            ontology_publish_blockers_for_run,
        )

        included_candidate_ids = tuple(
            candidate_id
            for candidate_id in db.execute(
                select(CandidateRuleRevision.id).where(
                    CandidateRuleRevision.tenant_id == tenant_id,
                    CandidateRuleRevision.run_id == run_id,
                )
            ).scalars()
            if candidate_id not in ignored_candidates
        )
        ontology_blockers = tuple(
            dict(item)
            for item in ontology_publish_blockers_for_run(
                db,
                tenant_id=tenant_id,
                run_id=run_id,
                candidate_revision_ids=included_candidate_ids,
            )
        )
        for code in dict.fromkeys(
            str(item.get("code") or "") for item in ontology_blockers
        ):
            if code:
                violations.append(code)

    # waived 行必须真的有生效豁免：防 raw SQL 直接把状态改成 waived 绕过门禁
    waived_stmt = select(RuleFinding).where(
        RuleFinding.tenant_id == tenant_id, RuleFinding.status == "waived"
    )
    if ignored_candidates:
        waived_stmt = waived_stmt.where(
            (RuleFinding.candidate_id.is_(None))
            | (RuleFinding.candidate_id.notin_(ignored_candidates))
        )
    if scope == "run_only":
        waived_stmt = waived_stmt.where(RuleFinding.run_id == run_id)
    elif rule_set_id is not None:
        waived_stmt = waived_stmt.where(RuleFinding.rule_set_id == rule_set_id)
    elif run_id is not None:
        waived_stmt = waived_stmt.where(RuleFinding.run_id == run_id)
    waived_rows = list(
        db.execute(waived_stmt.execution_options(populate_existing=True)).scalars().all()
    )
    if waived_rows:
        waivers = effective_waivers(
            db, tenant_id=tenant_id, finding_ids=[row.id for row in waived_rows]
        )
        now = _utcnow()
        for row in waived_rows:
            waiver = waivers.get(row.id)
            if waiver is None:
                violations.append("waiver_missing_resolution")
                missing_waiver_ids.append(row.id)
                continue
            coverage = waiver_covers_finding(
                applicability=waiver.applicability,
                rule_set_id=row.rule_set_id,
                finding_type=row.type,
                target_kind=row.target_kind,
                target_ref=row.target_ref,
                now=now,
            )
            if not coverage.applies:
                violations.append("waiver_expired" if coverage.reason == "expired" else "waiver_not_applicable")
                missing_waiver_ids.append(row.id)

    counts_by_status: Counter[str] = Counter()
    counts_by_type: Counter[str] = Counter()
    # 计数只用**最宽**的那次范围查询：run_and_rule_set 下 run 必在规则集内，
    # 两次查询相加会把 run 的 Finding 数成两倍。
    if rule_set_id is not None and scope != "run_only":
        count_scope: tuple[uuid.UUID | None, uuid.UUID | None] = (None, rule_set_id)
    else:
        count_scope = (run_id, None)
    by_status, by_type = _scope_counts(
        db, tenant_id=tenant_id, run_id=count_scope[0], rule_set_id=count_scope[1]
    )
    counts_by_status.update(by_status)
    counts_by_type.update(by_type)

    ids = [hit.id for hit in hits]
    truncated = len(ids) > MAX_GATE_IDS
    return PublishGateResult(
        passed=not violations,
        scope=scope,
        run_id=run_id,
        rule_set_id=rule_set_id,
        violations=tuple(dict.fromkeys(violations)),
        blocking_finding_ids=tuple(ids[:MAX_GATE_IDS]),
        counts_by_status=dict(sorted(counts_by_status.items())),
        counts_by_type=dict(sorted(counts_by_type.items())),
        waiver_missing_resolution_ids=tuple(missing_waiver_ids[:MAX_GATE_IDS]),
        ontology_blockers=ontology_blockers,
        truncated=truncated,
    )


@_status_transition_entry
def mark_ready_to_publish(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID,
    rule_set_id: uuid.UUID | None = None,
    scope: str = "run_and_rule_set",
    actor_user_id: uuid.UUID | None = None,
    correlation_id: str | None = None,
    ignored_candidate_ids: Iterable[uuid.UUID] = (),
) -> str:
    """门禁通过才把 run 置 ``ready_to_publish``；否则写 ``denied`` 审计并抛错（状态不变）。"""

    correlation_id = _short_correlation_id(correlation_id)
    gate = evaluate_publish_gate(
        db,
        tenant_id=tenant_id,
        run_id=run_id,
        rule_set_id=rule_set_id,
        scope=scope,
        ignored_candidate_ids=ignored_candidate_ids,
    )
    if not gate.passed:
        _audit(
            db,
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            action=AUDIT_PUBLISH_DENIED,
            target_type="rule_compilation_run",
            target_id=run_id,
            result="denied",
            metadata={
                "run_id": run_id,
                "rule_set_id": rule_set_id,
                "gate_scope": gate.scope,
                "denied_reasons": list(gate.violations),
                "blocking_finding_ids": [str(item) for item in gate.blocking_finding_ids],
                "waiver_missing_resolution_ids": [
                    str(item) for item in gate.waiver_missing_resolution_ids
                ],
                "counts_by_type": dict(gate.counts_by_type),
                "correlation_id": correlation_id,
            },
        )
        _emit_gate_denied_metric(db, tenant_id=tenant_id, gate=gate)
        raise PublishGateBlocked(details=gate.as_details())

    _transition_entity(
        db,
        kind="run",
        model=RuleCompilationRun,
        tenant_id=tenant_id,
        entity_id=run_id,
        target_status="ready_to_publish",
        reason_code="publish_gate_passed",
        allow_internal=True,
        actor_user_id=actor_user_id,
        audit_action=AUDIT_RUN_READY,
        audit_metadata={
            "run_id": run_id,
            "rule_set_id": rule_set_id,
            "gate_scope": gate.scope,
            "counts_by_type": dict(gate.counts_by_type),
            "correlation_id": correlation_id,
        },
    )
    return "ready_to_publish"


# ============================================================================
# C2-① waiver 覆盖判定（纯函数，按序短路）
# ============================================================================


@dataclass(frozen=True)
class WaiverCoverage:
    """``waiver_covers_finding`` 的判定结果。"""

    applies: bool
    reason: str


def _parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed


def waiver_covers_finding(
    *,
    applicability: Mapping[str, Any] | None,
    rule_set_id: uuid.UUID,
    finding_type: str,
    target_kind: str,
    target_ref: str,
    now: datetime | None = None,
) -> WaiverCoverage:
    """一条 waiver 是否覆盖某条 Finding（纯函数，不碰数据库）。

    判定顺序（计划 §4）：① ``rule_set_id`` 相等 → ② 过期 → ③ ``finding`` →
    ④ ``finding_type`` → ⑤ ``target`` → ⑥ ``rule_set``（全规则集，须带 ``expires_at``）。
    """

    payload = applicability if isinstance(applicability, Mapping) else None
    if not payload:
        return WaiverCoverage(False, "missing_applicability")
    scope = str(payload.get("scope") or "")
    if scope not in APPLICABILITY_SCOPES:
        return WaiverCoverage(False, "unknown_scope")
    if str(payload.get("rule_set_id") or "") != str(rule_set_id):
        return WaiverCoverage(False, "rule_set_mismatch")

    stamp = now or _utcnow()
    expires_at = _parse_dt(payload.get("expires_at"))
    if expires_at is not None and expires_at <= stamp:
        return WaiverCoverage(False, "expired")

    target_refs = [str(item) for item in (payload.get("target_refs") or [])]
    if scope == "finding":
        if str(payload.get("target_kind") or "") != target_kind:
            return WaiverCoverage(False, "target_kind_mismatch")
        if target_ref not in target_refs:
            return WaiverCoverage(False, "target_ref_mismatch")
        return WaiverCoverage(True, "covered")
    if scope == "finding_type":
        if str(payload.get("finding_type") or "") != finding_type:
            return WaiverCoverage(False, "finding_type_mismatch")
        return WaiverCoverage(True, "covered")
    if scope == "target":
        if str(payload.get("target_kind") or "") != target_kind:
            return WaiverCoverage(False, "target_kind_mismatch")
        if target_refs and target_ref not in target_refs:
            return WaiverCoverage(False, "target_ref_mismatch")
        return WaiverCoverage(True, "covered")
    # scope == "rule_set"：宽豁免必须有时限（D14，DB CHECK 覆盖不到，这里兜底）
    if expires_at is None:
        return WaiverCoverage(False, "missing_expiry")
    return WaiverCoverage(True, "covered")


def effective_waivers(
    db: Session, *, tenant_id: uuid.UUID, finding_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, FindingResolution]:
    """批量取"最近一条未被 undo 指向、且 ``validation_status != 'failed'`` 的 waive 行"。"""

    ids = [item for item in dict.fromkeys(finding_ids)]
    if not ids:
        return {}
    rows = list(
        db.execute(
            select(FindingResolution)
            .where(
                FindingResolution.tenant_id == tenant_id,
                FindingResolution.finding_id.in_(ids),
                FindingResolution.action == "waive",
                FindingResolution.validation_status != "failed",
            )
            .order_by(FindingResolution.created_at.asc(), FindingResolution.id.asc())
            .execution_options(populate_existing=True)
        )
        .scalars()
        .all()
    )
    if not rows:
        return {}
    undone = set(
        db.execute(
            select(FindingResolution.reverts_resolution_id).where(
                FindingResolution.tenant_id == tenant_id,
                FindingResolution.reverts_resolution_id.in_([row.id for row in rows]),
            )
        )
        .scalars()
        .all()
    )
    result: dict[uuid.UUID, FindingResolution] = {}
    for row in rows:
        if row.id in undone:
            continue
        result[row.finding_id] = row  # 升序遍历 → 最后写入即最新
    return result


def effective_waiver(
    db: Session, *, tenant_id: uuid.UUID, finding_id: uuid.UUID
) -> FindingResolution | None:
    """单条 Finding 的生效豁免（无则 ``None``）。"""

    return effective_waivers(db, tenant_id=tenant_id, finding_ids=[finding_id]).get(finding_id)


# ============================================================================
# C2-② upsert_finding
# ============================================================================


@dataclass(frozen=True)
class FindingUpsertResult:
    """``upsert_finding`` 的结果。"""

    action: str
    finding_id: uuid.UUID
    status: str
    reopened: bool
    waiver_resolution_id: uuid.UUID | None
    reopen_count: int
    run_demoted: bool = False


@dataclass(frozen=True)
class ResolutionResult:
    """处置类写路径的结果。"""

    resolution_id: uuid.UUID
    finding_id: uuid.UUID
    action: str
    status: str
    reason_code: str
    escalated: bool
    candidate_demoted: bool = False


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _assert_jsonb_clean(**payloads: Any) -> None:
    """Core INSERT/UPDATE 绕过 ORM 守卫，这里补上"不保存隐藏思维链"（E1.1 D8）。"""

    for name, payload in payloads.items():
        hit = find_chain_of_thought_key(payload)
        if hit is not None:
            from ..models.rule_lifecycle_guards import ChainOfThoughtPayloadError

            raise ChainOfThoughtPayloadError(
                f"rule_lifecycle_chain_of_thought: {name} 命中思维链键 {hit}"
            )


def _coerce_incoming(
    incoming: FindingSnapshot | FindingUpsertInput,
) -> tuple[FindingSnapshot, uuid.UUID | None]:
    """把契约或快照归一为 ``(FindingSnapshot, candidate_id)``。"""

    if isinstance(incoming, FindingUpsertInput):
        fingerprint = incoming.fingerprint or compute_finding_fingerprint(
            finding_type=incoming.finding_type,
            reason_code=incoming.reason_code,
            target_kind=incoming.target_kind,
            target_ref=incoming.target_ref,
            discriminator=incoming.discriminator,
        )
        snapshot = FindingSnapshot(
            fingerprint=fingerprint,
            finding_type=incoming.finding_type,
            reason_code=incoming.reason_code,
            target_kind=incoming.target_kind,
            target_ref=incoming.target_ref,
            run_id=incoming.run_id,
            rule_set_id=incoming.rule_set_id,
            severity=incoming.severity,
            blocking=bool(incoming.blocking),
            proposals=tuple(incoming.proposals or ()),
            recommended_action=incoming.recommended_action,
            impact=dict(incoming.impact or {}),
            cluster_key=incoming.cluster_key,
            confidence_gap=incoming.confidence_gap,
            evidence=tuple(incoming.evidence or ()),
        )
        return snapshot, incoming.candidate_id
    if isinstance(incoming, FindingSnapshot):
        return incoming, None
    raise LifecycleValidationError(
        f"incoming 必须是 FindingSnapshot 或 FindingUpsertInput，实际 {type(incoming).__name__}",
        code="finding_input_invalid",
    )


def _snapshot_from_row(row: RuleFinding) -> FindingSnapshot:
    return FindingSnapshot(
        fingerprint=row.fingerprint,
        finding_type=row.type,
        reason_code=row.reason_code,
        target_kind=row.target_kind,
        target_ref=row.target_ref,
        run_id=row.run_id,
        rule_set_id=row.rule_set_id,
        severity=row.severity,
        blocking=bool(row.blocking),
        status=row.status,
        proposals=tuple(row.proposals or ()),
        recommended_action=row.recommended_action,
        impact=dict(row.impact or {}),
        cluster_key=row.cluster_key,
        confidence_gap=row.confidence_gap,
        evidence=tuple(row.evidence or ()),
        id=row.id,
        first_seen_run_id=row.first_seen_run_id,
        reopen_count=row.reopen_count,
        attempt_count=row.attempt_count,
        resolved_at=row.resolved_at,
        created_at=row.created_at,
    )


def _require_tenant_row(db: Session, model: type, tenant_id: uuid.UUID, entity_id: uuid.UUID):
    row = db.execute(
        select(model).where(model.id == entity_id, model.tenant_id == tenant_id).limit(1)
    ).scalars().one_or_none()
    if row is None:
        raise LifecycleEntityNotFound(model.__tablename__, entity_id)
    return row


def _assert_plan_legal(current_status: str, plan) -> None:
    """计划器给的列更新不得跨越非法状态边（单源仍在转换表）。"""

    if plan.action == "create":
        return
    new_status = plan.updates.get("status")
    if new_status is None or new_status == current_status:
        return
    if new_status not in (FINDING_TRANSITIONS.get(current_status) or {}):
        raise IllegalStateTransition(
            entity="finding",
            entity_id=None,
            current_status=current_status,
            target_status=new_status,
            allowed=(FINDING_TRANSITIONS.get(current_status) or {}).keys(),
        )


def _plan_reason_for_reopen(current_status: str, waiver_effective: bool | None) -> str:
    if current_status == "waived":
        return "finding_reopened_by_refind" if waiver_effective else "waiver_expired"
    return "finding_reopened_by_refind"


@_status_transition_entry
def upsert_finding(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    incoming: FindingSnapshot | FindingUpsertInput,
    waiver_effective: bool | None = None,
    actor_user_id: uuid.UUID | None = None,
    reason_code: str | None = None,
) -> FindingUpsertResult:
    """事务化 Finding 上报：``create`` / ``touch`` / ``reopen`` / ``waiver_applies``。

    - 先用 ``INSERT ... ON CONFLICT (uq_rule_findings_identity) DO NOTHING RETURNING id``
      （不靠 ``IntegrityError``，避免毒化调用方事务）；
    - 冲突则 ``SELECT ... FOR UPDATE`` 取现有行，交给 E1.1 的
      ``plan_finding_upsert`` 决策，再按 ``updates`` 逐列赋值；
    - ``waiver_effective=None`` 时由服务层判定生效豁免；``waived`` 行豁免失效按 reopen 处理
      （原因码 ``waiver_expired``）；
    - reopen 且该行 ``blocking``、其 run 处于 ``ready_to_publish`` 时，同事务把 run 退回
      ``resolving``（D2，原因码 ``ready_invalidated_by_open_blocking_finding``）。
    """

    snapshot, candidate_id = _coerce_incoming(incoming)
    if reason_code is not None:
        reason_code = _check_reason_code(reason_code, entity="finding")
    _assert_jsonb_clean(
        evidence=snapshot.evidence,
        proposals=snapshot.proposals,
        impact=snapshot.impact,
    )
    _require_tenant_row(db, _rule_set_model(), tenant_id, snapshot.rule_set_id)
    _require_tenant_row(db, RuleCompilationRun, tenant_id, snapshot.run_id)
    if candidate_id is not None:
        # 先校验：否则延迟外键会在 commit 时才炸，毒化调用方事务
        candidate = _require_tenant_row(db, CandidateRuleRevision, tenant_id, candidate_id)
        if str(candidate.rule_set_id) != str(snapshot.rule_set_id):
            raise LifecycleValidationError(
                "candidate_id 不属于 finding 的规则集",
                code="candidate_rule_set_mismatch",
                details={"candidate_id": str(candidate_id)},
            )

    now = _utcnow()
    create_plan = plan_finding_upsert(None, snapshot, now=now)
    insert_stmt = (
        pg_insert(RuleFinding)
        .values(tenant_id=tenant_id, candidate_id=candidate_id, **dict(create_plan.updates))
        .on_conflict_do_nothing(constraint="uq_rule_findings_identity")
        .returning(RuleFinding.id)
    )
    inserted = db.execute(insert_stmt).scalars().all()
    if inserted:
        return FindingUpsertResult(
            action="create",
            finding_id=inserted[0],
            status="open",
            reopened=False,
            waiver_resolution_id=None,
            reopen_count=0,
        )

    row = (
        db.execute(
            select(RuleFinding)
            .where(
                RuleFinding.tenant_id == tenant_id,
                RuleFinding.rule_set_id == snapshot.rule_set_id,
                RuleFinding.fingerprint == snapshot.fingerprint,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        .scalars()
        .one_or_none()
    )
    if row is None:  # 极端：冲突后行被并发事务删除
        raise ConcurrentStateChange(
            "finding_disappeared",
            entity="finding",
            entity_id=snapshot.fingerprint,
        )
    existing = _snapshot_from_row(row)
    if existing.fingerprint != snapshot.fingerprint:
        raise FingerprintMismatch(
            f"现有行指纹 {existing.fingerprint} 与上报 {snapshot.fingerprint} 不一致",
            details={"finding_id": str(row.id)},
        )

    waiver_flag = waiver_effective
    if waiver_flag is None and existing.status == "waived":
        waiver = effective_waivers(db, tenant_id=tenant_id, finding_ids=[row.id]).get(row.id)
        coverage = (
            waiver_covers_finding(
                applicability=waiver.applicability,
                rule_set_id=row.rule_set_id,
                finding_type=row.type,
                target_kind=row.target_kind,
                target_ref=row.target_ref,
                now=now,
            )
            if waiver is not None
            else WaiverCoverage(False, "missing_waiver")
        )
        waiver_flag = bool(waiver is not None and coverage.applies)

    plan = plan_finding_upsert(existing, snapshot, now=now, waiver_effective=waiver_flag)
    _assert_plan_legal(existing.status, plan)
    for key, value in plan.updates.items():
        setattr(row, key, value)
    if candidate_id is not None:
        row.candidate_id = candidate_id
    db.flush()

    reopened = plan.action == "reopen"
    waiver_resolution_id: uuid.UUID | None = None
    if plan.action == "waiver_applies":
        waiver = effective_waivers(db, tenant_id=tenant_id, finding_ids=[row.id]).get(row.id)
        waiver_resolution_id = waiver.id if waiver is not None else None
    elif reopened:
        reason = reason_code or _plan_reason_for_reopen(existing.status, waiver_flag)
        _audit(
            db,
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            action=AUDIT_FINDING_REOPENED,
            target_type="rule_finding",
            target_id=row.id,
            metadata={
                "finding_id": row.id,
                "status_from": existing.status,
                "status_to": "open",
                "reason_code": reason,
                "finding_type": row.type,
                "finding_reason_code": row.reason_code,
                "blocking": bool(row.blocking),
                "reopen_count": int(row.reopen_count),
                "evidence_sha256": _sha256(row.evidence),
                "run_id": row.run_id,
                "rule_set_id": row.rule_set_id,
            },
        )

    run_demoted = False
    if reopened and existing.blocking:
        run_status = _scalar_status(db, RuleCompilationRun, tenant_id, existing.run_id)
        if run_status == "ready_to_publish":
            if _cas_transition(
                db,
                model=RuleCompilationRun,
                tenant_id=tenant_id,
                entity_id=existing.run_id,
                expected_statuses=("ready_to_publish",),
                target_status="resolving",
            ):
                run_demoted = True
                _audit(
                    db,
                    tenant_id=tenant_id,
                    actor_user_id=actor_user_id,
                    action=AUDIT_RUN_DEMOTED,
                    target_type="rule_compilation_run",
                    target_id=existing.run_id,
                    metadata={
                        "run_id": existing.run_id,
                        "status_from": "ready_to_publish",
                        "status_to": "resolving",
                        "reason_code": "ready_invalidated_by_open_blocking_finding",
                        "finding_id": row.id,
                        "rule_set_id": row.rule_set_id,
                    },
                )

    return FindingUpsertResult(
        action=plan.action,
        finding_id=row.id,
        status=row.status,
        reopened=reopened,
        waiver_resolution_id=waiver_resolution_id,
        reopen_count=int(row.reopen_count),
        run_demoted=run_demoted,
    )


def _rule_set_model():
    from ..models import RuleSet  # 局部 import：避免模块级循环

    return RuleSet


# ============================================================================
# C2-③ 处置写路径（resolve / waive / revoke / undo）
# ============================================================================


def _load_finding_for_decision(
    db: Session, *, tenant_id: uuid.UUID, finding_id: uuid.UUID, code: str
) -> RuleFinding:
    finding = _load_entity(db, RuleFinding, tenant_id, finding_id)
    if finding.status not in FINDING_DECISION_SOURCES:
        raise IllegalStateTransition(
            code=code,
            entity="finding",
            entity_id=finding_id,
            current_status=finding.status,
            target_status=None,
            allowed=FINDING_DECISION_SOURCES,
        )
    return finding


def _ensure_escalated(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    finding: RuleFinding,
    actor_user_id: uuid.UUID | None,
) -> bool:
    """处置前先把 ``open`` / ``auto_repairing`` 提升为 ``escalated``（同事务内的合法一步）。"""

    if finding.status == "escalated":
        return False
    _cas_or_raise(
        db,
        kind="finding",
        model=RuleFinding,
        tenant_id=tenant_id,
        entity_id=finding.id,
        expected_statuses=(finding.status,),
        target_status="escalated",
    )
    _audit(
        db,
        tenant_id=tenant_id,
        actor_user_id=actor_user_id,
        action=AUDIT_FINDING_ESCALATED,
        target_type="rule_finding",
        target_id=finding.id,
        metadata={
            "finding_id": finding.id,
            "status_from": finding.status,
            "status_to": "escalated",
            "reason_code": "escalation_requested",
            "rule_set_id": finding.rule_set_id,
        },
    )
    return True


def _assert_rationale_substance(rationale: RationaleSpec) -> None:
    if not rationale.has_substance:
        raise WaiverIncomplete(
            f"理由内容空洞（summary 至少 {len(rationale.summary.strip())} 字，"
            "需要更完整的说明或 evidence_refs）"
        )


def _validate_waiver(
    *,
    finding: RuleFinding,
    request: WaiverRequest,
    impact_snapshot: Mapping[str, Any] | None,
    mode: str = "off",
) -> Mapping[str, Any]:
    """四要素校验：理由 / 范围 / 操作者 / 影响快照（服务生成）。

    E6.4 / Q7：``mode == "live"`` 时追加**第 5 要素**——**所有 scope** 的豁免都必须给出
    ``expires_at``（不只是 ``rule_set`` 宽豁免）。理由：live 档下 waiver 是阻塞 Finding
    唯一的人类出口（R6），"永久豁免"等于把阻塞项变成永久静默；``off`` / ``shadow``
    档口径不变（既有调用逐字节不变）。第 5 要素落在既有 ``applicability`` JSONB，
    **不加表 / 列 / CHECK**。
    """

    _assert_rationale_substance(request.rationale)
    if str(request.applicability.rule_set_id) != str(finding.rule_set_id):
        raise WaiverIncomplete(
            "applicability.rule_set_id 必须等于 Finding 所属规则集",
            details={"finding_id": str(finding.id)},
        )
    if request.applicability.scope == "rule_set" and request.resolver_type != "human":
        raise WaiverIncomplete("scope=rule_set 的宽豁免必须由 human 授予（须带 expires_at）")
    if mode == "live" and request.applicability.expires_at is None:
        raise LifecycleValidationError(
            (
                "live 档下所有 scope 的 waiver 都必须给出 expires_at（第 5 要素）："
                "豁免到期即失效，发布门会以 waiver_expired 复核"
            ),
            code=WAIVER_REQUIRES_EXPIRY_CODE,
            details={
                "finding_id": str(finding.id),
                "scope": request.applicability.scope,
                "blocking": bool(finding.blocking),
            },
        )
    if impact_snapshot is not None and not impact_snapshot:
        raise WaiverIncomplete("impact_snapshot 不能为空")
    return impact_snapshot or {}


def _build_waiver_impact_snapshot(
    db: Session,
    *,
    finding: RuleFinding,
    request: WaiverRequest,
    actor_user_id: uuid.UUID | None,
) -> dict[str, Any]:
    """影响快照由**服务**按数据库现况生成（客户端传入一律丢弃）。"""

    applicability = request.applicability
    truncated = False

    open_hits = open_blocking_findings(
        db, tenant_id=finding.tenant_id, run_id=finding.run_id, rule_set_id=finding.rule_set_id
    )
    candidate_ids: list[str] = []
    rule_keys: list[str] = []
    for hit in open_hits:
        if hit.candidate_id is not None and str(hit.candidate_id) not in candidate_ids:
            candidate_ids.append(str(hit.candidate_id))
        if hit.target_kind == "rule" and hit.target_ref not in rule_keys:
            rule_keys.append(hit.target_ref)
    if len(candidate_ids) > MAX_APPLICABILITY_REFS:
        candidate_ids = candidate_ids[:MAX_APPLICABILITY_REFS]
        truncated = True
    if len(rule_keys) > MAX_APPLICABILITY_REFS:
        rule_keys = rule_keys[:MAX_APPLICABILITY_REFS]
        truncated = True

    published = db.execute(
        select(RuleSetVersion)
        .where(
            RuleSetVersion.tenant_id == finding.tenant_id,
            RuleSetVersion.rule_set_id == finding.rule_set_id,
            RuleSetVersion.status == "published",
        )
        .limit(1)
    ).scalars().one_or_none()
    published_rule_keys: set[str] = set()
    affected_rule_count = 0
    if published is not None:
        from ..models import RuleIdentity  # 局部 import：避免模块级循环

        identity_ids = db.execute(
            select(RuleRevision.rule_identity_id)
            .join(
                RuleSetVersionItem,
                RuleSetVersionItem.rule_revision_id == RuleRevision.id,
            )
            .where(
                RuleSetVersionItem.tenant_id == finding.tenant_id,
                RuleSetVersionItem.rule_set_version_id == published.id,
            )
        ).scalars().all()
        affected_rule_count = len(identity_ids)
        if identity_ids:
            keys = db.execute(
                select(RuleIdentity.rule_key).where(
                    RuleIdentity.tenant_id == finding.tenant_id,
                    RuleIdentity.id.in_(list(dict.fromkeys(identity_ids))),
                )
            ).scalars().all()
            published_rule_keys = {str(key) for key in keys}

    total_open_blocking = len(open_hits)
    gate_ids = [str(hit.id) for hit in open_hits]
    blocker_removed = str(finding.id) in gate_ids
    publish_blocked_after = any(item != str(finding.id) for item in gate_ids)
    if finding.severity == "error" and finding.target_ref in published_rule_keys:
        risk_level = "high"
    elif finding.blocking:
        risk_level = "medium"
    else:
        risk_level = "low"

    return {
        "generated_at": _utcnow().isoformat(),
        "generated_by": f"{request.resolver_type}:{request.resolver_id}"[:128],
        "scope": applicability.scope,
        "rule_set_id": str(finding.rule_set_id),
        "finding": {
            "id": str(finding.id),
            "type": finding.type,
            "severity": finding.severity,
            "blocking": bool(finding.blocking),
            "reason_code": finding.reason_code,
            "target_kind": finding.target_kind,
            "target_ref": finding.target_ref,
        },
        "affected": {
            "candidate_ids": candidate_ids,
            "rule_keys": rule_keys,
            "open_blocking_findings_total": int(total_open_blocking),
            "open_blocking_findings_after_waiver": max(0, int(total_open_blocking) - (1 if blocker_removed else 0)),
        },
        "execution": {
            "published_version_id": str(published.id) if published is not None else None,
            "publish_blocked_before": bool(gate_ids),
            "publish_blocked_after": publish_blocked_after,
            "affected_rule_count": int(affected_rule_count),
        },
        "risk_level": risk_level,
        "expires_at": applicability.expires_at.isoformat() if applicability.expires_at else None,
        "truncated": truncated,
        "actor_user_id": str(actor_user_id) if actor_user_id else None,
    }


@_status_transition_entry
def waive_finding(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    finding_id: uuid.UUID,
    rationale: RationaleSpec | Mapping[str, Any],
    applicability: ApplicabilitySpec | Mapping[str, Any],
    resolver_type: str,
    resolver_id: str,
    actor_user_id: uuid.UUID | None = None,
    _impact_snapshot_override: Mapping[str, Any] | None = None,
    reason_code: str = "waiver_granted",
    correlation_id: str | None = None,
    mode: str = "off",
) -> ResolutionResult:
    """豁免一条 Finding（四要素缺一不可；live 档追加第 5 要素：有效期）。

    写入顺序（同事务、同一 savepoint）：① 先写 ``FindingResolution(action="waive")``；
    ② 再 CAS ``rule_findings``（``open/auto_repairing/escalated → waived``，``resolved_at=now``）；
    ③ 审计。CAS 失败整体回滚，**不留孤儿豁免行**。

    ``mode``（E6.4 / Q7）：``rules.lifecycle_v2_mode`` 的生效档；``live`` 时**所有 scope**
    都要求 ``applicability.expires_at``，缺失 ⇒ ``waiver_requires_expiry``（409）。
    默认 ``"off"`` ⇒ 既有调用方逐字节不变。

    **影响快照一律由服务生成**（``_build_waiver_impact_snapshot``）：它决定 ``risk_level``
    与"豁免后是否仍阻塞发布"，绝不允许客户端控制。``_impact_snapshot_override`` 是
    **私有测试钩子**（不是生产入参）：服务先算完整快照，再把它记在
    ``_test_override_sha256`` 里——覆盖不了任何服务所有权键。
    """

    correlation_id = _short_correlation_id(correlation_id)
    reason_code = _check_reason_code(reason_code, entity="finding", entity_id=finding_id)
    request = _validate_contract(
        WaiverRequest,
        {
            "finding_id": finding_id,
            "rationale": rationale,
            "applicability": applicability,
            "resolver_type": resolver_type,
            "resolver_id": resolver_id,
            "actor_user_id": actor_user_id,
            "reason_code": reason_code,
        },
    )
    finding = _load_finding_for_decision(
        db, tenant_id=tenant_id, finding_id=finding_id, code="finding_not_open_for_waiver"
    )
    injected = (
        dict(_impact_snapshot_override) if _impact_snapshot_override is not None else None
    )
    _validate_waiver(
        finding=finding, request=request, impact_snapshot=injected, mode=mode
    )
    impact = _build_waiver_impact_snapshot(
        db, finding=finding, request=request, actor_user_id=actor_user_id
    )
    if injected is not None:
        # 私有测试钩子：只登记本次注入的摘要，**不改写**任何服务所有权键
        impact["_test_override_sha256"] = _sha256(injected)
    _assert_jsonb_clean(rationale=request.rationale.to_payload(), impact_snapshot=impact)
    now = _utcnow()

    with _savepoint(db):
        resolution = FindingResolution(
            tenant_id=tenant_id,
            rule_set_id=finding.rule_set_id,
            finding_id=finding.id,
            action="waive",
            rationale=request.rationale.to_payload(),
            applicability=request.applicability.to_payload(),
            impact_snapshot=impact,
            validation={"correlation_id": correlation_id} if correlation_id else {},
            resolver_type=request.resolver_type,
            resolver_id=request.resolver_id,
            validation_status="pending",
        )
        db.add(resolution)
        db.flush()
        escalated = _ensure_escalated(
            db, tenant_id=tenant_id, finding=finding, actor_user_id=actor_user_id
        )
        _cas_or_raise(
            db,
            kind="finding",
            model=RuleFinding,
            tenant_id=tenant_id,
            entity_id=finding.id,
            expected_statuses=("escalated",),
            target_status="waived",
            extra_values={"resolved_at": now},
        )

    _audit(
        db,
        tenant_id=tenant_id,
        actor_user_id=actor_user_id,
        action=AUDIT_FINDING_WAIVED,
        target_type="rule_finding",
        target_id=finding.id,
        metadata={
            "finding_id": finding.id,
            "resolution_id": resolution.id,
            "resolution_action": "waive",
            "status_from": finding.status,
            "status_to": "waived",
            "reason_code": request.reason_code,
            "resolver_type": request.resolver_type,
            "scope": request.applicability.scope,
            "rule_set_id": finding.rule_set_id,
            "finding_type": finding.type,
            "finding_reason_code": finding.reason_code,
            "blocking": bool(finding.blocking),
            "rationale_sha256": _sha256(request.rationale.to_payload()),
            "rationale_keys": sorted(request.rationale.to_payload().keys()),
            "impact_snapshot_sha256": _sha256(impact),
        },
    )
    if request.resolver_type == "human":
        _emit_human_decision_metric(
            db,
            tenant_id=tenant_id,
            reason_code="status_transition",
            refs={"finding_id": finding.id, "rule_set_id": finding.rule_set_id},
            counts={"waived": 1},
        )
    return ResolutionResult(
        resolution_id=resolution.id,
        finding_id=finding.id,
        action="waive",
        status="waived",
        reason_code=request.reason_code,
        escalated=escalated,
    )


def _validate_contract(model, payload: Mapping[str, Any]):
    """pydantic 校验失败统一转成 ``LifecycleValidationError``（仍是 ValueError）。"""

    from pydantic import ValidationError

    try:
        return model.model_validate(dict(payload))
    except ValidationError as exc:
        raise LifecycleValidationError(
            f"{model.__name__} 校验失败: {exc.errors()[:3]}",
            code="contract_invalid",
            details={"errors": [str(item.get("msg")) for item in exc.errors()[:3]]},
        ) from exc


@_status_transition_entry
def resolve_finding(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    finding_id: uuid.UUID,
    action: str,
    rationale: RationaleSpec | Mapping[str, Any],
    resolver_type: str,
    resolver_id: str,
    actor_user_id: uuid.UUID | None = None,
    patch: Mapping[str, Any] | None = None,
    validation: Mapping[str, Any] | None = None,
    reason_code: str | None = None,
    correlation_id: str | None = None,
    blocking_policy: str = BLOCKING_POLICY_ALLOW,
) -> ResolutionResult:
    """处置一条 Finding（LLM / 人 / 系统）：先写处置行，再 CAS 到终态。

    ``blocking_policy``（E6.4 / Q8-b）：

    - ``allow``（**默认**）：历史行为，内部调用与既有用例逐字节不变；
    - ``verified_only``：**用户面入口**在 live 档必传。``finding.blocking`` 为真且动作
      不在 :data:`BLOCKING_POLICY_EXEMPT_ACTIONS`（空集，见 R6）⇒
      ``blocking_finding_requires_waiver_or_verified_resolution``；检查发生在
      **写处置行之前** ⇒ 零 ``FindingResolution`` 行。``waive`` / ``undo`` 不属本函数，
      因此不受影响。

      **两个入口的可达性不同（实测，复审 N4）**：``POST /api/rule-findings/{id}/resolve``
      上这是**可达的 409**（R5 登记的 "200 → 409"）；收件箱入口上 blocking 项的
      ``allowed_actions`` 已收敛为 ``("waive",)``，非豁免动作在派发前就被 422
      ``action_not_allowed`` 拦下 ⇒ 这条策略在收件箱是**纵深防御**。
    """

    if blocking_policy not in BLOCKING_POLICIES:
        raise LifecycleValidationError(
            f"blocking_policy 只能是 {list(BLOCKING_POLICIES)}，实际 {blocking_policy!r}",
            code="blocking_policy_invalid",
        )
    correlation_id = _short_correlation_id(correlation_id)
    request = _validate_contract(
        ResolutionRequest,
        {
            "finding_id": finding_id,
            "action": action,
            "rationale": rationale,
            "resolver_type": resolver_type,
            "resolver_id": resolver_id,
            "actor_user_id": actor_user_id,
            "patch": dict(patch or {}),
            "validation": dict(validation or {}),
            "reason_code": reason_code,
        },
    )
    _assert_jsonb_clean(patch=dict(request.patch), validation=dict(request.validation))
    target_status, default_reason = RESOLUTION_ACTION_TARGETS[request.action]
    resolved_reason = _check_reason_code(
        request.reason_code or default_reason, entity="finding", entity_id=finding_id
    )
    if target_status == "rejected" and resolved_reason not in REJECT_REASON_CODES:
        raise LifecycleValidationError(
            f"拒绝类原因码必须是 {list(REJECT_REASON_CODES)} 之一，实际 {resolved_reason!r}",
            code="reason_code_not_allowed",
        )
    finding = _load_finding_for_decision(
        db, tenant_id=tenant_id, finding_id=finding_id, code="finding_not_open_for_resolution"
    )
    if (
        blocking_policy == BLOCKING_POLICY_VERIFIED_ONLY
        and bool(finding.blocking)
        and request.action not in BLOCKING_POLICY_EXEMPT_ACTIONS
    ):
        # **写处置行之前**拒绝：零 FindingResolution 行（零写入）
        raise LifecycleValidationError(
            (
                "blocking Finding 不得由普通处置关闭：唯一人类出口是带有效期的 waiver"
                "（或重新编译后由验证链路产出 verified_resolved）"
            ),
            code=BLOCKING_FINDING_POLICY_CODE,
            details={
                "finding_id": str(finding.id),
                "action": request.action,
                "blocking": True,
                "exempt_actions": list(BLOCKING_POLICY_EXEMPT_ACTIONS),
                "waiver_channel": "POST /api/exceptions/inbox/{work_item_id}/resolve action=waive",
            },
        )
    _assert_jsonb_clean(patch=dict(request.patch), validation=dict(request.validation))
    now = _utcnow()

    with _savepoint(db):
        resolution = FindingResolution(
            tenant_id=tenant_id,
            rule_set_id=finding.rule_set_id,
            finding_id=finding.id,
            action=request.action,
            patch=dict(request.patch),
            rationale=request.rationale.to_payload(),
            validation=dict(request.validation),
            resolver_type=request.resolver_type,
            resolver_id=request.resolver_id,
            validation_status="pending",
        )
        db.add(resolution)
        db.flush()
        escalated = _ensure_escalated(
            db, tenant_id=tenant_id, finding=finding, actor_user_id=actor_user_id
        )
        _cas_or_raise(
            db,
            kind="finding",
            model=RuleFinding,
            tenant_id=tenant_id,
            entity_id=finding.id,
            expected_statuses=("escalated",),
            target_status=target_status,
            extra_values={"resolved_at": None if target_status == "open" else now},
        )

    audit_action = (
        AUDIT_FINDING_REJECTED if target_status == "rejected" else AUDIT_FINDING_RESOLVED
    )
    _audit(
        db,
        tenant_id=tenant_id,
        actor_user_id=actor_user_id,
        action=audit_action,
        target_type="rule_finding",
        target_id=finding.id,
        metadata={
            "finding_id": finding.id,
            "resolution_id": resolution.id,
            "resolution_action": request.action,
            "status_from": finding.status,
            "status_to": target_status,
            "reason_code": resolved_reason,
            "resolver_type": request.resolver_type,
            "rule_set_id": finding.rule_set_id,
            "finding_type": finding.type,
            "finding_reason_code": finding.reason_code,
            "blocking": bool(finding.blocking),
            "rationale_sha256": _sha256(request.rationale.to_payload()),
            "rationale_keys": sorted(request.rationale.to_payload().keys()),
        },
    )
    if request.resolver_type == "human":
        _emit_human_decision_metric(
            db,
            tenant_id=tenant_id,
            reason_code="manual_rejected" if target_status == "rejected" else "manual_accepted",
            refs={"finding_id": finding.id, "rule_set_id": finding.rule_set_id},
            counts={"resolved": 1},
        )
    return ResolutionResult(
        resolution_id=resolution.id,
        finding_id=finding.id,
        action=request.action,
        status=target_status,
        reason_code=resolved_reason,
        escalated=escalated,
    )


def _latest_resolution(
    db: Session, *, tenant_id: uuid.UUID, finding_id: uuid.UUID
) -> FindingResolution | None:
    return (
        db.execute(
            select(FindingResolution)
            .where(
                FindingResolution.tenant_id == tenant_id,
                FindingResolution.finding_id == finding_id,
                FindingResolution.action != "undo",
            )
            .order_by(FindingResolution.created_at.desc(), FindingResolution.id.desc())
            .limit(1)
        )
        .scalars()
        .one_or_none()
    )


@_status_transition_entry
def revoke_waiver(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    finding_id: uuid.UUID,
    resolver_type: str = "human",
    resolver_id: str,
    actor_user_id: uuid.UUID | None = None,
    reason_code: str = "waiver_revoked",
    correlation_id: str | None = None,
) -> ResolutionResult:
    """撤销豁免：写 ``undo`` 处置行（指向原 waive）后 CAS ``waived → open``（``resolved_at=NULL``）。"""

    correlation_id = _short_correlation_id(correlation_id)
    reason_code = _check_reason_code(reason_code, entity="finding", entity_id=finding_id)
    finding = _load_entity(db, RuleFinding, tenant_id, finding_id)
    if finding.status != "waived":
        raise IllegalStateTransition(
            code="finding_not_waived",
            entity="finding",
            entity_id=finding_id,
            current_status=finding.status,
            target_status="open",
            allowed=("waived",),
        )
    waiver = effective_waivers(db, tenant_id=tenant_id, finding_ids=[finding_id]).get(finding_id)
    if waiver is None:
        raise LifecycleValidationError(
            "找不到生效的 waiver 处置行（状态被 raw SQL 改过？）", code="waiver_resolution_missing"
        )
    now = _utcnow()
    with _savepoint(db):
        undo = FindingResolution(
            tenant_id=tenant_id,
            rule_set_id=finding.rule_set_id,
            finding_id=finding.id,
            action="undo",
            rationale={"summary": f"waiver revoked: {reason_code}"[:200]},
            resolver_type=resolver_type,
            resolver_id=resolver_id,
            reverts_resolution_id=waiver.id,
            validation_status="not_applicable",
            validated_at=now,
        )
        db.add(undo)
        db.flush()
        _cas_or_raise(
            db,
            kind="finding",
            model=RuleFinding,
            tenant_id=tenant_id,
            entity_id=finding.id,
            expected_statuses=("waived",),
            target_status="open",
            extra_values={"resolved_at": None},
        )
    _audit(
        db,
        tenant_id=tenant_id,
        actor_user_id=actor_user_id,
        action=AUDIT_FINDING_WAIVER_REVOKED,
        target_type="rule_finding",
        target_id=finding.id,
        metadata={
            "finding_id": finding.id,
            "resolution_id": undo.id,
            "resolution_action": "undo",
            "status_from": "waived",
            "status_to": "open",
            "reason_code": reason_code,
            "resolver_type": resolver_type,
            "rule_set_id": finding.rule_set_id,
            "finding_type": finding.type,
            "blocking": bool(finding.blocking),
        },
    )
    if resolver_type == "human":
        _emit_human_decision_metric(
            db,
            tenant_id=tenant_id,
            reason_code="verdict_override",
            refs={"finding_id": finding.id, "rule_set_id": finding.rule_set_id},
            counts={"waiver_revoked": 1},
        )
    return ResolutionResult(
        resolution_id=undo.id,
        finding_id=finding.id,
        action="undo",
        status="open",
        reason_code=reason_code,
        escalated=False,
    )


@_status_transition_entry
def undo_resolution(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    finding_id: uuid.UUID,
    resolution_id: uuid.UUID | None = None,
    resolver_type: str = "human",
    resolver_id: str,
    actor_user_id: uuid.UUID | None = None,
    reason_code: str = "resolution_undone",
    correlation_id: str | None = None,
) -> ResolutionResult:
    """撤销处置：写 ``undo`` 行 + CAS 回到 ``open``；候选若已 ``accepted`` 则退回 ``escalated``。"""

    correlation_id = _short_correlation_id(correlation_id)
    request = _validate_contract(
        UndoResolutionRequest,
        {
            "finding_id": finding_id,
            "resolution_id": resolution_id,
            "resolver_type": resolver_type,
            "resolver_id": resolver_id,
            "actor_user_id": actor_user_id,
            "reason_code": reason_code,
        },
    )
    if reason_code not in FINDING_REOPEN_REASONS:
        raise LifecycleValidationError(
            f"撤销原因码必须是 {list(FINDING_REOPEN_REASONS)} 之一", code="reason_code_not_allowed"
        )
    finding = _load_entity(db, RuleFinding, tenant_id, finding_id)
    if finding.status not in FINDING_CLOSED_STATUSES:
        raise IllegalStateTransition(
            code="finding_not_closed_for_undo",
            entity="finding",
            entity_id=finding_id,
            current_status=finding.status,
            target_status="open",
            allowed=sorted(FINDING_CLOSED_STATUSES),
        )
    target = (
        _load_entity(db, FindingResolution, tenant_id, request.resolution_id)
        if request.resolution_id is not None
        else _latest_resolution(db, tenant_id=tenant_id, finding_id=finding_id)
    )
    if target is None:
        raise LifecycleValidationError("找不到可撤销的处置行", code="resolution_missing")
    if str(target.finding_id) != str(finding.id):
        raise LifecycleValidationError(
            "resolution_id 不属于该 Finding", code="resolution_finding_mismatch"
        )
    now = _utcnow()
    with _savepoint(db):
        undo = FindingResolution(
            tenant_id=tenant_id,
            rule_set_id=finding.rule_set_id,
            finding_id=finding.id,
            action="undo",
            rationale={"summary": f"resolution undone: {reason_code}"[:200]},
            resolver_type=request.resolver_type,
            resolver_id=request.resolver_id,
            reverts_resolution_id=target.id,
            validation_status="not_applicable",
            validated_at=now,
        )
        db.add(undo)
        db.flush()
        _cas_or_raise(
            db,
            kind="finding",
            model=RuleFinding,
            tenant_id=tenant_id,
            entity_id=finding.id,
            expected_statuses=(finding.status,),
            target_status="open",
            extra_values={"resolved_at": None},
        )
        candidate_demoted = _demote_accepted_candidate(db, tenant_id=tenant_id, finding=finding)
    _audit(
        db,
        tenant_id=tenant_id,
        actor_user_id=actor_user_id,
        action=AUDIT_RESOLUTION_UNDONE,
        target_type="finding_resolution",
        target_id=undo.id,
        metadata={
            "finding_id": finding.id,
            "resolution_id": undo.id,
            "resolution_action": "undo",
            "status_from": finding.status,
            "status_to": "open",
            "reason_code": reason_code,
            "resolver_type": request.resolver_type,
            "rule_set_id": finding.rule_set_id,
            "finding_type": finding.type,
        },
    )
    if request.resolver_type == "human":
        _emit_human_decision_metric(
            db,
            tenant_id=tenant_id,
            reason_code="verdict_override",
            refs={"finding_id": finding.id, "rule_set_id": finding.rule_set_id},
            counts={"resolution_undone": 1},
        )
    return ResolutionResult(
        resolution_id=undo.id,
        finding_id=finding.id,
        action="undo",
        status="open",
        reason_code=reason_code,
        escalated=False,
        candidate_demoted=candidate_demoted,
    )


def _demote_accepted_candidate(
    db: Session, *, tenant_id: uuid.UUID, finding: RuleFinding
) -> bool:
    """Finding 指向的候选若已 ``accepted``，撤销处置时退回 ``escalated``（计划 table）。

    定位优先用 ``finding.candidate_id``（有复合外键保障，是权威关联）；只有在它为空时才
    退化为"按 ``target_ref == candidate.fingerprint`` 猜"——否则 ``target_ref`` 一旦写成
    ``candidate:<id>`` 之类的形式，E6.2 的"撤销处置 → 退回重编译"就会静默落空。
    """

    candidate: CandidateRuleRevision | None = None
    if finding.candidate_id is not None:
        candidate = (
            db.execute(
                select(CandidateRuleRevision).where(
                    CandidateRuleRevision.tenant_id == tenant_id,
                    CandidateRuleRevision.id == finding.candidate_id,
                )
            )
            .scalars()
            .one_or_none()
        )
    if candidate is None and finding.target_kind == "candidate":
        candidate = (
            db.execute(
                select(CandidateRuleRevision)
                .where(
                    CandidateRuleRevision.tenant_id == tenant_id,
                    CandidateRuleRevision.rule_set_id == finding.rule_set_id,
                    CandidateRuleRevision.fingerprint == finding.target_ref,
                )
                .limit(1)
            )
            .scalars()
            .one_or_none()
        )
    if candidate is None or candidate.status != "accepted":
        return False
    if not _cas_transition(
        db,
        model=CandidateRuleRevision,
        tenant_id=tenant_id,
        entity_id=candidate.id,
        expected_statuses=("accepted",),
        target_status="escalated",
    ):
        return False
    _audit(
        db,
        tenant_id=tenant_id,
        actor_user_id=None,
        action=AUDIT_CANDIDATE_DEMOTED,
        target_type="candidate_rule_revision",
        target_id=candidate.id,
        metadata={
            "status_from": "accepted",
            "status_to": "escalated",
            "reason_code": "resolution_undone",
            "finding_id": finding.id,
            "rule_set_id": finding.rule_set_id,
            "candidate_no": int(candidate.candidate_no),
        },
    )
    return True


@_status_transition_entry
def mark_resolution_validated(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    resolution_id: uuid.UUID,
    status: str,
    validation: Mapping[str, Any] | None = None,
    actor_user_id: uuid.UUID | None = None,
) -> str:
    """CAS ``pending → passed|failed``（同一个处置行只能被校验一次）。

    已不是 ``pending``（passed/failed/not_applicable）→ ``IllegalStateTransition
    (code="resolution_not_pending")``：这是**状态机错误**，不是并发冲突；只有回读仍为
    ``pending`` 却 CAS 落空（真写-写竞态）才是 ``cas_lost``。
    """

    if status not in ("passed", "failed"):
        raise LifecycleValidationError(
            f"校验结果只能是 passed/failed，实际 {status!r}", code="validation_status_invalid"
        )
    row = _load_entity(db, FindingResolution, tenant_id, resolution_id)
    if row.validation_status != "pending":
        raise IllegalStateTransition(
            code="resolution_not_pending",
            entity="finding_resolution",
            entity_id=resolution_id,
            current_status=row.validation_status,
            target_status=status,
            allowed=("pending",),
        )
    payload = dict(validation or {})
    _assert_jsonb_clean(validation=payload)
    rows = db.execute(
        update(FindingResolution)
        .where(
            FindingResolution.id == resolution_id,
            FindingResolution.tenant_id == tenant_id,
            FindingResolution.validation_status == "pending",
        )
        .values(
            validation_status=status,
            validation=payload,
            validated_at=_utcnow(),
        )
        .returning(FindingResolution.id)
        .execution_options(synchronize_session="fetch")
    ).scalars().all()
    if not rows:
        current = db.execute(
            select(FindingResolution.validation_status).where(
                FindingResolution.id == resolution_id,
                FindingResolution.tenant_id == tenant_id,
            )
        ).scalar_one_or_none()
        raise ConcurrentStateChange(
            "already_transitioned" if current == status else "cas_lost",
            entity="finding_resolution",
            entity_id=resolution_id,
            current_status=current,
            target_status=status,
            details={"expected_statuses": ["pending"]},
        )
    return status


# ============================================================================
# C3-① 发布事务
# ============================================================================


@dataclass(frozen=True)
class VersionPublishResult:
    """``publish_version`` 的结果。"""

    version_id: uuid.UUID
    rule_set_id: uuid.UUID
    version_no: int
    status: str
    content_hash: str
    superseded_version_ids: tuple[uuid.UUID, ...]
    recovered_stale_version_ids: tuple[uuid.UUID, ...]
    gate: PublishGateResult | None


@_status_transition_entry
def create_draft_version(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    version_no: int | None = None,
    source: str = "compiler",
    label: str | None = None,
    created_by: str | None = None,
    publish_run_id: uuid.UUID | None = None,
    parent_version_id: uuid.UUID | None = None,
    content_hash: str | None = None,
    stats: Mapping[str, Any] | None = None,
) -> RuleSetVersion:
    """新建 ``draft`` 版本（**只能以 draft 插入**；版本号在规则集行锁内分配）。"""

    rule_set = rule_service.get_rule_set(db, tenant_id, rule_set_id, for_update=True)
    if rule_set is None:
        raise LifecycleEntityNotFound("rule_sets", rule_set_id)
    if publish_run_id is not None:
        _require_tenant_row(db, RuleCompilationRun, tenant_id, publish_run_id)
    if version_no is None:
        current_max = db.execute(
            select(func.max(RuleSetVersion.version_no)).where(
                RuleSetVersion.tenant_id == tenant_id,
                RuleSetVersion.rule_set_id == rule_set_id,
            )
        ).scalar_one_or_none()
        version_no = int(current_max or 0) + 1
    payload = dict(stats or {})
    _assert_jsonb_clean(stats=payload)
    version = RuleSetVersion(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        version_no=int(version_no),
        content_hash=content_hash or "0" * 64,
        status="draft",
        source=source,
        label=label,
        created_by=created_by,
        publish_run_id=publish_run_id,
        parent_version_id=parent_version_id,
        stats=payload,
    )
    db.add(version)
    db.flush()
    return version


def _load_version_items(
    db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID
) -> list[RuleSetVersionItem]:
    return list(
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


@_status_transition_entry
def add_version_item(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
    rule_revision_id: uuid.UUID | None = None,
    rule_group_revision_id: uuid.UUID | None = None,
    ordinal: int | None = None,
    enabled: bool = True,
) -> RuleSetVersionItem:
    """给 ``draft`` / ``publishing`` 版本追加成员（已发布版本追加会被守卫与触发器拒绝）。"""

    version = _load_entity(db, RuleSetVersion, tenant_id, version_id)
    if version.status not in ("draft", "publishing"):
        raise IllegalStateTransition(
            code="version_not_draft",
            entity="version",
            entity_id=version_id,
            current_status=version.status,
            target_status=version.status,
            allowed=("draft", "publishing"),
        )
    if (rule_revision_id is None) == (rule_group_revision_id is None):
        raise LifecycleValidationError(
            "成员必须且只能指定 rule_revision_id / rule_group_revision_id 之一",
            code="version_item_member_invalid",
        )
    if rule_revision_id is not None:
        _require_tenant_row(db, RuleRevision, tenant_id, rule_revision_id)
    if rule_group_revision_id is not None:
        _require_tenant_row(db, RuleGroupRevision, tenant_id, rule_group_revision_id)
    if ordinal is None:
        current_max = db.execute(
            select(func.max(RuleSetVersionItem.ordinal)).where(
                RuleSetVersionItem.tenant_id == tenant_id,
                RuleSetVersionItem.rule_set_version_id == version_id,
            )
        ).scalar_one_or_none()
        ordinal = int(current_max or 0) + 1
    item = RuleSetVersionItem(
        tenant_id=tenant_id,
        rule_set_id=version.rule_set_id,
        rule_set_version_id=version_id,
        rule_revision_id=rule_revision_id,
        rule_group_revision_id=rule_group_revision_id,
        ordinal=int(ordinal),
        enabled=bool(enabled),
    )
    db.add(item)
    db.flush()
    return item


def _item_digests(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID, items: Sequence[RuleSetVersionItem]
) -> list[VersionItemDigest]:
    digests: list[VersionItemDigest] = []
    revision_hashes: dict[uuid.UUID, str] = {}
    for item in items:
        if item.rule_revision_id is not None:
            revision = _require_tenant_row(db, RuleRevision, tenant_id, item.rule_revision_id)
            revision_hashes[revision.id] = revision.content_hash
            ast = revision.canonical_ast if isinstance(revision.canonical_ast, Mapping) else {}
            metadata = ast.get("metadata") if isinstance(ast, Mapping) else None
            published_from = (
                metadata.get("published_from") if isinstance(metadata, Mapping) else None
            )
            disposition_hash = (
                str(published_from.get("disposition_facts_hash") or "")
                if isinstance(published_from, Mapping)
                else ""
            )
            member_hash = revision.content_hash
            if disposition_hash:
                member_hash = hashlib.sha256(
                    canonical_json(
                        {
                            "content_hash": revision.content_hash,
                            "disposition_facts_hash": disposition_hash,
                        }
                    ).encode("utf-8")
                ).hexdigest()
            digests.append(
                VersionItemDigest(
                    ordinal=item.ordinal,
                    enabled=bool(item.enabled),
                    kind="rule",
                    content_hash=member_hash,
                )
            )
            continue
        group = _require_tenant_row(db, RuleGroupRevision, tenant_id, item.rule_group_revision_id)
        member_ids = db.execute(
            select(RuleGroupRevisionItem.rule_revision_id).where(
                RuleGroupRevisionItem.tenant_id == tenant_id,
                RuleGroupRevisionItem.group_revision_id == group.id,
            )
        ).scalars().all()
        member_hashes: list[str] = []
        for member_id in member_ids:
            if member_id not in revision_hashes:
                member = _require_tenant_row(db, RuleRevision, tenant_id, member_id)
                revision_hashes[member.id] = member.content_hash
            member_hashes.append(revision_hashes[member_id])
        digests.append(
            VersionItemDigest(
                ordinal=item.ordinal,
                enabled=bool(item.enabled),
                kind="group",
                content_hash=hash_group_revision(
                    logic=group.logic, threshold=group.threshold, member_hashes=member_hashes
                ),
            )
        )
    return digests


@_status_transition_entry
def refresh_version_content_hash(
    db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID
) -> str:
    """按当前成员重算并写入 ``content_hash``（**必须在 draft→publishing 之前**定稿）。"""

    version = _load_entity(db, RuleSetVersion, tenant_id, version_id)
    if version.status not in ("draft", "publishing"):
        raise LifecycleValidationError(
            f"版本已 {version.status!r}，content_hash 已冻结（发布前必须先定稿）",
            code="version_content_frozen",
        )
    items = _load_version_items(db, tenant_id=tenant_id, version_id=version_id)
    digests = _item_digests(
        db, tenant_id=tenant_id, rule_set_id=version.rule_set_id, items=items
    )
    version.content_hash = hash_version_content(digests)
    db.flush()
    return version.content_hash


def _publishing_age(age: Any, *, updated_at: datetime | None) -> timedelta:
    """``publishing`` 行的年龄（**与 ``updated_at`` 同口径**）。

    ``updated_at`` 是 PG ``now()`` 写进 ``timestamp without time zone`` 列的值（**本地墙钟**），
    而 ``_utcnow()`` 是 naive-UTC；两者相减会差一个时区（Asia/Shanghai 为 -8h ⇒
    ``stale_minutes=30`` 实际要等约 8h30m 才生效）。因此年龄一律由 **DB 侧**
    ``now() - updated_at`` 计算（timestamptz 语义，同一时钟），Python 只做防御性回退。
    """

    if isinstance(age, timedelta):
        return age
    if isinstance(age, datetime):  # pragma: no cover - 驱动若返回绝对时间
        reference = age if age.tzinfo is not None else age.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - reference
    if updated_at is None:  # pragma: no cover - 列 NOT NULL
        return timedelta(0)
    return _utcnow() - updated_at  # pragma: no cover - 最终回退（保持旧语义）


def _recover_stale_publishing(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    exclude_version_id: uuid.UUID | None = None,
    stale_minutes: int = STALE_PUBLISHING_MINUTES,
) -> list[uuid.UUID]:
    """清理同规则集里卡死的 ``publishing`` 版本（CAS 为 ``failed``）；新鲜的则拒绝并发发布。

    新鲜度用 **DB 侧** ``now() - updated_at`` 判定（与 ``reconcile_stale_publishing_versions``
    同口径）：``updated_at`` 是本地墙钟的 ``timestamp``，与 naive-UTC 的 ``_utcnow()``
    相减会差一个时区（见 :func:`_publishing_age`）。
    """

    rows = list(
        db.execute(
            select(RuleSetVersion, func.now() - RuleSetVersion.updated_at)
            .where(
                RuleSetVersion.tenant_id == tenant_id,
                RuleSetVersion.rule_set_id == rule_set_id,
                RuleSetVersion.status == "publishing",
            )
            .execution_options(populate_existing=True)
        ).all()
    )
    recovered: list[uuid.UUID] = []
    for row, raw_age in rows:
        if exclude_version_id is not None and row.id == exclude_version_id:
            continue
        age = _publishing_age(raw_age, updated_at=row.updated_at)
        if age < timedelta(minutes=stale_minutes):
            raise ConcurrentStateChange(
                "another_publish_in_progress",
                entity="version",
                entity_id=row.id,
                current_status=row.status,
                target_status="published",
                details={"rule_set_id": str(rule_set_id)},
            )
        if not _cas_transition(
            db,
            model=RuleSetVersion,
            tenant_id=tenant_id,
            entity_id=row.id,
            expected_statuses=("publishing",),
            target_status="failed",
            extra_values={"error": "publish_stale_recovered: 发布事务超时未完成，已回收"},
        ):
            continue
        recovered.append(row.id)
        _audit(
            db,
            tenant_id=tenant_id,
            actor_user_id=None,
            action=AUDIT_VERSION_STALE_RECOVERED,
            target_type="rule_set_version",
            target_id=row.id,
            result="recovered",
            metadata={
                "version_id": row.id,
                "version_no": int(row.version_no),
                "status_from": "publishing",
                "status_to": "failed",
                "reason_code": "publish_stale_recovered",
                "rule_set_id": rule_set_id,
                "stale_minutes": int(stale_minutes),
            },
        )
    return recovered


@_status_transition_entry
def publish_version(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
    actor_user_id: uuid.UUID | None = None,
    published_by: str | None = None,
    gate_scope: str | None = None,
    gate_rule_set_id: uuid.UUID | None = None,
    refresh_hash: bool = True,
    stale_minutes: int = STALE_PUBLISHING_MINUTES,
    correlation_id: str | None = None,
    allow_ungated_publish: bool = False,
    ignored_candidate_ids: Iterable[uuid.UUID] = (),
) -> VersionPublishResult:
    """发布一个 ``draft`` 版本（**不 commit**，D7）。

    步骤：规则集行锁串行化 → 锁内重读版本（非 draft 即失败）→ 回收/拒绝并发的
    ``publishing`` → 物化成员 & 定稿 ``content_hash`` → 门禁 → CAS ``draft→publishing``
    → **两次 flush**（旧版本先 ``superseded`` 腾位，新版本再 ``published`` 上位）。

    任何一步抛异常时版本都不会变成 ``published``（异常 → 调用方回滚）。

    **门禁不可关闭**：没有 ``gate_scope="skip"`` 之类的开关。唯一的免门禁通道是显式的
    ``allow_ungated_publish=True``，它①必须在 ``rule_lifecycle_maintenance`` 维护上下文内，
    ②写一条 ``rule_lifecycle.publish.ungated`` 审计（``result="ungated"``）。
    """

    correlation_id = _short_correlation_id(correlation_id)
    if gate_scope is not None and gate_scope not in GATE_SCOPES:
        raise LifecycleValidationError(
            f"未知门禁范围 {gate_scope!r}（允许 {list(GATE_SCOPES)}；门禁不可关闭）",
            code="gate_scope_invalid",
        )
    if allow_ungated_publish and not _in_maintenance(db):
        raise LifecycleValidationError(
            "allow_ungated_publish=True 只能在 rule_lifecycle_maintenance 维护上下文内使用",
            code="ungated_publish_requires_maintenance",
        )

    version = _load_entity(db, RuleSetVersion, tenant_id, version_id)
    rule_set = rule_service.get_rule_set(db, tenant_id, version.rule_set_id, for_update=True)
    if rule_set is None:
        raise LifecycleEntityNotFound("rule_sets", version.rule_set_id)
    version = _load_entity(db, RuleSetVersion, tenant_id, version_id, for_update=True)
    if version.status != "draft":
        raise IllegalStateTransition(
            code="version_not_draft",
            entity="version",
            entity_id=version_id,
            current_status=version.status,
            target_status="published",
            allowed=("draft",),
        )

    recovered = _recover_stale_publishing(
        db,
        tenant_id=tenant_id,
        rule_set_id=version.rule_set_id,
        exclude_version_id=version_id,
        stale_minutes=stale_minutes,
    )

    db.flush()  # 物化成员：确保待写成员已落库，再对齐 ordinal
    items = _load_version_items(db, tenant_id=tenant_id, version_id=version_id)
    if not items:
        raise LifecycleValidationError(
            "空版本不能发布（没有成员）", code="version_has_no_items"
        )
    digests = _item_digests(
        db, tenant_id=tenant_id, rule_set_id=version.rule_set_id, items=items
    )
    computed_hash = hash_version_content(digests)
    if refresh_hash:
        version.content_hash = computed_hash
        db.flush()
    elif version.content_hash != computed_hash:
        raise LifecycleValidationError(
            "content_hash 与成员内容不一致（发布前必须 refresh_version_content_hash）",
            code="content_hash_mismatch",
        )

    gate: PublishGateResult | None = None
    if allow_ungated_publish:
        # 唯一免门禁通道：维护上下文内显式声明，留痕可查（E1.4 回填等场景）
        _audit(
            db,
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            action=AUDIT_PUBLISH_UNGATED,
            target_type="rule_set_version",
            target_id=version_id,
            result="ungated",
            metadata={
                "version_id": version_id,
                "version_no": int(version.version_no),
                "run_id": version.publish_run_id,
                "rule_set_id": version.rule_set_id,
                "gate_scope": "ungated",
                "reason_code": "maintenance_ungated_publish",
            },
        )
    else:
        scope = gate_scope
        if scope is None:
            scope = "run_and_rule_set" if version.publish_run_id is not None else "rule_set_only"
        gate = evaluate_publish_gate(
            db,
            tenant_id=tenant_id,
            run_id=version.publish_run_id,
            rule_set_id=gate_rule_set_id or version.rule_set_id,
            scope=scope,
            ignored_candidate_ids=ignored_candidate_ids,
        )
        if not gate.passed:
            _audit(
                db,
                tenant_id=tenant_id,
                actor_user_id=actor_user_id,
                action=AUDIT_PUBLISH_DENIED,
                target_type="rule_set_version",
                target_id=version_id,
                result="denied",
                metadata={
                    "version_id": version_id,
                    "version_no": int(version.version_no),
                    "run_id": version.publish_run_id,
                    "rule_set_id": version.rule_set_id,
                    "gate_scope": gate.scope,
                    "denied_reasons": list(gate.violations),
                    "blocking_finding_ids": [str(item) for item in gate.blocking_finding_ids],
                    "waiver_missing_resolution_ids": [
                        str(item) for item in gate.waiver_missing_resolution_ids
                    ],
                    "counts_by_type": dict(gate.counts_by_type),
                },
            )
            _emit_gate_denied_metric(db, tenant_id=tenant_id, gate=gate)
            raise PublishGateBlocked(details=gate.as_details())

    _cas_or_raise(
        db,
        kind="version",
        model=RuleSetVersion,
        tenant_id=tenant_id,
        entity_id=version_id,
        expected_statuses=("draft",),
        target_status="publishing",
    )
    _audit(
        db,
        tenant_id=tenant_id,
        actor_user_id=actor_user_id,
        action=AUDIT_VERSION_STARTED,
        target_type="rule_set_version",
        target_id=version_id,
        metadata={
            "version_id": version_id,
            "version_no": int(version.version_no),
            "status_from": "draft",
            "status_to": "publishing",
            "reason_code": "publish_started",
            "rule_set_id": version.rule_set_id,
            "hash_sha256": computed_hash,
        },
    )

    now = _utcnow()
    old_rows = list(
        db.execute(
            select(RuleSetVersion).where(
                RuleSetVersion.tenant_id == tenant_id,
                RuleSetVersion.rule_set_id == version.rule_set_id,
                RuleSetVersion.status == "published",
                RuleSetVersion.id != version_id,
            )
        )
        .scalars()
        .all()
    )
    for old in old_rows:
        old.status = "superseded"
        old.superseded_at = now
        old.superseded_by_version_id = version_id
    if old_rows:
        db.flush()  # ① 先腾位：部分唯一索引不可延迟，必须两步

    version = _load_entity(db, RuleSetVersion, tenant_id, version_id, for_update=True)
    version.status = "published"
    version.published_at = now
    version.published_by = published_by or version.created_by
    db.flush()  # ② 再上位

    for old in old_rows:
        _audit(
            db,
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            action=AUDIT_VERSION_SUPERSEDED,
            target_type="rule_set_version",
            target_id=old.id,
            metadata={
                "version_id": old.id,
                "version_no": int(old.version_no),
                "status_from": "published",
                "status_to": "superseded",
                "reason_code": "superseded_by_new_version",
                "rule_set_id": version.rule_set_id,
                "superseded_version_ids": [str(version_id)],
            },
        )
    _audit(
        db,
        tenant_id=tenant_id,
        actor_user_id=actor_user_id,
        action=AUDIT_VERSION_PUBLISHED,
        target_type="rule_set_version",
        target_id=version_id,
        metadata={
            "version_id": version_id,
            "version_no": int(version.version_no),
            "status_from": "publishing",
            "status_to": "published",
            "reason_code": "publish_completed",
            "rule_set_id": version.rule_set_id,
            "hash_sha256": computed_hash,
            "counts": {"item_total": len(items)},
            "run_id": version.publish_run_id,
            "correlation_id": correlation_id,
        },
    )

    return VersionPublishResult(
        version_id=version_id,
        rule_set_id=version.rule_set_id,
        version_no=int(version.version_no),
        status="published",
        content_hash=computed_hash,
        superseded_version_ids=tuple(old.id for old in old_rows),
        recovered_stale_version_ids=tuple(recovered),
        gate=gate,
    )


@_status_transition_entry
def reconcile_stale_publishing_versions(
    db: Session,
    *,
    tenant_id: uuid.UUID | None = None,
    stale_minutes: int = STALE_PUBLISHING_MINUTES,
    force_all: bool = False,
    commit: bool = False,
) -> int:
    """回收卡死的 ``publishing`` 版本（CAS → ``failed``，原因 ``publish_stale_recovered``）。

    仿 ``ocr_task_service.reconcile_stale_tasks``：按 ``updated_at`` 判新鲜度；
    ``force_all=True`` 用于服务启动（此时不可能有存活发布）。**默认不 commit**（事务归调用方）。
    """

    stmt = select(RuleSetVersion).where(RuleSetVersion.status == "publishing")
    if tenant_id is not None:
        stmt = stmt.where(RuleSetVersion.tenant_id == tenant_id)
    if not force_all:
        stmt = stmt.where(
            RuleSetVersion.updated_at < func.now() - timedelta(minutes=int(stale_minutes))
        )
    rows = list(db.execute(stmt).scalars().all())
    recovered = 0
    for row in rows:
        if not _cas_transition(
            db,
            model=RuleSetVersion,
            tenant_id=row.tenant_id,
            entity_id=row.id,
            expected_statuses=("publishing",),
            target_status="failed",
            extra_values={"error": "publish_stale_recovered: 发布事务超时未完成，已回收"},
        ):
            continue  # 别的 worker 抢先处理
        recovered += 1
        _audit(
            db,
            tenant_id=row.tenant_id,
            actor_user_id=None,
            action=AUDIT_VERSION_STALE_RECOVERED,
            target_type="rule_set_version",
            target_id=row.id,
            result="recovered",
            metadata={
                "version_id": row.id,
                "version_no": int(row.version_no),
                "status_from": "publishing",
                "status_to": "failed",
                "reason_code": "publish_stale_recovered",
                "rule_set_id": row.rule_set_id,
                "stale_minutes": int(stale_minutes),
            },
        )
    if commit and recovered:
        db.commit()
    return recovered


# ============================================================================
# C3-② 统计重算（stats 的唯一写入者；客户端计数只用于对账）
# ============================================================================

#: run 统计键（对齐 E0.1 ``clean_counts`` 词表与 ``record_import_summary``）。
RUN_STATS_KEYS: tuple[str, ...] = (
    "candidate_total",
    "candidate_parsed",
    "candidate_validating",
    "candidate_self_repairing",
    "candidate_accepted",
    "candidate_escalated",
    "candidate_rejected",
    "finding_total",
    "finding_open",
    "finding_blocking_open",
    "finding_blocking_total",
    "finding_auto_repairing",
    "finding_escalated",
    "finding_verified_resolved",
    "finding_human_resolved",
    "finding_waived",
    "finding_rejected",
    "resolution_total",
    "resolution_human",
    "resolution_llm",
    "resolution_system",
    "reopen_total",
    "repair_rounds",
    "candidate_without_source_ref",
    # E2.7（Q11-③）：来源覆盖**数值视图**（补充事实源 = open blocking ``source_uncovered``
    # Finding）。只增不减：老客户端的对账词表仍然合法。取值**只能**来自最新 ``parser``
    # 阶段行 payload（见 :func:`recompute_run_stats`），否则整字典覆盖后恒为 0。
    "source_blocks",
    "source_blocks_covered",
    "client_count_mismatch",
)

#: 版本统计键。
VERSION_STATS_KEYS: tuple[str, ...] = (
    "item_total",
    "item_rule",
    "item_group",
    "item_enabled",
    "item_disabled",
    "group_at_least",
    "legacy_uncompiled_members",
    "client_count_mismatch",
)


@dataclass(frozen=True)
class RunStatsResult:
    """``recompute_run_stats`` 的结果。"""

    counts: dict[str, int]
    mismatches: dict[str, tuple[int, int]]
    persisted: bool


@dataclass(frozen=True)
class VersionStatsResult:
    """``recompute_version_stats`` 的结果。"""

    counts: dict[str, int]
    content_hash_computed: str
    content_hash_stored: str
    matches_stored: bool
    mismatches: dict[str, tuple[int, int]]
    persisted: bool


def _claimed_dict(claimed: RunStatsClaim | Mapping[str, Any] | None) -> dict[str, int]:
    if claimed is None:
        return {}
    if isinstance(claimed, RunStatsClaim):
        raw = dict(claimed.claimed)
    elif isinstance(claimed, Mapping):
        raw = dict(claimed)
    else:
        raise LifecycleValidationError(
            f"claimed 必须是映射或 RunStatsClaim，实际 {type(claimed).__name__}",
            code="claimed_invalid",
        )
    # 只经 E0.1 的清洗器：非整数 / 非法键 / 文本一律丢弃，原始 claimed 绝不落库
    return refactor_metrics.clean_counts(raw)


def _compare_claimed(
    *, counts: Mapping[str, int], claimed: Mapping[str, int]
) -> dict[str, tuple[int, int]]:
    return {
        key: (int(counts.get(key, 0)), int(value))
        for key, value in sorted(claimed.items())
        if int(counts.get(key, 0)) != int(value)
    }


def _audit_stats_mismatch(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    target_type: str,
    target_id: uuid.UUID,
    mismatches: Mapping[str, tuple[int, int]],
    actor_user_id: uuid.UUID | None,
) -> None:
    counts_payload: dict[str, int] = {}
    for key, (computed, claimed) in list(mismatches.items())[:16]:
        counts_payload[f"computed_{key}"[:48]] = int(computed)
        counts_payload[f"claimed_{key}"[:48]] = int(claimed)
    _audit(
        db,
        tenant_id=tenant_id,
        actor_user_id=actor_user_id,
        action=AUDIT_STATS_MISMATCH,
        target_type=target_type,
        target_id=target_id,
        result="mismatch",
        metadata={
            "client_count_mismatch_keys": list(mismatches.keys())[:MAX_AUDIT_ITEMS],
            "counts": counts_payload,
        },
    )


def recompute_run_stats(
    db: Session,
    run_id: uuid.UUID,
    *,
    tenant_id: uuid.UUID,
    persist: bool = True,
    claimed: RunStatsClaim | Mapping[str, Any] | None = None,
    actor_user_id: uuid.UUID | None = None,
) -> RunStatsResult:
    """重算运行统计（``stats`` 的**唯一写入者**；整字典覆盖，不 merge）。"""

    run = _load_entity(db, RuleCompilationRun, tenant_id, run_id)
    if isinstance(claimed, RunStatsClaim) and str(claimed.run_id) != str(run_id):
        raise LifecycleValidationError(
            "RunStatsClaim.run_id 与重算目标不一致（客户端对账声明串了 run）",
            code="claimed_run_mismatch",
            details={"claimed_run_id": str(claimed.run_id), "run_id": str(run_id)},
        )
    counts = {key: 0 for key in RUN_STATS_KEYS}

    for status, count in db.execute(
        select(CandidateRuleRevision.status, func.count())
        .where(
            CandidateRuleRevision.tenant_id == tenant_id,
            CandidateRuleRevision.run_id == run_id,
        )
        .group_by(CandidateRuleRevision.status)
    ).all():
        key = f"candidate_{status}"
        if key in counts:
            counts[key] += int(count)
    counts["candidate_total"] = sum(
        counts[f"candidate_{status}"] for status in CANDIDATE_STATUSES
    )
    counts["repair_rounds"] = int(
        db.execute(
            select(func.count()).where(
                CandidateRuleRevision.tenant_id == tenant_id,
                CandidateRuleRevision.run_id == run_id,
                CandidateRuleRevision.origin == "self_repair",
            )
        ).scalar_one()
    )
    counts["candidate_without_source_ref"] = int(
        db.execute(
            select(func.count()).where(
                CandidateRuleRevision.tenant_id == tenant_id,
                CandidateRuleRevision.run_id == run_id,
                func.jsonb_array_length(CandidateRuleRevision.source_refs) == 0,
            )
        ).scalar_one()
    )

    for status, blocking, count in db.execute(
        select(RuleFinding.status, RuleFinding.blocking, func.count())
        .where(RuleFinding.tenant_id == tenant_id, RuleFinding.run_id == run_id)
        .group_by(RuleFinding.status, RuleFinding.blocking)
    ).all():
        counts["finding_total"] += int(count)
        key = f"finding_{status}"
        if key in counts:
            counts[key] += int(count)
        if blocking:
            counts["finding_blocking_total"] += int(count)
            if status == "open":
                counts["finding_blocking_open"] += int(count)

    counts["reopen_total"] = int(
        db.execute(
            select(func.coalesce(func.sum(RuleFinding.reopen_count), 0)).where(
                RuleFinding.tenant_id == tenant_id, RuleFinding.run_id == run_id
            )
        ).scalar_one()
    )

    for resolver_type, count in db.execute(
        select(FindingResolution.resolver_type, func.count())
        .join(RuleFinding, FindingResolution.finding_id == RuleFinding.id)
        .where(
            FindingResolution.tenant_id == tenant_id,
            RuleFinding.run_id == run_id,
            FindingResolution.action != "undo",
        )
        .group_by(FindingResolution.resolver_type)
    ).all():
        counts["resolution_total"] += int(count)
        key = f"resolution_{resolver_type}"
        if key in counts:
            counts[key] += int(count)

    # E2.7（Q11-③）：来源覆盖计量。E2.2 把 ``source_blocks`` / ``source_blocks_covered``
    # 写进 **parser 阶段行 payload**（``rule_compiler._coverage_payload``），它们**不是**
    # 从本 run 的候选 / Finding 行推得出来的——不显式读回，整字典覆盖后这两个键恒为 0。
    #
    # 取值口径：
    # - 只认 **最新一条** ``parser`` 批级行（``candidate_id IS NULL``）：口径与
    #   ``evaluate_publish_gate`` 的 ``semantic_dedup`` 独立查询一致（新 run 自然 supersede 旧行）；
    # - 缺行 / 缺键 / 非整数（bool 也算非法）一律**保持 0**（"没观察到" 绝不冒充 "覆盖 0"）；
    # - 只读，不写阶段行（阶段表不可变）。
    coverage_row = db.execute(
        select(RuleCompilationStage.payload)
        .where(
            RuleCompilationStage.tenant_id == tenant_id,
            RuleCompilationStage.run_id == run_id,
            RuleCompilationStage.stage == PARSER_STAGE,
            RuleCompilationStage.candidate_id.is_(None),
        )
        .order_by(
            RuleCompilationStage.attempt.desc(), RuleCompilationStage.created_at.desc()
        )
        .limit(1)
    ).first()
    if coverage_row is not None:
        payload = coverage_row[0]
        if isinstance(payload, Mapping):
            for key in ("source_blocks", "source_blocks_covered"):
                value = payload.get(key)
                if isinstance(value, bool) or not isinstance(value, int):
                    continue
                counts[key] = max(0, int(value))

    mismatches = _compare_claimed(counts=counts, claimed=_claimed_dict(claimed))
    if mismatches:
        counts["client_count_mismatch"] = len(mismatches)

    persisted = False
    if persist:
        run.stats = dict(counts)  # 整字典覆盖（不 merge，客户端计数绝不落库）
        db.flush()
        persisted = True
        if mismatches:
            _audit_stats_mismatch(
                db,
                tenant_id=tenant_id,
                target_type="rule_compilation_run",
                target_id=run_id,
                mismatches=mismatches,
                actor_user_id=actor_user_id,
            )
    return RunStatsResult(counts=dict(counts), mismatches=dict(mismatches), persisted=persisted)


def recompute_version_stats(
    db: Session,
    version_id: uuid.UUID,
    *,
    tenant_id: uuid.UUID,
    persist: bool = True,
    claimed: Mapping[str, Any] | None = None,
    actor_user_id: uuid.UUID | None = None,
) -> VersionStatsResult:
    """重算版本统计与内容哈希。

    ``published`` / ``superseded`` 版本**拒绝持久化**（``stats`` / ``content_hash`` 在
    ``VERSION_FROZEN_COLUMNS`` 里，守卫与触发器都会拒）——只返回 ``persisted=False``
    的比对结果，因此发布前必须先把 ``content_hash`` 定稿。
    """

    version = _load_entity(db, RuleSetVersion, tenant_id, version_id)
    items = _load_version_items(db, tenant_id=tenant_id, version_id=version_id)
    counts = {key: 0 for key in VERSION_STATS_KEYS}
    group_ids: list[uuid.UUID] = []
    rule_ids: list[uuid.UUID] = []
    for item in items:
        counts["item_total"] += 1
        if item.rule_revision_id is not None:
            counts["item_rule"] += 1
            rule_ids.append(item.rule_revision_id)
        else:
            counts["item_group"] += 1
            group_ids.append(item.rule_group_revision_id)
        if item.enabled:
            counts["item_enabled"] += 1
        else:
            counts["item_disabled"] += 1
    if group_ids:
        counts["group_at_least"] = int(
            db.execute(
                select(func.count()).where(
                    RuleGroupRevision.tenant_id == tenant_id,
                    RuleGroupRevision.id.in_(group_ids),
                    RuleGroupRevision.logic == "at_least",
                )
            ).scalar_one()
        )
        member_rule_ids = db.execute(
            select(RuleGroupRevisionItem.rule_revision_id).where(
                RuleGroupRevisionItem.tenant_id == tenant_id,
                RuleGroupRevisionItem.group_revision_id.in_(group_ids),
            )
        ).scalars().all()
        rule_ids.extend(member_rule_ids)
    if rule_ids:
        counts["legacy_uncompiled_members"] = int(
            db.execute(
                select(func.count()).where(
                    RuleRevision.tenant_id == tenant_id,
                    RuleRevision.id.in_(list(dict.fromkeys(rule_ids))),
                    RuleRevision.legacy_uncompiled.is_(True),
                )
            ).scalar_one()
        )

    digests = _item_digests(
        db, tenant_id=tenant_id, rule_set_id=version.rule_set_id, items=items
    )
    computed = hash_version_content(digests)
    mismatches = _compare_claimed(counts=counts, claimed=_claimed_dict(claimed))
    if mismatches:
        counts["client_count_mismatch"] = len(mismatches)

    persisted = False
    if persist:
        if version.status in ("published", "superseded", "failed"):
            persisted = False
        else:
            version.stats = dict(counts)
            db.flush()
            persisted = True
            if mismatches:
                _audit_stats_mismatch(
                    db,
                    tenant_id=tenant_id,
                    target_type="rule_set_version",
                    target_id=version_id,
                    mismatches=mismatches,
                    actor_user_id=actor_user_id,
                )
    return VersionStatsResult(
        counts=dict(counts),
        content_hash_computed=computed,
        content_hash_stored=version.content_hash,
        matches_stored=computed == version.content_hash,
        mismatches=dict(mismatches),
        persisted=persisted,
    )


__all__ = [
    # 转换表 / 词表派生
    "RUN_TRANSITIONS",
    "CANDIDATE_TRANSITIONS",
    "FINDING_TRANSITIONS",
    "VERSION_TRANSITIONS",
    "RUN_TERMINAL_STATUSES",
    "CANDIDATE_TERMINAL_STATUSES",
    "VERSION_TERMINAL_STATUSES",
    "FINDING_CLOSED_STATUSES",
    "FINDING_DECISION_SOURCES",
    "FINDING_REOPEN_REASONS",
    "INTERNAL_TRANSITIONS",
    "RESOLUTION_ACTION_TARGETS",
    "REJECT_REASON_CODES",
    # E6.4 / Q7–Q8：blocking 策略与 waiver 第 5 要素（闭集 + 原因码）
    "BLOCKING_POLICY_ALLOW",
    "BLOCKING_POLICY_VERIFIED_ONLY",
    "BLOCKING_POLICIES",
    "BLOCKING_POLICY_EXEMPT_ACTIONS",
    "BLOCKING_FINDING_POLICY_CODE",
    "WAIVER_REQUIRES_EXPIRY_CODE",
    "GATE_SCOPES",
    "ENTITY_VOCABULARIES",
    "TERMINAL_STATUSES",
    "AUDIT_METADATA_KEYS",
    "RUN_STATS_KEYS",
    "VERSION_STATS_KEYS",
    # 错误
    "LifecycleError",
    "IllegalStateTransition",
    "ConcurrentStateChange",
    "LifecycleEntityNotFound",
    "PublishGateBlocked",
    "LifecycleValidationError",
    "WaiverIncomplete",
    "FingerprintMismatch",
    # 转换
    "transition_run",
    "transition_candidate",
    "transition_finding",
    "transition_version",
    "mark_version_failed",
    "mark_ready_to_publish",
    # 门禁
    "FindingGateHit",
    "PublishGateResult",
    "open_blocking_findings",
    "evaluate_publish_gate",
    # finding 写路径
    "FindingUpsertResult",
    "ResolutionResult",
    "WaiverCoverage",
    "waiver_covers_finding",
    "effective_waiver",
    "effective_waivers",
    "upsert_finding",
    "resolve_finding",
    "waive_finding",
    "revoke_waiver",
    "undo_resolution",
    "mark_resolution_validated",
    # 发布
    "VersionPublishResult",
    "create_draft_version",
    "add_version_item",
    "refresh_version_content_hash",
    "publish_version",
    "reconcile_stale_publishing_versions",
    # 统计
    "RunStatsResult",
    "VersionStatsResult",
    "recompute_run_stats",
    "recompute_version_stats",
]
