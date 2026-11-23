# -*- coding: utf-8 -*-
"""修正事件 → 修正知识 的数据底座（Task E7.1 / C1，Q2–Q9 裁决）。

**要解决的问题**（现状取证，见 ``services/correction_ledger.py:89-91``）：
旧 ``llm_corrections`` 的去重签名 ``sha1(scope|rule_set_id|field|before|after)`` **只含 5 项**，
``review_judge`` 路径又**不传** ``rule_set_id`` ⇒ ``(this_rule, 增值税发票, 容差内)`` 与
``(tenant, 代理协议, 口径统一)`` 得到**同一个 sha1**，命中即合并：``hit_count += 1``，
且 ``if context and not row.context`` ⇒ **首写者胜，后续业务原因全部丢弃**。
修正知识化的第一步是**先把事件记全**：一次修正一行、永不合并、永不改写。

三张表（Q3 裁决：**不采用单表**——``applicability`` 若同表就要同时承担"人声明的范围（不可变）"
与"LLM 泛化的范围（可变）"两义；也**不采用"事件表开 NULL→值的窄更新后门"**——那会让 E7.2
反过来改写"不可变"表）：

1. :class:`CorrectionEvent` ``correction_events`` —— **不可变事实**，本任务**唯一有写者**的表
   （写者 = ``services.correction_ledger.record_correction``，**每次调用追加一行**）；
2. :class:`CorrectionKnowledge` ``correction_knowledge`` —— 9 值状态机的**知识行**，
   **本任务零行、零写者**（E7.2 聚类、E7.3 晋升）；
3. :class:`CorrectionKnowledgeEvent` ``correction_knowledge_events`` —— 归属行 + E7.2 的判同证据，
   **本任务零行、零写者**。

设计约束（本模块是这三张表的**唯一结构来源**；迁移 ``migrations/correction_knowledge_v2``
只做 ``create_all`` + 触发器，**绝不手写建表 DDL、绝不写 DML**）：

1. **绝不建指向任何生命周期表的外键**（Q3b：唯一真实地雷）。``rule_set_id`` /
   ``rule_set_version_id`` / ``rule_identity_id`` / ``rule_revision_id`` / ``legacy_correction_id``
   全部是**可空普通引用列（无外键，只有索引）**，沿用 :mod:`app.models.ontology_candidate`
   的裁决。理由是可复现的：``tests/test_rule_lifecycle_migration.py`` 会
   ``DROP TABLE … rule_set_versions …`` 且**无 CASCADE**，任何指向生命周期表的外键都会把它挡住。
   **唯一指向既有表的外键是 ``tenant_id → tenants``**。成员表的两条外键指向**本族自己的表**。
2. **两个指纹绝不建唯一约束**（Q2）：``semantic_fingerprint`` = 语义簇（``scope/field/doc_type/
   check_category/applicability/before/after``，NFKC + 折叠空白、**不 casefold**，
   **不含实例与自由文本理由**）；``event_fingerprint`` = 事件身份（另含 ``subject_ref`` 与理由摘要）。
   唯一约束等于**把粗粒度合并换个字段复活**，且 PG 唯一冲突会**毒化调用方事务**。
   ``correction_events`` 上**没有任何唯一约束**（连 ``(tenant_id, event_fingerprint)`` 都没有）。
3. **不可变**由 DB 触发器执法（``correction_event_immutable_guard``；UPDATE 永不 ``RETURN NEW``，
   DELETE 仅在 ``app.correction_knowledge_maintenance = 'on'`` 时放行）。**ORM ``before_flush``
   守卫本任务不装**（零 Python 写者会 UPDATE 事件），登记为"随 E7.2 第一个写者一起落地"。
4. **``applicability`` 单一真源在本模块**（``CORRECTION_APPLICABILITY_VALUES``）：
   ``services/result_meta.py`` 改为 re-export（方向 ``services`` → ``models`` 是本仓既有方向），
   零读者改动、**不做两处定义**。
5. **诚实清单**（Q6，E6.4 的 ``verified_resolved`` 是同类教训）：E7.1 时
   ``CORRECTION_KNOWLEDGE_STATUSES`` 的 **9 个状态全部无生产者**、两张知识表**零行**、
   ``KNOWLEDGE_ZERO_WRITER_COLUMNS`` 里的列**零写者**；**E7.2** 起
   ``services.knowledge_candidate_service``（写 ``candidate``/``retired``）；
   **E7.3** 起 ``services.knowledge_promotion`` 写 5 个状态
   （``validated``/``active``/``monitored``/``effective``/``ineffective``，
   评测门只写 ``evaluation``），**9 个状态全部有可观察生产者**；
   写者实写的列已从零写者清单删去、**未写的列继续登记**（``human_rationale``/
   ``subject``/``predicate``/``rule_revision_id``/``created_by``）。
   **明确禁止**：为了让表"看起来活"而造一条没有 LLM 参与的知识行（那会直接撞红线 1/2）。
   清单本身是**常量**（:data:`KNOWLEDGE_ZERO_WRITER_COLUMNS` / :data:`KNOWLEDGE_WRITER_COLUMNS` /
   :data:`KNOWLEDGE_TABLE_WRITERS` / :data:`KNOWLEDGE_COLUMN_WRITERS` /
   :data:`KNOWLEDGE_PRODUCER_STATUSES` / :data:`KNOWLEDGE_ZERO_PRODUCER_STATUSES`），
   由 ``tests/test_correction_knowledge_models.py``、``tests/test_correction_clustering.py``
   与 ``tests/test_knowledge_promotion.py`` **双向**钉住（未登记命中即红、登记未命中也红）。

6. **表级登记与列级登记是两件事**（E7.3 加性引入，Q7② 第 2 条）：
   :data:`KNOWLEDGE_TABLE_WRITERS` 管的是"**谁 INSERT / 构造行**"（只做 UPDATE 的模块登记
   进去反而会与正则双向等值判据冲突）；:data:`KNOWLEDGE_COLUMN_WRITERS` 管的是
   "**谁写这一列**"（含 UPDATE 写者）。两者语义不同、都不可省：前者防"绕过服务直接造行"，
   后者防"某列悄悄变成无人写或多人写"。
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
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
# 词表（单一真源；本模块是唯一字面量出处）
# ============================================================================

#: 人工声明的**适用范围**（闭集五值，逐字来自任务书 E7.1 的字段建议，顺序不动）。
#: Task E6.5 起由 ``schemas.review`` / ``review_service`` 校验并落
#: ``detail.human_override.applicability``；E7.1 起**单一真源在本模块**，
#: ``services.result_meta.REVIEW_APPLICABILITY_VALUES`` 是它的 re-export。
CORRECTION_APPLICABILITY_VALUES: tuple[str, ...] = (
    "this_result",
    "this_rule",
    "this_doc_type",
    "this_semantic_cluster",
    "tenant",
)

#: 知识行的 9 值状态机（闭集；``CHECK`` 由本元组**生成**，见 ``_in_clause``）。
KNOWLEDGE_STATUS_CAPTURED = "captured"
#: E7.2 实际生产的唯一状态：LLM 泛化出的**候选**（尚未评测、尚未生效）。
KNOWLEDGE_STATUS_CANDIDATE = "candidate"
#: 人工否决后的终态（E7.2 起由 ``retire_knowledge_candidate`` 写入）。
KNOWLEDGE_STATUS_RETIRED = "retired"
CORRECTION_KNOWLEDGE_STATUSES: tuple[str, ...] = (
    "captured",
    "clustered",
    "candidate",
    "validated",
    "active",
    "monitored",
    "effective",
    "ineffective",
    "retired",
)

#: **6 类知识**（Q3 批准的闭集；单一真源在本模块）。
#: ``knowledge_kind`` 是**纯标签**：它**绝不**触发任何 alias / binding / 规则写入
#: （红线 1 隔离：没有 ``scope/field/doc_type → kind``、也没有 ``kind → 动作`` 的映射）。
#: DB 层**刻意不加 CHECK**（E7.1 有意留演进空间 ⇒ 加深约束会变成迁移）。
KNOWLEDGE_KINDS: tuple[str, ...] = (
    "ontology_alias",
    "field_binding",
    "parser_instruction_data",
    "evidence_query_pattern",
    "rule_correction_example",
    "judge_precedent",
)

#: 合法状态流转（``retired`` 是**终态**：不能从它出发；任何非终态都可以直接退役）。
CORRECTION_KNOWLEDGE_STATUS_FLOW: dict[str, frozenset[str]] = {
    "captured": frozenset({"clustered", "retired"}),
    "clustered": frozenset({"candidate", "retired"}),
    "candidate": frozenset({"validated", "retired"}),
    "validated": frozenset({"active", "retired"}),
    "active": frozenset({"monitored", "ineffective", "retired"}),
    "monitored": frozenset({"effective", "ineffective", "retired"}),
    "effective": frozenset({"monitored", "ineffective", "retired"}),
    "ineffective": frozenset({"retired"}),
    "retired": frozenset(),
}

#: **有生产者**的状态（E7.2 诚实清单第 1 条的正面，E7.3 补齐；语义按**写入方式**分开写清）：
#: - ``candidate``：知识候选服务 **INSERT** 时写入（E7.2 唯一的新行状态）；
#: - ``retired``：**状态流转**生产者 = ``retire_knowledge_candidate``（人工否决，Q5）；
#: - ``validated``/``active``：晋升服务的**状态流转**（E7.3：评测通过 ⇒ ``candidate→validated``，
#:   无高风险 ⇒ ``validated→active``；高风险 ⇒ **停在 ``validated``** 等人工批准）；
#: - ``monitored``/``effective``/``ineffective``：E7.3 **监测**（recurrence 增长超阈值 ⇒
#:   ``active→monitored``；复评 ``improved`` ⇒ ``monitored→effective``；复评 ``worsened`` ⇒
#:   ``→ineffective``）。三个状态都可从 ``retired`` 之外的非终态进入（状态机执法）。
#: 审查发现的登记不诚实（原先把 ``retired`` 留在"零生产者"里）就是这样修的：
#: **常量名说"零生产者"，就不能有一个真的在被写的状态**（不管它是 INSERT 还是 UPDATE 写的）。
KNOWLEDGE_PRODUCER_STATUSES: tuple[str, ...] = (
    KNOWLEDGE_STATUS_CANDIDATE,
    KNOWLEDGE_STATUS_RETIRED,
    "validated",
    "active",
    "monitored",
    "effective",
    "ineffective",
)

#: 仍**零生产者**的状态登记（Q6 诚实清单第 1 条；E7.3 之后 9 − 7 = 2 项）。
#: 这份元组存在的意义是"被测试钉住"，而不是"被代码读取"：
#: ``captured``/``clustered`` 是"已捕获 / 已聚类但未成候选"的中间态，两个任务都**一步到位**
#: 写 ``candidate`` ⇒ 它们保持零生产者（如实用元组表达，绝不为了好看而制造状态行）。
KNOWLEDGE_ZERO_PRODUCER_STATUSES: tuple[str, ...] = tuple(
    status
    for status in CORRECTION_KNOWLEDGE_STATUSES
    if status not in KNOWLEDGE_PRODUCER_STATUSES
)

#: 零写者列登记（Q6 诚实清单第 3 条）：``(表名, 列名)``。
#: E7.1 之后这些列存在但**没有任何写入者**；E7.2 起删去候选服务实写的列，E7.3 起再删去
#: 晋升服务实写的四列（``evaluation``/``promoted_at``/``promoted_by``/``rule_set_version_id``），
#: **保留** ``subject``/``predicate``/``human_rationale``/``rule_revision_id``/``created_by``
#: （本任务**绝不写**：没有 LLM 判据就不该有评测结论，见红线 4；没有被实际使用的主谓宾
#: 就不该编造，见红线 1）。
#: ``retired_at``/``retired_by``/``retire_reason`` **不在**清单里：它们有唯一写者
#: ``knowledge_candidate_service.retire_knowledge_candidate``（人工否决，Q5）。
#: 清单是**穷尽式**的：两张知识表的每一列都必须在"本清单"或
#: :data:`KNOWLEDGE_STRUCTURAL_COLUMNS` 里（测试 `test_e5` 钉住）⇒
#: 将来给知识表加列而忘了登记，测试就红。
KNOWLEDGE_ZERO_WRITER_COLUMNS: tuple[tuple[str, str], ...] = (
    ("correction_knowledge", "subject"),
    ("correction_knowledge", "predicate"),
    ("correction_knowledge", "rule_revision_id"),
    ("correction_knowledge", "human_rationale"),
    ("correction_knowledge", "created_by"),
)

#: **有写者列**登记（E7.2 新增，E7.3 扩展；与 :data:`KNOWLEDGE_ZERO_WRITER_COLUMNS` 一起把
#: 两张知识表的列**三向穷尽**切成：结构性列 ∪ 有写者列 ∪ 零写者列（互不相交）。
#: 唯一写者 = ``services.knowledge_candidate_service``（候选行 + 人工否决）与
#: ``services.knowledge_promotion``（E7.3：评测结论与状态流转）。
#: 注意：本表是**列级**登记（含 UPDATE 写者），与 :data:`KNOWLEDGE_TABLE_WRITERS` 的
#: **表级构造**语义不同（见模块 docstring 第 6 条）。
KNOWLEDGE_WRITER_COLUMNS: dict[str, tuple[str, ...]] = {
    "correction_knowledge": (
        "knowledge_kind",
        "cluster_key",
        "knowledge_fingerprint",
        "semantic_fingerprint",
        "applicability",
        "doc_type",
        "object",
        "before",
        "after",
        "statement",
        "exceptions",
        "evidence_refs",
        "source_event_id",
        "rule_set_id",
        "recurrence_count",
        "member_count",
        # 人工否决（retire_knowledge_candidate）是这三个列的唯一写者
        "retired_at",
        "retired_by",
        "retire_reason",
        # E7.3 晋升服务是这四个列的唯一写者：
        # ``evaluation`` = 六门判据的**定键投影**（raw LLM 载荷绝不整体入库）；
        # ``promoted_at`` = 自动晋升与人工批准两条路径都写；
        # ``promoted_by`` = **只在人工批准路径**写（自动晋升绝不编造用户 id）；
        # ``rule_set_version_id`` = 版本锚（``rule_set_id`` 非空且存在 published 版本时才有；
        # ``rule_set_id IS NULL`` ⇒ 只走"知识级状态回退"并如实登记"无版本锚"）。
        "evaluation",
        "promoted_at",
        "promoted_by",
        "rule_set_version_id",
    ),
    "correction_knowledge_events": ("match_evidence",),
}


#: 写者登记表（双向；Q7② 第 3 条机械保证）：表名 → 允许**构造行**（INSERT）的**模块**元组。
#: E7.2 的事实：``correction_events`` 唯一写者仍是纠正账本（事件不可变）；
#: 两张知识表的唯一构造者仍是知识候选服务（``retire_knowledge_candidate`` 也在这个模块里）。
#: **E7.3 有意不改这张表**：晋升服务只做 **UPDATE**（不改状态以外的行身份、不构造新行），
#: 而 ``tests/test_correction_knowledge_models.py::test_e3`` 用"构造正则"与登记表做**双向等值**
#: ⇒ 把只做 UPDATE 的模块登记进来**反而会红**。列级写者登记见
#: :data:`KNOWLEDGE_COLUMN_WRITERS`。
KNOWLEDGE_TABLE_WRITERS: dict[str, tuple[str, ...]] = {
    "correction_events": ("app.services.correction_ledger",),
    "correction_knowledge": ("app.services.knowledge_candidate_service",),
    "correction_knowledge_events": ("app.services.knowledge_candidate_service",),
}

#: ORM 守卫的**登记落地版本**（E7.1 登记"随第一个写者落地"，E7.2 已落地：
#: ``models/correction_knowledge_guards.py`` 由 ``database.py`` import 即注册）。
IMMUTABLE_ORM_GUARD_REGISTERED_FOR: str = "E7.2"

#: ``subject_ref`` 索引**本次真的建了**（E7.1/E7.2/E7.3 三次顺延，E7.4 落地）。
#:
#: 查询形状（选择判据的落地依据）：E7.4 的 ④"所有修正显示知识生命周期"按**实例**读
#: ``correction_events``，过滤条件是 ``tenant_id = :t AND subject_ref->>'target_id' = :id``。
#: ``subject_ref`` 是 JSONB，事件表**没有** ``target_id`` 列 ⇒ 只能走 ``->>`` 表达式；
#: 且只给 ``target_id``（不给 ``target_type``）⇒ 表达式索引而非 GIN ``jsonb_path_ops``
#: （GIN 走 ``@>`` 包含查询，对 ``->>`` 等值用不上）。两项合起来即
#: ``(tenant_id, (subject_ref->>'target_id'))`` —— 见 :data:`SUBJECT_REF_INDEX_NAME`。
#:
#: **常量改名（不是新增）**：``SUBJECT_REF_INDEX_REGISTERED_FOR``（"登记给谁"）
#: 在 E7.4 变成"**建在哪个版本**"，名字与语义一起改：``SUBJECT_REF_INDEX_BUILT_IN``。
#: 索引名是**单一真源**：``__table_args__`` 与迁移 ``CREATE INDEX IF NOT EXISTS``
#: 都用 :data:`SUBJECT_REF_INDEX_NAME`，绝不出现第二处字面量。
SUBJECT_REF_INDEX_NAME: str = "ix_correction_events_subject_target_id"
#: 该索引的落地版本（测试钉住；改动 = 必须发新迁移）。
SUBJECT_REF_INDEX_BUILT_IN: str = "E7.4"

# ============================================================================
# 表名常量
# ============================================================================

CORRECTION_EVENT_TABLE: str = "correction_events"
CORRECTION_KNOWLEDGE_TABLE: str = "correction_knowledge"
CORRECTION_KNOWLEDGE_EVENT_TABLE: str = "correction_knowledge_events"

#: 本任务新增的 3 张表（**不进** ``EVIDENCE_TABLES`` / ``RULE_LIFECYCLE_TABLES``，Q3b）。
CORRECTION_KNOWLEDGE_TABLES: tuple[str, ...] = (
    CORRECTION_EVENT_TABLE,
    CORRECTION_KNOWLEDGE_TABLE,
    CORRECTION_KNOWLEDGE_EVENT_TABLE,
)

#: 追加型（不可变事实）表：UPDATE 永不放过。
CORRECTION_APPEND_ONLY_TABLES: tuple[str, ...] = (CORRECTION_EVENT_TABLE,)

#: 可变状态机行（**不装**触发器）：知识行与归属行都要就地推进状态。
CORRECTION_MUTABLE_TABLES: tuple[str, ...] = (
    CORRECTION_KNOWLEDGE_TABLE,
    CORRECTION_KNOWLEDGE_EVENT_TABLE,
)

#: 本族自己的维护上下文（**与既有两个 GUC 都不同名**，Q3c）。
CORRECTION_MAINTENANCE_SETTING: str = "app.correction_knowledge_maintenance"

#: **列级写者登记**（E7.3 新增，加性）：``(表名, 列名)`` → 允许写这一列的**模块**元组。
#: 与表级登记的分工见模块 docstring 第 6 条：
#: - 表级（:data:`KNOWLEDGE_TABLE_WRITERS`）= **谁构造行**（INSERT）；
#: - 列级（本表）= **谁写这一列**（INSERT ∪ UPDATE）。
#: 约束（测试双向钉住）：每个"有写者列"都必须在本表里有具名写者，且不得与
#: :data:`KNOWLEDGE_ZERO_WRITER_COLUMNS` 相交（零写者列出现在这里即红）。
#:
#: **本表不含 ``status``（既有分类遗留，如实登记）**：``status`` 自 E7.1 起被归进
#: :data:`KNOWLEDGE_STRUCTURAL_COLUMNS`（"由框架/生命周期写"的那一类），但 E7.2 的候选服务
#: 与 E7.3 的 ``_apply_status`` **都在写它** ⇒ 本表恰恰说不出"状态流转"这个本任务最主要的
#: 效果列的写者。重新归类会改 E7.1 的三向穷尽冻结集（``test_e5`` 的列集切分），
#: 属独立的重构动作 ⇒ **登记给 E7.4/E8**（口径：状态流转由
#: :func:`can_transition_knowledge` + ORM 守卫执法，写者登记只覆盖"内容列"）。
KNOWLEDGE_COLUMN_WRITERS: dict[tuple[str, str], tuple[str, ...]] = {
    (CORRECTION_KNOWLEDGE_TABLE, "knowledge_kind"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "cluster_key"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "knowledge_fingerprint"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "semantic_fingerprint"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "applicability"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "doc_type"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "object"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "before"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "after"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "statement"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "exceptions"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "evidence_refs"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "source_event_id"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "rule_set_id"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "recurrence_count"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "member_count"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "retired_at"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "retired_by"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "retire_reason"): (
        "app.services.knowledge_candidate_service",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "evaluation"): (
        "app.services.knowledge_promotion",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "promoted_at"): (
        "app.services.knowledge_promotion",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "promoted_by"): (
        "app.services.knowledge_promotion",
    ),
    (CORRECTION_KNOWLEDGE_TABLE, "rule_set_version_id"): (
        "app.services.knowledge_promotion",
    ),
    (CORRECTION_KNOWLEDGE_EVENT_TABLE, "match_evidence"): (
        "app.services.knowledge_candidate_service",
    ),
}

#: 结构性列（见上文说明）：两张知识表里"不由业务写者写入"的列。
KNOWLEDGE_STRUCTURAL_COLUMNS: dict[str, tuple[str, ...]] = {
    CORRECTION_KNOWLEDGE_TABLE: ("id", "tenant_id", "status", "created_at", "updated_at"),
    CORRECTION_KNOWLEDGE_EVENT_TABLE: (
        "id",
        "tenant_id",
        "knowledge_id",
        "event_id",
        "created_at",
    ),
}

# ============================================================================
# 指纹（两个指纹、两个版本钉、**单一实现**，Q2 / R3）
# ============================================================================

#: 语义指纹的版本钉（公式漂移 ⇒ 必须发新版本 + 迁移，R3）。
SEMANTIC_FINGERPRINT_VERSION: str = "ck1"
#: 事件指纹的版本钉。
EVENT_FINGERPRINT_VERSION: str = "ce1"

#: 归一方式（**不 casefold**）：NFKC + 折叠空白。
FINGERPRINT_NORMALIZATION: str = "NFKC+collapse_whitespace"


def normalize_fingerprint_text(value: Any) -> str:
    """指纹输入的归一：NFKC 兼容分解 + 空白折叠；**不做大小写折叠**（Q2 裁决）。"""

    if value is None:
        return ""
    return " ".join(unicodedata.normalize("NFKC", str(value)).split())


def _subject_payload(subject_ref: Any) -> dict[str, str]:
    """事件身份的实例引用（扁平化 + 逐个归一，保证字典序稳定）。"""

    if not isinstance(subject_ref, dict):
        return {}
    payload: dict[str, str] = {}
    for key in sorted(subject_ref):
        value = subject_ref[key]
        if isinstance(value, (dict, list)):
            payload[str(key)] = normalize_fingerprint_text(
                json.dumps(value, ensure_ascii=False, sort_keys=True)
            )
        else:
            payload[str(key)] = normalize_fingerprint_text(value)
    return payload


def _canonical_digest(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def semantic_fingerprint(
    *,
    scope: Any,
    field: Any,
    doc_type: Any = None,
    check_category: Any = None,
    applicability: Any = None,
    before: Any,
    after: Any,
) -> str:
    """语义簇指纹：``scope/field/doc_type/check_category/applicability/before/after``。

    **不含**实例（``target_id``）与自由文本理由 ⇒
    "全语义相同、仅实例不同"的两条修正落进**同一个簇**（复发由此可数，
    而不是靠旧表的 ``hit_count``）；业务上下文（适用范围 / 文件类型 / 检查项）不同即不同簇。
    """

    return _canonical_digest(
        {
            "v": SEMANTIC_FINGERPRINT_VERSION,
            "scope": normalize_fingerprint_text(scope),
            "field": normalize_fingerprint_text(field),
            "doc_type": normalize_fingerprint_text(doc_type),
            "check_category": normalize_fingerprint_text(check_category),
            "applicability": normalize_fingerprint_text(applicability),
            "before": normalize_fingerprint_text(before),
            "after": normalize_fingerprint_text(after),
        }
    )


def event_fingerprint(
    *,
    semantic_fingerprint_value: str,
    subject_ref: Any = None,
    human_rationale: Any = None,
) -> str:
    """事件身份指纹：语义指纹 + 实例引用 + 理由摘要（审计 / 复发统计用）。"""

    return _canonical_digest(
        {
            "v": EVENT_FINGERPRINT_VERSION,
            "semantic": str(semantic_fingerprint_value or ""),
            "subject": _subject_payload(subject_ref),
            "rationale": normalize_fingerprint_text(human_rationale),
        }
    )


def can_transition_knowledge(current: str | None, target: str) -> bool:
    """知识状态流转合法性：目标合法 且 当前状态允许（``None`` / 同值幂等；``retired`` 终态）。"""

    if target not in CORRECTION_KNOWLEDGE_STATUSES:
        return False
    if current is None or current == target:
        return True
    return target in CORRECTION_KNOWLEDGE_STATUS_FLOW.get(current, frozenset())


def _in_clause(values: tuple[str, ...]) -> str:
    """把闭集元组渲染成 CHECK 里的字面量列表（**单一来源**，防两处漂移）。"""

    return ", ".join("'" + str(value).replace("'", "''") + "'" for value in values)


_STATUS_CHECK_SQL = f"status IN ({_in_clause(CORRECTION_KNOWLEDGE_STATUSES)})"
_APPLICABILITY_CHECK_SQL = (
    f"applicability IS NULL OR applicability IN ({_in_clause(CORRECTION_APPLICABILITY_VALUES)})"
)


def _tenant_unique(table: str) -> UniqueConstraint:
    """本族共用的 ``(id, tenant_id)`` 唯一键（成员表两条复合外键的**目标键**）。"""

    return UniqueConstraint("id", "tenant_id", name=f"uq_{table}_id_tenant")


# ============================================================================
# ① correction_events：不可变事实（本任务唯一有写者）
# ============================================================================


class CorrectionEvent(TenantOwnedMixin, Base):
    """**一次**修正发生的事实（不合并、不累加、不改写）。

    与旧 ``llm_corrections`` 的关系：``legacy_correction_id`` 指向被本次修正命中/新建的旧行
    （**无外键**，旧表零 DDL）。旧行仍按 ``signature`` 合并 ``hit_count``（**逐字兼容**），
    新表则**每次调用追加一行** ⇒ ``correction_events`` 行数 = 修正发生次数 = E7.3 的 recurrence 真值。
    """

    __tablename__ = CORRECTION_EVENT_TABLE
    __table_args__ = (
        _tenant_unique(CORRECTION_EVENT_TABLE),
        CheckConstraint(_APPLICABILITY_CHECK_SQL, name="ck_correction_events_applicability"),
        CheckConstraint(
            f"fingerprint_version = '{SEMANTIC_FINGERPRINT_VERSION}'",
            name="ck_correction_events_fingerprint_version",
        ),
        CheckConstraint(
            f"event_fingerprint_version = '{EVENT_FINGERPRINT_VERSION}'",
            name="ck_correction_events_event_fingerprint_version",
        ),
        CheckConstraint(
            "jsonb_typeof(subject_ref) = 'object'",
            name="ck_correction_events_subject_ref_object",
        ),
        CheckConstraint(
            "jsonb_typeof(evidence_refs) = 'array'",
            name="ck_correction_events_evidence_refs_array",
        ),
        Index("ix_correction_events_scope_field", "scope", "field"),
        # E7.4：按**实例**读修正事件（④ 的知识生命周期读面）走的表达式索引。
        # ``subject_ref`` 是 JSONB、事件表无 ``target_id`` 列 ⇒ 必须是 ``->>`` 表达式索引。
        Index(
            SUBJECT_REF_INDEX_NAME,
            "tenant_id",
            text("(subject_ref ->> 'target_id')"),
        ),
        Index("ix_correction_events_semantic", "tenant_id", "semantic_fingerprint"),
        Index("ix_correction_events_event_fp", "tenant_id", "event_fingerprint"),
        Index("ix_correction_events_occurred_at", "occurred_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    # 修正发生的阶段：rule_edit / graph_edit / review_judge（与旧表逐字同词表）
    scope: Mapped[str] = mapped_column(String(32), nullable=False)
    field: Mapped[str] = mapped_column(String(64), nullable=False)
    before: Mapped[str] = mapped_column(Text, default="", nullable=False)
    after: Mapped[str] = mapped_column(Text, default="", nullable=False)
    doc_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 语义维度之一（旧表没有这一列；语义指纹需要它）
    check_category: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 人工声明的适用范围（闭集；NULL = 未声明，绝不编造）
    applicability: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 业务上下文（**逐字**保存，不做 60 字截断——截断只发生在提示词渲染时）
    context: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 人工理由（旧表的 note）
    human_rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    semantic_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    event_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    fingerprint_version: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        server_default=text(f"'{SEMANTIC_FINGERPRINT_VERSION}'"),
        default=SEMANTIC_FINGERPRINT_VERSION,
    )
    event_fingerprint_version: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        server_default=text(f"'{EVENT_FINGERPRINT_VERSION}'"),
        default=EVENT_FINGERPRINT_VERSION,
    )
    # ---- 可空普通引用列（**无外键**，见模块 docstring 第 1 条）----
    rule_set_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, index=True
    )
    rule_set_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, index=True
    )
    rule_identity_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, index=True
    )
    rule_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, index=True
    )
    # 指向旧表 ``llm_corrections.id``（**无外键**；旧行为永久可读，删旧表归 E8.4）
    legacy_correction_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, index=True
    )
    # 实例引用（事件身份的一部分）：{"target_type": ..., "target_id": ...}
    subject_ref: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict
    )
    # 证据引用（E7.2 的证据检索线索；本任务只落空数组或调用方给的值）
    evidence_refs: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<CorrectionEvent {self.scope}/{self.field} "
            f"{self.semantic_fingerprint[:8]}>"
        )


# ============================================================================
# ② correction_knowledge：9 值状态机的知识行（本任务零行、零写者）
# ============================================================================


class CorrectionKnowledge(TenantOwnedMixin, Base):
    """一条**泛化后的**修正知识（E7.2 聚类 / E7.3 评估晋升的载体）。

    本任务只落地结构：**零行、零写者**。``applicability`` 是"LLM 泛化后的范围"（可变），
    与 :class:`CorrectionEvent` 上"人声明的范围"（不可变）**不是**同一个东西——
    这正是 Q3 拒绝单表的理由。
    """

    __tablename__ = CORRECTION_KNOWLEDGE_TABLE
    __table_args__ = (
        _tenant_unique(CORRECTION_KNOWLEDGE_TABLE),
        CheckConstraint(_STATUS_CHECK_SQL, name="ck_correction_knowledge_status"),
        CheckConstraint(_APPLICABILITY_CHECK_SQL, name="ck_correction_knowledge_applicability"),
        CheckConstraint(
            "jsonb_typeof(exceptions) = 'array'",
            name="ck_correction_knowledge_exceptions_array",
        ),
        # Q9：**禁止"写了个没有结论的评测"**（`{}` 或 `verdict` 是字符串）。
        # **NULL 安全是必须的**：`jsonb_typeof(evaluation->'verdict') = 'string'` 在缺键时
        # 求值为 NULL ⇒ `FALSE OR NULL` = NULL ⇒ CHECK **放行**（三值逻辑陷阱，实测）。
        # 因此显式要求键存在（`? 'verdict'`）。
        CheckConstraint(
            "evaluation = '{}'::jsonb OR "
            "(evaluation ? 'verdict' AND jsonb_typeof(evaluation->'verdict') = 'string')",
            name="ck_correction_knowledge_evaluation_shape",
        ),
        CheckConstraint(
            "jsonb_typeof(evidence_refs) = 'array'",
            name="ck_correction_knowledge_evidence_refs_array",
        ),
        CheckConstraint(
            "recurrence_count >= 0", name="ck_correction_knowledge_recurrence_count"
        ),
        CheckConstraint("member_count >= 0", name="ck_correction_knowledge_member_count"),
        Index("ix_correction_knowledge_status", "status"),
        Index("ix_correction_knowledge_cluster_key", "tenant_id", "cluster_key"),
        Index(
            "ix_correction_knowledge_semantic", "tenant_id", "semantic_fingerprint"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        server_default=text(f"'{KNOWLEDGE_STATUS_CAPTURED}'"),
        default=KNOWLEDGE_STATUS_CAPTURED,
    )
    # 6 类知识（ontology alias / field binding / parser instruction data /
    # evidence query pattern / rule correction example / judge precedent）——
    # **不加 CHECK**（会演进；加深 CHECK 会把演进变成迁移，Q9）
    knowledge_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # 预留列（Q9：E7.2 第一步就要它；现在不建 ⇒ 它必须再发迁移）
    cluster_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    knowledge_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    semantic_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    applicability: Mapped[str | None] = mapped_column(String(32), nullable=True)
    doc_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    subject: Mapped[str | None] = mapped_column(String(128), nullable=True)
    predicate: Mapped[str | None] = mapped_column(String(64), nullable=True)
    object: Mapped[str | None] = mapped_column(Text, nullable=True)
    before: Mapped[str | None] = mapped_column(Text, nullable=True)
    after: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 泛化后的知识陈述（LLM 产出；本任务零写者）
    statement: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 例外与反例**共用一个 JSONB 数组列**，元素用 ``kind`` 区分（Q5）：
    # ``{"kind": "exception"|"counterexample", "summary": <必填>}``。
    # DB 层只做能机械做的：``jsonb_typeof = 'array'``。
    exceptions: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list
    )
    # 评测结论（E7.3 写；`{}` = 尚未评测）
    evaluation: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict
    )
    evidence_refs: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list
    )
    # "source event"：产出这条知识的种子事件（**无外键**）
    source_event_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, index=True
    )
    rule_set_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True, index=True
    )
    rule_set_version_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    rule_revision_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    recurrence_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    member_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0"), default=0
    )
    human_rationale: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    promoted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    promoted_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    retired_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    retire_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<CorrectionKnowledge {self.status}:{self.knowledge_kind}>"


# ============================================================================
# ③ correction_knowledge_events：归属行 + 判同证据（本任务零行、零写者）
# ============================================================================


class CorrectionKnowledgeEvent(TenantOwnedMixin, Base):
    """事件 → 知识簇的归属行（``UNIQUE(tenant_id, event_id)`` ⇒ 一个事件至多归一簇）。

    两条外键都指向**本族自己的表**（不碰生命周期表）：删事件 ⇒ 归属消失；
    删知识 ⇒ 归属消失而事件留存（Q9 / §4-G）。
    """

    __tablename__ = CORRECTION_KNOWLEDGE_EVENT_TABLE
    __table_args__ = (
        _tenant_unique(CORRECTION_KNOWLEDGE_EVENT_TABLE),
        UniqueConstraint(
            "tenant_id",
            "event_id",
            name="uq_correction_knowledge_events_event",
        ),
        ForeignKeyConstraint(
            ["knowledge_id", "tenant_id"],
            [f"{CORRECTION_KNOWLEDGE_TABLE}.id", f"{CORRECTION_KNOWLEDGE_TABLE}.tenant_id"],
            name="fk_correction_knowledge_events_knowledge_tenant",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["event_id", "tenant_id"],
            [f"{CORRECTION_EVENT_TABLE}.id", f"{CORRECTION_EVENT_TABLE}.tenant_id"],
            name="fk_correction_knowledge_events_event_tenant",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "jsonb_typeof(match_evidence) = 'object'",
            name="ck_correction_knowledge_events_match_evidence_object",
        ),
        Index("ix_correction_knowledge_events_knowledge", "knowledge_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    knowledge_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # E7.2 的**判同证据**（为什么这条事件归这一簇；本任务零写者）
    match_evidence: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<CorrectionKnowledgeEvent k={self.knowledge_id} e={self.event_id}>"


__all__ = [
    "CORRECTION_APPLICABILITY_VALUES",
    "CORRECTION_APPEND_ONLY_TABLES",
    "CORRECTION_EVENT_TABLE",
    "CORRECTION_KNOWLEDGE_EVENT_TABLE",
    "CORRECTION_KNOWLEDGE_STATUSES",
    "CORRECTION_KNOWLEDGE_STATUS_FLOW",
    "CORRECTION_KNOWLEDGE_TABLE",
    "CORRECTION_KNOWLEDGE_TABLES",
    "CORRECTION_MAINTENANCE_SETTING",
    "CORRECTION_MUTABLE_TABLES",
    "EVENT_FINGERPRINT_VERSION",
    "FINGERPRINT_NORMALIZATION",
    "IMMUTABLE_ORM_GUARD_REGISTERED_FOR",
    "KNOWLEDGE_KINDS",
    "KNOWLEDGE_PRODUCER_STATUSES",
    "KNOWLEDGE_STATUS_CANDIDATE",
    "KNOWLEDGE_STATUS_RETIRED",
    "KNOWLEDGE_STATUS_CAPTURED",
    "KNOWLEDGE_STRUCTURAL_COLUMNS",
    "KNOWLEDGE_TABLE_WRITERS",
    "KNOWLEDGE_COLUMN_WRITERS",
    "KNOWLEDGE_WRITER_COLUMNS",
    "KNOWLEDGE_ZERO_PRODUCER_STATUSES",
    "KNOWLEDGE_ZERO_WRITER_COLUMNS",
    "SEMANTIC_FINGERPRINT_VERSION",
    "SUBJECT_REF_INDEX_BUILT_IN",
    "SUBJECT_REF_INDEX_NAME",
    "CorrectionEvent",
    "CorrectionKnowledge",
    "CorrectionKnowledgeEvent",
    "can_transition_knowledge",
    "event_fingerprint",
    "normalize_fingerprint_text",
    "semantic_fingerprint",
]
