"""OCR 任务表 ORM 模型。

支持两种触发范围：
- single_doc: 对单个 Document 启动 OCR
- contract_batch: 对某个 Contract 下所有 ocr_status='pending' 的文档批量启动 OCR
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, ForeignKeyConstraint, Integer, String, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base
from .mixins import TenantOwnedMixin


class OcrTask(TenantOwnedMixin, Base):
    """一次 OCR 任务（单文档或合同级批量）。"""

    __tablename__ = "ocr_tasks"
    __table_args__ = (
        UniqueConstraint("id", "tenant_id", name="uq_ocr_tasks_id_tenant"),
        ForeignKeyConstraint(
            ["rule_set_id", "tenant_id"],
            ["rule_sets.id", "rule_sets.tenant_id"],
            name="fk_ocr_tasks_rule_set_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["contract_id", "tenant_id"],
            ["contracts.id", "contracts.tenant_id"],
            name="fk_ocr_tasks_contract_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["doc_id", "tenant_id"],
            ["documents.id", "documents.tenant_id"],
            name="fk_ocr_tasks_doc_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # 所属规则集（命名空间），删除规则集时级联删除任务
    rule_set_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("rule_sets.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )
    # 触发范围: single_doc 或 contract_batch
    scope: Mapped[str] = mapped_column(String(32), nullable=False)
    # scope=single_doc 时关联的文档 id
    doc_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("documents.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )
    # 两种 scope 都存 contract_id，便于按合同查询任务列表
    contract_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contracts.id", ondelete="SET NULL"),
        index=True,
        nullable=True,
    )
    # 任务状态: pending / running / completed / failed
    status: Mapped[str] = mapped_column(
        String(16), default="pending", nullable=False, index=True
    )
    # 进度百分比 0-100
    progress: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # 当前阶段描述（准备中 / 识别中: 文件名 / 完成）
    stage: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 总数 / 已完成 / 成功 / 失败
    total_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    done_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    success_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # 失败的文档明细: [{"doc_id":..., "file_name":..., "error":...}]
    failures: Mapped[list] = mapped_column(JSONB, default=list, nullable=False)
    # 时间戳
    start_time: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    end_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 任务级错误
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 生效快照（FR-5）：本次识别实际使用的增强点与提示词口径，供追溯/复现
    # 形如 {"profile": "type", "doc_types": {"增值税发票": {"base_fields": [...],
    #        "extra_fields": [...], "instructions": "..."}}}
    applied_config: Mapped[dict] = mapped_column(JSONB, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )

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

    def __repr__(self) -> str:  # pragma: no cover
        return f"<OcrTask {self.id} [{self.scope}/{self.status}]>"
