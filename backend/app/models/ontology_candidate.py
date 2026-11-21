# -*- coding: utf-8 -*-
"""本体候选表 ORM 模型（Task E2.6，Q1 裁决）。

新文档类型 / 检查意图 / 字段**不再一律逐条 ``pending_review``**：每一次"观察到的新叫法"
先落一条候选行，由 :mod:`app.services.ontology_resolver` 按五维召回与置信度决定：

- ``matched_existing``：唯一高置信且无冲突 ⇒ 自动沉淀别名（写既有注册表 JSONB 列）；
- ``provisional_active``：新概念，注册行在 live 档建为 ``active``（读取侧零分叉），
  provisional 事实**只记在本表**，不阻塞规则编译；
- ``escalated_collision``：多候选接近 / 覆盖冲突 ⇒ 生成 Finding 交人工或 LLM 裁决；
- ``rejected_tombstone``：被拒绝的负知识，保留来源与理由，防同类再次升级。

设计要点（与计划 §3 一致）：

1. **不动既有三张注册表任何列**：候选跨 ``kind``，且必须与"已确认注册行"可区分
   （否则 ``document_types.status`` 要承担两套状态机，读取点遍布 ``doc_normalizer`` /
   ``active_intent_names`` / 前端）；``field_bindings`` 的键也装不下类型名/意图名候选。
2. **不进** ``RULE_LIFECYCLE_TABLES``：本表是**可变状态机行**（同一 ref 会被反复观察并推进
   状态），不能套 E1.1 的不可变触发器。
3. ``matched_registry_id`` **刻意不加外键**：跨 kind 多态（document_types / check_intents）。
4. ``first_run_id`` / ``last_run_id`` / ``resolution_id`` 是**可空引用列、刻意不加外键**
   （**偏离计划字面的"单列 FK ON DELETE SET NULL"**，理由三条）：
   ① 非编译器来源（``doc_classification`` / ``ocr_extraction`` / ``review_binding`` /
   ``human_request``）根本没有编译 run；② ``SET NULL`` 会写空 ``tenant_id``，复合外键
   用不了，而单列 FK 会让 E1.1 的"逆依赖序 drop 生命周期 12 表再重建"路径被本表挡住
   （实测 ``DependentObjectsStillExist``）；③ 无 Finding 的自动匹配/合并以**候选行自身**
   作 Resolution 收据，硬 FK 反而禁止这一模式。三列只作可观测性引用，悬空不影响状态机。
5. 人工裁决一律写 Resolution，由服务生成数据变更，**人不可直接维护全局别名表**。
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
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

#: 候选种类（跨 kind：文档类型 / 检查意图 / 字段）。
ONTOLOGY_CANDIDATE_KINDS: tuple[str, ...] = ("doc_type", "check_intent", "field")

#: 候选状态（8 值）：
#: ``observed`` 首次登记 / ``matched_existing`` 自动匹配既有概念（已沉淀别名）/
#: ``provisional_active`` 新概念先 provisional（不阻塞编译）/ ``active`` 观测充分已晋升 /
#: ``escalated_collision`` 多候选接近或覆盖冲突（**一律阻塞发布**）/
#: ``merged`` 已并入既有概念 / ``new`` 人工确认为新概念 /
#: ``rejected_tombstone`` 拒绝的负知识（防再升级）。
ONTOLOGY_CANDIDATE_STATUSES: tuple[str, ...] = (
    "observed",
    "matched_existing",
    "provisional_active",
    "active",
    "escalated_collision",
    "merged",
    "new",
    "rejected_tombstone",
)

#: 观察来源（可审计：谁在什么时候看到的）。
ONTOLOGY_SOURCE_KINDS: tuple[str, ...] = (
    "rule_import",
    "compiler_ast",
    "doc_classification",
    "ocr_extraction",
    "review_binding",
    "human_request",
)

#: 解析依据（别名短路 / 五维齐备 / 缺维 partial）。
ONTOLOGY_BASES: tuple[str, ...] = ("alias", "full", "partial")


class OntologyCandidate(TenantOwnedMixin, Base):
    """一条"观察到的本体候选"（含负知识与人工裁决收据）。"""

    __tablename__ = "ontology_candidates"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "kind",
            "owner_name",
            "normalized_name",
            name="uq_ontology_candidates_ref",
        ),
        CheckConstraint(
            "kind IN ('doc_type', 'check_intent', 'field')",
            name="ck_ontology_candidates_kind",
        ),
        CheckConstraint(
            "status IN ('observed', 'matched_existing', 'provisional_active', 'active', "
            "'escalated_collision', 'merged', 'new', 'rejected_tombstone')",
            name="ck_ontology_candidates_status",
        ),
        CheckConstraint(
            "confidence >= 0 AND confidence <= 1",
            name="ck_ontology_candidates_confidence",
        ),
        Index("ix_ontology_candidates_status", "status"),
        Index("ix_ontology_candidates_owner", "kind", "owner_name"),
        Index("ix_ontology_candidates_normalized", "normalized_name"),
        Index(
            "ix_ontology_candidates_escalated",
            "tenant_id",
            "status",
            postgresql_where=text("status = 'escalated_collision'"),
        ),
        Index("ix_ontology_candidates_last_run", "last_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # doc_type / check_intent / field
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    # field 候选的归属文档类型（非 field 存 ''，让唯一约束对"无归属"也生效）
    owner_name: Mapped[str] = mapped_column(
        String(128), nullable=False, server_default=text("''"), default=""
    )
    # 观察到的原始叫法（LLM / OCR / 规则原文里怎么写就怎么存）
    observed_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # 归一化后的名字（``ontology_resolver.fold_name`` 是唯一归一源）
    normalized_name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'observed'"), default="observed"
    )
    # 命中的规范名（matched_existing / merged 时有值）
    matched_canonical: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 命中的注册行 id（跨 kind 多态：document_types / check_intents；**不加 FK**）
    matched_registry_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    # 置信度（= 召回得分；``confidence_version`` 钉住公式版本）
    confidence: Mapped[float] = mapped_column(
        Float, nullable=False, server_default=text("0"), default=0.0
    )
    # 与第二名的差距（歧义判据）
    confidence_gap: Mapped[float | None] = mapped_column(Float, nullable=True)
    # alias / full / partial
    basis: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'partial'"), default="partial"
    )
    # 五维分量（只存结构化事实与哈希；不存提示词正文、不存思维链）
    recall_components: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict
    )
    # 召回候选清单（top_k 内，供人工裁决时看"为什么不是别的"）
    recall_candidates: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list
    )
    evidence: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list
    )
    observation_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1"), default=1
    )
    # 独立来源数（晋升判据之一：观测数 + 独立来源数，R7）
    distinct_source_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1"), default=1
    )
    # 多次升级到 escalated_collision 的次数
    collision_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    # 负知识命中次数（``hits >= 3`` 发**非阻塞**提醒，防永久静音）
    tombstone_hits: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    # 是否已把别名写进注册表（唯一写入器 ``apply_alias_mutation``）
    alias_written: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    promoted_alias: Mapped[str | None] = mapped_column(String(255), nullable=True)
    source_kind: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'rule_import'"), default="rule_import"
    )
    source_ref: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # 观察来源 run（**不加外键**，见模块 docstring 第 4 条）：
    # ``ON DELETE SET NULL`` 会写空 ``tenant_id``（复合 FK 不可用），而单列 FK 会让
    # E1.1 的"逆依赖序 drop 生命周期 12 表"重建路径被本表挡住（实测 DependentObjectsStillExist）。
    # 语义上这两个列只是**可观测性引用**：run 被清理后留 NULL/悬空 id 都不影响状态机。
    first_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    last_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    confidence_version: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=text("'e26.v1'"), default="e26.v1"
    )
    observed_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    escalated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 人工裁决一律写 Resolution（本列是收据 id；**不加外键**，同第 4 条理由）。
    # ``finding_resolutions.finding_id`` 非空，而无 Finding 的自动匹配/合并用本行 id
    # 作收据（见 ontology_resolver.apply_alias_mutation 的文档），故收据来源是开放的。
    resolution_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    resolution_action: Mapped[str | None] = mapped_column(String(32), nullable=True)
    resolver_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    resolver_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    rationale: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<OntologyCandidate {self.kind}:{self.owner_name}.{self.observed_name} "
            f"[{self.status}]>"
        )


#: 表名常量（迁移与守卫共用）。
ONTOLOGY_CANDIDATE_TABLE = "ontology_candidates"
