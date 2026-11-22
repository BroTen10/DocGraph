# -*- coding: utf-8 -*-
"""不可变规则生命周期数据底座（Task E1.1）。

把"原始材料 → 编译运行 → 候选 → Finding → Resolution → 不可变规则修订 → 发布版本"
从可变的 ``Rule`` 中拆开，共 **12 张表**（docs/DocGraph智能规则与证据架构重构-开发任务拆解.md E1.1）。

设计约束（本模块是这些约束的**单一结构来源**，迁移模块只做 ``create_all`` + 触发器）：

1. **租户隔离**：12 张表全部继承 :class:`TenantOwnedMixin`（``tenant_id`` NOT NULL，
   FK ``tenants(id) ON DELETE RESTRICT``），并各自声明 ``UniqueConstraint("id", "tenant_id")``
   —— 后者是复合外键的目标唯一键（PG 要求）。
2. **不可变**：``rule_revisions`` / ``rule_group_revisions`` / ``rule_group_revision_items``
   永不 UPDATE，DELETE 仅限维护上下文或父 ``rule_sets`` 行已删（级联清理）；
   ``rule_set_versions`` 发布后冻结。执法分两层：ORM ``before_flush``
   （``rule_lifecycle_guards``）与 DB 触发器（``migrations/rule_lifecycle_v2``）。
3. **SET NULL 语义的可空复合引用**：复合外键只能写 ``NO ACTION DEFERRED``，
   另加**同一列**的单列外键 ``ON DELETE SET NULL``（先例 ``review_tasks.snapshot_id``）。
   直接给复合外键写 SET NULL 会把 ``tenant_id`` 一并置空，撞 NOT NULL。
4. **不保存隐藏思维链**：12 张表没有任何 ``reasoning*/thinking*/cot/...`` 列，
   模型输出只进白名单 JSONB 列，且 ORM 守卫递归拒绝思维链键（见 guards 模块）。
5. ``metadata`` 是 SQLAlchemy 保留名：列名 ``"metadata"``，映射属性 ``source_metadata``。

本模块只定义结构与词表，不做任何写入/状态迁移（那是 E1.2/E1.3/E1.4 的范围）。
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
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
from sqlalchemy.orm import Mapped, mapped_column

from ..database import Base
from .mixins import TenantOwnedMixin

# ============================================================================
# 词表（领域中立；单源在代码，测试对黄金集 schema 做一致性断言）
# ============================================================================

#: 原始材料来源类型。
SOURCE_TYPES: tuple[str, ...] = (
    "upload_file",
    "pasted_text",
    "seed_builtin",
    "legacy_backfill",
    "correction_feedback",
)

#: 编译运行状态机。
COMPILATION_RUN_STATUSES: tuple[str, ...] = (
    "pending",
    "parsing",
    "validating",
    "resolving",
    "ready_to_publish",
    "failed",
    "cancelled",
)

#: 候选修订状态机。
CANDIDATE_STATUSES: tuple[str, ...] = (
    "parsed",
    "validating",
    "self_repairing",
    "accepted",
    "escalated",
    "rejected",
)

#: 候选 / 修订来源。
REVISION_ORIGINS: tuple[str, ...] = (
    "compiler",
    "self_repair",
    "human_patch",
    "legacy_backfill",
)

#: 规则身份锚来源（只允许这三类）。
RULE_IDENTITY_ORIGINS: tuple[str, ...] = (
    "compiler",
    "legacy_backfill",
    "human",
)

#: Finding 类型词表（15 值）。必须与 ``tests/golden/golden_schema.FINDING_TYPES`` 一致，
#: 由 ``test_finding_vocabulary_matches_golden_schema`` 强制（黄金集只作为测试侧契约，
#: 生产代码不 import tests）。
FINDING_TYPES: tuple[str, ...] = (
    # 沿用 backend/app/schemas/rule.py DefectItem.type
    "ambiguous_reference",
    "incomplete_condition",
    "missing_value",
    "contradiction",
    "uncertainty",
    "format_violation",
    "logical_contradiction",
    "boundary_overlap",
    "redundant",
    # 重构新增
    "duplicate",
    "conflict",
    "source_uncovered",
    "ontology_collision",
    "evidence_plan_unresolved",
    "executability_violation",
)

FINDING_SEVERITIES: tuple[str, ...] = ("error", "warning", "info")

#: 原因码形态：小写蛇形、首字母为字母、≤48 字符（``rule_findings.reason_code`` 列宽）。
#: 原因码会进审计 ``metadata`` 与指标事件，是**有界入口**——服务层与入参契约共用这一条正则。
REASON_CODE_PATTERN_TEXT: str = r"^[a-z][a-z0-9_]{0,47}$"

#: Finding 生命周期状态（reopen 不是状态，是 open 的再次进入）。
FINDING_STATUSES: tuple[str, ...] = (
    "open",
    "auto_repairing",
    "verified_resolved",
    "escalated",
    "human_resolved",
    "waived",
    "rejected",
)

#: Finding 指向的目标种类。
#: ``need`` 由 E5.1 追加（``target_ref="need:<need_id>"``，对齐黄金集的 ``need:`` 形状）；
#: ``rule_findings.target_kind`` 列是 ``String(24)`` 且**无 DB CHECK** ⇒ 零迁移。
FINDING_TARGET_KINDS: tuple[str, ...] = (
    "candidate",
    "rule",
    "group",
    "source_block",
    "run",
    "ontology",
    "need",
)

#: 结构化提案种类（``proposals[].kind``，也是 ``recommended_action`` 的取值域）。
PROPOSAL_KINDS: tuple[str, ...] = (
    "ast_patch",
    "waiver",
    "reject",
    "recompile",
)

#: Resolution 动作词表。
RESOLUTION_ACTIONS: tuple[str, ...] = (
    "accept_auto_fix",
    "manual_ast_patch",
    "edit_source",
    "provide_term",
    "waive",
    "reject",
    "undo",
)

#: 处置主体：LLM 优先，人只处理 LLM 判不了的，系统负责确定性收尾。
RESOLVER_TYPES: tuple[str, ...] = ("llm", "human", "system")

RESOLUTION_VALIDATION_STATUSES: tuple[str, ...] = (
    "pending",
    "passed",
    "failed",
    "not_applicable",
)

#: 规则组组合逻辑（阈值仅 ``at_least`` 合法）。
GROUP_LOGICS: tuple[str, ...] = ("all", "any", "at_least")

#: 发布版本状态机。
VERSION_STATUSES: tuple[str, ...] = (
    "draft",
    "publishing",
    "published",
    "failed",
    "superseded",
)

VERSION_SOURCES: tuple[str, ...] = ("compiler", "legacy_backfill", "manual")

#: 发布后冻结的语义列（DB 触发器用 ``IS NOT DISTINCT FROM`` 逐列比对）。
#: 另见 guard 的版本冻结规则：除 ``status/superseded_at/superseded_by_version_id/updated_at``
#: 之外的所有列都不得变化（身份/审计列同样冻结）。
VERSION_FROZEN_COLUMNS: tuple[str, ...] = (
    "version_no",
    "parent_version_id",
    "content_hash",
    "schema_version",
    "source",
    "label",
    "published_at",
    "published_by",
    "publish_run_id",
    "error",
    "stats",
)

#: 发布版本允许变化的列（超集不在其中即拒绝）。
VERSION_MUTABLE_COLUMNS_ON_SUPERSEDE: tuple[str, ...] = (
    "status",
    "superseded_at",
    "superseded_by_version_id",
    "updated_at",
)

#: 没有 ``updated_at`` 的表（追加型 / 不可变）。
APPEND_ONLY_TABLES: tuple[str, ...] = (
    "rule_source_artifacts",
    "rule_identities",
    "rule_revisions",
    "rule_group_revisions",
    "rule_group_revision_items",
    "rule_compilation_stages",
    # E3.1（Q2）：执行计划行单次 INSERT 即终态；表由 create_all 建（模型在
    # ``models/execution_plan``），此处只登记"追加型 / 无 updated_at"这一语义。
    "rule_execution_plans",
)

#: 不可 UPDATE 的表（触发器永不放行）。
IMMUTABLE_TABLES: tuple[str, ...] = (
    "rule_revisions",
    "rule_group_revisions",
    "rule_group_revision_items",
    "rule_compilation_stages",
    # E3.1（Q2）：复用同一个 ``rule_lifecycle_immutable_guard`` 函数（函数数不变）。
    "rule_execution_plans",
)

JSONB_DEFAULT_OBJECT = text("'{}'::jsonb")
JSONB_DEFAULT_ARRAY = text("'[]'::jsonb")


class RuleLifecycleModel:
    """12 张生命周期表的公共标记（供守卫快速筛选，避免散落的 isinstance 列表）。"""

    __rule_lifecycle__ = True


def _rule_set_fk(table: str) -> ForeignKeyConstraint:
    """12 张表共用的 ``rule_set_id`` 复合外键（租户内一致性 + 级联清理）。"""

    return ForeignKeyConstraint(
        ["rule_set_id", "tenant_id"],
        ["rule_sets.id", "rule_sets.tenant_id"],
        name=f"fk_{table}_rule_set_tenant",
        ondelete="CASCADE",
        deferrable=True,
        initially="DEFERRED",
    )


def _tenant_unique(table: str) -> UniqueConstraint:
    """复合外键目标唯一键：``(id, tenant_id)``。"""

    return UniqueConstraint("id", "tenant_id", name=f"uq_{table}_id_tenant")


# ============================================================================
# ① rule_source_artifacts：原始材料（追加型，只存引用不存正文）
# ============================================================================


class RuleSourceArtifact(RuleLifecycleModel, TenantOwnedMixin, Base):
    """一份被导入的原始材料（文件 / 粘贴文本 / 内置种子 / 存量回填 / 修正反馈）。

    D2 裁决：**只存 ``storage_ref``，不存 inline 正文**（无损存储属 E4 范围）。
    ``metadata`` 列保存抽取侧的结构化事实（扩展名 / 工作表数 / 行数 / 声明的场景等）。
    """

    __tablename__ = "rule_source_artifacts"
    __table_args__ = (
        _tenant_unique("rule_source_artifacts"),
        _rule_set_fk("rule_source_artifacts"),
        UniqueConstraint(
            "rule_set_id",
            "content_hash",
            "extractor_version",
            name="uq_rule_source_artifacts_content",
        ),
        Index("ix_rule_source_artifacts_content_hash", "content_hash"),
        Index("ix_rule_source_artifacts_correlation_id", "correlation_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # upload_file / pasted_text / seed_builtin / legacy_backfill / correction_feedback
    source_type: Mapped[str] = mapped_column(String(32), nullable=False)
    file_name: Mapped[str] = mapped_column(
        String(512), nullable=False, server_default=text("''")
    )
    # 材料内容哈希（hash_artifact_bytes / hash_text_block 的产物）
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # 无损正文的存储引用（对象存储 / 本地路径）；E1.1 只存引用
    storage_ref: Mapped[str | None] = mapped_column(String(512), nullable=True)
    extractor_version: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'legacy-v1'"), default="legacy-v1"
    )
    # 列名为保留字 metadata；映射属性名 source_metadata
    source_metadata: Mapped[dict] = mapped_column(
        "metadata",
        JSONB,
        nullable=False,
        server_default=JSONB_DEFAULT_OBJECT,
        default=dict,
    )
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<RuleSourceArtifact {self.id} [{self.source_type}]>"


# ============================================================================
# ② rule_compilation_runs：一次编译运行
# ============================================================================


class RuleCompilationRun(RuleLifecycleModel, TenantOwnedMixin, Base):
    """一次"材料 → 候选规则"的编译运行（可重试 / 可自修复派生子运行）。

    ``model_snapshot`` / ``prompt_snapshot`` **只存标识与哈希**（不存提示词正文，
    更不存思维链）；``stats`` 键名对齐 E0.1 指标词表与 ``_compute_source_coverage``。
    """

    __tablename__ = "rule_compilation_runs"
    __table_args__ = (
        _tenant_unique("rule_compilation_runs"),
        _rule_set_fk("rule_compilation_runs"),
        ForeignKeyConstraint(
            ["source_artifact_id", "tenant_id"],
            ["rule_source_artifacts.id", "rule_source_artifacts.tenant_id"],
            name="fk_rule_compilation_runs_source_artifact_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        # 双 FK：复合 NO ACTION DEFERRED + 同列 SET NULL（父运行删除后子运行保留）
        ForeignKeyConstraint(
            ["parent_run_id", "tenant_id"],
            ["rule_compilation_runs.id", "rule_compilation_runs.tenant_id"],
            name="fk_rule_compilation_runs_parent_run_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        Index(
            "uq_rule_compilation_runs_idempotency",
            "tenant_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index("ix_rule_compilation_runs_source_artifact_id", "source_artifact_id"),
        Index("ix_rule_compilation_runs_status", "status"),
        Index("ix_rule_compilation_runs_parent_run_id", "parent_run_id"),
        Index("ix_rule_compilation_runs_correlation_id", "correlation_id"),
        Index("ix_rule_compilation_runs_idempotency_key", "idempotency_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    source_artifact_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    parent_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        # 单列 FK 提供 SET NULL 语义；复合 FK（__table_args__）保证租户一致
        # 且为 NO ACTION DEFERRED。直接给复合 FK 写 SET NULL 会连 tenant_id 一起置空。
        ForeignKey("rule_compilation_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=text("'pending'"), default="pending"
    )
    # {"provider":...,"model":...,"temperature":0.2,"prompt_template_keys":[...]}
    model_snapshot: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    # {"template_id":...,"template_version":...,"rendered_sha256":...}（只存哈希与版本）
    prompt_snapshot: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    # 启动时的实验开关快照（与 E0.1 三张任务表同一词汇）
    feature_flags_snapshot: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    skill_snapshot: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_ARRAY, default=list
    )
    pipeline_version: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'legacy-v1'"), default="legacy-v1"
    )
    # {"source_blocks":42,"clauses":30,"candidates":28,...}
    stats: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    correlation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<RuleCompilationRun {self.id} [{self.status}]>"


# ============================================================================
# ③ candidate_rule_revisions：候选规则修订
# ============================================================================


class CandidateRuleRevision(RuleLifecycleModel, TenantOwnedMixin, Base):
    """编译器（或自修复 / 人工补丁）产出的候选规则修订。

    D11 裁决：``fingerprint`` **不做唯一**——重复候选由 E2.5 落 ``duplicate`` Finding。
    """

    __tablename__ = "candidate_rule_revisions"
    __table_args__ = (
        _tenant_unique("candidate_rule_revisions"),
        _rule_set_fk("candidate_rule_revisions"),
        ForeignKeyConstraint(
            ["run_id", "tenant_id"],
            ["rule_compilation_runs.id", "rule_compilation_runs.tenant_id"],
            name="fk_candidate_rule_revisions_run_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["parent_candidate_id", "tenant_id"],
            ["candidate_rule_revisions.id", "candidate_rule_revisions.tenant_id"],
            name="fk_candidate_rule_revisions_parent_candidate_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        UniqueConstraint(
            "run_id", "candidate_no", name="uq_candidate_rule_revisions_run_no"
        ),
        CheckConstraint("candidate_no >= 1", name="ck_candidate_rule_revisions_no"),
        Index("ix_candidate_rule_revisions_run_id", "run_id"),
        Index("ix_candidate_rule_revisions_status", "status"),
        Index("ix_candidate_rule_revisions_fingerprint", "fingerprint"),
        Index("ix_candidate_rule_revisions_parent_candidate_id", "parent_candidate_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    candidate_no: Mapped[int] = mapped_column(Integer, nullable=False)
    schema_version: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'2.0'"), default="2.0"
    )
    # 规范化 AST（结构见 docs ... E2.1；E1.1 不做字段级校验，只做 JSONB 键策略）
    canonical_ast: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # [{"artifact_id":...,"source_key":...,"block":"b1","text_sha256":"<64hex>","quote":"..."}]
    source_refs: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_ARRAY, default=list
    )
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=text("'parsed'"), default="parsed"
    )
    # 双 FK：复合 NO ACTION DEFERRED + 同列 SET NULL（父候选删除后子候选保留）
    parent_candidate_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("candidate_rule_revisions.id", ondelete="SET NULL"),
        nullable=True,
    )
    origin: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=text("'compiler'"), default="compiler"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<CandidateRuleRevision {self.id} #{self.candidate_no} [{self.status}]>"


# ============================================================================
# ④ rule_findings：问题（稳定指纹去重 / reopen）
# ============================================================================


class RuleFinding(RuleLifecycleModel, TenantOwnedMixin, Base):
    """一条 Finding：编译 / 校验 / 冲突检查发现的问题，按稳定指纹唯一。

    ``uq_rule_findings_identity (tenant_id, rule_set_id, fingerprint)`` 是**普通唯一约束**
    （不是部分索引）：被 reject/waive 的同一问题再次出现时要 reopen 同一行，而不是新插一行。
    """

    __tablename__ = "rule_findings"
    __table_args__ = (
        _tenant_unique("rule_findings"),
        _rule_set_fk("rule_findings"),
        ForeignKeyConstraint(
            ["run_id", "tenant_id"],
            ["rule_compilation_runs.id", "rule_compilation_runs.tenant_id"],
            name="fk_rule_findings_run_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["first_seen_run_id", "tenant_id"],
            ["rule_compilation_runs.id", "rule_compilation_runs.tenant_id"],
            name="fk_rule_findings_first_seen_run_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["candidate_id", "tenant_id"],
            ["candidate_rule_revisions.id", "candidate_rule_revisions.tenant_id"],
            name="fk_rule_findings_candidate_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        UniqueConstraint(
            "tenant_id",
            "rule_set_id",
            "fingerprint",
            name="uq_rule_findings_identity",
        ),
        CheckConstraint(
            "severity IN ('error', 'warning', 'info')",
            name="ck_rule_findings_severity",
        ),
        # E2.7 直查"当前阻塞项"：只索引 open 且 blocking 的行
        Index(
            "ix_rule_findings_open_blocking",
            "run_id",
            postgresql_where=text("blocking AND status = 'open'"),
        ),
        Index("ix_rule_findings_status", "status"),
        Index("ix_rule_findings_type", "type"),
        Index("ix_rule_findings_reason_code", "reason_code"),
        Index("ix_rule_findings_cluster_key", "cluster_key"),
        Index("ix_rule_findings_candidate_id", "candidate_id"),
        Index("ix_rule_findings_rule_set_id", "rule_set_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # 最近一次检出该问题的运行
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # 首次检出（reopen 时保留）
    first_seen_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    candidate_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    # 15 值词表，见 FINDING_TYPES
    type: Mapped[str] = mapped_column(String(48), nullable=False)
    severity: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'info'"), default="info"
    )
    blocking: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    # 宽度 24：状态词表里的 verified_resolved 有 17 字符，VARCHAR(16) 装不下
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=text("'open'"), default="open"
    )
    reason_code: Mapped[str] = mapped_column(String(48), nullable=False)
    # candidate / rule / group / source_block / run / ontology
    target_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    target_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    # [{"kind":"source_span|ast_diff|conflict_pair|ontology_ref|validator_rule","ref":{...}}]
    evidence: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_ARRAY, default=list
    )
    # [{"proposal_id":"p1","kind":"ast_patch","patch":{...},"confidence":0.82}]
    proposals: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_ARRAY, default=list
    )
    recommended_action: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # {"affected_candidate_ids":[...],"risk_level":"low|medium|high","bulkable":true}
    impact: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    cluster_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    confidence_gap: Mapped[float | None] = mapped_column(Float, nullable=True)
    reopen_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<RuleFinding {self.id} {self.type}/{self.severity} [{self.status}]>"


# ============================================================================
# ⑤ finding_resolutions：处置记录
# ============================================================================


class FindingResolution(RuleLifecycleModel, TenantOwnedMixin, Base):
    """对一条 Finding 的处置（LLM / 人 / 系统），带校验结果与撤销链。

    ``ck_finding_resolutions_waiver_complete`` 把 E1.2 的业务规则（waive 必须有
    适用范围、理由、操作者）下沉为 DB 不变量，避免"静默豁免"。
    """

    __tablename__ = "finding_resolutions"
    __table_args__ = (
        _tenant_unique("finding_resolutions"),
        _rule_set_fk("finding_resolutions"),
        ForeignKeyConstraint(
            ["finding_id", "tenant_id"],
            ["rule_findings.id", "rule_findings.tenant_id"],
            name="fk_finding_resolutions_finding_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["reverts_resolution_id", "tenant_id"],
            ["finding_resolutions.id", "finding_resolutions.tenant_id"],
            name="fk_finding_resolutions_reverts_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        CheckConstraint(
            "resolver_type IN ('llm', 'human', 'system')",
            name="ck_finding_resolutions_resolver_type",
        ),
        CheckConstraint(
            "action <> 'waive' OR (applicability <> '{}'::jsonb "
            "AND rationale <> '{}'::jsonb AND resolver_id IS NOT NULL)",
            name="ck_finding_resolutions_waiver_complete",
        ),
        Index("ix_finding_resolutions_finding_id", "finding_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    finding_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # accept_auto_fix / manual_ast_patch / edit_source / provide_term / waive / reject / undo
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    patch: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    rationale: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    applicability: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    impact_snapshot: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    validation: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    # llm / human / system
    resolver_type: Mapped[str] = mapped_column(String(16), nullable=False)
    resolver_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    validation_status: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=text("'pending'"), default="pending"
    )
    # 双 FK：复合 NO ACTION DEFERRED + 同列 SET NULL（被撤销的处置行删除后保留本次处置）
    reverts_resolution_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("finding_resolutions.id", ondelete="SET NULL"),
        nullable=True,
    )
    validated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<FindingResolution {self.id} {self.action}/{self.resolver_type}>"


# ============================================================================
# ⑥ rule_identities：不可变身份锚
# ============================================================================


class RuleIdentity(RuleLifecycleModel, TenantOwnedMixin, Base):
    """规则的稳定身份（``rule_key``）；语义全部在不可变的 ``RuleRevision`` 上。"""

    __tablename__ = "rule_identities"
    __table_args__ = (
        _tenant_unique("rule_identities"),
        _rule_set_fk("rule_identities"),
        UniqueConstraint("rule_set_id", "rule_key", name="uq_rule_identities_rule_key"),
        Index(
            "uq_rule_identities_rule_no",
            "rule_set_id",
            "rule_no",
            unique=True,
            postgresql_where=text("rule_no IS NOT NULL"),
        ),
        CheckConstraint(
            "rule_no IS NULL OR rule_no >= 1", name="ck_rule_identities_rule_no"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    rule_key: Mapped[str] = mapped_column(String(128), nullable=False)
    # 对外展示的规则流水号（NULL = 尚未分配）
    rule_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # compiler / legacy_backfill / human
    origin: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=text("'compiler'"), default="compiler"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<RuleIdentity {self.rule_key}>"


# ============================================================================
# ⑦ rule_revisions：不可变规则修订
# ============================================================================


class RuleRevision(RuleLifecycleModel, TenantOwnedMixin, Base):
    """规则的**不可变**修订：只能新增，不能 UPDATE / DELETE（发布与回滚都靠新修订）。"""

    __tablename__ = "rule_revisions"
    __table_args__ = (
        _tenant_unique("rule_revisions"),
        _rule_set_fk("rule_revisions"),
        ForeignKeyConstraint(
            ["rule_identity_id", "tenant_id"],
            ["rule_identities.id", "rule_identities.tenant_id"],
            name="fk_rule_revisions_identity_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["created_from_candidate_id", "tenant_id"],
            ["candidate_rule_revisions.id", "candidate_rule_revisions.tenant_id"],
            name="fk_rule_revisions_created_from_candidate_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        UniqueConstraint(
            "rule_identity_id", "revision_no", name="uq_rule_revisions_identity_no"
        ),
        CheckConstraint("revision_no >= 1", name="ck_rule_revisions_revision_no"),
        Index("ix_rule_revisions_content_hash", "content_hash"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    rule_identity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    revision_no: Mapped[int] = mapped_column(Integer, nullable=False)
    schema_version: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'2.0'"), default="2.0"
    )
    canonical_ast: Mapped[dict] = mapped_column(JSONB, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # 双 FK：复合 NO ACTION DEFERRED + 同列 SET NULL（候选被清理后修订仍不可变留存）
    created_from_candidate_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("candidate_rule_revisions.id", ondelete="SET NULL"),
        nullable=True,
    )
    origin: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=text("'compiler'"), default="compiler"
    )
    # 存量未编译规则：AST 只保留原文与来源，参与执行但不参与确定性算子
    legacy_uncompiled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<RuleRevision {self.id} #{self.revision_no}>"


# ============================================================================
# ⑧ rule_group_revisions：不可变规则组修订
# ============================================================================


class RuleGroupRevision(RuleLifecycleModel, TenantOwnedMixin, Base):
    """规则组的**不可变**修订（``all`` / ``any`` / ``at_least``）。

    D12 裁决：不为 group 建独立 identity 表，``group_key + revision_no`` 足够。
    不存 ``content_hash``（按需用 ``hash_group_revision`` 计算）。
    """

    __tablename__ = "rule_group_revisions"
    __table_args__ = (
        _tenant_unique("rule_group_revisions"),
        _rule_set_fk("rule_group_revisions"),
        UniqueConstraint(
            "rule_set_id",
            "group_key",
            "revision_no",
            name="uq_rule_group_revisions_key_no",
        ),
        CheckConstraint(
            "logic IN ('all', 'any', 'at_least')", name="ck_rule_group_revisions_logic"
        ),
        CheckConstraint(
            "((logic = 'at_least' AND threshold IS NOT NULL AND threshold >= 1) "
            "OR (logic <> 'at_least' AND threshold IS NULL))",
            name="ck_rule_group_revisions_threshold",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    group_key: Mapped[str] = mapped_column(String(128), nullable=False)
    revision_no: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1"), default=1
    )
    logic: Mapped[str] = mapped_column(String(16), nullable=False)
    threshold: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provenance: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_ARRAY, default=list
    )
    origin: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=text("'compiler'"), default="compiler"
    )
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<RuleGroupRevision {self.group_key} #{self.revision_no} {self.logic}>"


# ============================================================================
# ⑨ rule_group_revision_items：不可变组成员
# ============================================================================


class RuleGroupRevisionItem(RuleLifecycleModel, TenantOwnedMixin, Base):
    """规则组修订的成员（有序）。成员只能指向不可变的 ``RuleRevision``。"""

    __tablename__ = "rule_group_revision_items"
    __table_args__ = (
        _tenant_unique("rule_group_revision_items"),
        _rule_set_fk("rule_group_revision_items"),
        ForeignKeyConstraint(
            ["group_revision_id", "tenant_id"],
            ["rule_group_revisions.id", "rule_group_revisions.tenant_id"],
            name="fk_rule_group_revision_items_group_revision_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["rule_revision_id", "tenant_id"],
            ["rule_revisions.id", "rule_revisions.tenant_id"],
            name="fk_rule_group_revision_items_rule_revision_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        UniqueConstraint(
            "group_revision_id", "ordinal", name="uq_rule_group_revision_items_ordinal"
        ),
        UniqueConstraint(
            "group_revision_id",
            "rule_revision_id",
            name="uq_rule_group_revision_items_member",
        ),
        CheckConstraint("ordinal >= 1", name="ck_rule_group_revision_items_ordinal"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    group_revision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    rule_revision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<RuleGroupRevisionItem {self.group_revision_id}#{self.ordinal}>"


# ============================================================================
# ⑩ rule_set_versions：草稿可变 / 发布后冻结
# ============================================================================


class RuleSetVersion(RuleLifecycleModel, TenantOwnedMixin, Base):
    """规则集的一个发布版本。

    - **INSERT 只能以 ``draft`` 创建**：``publishing/published/failed/superseded``
      只能由 UPDATE 到达（DB 触发器 ``trg_rule_set_versions_insert_guard``；存量回填
      走维护上下文）。
    - 草稿（``draft``）与发布中（``publishing``）全列可改；
    - 发布后（``published`` / ``superseded``）只允许 ``status → superseded``
      （D13：E1.4 回滚必须显式开启维护上下文）。
    - ``UNIQUE (rule_set_id) WHERE status = 'published'`` 是 DB 级"每规则集唯一已发布"
      闸门（D4）。

    **发布两步法（不可协商）**：部分唯一索引在 PG 里**不能** DEFERRABLE，因此发布事务
    必须分成两次 flush，否则同一 flush 内两行 UPDATE 的执行顺序不确定，会撞
    ``uq_rule_set_versions_published``::

        old.status = "superseded"; old.superseded_at = now(); session.flush()  # ① 先腾位
        new.status = "published";  new.published_at = now(); session.commit()  # ② 再上位

    对应回归用例 ``test_publish_requires_supersede_then_publish_two_step``。
    """

    __tablename__ = "rule_set_versions"
    __table_args__ = (
        _tenant_unique("rule_set_versions"),
        _rule_set_fk("rule_set_versions"),
        ForeignKeyConstraint(
            ["publish_run_id", "tenant_id"],
            ["rule_compilation_runs.id", "rule_compilation_runs.tenant_id"],
            name="fk_rule_set_versions_publish_run_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["parent_version_id", "tenant_id"],
            ["rule_set_versions.id", "rule_set_versions.tenant_id"],
            name="fk_rule_set_versions_parent_version_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["superseded_by_version_id", "tenant_id"],
            ["rule_set_versions.id", "rule_set_versions.tenant_id"],
            name="fk_rule_set_versions_superseded_by_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        UniqueConstraint(
            "rule_set_id", "version_no", name="uq_rule_set_versions_rule_set_version_no"
        ),
        Index(
            "uq_rule_set_versions_publishing",
            "rule_set_id",
            unique=True,
            postgresql_where=text("status = 'publishing'"),
        ),
        Index(
            "uq_rule_set_versions_published",
            "rule_set_id",
            unique=True,
            postgresql_where=text("status = 'published'"),
        ),
        CheckConstraint("version_no >= 1", name="ck_rule_set_versions_version_no"),
        CheckConstraint(
            "status NOT IN ('published', 'superseded') OR published_at IS NOT NULL",
            name="ck_rule_set_versions_published_at",
        ),
        Index("ix_rule_set_versions_status", "status"),
        Index("ix_rule_set_versions_publish_run_id", "publish_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    # 双 FK：复合 NO ACTION DEFERRED + 同列 SET NULL（父版本行删除后保留本版本）
    parent_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("rule_set_versions.id", ondelete="SET NULL"),
        nullable=True,
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'draft'"), default="draft"
    )
    schema_version: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'2.0'"), default="2.0"
    )
    # compiler / legacy_backfill / manual
    source: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=text("'compiler'"), default="compiler"
    )
    # E1.4 置 'legacy_v0' 等人工可读标签
    label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    published_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    publish_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    stats: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 双 FK：复合 NO ACTION DEFERRED + 同列 SET NULL（取代它的版本删除后保留事实）
    superseded_by_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("rule_set_versions.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<RuleSetVersion {self.id} v{self.version_no} [{self.status}]>"


# ============================================================================
# ⑪ rule_set_version_items：发布版本的成员
# ============================================================================


class RuleSetVersionItem(RuleLifecycleModel, TenantOwnedMixin, Base):
    """发布版本的一个成员：要么一条 ``RuleRevision``，要么一个 ``RuleGroupRevision``。"""

    __tablename__ = "rule_set_version_items"
    __table_args__ = (
        _tenant_unique("rule_set_version_items"),
        _rule_set_fk("rule_set_version_items"),
        ForeignKeyConstraint(
            ["rule_set_version_id", "tenant_id"],
            ["rule_set_versions.id", "rule_set_versions.tenant_id"],
            name="fk_rule_set_version_items_version_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["rule_revision_id", "tenant_id"],
            ["rule_revisions.id", "rule_revisions.tenant_id"],
            name="fk_rule_set_version_items_rule_revision_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["rule_group_revision_id", "tenant_id"],
            ["rule_group_revisions.id", "rule_group_revisions.tenant_id"],
            name="fk_rule_set_version_items_group_revision_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        UniqueConstraint(
            "rule_set_version_id", "ordinal", name="uq_rule_set_version_items_ordinal"
        ),
        UniqueConstraint(
            "rule_set_version_id",
            "rule_revision_id",
            name="uq_rule_set_version_items_rule",
        ),
        UniqueConstraint(
            "rule_set_version_id",
            "rule_group_revision_id",
            name="uq_rule_set_version_items_group",
        ),
        CheckConstraint(
            "(rule_revision_id IS NULL) <> (rule_group_revision_id IS NULL)",
            name="ck_rule_set_version_items_one_member",
        ),
        CheckConstraint("ordinal >= 1", name="ck_rule_set_version_items_ordinal"),
        Index("ix_rule_set_version_items_rule_set_version_id", "rule_set_version_id"),
        Index("ix_rule_set_version_items_rule_revision_id", "rule_revision_id"),
        Index(
            "ix_rule_set_version_items_rule_group_revision_id", "rule_group_revision_id"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    rule_set_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    rule_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    rule_group_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true"), default=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<RuleSetVersionItem {self.rule_set_version_id}#{self.ordinal}>"


# ============================================================================
# ⑫ rule_compilation_stages：编译阶段记录（Task E2.3；追加型 / 永不 UPDATE）
# ============================================================================


class RuleCompilationStage(RuleLifecycleModel, TenantOwnedMixin, Base):
    """一次编译运行里**一个阶段的一次尝试**（Task E2.3，Q1 裁决）。

    - **追加型 + 不可变**：阶段返回后单次 INSERT 即终态（``ok|degraded|failed|skipped``，
    词表在 ``services/rule_compiler_stages.py``），没有 ``updated_at``，UPDATE / DELETE
    由 ORM 守卫与 DB 触发器（复用 E1.1 现成的 ``rule_lifecycle_immutable_guard``）双重拒绝。
    理由：逐阶段独立成行才能按 ``(run, stage, attempt)`` 查询与幂等，JSONB 列做不到"部分写入"；
    R2 裁决接受"崩在中途时靠 run.status/error 可见"，不引入状态类 UPDATE。
    - ``candidate_id`` 为空 = **批级**行（parser / 覆盖门这类不针对单个候选的结论）。
    - 两个**部分唯一索引**是阶段级幂等的 DB 兜底：同 ``(run, stage, attempt)`` 的批级行、
      同 ``(run, stage, attempt, candidate)`` 的候选行各只允许一条；重复执行用
      ``ON CONFLICT DO NOTHING`` 跳过。
    - **不给 ``stage`` / ``status`` 加 CHECK**：E2.4–E2.6 会继续新增阶段与状态。
    - ``payload`` / ``model_snapshot`` / ``prompt_snapshot`` 只放结构化事实与哈希
      （不存提示词正文、不存思维链；思维链键黑名单同样适用于本表）。
    """

    __tablename__ = "rule_compilation_stages"
    __table_args__ = (
        _tenant_unique("rule_compilation_stages"),
        _rule_set_fk("rule_compilation_stages"),
        ForeignKeyConstraint(
            ["run_id", "tenant_id"],
            ["rule_compilation_runs.id", "rule_compilation_runs.tenant_id"],
            name="fk_rule_compilation_stages_run_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["candidate_id", "tenant_id"],
            ["candidate_rule_revisions.id", "candidate_rule_revisions.tenant_id"],
            name="fk_rule_compilation_stages_candidate_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        Index(
            "uq_rule_compilation_stages_batch",
            "run_id",
            "stage",
            "attempt",
            unique=True,
            postgresql_where=text("candidate_id IS NULL"),
        ),
        Index(
            "uq_rule_compilation_stages_candidate",
            "run_id",
            "stage",
            "attempt",
            "candidate_id",
            unique=True,
            postgresql_where=text("candidate_id IS NOT NULL"),
        ),
        Index("ix_rule_compilation_stages_run_id", "run_id"),
        Index("ix_rule_compilation_stages_stage", "stage"),
        Index("ix_rule_compilation_stages_reason_code", "reason_code"),
        CheckConstraint("attempt >= 1", name="ck_rule_compilation_stages_attempt"),
        CheckConstraint("llm_calls >= 0", name="ck_rule_compilation_stages_llm_calls"),
        CheckConstraint("duration_ms >= 0", name="ck_rule_compilation_stages_duration_ms"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # NULL = 批级阶段行（parser / 覆盖门等）
    candidate_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    # parser / atomic_splitter / critic / validator / self_repair / semantic_dedup / finding
    # （词表在服务层 ``rule_compiler_stages.COMPILER_STAGES``；本列刻意不设 CHECK，
    #   E2.5 新增 semantic_dedup 属零迁移变更）
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    attempt: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1"), default=1
    )
    # ok / degraded / failed / skipped
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    reason_code: Mapped[str | None] = mapped_column(String(48), nullable=True)
    # 阶段输入 / 输出的规范化摘要（sha256），供复现与漂移观测
    input_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    output_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    model_snapshot: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    prompt_snapshot: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    llm_calls: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    duration_ms: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<RuleCompilationStage {self.run_id} {self.stage}#{self.attempt}"
            f" [{self.status}]>"
        )


#: 12 张生命周期表（迁移、守卫、测试共同引用这一个元组）。
RULE_LIFECYCLE_TABLES: tuple[str, ...] = (
    "rule_source_artifacts",
    "rule_compilation_runs",
    "candidate_rule_revisions",
    "rule_findings",
    "finding_resolutions",
    "rule_identities",
    "rule_revisions",
    "rule_group_revisions",
    "rule_group_revision_items",
    "rule_set_versions",
    "rule_set_version_items",
    "rule_compilation_stages",
)

#: 12 个模型类（顺序与依赖一致，便于按序建行）。
RULE_LIFECYCLE_MODELS: tuple[type[Base], ...] = (
    RuleSourceArtifact,
    RuleCompilationRun,
    CandidateRuleRevision,
    RuleFinding,
    FindingResolution,
    RuleIdentity,
    RuleRevision,
    RuleGroupRevision,
    RuleGroupRevisionItem,
    RuleSetVersion,
    RuleSetVersionItem,
    RuleCompilationStage,
)
