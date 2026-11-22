# -*- coding: utf-8 -*-
"""Task E1.4：存量规则 → ``legacy_v0`` RuleSetVersion 回填（投影 / 条件发布 / 回滚 / 漂移）。

**目标不是把旧数据伪装成高质量 V2**，而是为存量规则集建立一份可追溯的兼容基线：

- 每个规则集把当前 ``confirmed + enabled`` 的规则投影成一份 ``legacy_v0`` 版本；
- 尽量保真复制 ``structure / scope / intents / provenance / scenario / tolerance``；
- 无法构成 Canonical AST 的规则标 ``legacy_uncompiled=True``，**不伪造**主对象与字段；
- 来源 ``legacy_backfill``，**绝不修改原 Rule 行**；**重复运行不新增版本**。

设计边界（与 E1.1/E1.2/E1.3 的分工）：

- **投影复用** E1.3 的 :func:`rule_shadow_adapter.project_legacy_rule`（C1 起支持
  ``run_id=None`` / ``atomic_id`` / ``provenance_origin`` 三个向后兼容参数）；E1.4 只在
  **UNHASHED** 键（``metadata.*`` / ``provenance.*``）上做后处理，并断言
  ``hash_canonical_ast(ast) == projection.fingerprint``。
- **语义差异（必须知道）**：E1.3 的投影来源是 LLM 原始 item，E1.4 的来源是**已入库的
  归一化 Rule 行**；同一条规则在两处的 AST **允许不同**。E1.4 代表"落库事实"，不做对齐。
- **状态只能经 E1.2 服务层**（``create_draft_version`` / ``add_version_item`` /
  ``refresh_version_content_hash`` / ``recompute_version_stats`` / ``publish_version``）；
  ``publish_version`` **不 commit**，事务归调用方。
- **版本只能以 ``draft`` INSERT**（DB 触发器强制）；``stats`` 必须在发布**之前**写
  （``recompute_version_stats`` 对 ``published`` / ``superseded`` / ``failed`` 拒绝持久化）。
- **E1.4 永不 supersede 任何版本**（Q1）：仅当规则集当前**没有** ``published`` 版本时才发布，
  且发布时 ``publish_run_id=None``（门禁范围 ``rule_set_only``）。
- **回滚**只删 ``legacy_backfill`` 版本，且必须走 :func:`delete_backfill_version`
  （内部自带 ``rule_lifecycle_maintenance`` 维护上下文）。

本模块不进入 ``init_db()`` / 启动路径；批量入口见
:mod:`app.migrations.backfill_rule_versions_v0`。
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, inspect as sa_inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models.refactor_metric_event import RefactorMetricEvent
from ..models.rule import Rule
from ..models.rule_lifecycle import (
    REVISION_ORIGINS,
    RULE_IDENTITY_ORIGINS,
    VERSION_SOURCES,
    RuleGroupRevisionItem,
    RuleIdentity,
    RuleRevision,
    RuleSetVersion,
    RuleSetVersionItem,
    RuleSourceArtifact,
)
from ..models.rule_lifecycle_guards import (
    is_chain_of_thought_key,
    rule_lifecycle_maintenance,
)
from . import refactor_metrics, rule_service, settings_service
from .rule_lifecycle_hash import (
    AST_SCHEMA_VERSION,
    VersionItemDigest,
    canonical_json,
    hash_canonical_ast,
    hash_version_content,
)
from .rule_lifecycle_service import (
    ConcurrentStateChange,
    LifecycleEntityNotFound,
    LifecycleValidationError,
    PublishGateBlocked,
    _audit as _lifecycle_audit,
    add_version_item,
    create_draft_version,
    publish_version,
    recompute_version_stats,
    refresh_version_content_hash,
)
from .rule_projection import is_projected_row
from .rule_shadow_adapter import (
    LegacyRuleProjection,
    legacy_rule_view,
    project_legacy_rule,
)

logger = logging.getLogger(__name__)


# ============================================================================
# 常量（词表：不新增枚举，来源一律取自 E1.1/E1.2 既有列约束）
# ============================================================================

BACKFILL_TASK_ID = "E1.4"
BACKFILL_ACTOR = "system:legacy_backfill"
BACKFILL_EXTRACTOR_VERSION = "legacy-backfill-v1"
SNAPSHOT_DIGEST_VERSION = 1

#: 版本 ``source`` / 身份与修订 ``origin``（必须在既有词表内）。
BACKFILL_SOURCE = "legacy_backfill"
BACKFILL_IDENTITY_ORIGIN = "legacy_backfill"
BACKFILL_REVISION_ORIGIN = "legacy_backfill"
#: 材料 ``source_type``（既有的 ``SOURCE_TYPES`` 之一）。
BACKFILL_ARTIFACT_SOURCE_TYPE = "legacy_backfill"
#: 人工可读的版本标签与出处标记。
BACKFILL_VERSION_LABEL = "legacy_v0"
BACKFILL_PROVENANCE_ORIGIN = "legacy_backfill"

#: 快照 artifact 的确定性命名空间（``uuid5(NAMESPACE, f"{tenant}:{rule_set}:{digest}")``）。
LEGACY_BACKFILL_NAMESPACE = uuid.UUID("6f1c1c26-7d1b-5b1a-9e0e-2a37b0d1b7e4")

#: 保真载荷的字节上限（超出改存 ``{"truncated": True, "sha256", "bytes", "top_level_keys"}``）。
LEGACY_STRUCTURE_MAX_BYTES = 65536
LEGACY_PROVENANCE_MAX_BYTES = 8192

#: 单元产出状态（``state``）。
BACKFILL_STATES: tuple[str, ...] = (
    "no_rules",
    "created_published",
    "created_draft",
    "published_existing_draft",
    "duplicate_published",
    "duplicate_draft",
    "duplicate_inactive",
    "content_changed",
    "plan_stale",
    "failed",
)

#: "跳过写入"的原因码（全部 ``^[a-z][a-z0-9_]{0,47}$``）。
BACKFILL_REASON_NO_RULES = "no_rules"
BACKFILL_REASON_DUPLICATE = "duplicate_same_content"
BACKFILL_REASON_PUBLISHED_EXISTS = "published_version_exists"
BACKFILL_REASON_CONTENT_CHANGED = "content_changed"
BACKFILL_REASON_PUBLISH_IN_PROGRESS = "another_publish_in_progress"
BACKFILL_REASON_GATE_DENIED = "gate_denied"
BACKFILL_REASON_PROJECTION_FAILED = "projection_failed"
BACKFILL_REASON_PLAN_STALE = "plan_stale"
BACKFILL_REASON_ROLLBACK = "rollback_unreferenced_backfill"
#: 硬失败（非投影失败）时的原因码；不在 ``SKIP_REASONS`` 里——它不是"跳过"。
BACKFILL_REASON_UNEXPECTED = "unexpected_error"
BACKFILL_REASON_OK = "ok"

SKIP_REASONS: tuple[str, ...] = (
    BACKFILL_REASON_NO_RULES,
    BACKFILL_REASON_DUPLICATE,
    BACKFILL_REASON_PUBLISHED_EXISTS,
    BACKFILL_REASON_CONTENT_CHANGED,
    BACKFILL_REASON_PUBLISH_IN_PROGRESS,
    BACKFILL_REASON_GATE_DENIED,
    BACKFILL_REASON_PROJECTION_FAILED,
    BACKFILL_REASON_PLAN_STALE,
)

#: 本次调用**新建了版本行**的状态。
CREATED_STATES: tuple[str, ...] = ("created_published", "created_draft")
#: 本次调用**发布了版本**的状态。
PUBLISHED_STATES: tuple[str, ...] = ("created_published", "published_existing_draft")
#: 零生命周期写入的状态。
SKIPPED_STATES: tuple[str, ...] = (
    "no_rules",
    "duplicate_published",
    "duplicate_draft",
    "duplicate_inactive",
    "content_changed",
    "plan_stale",
)

#: 指标计数键（``^[a-z][a-z0-9_]{0,47}$``，E0.1 ``clean_counts`` 白名单形态）。
BACKFILL_COUNT_KEYS: tuple[str, ...] = (
    "backfill_rule_set_total",
    "backfill_version_created",
    "backfill_version_published",
    "backfill_revision_total",
    "backfill_revision_reused",
    "backfill_uncompiled_total",
    "backfill_skipped_total",
    "backfill_failed_total",
    "backfill_projection_failed",
)

#: ``state`` → 指标原因码（**全部取自 E0.1 ``REASON_CODES``**）。
_METRIC_REASON_BY_STATE: dict[str, str] = {
    "no_rules": "no_rules",
    "failed": "import_error",
    "duplicate_published": "skipped",
    "duplicate_draft": "skipped",
    "duplicate_inactive": "skipped",
    "content_changed": "skipped",
    "plan_stale": "skipped",
    "created_published": "ok",
    "published_existing_draft": "ok",
    "created_draft": "skipped",
}

#: 回滚引用检查的能力探测清单：``(表名, 列名)``。
#: E3.3 起 ``review_tasks`` 的版本固定两列真实存在 ⇒ 这两个探测**转真**
#: （被审查任务引用的版本不允许删除，与复合外键 ``NO ACTION DEFERRED`` 同语义）。
#: 第三项在 E3.3 修正表名（E3.2 建的台账表是 ``rule_graph_projections``，不是
#: ``graph_projections``）：改前该探测恒 False ⇒ 已投影的 ``legacy_backfill`` 版本
#: 会被判"未被引用"，删除时撞 FK 变成 500，而不是干净的 409 ``referenced_by_review_task``。
#: E3.4 追加第四项：``graph_projection_comparisons.rule_set_version_id``（复合外键
#: ``NO ACTION DEFERRED`` 引用 ``rule_set_versions``）——双图对比结论按版本落库后，
#: 已被对比的版本同样"被引用"，删除时必须报 409 而不是撞 FK 变 500。
#: E4.1（R6，E3.4 遗留缺陷）：``extraction_plans.rule_set_version_id``（复合外键
#: ``NO ACTION DEFERRED`` 引用 ``rule_set_versions``）——抽取计划是"某个版本 × 某个
#: planner 版本"的可复现事实，被计划引用的版本同样不允许删除。
REFERENCE_PROBES: tuple[tuple[str, str], ...] = (
    ("review_tasks", "rule_set_version_id"),
    ("review_tasks", "graph_projection_id"),
    ("rule_graph_projections", "rule_set_version_id"),
    ("graph_projection_comparisons", "rule_set_version_id"),
    ("extraction_plans", "rule_set_version_id"),
)

#: E1.4 新增的 3 个审计动作（沿用 ``rule_lifecycle.<entity>.<verb>`` 命名，不新增枚举值域）。
AUDIT_BACKFILL_VERSION_CREATED = "rule_lifecycle.backfill.version_created"
AUDIT_BACKFILL_SKIPPED = "rule_lifecycle.backfill.skipped"
AUDIT_BACKFILL_VERSION_DELETED = "rule_lifecycle.backfill.version_deleted"


def assert_backfill_vocabulary() -> None:
    """常量必须落在 E1.1 既有列词表内（**不新增枚举**）；import 即自检。"""

    checks = (
        ("BACKFILL_SOURCE", BACKFILL_SOURCE, VERSION_SOURCES),
        ("BACKFILL_IDENTITY_ORIGIN", BACKFILL_IDENTITY_ORIGIN, RULE_IDENTITY_ORIGINS),
        ("BACKFILL_REVISION_ORIGIN", BACKFILL_REVISION_ORIGIN, REVISION_ORIGINS),
    )
    for name, value, vocabulary in checks:
        if value not in vocabulary:
            raise RuntimeError(
                f"{name}={value!r} 不在 E1.1 既有词表 {list(vocabulary)} 内（不得新增枚举）"
            )
    for action in (
        AUDIT_BACKFILL_VERSION_CREATED,
        AUDIT_BACKFILL_SKIPPED,
        AUDIT_BACKFILL_VERSION_DELETED,
    ):
        if not action.startswith("rule_lifecycle."):
            raise RuntimeError(f"审计动作命名非法: {action!r}")


assert_backfill_vocabulary()


# ============================================================================
# 结果对象
# ============================================================================


@dataclass(frozen=True)
class RuleProjectionFailure:
    """单条规则投影失败（只跳过该规则，不中断整批）。"""

    rule_id: uuid.UUID
    rule_no: int
    error_type: str
    error_message: str


@dataclass(frozen=True)
class RuleSetSnapshot:
    """一个规则集当前存量规则的**内容快照**（身份 + 内容哈希，不含时间戳）。"""

    rule_set_id: uuid.UUID
    rule_count: int
    digest: str
    entries: tuple[dict[str, Any], ...]
    excluded_disabled: int


@dataclass(frozen=True)
class BackfillAst:
    """一条待回填规则的**自包含**事实（跨会话 / 跨事务可安全复用）。"""

    rule_id: uuid.UUID
    rule_no: int
    rule_code: str
    canonical_ast: dict[str, Any]
    content_hash: str
    legacy_uncompiled: bool
    dropped_chain_of_thought_keys: int = 0


@dataclass(frozen=True)
class BackfillUnitPlan:
    """一个规则集的**只读**回填计划（``state`` 是 ``mode="ensure"`` 的预测）。"""

    tenant_id: uuid.UUID
    rule_set_id: uuid.UUID
    state: str
    reason_code: str | None
    artifact_id: uuid.UUID | None
    asts: tuple[BackfillAst, ...]
    expected_content_hash: str | None
    existing_version_id: uuid.UUID | None
    existing_status: str | None
    published_version_id: uuid.UUID | None
    excluded_disabled: int
    projection_failures: tuple[RuleProjectionFailure, ...]
    rule_total: int = 0
    snapshot: RuleSetSnapshot | None = None
    dropped_chain_of_thought_keys: int = 0


@dataclass(frozen=True)
class BackfillUnitResult:
    """一个规则集的回填结果（``state`` 以 **apply 时锁内重算**为准）。"""

    tenant_id: uuid.UUID
    rule_set_id: uuid.UUID
    state: str
    reason_code: str | None
    version_id: uuid.UUID | None
    version_no: int | None
    version_status: str | None
    content_hash: str | None
    rule_count: int
    revision_created: int
    revision_reused: int
    uncompiled_total: int
    excluded_disabled: int
    published_version_id: uuid.UUID | None
    projection_failures: tuple[RuleProjectionFailure, ...]
    artifact_id: uuid.UUID | None = None
    rule_total: int = 0
    dropped_chain_of_thought_keys: int = 0

    def counts(self) -> dict[str, int]:
        """本单元的 E0.1 计数键（批量结果按单元求和）。"""

        return {
            "backfill_rule_set_total": 1,
            "backfill_version_created": 1 if self.state in CREATED_STATES else 0,
            "backfill_version_published": (
                1 if self.state in PUBLISHED_STATES else 0
            ),
            "backfill_revision_total": int(self.revision_created),
            "backfill_revision_reused": int(self.revision_reused),
            "backfill_uncompiled_total": int(self.uncompiled_total),
            "backfill_skipped_total": 1 if self.state in SKIPPED_STATES else 0,
            "backfill_failed_total": 1 if self.state == "failed" else 0,
            "backfill_projection_failed": len(self.projection_failures),
        }

    def as_dict(self) -> dict[str, Any]:
        """CLI / dry-run 用的纯 dict（UUID → str）。"""

        payload = {
            "tenant_id": str(self.tenant_id),
            "rule_set_id": str(self.rule_set_id),
            "state": self.state,
            "reason_code": self.reason_code,
            "version_id": str(self.version_id) if self.version_id else None,
            "version_no": self.version_no,
            "version_status": self.version_status,
            "content_hash": self.content_hash,
            "rule_count": self.rule_count,
            "rule_total": self.rule_total,
            "revision_created": self.revision_created,
            "revision_reused": self.revision_reused,
            "uncompiled_total": self.uncompiled_total,
            "excluded_disabled": self.excluded_disabled,
            "artifact_id": str(self.artifact_id) if self.artifact_id else None,
            "published_version_id": (
                str(self.published_version_id) if self.published_version_id else None
            ),
            "dropped_chain_of_thought_keys": self.dropped_chain_of_thought_keys,
            "counts": self.counts(),
        }
        if self.projection_failures:
            payload["projection_failures"] = [
                {
                    "rule_id": str(item.rule_id),
                    "rule_no": item.rule_no,
                    "error_type": item.error_type,
                    "error_message": item.error_message,
                }
                for item in self.projection_failures
            ]
        return payload


@dataclass(frozen=True)
class BackfillBatchResult:
    """一批（默认一个租户的若干规则集）回填结果。"""

    batch_id: uuid.UUID
    correlation_id: str
    tenant_total: int
    rule_set_total: int
    units: tuple[BackfillUnitResult, ...]
    counts: dict[str, int] = field(default_factory=dict)
    dry_run: bool = False

    @property
    def failed_units(self) -> tuple[BackfillUnitResult, ...]:
        return tuple(unit for unit in self.units if unit.state == "failed")

    def as_dict(self) -> dict[str, Any]:
        return {
            "batch_id": str(self.batch_id),
            "correlation_id": self.correlation_id,
            "tenant_total": self.tenant_total,
            "rule_set_total": self.rule_set_total,
            "dry_run": self.dry_run,
            "counts": dict(self.counts),
            "units": [unit.as_dict() for unit in self.units],
        }


@dataclass(frozen=True)
class VersionReferenceReport:
    """某个版本被谁引用的**只读**报告（``probes`` 如实记录能力探测结果）。"""

    version_id: uuid.UUID
    status: str
    source: str
    published: bool
    review_task_ids: tuple[uuid.UUID, ...]
    parent_of_version_ids: tuple[uuid.UUID, ...]
    superseded_by_version_ids: tuple[uuid.UUID, ...]
    graph_projection_ids: tuple[uuid.UUID, ...]
    #: E3.4 遗留缺陷修复：两张**同样以 NO ACTION DEFERRED 引用版本**的表此前只探测
    #: 不查询 ⇒ 被它们引用的版本会被判"未引用"，删除时撞 FK 变 500 而不是干净的 409。
    graph_projection_comparison_ids: tuple[uuid.UUID, ...]
    #: E4.1：``extraction_plans.rule_set_version_id``（计划是"版本 × planner"的可复现事实）
    extraction_plan_ids: tuple[uuid.UUID, ...]
    probes: dict[str, bool]
    referenced: bool


@dataclass(frozen=True)
class BackfillDeletionReport:
    """一次回滚删除的结果。"""

    version_id: uuid.UUID
    deleted_version: int
    deleted_items: int
    deleted_revisions: int
    deleted_identities: int
    references: VersionReferenceReport | None = None


@dataclass(frozen=True)
class LegacyDriftReport:
    """已发布 ``legacy_v0`` 与当前存量规则的漂移（只读，R1）。"""

    rule_set_id: uuid.UUID
    published_version_id: uuid.UUID | None
    published_content_hash: str | None
    expected_content_hash: str | None
    drifted: bool
    missing_rule_nos: tuple[int, ...]
    extra_rule_nos: tuple[int, ...]


# ============================================================================
# ① 保真载荷：递归 sanitizer（丢思维链键）+ 字节上限截断
# ============================================================================


def _json_safe(value: Any) -> Any:
    """把单个标量折成 JSON 安全形态（JSONB 来源基本原样，防御非原生类型）。"""

    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    return str(value)


def strip_chain_of_thought_keys(value: Any) -> tuple[Any, int]:
    """递归丢弃思维链键（返回 ``(载荷, 丢弃键数)``）。

    复制旧载荷前**必须**过这里：E1.1 的 ``jsonb_policy_watcher`` 会在 INSERT 时
    对 11 张生命周期表的 JSONB 列递归拒绝 ``is_chain_of_thought_key`` 命中的键。
    """

    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        dropped = 0
        for key, item in value.items():
            if isinstance(key, str) and is_chain_of_thought_key(key):
                dropped += 1
                continue
            child, child_dropped = strip_chain_of_thought_keys(item)
            cleaned[str(key)] = child
            dropped += child_dropped
        return cleaned, dropped
    if isinstance(value, (list, tuple)):
        out: list[Any] = []
        dropped = 0
        for item in value:
            child, child_dropped = strip_chain_of_thought_keys(item)
            out.append(child)
            dropped += child_dropped
        return out, dropped
    return _json_safe(value), 0


def _json_digest_and_size(payload: Any) -> tuple[str, int]:
    text_repr = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    raw = text_repr.encode("utf-8")
    return hashlib.sha256(raw).hexdigest(), len(raw)


def sanitize_legacy_blob(value: Any, *, max_bytes: int) -> tuple[Any, int]:
    """旧载荷 → ``(可落库载荷, 丢弃的思维链键数)``；超限改存摘要占位。

    - ``None`` 原样返回（不把"没有"伪装成 ``{}``）；
    - 超限时返回 ``{"truncated": True, "sha256", "bytes", "top_level_keys"}``，
      **只丢正文外的事实**，不伪造内容。
    """

    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes <= 0:
        raise LifecycleValidationError(
            f"max_bytes 必须是正整数，实际 {max_bytes!r}", code="max_bytes_invalid"
        )
    if value is None:
        return None, 0

    cleaned, dropped = strip_chain_of_thought_keys(value)
    if cleaned is None or cleaned == {} or cleaned == []:
        return cleaned, dropped
    digest, size = _json_digest_and_size(cleaned)
    if size <= max_bytes:
        return cleaned, dropped
    top_level_keys = sorted(str(key) for key in cleaned) if isinstance(cleaned, Mapping) else []
    return (
        {
            "truncated": True,
            "sha256": digest,
            "bytes": size,
            "top_level_keys": top_level_keys,
        },
        dropped,
    )


def compute_snapshot_digest(entries: Iterable[Mapping[str, Any]]) -> str:
    """规则集内容快照摘要（身份 + 流水号 + 内容哈希；**不含**时间戳等易变列）。"""

    normalized: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise LifecycleValidationError(
                f"快照条目必须是映射，实际 {type(entry).__name__}", code="snapshot_entry_invalid"
            )
        normalized.append(
            {
                "rule_id": str(entry.get("rule_id")),
                "rule_no": int(entry["rule_no"]),
                "content_hash": str(entry["content_hash"]),
            }
        )
    normalized.sort(key=lambda item: (item["rule_no"], item["rule_id"]))
    payload = {"schema_version": SNAPSHOT_DIGEST_VERSION, "entries": normalized}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def expected_version_content_hash(rule_asts: Iterable[Mapping[str, Any]]) -> str:
    """按成员内容哈希算出的**期望版本内容哈希**（与 ``refresh_version_content_hash`` 同源）。"""

    digests = [
        VersionItemDigest(
            ordinal=index,
            enabled=True,
            kind="rule",
            content_hash=hash_canonical_ast(ast),
        )
        for index, ast in enumerate(rule_asts, start=1)
    ]
    return hash_version_content(digests)


# ============================================================================
# ② Rule 行 → V2 投影（复用 E1.3，只碰 UNHASHED 键）
# ============================================================================


def _is_backfill_eligible(rule: Rule) -> bool:
    """这条 live ``Rule`` 行算不算"存量规则"（E1.4 回填的输入）。

    除原有的 ``status == "confirmed"`` + ``enabled`` 外，**排除 V2 兼容投影写出来的行**
    （E2.7 / C3）：那种行的事实源是 ``rule_set_versions``，不是旧链路。把它当存量回填会

    - 为同一条规则再建一个 ``legacy.rule.<id>`` 身份，与发布侧的 ``v2.<atomic_id>`` 身份
      争 ``uq_rule_identities_rule_no``（E1.4 登记的冲突面）；
    - 把投影行（``check_category=None``、"不搬运 Finding" 的空 ``defects``）反向写成
      legacy 修订，等于让 live 表的兼容层倒灌不可变事实——正是"投影不可反向"要挡住的事。

    判定只看 ``provenance``（复用既有列，``Rule`` 表零列变更）。
    """

    if rule.status != "confirmed" or not bool(rule.enabled):
        return False
    return not is_projected_row(rule)


def _chunk_index_of(rule: Rule) -> int | None:
    raw = rule.provenance
    if not isinstance(raw, Mapping):
        return None
    value = raw.get("chunk_index")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _legacy_payload_field(
    metadata: dict[str, Any],
    shape_dropped: list[str],
    *,
    name: str,
    value: Any,
    canonical: type | tuple[type, ...] | None,
    max_bytes: int,
) -> Any:
    """保真一个旧载荷字段（入参须**已过** :func:`strip_chain_of_thought_keys`）。

    **非规范 shape** 时把原值兜底存进 ``metadata.legacy_<name>``：旧数据里
    ``tolerance`` / ``intents`` / ``provenance`` / ``scope`` / ``structure`` 的 JSONB shape
    并非都符合今天的数据契约（例如 ``tolerance`` 落成 list、``intents`` 落成 dict）。
    这些值**不进 HASHED AST**（不能伪造语义），但也不能悄悄丢：原值（超限则摘要占位）
    存 ``metadata.legacy_<name>``，字段名登记进
    ``metadata.legacy_backfill.dropped_non_canonical_shape_keys``。
    """

    payload, _dropped = sanitize_legacy_blob(value, max_bytes=max_bytes)
    if value is not None and canonical is not None and not isinstance(value, canonical):
        metadata[f"legacy_{name}"] = payload
        shape_dropped.append(name)
    return payload


def project_rule_row(
    rule: Rule, *, artifact_id: uuid.UUID | str, chunk_index: int | None = None
) -> LegacyRuleProjection:
    """把一条**已入库的** Rule 行投影成 V2 AST + 内容指纹（E1.4 的落库事实口径）。

    与 E1.3 的差异（写进 docstring 并被测试钉住）：来源是归一化后的 Rule 行，
    ``structure=rule.structure`` / ``raw_structure=None``，``chunk_text=None``；
    因此同一条规则在"影子导入"与"存量回填"两条通道里的 AST **允许不同**。

    后处理**只碰 UNHASHED 键**：``metadata.legacy_scope`` / ``legacy_structure`` /
    ``legacy_provenance`` / ``legacy_backfill`` 与 ``provenance.legacy.*``；
    完成后断言 ``hash_canonical_ast(ast) == projection.fingerprint``。
    """

    if chunk_index is None:
        chunk_index = _chunk_index_of(rule)

    # 输入侧 sanitizer：``structure`` / ``tolerance`` 会被 E1.3 投影**原样**搬进 HASHED
    # AST（condition/exceptions/evidence_requirements/tolerance），思维链键必须在进 AST
    # **之前**丢掉——否则单条病态规则会让 RuleRevision 的 INSERT 被 E1.1 守卫拒，
    # 进而整段规则集事务失败（而不是只跳过该规则）。
    scope_value, scope_cot = strip_chain_of_thought_keys(rule.scope)
    structure_value, structure_cot = strip_chain_of_thought_keys(rule.structure)
    provenance_value, provenance_cot = strip_chain_of_thought_keys(rule.provenance)
    tolerance_value, tolerance_cot = strip_chain_of_thought_keys(rule.tolerance)
    intents_value, intents_cot = strip_chain_of_thought_keys(rule.intents)
    dropped = (
        scope_cot + structure_cot + provenance_cot + tolerance_cot + intents_cot
    )

    view = legacy_rule_view(
        rule_index=int(rule.rule_no),
        rule_text=rule.rule_text or "",
        doc_type=rule.doc_type or "",
        check_category=rule.check_category or "",
        scenario=rule.scenario,
        scope=scope_value if isinstance(scope_value, Mapping) else None,
        intents=intents_value if isinstance(intents_value, (list, tuple)) else (),
        structure=structure_value if isinstance(structure_value, Mapping) else None,
        raw_structure=None,
        tolerance=tolerance_value if isinstance(tolerance_value, Mapping) else {},
        priority=rule.priority if isinstance(rule.priority, int) else 100,
        confidence=rule.confidence,
        source_ref=f"rules.{rule.rule_code}",
        chunk_index=chunk_index,
        chunk_text=None,
        source_row=None,
    )
    projection = project_legacy_rule(
        view,
        artifact_id=artifact_id,
        run_id=None,  # E1.4 没有 RuleCompilationRun（R5：不写 Finding / 不建 run）
        atomic_id=f"legacy.rule.{rule.id}",
        provenance_origin=BACKFILL_PROVENANCE_ORIGIN,
    )

    ast = projection.canonical_ast
    metadata = ast.get("metadata")
    metadata = dict(metadata) if isinstance(metadata, Mapping) else {}
    provenance = ast.get("provenance")
    provenance = dict(provenance) if isinstance(provenance, Mapping) else {}

    # 非规范 shape 的原值兜底保真（只进 UNHASHED 的 metadata，不伪造 AST 字段）
    shape_dropped: list[str] = []
    scope_payload = _legacy_payload_field(
        metadata, shape_dropped,
        name="scope", value=scope_value, canonical=Mapping,
        max_bytes=LEGACY_STRUCTURE_MAX_BYTES,
    )
    structure_payload = _legacy_payload_field(
        metadata, shape_dropped,
        name="structure", value=structure_value, canonical=Mapping,
        max_bytes=LEGACY_STRUCTURE_MAX_BYTES,
    )
    provenance_payload = _legacy_payload_field(
        metadata, shape_dropped,
        name="provenance", value=provenance_value, canonical=Mapping,
        max_bytes=LEGACY_PROVENANCE_MAX_BYTES,
    )
    _legacy_payload_field(
        metadata, shape_dropped,
        name="tolerance", value=tolerance_value, canonical=Mapping,
        max_bytes=LEGACY_STRUCTURE_MAX_BYTES,
    )
    _legacy_payload_field(
        metadata, shape_dropped,
        name="intents", value=intents_value, canonical=(list, tuple),
        max_bytes=LEGACY_STRUCTURE_MAX_BYTES,
    )
    # ``legacy_scope``/``legacy_structure``/``legacy_provenance`` 恒写（保真三件套）；
    # ``legacy_tolerance``/``legacy_intents`` 只在非规范 shape 时兜底
    metadata["legacy_scope"] = scope_payload
    metadata["legacy_structure"] = structure_payload
    metadata["legacy_provenance"] = provenance_payload

    blob_hashes: dict[str, str] = {}
    for key, payload in (
        ("scope", scope_payload),
        ("structure", structure_payload),
        ("provenance", provenance_payload),
        ("tolerance", metadata.get("legacy_tolerance")),
        ("intents", metadata.get("legacy_intents")),
    ):
        if payload in (None, {}, []):
            continue
        digest, _size = _json_digest_and_size(payload)
        blob_hashes[key] = digest

    # R3：``legacy_*`` 前缀 + ``legacy_schema`` 标记，避免被误当 Canonical AST 读
    metadata["legacy_backfill"] = {
        "task": BACKFILL_TASK_ID,
        "live_rule_id": str(rule.id),
        "rule_code": rule.rule_code,
        "rule_no": int(rule.rule_no),
        "rule_status": rule.status,
        "rule_enabled": bool(rule.enabled),
        "extractor_version": BACKFILL_EXTRACTOR_VERSION,
        "snapshot_digest_version": SNAPSHOT_DIGEST_VERSION,
        "dropped_chain_of_thought_keys": dropped,
        "dropped_non_canonical_shape_keys": sorted(shape_dropped),
        "legacy_blob_sha256": blob_hashes,
    }
    ast["metadata"] = metadata

    legacy = provenance.get("legacy")
    legacy = dict(legacy) if isinstance(legacy, Mapping) else {}
    # outcome / merged_into_rule_id / legacy_error 保留 E1.3 的 None：不编造旧链路词表值
    legacy.update(
        {
            "rule_index": int(rule.rule_no),
            "live_rule_id": str(rule.id),
            "live_rule_code": rule.rule_code,
            "live_rule_status": rule.status,
            "live_rule_enabled": bool(rule.enabled),
        }
    )
    provenance["legacy"] = legacy
    provenance["task"] = BACKFILL_TASK_ID
    ast["provenance"] = provenance

    fingerprint = hash_canonical_ast(ast)
    if fingerprint != projection.fingerprint:  # pragma: no cover - 只可能被未来改动打破
        raise LifecycleValidationError(
            "后处理改动了参与哈希的 AST 键（E1.4 只允许碰 UNHASHED 键）",
            code="backfill_projection_hash_drift",
        )
    return LegacyRuleProjection(
        canonical_ast=ast,
        fingerprint=fingerprint,
        source_refs=list(projection.source_refs),
        legacy_reason=projection.legacy_reason,
    )


# ============================================================================
# ③ 计划（只读）
# ============================================================================


def _load_rule_set_or_raise(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID, for_update: bool = False
):
    rule_set = rule_service.get_rule_set(db, tenant_id, rule_set_id, for_update=for_update)
    if rule_set is None:
        raise LifecycleEntityNotFound("rule_sets", rule_set_id)
    return rule_set


def _version_rows(db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID):
    return list(
        db.execute(
            select(RuleSetVersion)
            .where(
                RuleSetVersion.tenant_id == tenant_id,
                RuleSetVersion.rule_set_id == rule_set_id,
            )
            .order_by(RuleSetVersion.version_no.asc())
        )
        .scalars()
        .all()
    )


def _published_version(db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID):
    return (
        db.execute(
            select(RuleSetVersion).where(
                RuleSetVersion.tenant_id == tenant_id,
                RuleSetVersion.rule_set_id == rule_set_id,
                RuleSetVersion.status == "published",
            )
        )
        .scalars()
        .first()
    )


def _version_with_content_hash(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID, content_hash: str | None
):
    if content_hash is None:
        return None
    return (
        db.execute(
            select(RuleSetVersion)
            .where(
                RuleSetVersion.tenant_id == tenant_id,
                RuleSetVersion.rule_set_id == rule_set_id,
                RuleSetVersion.content_hash == content_hash,
            )
            .order_by(RuleSetVersion.version_no.asc())
        )
        .scalars()
        .first()
    )


def _has_prior_backfill(db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID) -> bool:
    """该规则集是否已有过 ``legacy_backfill`` 版本（**任意状态**，含已删除后的无）。

    "已有回填基线但内容对不上" 才是漂移（``content_changed``）；从未回填过（只有
    compiler/manual 版本或空规则集）时，本次是**建立基线**，应当新建版本。
    """

    return (
        db.execute(
            select(func.count())
            .select_from(RuleSetVersion)
            .where(
                RuleSetVersion.tenant_id == tenant_id,
                RuleSetVersion.rule_set_id == rule_set_id,
                RuleSetVersion.source == BACKFILL_SOURCE,
            )
        ).scalar_one()
        > 0
    )


def _rule_entries(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    populate_existing: bool = False,
) -> list[Rule]:
    """规则集内的 Rule 行（按 ``rule_no``）。

    ``populate_existing=True``：**必须**用于"锁内重算"——同一会话在 plan 阶段已经把这些行
    载入 identity map，普通 SELECT 会返回**旧的属性值**，看不出别的事务刚改过的内容。
    """

    stmt = (
        select(Rule)
        .where(Rule.tenant_id == tenant_id, Rule.rule_set_id == rule_set_id)
        .order_by(Rule.rule_no.asc())
    )
    if populate_existing:
        stmt = stmt.execution_options(populate_existing=True)
    return list(db.execute(stmt).scalars().all())


#: 计划期还不知道 artifact id（由 digest 决定），投影阶段先用确定性占位。
_PENDING_ARTIFACT_ID = uuid.UUID(int=0)


def _bind_artifact(entry: BackfillAst, artifact_id: uuid.UUID) -> BackfillAst:
    """把真实 artifact id 绑进 ``source_refs``（**UNHASHED** 键，不改变内容哈希）。"""

    ast = copy.deepcopy(entry.canonical_ast)
    source_refs = ast.get("source_refs")
    if isinstance(source_refs, list) and source_refs and isinstance(source_refs[0], Mapping):
        source_refs[0] = {**dict(source_refs[0]), "artifact_id": str(artifact_id)}
        ast["source_refs"] = source_refs
    fingerprint = hash_canonical_ast(ast)
    if fingerprint != entry.content_hash:
        raise LifecycleValidationError(
            "绑定 artifact id 改动了参与哈希的 AST 键",
            code="backfill_projection_hash_drift",
        )
    return replace(entry, canonical_ast=ast, content_hash=fingerprint)


def plan_legacy_v0_version(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID
) -> BackfillUnitPlan:
    """**只读**计划：把 ``confirmed + enabled`` 规则投影成 ``legacy_v0`` 版本计划。

    ``state`` 是 ``mode="ensure"`` 下的预测；``apply_legacy_v0_version`` 会在规则集行锁内
    重算（并发 / 计划过期的唯一权威）。``no_rules`` / ``failed`` 时
    ``expected_content_hash=None``（不伪造空版本的内容哈希）。

    状态判定（**"已有回填基线但内容对不上"才算漂移**）：

    - 有同内容版本 → ``duplicate_published`` / ``duplicate_draft`` / ``duplicate_inactive``；
    - 无同内容版本、但该规则集已有过 ``legacy_backfill`` 版本 → ``content_changed``
      （``mode="ensure"`` 零写入；显式 ``reconcile`` 才追加下一版）；
    - 从未回填过（只有 compiler/manual 版本或空规则集）→ 建立基线：
      没有 ``published`` 版本则 ``created_published``，否则 ``created_draft``
      + ``published_version_exists``（**永不 supersede**）。

    ``excluded_disabled`` 记"规则集内未被纳入快照的规则数"（``status != confirmed``
    **或** ``enabled = False``，含两个象限），字段名沿用计划签名。
    """

    _load_rule_set_or_raise(db, tenant_id=tenant_id, rule_set_id=rule_set_id)
    rows = _rule_entries(db, tenant_id=tenant_id, rule_set_id=rule_set_id)
    included = [
        row for row in rows if _is_backfill_eligible(row)
    ]
    excluded = len(rows) - len(included)

    published = _published_version(db, tenant_id=tenant_id, rule_set_id=rule_set_id)
    published_version_id = published.id if published is not None else None

    if not included:
        return BackfillUnitPlan(
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            state="no_rules",
            reason_code=BACKFILL_REASON_NO_RULES,
            artifact_id=None,
            asts=(),
            expected_content_hash=None,
            existing_version_id=None,
            existing_status=None,
            published_version_id=published_version_id,
            excluded_disabled=excluded,
            projection_failures=(),
            rule_total=len(rows),
            snapshot=None,
            dropped_chain_of_thought_keys=0,
        )

    # 投影：单条失败只记失败、跳过该规则（不中断整批）
    asts: list[BackfillAst] = []
    failures: list[RuleProjectionFailure] = []
    for row in included:
        try:
            projection = project_rule_row(row, artifact_id=_PENDING_ARTIFACT_ID)
        except Exception as exc:  # noqa: BLE001 - 规则级隔离，任何异常都只跳过该规则
            failures.append(
                RuleProjectionFailure(
                    rule_id=row.id,
                    rule_no=int(row.rule_no),
                    error_type=type(exc).__name__,
                    error_message=str(exc)[:200],
                )
            )
            continue
        asts.append(
            BackfillAst(
                rule_id=row.id,
                rule_no=int(row.rule_no),
                rule_code=row.rule_code,
                canonical_ast=projection.canonical_ast,
                content_hash=projection.fingerprint,
                legacy_uncompiled=bool(projection.canonical_ast.get("legacy_uncompiled")),
                dropped_chain_of_thought_keys=int(
                    projection.canonical_ast.get("metadata", {})
                    .get("legacy_backfill", {})
                    .get("dropped_chain_of_thought_keys", 0)
                ),
            )
        )

    if not asts:
        return BackfillUnitPlan(
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            state="failed",
            reason_code=BACKFILL_REASON_PROJECTION_FAILED,
            artifact_id=None,
            asts=(),
            expected_content_hash=None,
            existing_version_id=None,
            existing_status=None,
            published_version_id=published_version_id,
            excluded_disabled=excluded,
            projection_failures=tuple(failures),
            rule_total=len(rows),
            snapshot=None,
            dropped_chain_of_thought_keys=0,
        )

    entries = tuple(
        {
            "rule_id": str(entry.rule_id),
            "rule_no": entry.rule_no,
            "content_hash": entry.content_hash,
        }
        for entry in asts
    )
    digest = compute_snapshot_digest(entries)
    snapshot = RuleSetSnapshot(
        rule_set_id=rule_set_id,
        rule_count=len(asts),
        digest=digest,
        entries=entries,
        excluded_disabled=excluded,
    )
    artifact_id = uuid.uuid5(
        LEGACY_BACKFILL_NAMESPACE, f"{tenant_id}:{rule_set_id}:{digest}"
    )
    expected_hash = expected_version_content_hash(
        entry.canonical_ast for entry in asts
    )
    match = _version_with_content_hash(
        db, tenant_id=tenant_id, rule_set_id=rule_set_id, content_hash=expected_hash
    )
    if match is not None:
        state, reason = _duplicate_state(match, published_version_id)
    elif _has_prior_backfill(db, tenant_id=tenant_id, rule_set_id=rule_set_id):
        state, reason = "content_changed", BACKFILL_REASON_CONTENT_CHANGED
    else:
        state, reason = _pending_create_state(published_version_id)

    return BackfillUnitPlan(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        state=state,
        reason_code=reason,
        artifact_id=artifact_id,
        asts=tuple(asts),
        expected_content_hash=expected_hash,
        existing_version_id=match.id if match is not None else None,
        existing_status=match.status if match is not None else None,
        published_version_id=published_version_id,
        excluded_disabled=excluded,
        projection_failures=tuple(failures),
        rule_total=len(rows),
        snapshot=snapshot,
        dropped_chain_of_thought_keys=sum(
            entry.dropped_chain_of_thought_keys for entry in asts
        ),
    )


def _duplicate_state(match: RuleSetVersion, published_version_id: uuid.UUID | None):
    if match.status == "published":
        return "duplicate_published", BACKFILL_REASON_DUPLICATE
    if match.status in ("draft", "publishing"):
        if published_version_id is not None:
            return "duplicate_draft", BACKFILL_REASON_PUBLISHED_EXISTS
        return "duplicate_draft", BACKFILL_REASON_DUPLICATE
    return "duplicate_inactive", BACKFILL_REASON_DUPLICATE


def _pending_create_state(published_version_id: uuid.UUID | None):
    if published_version_id is None:
        return "created_published", None
    return "created_draft", BACKFILL_REASON_PUBLISHED_EXISTS


# ============================================================================
# ④ 写入（单事务，不 commit）
# ============================================================================


def _check_mode(mode: str) -> str:
    if mode not in ("ensure", "reconcile"):
        raise LifecycleValidationError(
            f"未知回填模式 {mode!r}（允许 ['ensure', 'reconcile']）", code="backfill_mode_invalid"
        )
    return mode


def _audit(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    action: str,
    target_id: uuid.UUID | None,
    result: str,
    metadata: Mapping[str, Any],
) -> None:
    """复用 E1.2 的审计入口（同一份 metadata 白名单 + target_type 校验，不复制实现）。"""

    _lifecycle_audit(
        db,
        tenant_id=tenant_id,
        actor_user_id=None,
        action=action,
        target_type="rule_set_version",
        target_id=target_id,
        result=result,
        metadata=dict(metadata),
    )


def _metric_exists(db: Session, *, tenant_id: uuid.UUID, dedup_key: str) -> bool:
    return (
        db.execute(
            select(func.count())
            .select_from(RefactorMetricEvent)
            .where(
                RefactorMetricEvent.tenant_id == tenant_id,
                RefactorMetricEvent.dedup_key == dedup_key,
            )
        ).scalar_one()
        > 0
    )


def _emit_unit_metric(
    db: Session,
    *,
    result: BackfillUnitResult,
    correlation_id: str | None,
    batch_id: uuid.UUID | None,
) -> None:
    """一条单元指标（终态去重：同 ``(version, 结果)`` 只落一条）。"""

    state = result.state
    reason_code = _METRIC_REASON_BY_STATE.get(state, "unknown")
    if state == "created_draft" and result.reason_code == BACKFILL_REASON_GATE_DENIED:
        reason_code = "blocking_finding"
    event_type = (
        "import_failure"
        if state == "failed" or reason_code in ("import_error", "blocking_finding")
        else "import_summary"
    )
    dedup_key = None
    if result.version_id is not None and state in CREATED_STATES + PUBLISHED_STATES:
        # 同一版本可能先 gate_denied 后 published：结果后缀保证去重键不撞唯一索引
        dedup_key = f"backfill:{result.version_id}:{reason_code}"
    if dedup_key is not None and _metric_exists(db, tenant_id=result.tenant_id, dedup_key=dedup_key):
        return
    refs: dict[str, Any] = {"rule_set_id": str(result.rule_set_id)}
    if batch_id is not None:
        refs["batch_id"] = str(batch_id)
    try:
        refactor_metrics.record_event(
            db,
            tenant_id=result.tenant_id,
            stage="import",
            event_type=event_type,
            reason_code=reason_code,
            counts=result.counts(),
            refs=refs,
            correlation_id=correlation_id,
            dedup_key=dedup_key,
        )
    except Exception:  # pragma: no cover - 指标绝不阻断回填
        logger.warning("回填指标写入异常（已忽略）", exc_info=True)


def emit_failure_metric(
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    reason_code: str = BACKFILL_REASON_UNEXPECTED,
    batch_id: uuid.UUID | None = None,
    correlation_id: str | None = None,
) -> None:
    """**自建会话**为"规则集级硬失败"补一条 ``import_failure`` 指标（Fix 5）。

    失败单元的会话已经 rollback（可能整段事务中止），因此必须在**新会话**里写：
    这样"每单元可观"对失败单元也成立。任何异常只 warning，绝不反向影响批量控制流。
    """

    from ..database import SessionLocal, bind_tenant

    db = SessionLocal()
    try:
        bind_tenant(db, tenant_id)
        result = BackfillUnitResult(
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            state="failed",
            reason_code=str(reason_code),
            version_id=None,
            version_no=None,
            version_status=None,
            content_hash=None,
            rule_count=0,
            revision_created=0,
            revision_reused=0,
            uncompiled_total=0,
            excluded_disabled=0,
            published_version_id=None,
            projection_failures=(),
            rule_total=0,
            dropped_chain_of_thought_keys=0,
        )
        _emit_unit_metric(
            db, result=result, correlation_id=correlation_id, batch_id=batch_id
        )
        db.commit()
    except Exception:  # pragma: no cover - 指标绝不阻断批量
        db.rollback()
        logger.warning("失败单元指标写入异常（已忽略）", exc_info=True)
    finally:
        db.close()


def _get_or_create_artifact(    db: Session,
    *,
    plan: BackfillUnitPlan,
    rule_set_name: str,
    batch_id: uuid.UUID | None,
    correlation_id: str | None,
) -> RuleSourceArtifact:
    """按 ``(rule_set, content_hash, extractor_version)`` get-or-create（命中即复用，永不 UPDATE）。"""

    def _query():
        return (
            db.execute(
                select(RuleSourceArtifact).where(
                    RuleSourceArtifact.tenant_id == plan.tenant_id,
                    RuleSourceArtifact.rule_set_id == plan.rule_set_id,
                    RuleSourceArtifact.content_hash == plan.snapshot.digest,
                    RuleSourceArtifact.extractor_version == BACKFILL_EXTRACTOR_VERSION,
                )
            )
            .scalars()
            .first()
        )

    existing = _query()
    if existing is not None:
        return existing

    try:
        flags_snapshot = settings_service.get_pipeline_flags(
            db, plan.tenant_id, rule_set_id=plan.rule_set_id
        ).to_json()
    except Exception:  # pragma: no cover - 开关读取失败不阻断回填
        flags_snapshot = {}
    metadata, _dropped = strip_chain_of_thought_keys(
        {
            "backfill": {
                "task": BACKFILL_TASK_ID,
                "batch_id": str(batch_id) if batch_id is not None else None,
                "rule_set_id": str(plan.rule_set_id),
                "rule_set_name": rule_set_name[:200],
                "rule_count": plan.snapshot.rule_count,
                "rule_total": plan.rule_total,
                "excluded_disabled": plan.excluded_disabled,
                "snapshot_digest_version": SNAPSHOT_DIGEST_VERSION,
            },
            "feature_flags": flags_snapshot,
        }
    )
    artifact = RuleSourceArtifact(
        id=plan.artifact_id,
        tenant_id=plan.tenant_id,
        rule_set_id=plan.rule_set_id,
        source_type=BACKFILL_ARTIFACT_SOURCE_TYPE,
        file_name=f"legacy_backfill:{plan.rule_set_id}"[:512],
        content_hash=plan.snapshot.digest,
        storage_ref=None,
        extractor_version=BACKFILL_EXTRACTOR_VERSION,
        source_metadata=metadata,
        correlation_id=correlation_id,
    )
    try:
        with db.begin_nested():  # 并发同内容：唯一约束兜底，savepoint 不毒化外层事务
            db.add(artifact)
            db.flush()
    except IntegrityError:
        existing = _query()
        if existing is not None:
            return existing
        raise
    return artifact


def _get_or_create_identity(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID, entry: BackfillAst
) -> RuleIdentity:
    """``rule_key=f"legacy.rule.{rule.id}"`` 的 get-or-create（``rule_no`` 原样沿用）。"""

    rule_key = f"legacy.rule.{entry.rule_id}"

    def _query():
        return (
            db.execute(
                select(RuleIdentity).where(
                    RuleIdentity.tenant_id == tenant_id,
                    RuleIdentity.rule_set_id == rule_set_id,
                    RuleIdentity.rule_key == rule_key,
                )
            )
            .scalars()
            .first()
        )

    existing = _query()
    if existing is not None:
        return existing

    identity = RuleIdentity(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        rule_key=rule_key,
        rule_no=int(entry.rule_no),
        origin=BACKFILL_IDENTITY_ORIGIN,
    )
    try:
        with db.begin_nested():
            db.add(identity)
            db.flush()
    except IntegrityError:
        existing = _query()
        if existing is not None:
            return existing
        raise
    return identity


def _get_or_create_revision(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    identity: RuleIdentity,
    entry: BackfillAst,
    actor: str,
) -> tuple[RuleRevision, bool]:
    """同身份同内容 → 复用既有修订；内容变了 → ``max(revision_no) + 1`` 追加。"""

    existing = (
        db.execute(
            select(RuleRevision)
            .where(
                RuleRevision.tenant_id == tenant_id,
                RuleRevision.rule_identity_id == identity.id,
                RuleRevision.content_hash == entry.content_hash,
            )
            .order_by(RuleRevision.revision_no.asc())
        )
        .scalars()
        .first()
    )
    if existing is not None:
        return existing, False

    current_max = db.execute(
        select(func.max(RuleRevision.revision_no)).where(
            RuleRevision.tenant_id == tenant_id,
            RuleRevision.rule_identity_id == identity.id,
        )
    ).scalar_one_or_none()
    revision = RuleRevision(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        rule_identity_id=identity.id,
        revision_no=int(current_max or 0) + 1,
        schema_version=AST_SCHEMA_VERSION,
        canonical_ast=copy.deepcopy(entry.canonical_ast),
        content_hash=entry.content_hash,
        origin=BACKFILL_REVISION_ORIGIN,
        legacy_uncompiled=bool(entry.legacy_uncompiled),
        created_by=actor,
    )
    db.add(revision)
    db.flush()
    return revision, True


def _current_snapshot_digest(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID
) -> str | None:
    """**锁内**重算当前存量规则的内容快照摘要（与 :func:`plan_legacy_v0_version` 同口径）。

    与计划一致：**单条规则投影失败只跳过该规则**（不计入摘要，也不因此判定计划过期）；
    只有"现在一条都投影不出来 / 现在没有可回填规则"才返回 ``None``（= 与任何非空计划不一致）。
    """

    rows = _rule_entries(
        db, tenant_id=tenant_id, rule_set_id=rule_set_id, populate_existing=True
    )
    included = [row for row in rows if _is_backfill_eligible(row)]
    if not included:
        return None
    entries: list[dict[str, Any]] = []
    for row in included:
        try:
            projection = project_rule_row(row, artifact_id=_PENDING_ARTIFACT_ID)
        except Exception:  # noqa: BLE001 - 与 plan 同口径：跳过该规则
            continue
        entries.append(
            {
                "rule_id": str(row.id),
                "rule_no": int(row.rule_no),
                "content_hash": projection.fingerprint,
            }
        )
    if not entries:
        return None
    return compute_snapshot_digest(entries)


def _resolve_state(    db: Session,
    *,
    plan: BackfillUnitPlan,
    mode: str,
    publish: bool,
) -> tuple[str, str | None, RuleSetVersion | None, uuid.UUID | None]:
    """锁内重算权威状态（并发下 ``plan`` 可能已过期）。"""

    published = _published_version(db, tenant_id=plan.tenant_id, rule_set_id=plan.rule_set_id)
    published_version_id = published.id if published is not None else None

    if plan.state == "no_rules":
        return "no_rules", BACKFILL_REASON_NO_RULES, None, published_version_id
    if plan.state == "failed" or plan.expected_content_hash is None:
        return "failed", BACKFILL_REASON_PROJECTION_FAILED, None, published_version_id

    match = _version_with_content_hash(
        db,
        tenant_id=plan.tenant_id,
        rule_set_id=plan.rule_set_id,
        content_hash=plan.expected_content_hash,
    )
    if match is not None:
        if match.status == "published":
            return "duplicate_published", BACKFILL_REASON_DUPLICATE, match, published_version_id
        if match.status in ("draft", "publishing"):
            # 只复用**自己**（legacy_backfill）的同内容草稿；别人的草稿（compiler/manual）
            # 一律不动——既不发布也不 supersede（Fix：来源校验）
            if (
                publish
                and published_version_id is None
                and match.status == "draft"
                and match.source == BACKFILL_SOURCE
            ):
                return "published_existing_draft", None, match, published_version_id
            reason = (
                BACKFILL_REASON_PUBLISHED_EXISTS
                if published_version_id is not None
                else BACKFILL_REASON_DUPLICATE
            )
            return "duplicate_draft", reason, match, published_version_id
        return "duplicate_inactive", BACKFILL_REASON_DUPLICATE, match, published_version_id

    if (
        mode != "reconcile"
        and _has_prior_backfill(db, tenant_id=plan.tenant_id, rule_set_id=plan.rule_set_id)
    ):
        return "content_changed", BACKFILL_REASON_CONTENT_CHANGED, None, published_version_id

    state, reason = _pending_create_state(published_version_id)
    return state, reason, None, published_version_id


def _latest_version_id(db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID):
    return db.execute(
        select(RuleSetVersion.id)
        .where(
            RuleSetVersion.tenant_id == tenant_id,
            RuleSetVersion.rule_set_id == rule_set_id,
        )
        .order_by(RuleSetVersion.version_no.desc())
        .limit(1)
    ).scalar_one_or_none()


def _base_unit_result(
    plan: BackfillUnitPlan,
    *,
    state: str,
    reason_code: str | None,
    published_version_id: uuid.UUID | None,
    version: RuleSetVersion | None = None,
    revision_created: int = 0,
    revision_reused: int = 0,
    uncompiled_total: int = 0,
    artifact_id: uuid.UUID | None = None,
) -> BackfillUnitResult:
    return BackfillUnitResult(
        tenant_id=plan.tenant_id,
        rule_set_id=plan.rule_set_id,
        state=state,
        reason_code=reason_code,
        version_id=version.id if version is not None else None,
        version_no=int(version.version_no) if version is not None else None,
        version_status=version.status if version is not None else None,
        content_hash=version.content_hash if version is not None else plan.expected_content_hash,
        rule_count=len(plan.asts),
        revision_created=revision_created,
        revision_reused=revision_reused,
        uncompiled_total=uncompiled_total,
        excluded_disabled=plan.excluded_disabled,
        published_version_id=published_version_id,
        projection_failures=plan.projection_failures,
        artifact_id=artifact_id,
        rule_total=plan.rule_total,
        dropped_chain_of_thought_keys=plan.dropped_chain_of_thought_keys,
    )


def apply_legacy_v0_version(
    db: Session,
    plan: BackfillUnitPlan,
    *,
    mode: str = "ensure",
    publish: bool = True,
    allow_ungated: bool = False,
    actor: str = BACKFILL_ACTOR,
    batch_id: uuid.UUID | None = None,
    correlation_id: str | None = None,
) -> BackfillUnitResult:
    """执行一个规则集的回填（**单事务，不 commit**；事务归调用方）。

    流程：规则集行锁串行化 → **锁内重算规则内容快照，与 ``plan.snapshot.digest`` 比对**
    （不一致即 ``plan_stale`` 零写入，**绝不用过期内容建版本**）→ 锁内重算状态
    → 写 artifact/identities/revisions/version/items → ``refresh_version_content_hash``
    → ``recompute_version_stats``（发布前）
    → 仅在"无 ``published`` 版本、且命中的同内容草稿来源是 ``legacy_backfill``"时
    ``publish_version(gate_scope="rule_set_only")``。

    **锁内保证的边界（如实描述）**：行锁 `+` 锁内快照比对保证的是"**不会把过期 plan 写成版本**"，
    不保证 `plan` 之后的规则变更被静默采纳——变更会让本单元返回 ``plan_stale``，
    调用方应重新 :func:`plan_legacy_v0_version` 后再 apply（CLI 批量入口内置一次有界重试）。

    失败语义：

    - ``plan_stale``：计划与锁内实际内容不一致 → **零版本写入**，只留一条
      ``rule_lifecycle.backfill.skipped`` 审计 + 一条 skipped 指标；CLI 批量入口会
      **丢弃本轮留痕并重新规划**（有界重试）后再建版本。
    - ``PublishGateBlocked`` / ``ConcurrentStateChange`` **不向外抛**：版本留在 ``draft``，
      结果状态 ``created_draft`` + ``reason_code`` 说明原因；**调用方必须 commit**
      （E1.2 已写下的 ``rule_lifecycle.publish.denied`` 审计靠这次 commit 保留）。
    - 其它异常一律向外抛：调用方 rollback 本规则集并继续下一个（Q8）。
    """

    mode = _check_mode(mode)
    if actor is None or not str(actor).strip():
        raise LifecycleValidationError("actor 不能为空", code="backfill_actor_invalid")
    rule_set = _load_rule_set_or_raise(
        db, tenant_id=plan.tenant_id, rule_set_id=plan.rule_set_id, for_update=True
    )
    if correlation_id is None and batch_id is not None:
        correlation_id = f"legacy-backfill-{batch_id.hex}"

    # ----- 锁内快照比对：计划过期的唯一权威判据（Fix 1） -----
    if plan.snapshot is not None:
        current_digest = _current_snapshot_digest(
            db, tenant_id=plan.tenant_id, rule_set_id=plan.rule_set_id
        )
        if current_digest != plan.snapshot.digest:
            published_row = _published_version(
                db, tenant_id=plan.tenant_id, rule_set_id=plan.rule_set_id
            )
            stale_result = _base_unit_result(
                plan,
                state="plan_stale",
                reason_code=BACKFILL_REASON_PLAN_STALE,
                published_version_id=published_row.id if published_row is not None else None,
            )
            _audit(
                db,
                tenant_id=plan.tenant_id,
                action=AUDIT_BACKFILL_SKIPPED,
                target_id=published_row.id if published_row is not None else None,
                result="skipped",
                metadata={
                    "rule_set_id": plan.rule_set_id,
                    "reason_code": BACKFILL_REASON_PLAN_STALE,
                    "hash_sha256": current_digest or plan.snapshot.digest,
                    "counts": {
                        "planned_rules": len(plan.asts),
                        "snapshot_mismatch": 1,
                    },
                    "correlation_id": correlation_id,
                },
            )
            _emit_unit_metric(
                db, result=stale_result, correlation_id=correlation_id, batch_id=batch_id
            )
            return stale_result

    state, reason, match, published_version_id = _resolve_state(
        db, plan=plan, mode=mode, publish=publish
    )

    # ----- 零写入路径 -----
    if state in SKIPPED_STATES or state == "failed":
        result = _base_unit_result(
            plan,
            state=state,
            reason_code=reason,
            published_version_id=published_version_id,
            version=match,
            revision_reused=0,
        )
        _audit(
            db,
            tenant_id=plan.tenant_id,
            action=AUDIT_BACKFILL_SKIPPED,
            target_id=match.id if match is not None else None,
            result="skipped",
            metadata={
                "version_id": match.id if match is not None else None,
                "version_no": int(match.version_no) if match is not None else None,
                "rule_set_id": plan.rule_set_id,
                "reason_code": reason,
                "hash_sha256": plan.expected_content_hash,
                "counts": result.counts(),
                "correlation_id": correlation_id,
            },
        )
        _emit_unit_metric(
            db, result=result, correlation_id=correlation_id, batch_id=batch_id
        )
        return result

    # ----- 复用既有 draft 并发布 -----
    if state == "published_existing_draft":
        if match is None:  # pragma: no cover - 状态机保证
            raise LifecycleValidationError(
                "published_existing_draft 缺少目标草稿版本", code="backfill_state_inconsistent"
            )
        final_state, final_reason = _publish_existing(
            db,
            tenant_id=plan.tenant_id,
            version=match,
            allow_ungated=allow_ungated,
            actor=actor,
            correlation_id=correlation_id,
        )
        result = _base_unit_result(
            plan,
            state=final_state,
            reason_code=final_reason,
            published_version_id=published_version_id,
            version=match,
        )
        _audit(
            db,
            tenant_id=plan.tenant_id,
            action=AUDIT_BACKFILL_VERSION_CREATED,
            target_id=match.id,
            result="success" if final_state in PUBLISHED_STATES else "skipped",
            metadata={
                "version_id": match.id,
                "version_no": int(match.version_no),
                "rule_set_id": plan.rule_set_id,
                "reason_code": final_reason or BACKFILL_REASON_OK,
                "hash_sha256": match.content_hash,
                "counts": result.counts(),
                "correlation_id": correlation_id,
            },
        )
        _emit_unit_metric(db, result=result, correlation_id=correlation_id, batch_id=batch_id)
        return result

    # ----- 新建版本 -----
    artifact = _get_or_create_artifact(
        db,
        plan=plan,
        rule_set_name=str(getattr(rule_set, "name", "") or ""),
        batch_id=batch_id,
        correlation_id=correlation_id,
    )
    entries = [_bind_artifact(entry, artifact.id) for entry in plan.asts]
    revision_created = 0
    revision_reused = 0
    uncompiled_total = 0
    revisions: list[RuleRevision] = []
    for entry in entries:
        identity = _get_or_create_identity(
            db,
            tenant_id=plan.tenant_id,
            rule_set_id=plan.rule_set_id,
            entry=entry,
        )
        revision, created = _get_or_create_revision(
            db,
            tenant_id=plan.tenant_id,
            rule_set_id=plan.rule_set_id,
            identity=identity,
            entry=entry,
            actor=actor,
        )
        revisions.append(revision)
        revision_created += 1 if created else 0
        revision_reused += 0 if created else 1
        uncompiled_total += 1 if entry.legacy_uncompiled else 0

    version = create_draft_version(
        db,
        tenant_id=plan.tenant_id,
        rule_set_id=plan.rule_set_id,
        source=BACKFILL_SOURCE,
        label=BACKFILL_VERSION_LABEL,
        created_by=actor,
        publish_run_id=None,  # E1.4 无编译运行：门禁范围回落到 rule_set_only
        parent_version_id=_latest_version_id(
            db, tenant_id=plan.tenant_id, rule_set_id=plan.rule_set_id
        ),
        content_hash=plan.expected_content_hash,
    )
    for ordinal, revision in enumerate(revisions, start=1):
        add_version_item(
            db,
            tenant_id=plan.tenant_id,
            version_id=version.id,
            rule_revision_id=revision.id,
            ordinal=ordinal,
            enabled=True,
        )
    stored_hash = refresh_version_content_hash(
        db, tenant_id=plan.tenant_id, version_id=version.id
    )
    if stored_hash != plan.expected_content_hash:  # pragma: no cover - 只可能被未来改动打破
        raise LifecycleValidationError(
            f"版本内容哈希与投影不一致：{stored_hash} != {plan.expected_content_hash}",
            code="content_hash_mismatch",
        )
    # stats 必须在发布之前写（published/superseded/failed 会被拒绝持久化）
    recompute_version_stats(db, version.id, tenant_id=plan.tenant_id, persist=True)

    final_state = "created_draft"
    final_reason = reason
    if publish and published_version_id is None:
        final_state, final_reason = _publish_new(
            db,
            tenant_id=plan.tenant_id,
            version=version,
            allow_ungated=allow_ungated,
            actor=actor,
            correlation_id=correlation_id,
        )
    elif publish and published_version_id is not None:
        final_reason = BACKFILL_REASON_PUBLISHED_EXISTS

    result = _base_unit_result(
        plan,
        state=final_state,
        reason_code=final_reason,
        published_version_id=published_version_id,
        version=version,
        revision_created=revision_created,
        revision_reused=revision_reused,
        uncompiled_total=uncompiled_total,
        artifact_id=artifact.id,
    )
    _audit(
        db,
        tenant_id=plan.tenant_id,
        action=AUDIT_BACKFILL_VERSION_CREATED,
        target_id=version.id,
        result="success" if final_state in PUBLISHED_STATES else "skipped",
        metadata={
            "version_id": version.id,
            "version_no": int(version.version_no),
            "rule_set_id": plan.rule_set_id,
            "reason_code": final_reason or BACKFILL_REASON_OK,
            "hash_sha256": stored_hash,
            "counts": {
                "item_total": len(revisions),
                "revision_created": revision_created,
                "revision_reused": revision_reused,
                "uncompiled_total": uncompiled_total,
                "projection_failed": len(plan.projection_failures),
            },
            "correlation_id": correlation_id,
        },
    )
    _emit_unit_metric(db, result=result, correlation_id=correlation_id, batch_id=batch_id)
    return result


def _publish_new(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version: RuleSetVersion,
    allow_ungated: bool,
    actor: str,
    correlation_id: str | None,
) -> tuple[str, str | None]:
    """发布刚建好的 draft；门禁拒绝 / 并发发布**不抛**（版本留 draft）。"""

    if allow_ungated:
        with rule_lifecycle_maintenance(db):
            publish_version(
                db,
                tenant_id=tenant_id,
                version_id=version.id,
                published_by=actor,
                gate_scope="rule_set_only",
                correlation_id=correlation_id,
                allow_ungated_publish=True,
            )
        return "created_published", None
    try:
        publish_version(
            db,
            tenant_id=tenant_id,
            version_id=version.id,
            published_by=actor,
            gate_scope="rule_set_only",
            correlation_id=correlation_id,
        )
    except PublishGateBlocked as exc:
        logger.info("回填版本 %s 被发布门禁拒绝：%s", version.id, exc)
        return "created_draft", BACKFILL_REASON_GATE_DENIED
    except ConcurrentStateChange as exc:
        logger.info("回填版本 %s 并发发布冲突：%s", version.id, exc)
        return "created_draft", BACKFILL_REASON_PUBLISH_IN_PROGRESS
    return "created_published", None


def _publish_existing(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version: RuleSetVersion,
    allow_ungated: bool,
    actor: str,
    correlation_id: str | None,
) -> tuple[str, str | None]:
    """发布一个内容已匹配的既有 draft（门禁拒绝 / 并发冲突同理不抛）。"""

    if allow_ungated:
        with rule_lifecycle_maintenance(db):
            publish_version(
                db,
                tenant_id=tenant_id,
                version_id=version.id,
                published_by=actor,
                gate_scope="rule_set_only",
                correlation_id=correlation_id,
                allow_ungated_publish=True,
            )
        return "published_existing_draft", None
    try:
        publish_version(
            db,
            tenant_id=tenant_id,
            version_id=version.id,
            published_by=actor,
            gate_scope="rule_set_only",
            correlation_id=correlation_id,
        )
    except PublishGateBlocked as exc:
        logger.info("既有回填草稿 %s 被发布门禁拒绝：%s", version.id, exc)
        return "duplicate_draft", BACKFILL_REASON_GATE_DENIED
    except ConcurrentStateChange as exc:
        logger.info("既有回填草稿 %s 并发发布冲突：%s", version.id, exc)
        return "duplicate_draft", BACKFILL_REASON_PUBLISH_IN_PROGRESS
    return "published_existing_draft", None


# ============================================================================
# ⑤ 查询 / 回滚 / 漂移
# ============================================================================


def find_legacy_versions(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID
) -> list[RuleSetVersion]:
    """该规则集里 ``source="legacy_backfill"`` 的版本（按 ``version_no`` 升序）。"""

    return list(
        db.execute(
            select(RuleSetVersion)
            .where(
                RuleSetVersion.tenant_id == tenant_id,
                RuleSetVersion.rule_set_id == rule_set_id,
                RuleSetVersion.source == BACKFILL_SOURCE,
            )
            .order_by(RuleSetVersion.version_no.asc())
        )
        .scalars()
        .all()
    )


def _probe_reference_columns(db: Session) -> dict[str, bool]:
    """能力探测（**每次新建 Inspector**，避免列级缓存把"未来列"看漏）。

    **与计划书的偏离（以现实为准）**：计划写的是 ``sa.inspect(db.get_bind())``，但
    ``db.get_bind()`` 返回 Engine 时会另开一条连接做反射——既看不到本事务内刚
    ``ALTER TABLE`` 加的列，也会与事务内的 DDL 关系锁**自死锁**（E1.4 的
    "未来 ReviewTask 引用"用例必然触发）。这里改用 ``db.connection()``：同一个事务 /
    同一条连接，既能看到未提交的 DDL，也不必额外借连接。
    """

    inspector = sa_inspect(db.connection())
    probes: dict[str, bool] = {}
    for table, column in REFERENCE_PROBES:
        key = f"{table}.{column}"
        try:
            if not inspector.has_table(table):
                probes[key] = False
                continue
            probes[key] = column in {
                str(item["name"]) for item in inspector.get_columns(table)
            }
        except Exception:  # pragma: no cover - 探测失败按"未探测到"诚实降级
            probes[key] = False
    return probes


def _table_has_column(db: Session, *, table: str, column: str) -> bool:
    try:
        inspector = sa_inspect(db.connection())
        if not inspector.has_table(table):
            return False
        return column in {str(item["name"]) for item in inspector.get_columns(table)}
    except Exception:  # pragma: no cover
        return False


def _rows_referencing_version(
    db: Session,
    *,
    table: str,
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
) -> tuple[uuid.UUID, ...]:
    """按 ``rule_set_version_id`` 查引用行（表 / 列的存在性由调用方先探测）。"""

    tenant_filter = " AND tenant_id = :tenant_id" if _table_has_column(db, table=table, column="tenant_id") else ""
    sql = text(
        f"SELECT id FROM {table} WHERE rule_set_version_id = :version_id{tenant_filter}"
    )
    params: dict[str, Any] = {"version_id": version_id}
    if tenant_filter:
        params["tenant_id"] = tenant_id
    rows = db.execute(sql, params).scalars().all()
    return tuple(rows)


def find_version_references(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
    for_update: bool = False,
) -> VersionReferenceReport:
    """版本引用检查（能力探测 + 版本自引用 FK）。

    **诚实声明**：``probes`` 记录**探测到的事实**——E3.3 起 ``review_tasks`` 的两列与
    ``rule_graph_projections.rule_set_version_id`` 都存在，三个维度都参与引用判定；
    探测不到的维度仍如实记 ``False`` 并计 0（那是"未检查到"，**不是"检查通过"**）。
    E4.1（R6）：补上 ``graph_projection_comparisons``（E3.4 有 probe 无 query 的遗留缺陷）
    与 ``extraction_plans`` 两条查询——只探测不查询会让 409 退化成撞 FK 的 500。
    另有版本自引用 FK（``parent_version_id`` / ``superseded_by_version_id``，NO ACTION DEFERRED）。
    """

    stmt = select(RuleSetVersion).where(
        RuleSetVersion.tenant_id == tenant_id, RuleSetVersion.id == version_id
    )
    if for_update:
        stmt = stmt.with_for_update()
    version = db.execute(stmt).scalars().first()
    if version is None:
        raise LifecycleEntityNotFound("rule_set_versions", version_id)

    probes = _probe_reference_columns(db)
    review_task_ids: tuple[uuid.UUID, ...] = ()
    if probes.get("review_tasks.rule_set_version_id"):
        review_task_ids = _rows_referencing_version(
            db, table="review_tasks", tenant_id=tenant_id, version_id=version_id
        )
    graph_projection_ids: tuple[uuid.UUID, ...] = ()
    if probes.get("rule_graph_projections.rule_set_version_id"):
        graph_projection_ids = _rows_referencing_version(
            db, table="rule_graph_projections", tenant_id=tenant_id, version_id=version_id
        )
    # E3.4 遗留缺陷：探测到了列却没查 ⇒ 仅被对比结论引用的版本被判"未引用"（删除时
    # 撞复合外键变 500，而不是干净的 409 referenced_by_review_task）。
    graph_projection_comparison_ids: tuple[uuid.UUID, ...] = ()
    if probes.get("graph_projection_comparisons.rule_set_version_id"):
        graph_projection_comparison_ids = _rows_referencing_version(
            db,
            table="graph_projection_comparisons",
            tenant_id=tenant_id,
            version_id=version_id,
        )
    # E4.1：同上，抽取计划按版本落库同样构成"被引用"。
    extraction_plan_ids: tuple[uuid.UUID, ...] = ()
    if probes.get("extraction_plans.rule_set_version_id"):
        extraction_plan_ids = _rows_referencing_version(
            db, table="extraction_plans", tenant_id=tenant_id, version_id=version_id
        )

    parent_of = tuple(
        db.execute(
            select(RuleSetVersion.id).where(
                RuleSetVersion.tenant_id == tenant_id,
                RuleSetVersion.parent_version_id == version_id,
            )
        )
        .scalars()
        .all()
    )
    superseded_by = tuple(
        db.execute(
            select(RuleSetVersion.id).where(
                RuleSetVersion.tenant_id == tenant_id,
                RuleSetVersion.superseded_by_version_id == version_id,
            )
        )
        .scalars()
        .all()
    )
    referenced = bool(
        review_task_ids
        or graph_projection_ids
        or graph_projection_comparison_ids
        or extraction_plan_ids
        or parent_of
        or superseded_by
    )
    return VersionReferenceReport(
        version_id=version_id,
        status=version.status,
        source=version.source,
        published=version.status in ("published", "superseded"),
        review_task_ids=review_task_ids,
        parent_of_version_ids=parent_of,
        superseded_by_version_ids=superseded_by,
        graph_projection_ids=graph_projection_ids,
        graph_projection_comparison_ids=graph_projection_comparison_ids,
        extraction_plan_ids=extraction_plan_ids,
        probes=probes,
        referenced=referenced,
    )


def _revision_ids_of_version(db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID):
    return list(
        db.execute(
            select(RuleSetVersionItem.rule_revision_id).where(
                RuleSetVersionItem.tenant_id == tenant_id,
                RuleSetVersionItem.rule_set_version_id == version_id,
                RuleSetVersionItem.rule_revision_id.is_not(None),
            )
        )
        .scalars()
        .all()
    )


def delete_backfill_version(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
    include_published: bool = False,
    purge_revisions: bool = False,
    reason_code: str = BACKFILL_REASON_ROLLBACK,
) -> BackfillDeletionReport:
    """删除一个**未被引用**的 ``legacy_backfill`` 版本（内部自带维护上下文）。

    删除顺序（同一维护事务）：``rule_set_version_items`` → ``rule_set_versions`` →
    （仅 ``purge_revisions=True``）无任何 items 引用的 ``rule_revisions`` →
    无剩余修订的 ``rule_identities``。

    拒绝条件：``source != "legacy_backfill"``（``source_mismatch``）；
    ``status in ('published','superseded')`` 且 ``include_published=False``（``version_frozen``）；
    被其它版本 / 任务 / 图谱投影 / 双图对比结论 / 抽取计划引用
    （``referenced_by_review_task``）。
    """

    with rule_lifecycle_maintenance(db):
        report = find_version_references(
            db, tenant_id=tenant_id, version_id=version_id, for_update=True
        )
        version = db.execute(
            select(RuleSetVersion).where(
                RuleSetVersion.tenant_id == tenant_id, RuleSetVersion.id == version_id
            )
        ).scalars().one()
        version_no = int(version.version_no)
        rule_set_id = version.rule_set_id

        if version.source != BACKFILL_SOURCE:
            raise LifecycleValidationError(
                f"只允许删除 source={BACKFILL_SOURCE!r} 的版本，实际 {version.source!r}",
                code="source_mismatch",
                details={"version_id": str(version_id), "source": version.source},
            )
        if report.published and not include_published:
            raise LifecycleValidationError(
                f"版本状态 {version.status!r} 已冻结，删除必须显式 include_published=True",
                code="version_frozen",
                details={"version_id": str(version_id), "status": version.status},
            )
        if report.referenced:
            raise LifecycleValidationError(
                "版本已被引用，禁止删除",
                code="referenced_by_review_task",
                details={
                    "version_id": str(version_id),
                    "review_task_ids": [str(item) for item in report.review_task_ids],
                    "parent_of_version_ids": [str(item) for item in report.parent_of_version_ids],
                    "superseded_by_version_ids": [
                        str(item) for item in report.superseded_by_version_ids
                    ],
                    "graph_projection_ids": [
                        str(item) for item in report.graph_projection_ids
                    ],
                    "graph_projection_comparison_ids": [
                        str(item) for item in report.graph_projection_comparison_ids
                    ],
                    "extraction_plan_ids": [
                        str(item) for item in report.extraction_plan_ids
                    ],
                },
            )

        revision_ids = _revision_ids_of_version(
            db, tenant_id=tenant_id, version_id=version_id
        )
        deleted_items = int(
            db.execute(
                delete(RuleSetVersionItem).where(
                    RuleSetVersionItem.tenant_id == tenant_id,
                    RuleSetVersionItem.rule_set_version_id == version_id,
                )
            ).rowcount
            or 0
        )
        deleted_version = int(
            db.execute(
                delete(RuleSetVersion).where(
                    RuleSetVersion.tenant_id == tenant_id,
                    RuleSetVersion.id == version_id,
                )
            ).rowcount
            or 0
        )

        deleted_revisions = 0
        deleted_identities = 0
        if purge_revisions and revision_ids:
            still_used = set(
                db.execute(
                    select(RuleSetVersionItem.rule_revision_id).where(
                        RuleSetVersionItem.tenant_id == tenant_id,
                        RuleSetVersionItem.rule_revision_id.in_(revision_ids),
                    )
                )
                .scalars()
                .all()
            )
            still_used.update(
                db.execute(
                    select(RuleGroupRevisionItem.rule_revision_id).where(
                        RuleGroupRevisionItem.tenant_id == tenant_id,
                        RuleGroupRevisionItem.rule_revision_id.in_(revision_ids),
                    )
                )
                .scalars()
                .all()
            )
            purge_ids = [item for item in revision_ids if item not in still_used]
            if purge_ids:
                identity_ids = set(
                    db.execute(
                        select(RuleRevision.rule_identity_id).where(
                            RuleRevision.tenant_id == tenant_id,
                            RuleRevision.id.in_(purge_ids),
                        )
                    )
                    .scalars()
                    .all()
                )
                deleted_revisions = int(
                    db.execute(
                        delete(RuleRevision).where(
                            RuleRevision.tenant_id == tenant_id,
                            RuleRevision.id.in_(purge_ids),
                        )
                    ).rowcount
                    or 0
                )
                remaining = set(
                    db.execute(
                        select(RuleRevision.rule_identity_id).where(
                            RuleRevision.tenant_id == tenant_id,
                            RuleRevision.rule_identity_id.in_(identity_ids),
                        )
                    )
                    .scalars()
                    .all()
                )
                orphan_identities = [item for item in identity_ids if item not in remaining]
                if orphan_identities:
                    deleted_identities = int(
                        db.execute(
                            delete(RuleIdentity).where(
                                RuleIdentity.tenant_id == tenant_id,
                                RuleIdentity.id.in_(orphan_identities),
                            )
                        ).rowcount
                        or 0
                    )

        db.expire_all()
        _audit(
            db,
            tenant_id=tenant_id,
            action=AUDIT_BACKFILL_VERSION_DELETED,
            target_id=version_id,
            result="success",
            metadata={
                "version_id": version_id,
                "version_no": version_no,
                "rule_set_id": rule_set_id,
                "reason_code": reason_code,
                "counts": {
                    "deleted_version": deleted_version,
                    "deleted_items": deleted_items,
                    "deleted_revisions": deleted_revisions,
                    "deleted_identities": deleted_identities,
                },
            },
        )
    return BackfillDeletionReport(
        version_id=version_id,
        deleted_version=deleted_version,
        deleted_items=deleted_items,
        deleted_revisions=deleted_revisions,
        deleted_identities=deleted_identities,
        references=report,
    )


def _rule_nos_of_version(
    db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID
) -> set[int]:
    """从版本成员的修订 AST 反查 live ``rule_no``（回填写下的 ``metadata.legacy_backfill``）。"""

    rows = db.execute(
        select(RuleRevision.canonical_ast)
        .select_from(RuleSetVersionItem)
        .join(RuleRevision, RuleRevision.id == RuleSetVersionItem.rule_revision_id)
        .where(
            RuleSetVersionItem.tenant_id == tenant_id,
            RuleSetVersionItem.rule_set_version_id == version_id,
        )
    ).scalars().all()
    rule_nos: set[int] = set()
    for ast in rows:
        if not isinstance(ast, Mapping):
            continue
        metadata = ast.get("metadata")
        backfill = metadata.get("legacy_backfill") if isinstance(metadata, Mapping) else None
        value = backfill.get("rule_no") if isinstance(backfill, Mapping) else None
        if value is None:
            provenance = ast.get("provenance")
            legacy = provenance.get("legacy") if isinstance(provenance, Mapping) else None
            value = legacy.get("rule_index") if isinstance(legacy, Mapping) else None
        if isinstance(value, int) and not isinstance(value, bool):
            rule_nos.add(int(value))
    return rule_nos


def evaluate_legacy_drift(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID
) -> LegacyDriftReport:
    """只读漂移报告：当前已发布的 ``legacy_v0`` 是否还等于存量规则的内容（R1）。

    没有已发布的 backfill 版本时 ``drifted=False``（没有基线，谈不上漂移）。
    """

    published = (
        db.execute(
            select(RuleSetVersion).where(
                RuleSetVersion.tenant_id == tenant_id,
                RuleSetVersion.rule_set_id == rule_set_id,
                RuleSetVersion.source == BACKFILL_SOURCE,
                RuleSetVersion.status == "published",
            )
        )
        .scalars()
        .first()
    )
    plan = plan_legacy_v0_version(db, tenant_id=tenant_id, rule_set_id=rule_set_id)
    if published is None:
        return LegacyDriftReport(
            rule_set_id=rule_set_id,
            published_version_id=None,
            published_content_hash=None,
            expected_content_hash=plan.expected_content_hash,
            drifted=False,
            missing_rule_nos=(),
            extra_rule_nos=(),
        )

    published_rule_nos = _rule_nos_of_version(
        db, tenant_id=tenant_id, version_id=published.id
    )
    expected_rule_nos = {entry.rule_no for entry in plan.asts}
    return LegacyDriftReport(
        rule_set_id=rule_set_id,
        published_version_id=published.id,
        published_content_hash=published.content_hash,
        expected_content_hash=plan.expected_content_hash,
        drifted=published.content_hash != plan.expected_content_hash,
        missing_rule_nos=tuple(sorted(published_rule_nos - expected_rule_nos)),
        extra_rule_nos=tuple(sorted(expected_rule_nos - published_rule_nos)),
    )


__all__ = [
    "BACKFILL_TASK_ID",
    "BACKFILL_ACTOR",
    "BACKFILL_EXTRACTOR_VERSION",
    "SNAPSHOT_DIGEST_VERSION",
    "BACKFILL_SOURCE",
    "BACKFILL_IDENTITY_ORIGIN",
    "BACKFILL_REVISION_ORIGIN",
    "BACKFILL_ARTIFACT_SOURCE_TYPE",
    "BACKFILL_VERSION_LABEL",
    "BACKFILL_PROVENANCE_ORIGIN",
    "LEGACY_BACKFILL_NAMESPACE",
    "LEGACY_STRUCTURE_MAX_BYTES",
    "LEGACY_PROVENANCE_MAX_BYTES",
    "BACKFILL_STATES",
    "SKIP_REASONS",
    "BACKFILL_COUNT_KEYS",
    "REFERENCE_PROBES",
    "RuleProjectionFailure",
    "RuleSetSnapshot",
    "BackfillAst",
    "BackfillUnitPlan",
    "BackfillUnitResult",
    "BackfillBatchResult",
    "VersionReferenceReport",
    "BackfillDeletionReport",
    "LegacyDriftReport",
    "sanitize_legacy_blob",
    "strip_chain_of_thought_keys",
    "assert_backfill_vocabulary",
    "emit_failure_metric",
    "compute_snapshot_digest",
    "expected_version_content_hash",
    "project_rule_row",
    "plan_legacy_v0_version",
    "apply_legacy_v0_version",
    "find_legacy_versions",
    "find_version_references",
    "delete_backfill_version",
    "evaluate_legacy_drift",
]
