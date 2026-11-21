# -*- coding: utf-8 -*-
"""执行计划的事实底座：``rule_execution_plans``（Task E3.1 / C1，Q2 裁决）。

**为什么要有这张表**（Q2）：E3.2 的"从版本可重建图"不能只靠纯函数——编译器代码本身
是变量，历史版本重放会得到另一个计划；E3.3 要读**冻结的计划事实**；E3.4 要可机械查询
（覆盖数 / 无计划数 / semantic 数）。代价是 1 张表 + 迁移 + 不可变触发器 + 发布事务里
多一次批量 INSERT，Q2 判定这个代价必须付。

**12 → 13 的登记方式**（与 :mod:`app.models.rule_lifecycle` 的 12 张表区分开）：

- 本表**不进** ``RULE_LIFECYCLE_TABLES`` / ``RULE_LIFECYCLE_MODELS``：那 12 张表是
  E1.1 的编译生命周期底座（迁移 ``rule_lifecycle_v2`` 负责建表）；本表与 ``rules``
  同裁决——**表由 ``create_all`` 建**（模型在 ``models/__init__`` 注册即进 metadata），
  迁移 ``rule_execution_plan_v1`` 只补索引。
- 但它在**不可变性语义**上属于同一族，因此登记进 ``APPEND_ONLY_TABLES`` /
  ``IMMUTABLE_TABLES``（词表在 ``rule_lifecycle``）与 ``IMMUTABLE_MODELS``（ORM 守卫），
  并由 ``TRIGGER_SPECS`` **复用既有** ``rule_lifecycle_immutable_guard`` 函数装上第 9 个
  触发器（函数数不变：3 个）。

**为什么行不可变**：计划是"某个修订在某个编译器版本下的执行事实"。发布后允许 UPDATE
等于允许悄悄换执行语义（历史审查结论无法对账）。修订变了就发新修订 + 新计划行。

**为什么没有 ``updated_at``**：追加型表（单次 INSERT 即终态），与 6 张追加型生命周期表
同口径（``APPEND_ONLY_TABLES`` 的判据就是"没有 updated_at"）。

**不存 uuid / 时间戳 / run_id 于计划体**：``plan`` 是**纯内容**（可重放、可哈希），
运行时身份只出现在表列上（``created_by`` / ``created_at`` / 外键）。
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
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

#: 计划 schema 版本（进 ``plan_schema_version`` 列与计划体；改动计划结构必须升版）。
PLAN_SCHEMA_VERSION: str = "1.0"

#: 编译器版本（进 ``compiler_version`` 列与计划体；改映射表必须升版，
#: 由 ``rule_execution_compiler.MAPPING_FINGERPRINT`` 的冻结测试钉住）。
COMPILER_VERSION: str = "rule_execution_compiler/1"

#: 计划状态词表（三值，**不含** ``semantic``：语义计划与降级语义统一为
#: ``downgraded_semantic``——"谁需要 LLM 裁决"是一件事，降级原因进 Finding）。
PLAN_STATUSES: tuple[str, ...] = ("compiled", "downgraded_semantic", "non_executable")

#: 计划行状态列的宽度：``downgraded_semantic``（19 字符）必须装得下。
PLAN_STATUS_MAX_LENGTH: int = 24

#: 4 个幂等索引：``(索引名, DDL)``。模型 ``__table_args__`` 与迁移
#: ``migrations/rule_execution_plan_v1`` **共用同一组名字**（测试对账防漂移）：
#: 结构快照测试要求"纯 create_all"与"迁移重建"两条路径落到同一结构，因此这里的
#: DDL 必须与 SQLAlchemy 由 ``Index(...)`` 生成的形态一致（普通/唯一索引，无部分谓词）。
EXECUTION_PLAN_INDEXES: tuple[tuple[str, str], ...] = (
    (
        "uq_rule_execution_plans_revision_version",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_rule_execution_plans_revision_version "
        "ON rule_execution_plans "
        "(tenant_id, rule_revision_id, plan_schema_version, compiler_version)",
    ),
    (
        "ix_rule_execution_plans_set_status",
        "CREATE INDEX IF NOT EXISTS ix_rule_execution_plans_set_status "
        "ON rule_execution_plans (tenant_id, rule_set_id, status)",
    ),
    (
        "ix_rule_execution_plans_plan_hash",
        "CREATE INDEX IF NOT EXISTS ix_rule_execution_plans_plan_hash "
        "ON rule_execution_plans (plan_hash)",
    ),
    (
        "ix_rule_execution_plans_tenant_rule_key",
        "CREATE INDEX IF NOT EXISTS ix_rule_execution_plans_tenant_rule_key "
        "ON rule_execution_plans (tenant_id, rule_key)",
    ),
)

#: 索引名集合（迁移与模型两侧共用；测试断言两处名字一致）。
EXECUTION_PLAN_INDEX_NAMES: tuple[str, ...] = tuple(
    name for name, _ddl in EXECUTION_PLAN_INDEXES
)

#: JSONB 默认值（与 ``rule_lifecycle`` 同口径：服务端默认 + Python 默认双保险）。
JSONB_DEFAULT_OBJECT = text("'{}'::jsonb")
JSONB_DEFAULT_ARRAY = text("'[]'::jsonb")


class RuleExecutionPlan(TenantOwnedMixin, Base):
    """一条不可变的执行计划行（一个修订 × 一个 schema 版本 × 一个编译器版本）。

    - ``plan`` 是**完整计划树**（JSONB）；``plan_hash`` 是 ``sha256(canonical_json(计划
      的哈希字段))``，**绝不**进 ``RuleRevision.content_hash`` / ``hash_version_content``
      （Q7：后者已固定，改它会判死全部已发布版本）。
    - ``content_hash`` 与修订对账（发布侧用它证明"这一行对应哪个修订内容"）。
    - ``compat`` 是 legacy 兼容视图（``legacy_expressible`` / ``legacy_edges`` /
      ``skipped`` / ``operator_alias``，Q6）；``legacy_edges`` 为空数组即"不产旧边"。
    - ``findings`` 是计划级 Finding（``e31_*``，纯数据；落库由 C4/C5 的 Finding 通道负责）。
    - 唯一键 ``(tenant_id, rule_revision_id, plan_schema_version, compiler_version)``：
      同一修订同一编译器只允许一条计划行（重复编译是幂等 INSERT 冲突，不是新事实）。
    - ``rule_revision_id`` 的复合外键是 ``NO ACTION DEFERRED``：被计划引用的修订不允许
      被删除（计划是不可变事实，不允许出现悬挂引用）；``rule_set_id`` 仍是 CASCADE，
      规则集整体清理时一并清理（触发器 DELETE 分支与本表同语义）。
    """

    __tablename__ = "rule_execution_plans"
    __table_args__ = (
        UniqueConstraint("id", "tenant_id", name="uq_rule_execution_plans_id_tenant"),
        ForeignKeyConstraint(
            ["rule_set_id", "tenant_id"],
            ["rule_sets.id", "rule_sets.tenant_id"],
            name="fk_rule_execution_plans_rule_set_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["rule_revision_id", "tenant_id"],
            ["rule_revisions.id", "rule_revisions.tenant_id"],
            name="fk_rule_execution_plans_revision_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        Index(
            "uq_rule_execution_plans_revision_version",
            "tenant_id",
            "rule_revision_id",
            "plan_schema_version",
            "compiler_version",
            unique=True,
        ),
        Index("ix_rule_execution_plans_set_status", "tenant_id", "rule_set_id", "status"),
        Index("ix_rule_execution_plans_plan_hash", "plan_hash"),
        Index("ix_rule_execution_plans_tenant_rule_key", "tenant_id", "rule_key"),
        CheckConstraint("node_count >= 0", name="ck_rule_execution_plans_node_count"),
        # ``status`` 刻意**不设 CHECK**（与 ``rule_compilation_stages.stage`` 同裁决）：
        # 词表在服务层（``PLAN_STATUSES``），演进时零迁移。
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_set_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    rule_revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # 规则身份键（发布侧已分配的 rule_key；计划行据此可按规则聚合查询）
    rule_key: Mapped[str] = mapped_column(String(160), nullable=False)
    # 编译器产物里的原子 ID（可空：legacy 回填的修订可能没有 atomic_id）
    atomic_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    plan_schema_version: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        server_default=text(f"'{PLAN_SCHEMA_VERSION}'"),
        default=PLAN_SCHEMA_VERSION,
    )
    compiler_version: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        server_default=text(f"'{COMPILER_VERSION}'"),
        default=COMPILER_VERSION,
    )
    # 与 rule_revisions.content_hash 对账（同一修订内容 ⇒ 同一值）
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # sha256(canonical_json(计划哈希字段))；**不得**混入 RuleRevision.content_hash
    plan_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # compiled / downgraded_semantic / non_executable（见 PLAN_STATUSES）
    status: Mapped[str] = mapped_column(String(PLAN_STATUS_MAX_LENGTH), nullable=False)
    # planner.deterministic.v1 / planner.semantic.v1 / planner.hybrid.v1
    planner: Mapped[str] = mapped_column(String(32), nullable=False)
    # 计划根的执行原语（semantic 计划为 "semantic"；non_executable 为 NULL）
    root_primitive: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # {原语: 出现次数}（E3.4 的机械查询口径）
    primitive_histogram: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    node_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    # 完整计划树（纯内容：无 uuid / 时间戳 / run_id / candidate_id）
    plan: Mapped[dict] = mapped_column(JSONB, nullable=False)
    # legacy 兼容视图（Q6）
    compat: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    # 计划级 Finding（e31_*，纯数据）
    findings: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_ARRAY, default=list
    )
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<RuleExecutionPlan {self.rule_key} {self.plan_schema_version}"
            f"@{self.compiler_version} [{self.status}]>"
        )


__all__ = [
    "COMPILER_VERSION",
    "EXECUTION_PLAN_INDEXES",
    "EXECUTION_PLAN_INDEX_NAMES",
    "PLAN_SCHEMA_VERSION",
    "PLAN_STATUSES",
    "PLAN_STATUS_MAX_LENGTH",
    "RuleExecutionPlan",
]
