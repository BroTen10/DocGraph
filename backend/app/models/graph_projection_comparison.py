# -*- coding: utf-8 -*-
"""双图 shadow 对比报告：``graph_projection_comparisons``（Task E3.4 / C1，Q2 裁决）。

**为什么要有这张表**（Q2）：切换门禁必须"机械读取一个**已落库的结论**"——

- 只写 metric 事件（``refactor_metric_events``）⇒ ``diffs`` 明细无处存，门禁看不见"哪条
  规则/哪条边对不上"；
- 只算不存 ⇒ 门禁依赖"人记得跑一次对比"，等于没有门禁。

**为什么是"派生报告"而不是不可变事实**（Q2）：同一次对比可以重跑（换了对比器版本、
补了豁免数据），重跑**就地更新**这一次的结论；因此本表**不进** ``IMMUTABLE_MODELS``、
**不装**不可变触发器，并且带 ``updated_at``。写路径只有 :mod:`app.services.graph_projection_compare`
一处（服务不暴露 ``delete``）。

**它不是 active 指针**：被问的版本由 ``rule_set_version_id`` 承载，V2 图身份由纯函数
``graph_id_for_version`` 派生；本表只是"某版本 × 某投影器版本的最后一次对比结论"。

**列的语义**：

- ``gate_status`` ∈ :data:`COMPARISON_STATUSES`——门禁只认 ``passed``（``blocked`` /
  ``insufficient_data`` 一律**不放行**，见 :func:`app.services.graph_projection_compare.assert_projection_switch_allowed`）；
- ``manifest_digest``：``tests/golden/manifest.yaml`` 的 ``projection_gate`` 块摘要
  （块内容变了 ⇒ 旧结论**陈旧** ⇒ 门禁拒绝，Q8 判据之一）；
- ``report_hash``：``sha256(canonical_json(report 去掉 generated_at/report_hash))``，
  同输入重跑同哈希（可复算）；
- ``truncated`` / ``truncated_total``：``diffs`` 超上限（500）时**显式标注**，绝不静默截断，
  且此时 ``gate_status`` 不可能是 ``passed``（R4）；
- ``report``：完整报告 JSONB（``graph_projection_compare/1``）。

**复合外键 + tenant_id**（R3，E2.6 曾因单列 FK 撞 ``DependentObjectsStillExist``）：
``rule_set_id`` 走 CASCADE（规则集整体清理时一并清理）、``rule_set_version_id`` 走
``NO ACTION DEFERRED``（被引用的版本不允许被删除，历史结论仍可按版本查询）。
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base
from .mixins import TenantOwnedMixin

#: 报告 schema 版本（键形状变化时 +1）。
COMPARE_SCHEMA_VERSION: str = "graph_projection_compare/1"

#: 门禁终态词表。**只有 ``passed`` 放行**；其余两态一律拒绝切换（fail-closed）。
COMPARISON_STATUSES: tuple[str, ...] = ("passed", "blocked", "insufficient_data")

#: ``status`` 列宽（``insufficient_data`` 17 字符必须装得下）。
COMPARISON_STATUS_MAX_LENGTH: int = 24

#: ``reason_code`` 列宽（与 ``rule_graph_projections.reason_code`` 同口径 48）。
COMPARE_REASON_CODE_MAX_LENGTH: int = 48

#: ``graph_id`` 列宽（与 ``rule_graph_projections`` 同口径）。
COMPARE_GRAPH_ID_MAX_LENGTH: int = 192

#: ``report_hash`` / ``manifest_digest`` 列宽。
COMPARE_DIGEST_MAX_LENGTH: int = 64

#: ``diffs`` 落库上限（R4：超限**显式标注** ``truncated``，且此时门禁不得为 passed）。
MAX_STORED_DIFFS: int = 500

#: 3 个索引：``(索引名, DDL)``。模型 ``__table_args__`` 与迁移
#: ``migrations/graph_projection_comparison_v1`` **共用同一组名字**（测试对账防漂移）。
COMPARISON_INDEXES: tuple[tuple[str, str], ...] = (
    (
        "uq_graph_projection_comparisons_version_projector",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_graph_projection_comparisons_version_projector "
        "ON graph_projection_comparisons (tenant_id, rule_set_version_id, projector_version)",
    ),
    (
        "ix_graph_projection_comparisons_set_gate",
        "CREATE INDEX IF NOT EXISTS ix_graph_projection_comparisons_set_gate "
        "ON graph_projection_comparisons (tenant_id, rule_set_id, gate_status, created_at)",
    ),
    (
        "ix_graph_projection_comparisons_graph_id",
        "CREATE INDEX IF NOT EXISTS ix_graph_projection_comparisons_graph_id "
        "ON graph_projection_comparisons (graph_id)",
    ),
)

#: 索引名集合（迁移与模型两侧共用；测试断言两处名字一致）。
COMPARISON_INDEX_NAMES: tuple[str, ...] = tuple(
    name for name, _ddl in COMPARISON_INDEXES
)


class GraphProjectionComparison(TenantOwnedMixin, Base):
    """一行 = 一个版本 × 一个投影器版本的**最后一次**双图对比结论。

    - 唯一键 ``(tenant_id, rule_set_version_id, projector_version)``：重跑是
      ``ON CONFLICT DO UPDATE``（只更新事实列），**不新建行**；
    - 表由 ``Base.metadata.create_all`` 建（与 ``rule_execution_plans`` /
      ``rule_graph_projections`` 同裁决），迁移只补 3 个幂等索引。
    """

    __tablename__ = "graph_projection_comparisons"
    __table_args__ = (
        UniqueConstraint("id", "tenant_id", name="uq_graph_projection_comparisons_id_tenant"),
        ForeignKeyConstraint(
            ["rule_set_id", "tenant_id"],
            ["rule_sets.id", "rule_sets.tenant_id"],
            name="fk_graph_projection_comparisons_rule_set_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["rule_set_version_id", "tenant_id"],
            ["rule_set_versions.id", "rule_set_versions.tenant_id"],
            name="fk_graph_projection_comparisons_version_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        Index(
            "uq_graph_projection_comparisons_version_projector",
            "tenant_id",
            "rule_set_version_id",
            "projector_version",
            unique=True,
        ),
        Index(
            "ix_graph_projection_comparisons_set_gate",
            "tenant_id",
            "rule_set_id",
            "gate_status",
            "created_at",
        ),
        Index("ix_graph_projection_comparisons_graph_id", "graph_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    rule_set_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    projector_version: Mapped[str] = mapped_column(String(64), nullable=False)
    schema_version: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        server_default=text(f"'{COMPARE_SCHEMA_VERSION}'"),
        default=COMPARE_SCHEMA_VERSION,
    )
    #: V2（版本图）的 graph_id；由投影器纯函数派生
    graph_id: Mapped[str] = mapped_column(
        String(COMPARE_GRAPH_ID_MAX_LENGTH), nullable=False
    )
    #: legacy 图 id（``RuleSnapshot.graph_id``）；缺失时报告为 ``legacy_graph_missing``
    legacy_graph_id: Mapped[str | None] = mapped_column(
        String(COMPARE_GRAPH_ID_MAX_LENGTH), nullable=True
    )
    #: passed / blocked / insufficient_data（见 COMPARISON_STATUSES）
    gate_status: Mapped[str] = mapped_column(
        String(COMPARISON_STATUS_MAX_LENGTH), nullable=False
    )
    reason_code: Mapped[str | None] = mapped_column(
        String(COMPARE_REASON_CODE_MAX_LENGTH), nullable=True
    )
    #: ``projection_gate`` 块摘要（块变了 ⇒ 本结论陈旧 ⇒ 门禁拒绝）
    manifest_digest: Mapped[str] = mapped_column(String(COMPARE_DIGEST_MAX_LENGTH), nullable=False)
    #: ``sha256(canonical_json(report))``（可复算）
    report_hash: Mapped[str] = mapped_column(String(COMPARE_DIGEST_MAX_LENGTH), nullable=False)
    denominator_total: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    #: legacy 兼容子分母里**显式扣除**的条数（Q3：只扣 legacy 子分母）
    deducted_total: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    diff_total: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    blocking_diff_total: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    unexplained_diff_total: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    #: diffs 是否被截断（True ⇒ gate_status 不可能是 passed）
    truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    truncated_total: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    #: 完整报告（graph_projection_compare/1）
    report: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    actor: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    #: 有 updated_at ⇒ 非追加型（重跑就地更新）
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<GraphProjectionComparison {self.rule_set_version_id}"
            f" [{self.gate_status}] diffs={self.diff_total} truncated={self.truncated}>"
        )


__all__ = [
    "COMPARE_DIGEST_MAX_LENGTH",
    "COMPARE_GRAPH_ID_MAX_LENGTH",
    "COMPARE_REASON_CODE_MAX_LENGTH",
    "COMPARE_SCHEMA_VERSION",
    "COMPARISON_INDEXES",
    "COMPARISON_INDEX_NAMES",
    "COMPARISON_STATUSES",
    "COMPARISON_STATUS_MAX_LENGTH",
    "GraphProjectionComparison",
    "MAX_STORED_DIFFS",
]
