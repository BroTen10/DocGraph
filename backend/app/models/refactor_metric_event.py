# -*- coding: utf-8 -*-
"""重构指标事件 ORM 模型（Task E0.1：重构前先建立可观测基线）。

设计约束（docs/DocGraph智能规则与证据架构重构-开发任务拆解.md E0.1）：

- **追加型**：只 INSERT，不 UPDATE / DELETE；指标是历史事实；
- **只存计数 / ID / 原因码**：表内没有任何 Text 列，规则正文、OCR 正文、
  客户名称等一律不落库（避免指标表变成第二份正文仓库，也避免敏感数据外泄）；
- **领域中立**：本表不认识任何客户 / 单据 / 规则，只描述"哪个阶段、什么事件、
  涉及哪些 ID、数量多少、为什么"；业务语义留给 refs 里的 ID 去关联。

五段链路（import / graph / ocr / review / human）用 ``correlation_id`` 串联；
``dedup_key`` 上的唯一索引保证同一任务终态只落一条汇总事件。
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, String, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base
from .mixins import TenantOwnedMixin


class RefactorMetricEvent(TenantOwnedMixin, Base):
    """一条追加型指标事件（计数 / ID / 原因码）。"""

    __tablename__ = "refactor_metric_events"
    __table_args__ = (
        UniqueConstraint("id", "tenant_id", name="uq_refactor_metric_events_id_tenant"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # 跨任务链路相关 ID（导入 → 图谱 → OCR → 审查 → 人工修正 共用一个值）
    correlation_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True
    )
    # 产生事件时的流水线版本（E0.1 恒为 legacy-v1）
    pipeline_version: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        server_default=text("'legacy-v1'"),
        default="legacy-v1",
    )
    # 阶段：import / graph / ocr / review / human / learning（E7.2 增加 learning）
    stage: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    # 事件类型：import_summary / graph_summary / ... （见 refactor_metrics.EVENT_TYPES）
    event_type: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    # 原因码（枚举，见 refactor_metrics.REASON_CODES）；None 表示无需归因
    reason_code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    # 计数：{"rule_total": 12, ...}，只接受非 bool 的 int
    counts: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict
    )
    # 关联 ID：{"run_id": "...", "snapshot_id": "..."}，值必须是安全短 ID
    refs: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict
    )
    # 去重键（同一任务终态只落一条）；唯一索引只约束非空值
    dedup_key: Mapped[str | None] = mapped_column(String(160), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), index=True
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<RefactorMetricEvent {self.stage}/{self.event_type}>"
