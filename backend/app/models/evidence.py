# -*- coding: utf-8 -*-
"""无损文档证据层的事实底座（Task E4.1 / C1，Q2–Q9 裁决）。

把 ``documents.extracted_fields + ocr_text`` 从**唯一事实源**降级为**兼容投影**，
新增 **10 张表**（docs/DocGraph智能规则与证据架构重构-开发任务拆解.md E4.1）::

    document_revisions → document_pages → evidence_spans / table_regions → table_cells
                       ↘ ocr_runs      ↘ fact_candidates → canonical_facts
    extraction_plans   → extraction_needs ↗

设计约束（本模块是这些约束的**单一结构来源**；迁移 ``migrations/evidence_v2`` 只做
``create_all`` + 加列 + 触发器，绝不手写建表 DDL）：

1. **租户隔离**：10 张表全部继承 :class:`TenantOwnedMixin`（``tenant_id`` NOT NULL，
   FK ``tenants(id) ON DELETE RESTRICT``），并各自声明 ``UniqueConstraint("id","tenant_id")``
   —— 后者是复合外键的目标唯一键（PG 要求），也是"租户内一致性 + 级联清理"的基础。
2. **不可变族（5 张追加型）**：``document_revisions`` / ``evidence_spans`` /
   ``table_regions`` / ``table_cells`` / ``fact_candidates`` —— UPDATE 永不放行，
   DELETE 仅当①证据维护上下文②归属 ``documents`` 行已不存在（级联清理）。
   执法分两层：ORM ``before_flush``（本模块 :func:`register_evidence_guards`）与
   DB 触发器（``evidence_immutable_guard``，5 个触发器）。
3. **可变状态机（5 张）**：``document_pages``（内容列冻结 + 状态列可变的**混合**表）/
   ``ocr_runs`` / ``extraction_plans`` / ``extraction_needs`` / ``canonical_facts``
   —— 刻意**不装** DB 触发器（E4.2 的页级 checkpoint、E5 的计划与裁决都要就地推进状态）；
   需要保护的那部分（页内容列冻结、canonical 取代链冻结列）由 ORM 守卫负责。
4. **多页多值并存（本任务的验收硬指标）**：``fact_candidates`` 的唯一键是
   ``(tenant_id, ocr_run_id, candidate_fingerprint)``，指纹含
   ``field_key/page_no/sheet_name/raw_text/normalized_value/status``
   ⇒ **同一字段、同一 run、不同页 = 多行**（不再"最后一个值无留痕覆盖"）；
   **任何 ``(document, field)`` 维度的唯一键都不存在**（
   ``test_no_document_field_unique_index_anywhere`` 用 ``pg_index`` 反向断言）。
   选中表达 = ``canonical_facts.selected_candidate_id`` + ``supporting_candidate_ids``
   + ``slot_key`` 上的 **active 部分唯一** + ``superseded_by_fact_id`` 取代链。
5. **不伪造（Q6 / Q7）**：旧文档没有坐标 ⇒ bbox 四列与 ``bbox_source`` 同 NULL；
   页级 / 文档级置信度**不得**下放成字段级 ``confidence``（不知道就 NULL）；
   输出截断 ⇒ ``status='truncated'``（不是给个值）；``prompt_snapshot`` **只存
   key/哈希/来源，不存提示词正文**，且 ``PROMPT_META`` 当前**没有** version 字段
   ⇒ **不伪造版本号**，内容身份＝``rendered_sha256``。
6. **兼容投影的不可反向（Q5，写入者归 E4.2）**：``documents.evidence_projection``
   只是一个**标记列**（JSONB NOT NULL DEFAULT ``{}``，**不进** ``DocumentBrief``
   ⇒ 前端零 DTO 变更）。E4.1 **零写入者、零运行期逻辑**：本模块与迁移模块都不得
   引用旧投影列（:data:`LEGACY_PROJECTION_FORBIDDEN_NAMES`，由
   ``test_evidence_module_does_not_touch_legacy_projection_columns`` 源码扫描强制）。
   已登记的第二写者是启动期键归一（``database.normalize_extracted_keys`` 调用点，
   见 :data:`REGISTERED_PROJECTION_WRITERS`）⇒ E4.2 的漂移检测**必须**先套同一归一，
   差异记 ``key_normalized``（**不是错误**），且检测器**只 SELECT 只报告**。
7. **人工修正沉淀（红线 2）**：人工修正不再整字典覆盖 ``documents.extracted_fields``，
   而是发一个 ``run_kind='human_correction'`` 的 :class:`OcrRun` + 新
   :class:`FactCandidate` 行（旧候选一律留痕）——修正结论回灌成数据。
8. **不保存隐藏思维链**：10 张表没有任何 ``reasoning*/thinking*/cot/...`` 列；
   ``prompt_snapshot`` / ``normalization`` 等 JSONB 只放结构化事实与哈希。

**本模块只定义结构、词表与纯函数指纹**，不做任何写入 / 状态迁移 / 存量回填
（写入属 E4.2–E4.4，回填属 E4.4，读路径属 E5）。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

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
    event,
    func,
    inspect as sa_inspect,
    select,
    text as sa_text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, Session, mapped_column

from ..database import Base
from .mixins import TenantOwnedMixin

# ============================================================================
# 词表（领域中立；单源在代码，测试对黄金集 schema 做一致性断言）
# ============================================================================

#: Fact 状态（7 值，**集合等于**黄金集 ``coverage.required_keys`` 的
#: ``fact_status.*``，由 ``test_fact_statuses_match_golden_manifest`` 从 manifest 实测）。
FACT_STATUSES: tuple[str, ...] = (
    "present",
    "absent",
    "not_found",
    "illegible",
    "truncated",
    "conflicting",
    "unprocessed",
)

#: **候选**可以取的状态（:data:`FACT_STATUSES` 的**真子集**，5 值）：
#: ``absent``（票面没有）与 ``not_found``（没查过 / 未预设字段）都不是"观察到的候选"，
#: 它们只能出现在 :class:`CanonicalFact` 的裁决上。
CANDIDATE_STATUSES: tuple[str, ...] = (
    "present",
    "illegible",
    "truncated",
    "conflicting",
    "unprocessed",
)

#: Fact 值类型（与黄金集 ``FACT_TYPES`` 一致；8 值）。
FACT_TYPES: tuple[str, ...] = (
    "text",
    "money",
    "number",
    "date",
    "boolean",
    "identifier",
    "quantity",
    "duration",
)

#: span 粒度（与黄金集 ``SPAN_KINDS`` 一致；3 值）。
SPAN_KINDS: tuple[str, ...] = ("line", "word", "cell")

#: 页的渲染形态（与黄金集 ``PAGE_RENDERS`` 一致；3 值）。
PAGE_RENDER_KINDS: tuple[str, ...] = ("text_layer", "raster", "embedded_image")

#: 页/单元格的坐标空间（R8：模型存**绝对**坐标 + 坐标空间 + 页尺寸；归一化是投影的事）。
COORD_SPACES: tuple[str, ...] = ("absolute", "normalized")

#: 页的种类（XLSX 的 sheet 也是"页"，用 page_kind 区分，不能靠 sheet_name 猜）。
PAGE_KINDS: tuple[str, ...] = ("page", "sheet")

#: bbox 的来源（Q6：bbox 四值与来源一起记；来源未知 ⇒ 与 bbox 同 NULL）。
BBOX_SOURCES: tuple[str, ...] = (
    "rapidocr",
    "native_pdf",
    "table_grid",
    "vlm_estimate",
    "docx_shape",
)

#: 一次 OcrRun 到底在做什么（R10：OcrRun 同时承载原生文本抽取 ⇒ 名字与内容轻微错位，
#: 用 run_kind 明示，**不改名**以免与计划书 / 黄金集词汇分叉）。
#: ``human_correction``：人工修正走新 run（红线 2：修正结果沉淀回数据，不整字典覆盖）。
RUN_KINDS: tuple[str, ...] = (
    "scanned_ocr",
    "native_text",
    "targeted_reread",
    "human_correction",
    "legacy_projection",
)

#: OcrRun 状态机（``partial`` = 部分页成功，E4.2 的逐页 checkpoint 靠它）。
RUN_STATUSES: tuple[str, ...] = (
    "pending",
    "running",
    "done",
    "partial",
    "failed",
    "cancelled",
)

#: 页处理状态机（E4.2 的断点续跑：只重跑非 done 的页）。
PAGE_INGEST_STATUSES: tuple[str, ...] = (
    "pending",
    "running",
    "done",
    "partial",
    "failed",
    "skipped",
)

#: ExtractionNeed 终态。
NEED_STATUSES: tuple[str, ...] = (
    "open",
    "satisfied",
    "unsatisfied",
    "escalated",
    "skipped",
)

#: ExtractionPlan 状态机。
PLAN_STATUSES: tuple[str, ...] = (
    "draft",
    "active",
    "completed",
    "failed",
    "superseded",
)

#: 需求风险等级（E5 的缺口闭环按它决定是否触发定向重读）。
RISK_LEVELS: tuple[str, ...] = ("low", "medium", "high")

#: 候选来源（``legacy_projection`` 专供 E4.4 存量回填）。
CANDIDATE_ORIGINS: tuple[str, ...] = (
    "local_ocr",
    "native_text",
    "llm_field_extract",
    "vision_reread",
    "human_correction",
    "legacy_projection",
)

#: 裁决主体（LLM 优先 / 人只处理 LLM 判不了的 / 系统做确定性收尾）。
DECIDER_TYPES: tuple[str, ...] = ("llm", "human", "system")

#: 质量门 anomaly 码的**单一词表**（Task E4.3）。
#:
#: 前四码 = 黄金集 ``expect.quality_anomalies`` 的四码（**一个不改**；
#: ``tests/test_evidence_quality_gate.py`` 从 manifest **实测**它们的 severity，不手抄）；
#: 后九码是**通用形态码**（绝不复用四码语义，也绝不含业务词表）：
#:
#: - ``page_missing`` / ``render_missing`` / ``render_geometry_unknown``：门① 页与渲染完整性；
#: - ``blank_region`` / ``text_coverage_gap``：门② 空白与文本覆盖（相对同文档中位数）；
#: - ``token_coverage_gap`` / ``token_value_mismatch``：门③ 本地 OCR 与 VLM 的关键 token 差异；
#: - ``low_confidence_region``：门④ 低置信 span 占比；
#: - ``same_page_value_conflict``：门⑤ 同页多值（多页异值用黄金码 ``multi_page_value_conflict``）。
#:
#: **未登记的码**由门一律降级为 ``info`` 且**只计数**（不进 ``anomalies[]``，决策强制
#: ``awaiting_evidence``）⇒ 新码零改动生效（照 E2.3 先例；E4.5 / E5 可直接发新码）。
QUALITY_ANOMALY_CODES: tuple[str, ...] = (
    "truncated_region",
    "unprocessed_region",
    "low_legibility",
    "multi_page_value_conflict",
    "page_missing",
    "render_missing",
    "render_geometry_unknown",
    "blank_region",
    "text_coverage_gap",
    "token_coverage_gap",
    "token_value_mismatch",
    "low_confidence_region",
    "same_page_value_conflict",
)

#: 质量门**决策**三值。``ready`` 只在"门跑过 ∧ 基础数据齐 ∧ 无异常"时出现；
#: 任何"缺失类"结论（缺页/缺图/几何未知/未处理/截断/token 无覆盖/未登记码）一律
#: ``awaiting_evidence``（**"没查过"绝不报 ready**），冲突类走 ``attention`` 交 E5.4。
QUALITY_DECISIONS: tuple[str, ...] = ("ready", "attention", "awaiting_evidence")

#: 质量门"**基础数据不全**"原因码（唯一来源；任一存在 ⇒ ``gate_ran=False`` ⇒
#: 决策强制 ``awaiting_evidence``）。它们描述的是"没查过 / 查不了"，不是"票面没有"。
#:
#: ``token_comparison_not_evaluated``（E4.3 修订）：本地页**存在关键 token** 却没有
#: VLM 侧比较基线（既没由调用方传入、也无法从投影回填）⇒ 门③ 这一页**没查过**，
#: 必须等证据，**绝不**因为"没报案"就回落 ``ready``。
QUALITY_INCOMPLETE_REASONS: tuple[str, ...] = (
    "page_count_unknown",
    "run_not_terminal",
    "pages_incomplete",
    "image_unreadable",
    "gate_error",
    "token_comparison_not_evaluated",
)

#: ``token_gaps[].fact_state`` 允许的唯一取值：门③ 只能说"没查到"，
#: **绝不能**说"票面没有"（``absent`` 是 E5 裁决的事，Q8）。
QUALITY_TOKEN_GAP_FACT_STATE: str = "not_found"

#: 版本来源（沿用 ``rule_lifecycle.VERSION_SOURCES`` 的口径）。
REVISION_INGEST_SOURCES: tuple[str, ...] = (
    "native_text",
    "render",
    "local_ocr",
    "vision_reread",
    "human_correction",
    "legacy_projection",
)

#: 页的**内容列**（冻结）：页落库后这些列不得变更；可变的只有
#: :data:`PAGE_MUTABLE_COLUMNS_ON_INGEST`（状态列，E4.2 的 checkpoint）。
PAGE_MUTABLE_COLUMNS_ON_INGEST: tuple[str, ...] = (
    "ingest_status",
    "attempt_count",
    "error",
    "started_at",
    "finished_at",
    "updated_at",
)

#: :class:`CanonicalFact` 在**被取代时**允许变化的列（其余列冻结）；
#: 部分唯一索引不能 DEFERRABLE ⇒ 取代必须**两段式 flush**
#: （先 mark superseded 并 flush，再 insert 新的 active 行，同 E2.7 先例）。
CANONICAL_FACT_MUTABLE_COLUMNS_ON_SUPERSEDE: tuple[str, ...] = (
    "status",
    "superseded_by_fact_id",
    "superseded_at",
    "updated_at",
)

#: 追加型（无 ``updated_at``）：单次 INSERT 即终态。
EVIDENCE_APPEND_ONLY_TABLES: tuple[str, ...] = (
    "document_revisions",
    "evidence_spans",
    "table_regions",
    "table_cells",
    "fact_candidates",
)

#: 不可 UPDATE 的表（触发器永不放行；DELETE 仅维护上下文 / 归属文档已删）。
EVIDENCE_IMMUTABLE_TABLES: tuple[str, ...] = EVIDENCE_APPEND_ONLY_TABLES

#: 可变状态机（**不装** DB 触发器，由 ORM 守卫与业务状态机约束）。
EVIDENCE_MUTABLE_TABLES: tuple[str, ...] = (
    "document_pages",
    "ocr_runs",
    "extraction_plans",
    "extraction_needs",
    "canonical_facts",
)

#: 10 张证据表（迁移 / 守卫 / 测试共同引用这一个元组）。
EVIDENCE_TABLES: tuple[str, ...] = EVIDENCE_APPEND_ONLY_TABLES + EVIDENCE_MUTABLE_TABLES

#: 证据维护逃生口（**证据族自己的**上下文，绝不并入规则生命周期族）。
EVIDENCE_MAINTENANCE_INFO_KEY = "evidence_maintenance"
EVIDENCE_MAINTENANCE_SETTING = "app.evidence_maintenance"

#: 兼容投影标记列（Q5）。写入者归 E4.2（``services/evidence_projection.py``），
#: E4.1 只落地这一列 + 契约。
EVIDENCE_PROJECTION_COLUMN: str = "evidence_projection"
EVIDENCE_PROJECTION_WRITER_MODULE: str = "app.services.evidence_projection"
EVIDENCE_PROJECTION_WRITER_TASK: str = "E4.2"

#: **不可反向**守卫②的冻结清单：V2 读路径与证据族源码里**不得出现**这些旧投影列名。
LEGACY_PROJECTION_FORBIDDEN_NAMES: tuple[str, ...] = (
    "extracted_fields",
    "ocr_text",
    "ocr_layout",
    "ocr_confidence",
)

#: **已登记的第二写者**（Q5）：启动期键归一改写 ``documents.extracted_fields``。
#: E4.2 的漂移检测必须**先套同一归一函数**，差异记 ``key_normalized``（不是错误）。
REGISTERED_PROJECTION_WRITERS: tuple[tuple[str, str], ...] = (
    ("app.database._migrate_canonical_types", "doc_normalizer.normalize_extracted_keys"),
)

#: 冻结的 drift 差异码（E4.2 只报告，不改数据）。
PROJECTION_DRIFT_KEY_NORMALIZED: str = "key_normalized"

JSONB_DEFAULT_OBJECT = sa_text("'{}'::jsonb")
JSONB_DEFAULT_ARRAY = sa_text("'[]'::jsonb")

# ============================================================================
# 纯函数指纹（内容身份；E4.2/E4.4 的写入者与测试共用同一实现）
# ============================================================================


def canonical_json(payload: Any) -> str:
    """规范 JSON 文本（键排序 + 紧凑分隔 + 不转义非 ASCII），指纹的单一输入形态。"""

    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )


def sha256_text(value: str) -> str:
    """UTF-8 文本的 sha256（span / cell 原文逐字的身份）。"""

    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def sha256_spec(payload: Any) -> str:
    """结构化事实的 sha256（``canonical_json`` 后取摘要）。"""

    return sha256_text(canonical_json(payload))


def span_fingerprint(
    *,
    revision_id: uuid.UUID | str,
    page_no: int,
    kind: str,
    ordinal: int,
    text_sha256: str,
) -> str:
    """span 的内容指纹（不含 bbox：坐标是**定位**，不是内容身份）。"""

    return sha256_spec(
        {
            "revision_id": str(revision_id),
            "page_no": int(page_no),
            "kind": kind,
            "ordinal": int(ordinal),
            "text_sha256": text_sha256,
        }
    )


def region_fingerprint(
    *,
    revision_id: uuid.UUID | str,
    page_no: int,
    row_count: int,
    col_count: int,
    sheet_name: str | None = None,
    caption: str | None = None,
) -> str:
    """表区域的内容指纹（行列数 + 页 + sheet + 标题）。"""

    return sha256_spec(
        {
            "revision_id": str(revision_id),
            "page_no": int(page_no),
            "row_count": int(row_count),
            "col_count": int(col_count),
            "sheet_name": sheet_name,
            "caption": caption,
        }
    )


def candidate_fingerprint(
    *,
    field_key: str,
    page_no: int | None,
    sheet_name: str | None,
    raw_text: str,
    normalized_value: Any,
    status: str,
) -> str:
    """候选指纹（Q4 的**冻结字段集**）。

    唯一键是 ``(tenant_id, ocr_run_id, candidate_fingerprint)`` ⇒ 指纹里含
    ``field_key`` 与 ``page_no``/``sheet_name``，**不含** run（run 在唯一键里）。
    同一字段、同一 run、不同页 ⇒ 指纹不同 ⇒ **多行并存**（本任务的验收硬指标）。
    """

    return sha256_spec(
        {
            "field_key": field_key,
            "page_no": None if page_no is None else int(page_no),
            "sheet_name": sheet_name,
            "raw_text": raw_text,
            "normalized_value": normalized_value,
            "status": status,
        }
    )


def _tenant_unique(table: str) -> UniqueConstraint:
    """复合外键目标唯一键：``(id, tenant_id)``。"""

    return UniqueConstraint("id", "tenant_id", name=f"uq_{table}_id_tenant")


def _document_fk(table: str, *, ondelete: str = "CASCADE"):
    return ForeignKeyConstraint(
        ["document_id", "tenant_id"],
        ["documents.id", "documents.tenant_id"],
        name=f"fk_{table}_document_tenant",
        ondelete=ondelete,
        deferrable=True,
        initially="DEFERRED",
    )


def _revision_fk(table: str, *, ondelete: str = "CASCADE"):
    return ForeignKeyConstraint(
        ["revision_id", "tenant_id"],
        ["document_revisions.id", "document_revisions.tenant_id"],
        name=f"fk_{table}_revision_tenant",
        ondelete=ondelete,
        deferrable=True,
        initially="DEFERRED",
    )


def _bbox_checks(prefix: str) -> tuple[CheckConstraint, ...]:
    """``prefix`` 为表名前缀；三条 CHECK 是"bbox 要么全 NULL 要么四值俱全"的 DB 兜底。"""

    return (
        CheckConstraint(
            "(bbox_left IS NULL AND bbox_top IS NULL AND bbox_right IS NULL "
            "AND bbox_bottom IS NULL) OR (bbox_left IS NOT NULL AND bbox_top IS NOT NULL "
            "AND bbox_right IS NOT NULL AND bbox_bottom IS NOT NULL)",
            name=f"ck_{prefix}_bbox_all_or_none",
        ),
        CheckConstraint(
            "bbox_left IS NULL OR bbox_left < bbox_right",
            name=f"ck_{prefix}_bbox_left_lt_right",
        ),
        CheckConstraint(
            "bbox_top IS NULL OR bbox_top < bbox_bottom",
            name=f"ck_{prefix}_bbox_top_lt_bottom",
        ),
        CheckConstraint(
            "(bbox_left IS NULL) = (bbox_source IS NULL)",
            name=f"ck_{prefix}_bbox_source_paired",
        ),
        CheckConstraint(
            "coord_space IN ('absolute', 'normalized')",
            name=f"ck_{prefix}_coord_space",
        ),
    )


# ============================================================================
# ① document_revisions：不可变内容修订（追加型）
# ============================================================================


class DocumentRevision(TenantOwnedMixin, Base):
    """一个文档的**不可变**内容修订（同一份字节只留一条）。

    唯一 ``(tenant, document, content_hash)`` = 重复上传同一份字节不产生新修订；
    唯一 ``(tenant, document, revision_no)`` = 修订号单调。**没有** ``updated_at``
    （追加型，判据同 ``rule_lifecycle.APPEND_ONLY_TABLES``）：换内容必须新修订。
    """

    __tablename__ = "document_revisions"
    __table_args__ = (
        _tenant_unique("document_revisions"),
        _document_fk("document_revisions"),
        UniqueConstraint(
            "tenant_id",
            "document_id",
            "content_hash",
            name="uq_document_revisions_content",
        ),
        UniqueConstraint(
            "tenant_id",
            "document_id",
            "revision_no",
            name="uq_document_revisions_no",
        ),
        CheckConstraint("revision_no >= 1", name="ck_document_revisions_revision_no"),
        CheckConstraint("page_count >= 0", name="ck_document_revisions_page_count"),
        CheckConstraint(
            "byte_size IS NULL OR byte_size >= 0", name="ck_document_revisions_byte_size"
        ),
        Index("ix_document_revisions_document", "tenant_id", "document_id"),
        Index("ix_document_revisions_content_hash", "content_hash"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    revision_no: Mapped[int] = mapped_column(Integer, nullable=False)
    # 原文件字节的 sha256（与 documents 行绑定：同一文档同一内容只有一条修订）
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    mime_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    page_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=sa_text("0"), default=0
    )
    byte_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 原文件引用（本地路径 / 对象存储 key）；页渲染图另存 document_pages.image_ref
    original_ref: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    # native_text / render / local_ocr / vision_reread / human_correction / legacy_projection
    ingest_source: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        server_default=sa_text("'legacy_projection'"),
        default="legacy_projection",
    )
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<DocumentRevision {self.document_id} #{self.revision_no}>"


# ============================================================================
# ② document_pages：页（混合表：内容列冻结 + 状态列可变）
# ============================================================================


class DocumentPage(TenantOwnedMixin, Base):
    """一页（PDF 页 / 图片页 / XLSX sheet）：**内容列冻结 + 状态列可变**的混合表。

    - 内容列（尺寸 / 旋转 / 坐标空间 / 渲染形态 / 图片引用 / 页种类 / sheet 名 / quality）
      一旦落库不得变更——它们是"这一页当时长什么样"的事实（由 ORM 守卫按
      :data:`PAGE_MUTABLE_COLUMNS_ON_INGEST` 强制）。改内容必须新 ``DocumentRevision``。
    - 状态列（``ingest_status`` / ``attempt_count`` / ``error`` / 起止时间）是 E4.2 的
      **页级 checkpoint**：中断后只重跑非 ``done`` 的页（Q3：不额外建 ``ocr_page_runs``）。
    - ``coord_space`` 与页尺寸一起回答"bbox 是绝对坐标还是 0-1 比例"（R8）；
      模型侧一律存**绝对**坐标，归一化留给兼容投影。
    - ``page_kind='sheet'`` 必须有 ``sheet_name``；``render_kind='raster'`` 必须有
      ``image_ref``（没有图就没有"扫描页"这回事）。
    """

    __tablename__ = "document_pages"
    __table_args__ = (
        _tenant_unique("document_pages"),
        _revision_fk("document_pages"),
        UniqueConstraint(
            "tenant_id", "revision_id", "page_no", name="uq_document_pages_page_no"
        ),
        CheckConstraint("page_no >= 1", name="ck_document_pages_page_no"),
        CheckConstraint(
            "page_kind IN ('page', 'sheet')", name="ck_document_pages_page_kind"
        ),
        CheckConstraint(
            "(page_kind = 'sheet') = (sheet_name IS NOT NULL)",
            name="ck_document_pages_sheet_name",
        ),
        CheckConstraint(
            "render_kind IN ('text_layer', 'raster', 'embedded_image')",
            name="ck_document_pages_render_kind",
        ),
        CheckConstraint(
            "render_kind <> 'raster' OR image_ref IS NOT NULL",
            name="ck_document_pages_raster_image_ref",
        ),
        CheckConstraint(
            "coord_space IN ('absolute', 'normalized')",
            name="ck_document_pages_coord_space",
        ),
        CheckConstraint("rotation IN (0, 90, 180, 270)", name="ck_document_pages_rotation"),
        CheckConstraint("width IS NULL OR width >= 0", name="ck_document_pages_width"),
        CheckConstraint("height IS NULL OR height >= 0", name="ck_document_pages_height"),
        CheckConstraint("attempt_count >= 0", name="ck_document_pages_attempt_count"),
        Index("ix_document_pages_revision", "tenant_id", "revision_id", "page_no"),
        Index("ix_document_pages_ingest_status", "tenant_id", "ingest_status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    page_no: Mapped[int] = mapped_column(Integer, nullable=False)
    # page（PDF/图片页） / sheet（XLSX 工作表）
    page_kind: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=sa_text("'page'"), default="page"
    )
    sheet_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # 页尺寸（同一 coord_space 下的绝对像素 / 点）；未知则 NULL，**不伪造**
    width: Mapped[float | None] = mapped_column(Float, nullable=True)
    height: Mapped[float | None] = mapped_column(Float, nullable=True)
    rotation: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=sa_text("0"), default=0
    )
    coord_space: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=sa_text("'absolute'"), default="absolute"
    )
    # text_layer / raster / embedded_image（与黄金集 PAGE_RENDERS 同词表）
    render_kind: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=sa_text("'text_layer'"), default="text_layer"
    )
    image_ref: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # {"dpi":...,"blur":...,"blank_ratio":...,"clip_ratio":...}（结构化事实，无思维链键）
    quality: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    # ---- 以下为状态列（E4.2 的页级 checkpoint，可变）----
    ingest_status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=sa_text("'pending'"), default="pending"
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=sa_text("0"), default=0
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<DocumentPage {self.revision_id} p{self.page_no} [{self.ingest_status}]>"


# ============================================================================
# ③ ocr_runs：一次抽取运行（可变状态机 + 重试链）
# ============================================================================


class OcrRun(TenantOwnedMixin, Base):
    """一次"从某一修订抽出文本 / 字段 / 定向重读"的运行（R10：名字不改，用 ``run_kind`` 明示）。

    - ``parent_run_id`` 是**重试链**：同 ``page_scope`` 的再次尝试指向上一次；
      换引擎 / 定向重读是**新 run**，parent 只指被它替代的那一次尝试（照 E2.3 先例）。
    - ``page_scope`` 是页号数组（``[]`` = 整篇）：重试链按它对齐。
    - ``prompt_snapshot`` **只存 key / 哈希 / 来源**（``{"prompt_keys":[...],
      "rendered_sha256":...,"resolved_version":...}``）——**不存提示词正文**；
      ``PROMPT_META`` 当前没有 version 字段 ⇒ **不伪造版本号**，内容身份＝``rendered_sha256``
      （``resolved_version`` 取 ``system_settings.updated_at`` 或 ``"builtin"``）。
    - ``idempotency_key`` 是**部分唯一**：同一个幂等键只允许一条 run（重放走命中，不是新行）。
    - 人工修正走 ``run_kind='human_correction'``（红线 2：修正沉淀成数据，不整字典覆盖）。
    """

    __tablename__ = "ocr_runs"
    __table_args__ = (
        _tenant_unique("ocr_runs"),
        _document_fk("ocr_runs"),
        _revision_fk("ocr_runs"),
        ForeignKeyConstraint(
            ["parent_run_id", "tenant_id"],
            ["ocr_runs.id", "ocr_runs.tenant_id"],
            name="fk_ocr_runs_parent_run_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        Index(
            "uq_ocr_runs_idempotency",
            "tenant_id",
            "idempotency_key",
            unique=True,
            postgresql_where=sa_text("idempotency_key IS NOT NULL"),
        ),
        CheckConstraint(
            "run_kind IN ('scanned_ocr', 'native_text', 'targeted_reread', "
            "'human_correction', 'legacy_projection')",
            name="ck_ocr_runs_run_kind",
        ),
        CheckConstraint(
            "status IN ('pending', 'running', 'done', 'partial', 'failed', 'cancelled')",
            name="ck_ocr_runs_status",
        ),
        CheckConstraint("attempt >= 1", name="ck_ocr_runs_attempt"),
        CheckConstraint("jsonb_typeof(page_scope) = 'array'", name="ck_ocr_runs_page_scope"),
        Index("ix_ocr_runs_document_status", "tenant_id", "document_id", "status"),
        Index("ix_ocr_runs_revision", "tenant_id", "revision_id"),
        Index("ix_ocr_runs_parent_run_id", "parent_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # 双 FK：复合 NO ACTION DEFERRED（租户一致）+ 同列 SET NULL（父运行删除后子运行保留）
    parent_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("ocr_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    # 见 RUN_KINDS（scanned_ocr / native_text / targeted_reread / human_correction /
    # legacy_projection）
    run_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=sa_text("'pending'"), default="pending"
    )
    attempt: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=sa_text("1"), default=1
    )
    # [] = 整篇；[2] = 只重读第 2 页（重试链按 page_scope 对齐）
    page_scope: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_ARRAY, default=list
    )
    engine: Mapped[str | None] = mapped_column(String(64), nullable=True)
    model_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # {"prompt_keys":[...],"rendered_sha256":"<64hex>","resolved_version":"builtin"|<ts>}
    prompt_snapshot: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    # 引擎参数（dpi / min_confidence / 温度等；只放结构化事实）
    config: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    # E0.1 词表的十键快照（"这一跑当时开着哪些开关"）
    feature_flags_snapshot: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    pipeline_version: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=sa_text("'legacy-v1'"), default="legacy-v1"
    )
    # {"pages":2,"spans":37,"facts":5,"llm_calls":3,"duration_ms":8123}
    stats: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<OcrRun {self.id} {self.run_kind} [{self.status}]>"


# ============================================================================
# ④ evidence_spans：逐字 span（追加型 / 不可变）
# ============================================================================


class EvidenceSpan(TenantOwnedMixin, Base):
    """一段**逐字**证据文本（行 / 词 / 单元格），是 citation 的最小不可变单位。

    - ``text`` 逐字保存，``text_sha256`` 是它的内容身份；``span_fingerprint`` 唯一
      ⇒ 同一修订同一页同一序号的同一段文本只落一行（重放幂等）。
    - bbox 四值与 ``bbox_source`` **同 NULL 或同非 NULL**（Q6：旧文档没有坐标就全 NULL，
      **绝不**用页级 / 文档级信息伪造）；``confidence`` 不知道就 NULL。
    - ``coord_space`` 与 ``document_pages.coord_space`` 同词表（R8：模型存绝对坐标）。
    - ``ocr_run_id`` 可空（E4.4 的存量回填没有 run，如实留 NULL）；
      双 FK：复合 NO ACTION DEFERRED + 同列 SET NULL。
    """

    __tablename__ = "evidence_spans"
    __table_args__ = (
        _tenant_unique("evidence_spans"),
        _revision_fk("evidence_spans"),
        ForeignKeyConstraint(
            ["page_id", "tenant_id"],
            ["document_pages.id", "document_pages.tenant_id"],
            name="fk_evidence_spans_page_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["ocr_run_id", "tenant_id"],
            ["ocr_runs.id", "ocr_runs.tenant_id"],
            name="fk_evidence_spans_run_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        UniqueConstraint(
            "tenant_id", "span_fingerprint", name="uq_evidence_spans_fingerprint"
        ),
        CheckConstraint("kind IN ('line', 'word', 'cell')", name="ck_evidence_spans_kind"),
        CheckConstraint("page_no >= 1", name="ck_evidence_spans_page_no"),
        CheckConstraint("ordinal >= 0", name="ck_evidence_spans_ordinal"),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="ck_evidence_spans_confidence",
        ),
        *_bbox_checks("evidence_spans"),
        Index("ix_evidence_spans_revision_page", "tenant_id", "revision_id", "page_no"),
        Index("ix_evidence_spans_page_id", "page_id"),
        Index("ix_evidence_spans_run_id", "ocr_run_id"),
        Index("ix_evidence_spans_text_sha256", "tenant_id", "text_sha256"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    page_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # 冗余但**必要**：citation 与指纹都按页号定位，不能只靠 join
    page_no: Mapped[int] = mapped_column(Integer, nullable=False)
    ocr_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("ocr_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    ordinal: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=sa_text("0"), default=0
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)
    text_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    bbox_left: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_top: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_right: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_bottom: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_source: Mapped[str | None] = mapped_column(String(24), nullable=True)
    coord_space: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=sa_text("'absolute'"), default="absolute"
    )
    # 字段级置信度：不知道就 NULL（**绝不**继承页级 / 文档级均值）
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    span_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<EvidenceSpan p{self.page_no}.{self.ordinal} [{self.kind}]>"


# ============================================================================
# ⑤ table_regions：表格区域（追加型 / 不可变）
# ============================================================================


class TableRegion(TenantOwnedMixin, Base):
    """一张表（多级表头 / 合并单元格 / 跨页表格的**一页一段**）。

    拆 ``TableRegion`` / ``TableCell`` 的理由（Q3）：单元级 citation 与"合并单元格"
    都需要单元粒度；区域粒度只回答"这是哪张表、几行几列、表头几行"。
    """

    __tablename__ = "table_regions"
    __table_args__ = (
        _tenant_unique("table_regions"),
        _revision_fk("table_regions"),
        ForeignKeyConstraint(
            ["page_id", "tenant_id"],
            ["document_pages.id", "document_pages.tenant_id"],
            name="fk_table_regions_page_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["ocr_run_id", "tenant_id"],
            ["ocr_runs.id", "ocr_runs.tenant_id"],
            name="fk_table_regions_run_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        UniqueConstraint(
            "tenant_id", "region_fingerprint", name="uq_table_regions_fingerprint"
        ),
        CheckConstraint("page_no >= 1", name="ck_table_regions_page_no"),
        CheckConstraint("row_count >= 0", name="ck_table_regions_row_count"),
        CheckConstraint("col_count >= 0", name="ck_table_regions_col_count"),
        CheckConstraint(
            "header_row_count >= 0 AND header_row_count <= row_count",
            name="ck_table_regions_header_rows",
        ),
        CheckConstraint(
            "header_col_count >= 0 AND header_col_count <= col_count",
            name="ck_table_regions_header_cols",
        ),
        CheckConstraint(
            "(page_kind = 'sheet') = (sheet_name IS NOT NULL)",
            name="ck_table_regions_sheet_name",
        ),
        CheckConstraint(
            "page_kind IN ('page', 'sheet')", name="ck_table_regions_page_kind"
        ),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="ck_table_regions_confidence",
        ),
        *_bbox_checks("table_regions"),
        Index("ix_table_regions_revision_page", "tenant_id", "revision_id", "page_no"),
        Index("ix_table_regions_page_id", "page_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    page_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    page_no: Mapped[int] = mapped_column(Integer, nullable=False)
    ocr_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("ocr_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    page_kind: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=sa_text("'page'"), default="page"
    )
    sheet_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    row_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=sa_text("0"), default=0
    )
    col_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=sa_text("0"), default=0
    )
    # 多级表头：前 N 行 / 前 M 列是表头（0 = 无表头）
    header_row_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=sa_text("0"), default=0
    )
    header_col_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=sa_text("0"), default=0
    )
    caption: Mapped[str | None] = mapped_column(Text, nullable=True)
    bbox_left: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_top: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_right: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_bottom: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_source: Mapped[str | None] = mapped_column(String(24), nullable=True)
    coord_space: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=sa_text("'absolute'"), default="absolute"
    )
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    region_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<TableRegion p{self.page_no} {self.row_count}x{self.col_count}>"


# ============================================================================
# ⑥ table_cells：表格单元（追加型 / 不可变）
# ============================================================================


class TableCell(TenantOwnedMixin, Base):
    """一个表格单元：行列 + 合并跨度 + 逐字原文（单元级 citation 的来源）。

    唯一 ``(tenant, region, row, col, row_span, col_span)`` = 网格位置唯一，
    "合并单元格"用 ``row_span`` / ``col_span`` 表达（被合并覆盖的格子不落行）。
    """

    __tablename__ = "table_cells"
    __table_args__ = (
        _tenant_unique("table_cells"),
        ForeignKeyConstraint(
            ["region_id", "tenant_id"],
            ["table_regions.id", "table_regions.tenant_id"],
            name="fk_table_cells_region_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        UniqueConstraint(
            "tenant_id",
            "region_id",
            "row_index",
            "col_index",
            "row_span",
            "col_span",
            name="uq_table_cells_grid",
        ),
        CheckConstraint("row_index >= 0", name="ck_table_cells_row_index"),
        CheckConstraint("col_index >= 0", name="ck_table_cells_col_index"),
        CheckConstraint("row_span >= 1", name="ck_table_cells_row_span"),
        CheckConstraint("col_span >= 1", name="ck_table_cells_col_span"),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="ck_table_cells_confidence",
        ),
        *_bbox_checks("table_cells"),
        Index("ix_table_cells_region", "tenant_id", "region_id", "row_index", "col_index"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    region_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    row_index: Mapped[int] = mapped_column(Integer, nullable=False)
    col_index: Mapped[int] = mapped_column(Integer, nullable=False)
    row_span: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=sa_text("1"), default=1
    )
    col_span: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=sa_text("1"), default=1
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)
    text_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    is_header: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=sa_text("false"), default=False
    )
    bbox_left: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_top: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_right: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_bottom: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_source: Mapped[str | None] = mapped_column(String(24), nullable=True)
    coord_space: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=sa_text("'absolute'"), default="absolute"
    )
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<TableCell r{self.row_index}c{self.col_index} {self.text[:16]!r}>"


# ============================================================================
# ⑦ extraction_plans：规则驱动的抽取计划（可变状态机）
# ============================================================================


class ExtractionPlan(TenantOwnedMixin, Base):
    """由 ``RuleSetVersion`` 编译出的抽取计划（E5.1 的生产者，E4.1 只定义结构）。

    - 唯一（**部分**）``(tenant, review_task, schema_version, planner_version)
      WHERE review_task_id IS NOT NULL``：同一任务同一 planner 版本只允许一份计划；
      规则集级（``review_task_id IS NULL``）计划不受该闸门限制。
    - ``completion_condition`` 的 **schema 归 E5.1**（R3a：E4.1 只留 JSONB + 升版规则）；
      升版必须改 ``schema_version``（旧计划行不就地改写）。
    - ``rule_set_version_id`` 的复合外键是 ``NO ACTION DEFERRED``：**被计划引用的版本
      不允许删除**（计划是可复现的事实，不允许出现悬挂引用）。
    - ``review_task_id`` 双 FK：复合 NO ACTION DEFERRED（租户一致）+ 同列 SET NULL
      （任务被清理后计划仍可追溯）。
    """

    __tablename__ = "extraction_plans"
    __table_args__ = (
        _tenant_unique("extraction_plans"),
        ForeignKeyConstraint(
            ["rule_set_version_id", "tenant_id"],
            ["rule_set_versions.id", "rule_set_versions.tenant_id"],
            name="fk_extraction_plans_version_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["review_task_id", "tenant_id"],
            ["review_tasks.id", "review_tasks.tenant_id"],
            name="fk_extraction_plans_review_task_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        Index(
            "uq_extraction_plans_task_planner",
            "tenant_id",
            "review_task_id",
            "schema_version",
            "planner_version",
            unique=True,
            postgresql_where=sa_text("review_task_id IS NOT NULL"),
        ),
        CheckConstraint(
            "status IN ('draft', 'active', 'completed', 'failed', 'superseded')",
            name="ck_extraction_plans_status",
        ),
        Index("ix_extraction_plans_version", "tenant_id", "rule_set_version_id"),
        Index("ix_extraction_plans_review_task", "review_task_id"),
        Index("ix_extraction_plans_status", "tenant_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    rule_set_version_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    review_task_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("review_tasks.id", ondelete="SET NULL"),
        nullable=True,
    )
    schema_version: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=sa_text("'1.0'"), default="1.0"
    )
    planner_version: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        server_default=sa_text("'evidence_planner/1'"),
        default="evidence_planner/1",
    )
    # [{"need_key":"need.xxx","semantic_query":...,"risk_level":...}]（结构见 E5.1）
    requirements: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_ARRAY, default=list
    )
    # 计划级完成条件（schema 归 E5.1；E4.1 只留列 + 升版规则）
    completion_condition: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=sa_text("'draft'"), default="draft"
    )
    stats: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<ExtractionPlan {self.id} {self.planner_version} [{self.status}]>"


# ============================================================================
# ⑧ extraction_needs：计划里的一条"要找什么"（可变状态机）
# ============================================================================


class ExtractionNeed(TenantOwnedMixin, Base):
    """计划中的一条需求：语义查询 + 对象/字段 + 风险等级 + 终态。

    **刻意不设 ``selected_fact_id``**：那会与 ``canonical_facts.need_id`` 成环
    （互相引用 ⇒ 插入顺序无法表达）。"选中的事实"只由 :class:`CanonicalFact` 单向指回。
    """

    __tablename__ = "extraction_needs"
    __table_args__ = (
        _tenant_unique("extraction_needs"),
        ForeignKeyConstraint(
            ["plan_id", "tenant_id"],
            ["extraction_plans.id", "extraction_plans.tenant_id"],
            name="fk_extraction_needs_plan_tenant",
            ondelete="CASCADE",
            deferrable=True,
            initially="DEFERRED",
        ),
        UniqueConstraint(
            "tenant_id", "plan_id", "need_key", name="uq_extraction_needs_key"
        ),
        CheckConstraint(
            "status IN ('open', 'satisfied', 'unsatisfied', 'escalated', 'skipped')",
            name="ck_extraction_needs_status",
        ),
        CheckConstraint(
            "risk_level IN ('low', 'medium', 'high')", name="ck_extraction_needs_risk_level"
        ),
        CheckConstraint(
            "fact_type IS NULL OR fact_type IN ('text', 'money', 'number', 'date', "
            "'boolean', 'identifier', 'quantity', 'duration')",
            name="ck_extraction_needs_fact_type",
        ),
        CheckConstraint("attempt_count >= 0", name="ck_extraction_needs_attempt_count"),
        Index("ix_extraction_needs_plan_status", "tenant_id", "plan_id", "status"),
        Index("ix_extraction_needs_need_key", "need_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    plan_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # E0.2 的 ``need.*`` 稳定 id（同一计划内唯一）
    need_key: Mapped[str] = mapped_column(String(160), nullable=False)
    semantic_query: Mapped[str] = mapped_column(Text, nullable=False)
    # {"fields":[...],"doc_types":[...],"currency":...,"unit":...,"aggregate":...}
    object_scope: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    fact_type: Mapped[str | None] = mapped_column(String(24), nullable=True)
    risk_level: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=sa_text("'medium'"), default="medium"
    )
    completion_condition: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    status: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=sa_text("'open'"), default="open"
    )
    # 合并相同 need 时**保留引用它的规则 id**（E5.1 要求）
    ref_rule_ids: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_ARRAY, default=list
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=sa_text("0"), default=0
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<ExtractionNeed {self.need_key} [{self.status}]>"


# ============================================================================
# ⑨ fact_candidates：候选事实（追加型 / 不可变；多页多值并存的载体）
# ============================================================================


class FactCandidate(TenantOwnedMixin, Base):
    """一条**候选**事实（抓住什么记什么；"选中"是 :class:`CanonicalFact` 的事）。

    - **多页多值并存**：唯一键 ``(tenant, ocr_run_id, candidate_fingerprint)``，
      指纹含 ``field_key/page_no/sheet_name/raw_text/normalized_value/status``
      ⇒ 同一字段在第 1 页与第 2 页给出不同值 ⇒ **两行**，谁都不覆盖谁。
    - 原样保留三种状态：``raw_text`` 永远逐字保留；``normalized_value`` 可以为 NULL
      （归一化不了就如实留 NULL）；归一化过程记 ``normalization``
      （``{"converter":...,"dropped":[...]}``，"能由 raw_text + converter 重放"）。
    - 截断 ⇒ ``status='truncated'``（**不是**给个值）；看不清 ⇒ ``'illegible'``；
      多来源冲突 ⇒ ``'conflicting'``；未处理区域 ⇒ ``'unprocessed'``。
    - ``origin='human_correction'`` / ``'legacy_projection'``：人工修正与存量回填
      也走本表（红线 2：修正沉淀成数据）。
    - ``source_span_ids`` 刻意**无 FK**（R3a）：登记 E8 孤儿清理。
    """

    __tablename__ = "fact_candidates"
    __table_args__ = (
        _tenant_unique("fact_candidates"),
        _document_fk("fact_candidates"),
        _revision_fk("fact_candidates"),
        ForeignKeyConstraint(
            ["ocr_run_id", "tenant_id"],
            ["ocr_runs.id", "ocr_runs.tenant_id"],
            name="fk_fact_candidates_run_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["need_id", "tenant_id"],
            ["extraction_needs.id", "extraction_needs.tenant_id"],
            name="fk_fact_candidates_need_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        UniqueConstraint(
            "tenant_id",
            "ocr_run_id",
            "candidate_fingerprint",
            name="uq_fact_candidates_run_fingerprint",
        ),
        CheckConstraint(
            "status IN ('present', 'illegible', 'truncated', 'conflicting', 'unprocessed')",
            name="ck_fact_candidates_status",
        ),
        CheckConstraint(
            "fact_type IS NULL OR fact_type IN ('text', 'money', 'number', 'date', "
            "'boolean', 'identifier', 'quantity', 'duration')",
            name="ck_fact_candidates_fact_type",
        ),
        CheckConstraint(
            "origin IN ('local_ocr', 'native_text', 'llm_field_extract', "
            "'vision_reread', 'human_correction', 'legacy_projection')",
            name="ck_fact_candidates_origin",
        ),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="ck_fact_candidates_confidence",
        ),
        CheckConstraint("page_no IS NULL OR page_no >= 1", name="ck_fact_candidates_page_no"),
        # 刻意**不建** (document_id, field_key) 唯一键：那正是"最后一个值覆盖"的形态
        Index("ix_fact_candidates_document_field", "tenant_id", "document_id", "field_key"),
        Index("ix_fact_candidates_revision", "tenant_id", "revision_id"),
        Index("ix_fact_candidates_run_id", "ocr_run_id"),
        Index("ix_fact_candidates_need_id", "need_id"),
        Index("ix_fact_candidates_status", "tenant_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    revision_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # NOT NULL：候选必须有 run 溯源（人工修正 / 存量回填也要发自己的 run，见 RUN_KINDS）；
    # 只挂复合 NO ACTION DEFERRED ⇒ 被候选引用的 run 不允许删除（证据不丢溯源）
    ocr_run_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # 双 FK：复合 NO ACTION DEFERRED + 同列 SET NULL（计划/需求被清理后候选行**存活**）
    need_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("extraction_needs.id", ondelete="SET NULL"),
        nullable=True,
    )
    field_key: Mapped[str] = mapped_column(String(200), nullable=False)
    fact_type: Mapped[str | None] = mapped_column(String(24), nullable=True)
    raw_text: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_value: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    # {"converter":"money.v1","dropped":[{"key":"...","reason":"..."}],"replayable":true}
    normalization: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    unit: Mapped[str | None] = mapped_column(String(32), nullable=True)
    page_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sheet_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # 无 FK（R3a）：登记 E8 孤儿清理
    source_span_ids: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_ARRAY, default=list
    )
    origin: Mapped[str] = mapped_column(String(24), nullable=False)
    candidate_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<FactCandidate {self.field_key}@p{self.page_no} "
            f"[{self.status}] {self.raw_text[:16]!r}>"
        )


# ============================================================================
# ⑩ canonical_facts：被选中的事实（可变状态机 + 取代链）
# ============================================================================


class CanonicalFact(TenantOwnedMixin, Base):
    """一个"槽位"上的**裁决事实**：从 N 条候选里选中一条（或如实为 absent/not_found）。

    - ``slot_key`` 解决"唯一索引里 NULL 互不相等"：槽位 = ``field_key`` + 作用域
      （页 / sheet / 聚合口径），**NOT NULL** ⇒ active 部分唯一才真的能挡住重复裁决。
    - **active 部分唯一** ``(tenant, document, slot_key) WHERE superseded_by_fact_id IS NULL``
      + ``superseded_by_fact_id`` 取代链 ⇒ 一个槽同时留下 N 条候选 + 1 条 active 裁决 + 历史链。
    - 取代必须**两段式 flush**（部分唯一索引不能 DEFERRABLE）::

          old.superseded_by_fact_id = new.id; old.superseded_at = now(); session.flush()
          session.add(new); session.commit()

      被取代时只有 :data:`CANONICAL_FACT_MUTABLE_COLUMNS_ON_SUPERSEDE` 允许变化
      （内容列不得在"标记取代"的同一次 UPDATE 里被改写，由 ORM 守卫强制）。
    - ``conflicting`` 的裁决**不投影选中值**（R9：旧审查对它判 ``unverifiable``；
      投影选中值需要同时投影状态标记，而前端 ``saveFields`` 会把标记当真实字段写回）。
    - ``selected_candidate_id`` / ``superseded_by_fact_id`` 只挂复合
      ``NO ACTION DEFERRED``（无 SET NULL）：引用链不允许被悄悄清空
      （候选/后继被删 ⇒ 报错；文档整体清理时同批删除，延迟检查到 COMMIT 自然通过）。
    """

    __tablename__ = "canonical_facts"
    __table_args__ = (
        _tenant_unique("canonical_facts"),
        _document_fk("canonical_facts"),
        ForeignKeyConstraint(
            ["plan_id", "tenant_id"],
            ["extraction_plans.id", "extraction_plans.tenant_id"],
            name="fk_canonical_facts_plan_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["need_id", "tenant_id"],
            ["extraction_needs.id", "extraction_needs.tenant_id"],
            name="fk_canonical_facts_need_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["selected_candidate_id", "tenant_id"],
            ["fact_candidates.id", "fact_candidates.tenant_id"],
            name="fk_canonical_facts_selected_candidate_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        ForeignKeyConstraint(
            ["superseded_by_fact_id", "tenant_id"],
            ["canonical_facts.id", "canonical_facts.tenant_id"],
            name="fk_canonical_facts_superseded_by_tenant",
            ondelete="NO ACTION",
            deferrable=True,
            initially="DEFERRED",
        ),
        Index(
            "uq_canonical_facts_active_slot",
            "tenant_id",
            "document_id",
            "slot_key",
            unique=True,
            postgresql_where=sa_text("superseded_by_fact_id IS NULL"),
        ),
        CheckConstraint(
            "status IN ('present', 'absent', 'not_found', 'illegible', 'truncated', "
            "'conflicting', 'unprocessed')",
            name="ck_canonical_facts_status",
        ),
        CheckConstraint(
            "fact_type IS NULL OR fact_type IN ('text', 'money', 'number', 'date', "
            "'boolean', 'identifier', 'quantity', 'duration')",
            name="ck_canonical_facts_fact_type",
        ),
        CheckConstraint(
            "decided_by IN ('llm', 'human', 'system')", name="ck_canonical_facts_decided_by"
        ),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="ck_canonical_facts_confidence",
        ),
        CheckConstraint(
            "superseded_by_fact_id IS NULL OR superseded_at IS NOT NULL",
            name="ck_canonical_facts_superseded_at",
        ),
        CheckConstraint(
            "superseded_by_fact_id IS NULL OR superseded_by_fact_id <> id",
            name="ck_canonical_facts_not_self_superseded",
        ),
        CheckConstraint("page_no IS NULL OR page_no >= 1", name="ck_canonical_facts_page_no"),
        Index("ix_canonical_facts_document_field", "tenant_id", "document_id", "field_key"),
        Index("ix_canonical_facts_plan_id", "plan_id"),
        Index("ix_canonical_facts_need_id", "need_id"),
        Index("ix_canonical_facts_selected_candidate_id", "selected_candidate_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    # 双 FK：复合 NO ACTION DEFERRED + 同列 SET NULL（计划/需求被清理后裁决行存活）
    plan_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("extraction_plans.id", ondelete="SET NULL"),
        nullable=True,
    )
    need_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("extraction_needs.id", ondelete="SET NULL"),
        nullable=True,
    )
    field_key: Mapped[str] = mapped_column(String(200), nullable=False)
    # 槽位 = field_key + 作用域（页 / sheet / 聚合口径）；NOT NULL 才能让 active 唯一生效
    slot_key: Mapped[str] = mapped_column(String(320), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False)
    fact_type: Mapped[str | None] = mapped_column(String(24), nullable=True)
    raw_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    normalized_value: Mapped[Any | None] = mapped_column(JSONB, nullable=True)
    normalization: Mapped[dict] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_OBJECT, default=dict
    )
    confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    currency: Mapped[str | None] = mapped_column(String(3), nullable=True)
    unit: Mapped[str | None] = mapped_column(String(32), nullable=True)
    page_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sheet_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # 被选中的候选（absent / not_found 时为 NULL —— 那是"没看到"，不是"看到了空值"）
    selected_candidate_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    # 无 FK（R3a）：登记 E8 孤儿清理
    supporting_candidate_ids: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_ARRAY, default=list
    )
    source_span_ids: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=JSONB_DEFAULT_ARRAY, default=list
    )
    # llm / human / system
    decided_by: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=sa_text("'system'"), default="system"
    )
    superseded_by_fact_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<CanonicalFact {self.field_key} [{self.status}] slot={self.slot_key}>"


#: 10 个模型类（顺序与依赖一致，便于按序建行）。
EVIDENCE_MODELS: tuple[type[Base], ...] = (
    DocumentRevision,
    DocumentPage,
    OcrRun,
    EvidenceSpan,
    TableRegion,
    TableCell,
    ExtractionPlan,
    ExtractionNeed,
    FactCandidate,
    CanonicalFact,
)

#: **不可变模型**（ORM 守卫用；5 张追加型表）。别名为计划书里的 ``IMMUTABLE_MODELS`` 措辞，
#: **绝不并入** ``rule_lifecycle_guards.IMMUTABLE_MODELS``（证据族用自己的元组）。
EVIDENCE_IMMUTABLE_MODELS: tuple[type, ...] = (
    DocumentRevision,
    EvidenceSpan,
    TableRegion,
    TableCell,
    FactCandidate,
)

IMMUTABLE_MODELS: tuple[type, ...] = EVIDENCE_IMMUTABLE_MODELS

#: ORM 守卫覆盖的模型集合 = 10 张证据表。
_GUARDED_MODEL_SET = frozenset(EVIDENCE_MODELS)


# ============================================================================
# ORM 守卫（与 DB 触发器双保险；证据族自己的上下文，不并入规则生命周期族）
# ============================================================================


class EvidenceImmutableError(RuntimeError):
    """试图修改不可变证据行（或冻结列 / 取代链）。"""


@contextmanager
def evidence_maintenance(session: Session) -> Iterator[Session]:
    """开启**证据族自己的**维护上下文（唯一允许删除不可变证据行的 ORM 通道）。

    与 ``rule_lifecycle_maintenance`` 同形但**不同 GUC**（``app.evidence_maintenance``）：
    清理证据不能顺带放开规则生命周期，反之亦然。``SET LOCAL`` 是事务级的，上下文内
    ``commit()`` 后 DB 侧窗口即结束。
    """

    previous = session.info.get(EVIDENCE_MAINTENANCE_INFO_KEY)
    session.info[EVIDENCE_MAINTENANCE_INFO_KEY] = True
    try:
        session.execute(sa_text(f"SET LOCAL {EVIDENCE_MAINTENANCE_SETTING} = 'on'"))
    except Exception:  # pragma: no cover - 非 PG / 会话不可用时退化为纯 ORM 标志
        pass
    try:
        yield session
    finally:
        try:
            session.execute(sa_text(f"SET LOCAL {EVIDENCE_MAINTENANCE_SETTING} = 'off'"))
        except Exception:  # pragma: no cover - 事务已中止时设置随回滚失效
            pass
        if previous is None:
            session.info.pop(EVIDENCE_MAINTENANCE_INFO_KEY, None)
        else:
            session.info[EVIDENCE_MAINTENANCE_INFO_KEY] = previous


def _in_maintenance(session: Session) -> bool:
    return bool(session.info.get(EVIDENCE_MAINTENANCE_INFO_KEY))


def _scalar(session: Session, column, predicate_column, value):
    """绕过租户过滤读单列（守卫必须看到真实行）。"""

    return session.execute(
        select(column).where(predicate_column == value).limit(1),
        execution_options={"autoflush": False},
    ).scalar()


def _document_gone(session: Session, document_id) -> bool:
    if document_id is None:
        return False
    documents = Base.metadata.tables["documents"]
    return _scalar(session, documents.c.id, documents.c.id, document_id) is None


def _revision_document_gone(session: Session, revision_id) -> bool:
    """修订行已不存在（级联清理中）或其归属文档已不存在。"""

    if revision_id is None:
        return False
    revisions = DocumentRevision.__table__
    document_id = _scalar(
        session, revisions.c.document_id, revisions.c.id, revision_id
    )
    if document_id is None:
        return True
    return _document_gone(session, document_id)


def _region_revision_gone(session: Session, region_id) -> bool:
    if region_id is None:
        return False
    regions = TableRegion.__table__
    revision_id = _scalar(session, regions.c.revision_id, regions.c.id, region_id)
    if revision_id is None:
        return True
    return _revision_document_gone(session, revision_id)


def _owning_document_gone(session: Session, obj: Any) -> bool:
    """归属 ``documents`` 行是否已不存在（级联清理的放行判据，与 DB 触发器同构）。"""

    if isinstance(obj, (DocumentRevision, FactCandidate)):
        return _document_gone(session, obj.document_id)
    if isinstance(obj, (DocumentPage, EvidenceSpan, TableRegion)):
        return _revision_document_gone(session, obj.revision_id)
    if isinstance(obj, TableCell):
        return _region_revision_gone(session, obj.region_id)
    return False


def _changed_attr_keys(obj: Any, *, ignore=frozenset()) -> list[str]:
    state = sa_inspect(obj)
    return [
        attr.key
        for attr in state.attrs
        if attr.key not in ignore and attr.history.has_changes()
    ]


def _reject(message: str) -> None:
    raise EvidenceImmutableError(f"evidence_immutable: {message}")


def _check_update(session: Session, obj: Any, changes: list[str]) -> None:
    if isinstance(obj, EVIDENCE_IMMUTABLE_MODELS):
        # 证据只能追加：维护上下文也不放行 UPDATE
        _reject(
            f"{type(obj).__tablename__} 不允许修改（证据只能追加），"
            f"尝试修改列: {sorted(changes)}"
        )

    if isinstance(obj, DocumentPage):
        illegal = sorted(set(changes) - set(PAGE_MUTABLE_COLUMNS_ON_INGEST))
        if illegal:
            _reject(
                f"document_pages 内容列冻结（只允许状态列 "
                f"{sorted(PAGE_MUTABLE_COLUMNS_ON_INGEST)} 变化），尝试修改列: {illegal}"
            )

    if isinstance(obj, CanonicalFact):
        allowed = set(CANONICAL_FACT_MUTABLE_COLUMNS_ON_SUPERSEDE)
        marking_supersede = "superseded_by_fact_id" in changes
        already_superseded = _scalar(
            session,
            CanonicalFact.__table__.c.superseded_by_fact_id,
            CanonicalFact.__table__.c.id,
            obj.id,
        )
        if already_superseded is not None or marking_supersede:
            illegal = sorted(set(changes) - allowed)
            if illegal:
                _reject(
                    "canonical_facts 取代（或无痕改写已取代行）只允许列 "
                    f"{sorted(allowed)} 变化，需两段式 flush；尝试修改列: {illegal}"
                )


def _check_delete(session: Session, obj: Any) -> None:
    if _in_maintenance(session):
        return
    if isinstance(obj, EVIDENCE_IMMUTABLE_MODELS) or isinstance(obj, DocumentPage):
        if _owning_document_gone(session, obj):
            return
        _reject(
            f"{type(obj).__tablename__} 不允许删除（证据只能追加；"
            "与归属文档一起级联清理或开启证据维护上下文）"
        )


def evidence_immutability_watcher(session: Session, flush_context, instances) -> None:
    """``before_flush`` 监听器：只筛 10 张证据表（其它对象零成本跳过）。"""

    for obj in list(session.dirty):
        if type(obj) in _GUARDED_MODEL_SET:
            changes = _changed_attr_keys(obj, ignore=frozenset({"updated_at"}))
            if changes:
                _check_update(session, obj, changes)

    for obj in session.deleted:
        if type(obj) in _GUARDED_MODEL_SET:
            _check_delete(session, obj)


#: 供测试 ``event.remove(EVIDENCE_IMMUTABILITY_HANDLER)`` 摘掉 ORM 守卫，
#: 验证 DB 触发器**独立**生效。
EVIDENCE_IMMUTABILITY_HANDLER = evidence_immutability_watcher


def register_evidence_guards() -> None:
    """幂等注册证据族 ``before_flush`` 监听器。"""

    if not event.contains(Session, "before_flush", EVIDENCE_IMMUTABILITY_HANDLER):
        event.listen(Session, "before_flush", EVIDENCE_IMMUTABILITY_HANDLER)


def is_registered() -> bool:
    return event.contains(Session, "before_flush", EVIDENCE_IMMUTABILITY_HANDLER)


register_evidence_guards()


__all__ = [
    "BBOX_SOURCES",
    "CANDIDATE_ORIGINS",
    "CANDIDATE_STATUSES",
    "CANONICAL_FACT_MUTABLE_COLUMNS_ON_SUPERSEDE",
    "COORD_SPACES",
    "CanonicalFact",
    "DECIDER_TYPES",
    "DocumentPage",
    "DocumentRevision",
    "EVIDENCE_APPEND_ONLY_TABLES",
    "EVIDENCE_MAINTENANCE_INFO_KEY",
    "EVIDENCE_MAINTENANCE_SETTING",
    "EVIDENCE_MODELS",
    "EVIDENCE_MUTABLE_TABLES",
    "EVIDENCE_IMMUTABLE_MODELS",
    "EVIDENCE_IMMUTABLE_TABLES",
    "EVIDENCE_PROJECTION_COLUMN",
    "EVIDENCE_PROJECTION_WRITER_MODULE",
    "EVIDENCE_PROJECTION_WRITER_TASK",
    "EVIDENCE_TABLES",
    "EVIDENCE_IMMUTABILITY_HANDLER",
    "EvidenceImmutableError",
    "EvidenceSpan",
    "ExtractionNeed",
    "ExtractionPlan",
    "FACT_STATUSES",
    "FACT_TYPES",
    "FactCandidate",
    "IMMUTABLE_MODELS",
    "LEGACY_PROJECTION_FORBIDDEN_NAMES",
    "NEED_STATUSES",
    "OcrRun",
    "PAGE_INGEST_STATUSES",
    "PAGE_KINDS",
    "PAGE_MUTABLE_COLUMNS_ON_INGEST",
    "PAGE_RENDER_KINDS",
    "PLAN_STATUSES",
    "PROJECTION_DRIFT_KEY_NORMALIZED",
    "QUALITY_ANOMALY_CODES",
    "QUALITY_DECISIONS",
    "QUALITY_INCOMPLETE_REASONS",
    "QUALITY_TOKEN_GAP_FACT_STATE",
    "REGISTERED_PROJECTION_WRITERS",
    "REVISION_INGEST_SOURCES",
    "RISK_LEVELS",
    "RUN_KINDS",
    "RUN_STATUSES",
    "SPAN_KINDS",
    "TableCell",
    "TableRegion",
    "candidate_fingerprint",
    "canonical_json",
    "evidence_maintenance",
    "is_registered",
    "region_fingerprint",
    "register_evidence_guards",
    "sha256_spec",
    "sha256_text",
    "span_fingerprint",
]
