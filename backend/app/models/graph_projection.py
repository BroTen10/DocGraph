# -*- coding: utf-8 -*-
"""版本化图谱投影的**终态台账**：``rule_graph_projections``（Task E3.2 / C1，Q2 / Q5 裁决）。

**为什么要有这张表**（Q2 / Q5）：

- 图谱身份今天完全由 ``rule_snapshots.graph_id`` 承载，而旧 ``graph_id`` 是
  ``graph_{时间戳}_{uuid4[:6]}``——**不可由版本重算**、也没有 active 指针；
- "构建失败保留上一 active graph"这个语义**必须落库**：``failed`` 无法写进 Neo4j
  （失败的投影没有图），内存态（``graph_build_progress``）重启即失、50 条淘汰；
- E3.3 要按 ``graph_projection_id`` 固定审查任务用的图，E3.4 要按行做双图对比。

**它不是 active 指针**：active version 已由 ``uq_rule_set_versions_published``
（每规则集唯一 published）唯一确定，active graph 由**纯函数**派生
（``graph_id_for_version(version_id, content_hash, projector_version)``）。
本表记的是"**某个版本在某投影器版本下的投影尝试终态**"——一个版本 × 一个投影器
版本**恰好一行**（唯一索引），重试**就地更新**（有 ``updated_at`` ⇒ 非追加型）。

**为什么不进 ``IMMUTABLE_MODELS``**（Q6 / R9）：重试要 UPDATE（``failed`` → ``projected``），
装不可变触发器就把重试路径判死。代价用两道更弱的守卫补偿：ORM 层 service 不暴露
``delete``、且行事实列只由投影/ reconcile 写。它也**不进** ``RULE_LIFECYCLE_TABLES``
（那 12 张是 E1.1 的编译生命周期底座），与 ``rule_execution_plans`` 同裁决：
**表由 ``create_all`` 建**（模型在 ``models/__init__`` 注册即进 metadata），
迁移 ``rule_graph_projection_v1`` 只补索引。

**列的语义**：

- ``graph_id``：由 :func:`app.services.rule_graph_projector.graph_id_for_version` 纯函数
  派生（含版本 + 内容哈希前缀 + 投影器版本），**不落库任何"图身份"之外的指针**；
- ``projection_hash``：E3.1 原口径（``projection_hash(projection)``，**永久保留**，
  老对账口径不能变）；``projection_fingerprint``：增强口径（绑定
  ``version_id + content_hash + plan_set_hash + projector_version``，Q3 的派生列）；
- ``status`` ∈ :data:`PROJECTION_STATUSES`；``reason_code`` 是**机读**原因码
  （读侧回退时原样透出），``last_error`` 是人读的异常文本（截断到列宽）。
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base
from .mixins import TenantOwnedMixin

#: 投影尝试的三种终态：写入成功 / 无计划（零 I/O）/ 写入失败（只落台账，图留给上一版）。
PROJECTION_STATUSES: tuple[str, ...] = ("projected", "failed", "skipped")

#: ``status`` 列宽（``projected`` 9 字符，留余量但不设 CHECK：词表在服务层，演进零迁移）。
PROJECTION_STATUS_MAX_LENGTH: int = 16

#: ``graph_id`` 列宽（``rule_set_version:<uuid>:<hash16>:p<projector_version>`` 远小于 192）。
GRAPH_ID_MAX_LENGTH: int = 192

#: ``reason_code`` 列宽（与 ``refactor_metric_events.reason_code`` 同口径 48）。
REASON_CODE_MAX_LENGTH: int = 48

#: ``last_error`` 列宽（异常文本截断；不存栈、不存正文）。
LAST_ERROR_MAX_LENGTH: int = 2000

#: 3 个索引：``(索引名, DDL)``。模型 ``__table_args__`` 与迁移
#: ``migrations/rule_graph_projection_v1`` **共用同一组名字**（测试对账防漂移）。
PROJECTION_INDEXES: tuple[tuple[str, str], ...] = (
    (
        "uq_rule_graph_projections_version_projector",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_rule_graph_projections_version_projector "
        "ON rule_graph_projections (tenant_id, rule_set_version_id, projector_version)",
    ),
    (
        "ix_rule_graph_projections_set_status",
        "CREATE INDEX IF NOT EXISTS ix_rule_graph_projections_set_status "
        "ON rule_graph_projections (tenant_id, rule_set_id, status, created_at)",
    ),
    (
        "ix_rule_graph_projections_graph_id",
        "CREATE INDEX IF NOT EXISTS ix_rule_graph_projections_graph_id "
        "ON rule_graph_projections (graph_id)",
    ),
)

#: 索引名集合（迁移与模型两侧共用；测试断言两处名字一致）。
PROJECTION_INDEX_NAMES: tuple[str, ...] = tuple(name for name, _ddl in PROJECTION_INDEXES)


class RuleGraphProjection(TenantOwnedMixin, Base):
    """一行 = 一个版本 × 一个投影器版本的最后一次投影尝试事实。

    - 唯一键 ``(tenant_id, rule_set_version_id, projector_version)``：重试是
      ``ON CONFLICT DO UPDATE``（只更新事实列），**不新建行**；
    - ``rule_set_version_id`` 的复合外键是 ``NO ACTION DEFERRED``：投影行引用的版本
      不允许被删除（历史图仍可查询的前提）；``rule_set_id`` 仍是 CASCADE（规则集
      整体清理时一并清理）。两类外键都带 ``tenant_id``，租户内一致性由 DB 兜底。
    """

    __tablename__ = "rule_graph_projections"
    __table_args__ = (
        UniqueConstraint("id", "tenant_id", name="uq_rule_graph_projections_id_tenant"),
        ForeignKeyConstraint(
            ["rule_set_id", "tenant_id"],
            ["rule_sets.id", "rule_sets.tenant_id"],
            name="fk_rule_graph_projections_rule_set_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["rule_set_version_id", "tenant_id"],
            ["rule_set_versions.id", "rule_set_versions.tenant_id"],
            name="fk_rule_graph_projections_version_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        Index(
            "uq_rule_graph_projections_version_projector",
            "tenant_id",
            "rule_set_version_id",
            "projector_version",
            unique=True,
        ),
        Index(
            "ix_rule_graph_projections_set_status",
            "tenant_id",
            "rule_set_id",
            "status",
            "created_at",
        ),
        Index("ix_rule_graph_projections_graph_id", "graph_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    rule_set_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    #: 由 graph_id_for_version 纯函数派生（版本 + 内容哈希前缀 + 投影器版本）
    graph_id: Mapped[str] = mapped_column(
        String(GRAPH_ID_MAX_LENGTH), nullable=False
    )
    projector_version: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 版本内容哈希（与 ``rule_set_versions.content_hash`` 对账）
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    #: 版本 stats 的计划集合哈希（Q3 的第③条判据）
    plan_set_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: projected / failed / skipped（见 PROJECTION_STATUSES）
    status: Mapped[str] = mapped_column(
        String(PROJECTION_STATUS_MAX_LENGTH), nullable=False
    )
    #: E3.1 原口径（永久保留；老对账口径不能变）
    projection_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: 增强口径：绑定 version_id + content_hash + plan_set_hash + projector_version
    projection_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    node_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    edge_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    plan_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    #: 兼容层边数（R2：为 0 时读侧回退 legacy，不静默少审）
    compat_edge_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    reason_code: Mapped[str | None] = mapped_column(
        String(REASON_CODE_MAX_LENGTH), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(
        String(LAST_ERROR_MAX_LENGTH), nullable=True
    )
    #: 第几次尝试（首次 = 1；重试 +1，行不换）
    attempt: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1"), default=1
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    #: 有 updated_at ⇒ 非追加型（重试就地更新）
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<RuleGraphProjection {self.graph_id} [{self.status}]"
            f" attempt={self.attempt}>"
        )


__all__ = [
    "GRAPH_ID_MAX_LENGTH",
    "LAST_ERROR_MAX_LENGTH",
    "PROJECTION_INDEXES",
    "PROJECTION_INDEX_NAMES",
    "PROJECTION_STATUSES",
    "PROJECTION_STATUS_MAX_LENGTH",
    "REASON_CODE_MAX_LENGTH",
    "RuleGraphProjection",
]
