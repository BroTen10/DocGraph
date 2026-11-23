# -*- coding: utf-8 -*-
"""Task E7.2 / C1：阶段一——修正事件的**确定性候选聚类**（零 LLM、零写入、纯只读）。

**一句话**：人工只作业务决定（``correction_events`` 是不可变事实），本模块把"还没被
归属的事件"按**结构桶**（``cluster_key``）与**语义指纹组**整理成候选簇，交给阶段二
（:mod:`app.services.knowledge_candidate_service`）让 LLM 判同类/不同类并生成知识候选。

**两阶段的分工（Lead Q2 裁决，不得合并）**：

1. **阶段一（本模块，零 LLM）**：``cluster_key = "cl1|<scope>|<field>|<doc_type|*>|<check_category|*>"``
   ——**不含** ``before``/``after``、**不含** ``applicability``、**不含时间窗**。
   桶内再按 ``semantic_fingerprint`` 分**指纹组**：**同组 = 确定性同类 ⇒ 零调用**
   （只有"跨组的划分"才值得交 LLM）。
2. **阶段二（另一模块）**：一簇一次调用，输入 = 该桶**尚未归属**的事件 + 有交集的既有
   知识行，要求"**每个指纹组恰好放进一个类**"。

**为什么 ``applicability`` 不进桶键**：它在语义指纹里。若进桶键，"人**已**声明适用范围"
与"人**未**声明"的事件**永远不同簇** ⇒ LLM **无从生成 applicability**（那正是本任务的职责）。
``before``/``after`` 同理：进键会把"同一条知识的不同取值演进"切成互不相干的桶。
时间只用于**排序与预算**（进键会让键不稳定、幂等难做、把跨月复发切碎）。

**四条不变量（被 ``tests/test_correction_clustering.py`` 机械钉住）**：

1. **只读**：``plan_clusters`` 不写任何表（跑前跑后行数逐表不变）；
2. **已归属事件不进 plan**：``NOT EXISTS (SELECT 1 FROM correction_knowledge_events …)``
   —— 归属缺失就是"尚未泛化"，因此**下一轮自然重试**（幂等；``correction_events``
   **没有 status 列**，也**绝不加**：那是 DDL，且"事件被处理过"是派生事实而非事实本身）；
3. **触顶＝延后，不是丢失**：桶度超限 ⇒ **最旧优先窗口**（``windowed=True``）、
   桶数超限 ⇒ ``deferred_clusters``、扫描触顶 ⇒ ``events_scan_truncated``；
   全部计入 ``deferred_*`` 而 ``incomplete_reasons == ()``（真正丢失只可能来自
   "事件没有语义指纹"这类事实缺陷，单独登记）；
4. **最旧优先 ⇒ 每轮都有新事件被处理**（单调收敛、无饿死）：排序键恒为
   ``(occurred_at, id)`` 升序，窗口取**最旧**的 N 条。

**零新开关**：只读 ``learning.knowledge_promotion_v2_mode``（``MODE_KEYS`` 恒 10），
且**只从快照对象解析**（fail-closed：空快照 / 缺键 / 非法 / Kill Switch ⇒ ``off``）。

**领域中立（红线 1）**：本模块没有业务词表、没有关键词表，也**绝不**有
``scope/field/doc_type → kind`` 或 ``kind → 动作`` 的映射；桶键只由**事件自带的结构列**
拼出（AST 守卫 + 植入探针反证见测试）。
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import Session

from ..models import (
    CorrectionEvent,
    CorrectionKnowledge,
    CorrectionKnowledgeEvent,
)
from ..models.correction_knowledge import normalize_fingerprint_text
from . import review_version_pin

logger = logging.getLogger(__name__)

# ============================================================================
# 常量（版本 / 开关 / 结构预算 / 原因码）
# ============================================================================

#: 桶键版本钉（键的构成一变 ⇒ 必须发新版本：旧键下的知识行与新键不同源，不能混算）。
CLUSTER_KEY_VERSION: Final[str] = "cl1"

#: 桶键最大字符数（``correction_knowledge.cluster_key`` 是 ``varchar(64)``）。
MAX_CLUSTER_KEY_CHARS: Final[int] = 64

#: 复用的既有 mode 键（E0.3 的第十个开关之一；**绝不新增**开关）。
KNOWLEDGE_MODE_KEY: Final[str] = "learning.knowledge_promotion_v2_mode"

MODE_OFF: Final[str] = "off"
MODE_SHADOW: Final[str] = "shadow"
MODE_LIVE: Final[str] = "live"
KNOWLEDGE_MODES: Final[tuple[str, ...]] = (MODE_OFF, MODE_SHADOW, MODE_LIVE)

#: 一簇最多送多少条事件（**结构常量**，不是 KNOB）：超限＝最旧优先窗口 + ``windowed``。
MAX_CLUSTER_MEMBERS: Final[int] = 24

#: 一次运行最多处理多少个桶（其余进 ``deferred_clusters``）。
DEFAULT_MAX_CLUSTERS_PER_RUN: Final[int] = 12

#: 一簇最多渲染多少条既有知识行（**只影响提示词展示预算**，不丢事实：超出部分仍可被
#: 阶段二的"按 (cluster_key, kind, 种子指纹) 归并"逻辑命中）。
MAX_EXISTING_KNOWLEDGE: Final[int] = 8

#: 确定性原因码（进 plan / run summary；**不是** metric 原因码，不带业务语义）。
REASON_NO_UNCLUSTERED_EVENTS: Final[str] = "no_unclustered_events"
REASON_CLUSTERS_DEFERRED: Final[str] = "clusters_deferred"
REASON_CLUSTERS_WINDOWED: Final[str] = "clusters_windowed"
REASON_EVENTS_SCAN_TRUNCATED: Final[str] = "events_scan_truncated"
REASON_EVENT_FINGERPRINT_MISSING: Final[str] = "event_fingerprint_missing"

#: ``incomplete_reasons`` 只登记**真丢失**：事件没有语义指纹 ⇒ 永远分不进任何组。
INCOMPLETE_REASON_MISSING_FINGERPRINT: Final[str] = "clustering_event_missing_fingerprint"

CLUSTER_REASON_CODES: Final[tuple[str, ...]] = (
    REASON_NO_UNCLUSTERED_EVENTS,
    REASON_CLUSTERS_DEFERRED,
    REASON_CLUSTERS_WINDOWED,
    REASON_EVENTS_SCAN_TRUNCATED,
    REASON_EVENT_FINGERPRINT_MISSING,
)


# ============================================================================
# 数据类（全 ``frozen=True``：**不持有 ORM 对象**，防止调用方误改事实行）
# ============================================================================


@dataclass(frozen=True)
class ClusterMember:
    """一条尚未归属的修正事件（只带阶段二需要的事实；**不带 ORM 行**）。"""

    event_id: str
    scope: str
    field: str
    doc_type: str | None
    check_category: str | None
    applicability: str | None
    before: str
    after: str
    context: str | None
    human_rationale: str | None
    semantic_fingerprint: str
    subject_ref: Mapping[str, Any] = field(default_factory=dict)
    evidence_refs: tuple[Any, ...] = ()
    rule_set_id: str | None = None
    occurred_at: datetime | None = None

    @property
    def sort_key(self) -> tuple[float, str]:
        """**最旧优先**的稳定排序键（时间缺失时退化为 id，绝不抛）。"""

        stamp = self.occurred_at.timestamp() if self.occurred_at else 0.0
        return (stamp, self.event_id)


@dataclass(frozen=True)
class MemberGroup:
    """同一 ``semantic_fingerprint`` 的成员集合 = **确定性同类**（阶段二零调用）。"""

    group_id: str
    semantic_fingerprint: str
    members: tuple[ClusterMember, ...]

    @property
    def member_count(self) -> int:
        return len(self.members)

    def as_payload(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "semantic_fingerprint": self.semantic_fingerprint,
            "member_count": self.member_count,
            "event_ids": [member.event_id for member in self.members],
        }


@dataclass(frozen=True)
class ExistingKnowledge:
    """与本簇有交集的既有知识行（**只读投影**，供阶段二判断"是否已有同类知识"）。"""

    knowledge_id: str
    status: str
    knowledge_kind: str | None
    cluster_key: str | None
    semantic_fingerprint: str | None
    applicability: str | None
    statement: str | None
    recurrence_count: int
    member_count: int

    def as_payload(self) -> dict[str, Any]:
        return {
            "knowledge_id": self.knowledge_id,
            "status": self.status,
            "knowledge_kind": self.knowledge_kind,
            "semantic_fingerprint": self.semantic_fingerprint,
            "applicability": self.applicability,
            "statement": self.statement,
            "recurrence_count": self.recurrence_count,
            "member_count": self.member_count,
        }


@dataclass(frozen=True)
class CandidateCluster:
    """一个候选簇 = 一个结构桶的**最旧优先窗口** + 指纹组 + 既有知识行。"""

    cluster_key: str
    groups: tuple[MemberGroup, ...] = ()
    members: tuple[ClusterMember, ...] = ()
    existing: tuple[ExistingKnowledge, ...] = ()
    #: 桶度超限（本桶还有更晚的事件没进窗口）⇒ **延后**，不是丢弃
    windowed: bool = False
    #: 本桶因窗口而未纳入的事件数（精确值）
    deferred_members: int = 0

    @property
    def member_count(self) -> int:
        return len(self.members)

    @property
    def group_count(self) -> int:
        return len(self.groups)

    @property
    def group_ids(self) -> tuple[str, ...]:
        return tuple(group.group_id for group in self.groups)

    def as_dict(self) -> dict[str, Any]:
        return {
            "cluster_key": self.cluster_key,
            "member_count": self.member_count,
            "group_count": self.group_count,
            "windowed": self.windowed,
            "deferred_members": self.deferred_members,
            "existing_knowledge": len(self.existing),
            "groups": [
                {"group_id": group.group_id, "member_count": group.member_count}
                for group in self.groups
            ],
        }


@dataclass(frozen=True)
class ClusterPlan:
    """一次阶段一计划的完整结果（含全部"延后"事实与 incomplete 判定）。"""

    tenant_id: str
    clusters: tuple[CandidateCluster, ...] = ()
    #: 未被归属的事件总数（**精确**，含未扫描到的）
    events_unassigned: int = 0
    #: 本次实际扫描的事件数（≤ ``max_clusters × max_members``）
    events_scanned: int = 0
    #: 扫描到的桶里没进计划的桶数
    deferred_clusters: int = 0
    #: 因桶数/桶度/扫描上限而未进计划的事件数（**延后** ⇒ 下一轮最旧优先重试）。
    #: **不含**"无指纹"事件（``unreadable_event_ids``）：那些永远无法分组，属真丢失 ⇒ incomplete。
    deferred_members: int = 0
    #: 扫描到的事件里没有语义指纹的（真缺陷 ⇒ incomplete）
    unreadable_event_ids: tuple[str, ...] = ()
    reason_codes: tuple[str, ...] = ()
    cluster_key_version: str = CLUSTER_KEY_VERSION

    @property
    def groups_total(self) -> int:
        return sum(cluster.group_count for cluster in self.clusters)

    @property
    def members_included(self) -> int:
        return sum(cluster.member_count for cluster in self.clusters)

    @property
    def windowed_clusters(self) -> int:
        return sum(1 for cluster in self.clusters if cluster.windowed)

    @property
    def incomplete_reasons(self) -> tuple[str, ...]:
        """**只有真丢失才算 incomplete**：触顶一律是延后（Q2c 不变量 ③）。"""

        if self.unreadable_event_ids:
            return (INCOMPLETE_REASON_MISSING_FINGERPRINT,)
        return ()

    @property
    def incomplete(self) -> bool:
        return bool(self.incomplete_reasons)

    def cluster(self, cluster_key: str) -> CandidateCluster | None:
        for item in self.clusters:
            if item.cluster_key == cluster_key:
                return item
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "cluster_key_version": self.cluster_key_version,
            "events_unassigned": self.events_unassigned,
            "events_scanned": self.events_scanned,
            "clusters_planned": len(self.clusters),
            "deferred_clusters": self.deferred_clusters,
            "deferred_members": self.deferred_members,
            "windowed_clusters": self.windowed_clusters,
            "groups_total": self.groups_total,
            "members_included": self.members_included,
            "unreadable_events": len(self.unreadable_event_ids),
            "reason_codes": list(self.reason_codes),
            "incomplete_reasons": list(self.incomplete_reasons),
            "clusters": [cluster.as_dict() for cluster in self.clusters],
        }


# ============================================================================
# 模式解析（只读快照；fail-closed）
# ============================================================================


def resolve_knowledge_mode(flags_snapshot: Any) -> str:
    """从**运行快照**解析知识聚合模式（运行期绝不重新读设置）。

    接受两种形状（都只读，不改）：

    - ``Mapping``（``pipeline_snapshot`` / ``flags_payload`` 的产物）：走
      :func:`review_version_pin.stored_flags_view`（与 E3.3/E5.1 同一读法）；
    - ``PipelineFlagsSnapshot`` 一类对象：直接读 ``kill_switch`` / ``effective(key)``。

    fail-closed：``None`` / 空快照 / 缺键 / 非法值 / Kill Switch ⇒ ``off``
    （零调用、零写入；旧链路逐字节不变）。``canary`` 与 ``on`` 同为 ``live``。
    """

    if flags_snapshot is None:
        return MODE_OFF
    if isinstance(flags_snapshot, Mapping):
        view = review_version_pin.stored_flags_view(flags_snapshot)
        kill_switch = view.kill_switch
        effective = view.effective(KNOWLEDGE_MODE_KEY)
    elif hasattr(flags_snapshot, "effective"):
        kill_switch = bool(getattr(flags_snapshot, "kill_switch", False))
        try:
            effective = str(flags_snapshot.effective(KNOWLEDGE_MODE_KEY))
        except Exception:  # pragma: no cover - 快照形态异常一律按 off
            return MODE_OFF
    else:
        return MODE_OFF
    if kill_switch:
        return MODE_OFF
    if effective == MODE_SHADOW:
        return MODE_SHADOW
    if effective in ("on", "canary"):
        return MODE_LIVE
    return MODE_OFF


# ============================================================================
# 桶键（结构化 + 版本化；**绝不含 applicability / before / after / 时间**）
# ============================================================================


def cluster_key_for(
    *,
    scope: Any,
    field: Any,
    doc_type: Any = None,
    check_category: Any = None,
) -> str:
    """结构桶键：``cl1|<scope>|<field>|<doc_type|*>|<check_category|*>``。

    归一化沿用 E7.1 的**同一份实现**（NFKC + 折叠空白，**不 casefold**）；
    NULL / 空串一律记 ``*``（"人未声明"是一个**事实**，不是缺失的键）。
    键超长（> 64 字符列宽）时退化为**版本化摘要键**：仍然确定性、仍然结构化可分。
    """

    parts = (
        normalize_fingerprint_text(scope) or "*",
        normalize_fingerprint_text(field) or "*",
        normalize_fingerprint_text(doc_type) or "*",
        normalize_fingerprint_text(check_category) or "*",
    )
    key = "|".join((CLUSTER_KEY_VERSION, *parts))
    if len(key) <= MAX_CLUSTER_KEY_CHARS:
        return key
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
    return f"{CLUSTER_KEY_VERSION}|h|{digest}"


# ============================================================================
# 阶段一：只读计划
# ============================================================================


def _member_of(row: CorrectionEvent) -> ClusterMember:
    return ClusterMember(
        event_id=str(row.id),
        scope=str(row.scope or ""),
        field=str(row.field or ""),
        doc_type=row.doc_type,
        check_category=row.check_category,
        applicability=row.applicability,
        before=str(row.before or ""),
        after=str(row.after or ""),
        context=row.context,
        human_rationale=row.human_rationale,
        semantic_fingerprint=normalize_fingerprint_text(row.semantic_fingerprint),
        subject_ref=dict(row.subject_ref or {}),
        evidence_refs=tuple(row.evidence_refs or ()),
        rule_set_id=str(row.rule_set_id) if row.rule_set_id else None,
        occurred_at=row.occurred_at,
    )


def _groups_of(members: tuple[ClusterMember, ...]) -> tuple[MemberGroup, ...]:
    """按 ``semantic_fingerprint`` 分指纹组（**同组 = 确定性同类**）。

    ``group_id`` 由**确定性顺序**编号（组内最旧成员在前）：同一批输入必得同一组号
    ⇒ 提示词里出现的成员与真的送出去的成员**逐字对应**，可对账。
    """

    buckets: dict[str, list[ClusterMember]] = {}
    order: list[str] = []
    for member in members:
        fingerprint = member.semantic_fingerprint
        if fingerprint not in buckets:
            buckets[fingerprint] = []
            order.append(fingerprint)
        buckets[fingerprint].append(member)
    groups: list[MemberGroup] = []
    for index, fingerprint in enumerate(order, start=1):
        groups.append(
            MemberGroup(
                group_id=f"g{index:02d}",
                semantic_fingerprint=fingerprint,
                members=tuple(buckets[fingerprint]),
            )
        )
    return tuple(groups)


def _existing_knowledge(
    db: Session,
    tenant_id: uuid.UUID,
    cluster_key: str,
    fingerprints: tuple[str, ...],
) -> tuple[ExistingKnowledge, ...]:
    """与本桶**有交集**的既有知识行：同 ``cluster_key`` 或同 ``semantic_fingerprint``。"""

    conditions = [CorrectionKnowledge.cluster_key == cluster_key]
    if fingerprints:
        conditions.append(CorrectionKnowledge.semantic_fingerprint.in_(fingerprints))
    rows = (
        db.execute(
            select(CorrectionKnowledge)
            .where(CorrectionKnowledge.tenant_id == tenant_id, or_(*conditions))
            .order_by(
                CorrectionKnowledge.created_at.asc(), CorrectionKnowledge.id.asc()
            )
            .limit(MAX_EXISTING_KNOWLEDGE)
        )
        .scalars()
        .all()
    )
    return tuple(
        ExistingKnowledge(
            knowledge_id=str(row.id),
            status=str(row.status or ""),
            knowledge_kind=row.knowledge_kind,
            cluster_key=row.cluster_key,
            semantic_fingerprint=row.semantic_fingerprint,
            applicability=row.applicability,
            statement=row.statement,
            recurrence_count=int(row.recurrence_count or 0),
            member_count=int(row.member_count or 0),
        )
        for row in rows
    )


def _unassigned_condition() -> Any:
    """``NOT EXISTS``：该事件**还没有被任何知识行归属**（= 尚未泛化）。

    E7.1 的 ``correction_events`` **没有 status 列**（也绝不加）："待处理"不是事件的
    状态，而是"归属行缺失"这一**派生事实**。因此本条件天然幂等 —— 泛化失败什么都不写，
    下一轮自然重试。
    """

    return ~exists().where(
        CorrectionKnowledgeEvent.tenant_id == CorrectionEvent.tenant_id,
        CorrectionKnowledgeEvent.event_id == CorrectionEvent.id,
    )


def plan_clusters(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    max_clusters: int = DEFAULT_MAX_CLUSTERS_PER_RUN,
    max_members: int = MAX_CLUSTER_MEMBERS,
) -> ClusterPlan:
    """阶段一：把"尚未归属"的事件整理成候选簇（**纯只读**）。

    排序恒为 ``(occurred_at, id)`` 升序 ⇒ **最旧优先**：
    桶度超限取最旧窗口、桶数超限取最旧桶，因此每轮都有新事件被处理（单调收敛、无饿死）。
    所有触顶都记进 ``deferred_*``（延后），``incomplete_reasons`` 只登记真丢失。
    """

    cluster_budget = max(0, int(max_clusters))
    member_budget = max(1, int(max_members))
    base_conditions = (
        CorrectionEvent.tenant_id == tenant_id,
        _unassigned_condition(),
    )
    total = int(
        db.execute(
            select(func.count()).select_from(CorrectionEvent).where(*base_conditions)
        ).scalar_one()
    )
    scan_limit = cluster_budget * member_budget
    rows: list[CorrectionEvent] = []
    if scan_limit > 0:
        rows = list(
            db.execute(
                select(CorrectionEvent)
                .where(*base_conditions)
                .order_by(CorrectionEvent.occurred_at.asc(), CorrectionEvent.id.asc())
                .limit(scan_limit)
            )
            .scalars()
            .all()
        )

    buckets: dict[str, list[ClusterMember]] = {}
    order: list[str] = []
    unreadable: list[str] = []
    for row in rows:
        member = _member_of(row)
        if not member.semantic_fingerprint:
            # 没有语义指纹 ⇒ 分不进任何组（真缺陷，不是触顶）
            unreadable.append(member.event_id)
            continue
        key = cluster_key_for(
            scope=member.scope,
            field=member.field,
            doc_type=member.doc_type,
            check_category=member.check_category,
        )
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(member)

    included_keys = order[:cluster_budget]
    clusters: list[CandidateCluster] = []
    for key in included_keys:
        members = buckets[key]
        window = tuple(members[:member_budget])
        groups = _groups_of(window)
        fingerprints = tuple(group.semantic_fingerprint for group in groups)
        clusters.append(
            CandidateCluster(
                cluster_key=key,
                groups=groups,
                members=window,
                existing=_existing_knowledge(db, tenant_id, key, fingerprints),
                windowed=len(members) > member_budget,
                deferred_members=max(0, len(members) - len(window)),
            )
        )

    deferred_clusters = max(0, len(order) - len(included_keys))
    members_included = sum(cluster.member_count for cluster in clusters)
    # **延后 = 下一轮最旧优先重试的事件数**：`total` 里的"无指纹"事件**永不重试**
    # （它们是数据缺陷，进 incomplete 而不是进 deferred），必须扣掉，
    # 否则 `deferred_members` 会把"永远处理不了"算成"以后会处理"。
    deferred_members = max(0, total - members_included - len(unreadable))

    reason_codes: list[str] = []
    if total == 0:
        reason_codes.append(REASON_NO_UNCLUSTERED_EVENTS)
    else:
        if deferred_clusters > 0:
            reason_codes.append(REASON_CLUSTERS_DEFERRED)
        if any(cluster.windowed for cluster in clusters):
            reason_codes.append(REASON_CLUSTERS_WINDOWED)
        if total > len(rows):
            reason_codes.append(REASON_EVENTS_SCAN_TRUNCATED)
    if unreadable:
        reason_codes.append(REASON_EVENT_FINGERPRINT_MISSING)

    return ClusterPlan(
        tenant_id=str(tenant_id),
        clusters=tuple(clusters),
        events_unassigned=total,
        events_scanned=len(rows),
        deferred_clusters=deferred_clusters,
        deferred_members=deferred_members,
        unreadable_event_ids=tuple(unreadable),
        reason_codes=tuple(reason_codes),
    )


__all__ = [
    "CLUSTER_KEY_VERSION",
    "CLUSTER_REASON_CODES",
    "DEFAULT_MAX_CLUSTERS_PER_RUN",
    "INCOMPLETE_REASON_MISSING_FINGERPRINT",
    "KNOWLEDGE_MODES",
    "KNOWLEDGE_MODE_KEY",
    "MAX_CLUSTER_KEY_CHARS",
    "MAX_CLUSTER_MEMBERS",
    "MAX_EXISTING_KNOWLEDGE",
    "MODE_LIVE",
    "MODE_OFF",
    "MODE_SHADOW",
    "CandidateCluster",
    "ClusterMember",
    "ClusterPlan",
    "ExistingKnowledge",
    "MemberGroup",
    "cluster_key_for",
    "plan_clusters",
    "resolve_knowledge_mode",
]
