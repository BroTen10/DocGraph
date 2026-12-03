# -*- coding: utf-8 -*-
"""版本化图谱：投影台账、active 解析、可重建与 reconcile（Task E3.2 / C1–C4）。

**一句话**：图谱由 ``RuleSetVersion`` 唯一确定；投影是**可重放**的纯函数搬运，
读侧按开关四态选图、**永不抛 500**，写侧只有投影 / reconcile 能碰 V2 图。

四个职责（分开写、分开测）：

1. **台账**（:class:`~app.models.graph_projection.RuleGraphProjection`）：记录
   "某版本 × 某投影器版本"的最后一次投影尝试终态。它不是 active 指针——active
   version 已由 ``uq_rule_set_versions_published`` 唯一确定，active graph 由
   :func:`app.services.rule_graph_projector.graph_id_for_version` **纯函数**派生。
2. **解析**（:func:`resolve_active_graph` / :func:`resolve_version_graph`）：把
   "读哪张图"变成一个**不抛异常**的函数，返回 :class:`GraphResolution`（含
   ``fallback`` 与 ``reason_code``）。
3. **可重建**（:func:`expected_projection_for_version` / :func:`graph_digest_from_neo4j`
   / :func:`reconcile_version_graph`）：从 DB 事实重放投影，与 Neo4j 现状做**同一
   digest 实现**的等式比较；dry-run 只报告，修复只做 MERGE + 精确删多余项。
4. **清理**（:func:`purge_rule_set_graphs` / :func:`prune_projections`）：
   规则集整体删除时 V2 图必须一并清（否则永久孤儿）；历史回收**默认 keep_all**，
   published 与最近 N 版永不可删（真实回收登记 E8）。

**读侧四态**（Q9 / R3）：``rules.publish_v2_mode`` **先于** ``graph.projection_v2_mode``；
off / shadow ⇒ legacy；canary 的稳定分桶已由 ``settings_service`` 归一进 ``effective``
（命中 ⇒ on）；kill switch ⇒ 全 off ⇒ legacy。**只读** ``flags.effective(...)``
（E0.3 的 AST 守卫禁止直读设置）。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from ..models import (
    RuleGraphProjection,
    RuleSetVersion,
    RuleSnapshot,
)
from . import rule_graph_projector as projector
from .settings_service import get_pipeline_flags

logger = logging.getLogger(__name__)

#: 发布写入口开关（R3：读侧**先**判它——没有 published 版本就没有版本图可读）。
PUBLISH_MODE_KEY = "rules.publish_v2_mode"
#: 图谱投影开关（Q9 四态；写侧不分档，读侧分档）。
PROJECTION_MODE_KEY = "graph.projection_v2_mode"

#: 读侧形态（``resolve_read_mode`` 的产物）。
READ_MODE_LEGACY = "legacy"
READ_MODE_VERSION = "version"

#: 解析来源状态（``GraphResolution.status``）。
STATUS_LEGACY = "legacy"
STATUS_UNAVAILABLE = "unavailable"

#: 原因码（机读，48 字符以内；读侧回退时原样透出）。
REASON_NO_PUBLISHED_VERSION = "no_published_version"
REASON_PUBLISH_MODE_OFF = "publish_v2_mode_off"
REASON_KILL_SWITCH = "kill_switch"
REASON_PROJECTION_NOT_READY = "active_projection_not_ready"
REASON_NO_COMPAT_EDGES = "versioned_graph_no_compat_edges"
REASON_PROJECTION_MISSING = "projection_missing"
REASON_RESOLUTION_FAILED = "resolution_failed"
REASON_READ_FAILED = "read_failed"
REASON_NO_LEGACY_GRAPH = "no_legacy_graph"

#: reconcile 判据（Q3）的机读名。
#:
#: **四条判据不是四个独立维度**（审查澄清，E3.3/E3.4 别误读）：
#: ``counts_equal`` 是 ``digest_equal`` 的严格弱化——节点/边多重集大小不同 ⇒ 摘要必然不同，
#: 因此"counts 失败而 digest 通过"不可能发生；``ledger_projected`` 是**写侧事实**
#: （台账行终态 + 无缺失/多余项），与图侧三条独立，**故意不进** :data:`KEY_GRAPH_CONSISTENT`。
CHECK_DIGEST = "digest_equal"
CHECK_COUNTS = "counts_equal"
CHECK_PLAN_SET_HASH = "plan_set_hash_equal"
CHECK_LEDGER = "ledger_projected"

#: ``graph_consistent`` 的键：**只涵盖图侧三条**（digest / counts / plan_set_hash），
#: 台账判据见 ``checks.ledger_projected``（写侧事实，图侧一致也不代表台账行是 projected）。
KEY_GRAPH_CONSISTENT = "graph_consistent"
KEY_LEDGER_PROJECTED = "ledger_projected"

#: 默认"最近 N 版不回收"（E8 真实回收时的下界；本轮的 prune 默认 keep_all）。
DEFAULT_PRUNE_KEEP_LAST = 3


# ============================================================================
# 输出结构
# ============================================================================


@dataclass(frozen=True)
class GraphResolution:
    """一次"读哪张图"的解析结果（Q2c 的字段顺序；E3.3 只消费不重解析）。

    - ``version_id`` 是**被问到的**版本（active 或指定版本）；``graph_id`` 是**实际要读**的图；
    - ``projection_id`` / ``served_version_id`` 是**实际服务**的那一行台账（回退时不同于被问版本）；
    - ``status`` 是**被问版本**的投影状态（``legacy`` / ``projected`` / ``failed`` /
      ``skipped`` / ``missing`` / ``unavailable``）；
    - ``fallback=True`` 表示"没有用被问版本自己的成功投影"（读侧必须能看出这一点）；
    - ``reason_code`` 机读；读侧失败一律回退 legacy 并带上原因码，**绝不抛**。
    """

    graph_id: str | None
    version_id: str | None
    projection_id: str | None
    status: str
    fallback: bool
    reason_code: str | None
    node_count: int = 0
    edge_count: int = 0
    compat_edge_count: int = 0
    plan_count: int = 0
    served_version_id: str | None = None
    read_mode: str = READ_MODE_LEGACY
    rule_set_id: str | None = None
    tenant_id: str | None = None

    @property
    def usable(self) -> bool:
        return bool(self.graph_id)

    def as_payload(self) -> dict[str, Any]:
        return {
            "graph_id": self.graph_id,
            "version_id": self.version_id,
            "served_version_id": self.served_version_id,
            "projection_id": self.projection_id,
            "status": self.status,
            "fallback": bool(self.fallback),
            "reason_code": self.reason_code,
            "read_mode": self.read_mode,
            "node_count": int(self.node_count),
            "edge_count": int(self.edge_count),
            "compat_edge_count": int(self.compat_edge_count),
            "plan_count": int(self.plan_count),
        }


@dataclass(frozen=True)
class GraphOwner:
    """按 graph_id 反查归属（读端点用它证明"这张图属于该租户"）。

    V2 图今天对所有读端点 404 的根因是"只认 ``rule_snapshots``"；这里把投影台账
    并进同一条解析路径，``read_only=True`` 让上层知道**它不可编辑**。
    """

    graph_id: str
    tenant_id: str
    rule_set_id: str
    kind: str  # "version" | "legacy"
    version_id: str | None = None
    projection_id: str | None = None
    status: str = ""
    read_only: bool = False


@dataclass(frozen=True)
class VersionProjectionFacts:
    """一个版本的"应有投影"（从 DB 事实重放；零外部 I/O）。"""

    version_id: str
    rule_set_id: str
    tenant_id: str
    content_hash: str
    schema_version: str
    projector_version: str
    graph_id: str
    fingerprint: str
    entries: tuple[projector.PlanRef, ...]
    projection: projector.GraphProjection | None
    stored_plan_set_hash: str | None
    recomputed_plan_set_hash: str | None
    plan_set_hash_matches: bool
    stats_present: bool
    warnings: tuple[str, ...] = ()

    @property
    def expected_digest(self) -> str:
        return projector.projection_digest(self.projection) if self.projection else ""

    @property
    def node_count(self) -> int:
        return len(self.projection.nodes) if self.projection else 0

    @property
    def edge_count(self) -> int:
        return len(self.projection.edges) if self.projection else 0

    @property
    def compat_edge_count(self) -> int:
        return self.projection.compat_edge_count if self.projection else 0

    @property
    def plan_count(self) -> int:
        return self.projection.plan_count if self.projection else 0


# ============================================================================
# 开关：读侧形态（Q9 / R3）
# ============================================================================


def resolve_read_mode(flags: Any) -> tuple[str, str | None]:
    """开关快照 → ``(read_mode, reason_code)``（**只**读 ``flags.effective(...)``）。

    - ``rules.publish_v2_mode=off`` ⇒ legacy（R3：发布入口关着就必然没有新版本图；
      即便库里有历史 V2 行也不切读——"开关前置序"）；
    - ``graph.projection_v2_mode`` ∈ {off, shadow} ⇒ legacy（§1.3 的 off 是**读侧**定义）；
    - ``on``（含 canary 命中，已由 ``settings_service`` 归一）⇒ version。
    """

    if bool(getattr(flags, "kill_switch", False)):
        # 全局 Kill Switch：所有开关 effective=off ⇒ 回 legacy；原因码单列，
        # 否则运维只看到 publish_v2_mode_off 而看不出是"总闸"（词表仍在快照里，没直读设置）
        return READ_MODE_LEGACY, REASON_KILL_SWITCH
    publish_mode = str(flags.effective(PUBLISH_MODE_KEY))
    if publish_mode == "off":
        return READ_MODE_LEGACY, REASON_PUBLISH_MODE_OFF
    projection_mode = str(flags.effective(PROJECTION_MODE_KEY))
    if projection_mode == "on":
        return READ_MODE_VERSION, None
    return READ_MODE_LEGACY, f"projection_v2_mode_{projection_mode}"


# ============================================================================
# 台账：读取与就地更新（Q4）
# ============================================================================


def get_projection_row(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
    projector_version: str = projector.PROJECTOR_VERSION,
) -> RuleGraphProjection | None:
    """取"版本 × 投影器版本"的台账行（唯一索引保证至多一行）。"""

    return db.execute(
        select(RuleGraphProjection).where(
            RuleGraphProjection.tenant_id == tenant_id,
            RuleGraphProjection.rule_set_version_id == version_id,
            RuleGraphProjection.projector_version == projector_version,
        )
    ).scalar_one_or_none()


def latest_projected_row(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    exclude_version_id: uuid.UUID | None = None,
    projector_version: str | None = None,
) -> RuleGraphProjection | None:
    """同规则集**最近一次成功投影**（Q2：active 投影非 projected 时的回退目标）。"""

    stmt = (
        select(RuleGraphProjection)
        .where(
            RuleGraphProjection.tenant_id == tenant_id,
            RuleGraphProjection.rule_set_id == rule_set_id,
            RuleGraphProjection.status == "projected",
        )
        .order_by(RuleGraphProjection.updated_at.desc(), RuleGraphProjection.created_at.desc())
        .limit(1)
    )
    if exclude_version_id is not None:
        stmt = stmt.where(
            RuleGraphProjection.rule_set_version_id != exclude_version_id
        )
    if projector_version is not None:
        stmt = stmt.where(RuleGraphProjection.projector_version == projector_version)
    return db.execute(stmt).scalars().first()


def record_projection_outcome(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    version_id: uuid.UUID,
    graph_id: str,
    content_hash: str,
    status: str,
    projector_version: str = projector.PROJECTOR_VERSION,
    plan_set_hash: str | None = None,
    projection_hash: str | None = None,
    projection_fingerprint: str | None = None,
    node_count: int = 0,
    edge_count: int = 0,
    plan_count: int = 0,
    compat_edge_count: int = 0,
    reason_code: str | None = None,
    error: str | None = None,
    commit: bool = True,
) -> RuleGraphProjection:
    """写台账（``ON CONFLICT DO UPDATE``：**不新建行**，事实列就地更新，``attempt`` +1）。

    与 Q4 的"只更新 status/attempt/last_error/updated_at"相比，这里**同时**更新
    counts / hashes / reason_code：否则 ``failed → projected`` 的重试会留下一行
    "status=projected 但计数全 0"的**假事实**（读侧拿它当图事实用）。身份列
    （tenant / version / projector_version / rule_set_id / graph_id / created_at）不变。
    """

    values = {
        "id": uuid.uuid4(),
        "tenant_id": tenant_id,
        "rule_set_id": rule_set_id,
        "rule_set_version_id": version_id,
        "graph_id": graph_id,
        "projector_version": projector_version,
        "content_hash": content_hash,
        "plan_set_hash": plan_set_hash,
        "status": status,
        "projection_hash": projection_hash,
        "projection_fingerprint": projection_fingerprint,
        "node_count": int(node_count),
        "edge_count": int(edge_count),
        "plan_count": int(plan_count),
        "compat_edge_count": int(compat_edge_count),
        "reason_code": (str(reason_code)[:48] if reason_code else None),
        "last_error": (str(error)[:2000] if error else None),
        "attempt": 1,
    }
    stmt = pg_insert(RuleGraphProjection).values(**values)
    update_columns = {
        "status": stmt.excluded.status,
        "plan_set_hash": stmt.excluded.plan_set_hash,
        "projection_hash": stmt.excluded.projection_hash,
        "projection_fingerprint": stmt.excluded.projection_fingerprint,
        "node_count": stmt.excluded.node_count,
        "edge_count": stmt.excluded.edge_count,
        "plan_count": stmt.excluded.plan_count,
        "compat_edge_count": stmt.excluded.compat_edge_count,
        "reason_code": stmt.excluded.reason_code,
        "last_error": stmt.excluded.last_error,
        "attempt": RuleGraphProjection.attempt + 1,
        "updated_at": func.now(),
    }
    db.execute(
        stmt.on_conflict_do_update(
            index_elements=["tenant_id", "rule_set_version_id", "projector_version"],
            set_=update_columns,
        )
    )
    if commit:
        db.commit()
    else:
        db.flush()
    row = get_projection_row(
        db, tenant_id=tenant_id, version_id=version_id, projector_version=projector_version
    )
    if row is None:  # pragma: no cover - UPSERT 之后必然存在
        raise RuntimeError(
            f"投影台账 UPSERT 后未读到行: version={version_id} projector={projector_version}"
        )
    return row


# ============================================================================
# 事实：版本 → 应有投影（零外部 I/O；可重建的"期望侧"）
# ============================================================================


def _load_version(
    db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID
) -> RuleSetVersion | None:
    return db.execute(
        select(RuleSetVersion).where(
            RuleSetVersion.tenant_id == tenant_id,
            RuleSetVersion.id == version_id,
        )
    ).scalar_one_or_none()


class _FindingView:
    """计划体里的 Finding → ``plan_census`` 需要的最小视图（只暴露 ``reason_code``）。"""

    __slots__ = ("reason_code",)

    def __init__(self, reason_code: Any) -> None:
        self.reason_code = str(reason_code or "")


class _PlanRowView:
    """``rule_execution_plans`` 行 → ``plan_census`` 可消费的只读视图。

    为什么不重建 ``ExecutionPlan``：投影消费的是**库里冻结的计划事实**（E3.1 的
    "计划落库"正是为了让历史版本不随编译器代码漂移）。这里逐字复刻
    ``ExecutionPlan`` 参与 census 的派生口径（``root.walk()`` 的 primitive 直方图、
    ``findings[].reason_code``、行上的 ``plan_hash``），从而能机械复算
    ``stats['plan_set_hash']``。
    """

    __slots__ = ("plan_hash", "status", "planner", "node_count", "findings", "_body")

    def __init__(self, row: Any) -> None:
        body = row.plan if isinstance(row.plan, Mapping) else {}
        self._body = body
        self.plan_hash = str(row.plan_hash or "")
        self.status = str(row.status or "")
        self.planner = str(row.planner or "")
        nodes = self._walk(body.get("root"))
        self.node_count = len(nodes)
        findings = body.get("findings")
        self.findings = tuple(
            _FindingView(item.get("reason_code"))
            for item in (findings if isinstance(findings, Sequence) else ())
            if isinstance(item, Mapping)
        )

    @staticmethod
    def _walk(node: Any) -> list[Mapping[str, Any]]:
        if not isinstance(node, Mapping):
            return []
        out: list[Mapping[str, Any]] = [node]
        for child in node.get("children") or ():
            out.extend(_PlanRowView._walk(child))
        return out

    def primitive_histogram(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for node in self._walk(self._body.get("root")):
            primitive = node.get("primitive")
            if isinstance(primitive, str) and primitive:
                counts[primitive] = counts.get(primitive, 0) + 1
        return {key: counts[key] for key in sorted(counts)}


def _recomputed_plan_set_hash(rows: Sequence[Any]) -> str | None:
    """计划行 → ``plan_set_hash``（与发布侧 ``plan_census_payload`` 同一口径）。"""

    if not rows:
        return None
    from .rule_compiler import plan_census_payload

    views = [_PlanRowView(row) for row in rows]
    keys = [str(getattr(row, "rule_key", "")) for row in rows]
    return str(plan_census_payload(list(zip(keys, views)))["plan_set_hash"])


def plan_census_for_version(
    db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID
) -> dict[str, Any]:
    """版本的 plan-census（C6 / R10 的数据契约；E3.4 只做搬运）。

    响应形状（稳定键）::

        {
          "version_id": ..., "plan_total": n,
          "plan_set_hash_recomputed": ..., "plan_set_hash_stored": ...,
          "plan_set_hash_matches": bool,
          "census": {...},                     # 与发布侧同一 census 载荷
          "legacy_incompatible": [{"rule_key", "plan_hash", "reason", "detail"}...],
          "legacy_incompatible_total": n,
          "compat_edge_total": n,
        }

    ``legacy_incompatible`` 是 R10 要求的**显式不兼容清单**：计划在旧图谱引擎里
    **不可表达**（``legacy.legacy_expressible=false`` / ``operator_alias`` 缺失）的
    逐条事实，让 E3.4 能在门禁分母里**显式扣除**，而不是把"少审"藏起来。
    """

    from .rule_publish_service import plan_rows_for_version

    rows = plan_rows_for_version(db, tenant_id=tenant_id, version_id=version_id)
    views = [_PlanRowView(row) for row in rows]
    from .rule_compiler import plan_census_payload

    keys = [str(row.rule_key) for row in rows]
    payload = plan_census_payload(list(zip(keys, views)))
    incompatible: list[dict[str, Any]] = []
    compat_edge_total = 0
    for row, key in zip(rows, keys):
        compat = row.compat if isinstance(row.compat, Mapping) else {}
        edges = compat.get("legacy_edges") if isinstance(compat.get("legacy_edges"), list) else []
        compat_edge_total += len(edges)
        if not bool(compat.get("legacy_expressible")):
            skipped = compat.get("skipped") if isinstance(compat.get("skipped"), list) else []
            reason = "legacy_not_expressible"
            for item in skipped:
                if isinstance(item, Mapping) and item.get("reason"):
                    reason = str(item["reason"])
                    break
            incompatible.append(
                {
                    "rule_key": key,
                    "plan_hash": str(row.plan_hash or ""),
                    "status": str(row.status or ""),
                    "planner": str(row.planner or ""),
                    "reason": reason,
                }
            )
    version = _load_version(db, tenant_id=tenant_id, version_id=version_id)
    stored = None
    if version is not None and isinstance(version.stats, Mapping):
        stored = _text(version.stats.get("plan_set_hash"))
    recomputed = str(payload["plan_set_hash"])
    return {
        "version_id": str(version_id),
        "plan_total": len(rows),
        "plan_set_hash_recomputed": recomputed,
        "plan_set_hash_stored": stored,
        "plan_set_hash_matches": bool(stored) and stored == recomputed,
        "census": payload,
        "legacy_incompatible": incompatible,
        "legacy_incompatible_total": len(incompatible),
        "compat_edge_total": compat_edge_total,
    }


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def expected_projection_for_version(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
    projector_version: str = projector.PROJECTOR_VERSION,
) -> VersionProjectionFacts:
    """从 DB 事实重放"这个版本应该长成什么样"（零外部 I/O；可重建的期望侧）。

    投影器是**纯函数**，因此这里的产物与发布时 post-commit 写进 Neo4j 的产物
    必然逐字段相同——这正是"从数据库完整版本可重建相同图"的机械根据。
    """

    from .rule_publish_service import plan_refs_for_version, plan_rows_for_version

    version = _load_version(db, tenant_id=tenant_id, version_id=version_id)
    if version is None:
        raise LookupError(f"版本不存在: {version_id}")
    projector_version = projector_version or projector.PROJECTOR_VERSION
    graph_id = projector.graph_id_for_version(
        version.id,
        content_hash=version.content_hash,
        projector_version=projector_version,
    )
    entries = plan_refs_for_version(db, tenant_id=tenant_id, version_id=version.id)
    rows = plan_rows_for_version(db, tenant_id=tenant_id, version_id=version.id)
    stats = version.stats if isinstance(version.stats, Mapping) else {}
    stored_hash = _text(stats.get("plan_set_hash"))
    recomputed_hash = _recomputed_plan_set_hash(rows)
    warnings: list[str] = []
    if stored_hash and recomputed_hash and stored_hash != recomputed_hash:
        warnings.append("plan_set_hash_mismatch")
    if not stored_hash:
        warnings.append("plan_set_hash_missing")
    projection = (
        projector.project_plan_set(
            graph_id=graph_id,
            tenant_id=tenant_id,
            entries=list(entries),
            version_id=version.id,
            schema_version=version.schema_version,
        )
        if entries
        else None
    )
    return VersionProjectionFacts(
        version_id=str(version.id),
        rule_set_id=str(version.rule_set_id),
        tenant_id=str(tenant_id),
        content_hash=str(version.content_hash),
        schema_version=str(version.schema_version or ""),
        projector_version=projector_version,
        graph_id=graph_id,
        fingerprint=projector.projection_fingerprint(
            version_id=version.id,
            content_hash=version.content_hash,
            plan_set_hash=stored_hash or recomputed_hash,
            projector_version=projector_version,
        ),
        entries=entries,
        projection=projection,
        stored_plan_set_hash=stored_hash,
        recomputed_plan_set_hash=recomputed_hash,
        plan_set_hash_matches=bool(stored_hash) and stored_hash == recomputed_hash,
        stats_present=bool(stats.get("plan_census")),
        warnings=tuple(sorted(warnings)),
    )


# ============================================================================
# 投影（post-commit；先锁后建）
# ============================================================================


def project_version_post_commit(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
    client: Any = None,
    projector_version: str = projector.PROJECTOR_VERSION,
    commit: bool = True,
) -> dict[str, Any]:
    """投影一个版本并落台账（**提交之后**调用；失败只落 ``failed``，绝不抛）。

    Q4 的"先锁后建"：``pg_advisory_xact_lock(hashtextextended(graph_id, 0))``
    在**当前事务**内串行化同一 graph_id 的并发构建（不同版本/不同投影器互不阻塞）。
    锁随本次 ``commit`` 释放；外部 I/O（Neo4j）在锁内完成，保证"检查-写入"不可交错。
    """

    try:
        version = _load_version(db, tenant_id=tenant_id, version_id=version_id)
        if version is None:
            return {
                "status": "failed",
                "reason_code": "version_not_found",
                "graph_id": None,
            }
        graph_id = projector.graph_id_for_version(
            version.id,
            content_hash=version.content_hash,
            projector_version=projector_version,
        )
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:graph_id, 0))"),
            {"graph_id": graph_id},
        )
        facts = expected_projection_for_version(
            db, tenant_id=tenant_id, version_id=version.id, projector_version=projector_version
        )
        if client is None:
            from ..neo4j_client import get_neo4j_client

            client = get_neo4j_client()
        outcome = projector.project_version_post_commit(
            version_id=version.id,
            tenant_id=tenant_id,
            entries=facts.entries,
            client=client,
            content_hash=version.content_hash,
            schema_version=version.schema_version,
            projector_version=projector_version,
            plan_set_hash=facts.stored_plan_set_hash or facts.recomputed_plan_set_hash,
            allow_v2_write=True,
        )
    except Exception as exc:  # noqa: BLE001 - 入口失败（含取客户端）也只落 failed
        logger.warning(
            "版本投影入口失败（只落台账，不影响发布结果）: version=%s", version_id, exc_info=True
        )
        db.rollback()
        row = record_projection_outcome(
            db,
            tenant_id=tenant_id,
            rule_set_id=_fallback_rule_set_id(db, tenant_id=tenant_id, version_id=version_id),
            version_id=version_id,
            graph_id=projector.graph_id_for_version(
                version_id, projector_version=projector_version
            ),
            content_hash="",
            status="failed",
            projector_version=projector_version,
            reason_code=type(exc).__name__,
            error=str(exc),
            commit=commit,
        )
        return _ledger_payload(row)

    row = record_projection_outcome(
        db,
        tenant_id=tenant_id,
        rule_set_id=facts.rule_set_id,
        version_id=version.id,
        graph_id=outcome.graph_id,
        content_hash=facts.content_hash,
        status=outcome.status,
        projector_version=projector_version,
        plan_set_hash=facts.stored_plan_set_hash or facts.recomputed_plan_set_hash,
        projection_hash=outcome.projection_hash or None,
        projection_fingerprint=outcome.projection_fingerprint or facts.fingerprint,
        node_count=outcome.node_count,
        edge_count=outcome.edge_count,
        plan_count=outcome.plan_count,
        compat_edge_count=outcome.compat_edge_count,
        reason_code=outcome.reason_code,
        error=outcome.error,
        commit=commit,
    )
    payload = _ledger_payload(row)
    payload["projection_digest"] = outcome.projection_digest or None
    return payload


def record_projection_failure(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
    reason_code: str,
    error: str | None = None,
    projector_version: str = projector.PROJECTOR_VERSION,
) -> dict[str, Any] | None:
    """best-effort 落一行 ``failed`` 台账（**入口前失败**也要留下终态事实）。

    为什么必须由调用方显式调（而不是在 :func:`project_version_post_commit` 里兜）：
    "取客户端"这类失败发生在进入投影函数**之前**，函数体永远不会执行 ⇒ 台账里没有行
    ⇒ 读侧把它当成"从未投影"（``projection_missing``）而不是"投影失败"，
    步骤④（失败保留上一 active）在这条路径上就不成立。这里尽最大努力补一行；
    连补行都失败（会话已坏 / 版本行被删）时返回 ``None`` 并只告警——绝不冒泡进发布链路。
    """

    try:
        version = _load_version(db, tenant_id=tenant_id, version_id=version_id)
        rule_set_id = version.rule_set_id if version is not None else _fallback_rule_set_id(
            db, tenant_id=tenant_id, version_id=version_id
        )
        content_hash = str(version.content_hash) if version is not None else ""
        row = record_projection_outcome(
            db,
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            version_id=version_id,
            graph_id=projector.graph_id_for_version(
                version_id,
                content_hash=content_hash or None,
                projector_version=projector_version,
            ),
            content_hash=content_hash,
            status="failed",
            projector_version=projector_version,
            reason_code=reason_code,
            error=error,
            commit=True,
        )
        return _ledger_payload(row)
    except Exception:  # noqa: BLE001 - 兜底失败绝不冒泡
        logger.warning(
            "补记投影失败台账失败（只告警）: version=%s reason=%s",
            version_id,
            reason_code,
            exc_info=True,
        )
        try:
            db.rollback()
        except Exception:  # pragma: no cover - 会话已坏
            pass
        return None


def _fallback_rule_set_id(
    db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID
) -> uuid.UUID:
    """入口失败时也要落行 ⇒ 尽最大努力取 rule_set_id（取不到就用租户占位）。"""

    try:
        version = _load_version(db, tenant_id=tenant_id, version_id=version_id)
        if version is not None:
            return version.rule_set_id
    except Exception:  # pragma: no cover - 会话已坏
        pass
    return tenant_id


def _ledger_payload(row: RuleGraphProjection) -> dict[str, Any]:
    return {
        "projection_id": str(row.id),
        "graph_id": row.graph_id,
        "status": row.status,
        "version_id": str(row.rule_set_version_id),
        "projector_version": row.projector_version,
        "node_count": int(row.node_count),
        "edge_count": int(row.edge_count),
        "plan_count": int(row.plan_count),
        "compat_edge_count": int(row.compat_edge_count),
        "plan_set_hash": row.plan_set_hash,
        "projection_hash": row.projection_hash,
        "projection_fingerprint": row.projection_fingerprint,
        "reason_code": row.reason_code,
        # 失败原因对客户端可见（E3.1 的 shadow_projection 契约里有 ``error``，不能丢）
        "error": row.last_error,
        "attempt": int(row.attempt),
    }


# ============================================================================
# 解析：版本图 / active 图（读侧**永不抛**）
# ============================================================================


def _legacy_graph_id(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID
) -> tuple[str | None, str | None]:
    """legacy 读路径：按 ``snapshot_time desc`` 取最近快照的 graph_id（既有行为）。"""

    snapshot = db.execute(
        select(RuleSnapshot)
        .where(
            RuleSnapshot.tenant_id == tenant_id,
            RuleSnapshot.rule_set_id == rule_set_id,
            RuleSnapshot.graph_id.isnot(None),
        )
        .order_by(RuleSnapshot.snapshot_time.desc())
        .limit(1)
    ).scalars().first()
    if snapshot is None or not snapshot.graph_id:
        return None, REASON_NO_LEGACY_GRAPH
    return str(snapshot.graph_id), None


def _legacy_resolution(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    reason_code: str | None,
    fallback: bool = False,
    read_mode: str = READ_MODE_LEGACY,
    status: str = STATUS_LEGACY,
    version_id: uuid.UUID | str | None = None,
) -> GraphResolution:
    """回退 legacy（**status 仍如实报告被问版本的投影状态**，别让 E3.3 看不出失败）。"""

    graph_id, legacy_reason = _legacy_graph_id(
        db, tenant_id=tenant_id, rule_set_id=rule_set_id
    )
    return GraphResolution(
        graph_id=graph_id,
        version_id=str(version_id) if version_id is not None else None,
        projection_id=None,
        status=status,
        fallback=fallback,
        reason_code=reason_code or legacy_reason,
        read_mode=read_mode,
        rule_set_id=str(rule_set_id),
        tenant_id=str(tenant_id),
    )


def active_published_version(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID
) -> RuleSetVersion | None:
    """规则集的 active 版本（每规则集唯一 published；Q2：不引入新指针表）。"""

    return db.execute(
        select(RuleSetVersion)
        .where(
            RuleSetVersion.tenant_id == tenant_id,
            RuleSetVersion.rule_set_id == rule_set_id,
            RuleSetVersion.status == "published",
        )
        .limit(1)
    ).scalars().first()


def resolve_version_graph(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
    rule_set_id: uuid.UUID | None = None,
    projector_version: str = projector.PROJECTOR_VERSION,
    read_mode: str = READ_MODE_VERSION,
) -> GraphResolution:
    """指定版本 → 可读图（Q2：active 行非 ``projected`` 时回退最近一次成功投影）。"""

    version = _load_version(db, tenant_id=tenant_id, version_id=version_id)
    if version is None:
        return GraphResolution(
            graph_id=None,
            version_id=str(version_id),
            projection_id=None,
            status="missing",
            fallback=True,
            reason_code=REASON_PROJECTION_MISSING,
            read_mode=read_mode,
            rule_set_id=str(rule_set_id) if rule_set_id else None,
            tenant_id=str(tenant_id),
        )
    set_id = version.rule_set_id
    row = get_projection_row(
        db, tenant_id=tenant_id, version_id=version.id, projector_version=projector_version
    )
    if row is None:
        # 版本存在但**从未投影过**：status 与"版本行不存在"同口径（missing），
        # 且必须带上被问的 version.id（否则 E3.3 分不清"问的是哪一版"）。
        return _legacy_resolution(
            db,
            tenant_id=tenant_id,
            rule_set_id=set_id,
            reason_code=REASON_PROJECTION_MISSING,
            fallback=True,
            read_mode=read_mode,
            status="missing",
            version_id=version.id,
        )
    if row.status == "projected":
        if int(row.compat_edge_count) <= 0 and int(row.plan_count) <= 0:
            # 既没有兼容边也没有版本执行计划才不可读。v0.6.1 的主路径由 plan 驱动，
            # 只有 plan 的新图不应仅因“旧消费者兼容边为 0”被降回 legacy。
            return _legacy_resolution(
                db,
                tenant_id=tenant_id,
                rule_set_id=set_id,
                reason_code=REASON_NO_COMPAT_EDGES,
                fallback=True,
                read_mode=read_mode,
            )
        return GraphResolution(
            graph_id=row.graph_id,
            version_id=str(version.id),
            projection_id=str(row.id),
            status="projected",
            fallback=False,
            reason_code=None,
            node_count=int(row.node_count),
            edge_count=int(row.edge_count),
            compat_edge_count=int(row.compat_edge_count),
            plan_count=int(row.plan_count),
            served_version_id=str(row.rule_set_version_id),
            read_mode=read_mode,
            rule_set_id=str(set_id),
            tenant_id=str(tenant_id),
        )
    # active（被问）版本的投影不是 projected ⇒ 回退同规则集**最近一次成功投影**
    fallback_row = latest_projected_row(
        db,
        tenant_id=tenant_id,
        rule_set_id=set_id,
        exclude_version_id=version.id,
        projector_version=projector_version,
    )
    reason = row.reason_code or REASON_PROJECTION_NOT_READY
    if fallback_row is None or (
        int(fallback_row.compat_edge_count) <= 0 and int(fallback_row.plan_count) <= 0
    ):
        return _legacy_resolution(
            db,
            tenant_id=tenant_id,
            rule_set_id=set_id,
            reason_code=(reason if fallback_row is None else REASON_NO_COMPAT_EDGES),
            fallback=True,
            read_mode=read_mode,
            status=str(row.status),
            version_id=version.id,
        )
    return GraphResolution(
        graph_id=fallback_row.graph_id,
        version_id=str(version.id),
        projection_id=str(fallback_row.id),
        status=str(row.status),
        fallback=True,
        reason_code=reason,
        node_count=int(fallback_row.node_count),
        edge_count=int(fallback_row.edge_count),
        compat_edge_count=int(fallback_row.compat_edge_count),
        plan_count=int(fallback_row.plan_count),
        served_version_id=str(fallback_row.rule_set_version_id),
        read_mode=read_mode,
        rule_set_id=str(set_id),
        tenant_id=str(tenant_id),
    )


def resolve_active_graph(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    *,
    flags: Any = None,
) -> GraphResolution:
    """active 版本的图（读侧入口；**永不抛**，失败一律回退 legacy + 原因码）。

    调用方（``graph_review_service`` / 读端点）只消费返回值：
    ``usable=False`` 时按"没有可用图"处理（审查链路回退旧逻辑，端点 404），
    而不是 500。
    """

    try:
        if flags is None:
            flags = get_pipeline_flags(db, tenant_id, rule_set_id=rule_set_id)
        mode, reason = resolve_read_mode(flags)
        if mode != READ_MODE_VERSION:
            return _legacy_resolution(
                db,
                tenant_id=tenant_id,
                rule_set_id=rule_set_id,
                reason_code=reason,
                read_mode=mode,
            )
        version = active_published_version(
            db, tenant_id=tenant_id, rule_set_id=rule_set_id
        )
        if version is None:
            return _legacy_resolution(
                db,
                tenant_id=tenant_id,
                rule_set_id=rule_set_id,
                reason_code=REASON_NO_PUBLISHED_VERSION,
                fallback=True,
                read_mode=mode,
            )
        return resolve_version_graph(
            db,
            tenant_id=tenant_id,
            version_id=version.id,
            rule_set_id=rule_set_id,
            read_mode=mode,
        )
    except Exception:  # noqa: BLE001 - 读侧失败绝不抛 500
        logger.warning(
            "图谱读侧解析失败，回退 legacy（reason_code=%s）: rule_set=%s",
            REASON_RESOLUTION_FAILED,
            rule_set_id,
            exc_info=True,
        )
        try:
            return _legacy_resolution(
                db,
                tenant_id=tenant_id,
                rule_set_id=rule_set_id,
                reason_code=REASON_RESOLUTION_FAILED,
                fallback=True,
            )
        except Exception:  # noqa: BLE001 - 连 legacy 都读不到 ⇒ 明确"不可用"
            logger.warning("legacy 图解析也失败: rule_set=%s", rule_set_id, exc_info=True)
            return GraphResolution(
                graph_id=None,
                version_id=None,
                projection_id=None,
                status=STATUS_UNAVAILABLE,
                fallback=True,
                reason_code=REASON_READ_FAILED,
                rule_set_id=str(rule_set_id),
                tenant_id=str(tenant_id),
            )


def resolve_graph_owner(
    db: Session, tenant_id: uuid.UUID, graph_id: str
) -> GraphOwner | None:
    """graph_id → 归属（V2 台账优先，其次 legacy 快照）；查不到返回 ``None``。

    这是"graph_id 本身不授权"的既有纪律（``resolve_snapshot_for_graph``）在 V2 上的
    延伸：读端点必须先在 PG 里证明这张图属于本租户。
    """

    row = db.execute(
        select(RuleGraphProjection).where(
            RuleGraphProjection.tenant_id == tenant_id,
            RuleGraphProjection.graph_id == graph_id,
        )
    ).scalars().first()
    if row is not None:
        return GraphOwner(
            graph_id=str(row.graph_id),
            tenant_id=str(row.tenant_id),
            rule_set_id=str(row.rule_set_id),
            kind="version",
            version_id=str(row.rule_set_version_id),
            projection_id=str(row.id),
            status=str(row.status),
            read_only=True,
        )
    snapshot = db.execute(
        select(RuleSnapshot).where(
            RuleSnapshot.tenant_id == tenant_id,
            RuleSnapshot.graph_id == graph_id,
        )
    ).scalar_one_or_none()
    if snapshot is None:
        return None
    return GraphOwner(
        graph_id=str(snapshot.graph_id),
        tenant_id=str(snapshot.tenant_id),
        rule_set_id=str(snapshot.rule_set_id),
        kind="legacy",
        status="legacy",
        read_only=False,
    )


# ============================================================================
# 可重建：Neo4j 侧摘要与 reconcile（Q3）
# ============================================================================


def read_graph_rows(client: Any, *, graph_id: str, tenant_id: uuid.UUID) -> dict[str, Any]:
    """读 Neo4j 现状（节点 / 边），失败抛给调用方决定语义。"""

    return client.get_graph_data(graph_id, tenant_id)


def graph_digest_from_neo4j(
    client: Any, *, graph_id: str, tenant_id: uuid.UUID
) -> str:
    """Neo4j 现状 → 内容摘要（**与投影侧共用** ``projector.digest_graph``）。"""

    data = read_graph_rows(client, graph_id=graph_id, tenant_id=tenant_id)
    return projector.digest_graph(
        nodes=_neo4j_nodes(data), edges=_neo4j_edges(data)
    )


def _neo4j_nodes(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in data.get("nodes") or ():
        if not isinstance(row, Mapping):
            continue
        out.append(
            {
                "name": row.get("name"),
                "type": row.get("type"),
                "attributes": row.get("properties") or {},
            }
        )
    return out


def _neo4j_edges(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in data.get("edges") or ():
        if not isinstance(row, Mapping):
            continue
        out.append(
            {
                "source": row.get("source"),
                "target": row.get("target"),
                "type": row.get("type"),
                "attributes": row.get("properties") or {},
            }
        )
    return out


def _projection_node_keys(projection: projector.GraphProjection) -> set[str]:
    return {node.name for node in projection.nodes}


def _projection_node_types(projection: projector.GraphProjection) -> dict[str, str]:
    return {node.name: node.type for node in projection.nodes}


def _actual_node_keys(data: Mapping[str, Any]) -> set[str]:
    return {
        str(row.get("name"))
        for row in (data.get("nodes") or ())
        if isinstance(row, Mapping) and row.get("name") is not None
    }


def _edge_key(source: Any, rel_type: Any, target: Any, rule_id: Any) -> tuple[str, str, str, str]:
    return (str(source or ""), str(rel_type or ""), str(target or ""), str(rule_id or ""))


def _projection_edge_keys(
    projection: projector.GraphProjection,
) -> set[tuple[str, str, str, str]]:
    return {
        _edge_key(
            edge.source,
            edge.type,
            edge.target,
            edge.attributes.get("rule_id"),
        )
        for edge in projection.edges
    }


def _actual_edge_keys(data: Mapping[str, Any]) -> set[tuple[str, str, str, str]]:
    keys: set[tuple[str, str, str, str]] = set()
    for row in data.get("edges") or ():
        if not isinstance(row, Mapping):
            continue
        props = row.get("properties") or {}
        keys.add(
            _edge_key(
                row.get("source"),
                row.get("type"),
                row.get("target"),
                props.get("rule_id") if isinstance(props, Mapping) else None,
            )
        )
    return keys


def reconcile_version_graph(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
    client: Any = None,
    dry_run: bool = True,
    projector_version: str = projector.PROJECTOR_VERSION,
) -> dict[str, Any]:
    """版本图 reconcile：报告四judgement，``dry_run=False`` 时**只做重放修复**。

    判据（Q3 四条合取）：① digest 相等；② 节点/边计数相等；③ 与版本
    ``stats.plan_set_hash`` 相等（第④条"台账行 status=projected"在修复后由本次
    投影写入满足）。修复手段只有两种，**不接受任何外部属性**：

    - 期望侧 MERGE 重放（补缺失节点/边 / 纠正属性）；
    - 精确删除"多余"节点与"多余"边（``delete_relationship`` 带类型 + rule_id，
      不误伤同节点对的兄弟边）。

    为什么不用"清空重建"：清空会有一个空图窗口，且会抹掉"多余项"的证据；
    精确删除让 dry-run 报告与修复动作一一对应（可对账）。
    """

    facts = expected_projection_for_version(
        db, tenant_id=tenant_id, version_id=version_id, projector_version=projector_version
    )
    if client is None:
        from ..neo4j_client import get_neo4j_client

        client = get_neo4j_client()
    report: dict[str, Any] = {
        "version_id": facts.version_id,
        "graph_id": facts.graph_id,
        "projector_version": projector_version,
        "dry_run": bool(dry_run),
        "expected_digest": facts.expected_digest,
        "expected_node_count": facts.node_count,
        "expected_edge_count": facts.edge_count,
        "expected_plan_count": facts.plan_count,
        "expected_compat_edge_count": facts.compat_edge_count,
        "plan_set_hash_stored": facts.stored_plan_set_hash,
        "plan_set_hash_recomputed": facts.recomputed_plan_set_hash,
        "plan_set_hash_matches": facts.plan_set_hash_matches,
        "warnings": list(facts.warnings),
        "checks": {},
        "actual": {},
        "missing_nodes": [],
        "extra_nodes": [],
        "missing_edges": [],
        "extra_edges": [],
        "repaired": False,
        "reason_code": None,
        KEY_GRAPH_CONSISTENT: False,
        KEY_LEDGER_PROJECTED: False,
    }
    projection = facts.projection
    expected_nodes = _projection_node_keys(projection) if projection else set()
    expected_edges = _projection_edge_keys(projection) if projection else set()

    try:
        data = read_graph_rows(client, graph_id=facts.graph_id, tenant_id=tenant_id)
        actual_digest = projector.digest_graph(
            nodes=_neo4j_nodes(data), edges=_neo4j_edges(data)
        )
        actual_nodes = _actual_node_keys(data)
        actual_edges = _actual_edge_keys(data)
    except Exception as exc:  # noqa: BLE001 - 图不存在 / 不可达 ⇒ 现状为空（可重建的前提）
        logger.info(
            "reconcile 读取现状失败，按空图处理（可重建验证）: graph=%s err=%s",
            facts.graph_id,
            exc,
        )
        data = {"nodes": [], "edges": [], "node_count": 0, "edge_count": 0}
        actual_digest = projector.digest_graph(nodes=(), edges=())
        actual_nodes = set()
        actual_edges = set()

    missing_nodes = sorted(expected_nodes - actual_nodes)
    extra_nodes = sorted(actual_nodes - expected_nodes)
    missing_edges = sorted(expected_edges - actual_edges)
    extra_edges = sorted(actual_edges - expected_edges)

    checks = {
        CHECK_DIGEST: actual_digest == facts.expected_digest,
        CHECK_COUNTS: (
            len(actual_nodes) == len(expected_nodes)
            and len(actual_edges) == len(expected_edges)
        ),
        CHECK_PLAN_SET_HASH: bool(facts.plan_set_hash_matches),
        CHECK_LEDGER: False,
    }
    report["checks"] = checks
    report["actual"] = {
        "digest": actual_digest,
        "node_count": len(actual_nodes),
        "edge_count": len(actual_edges),
    }
    report["missing_nodes"] = missing_nodes
    report["extra_nodes"] = extra_nodes
    report["missing_edges"] = [list(key) for key in missing_edges]
    report["extra_edges"] = [list(key) for key in extra_edges]

    row = get_projection_row(
        db, tenant_id=tenant_id, version_id=version_id, projector_version=projector_version
    )
    checks[CHECK_LEDGER] = bool(row is not None and row.status == "projected" and not missing_nodes and not extra_nodes and not missing_edges and not extra_edges and checks[CHECK_DIGEST])
    if row is not None:
        report["ledger_status"] = row.status
        report["ledger_attempt"] = int(row.attempt)

    graph_consistent = bool(
        checks[CHECK_DIGEST] and checks[CHECK_COUNTS] and checks[CHECK_PLAN_SET_HASH]
    )
    # 名称即边界：**只**涵盖图侧三条；台账判据在 checks.ledger_projected 里单列
    report[KEY_GRAPH_CONSISTENT] = graph_consistent
    report[KEY_LEDGER_PROJECTED] = checks[CHECK_LEDGER]
    if not facts.plan_set_hash_matches:
        report["reason_code"] = "plan_set_hash_mismatch"
    elif not graph_consistent:
        report["reason_code"] = "graph_mismatch"

    if dry_run or graph_consistent:
        return report

    # ---- 修复（唯一允许写 V2 的路径之一；只重放 + 精确删多余） ----
    if not facts.plan_set_hash_matches:
        # 期望侧的事实不可信（版本 stats 与计划行对不上）⇒ 修图只会把错误固化；
        # 宁可保守：报告不一致，等人先修"计划事实"。
        report["reason_code"] = "plan_set_hash_mismatch"
        return report
    if projection is None:
        # 零计划 ⇒ 期望是空图，但"计划缺失"不等于"图该清空"：不删，只报告。
        report["reason_code"] = report["reason_code"] or "no_plans"
        return report

    entities, relationships = projection.as_write_payload()
    client.write_rule_graph(
        graph_id=facts.graph_id,
        tenant_id=tenant_id,
        entities=entities,
        relationships=relationships,
        allow_v2_write=True,
    )
    # 先删多余边再删多余节点（反序会连带删掉仍应存在的关系）
    for key in extra_edges:
        client.delete_relationship(
            facts.graph_id,
            tenant_id,
            key[0],
            key[2],
            rel_type=key[1],
            rule_id=key[3] or None,
            allow_v2_write=True,
        )
    for name in extra_nodes:
        client.delete_node(facts.graph_id, tenant_id, name, allow_v2_write=True)

    data_after = read_graph_rows(client, graph_id=facts.graph_id, tenant_id=tenant_id)
    actual_digest_after = projector.digest_graph(
        nodes=_neo4j_nodes(data_after), edges=_neo4j_edges(data_after)
    )
    report["actual_after"] = {
        "digest": actual_digest_after,
        "node_count": len(_actual_node_keys(data_after)),
        "edge_count": len(_actual_edge_keys(data_after)),
    }
    report["checks"][CHECK_DIGEST] = actual_digest_after == facts.expected_digest
    report["checks"][CHECK_COUNTS] = (
        len(_actual_node_keys(data_after)) == len(expected_nodes)
        and len(_actual_edge_keys(data_after)) == len(expected_edges)
    )
    report["repaired"] = True
    report[KEY_GRAPH_CONSISTENT] = bool(
        report["checks"][CHECK_DIGEST]
        and report["checks"][CHECK_COUNTS]
        and report["checks"][CHECK_PLAN_SET_HASH]
    )
    row = record_projection_outcome(
        db,
        tenant_id=tenant_id,
        rule_set_id=uuid.UUID(facts.rule_set_id),
        version_id=version_id,
        graph_id=facts.graph_id,
        content_hash=facts.content_hash,
        status="projected" if report[KEY_GRAPH_CONSISTENT] else "failed",
        projector_version=projector_version,
        plan_set_hash=facts.stored_plan_set_hash or facts.recomputed_plan_set_hash,
        projection_hash=(
            projector.projection_hash(projection) if projection is not None else None
        ),
        projection_fingerprint=facts.fingerprint,
        node_count=len(expected_nodes),
        edge_count=len(expected_edges),
        plan_count=facts.plan_count,
        compat_edge_count=facts.compat_edge_count,
        reason_code=(
            None if report[KEY_GRAPH_CONSISTENT] else report["reason_code"]
        ),
        error=None if report[KEY_GRAPH_CONSISTENT] else "reconcile 后仍不一致",
        commit=True,
    )
    report["ledger_status"] = row.status
    report["checks"][CHECK_LEDGER] = row.status == "projected"
    report[KEY_LEDGER_PROJECTED] = report["checks"][CHECK_LEDGER]
    report["reason_code"] = (
        None if report[KEY_GRAPH_CONSISTENT] else report["reason_code"]
    )
    return report


# ============================================================================
# 清理：规则集删除（D2）与历史回收（E8 登记）
# ============================================================================


def projection_graph_ids(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID
) -> list[str]:
    """该规则集在台账里的全部 graph_id（历史版本一并在内）。"""

    rows = db.execute(
        select(RuleGraphProjection.graph_id)
        .where(
            RuleGraphProjection.tenant_id == tenant_id,
            RuleGraphProjection.rule_set_id == rule_set_id,
        )
        .distinct()
    ).scalars().all()
    return [str(gid) for gid in rows if gid]


def purge_rule_set_graphs(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    client: Any = None,
) -> dict[str, int]:
    """删除规则集前清空它的**全部**图谱（legacy 快照 + V2 版本图；D2 裁决）。

    为什么必须扩到 V2：``DELETE /api/rule-sets/{id}`` 原实现只清
    ``rule_snapshots.graph_id``，V2 图**没有快照行** ⇒ 会永久孤儿（正是 40 个孤儿图的
    同一类问题）。这里按台账取图，尽力而为（Neo4j 不可用不阻断删除），与既有语义一致。
    """

    legacy_ids = [
        str(gid)
        for gid in db.execute(
            select(RuleSnapshot.graph_id)
            .where(
                RuleSnapshot.tenant_id == tenant_id,
                RuleSnapshot.rule_set_id == rule_set_id,
                RuleSnapshot.graph_id.isnot(None),
            )
        ).scalars().all()
        if gid
    ]
    version_ids = projection_graph_ids(
        db, tenant_id=tenant_id, rule_set_id=rule_set_id
    )
    graph_ids = sorted(set(legacy_ids) | set(version_ids))
    counts = {
        "graphs_total": len(graph_ids),
        "graphs_cleared": 0,
        "legacy_graphs": len(set(legacy_ids)),
        "version_graphs": len(set(version_ids)),
        "clear_failed": 0,
    }
    if not graph_ids:
        return counts
    if client is None:
        from ..neo4j_client import get_neo4j_client

        client = get_neo4j_client()
    for graph_id in graph_ids:
        try:
            client.clear_graph(graph_id, tenant_id, allow_v2_write=True)
            counts["graphs_cleared"] += 1
        except Exception:
            counts["clear_failed"] += 1
            logger.exception("清理规则集 %s 的图谱 %s 失败", rule_set_id, graph_id)
    return counts


def prune_projections(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    keep_last: int = DEFAULT_PRUNE_KEEP_LAST,
    keep_all: bool = True,
    dry_run: bool = True,
    client: Any = None,
) -> dict[str, Any]:
    """历史投影回收（**默认 ``keep_all=True`` ⇒ 零候选**；真实回收登记 E8）。

    硬约束（Q6）：**永不允许**删 published 版本、最近 ``keep_last`` 个版本、
    或当前 active 图仍在服务的那一行。``dry_run=False`` 时先删台账行再清 Neo4j 图
    （顺序：先删行 ⇒ 图清洁失败也不会留下"有行无图"的假事实）。

    **审查登记的契约边界（E8 决定，本轮不改行为）**：

    - 本函数**全仓零调用点**（只有本文件与用例引用）：真实回收（含 legacy 快照图的回收）
      整体登记 **E8**。legacy 侧今天连 prune 都不覆盖——``build_graph`` 每次新建
      ``graph_{ts}_{hex}`` 且不再清旧图 ⇒ 连建 3 次就有 3 张活图，这部分增长在
      ``prune_projections`` 的视野之外；
    - 极端参数 ``keep_last=0`` 理论上会把"正在被读侧回退服务的那一版图"算进候选。
      本轮已把**当前服务行**（``latest_projected_row``）并入 ``protected`` 兜住这一条，
      但"回退链可以有多长"的完整契约仍待 E8 明确。
    """

    versions = list(
        db.execute(
            select(RuleSetVersion)
            .where(
                RuleSetVersion.tenant_id == tenant_id,
                RuleSetVersion.rule_set_id == rule_set_id,
            )
            .order_by(RuleSetVersion.version_no.desc())
        ).scalars().all()
    )
    protected: set[uuid.UUID] = set()
    for version in versions:
        if version.status == "published":
            protected.add(version.id)
    for version in versions[: max(int(keep_last), 0)]:
        protected.add(version.id)
    active = active_published_version(db, tenant_id=tenant_id, rule_set_id=rule_set_id)
    if active is not None:
        protected.add(active.id)
    # 读侧回退**实际服务**的那一行（Q2：active 投影失败时服务上一版成功投影）：
    # 即使 keep_last=0 也不能把它作为候选回收，否则会把正在被读的图删掉。
    serving = latest_projected_row(
        db, tenant_id=tenant_id, rule_set_id=rule_set_id
    )
    if serving is not None:
        protected.add(serving.rule_set_version_id)

    rows = list(
        db.execute(
            select(RuleGraphProjection).where(
                RuleGraphProjection.tenant_id == tenant_id,
                RuleGraphProjection.rule_set_id == rule_set_id,
            )
        ).scalars().all()
    )
    if keep_all:
        candidates: list[RuleGraphProjection] = []
    else:
        candidates = [
            row for row in rows if row.rule_set_version_id not in protected
        ]
    report: dict[str, Any] = {
        "rule_set_id": str(rule_set_id),
        "keep_all": bool(keep_all),
        "keep_last": int(keep_last),
        "protected_versions": len(protected),
        "total_rows": len(rows),
        "candidates": [
            {
                "projection_id": str(row.id),
                "version_id": str(row.rule_set_version_id),
                "graph_id": row.graph_id,
                "status": row.status,
            }
            for row in candidates
        ],
        "deleted": 0,
        "graphs_cleared": 0,
        "dry_run": bool(dry_run),
    }
    if dry_run or not candidates:
        return report
    graph_ids = sorted({row.graph_id for row in candidates})
    for row in candidates:
        db.delete(row)
    db.commit()
    report["deleted"] = len(candidates)
    if graph_ids:
        if client is None:
            from ..neo4j_client import get_neo4j_client

            client = get_neo4j_client()
        for graph_id in graph_ids:
            try:
                client.clear_graph(graph_id, tenant_id, allow_v2_write=True)
                report["graphs_cleared"] += 1
            except Exception:
                logger.exception("prune：清理图谱 %s 失败（台账行已删）", graph_id)
    return report


__all__ = [
    "CHECK_COUNTS",
    "KEY_GRAPH_CONSISTENT",
    "KEY_LEDGER_PROJECTED",
    "REASON_KILL_SWITCH",
    "CHECK_DIGEST",
    "CHECK_LEDGER",
    "CHECK_PLAN_SET_HASH",
    "DEFAULT_PRUNE_KEEP_LAST",
    "GraphOwner",
    "GraphResolution",
    "PROJECTION_MODE_KEY",
    "PUBLISH_MODE_KEY",
    "READ_MODE_LEGACY",
    "READ_MODE_VERSION",
    "REASON_NO_COMPAT_EDGES",
    "REASON_NO_LEGACY_GRAPH",
    "REASON_NO_PUBLISHED_VERSION",
    "REASON_PROJECTION_MISSING",
    "REASON_PROJECTION_NOT_READY",
    "REASON_PUBLISH_MODE_OFF",
    "REASON_READ_FAILED",
    "REASON_RESOLUTION_FAILED",
    "STATUS_LEGACY",
    "STATUS_UNAVAILABLE",
    "VersionProjectionFacts",
    "active_published_version",
    "expected_projection_for_version",
    "get_projection_row",
    "graph_digest_from_neo4j",
    "latest_projected_row",
    "plan_census_for_version",
    "project_version_post_commit",
    "projection_graph_ids",
    "prune_projections",
    "purge_rule_set_graphs",
    "read_graph_rows",
    "record_projection_outcome",
    "reconcile_version_graph",
    "resolve_active_graph",
    "resolve_graph_owner",
    "resolve_read_mode",
    "resolve_version_graph",
]
