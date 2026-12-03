"""规则集与检查项本体的作用域关系。

``check_intents`` 保存租户级规范概念；本表保存某规则集是否使用、待确认或拒绝该概念。
确认状态不能放在全局本体上，否则一个业务场景的人工操作会污染同租户其他规则集。
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base
from .mixins import TenantOwnedMixin


class RuleSetCheckIntent(TenantOwnedMixin, Base):
    """规则集内的检查项成员及其本地治理状态。"""

    __tablename__ = "rule_set_check_intents"
    __table_args__ = (
        UniqueConstraint("id", "tenant_id", name="uq_rule_set_check_intents_id_tenant"),
        UniqueConstraint(
            "tenant_id",
            "rule_set_id",
            "check_intent_id",
            name="uq_rule_set_check_intents_member",
        ),
        ForeignKeyConstraint(
            ["rule_set_id", "tenant_id"],
            ["rule_sets.id", "rule_sets.tenant_id"],
            name="fk_rule_set_check_intents_rule_set_tenant",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["check_intent_id", "tenant_id"],
            ["check_intents.id", "check_intents.tenant_id"],
            name="fk_rule_set_check_intents_intent_tenant",
            ondelete="CASCADE",
        ),
        Index("ix_rule_set_check_intents_rule_set", "tenant_id", "rule_set_id", "status"),
        Index("ix_rule_set_check_intents_intent", "tenant_id", "check_intent_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    check_intent_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default=text("'active'")
    )
    source: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="rule_import",
        server_default=text("'rule_import'"),
    )
    # 规则集内的术语裁决；不污染租户级本体别名。
    aliases: Mapped[list] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    first_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    last_run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )
