"""审查任务表 ORM 模型。"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..database import Base
from .mixins import TenantOwnedMixin

#: Task E3.3：版本固定（pin）相关列的索引（模型与迁移**共用同一组名字与 DDL**）。
#:
#: 为什么显式列 DDL（而不是 ``index=True``）：迁移要给**已存在的** ``review_tasks``
#: 补同样的索引，两条路径必须落到同一结构（与 E3.2 的 ``PROJECTION_INDEXES`` 同裁决）。
#:
#: 第三项是**部分索引**：E8.3 的硬门"ReviewTask 规则与图谱版本一致率 100%"需要
#: 单列可聚合的布尔；只放 JSONB 会让门禁退化成全表 JSON 扫描（Q2 裁决）。
REVIEW_TASK_PIN_INDEXES: tuple[tuple[str, str], ...] = (
    (
        "ix_review_tasks_rule_set_version_id",
        "CREATE INDEX IF NOT EXISTS ix_review_tasks_rule_set_version_id "
        "ON review_tasks (rule_set_version_id)",
    ),
    (
        "ix_review_tasks_graph_projection_id",
        "CREATE INDEX IF NOT EXISTS ix_review_tasks_graph_projection_id "
        "ON review_tasks (graph_projection_id)",
    ),
    (
        "ix_review_tasks_legacy_version_mode",
        "CREATE INDEX IF NOT EXISTS ix_review_tasks_legacy_version_mode "
        "ON review_tasks (tenant_id, legacy_version_mode) WHERE legacy_version_mode",
    ),
)

#: 索引名集合（迁移与模型两侧共用；用例断言两处名字一致）。
REVIEW_TASK_PIN_INDEX_NAMES: tuple[str, ...] = tuple(
    name for name, _ddl in REVIEW_TASK_PIN_INDEXES
)

#: 版本固定引入的两个复合外键（``(列, tenant_id)`` → 目标 ``(id, tenant_id)``）。
#: 迁移按名字幂等补建；``create_all`` 对**已存在**的表不加约束，两条路径都要落。
REVIEW_TASK_PIN_FOREIGN_KEYS: tuple[tuple[str, str, str], ...] = (
    (
        "fk_review_tasks_rule_set_version_tenant",
        "rule_set_version_id",
        "rule_set_versions",
    ),
    (
        "fk_review_tasks_graph_projection_tenant",
        "graph_projection_id",
        "rule_graph_projections",
    ),
)


class ReviewTask(TenantOwnedMixin, Base):
    """一次审查任务（一个合同触发一次）。"""

    __tablename__ = "review_tasks"
    __table_args__ = (
        UniqueConstraint("id", "tenant_id", name="uq_review_tasks_id_tenant"),
        ForeignKeyConstraint(
            ["contract_id", "tenant_id"],
            ["contracts.id", "contracts.tenant_id"],
            name="fk_review_tasks_contract_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["snapshot_id", "tenant_id"],
            ["rule_snapshots.id", "rule_snapshots.tenant_id"],
            name="fk_review_tasks_snapshot_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        # E3.3：任务固定的版本 / 投影台账行。NO ACTION DEFERRED ⇒ 被任务引用的
        # 版本与台账行不允许被删除（历史任务可重放的前提；同时让 E1.4 的
        # ``find_version_references`` 探测转真）。
        ForeignKeyConstraint(
            ["rule_set_version_id", "tenant_id"],
            ["rule_set_versions.id", "rule_set_versions.tenant_id"],
            name="fk_review_tasks_rule_set_version_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["graph_projection_id", "tenant_id"],
            ["rule_graph_projections.id", "rule_graph_projections.tenant_id"],
            name="fk_review_tasks_graph_projection_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        Index("ix_review_tasks_rule_set_version_id", "rule_set_version_id"),
        Index("ix_review_tasks_graph_projection_id", "graph_projection_id"),
        Index(
            "ix_review_tasks_legacy_version_mode",
            "tenant_id",
            "legacy_version_mode",
            postgresql_where=text("legacy_version_mode"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    contract_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contracts.id", ondelete="CASCADE"),
        index=True,
    )
    start_time: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    end_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 任务状态：pending / running / completed / failed
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False)
    # 进度百分比 0-100
    progress: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # 当前阶段描述（OCR中 / 字段提取中 / 规则比对中 / 生成报告中）
    stage: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 使用的规则快照 ID
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("rule_snapshots.id", ondelete="SET NULL"),
        nullable=True,
    )
    # 汇总统计
    summary: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # ===== Task E0.1：相关 ID / 流水线版本 / 启动时开关快照 =====
    # 三列都带 server_default：旧写入路径（raw SQL 省略新列）仍可插入并读出默认值。
    correlation_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True
    )
    pipeline_version: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        server_default=text("'legacy-v1'"),
        default="legacy-v1",
    )
    feature_flags_snapshot: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
        default=dict,
    )

    # ===== Task E3.3：任务级版本固定（ReviewTask pin） =====
    # 四列一律**可空或带默认**：旧写入路径（raw SQL 省略新列）仍可插入并读出默认值。
    # 四列都**不进任何既有哈希**（RuleSetVersion.content_hash / HASHED_AST_FIELDS /
    # PLAN_DIGEST_VERSION / PROJECTOR_VERSION / COMPILER_IDEMPOTENCY_VERSION 全不动）。
    #
    # 任务启动时固定 active published 版本（Q3：与任务行**同一次 commit**，原子可见）。
    # 版本事实缺失时**保持 NULL**——绝不伪造一个"看起来固定过"的版本。
    rule_set_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    # 固定版本对应的投影台账行（仅当服务的就是被问版本自己的成功投影时才写；
    # 跨版本回退一律留 NULL —— R-critical：宁可显式失败，不要跨版混用）。
    graph_projection_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    # 启动时冻结的**完整运行快照**：只存哈希 / id / 计数 / 原因码，绝不存规则或提示词正文。
    pipeline_snapshot: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
        default=dict,
    )
    # True = 本次运行仍走旧链路（live enabled 规则 + snapshot/active 图）。
    # 旧任务行为与引入本列之前**一致**；"不静默"由本列 + API + 指标承担，不靠改行为。
    legacy_version_mode: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        server_default=text("true"),
        default=True,
    )

    contract: Mapped["Contract"] = relationship(
        "Contract",
        back_populates="review_tasks",
        primaryjoin="ReviewTask.contract_id == Contract.id",
    )
    results: Mapped[list["ReviewResult"]] = relationship(
        "ReviewResult",
        back_populates="task",
        cascade="all, delete-orphan",
        overlaps="document,review_results",
        primaryjoin="ReviewTask.id == ReviewResult.task_id",
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<ReviewTask {self.id} [{self.status}]>"


__all__ = [
    "REVIEW_TASK_PIN_FOREIGN_KEYS",
    "REVIEW_TASK_PIN_INDEXES",
    "REVIEW_TASK_PIN_INDEX_NAMES",
    "ReviewTask",
]
