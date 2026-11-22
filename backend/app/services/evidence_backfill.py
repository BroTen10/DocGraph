# -*- coding: utf-8 -*-
"""Task E4.4：存量文档证据回填（``run_kind='legacy_projection'``）。

**目标**：旧任务可查看，但**不伪造**不存在的坐标与置信度。

本模块把 E4.4 之前的存量文档（只有四个旧投影列有内容、没有 V2 证据行）回填成
"修订 → 页 → span → 候选"四层：

1. **修订**：内容身份＝**旧载荷文本本身**（``scheme='legacy_projection.v1'`` 的 scheme 摘要），
   不是文件字节——文件可能已被替换，拿当前字节当身份会把旧文本绑到新内容上（更隐蔽的伪造）；
   统一 scheme 还保证"文件还在 / 文件没了"两台环境得到**同一个修订**；
2. **页**：页轴**只在可证时**给出——layout 各页行块 ``"\\n".join`` 后**逐字节等于**旧文本才分页；
   否则 ``page_count=0``（未知）+ 1 个容器页，并在 ``run.stats`` 标 ``page_axis='unknown'``。
   **绝不猜页边界**（长文本无 layout 时硬分页就是编造）；
3. **span**：一格一行、``kind='line'``、``ordinal`` 为页内 0-based 下标（**空行参与编号**，
   保证重跑同序号）；``text`` **逐字**；bbox 四值与 ``bbox_source`` **全 NULL**、``confidence``
   恒 ``None``（不知道就 NULL）；空行**不落** span（与 ``persist_spans`` 同式）；
4. **候选**：文档级一条/键（``page_no=None``——旧字段是**文档级合并**产物，指页即伪造），
   ``origin='legacy_projection'``、``status='present'``、``confidence`` 恒 ``None``、
   ``source_span_ids`` 恒 ``[]``；类型与置信度**一律不猜**（例外：``has_stamp`` 是布尔列，
   如实标 ``fact_type='boolean'``）。空值与内部注解键**不造候选**（只计数）；
   **绝不造** ``absent`` / ``not_found`` 候选（``ck_fact_candidates_status`` 明确禁止：
   "票面没有"只能出现在裁决上）。

**三条"零破坏"纪律**（Q6/Q6c 裁决）：

- **不写旧列**（四个旧投影列一个字都不赋值）、**不写标记列**（标记列保持 ``{}``）：源码 AST
  守卫（旧列名只许出现在 :data:`LEGACY_BACKFILL_READER_FUNCTIONS` 声明的只读函数里）+
  数据面 ``legacy_row_snapshot`` 前后逐字段比对 + "把 ``project_document`` 换成 raise 桩后
  回填仍成功"三证；
- **不调用** ``evidence_projection.project_document``：E4.1 登记的"复用 ``project_document``"
  是在不知情下写的；E4.2 落地后实测它有**三条 clobber 路径**（内部 doc-type 键被 pop 后永远读
  不到、旧文本被按 span 重建而**丢空行**、旧 layout 被写成空 ⇒ 存量 0-1 layout 被清空）
  ⇒ 本任务**显式偏离并登记**；E4.1 的该条登记作废，三条路径登记 E5/E8 修；
- **不跑质量门**（``run.stats`` **没有** ``quality`` 键）：五条门对"无坐标/无置信/纯文本页"几乎
  全部 inert，跑出来的 ``ready`` 是"没人量过任何东西"被报成绿，与 E4.3"没查过绝不 ready"冲突。
  替代契约（登记 E5）：``run_kind=='legacy_projection'`` **或** run 缺 ``stats.quality``
  ⇒ ``gate_ran=False`` ⇒ 一律按"没查过"处理（``awaiting_evidence``），**绝不当 ready**。

**开关与位置**：不新增开关（``MODE_KEYS`` 恒 10）；回填复用 ``evidence.v2_mode`` 做 fail-closed
前置（``off`` / Kill Switch ⇒ :class:`EvidenceBackfillDisabled`，**零写入**；``shadow``/``live``
行为完全相同——回填从不写旧列，shadow 的"零副作用"天然满足）。运行位置＝本服务函数（唯一实现）
+ 薄 CLI ``scripts/backfill_evidence.py``。

**幂等与续跑**：幂等键 ``lbp:<doc hex16>:<payload digest24>``（45 ≤ ``varchar(64)``），入键含
文本摘要 + 字段摘要 + 印章 ⇒ 纯重跑命中同一条 ``done`` run（零写入 = ``replayed``）、
文本不变而字段变了落**新 run**（候选按 ``ocr_run_id`` 圈定指纹 ⇒ 新 run 会**重落**该文档的全部候选键，
即"**只追加、绝不覆盖**"，而不是"只 +1 条"）、``failed``/``partial`` 续跑复用同一条 run，
``running`` 且超 ``STALE_CLAIM_MINUTES`` ⇒ 先置 ``failed``+页 ``failed`` 再续跑。批量用 **keyset**
（按 ``id`` 升序，无 OFFSET 漂移），**没有内容就不建空修订**（留"没查过"）。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import (
    Document,
    DocumentPage,
    DocumentRevision,
    EvidenceSpan,
    FactCandidate,
    OcrRun,
)
from ..models.evidence import canonical_json, sha256_spec, sha256_text
from . import evidence_ingest_service as ingest_service
from .evidence_ingest_service import (
    MODE_OFF,
    STALE_CLAIM_MINUTES,
    PageMaterial,
    claim_page_for_ingest,
    claim_run,
    ensure_pages,
    ensure_revision,
    finish_run,
    mark_page,
    persist_candidates,
    persist_spans,
    resolve_evidence_mode,
)
from .evidence_projection import HAS_STAMP_FIELD_KEY, INFERRED_DOC_TYPE_KEY
from .refactor_metrics import capture_task_context

# ============================================================================
# 常量与词表（**单源**；测试对模型词表做一致性断言）
# ============================================================================

#: 回填的内容身份方案名（进 ``content_hash`` 的 scheme 字段）。
LEGACY_PROJECTION_SCHEME = "legacy_projection.v1"

#: 三个词表（``RUN_KINDS`` / ``REVISION_INGEST_SOURCES`` / ``CANDIDATE_ORIGINS``）共用的取值。
LEGACY_PROJECTION = "legacy_projection"

#: 缺失键的语义（Q5b）：**不是**"票面没有"，而是"回填根本不知道要问什么"。
#: E4.4 **一条都不写**；``absent`` / ``not_found`` 的槽位集合由规则/E5 决定。
LEGACY_MISSING_KEY_SEMANTICS = "not_found"

#: 幂等键前缀与列宽（``ocr_runs.idempotency_key`` 是 ``varchar(64)``）。
IDEMPOTENCY_KEY_PREFIX = "lbp"
IDEMPOTENCY_KEY_MAX_LENGTH = 64

#: 页轴两值：``pages`` = 可证分页；``unknown`` = 不可证（``page_count=0`` + 容器页）。
PAGE_AXIS_PAGES = "pages"
PAGE_AXIS_UNKNOWN = "unknown"

#: 容器页的页号只是**容器 id**（不是物理页号）⇒ E5 引用必须看 ``page_count == 0`` 抑制物理页号。
CONTAINER_PAGE_NO = 1

#: 页的坐标单位：回填没有任何坐标 ⇒ 如实声明 ``none``（绝不说 ``pdf_points``）。
LEGACY_PAGE_UNIT = "none"

#: 旧链路自己的"图片原件"判据（``services/ocr_service.py`` 的既有取值），用于页材质：
#: 图片 ⇒ ``embedded_image``；其余 ⇒ ``text_layer``（**绝不伪造** ``raster``：
#: 它的 CHECK 要求 ``image_ref`` 非空，而回填不得新建页图）。
IMAGE_FILE_TYPES: tuple[str, ...] = ("png", "jpg", "jpeg")

#: 生产者 f-string 实测的注解后缀（``field_extraction_service``）：
#: ``{k}__aliases`` / ``{k}__ocr_raw`` / ``{k}__source``。测试**从生产者 AST 实测**，不手抄。
ALIASES_SUFFIX = "__aliases"
OCR_RAW_SUFFIX = "__ocr_raw"
SOURCE_SUFFIX = "__source"
LEGACY_FIELD_SUFFIXES: tuple[str, ...] = (ALIASES_SUFFIX, OCR_RAW_SUFFIX, SOURCE_SUFFIX)

#: 不是字段的内部键（文档类型推断结果由 run.stats 承载，**不当字段**）。
LEGACY_INTERNAL_FIELD_KEYS: tuple[str, ...] = (INFERRED_DOC_TYPE_KEY,)

#: 文件名覆盖的归一化转换器名（``{k}__source == "filename_override"``）。
LEGACY_OVERRIDE_CONVERTER = "legacy_filename_override"

#: **唯一**可以出现旧投影列名的函数白名单（AST 守卫 + E5.3 扩面豁免清单，R7）。
LEGACY_BACKFILL_READER_FUNCTIONS: tuple[str, ...] = ("_legacy_payload_of",)

#: 陈旧 claim 的复位原因（与 ``submittable_pages`` 同一 30 分钟口径）。
STALE_RUN_ERROR = "stale_running_claim"

#: 跳过原因码（报告 ``skipped`` 的键）。
SKIP_NO_CONTENT = "no_content"
SKIP_ALREADY_HAS_REVISION = "already_has_revision"
SKIP_REVISION_CONFLICT = "revision_conflict"
SKIP_RUN_IN_PROGRESS = "run_in_progress"
SKIP_DRY_RUN = "dry_run"

#: 单文档回填结果状态。
STATUS_BACKFILLED = "backfilled"
STATUS_REPLAYED = "replayed"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"


class EvidenceBackfillDisabled(RuntimeError):
    """``evidence.v2_mode=off``（或 Kill Switch）下拒绝回填：**零写入**。"""


def _claim_clock() -> datetime:
    """``started_at`` 的**读写同一时钟**（与 ``evidence_ingest_service`` 同源）。

    ⚠️ 陷阱：``evidence_ingest_service._utcnow`` 虽然名字带 ``utc``，实际写的是**本机墙钟**
    （``datetime.now()``，本仓库该模块内自洽：``claim_run`` 写、``submittable_pages`` 比）。
    本模块若改用真 UTC（UTC+8 下差 8 小时）⇒ ``running`` 的陈旧 claim 要 8.5 小时才判定陈旧，
    断点续跑形同失效。这里**复用写入方的时钟**，并由 ``test_c2_stale_running_run_*`` 钉住。
    """

    return ingest_service._utcnow()  # noqa: SLF001 - 故意复用写入方时钟（同一约定）


# ============================================================================
# 唯一读旧列的函数（白名单；**只读**，返回中性键供全部纯函数消费）
# ============================================================================


def _legacy_payload_of(document: Document) -> dict[str, Any]:
    """读一行旧载荷（四个旧投影列 + 印章 + 文件类型），返回**中性键**字典。

    **只读**：本函数（以及整份模块）绝不向旧列赋值；旧列名只允许出现在本函数里
    （:data:`LEGACY_BACKFILL_READER_FUNCTIONS`，AST 守卫钉住）。
    """

    fields = document.extracted_fields
    layout = document.ocr_layout
    text = document.ocr_text
    confidence = document.ocr_confidence
    return {
        "text": "" if text is None else str(text),
        "layout": dict(layout) if isinstance(layout, Mapping) else {},
        "fields": dict(fields) if isinstance(fields, Mapping) else {},
        "confidence": _as_float(confidence),
        "has_stamp": None if document.has_stamp is None else bool(document.has_stamp),
        "file_type": str(getattr(document, "file_type", "") or ""),
    }


def _as_float(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


# ============================================================================
# 纯函数：内容身份 / 字段投影 / 页轴 / span / 候选（C1；零 DB 行为）
# ============================================================================


def legacy_content_hash(text: Any) -> str:
    """旧载荷文本的内容身份（Q2）：``sha256_spec({"scheme":..., "ocr_text_sha256":...})``。

    **不是**文件字节的哈希：文件即使还在也可能已被替换，用当前字节会把旧文本绑到新内容上；
    旧文本的真实身份就是文本本身。
    """

    return sha256_spec(
        {
            "scheme": LEGACY_PROJECTION_SCHEME,
            "ocr_text_sha256": sha256_text("" if text is None else str(text)),
        }
    )


def is_declared_internal_key(key: Any) -> bool:
    """**声明**的内部键：空键、``__`` 前缀、文档类型推断键（不是任何字段的证据）。"""

    if not isinstance(key, str) or not key:
        return True
    if key in LEGACY_INTERNAL_FIELD_KEYS:
        return True
    return key.startswith("__")


def is_internal_field_key(key: Any) -> bool:
    """内部键（注解/推断结果）**不是字段**：声明内部键 ∪ 三个注解后缀。"""

    return is_declared_internal_key(key) or key.endswith(LEGACY_FIELD_SUFFIXES)


def is_blank_legacy_value(value: Any) -> bool:
    """空值判据（与 ``persist_candidates`` 同式）：``None`` 与纯空白字符串。

    ``False`` / ``0`` / ``[]`` **不是**空值（``False`` 是真事实，必须落库）。
    """

    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    return False


def legacy_raw_text(value: Any) -> str:
    """``raw_text`` 的取值（与 ``persist_candidates`` 的 ``_raw_text_of`` 同式）。"""

    if isinstance(value, str):
        return value
    return canonical_json(value)


def digest_fields(fields: Mapping[str, Any] | None) -> dict[str, Any]:
    """字段摘要的输入：剔除**声明**内部键，但**保留**注解伴随键。

    保留伴随键是有意的：别名的变化不会改变候选指纹（指纹不含 normalization），
    只有让载荷摘要变化 ⇒ 落新 run，别名变化才有地方留痕（否则被静默忽略）。
    """

    return {
        str(key): value
        for key, value in dict(fields or {}).items()
        if not is_declared_internal_key(key)
    }


def fields_digest(fields: Mapping[str, Any] | None) -> str:
    """字段摘要（含注解伴随键 ⇒ 别名/来源变化也会落新 run，不会被静默忽略）。"""

    return sha256_spec(
        {
            "scheme": LEGACY_PROJECTION_SCHEME,
            "fields": digest_fields(fields),
        }
    )


def legacy_field_counts(payload: Mapping[str, Any]) -> dict[str, int]:
    """字段计数（观测用）：候选键 / 空值 / 内部键 / 全部键。"""

    fields = dict(payload.get("fields") or {})
    counts = {"keys": len(fields), "candidate_keys": 0, "empty_values": 0, "internal_keys": 0}
    for key, value in fields.items():
        if is_internal_field_key(key):
            counts["internal_keys"] += 1
        elif is_blank_legacy_value(value):
            counts["empty_values"] += 1
        else:
            counts["candidate_keys"] += 1
    return counts


def legacy_payload_digest(payload: Mapping[str, Any]) -> str:
    """载荷摘要：文本摘要 + 字段摘要 + 印章（幂等键的输入）。"""

    return sha256_spec(
        {
            "scheme": LEGACY_PROJECTION_SCHEME,
            "ocr_text_sha256": sha256_text(str(payload.get("text") or "")),
            "fields_digest": fields_digest(payload.get("fields") or {}),
            "has_stamp": payload.get("has_stamp"),
        }
    )


def backfill_idempotency_key(document_id: uuid.UUID | str, payload: Mapping[str, Any]) -> str:
    """回填幂等键 ``lbp:<doc hex16>:<payload digest24>``（45 字符 ≤ ``varchar(64)``）。"""

    key = (
        f"{IDEMPOTENCY_KEY_PREFIX}:{uuid.UUID(str(document_id)).hex[:16]}:"
        f"{legacy_payload_digest(payload)[:24]}"
    )
    if len(key) > IDEMPOTENCY_KEY_MAX_LENGTH:  # pragma: no cover - 形态固定，防回归
        raise ValueError(f"幂等键超列宽: {len(key)} > {IDEMPOTENCY_KEY_MAX_LENGTH}")
    return key


@dataclass(frozen=True)
class LegacyPage:
    """回填计划里的一页：``lines`` 是**逐字**行（含空行）。"""

    page_no: int
    lines: tuple[str, ...]
    container: bool = False


@dataclass(frozen=True)
class LegacyPagePlan:
    """页轴计划：``page_axis='pages'`` 时可证分页，``unknown`` 时 ``page_count=0`` + 容器页。"""

    page_axis: str
    page_count: int
    pages: tuple[LegacyPage, ...]

    @property
    def page_numbers(self) -> tuple[int, ...]:
        return tuple(page.page_no for page in self.pages)

    @property
    def is_provable(self) -> bool:
        return self.page_axis == PAGE_AXIS_PAGES


def _layout_page_blocks(layout: Any) -> list[tuple[int, tuple[str, ...]]] | None:
    """layout → ``[(page_no, 行文本)]``；形状不合法一律 ``None``（**不猜**）。"""

    if not isinstance(layout, Mapping):
        return None
    pages = layout.get("pages")
    if not isinstance(pages, (list, tuple)) or not pages:
        return None
    parsed: list[tuple[int, tuple[str, ...]]] = []
    for entry in pages:
        if not isinstance(entry, Mapping):
            return None
        page_no = entry.get("page")
        if isinstance(page_no, bool) or not isinstance(page_no, int) or page_no < 1:
            return None
        lines = entry.get("lines")
        if not isinstance(lines, (list, tuple)):
            return None
        bodies: list[str] = []
        for line in lines:
            if not isinstance(line, Mapping):
                return None
            body = line.get("text")
            if not isinstance(body, str):
                return None
            bodies.append(body)
        parsed.append((int(page_no), tuple(bodies)))
    numbers = [page_no for page_no, _ in parsed]
    if len(set(numbers)) != len(numbers):
        return None
    # 页号必须**从 1 起连续无洞**：有洞就说明我们缺页的证据，宁可整篇判"未知"
    if sorted(numbers) != list(range(1, len(numbers) + 1)):
        return None
    return sorted(parsed, key=lambda item: item[0])


def split_legacy_lines(text: Any) -> list[str]:
    """按 ``\\n`` **逐字节**切分：不 strip、不丢 ``\\r``、保留首尾空行。"""

    return ("" if text is None else str(text)).split("\n")


def plan_legacy_pages(layout: Any, text: Any) -> LegacyPagePlan:
    """页轴**只在可证时**给出（Q3）：layout 各页行块拼接逐字节等于文本才分页。

    不可证 ⇒ ``page_count=0`` + 1 个容器页（``page_no=1`` 只是容器 id），**绝不猜页边界**。
    """

    body = "" if text is None else str(text)
    blocks = _layout_page_blocks(layout)
    if blocks is not None:
        joined = "\n".join("\n".join(lines) for _, lines in blocks)
        if joined == body:
            return LegacyPagePlan(
                page_axis=PAGE_AXIS_PAGES,
                page_count=len(blocks),
                pages=tuple(
                    LegacyPage(page_no=page_no, lines=lines, container=False)
                    for page_no, lines in blocks
                ),
            )
    return LegacyPagePlan(
        page_axis=PAGE_AXIS_UNKNOWN,
        page_count=0,
        pages=(
            LegacyPage(
                page_no=CONTAINER_PAGE_NO,
                lines=tuple(split_legacy_lines(body)),
                container=True,
            ),
        ),
    )


@dataclass(frozen=True)
class LegacySpanSpec:
    """一条待落的行 span（``ordinal`` 是**页内 0-based 下标**，空行参与编号）。"""

    page_no: int
    ordinal: int
    text: str


def legacy_line_spans(plan: LegacyPagePlan) -> tuple[LegacySpanSpec, ...]:
    """逐行 span（空行**不落**但参与编号 ⇒ 重跑同序号、指纹稳定）。"""

    specs: list[LegacySpanSpec] = []
    for page in plan.pages:
        for ordinal, body in enumerate(page.lines):
            if not body:
                continue
            specs.append(LegacySpanSpec(page_no=page.page_no, ordinal=ordinal, text=body))
    return tuple(specs)


@dataclass(frozen=True)
class LegacyCandidateSpec:
    """一条待落的候选（``raw_value`` 进 ``persist_candidates`` 算 ``raw_text``）。"""

    field_key: str
    raw_value: Any
    normalized_value: Any
    raw_text: str
    fact_type: str | None
    normalization: dict[str, Any]
    status: str = "present"
    page_no: int | None = None
    sheet_name: str | None = None


def legacy_candidates(payload: Mapping[str, Any]) -> tuple[LegacyCandidateSpec, ...]:
    """旧字段 → 候选（文档级、``present``、类型与置信度不猜、注解键不当字段）。"""

    fields = dict(payload.get("fields") or {})
    specs: list[LegacyCandidateSpec] = []
    for key in sorted(key for key in fields if not is_internal_field_key(key)):
        value = fields[key]
        if is_blank_legacy_value(value):
            continue  # 空值不造候选（只计数）
        normalization: dict[str, Any] = {
            "converter": LEGACY_PROJECTION,
            "replayable": True,
        }
        raw_key = f"{key}{OCR_RAW_SUFFIX}"
        raw_value = fields.get(raw_key)
        use_raw = raw_key in fields and not is_blank_legacy_value(raw_value)
        if use_raw:
            # 旧链路的文件名覆盖：``raw_text`` 用被覆盖掉的 OCR 原值，值仍是列里那个
            normalization["converter"] = LEGACY_OVERRIDE_CONVERTER
            normalization["replayable"] = False
        alias_key = f"{key}{ALIASES_SUFFIX}"
        if alias_key in fields and fields[alias_key] is not None:
            aliases = fields[alias_key]
            normalization["aliases"] = (
                list(aliases) if isinstance(aliases, (list, tuple)) else aliases
            )
        source_key = f"{key}{SOURCE_SUFFIX}"
        if source_key in fields and fields[source_key] is not None:
            normalization["source"] = str(fields[source_key])
        raw_body = raw_value if use_raw else value
        specs.append(
            LegacyCandidateSpec(
                field_key=key,
                raw_value=raw_body,
                normalized_value=value,
                raw_text=legacy_raw_text(raw_body),
                fact_type=None,
                normalization=normalization,
            )
        )
    has_stamp = payload.get("has_stamp")
    if has_stamp is not None:
        # 印章是**文档级布尔列**：类型是已知事实（不是猜的），False 也必须落库
        specs.append(
            LegacyCandidateSpec(
                field_key=HAS_STAMP_FIELD_KEY,
                raw_value=bool(has_stamp),
                normalized_value=bool(has_stamp),
                raw_text=legacy_raw_text(bool(has_stamp)),
                fact_type="boolean",
                normalization={"converter": LEGACY_PROJECTION, "replayable": True},
            )
        )
    specs.sort(key=lambda spec: spec.field_key)
    return tuple(specs)


def legacy_has_content(
    span_specs: tuple[LegacySpanSpec, ...], candidate_specs: tuple[LegacyCandidateSpec, ...]
) -> bool:
    """有内容才建修订（没有内容 ⇒ 跳过并留"没查过"，**绝不**建空修订）。"""

    return bool(span_specs) or bool(candidate_specs)


def legacy_render_kind(file_type: Any) -> str:
    """页材质：图片原件 ⇒ ``embedded_image``；其余 ⇒ ``text_layer``（**不伪造** ``raster``）。"""

    return (
        "embedded_image"
        if str(file_type or "").lower().lstrip(".") in IMAGE_FILE_TYPES
        else "text_layer"
    )


# ============================================================================
# 报告与单文档结果（纯数据）
# ============================================================================


@dataclass(frozen=True)
class BackfillOutcome:
    """单文档回填结果（``status`` ∈ backfilled / replayed / skipped / failed）。"""

    document_id: uuid.UUID
    status: str
    reason: str | None = None
    resumed: bool = False
    pages: int = 0
    spans: int = 0
    candidates: int = 0
    content_hash: str | None = None
    idempotency_key: str | None = None
    page_axis: str | None = None
    page_count: int = 0
    revision_id: uuid.UUID | None = None
    run_id: uuid.UUID | None = None
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        payload = {
            "document_id": str(self.document_id),
            "status": self.status,
            "reason": self.reason,
            "resumed": self.resumed,
            "pages": self.pages,
            "spans": self.spans,
            "candidates": self.candidates,
            "content_hash": self.content_hash,
            "idempotency_key": self.idempotency_key,
            "page_axis": self.page_axis,
            "page_count": self.page_count,
            "revision_id": None if self.revision_id is None else str(self.revision_id),
            "run_id": None if self.run_id is None else str(self.run_id),
            "error": self.error,
        }
        return payload


@dataclass
class BackfillReport:
    """批量回填报告。

    ``pages`` / ``spans`` / ``candidates`` 是**本次实际落库**的行数（重放与跳过为 0）；
    ``dry_run`` 时它们表示**将要写入**的计划行数（``backfilled``/``replayed`` 仍为 0，
    且 ``skipped["dry_run"]`` 给出被计划的文档数）⇒ 调用方**不得**据 ``spans > 0`` 判断已回填，
    必须看 ``applied`` / ``backfilled``。单条 run 的**证据总量**在 ``ocr_runs.stats`` 里
    （注意 ``stats["spans"]`` 按 ``revision_id`` 统计、**含同修订其它 run 的 span**，
    ``stats["candidates"]`` 按 ``ocr_run_id`` 统计）。``next_cursor`` 只在因 ``limit``
    提前停止时给出（keyset 起点，交给下一次调用的 ``after_id``）；耗尽时为 ``None``。
    """

    documents_seen: int = 0
    backfilled: int = 0
    replayed: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    failed: int = 0
    pages: int = 0
    spans: int = 0
    candidates: int = 0
    failures: list[dict[str, Any]] = field(default_factory=list)
    next_cursor: uuid.UUID | None = None
    applied: bool = False

    @property
    def skipped_total(self) -> int:
        return sum(int(count) for count in self.skipped.values())

    def note_skip(self, reason: str, count: int = 1) -> None:
        self.skipped[reason] = int(self.skipped.get(reason, 0)) + int(count)

    def note_failure(self, document_id: uuid.UUID, reason: str, error: str | None = None) -> None:
        self.failed += 1
        self.failures.append(
            {"document_id": str(document_id), "reason": reason, "error": error}
        )

    def merge_outcome(self, outcome: BackfillOutcome) -> None:
        if outcome.status == STATUS_BACKFILLED:
            self.backfilled += 1
        elif outcome.status == STATUS_REPLAYED:
            self.replayed += 1
        elif outcome.status == STATUS_SKIPPED:
            self.note_skip(outcome.reason or "unknown")
        else:
            self.note_failure(outcome.document_id, outcome.reason or "failed", outcome.error)
        self.pages += int(outcome.pages or 0)
        self.spans += int(outcome.spans or 0)
        self.candidates += int(outcome.candidates or 0)

    def as_dict(self) -> dict[str, Any]:
        return {
            "documents_seen": self.documents_seen,
            "backfilled": self.backfilled,
            "replayed": self.replayed,
            "skipped": dict(self.skipped),
            "skipped_total": self.skipped_total,
            "failed": self.failed,
            "pages": self.pages,
            "spans": self.spans,
            "candidates": self.candidates,
            "failures": list(self.failures),
            "next_cursor": None if self.next_cursor is None else str(self.next_cursor),
            "applied": self.applied,
        }


# ============================================================================
# 单文档回填（C2）
# ============================================================================


def _run_by_idempotency_key(db: Session, document: Document, key: str) -> OcrRun | None:
    return db.execute(
        select(OcrRun).where(
            OcrRun.tenant_id == document.tenant_id,
            OcrRun.document_id == document.id,
            OcrRun.idempotency_key == key,
        )
    ).scalars().first()


def _revision_by_content_hash(
    db: Session, document: Document, content_hash: str
) -> DocumentRevision | None:
    return db.execute(
        select(DocumentRevision).where(
            DocumentRevision.tenant_id == document.tenant_id,
            DocumentRevision.document_id == document.id,
            DocumentRevision.content_hash == content_hash,
        )
    ).scalars().first()


def _document_has_revision(db: Session, document: Document) -> bool:
    return (
        db.execute(
            select(DocumentRevision.id)
            .where(
                DocumentRevision.tenant_id == document.tenant_id,
                DocumentRevision.document_id == document.id,
            )
            .limit(1)
        ).scalars().first()
        is not None
    )


def _pages_of_revision(db: Session, revision: DocumentRevision) -> list[DocumentPage]:
    return list(
        db.execute(
            select(DocumentPage).where(
                DocumentPage.tenant_id == revision.tenant_id,
                DocumentPage.revision_id == revision.id,
            )
        ).scalars()
    )


def _is_stale_run(run: OcrRun, *, now: datetime | None = None) -> bool:
    started = getattr(run, "started_at", None)
    if started is None:
        return True  # 没有起点的 running claim 永远无法自愈 ⇒ 视为陈旧
    return ((now or _claim_clock()) - started) > timedelta(minutes=STALE_CLAIM_MINUTES)


def _reset_stale_run(db: Session, run: OcrRun) -> None:
    """陈旧 claim 复位：run 置 ``failed``、未完成页置 ``failed``（随后同一调用续跑）。"""

    finish_run(db, run, status="failed", error=STALE_RUN_ERROR)
    revision = db.get(DocumentRevision, run.revision_id)
    if revision is None:
        return
    for page in _pages_of_revision(db, revision):
        if str(page.ingest_status) != "done":
            mark_page(db, page, "failed", error=STALE_RUN_ERROR)


def _page_materials(plan: LegacyPagePlan, file_type: str, page_numbers: set[int]) -> list[PageMaterial]:
    """只为**有 span** 的页建材质（没有行内容就不建空页）。"""

    materials: list[PageMaterial] = []
    for page in plan.pages:
        if page.page_no not in page_numbers:
            continue
        quality = {"container": True} if page.container else {}
        materials.append(
            PageMaterial(
                page_no=page.page_no,
                render_kind=legacy_render_kind(file_type),
                coord_space="absolute",
                unit=LEGACY_PAGE_UNIT,
                page_kind="page",
                lines=[
                    {"text": body, "bbox": None, "bbox_source": None, "confidence": None}
                    for body in page.lines
                ],
                text="\n".join(page.lines),
                quality=quality,
            )
        )
    return materials


def _backfill_stats(
    db: Session,
    *,
    payload: Mapping[str, Any],
    plan: LegacyPagePlan,
    revision: DocumentRevision,
    run: OcrRun,
    content_hash: str,
    page_numbers: tuple[int, ...],
) -> dict[str, Any]:
    """run.stats：**没有** ``quality`` 键（Q8 不跑门）；置信度只记文档级、不下放。"""

    span_total = int(
        db.execute(
            select(func.count())
            .select_from(EvidenceSpan)
            .where(
                EvidenceSpan.tenant_id == revision.tenant_id,
                EvidenceSpan.revision_id == revision.id,
            )
        ).scalar()
        or 0
    )
    candidate_total = int(
        db.execute(
            select(func.count())
            .select_from(FactCandidate)
            .where(
                FactCandidate.tenant_id == run.tenant_id,
                FactCandidate.ocr_run_id == run.id,
            )
        ).scalar()
        or 0
    )
    stats: dict[str, Any] = {
        "scheme": LEGACY_PROJECTION_SCHEME,
        "pages": len(page_numbers),
        "spans": span_total,
        "candidates": candidate_total,
        "page_axis": plan.page_axis,
        "page_count": plan.page_count,
        "content_hash": content_hash,
        "payload_digest": legacy_payload_digest(payload),
        "field_counts": legacy_field_counts(payload),
        "confidence_scope": "document",
        "missing_key_semantics": LEGACY_MISSING_KEY_SEMANTICS,
    }
    confidence = payload.get("confidence")
    if confidence is not None:
        stats["document_confidence"] = confidence
    inferred = dict(payload.get("fields") or {}).get(INFERRED_DOC_TYPE_KEY)
    if isinstance(inferred, str) and inferred:
        stats["inferred_doc_type"] = inferred
    return stats


def _write_legacy_evidence(
    db: Session,
    document: Document,
    *,
    payload: Mapping[str, Any],
    plan: LegacyPagePlan,
    span_specs: tuple[LegacySpanSpec, ...],
    candidate_specs: tuple[LegacyCandidateSpec, ...],
    content_hash: str,
    idempotency_key: str,
    revision: DocumentRevision | None,
    run: OcrRun | None,
    flags_snapshot: Mapping[str, Any],
    created_by: str | None,
) -> BackfillOutcome:
    if revision is None:
        revision = ensure_revision(
            db,
            document,
            ingest_source=LEGACY_PROJECTION,
            page_count=plan.page_count,
            content_hash=content_hash,
            created_by=created_by,
        )
    page_numbers = tuple(sorted({spec.page_no for spec in span_specs}))
    materials = _page_materials(plan, payload.get("file_type") or "", set(page_numbers))
    pages = ensure_pages(db, revision, materials) if materials else {}
    resumed = run is not None
    if run is None:
        run = claim_run(
            db,
            document=document,
            revision=revision,
            run_kind=LEGACY_PROJECTION,
            page_scope=list(page_numbers),
            flags_snapshot=flags_snapshot,
            config={"scheme": LEGACY_PROJECTION_SCHEME},
            stats={},
            idempotency_key=idempotency_key,
        )
    else:
        # 续跑：复用同一条 run（幂等键部分唯一 ⇒ 不能再建一条），状态回到 running
        run.status = "running"
        run.error = None
        run.finished_at = None
        db.flush()
    for page_no in page_numbers:
        page = pages.get(page_no)
        if page is None:  # pragma: no cover - ensure_pages 必定建出这些页
            continue
        claim_page_for_ingest(db, page)
        mark_page(db, page, "running")
    created_spans = persist_spans(
        db, revision=revision, pages_by_no=pages, run=run, materials=materials
    )
    fields_by_page: dict[int | None, dict[str, Any]] = {
        None: {spec.field_key: spec.raw_value for spec in candidate_specs}
    }
    normalized_by_page: dict[int | None, dict[str, Any]] = {
        None: {spec.field_key: spec.normalized_value for spec in candidate_specs}
    }
    normalization_by_key = {spec.field_key: spec.normalization for spec in candidate_specs}
    fact_type_by_key = {
        spec.field_key: spec.fact_type
        for spec in candidate_specs
        if spec.fact_type is not None
    }
    created_candidates = persist_candidates(
        db,
        document=document,
        revision=revision,
        run=run,
        fields_by_page=fields_by_page,
        normalized_by_page=normalized_by_page,
        normalization_by_key=normalization_by_key,
        fact_type_by_key=fact_type_by_key,
        origin=LEGACY_PROJECTION,
    )
    for page_no in page_numbers:
        page = pages.get(page_no)
        if page is not None:
            mark_page(db, page, "done")
    span_count = sum(len(bucket) for bucket in created_spans.values())
    finish_run(
        db,
        run,
        status="done",
        stats=_backfill_stats(
            db,
            payload=payload,
            plan=plan,
            revision=revision,
            run=run,
            content_hash=content_hash,
            page_numbers=page_numbers,
        ),
    )
    return BackfillOutcome(
        document_id=document.id,
        status=STATUS_BACKFILLED,
        resumed=resumed,
        pages=len(page_numbers),
        spans=span_count,
        candidates=len(created_candidates),
        content_hash=content_hash,
        idempotency_key=idempotency_key,
        page_axis=plan.page_axis,
        page_count=plan.page_count,
        revision_id=revision.id,
        run_id=run.id,
    )


def backfill_document(
    db: Session,
    document: Document,
    *,
    flags_snapshot: Mapping[str, Any] | None = None,
    dry_run: bool = False,
    created_by: str | None = None,
) -> BackfillOutcome:
    """回填一个文档的存量证据（**不提交事务**；由调用方决定事务边界）。

    - ``flags_snapshot=None`` ⇒ 本次调用开始时**捕获一次**启动快照（任务启动口径）；
      批量路径由 :func:`backfill_contract` 捕获一次后逐文档透传（运行期不再读设置）。
    - ``off`` 档 / Kill Switch ⇒ :class:`EvidenceBackfillDisabled`（**先于任何写入**）。
    - ``dry_run=True`` ⇒ 只报告计划（页/span/候选数），**零写入**。
    """

    snapshot: Mapping[str, Any] = (
        flags_snapshot
        if flags_snapshot is not None
        else capture_task_context(db, document.tenant_id, "ocr")[0]
    )
    if resolve_evidence_mode(snapshot) == MODE_OFF:
        raise EvidenceBackfillDisabled(
            "证据回填被拒绝：evidence.v2_mode 为 off（或 Kill Switch 打开）。"
            "回填从不写旧列，把该租户切到 shadow 即可安全回填（shadow 与 live 行为相同）。"
        )
    payload = _legacy_payload_of(document)
    plan = plan_legacy_pages(payload["layout"], payload["text"])
    span_specs = legacy_line_spans(plan)
    candidate_specs = legacy_candidates(payload)
    if not legacy_has_content(span_specs, candidate_specs):
        return BackfillOutcome(
            document_id=document.id,
            status=STATUS_SKIPPED,
            reason=SKIP_NO_CONTENT,
            page_axis=plan.page_axis,
            page_count=plan.page_count,
        )
    content_hash = legacy_content_hash(payload["text"])
    idempotency_key = backfill_idempotency_key(document.id, payload)
    run = _run_by_idempotency_key(db, document, idempotency_key)
    if run is not None and str(run.status) == "done":
        # 纯重放：同一条 run、零写入
        return BackfillOutcome(
            document_id=document.id,
            status=STATUS_REPLAYED,
            resumed=True,
            content_hash=content_hash,
            idempotency_key=idempotency_key,
            page_axis=plan.page_axis,
            page_count=plan.page_count,
            revision_id=run.revision_id,
            run_id=run.id,
        )
    revision = _revision_by_content_hash(db, document, content_hash)
    if revision is not None and str(revision.ingest_source) != LEGACY_PROJECTION:
        return BackfillOutcome(
            document_id=document.id,
            status=STATUS_SKIPPED,
            reason=SKIP_REVISION_CONFLICT,
            content_hash=content_hash,
            idempotency_key=idempotency_key,
            page_axis=plan.page_axis,
            page_count=plan.page_count,
            revision_id=revision.id,
        )
    if revision is None and _document_has_revision(db, document):
        # R5：本轮只做**存量**（没有修订的文档）；已有修订但旧列又变 ⇒ 登记 E5/E6
        return BackfillOutcome(
            document_id=document.id,
            status=STATUS_SKIPPED,
            reason=SKIP_ALREADY_HAS_REVISION,
            content_hash=content_hash,
            idempotency_key=idempotency_key,
            page_axis=plan.page_axis,
            page_count=plan.page_count,
        )
    stale = False
    if run is not None and str(run.status) == "running":
        if not _is_stale_run(run):
            return BackfillOutcome(
                document_id=document.id,
                status=STATUS_SKIPPED,
                reason=SKIP_RUN_IN_PROGRESS,
                content_hash=content_hash,
                idempotency_key=idempotency_key,
                page_axis=plan.page_axis,
                page_count=plan.page_count,
                revision_id=run.revision_id,
                run_id=run.id,
            )
        stale = True
    if dry_run:
        return BackfillOutcome(
            document_id=document.id,
            status=STATUS_SKIPPED,
            reason=SKIP_DRY_RUN,
            pages=len({spec.page_no for spec in span_specs}),
            spans=len(span_specs),
            candidates=len(candidate_specs),
            content_hash=content_hash,
            idempotency_key=idempotency_key,
            page_axis=plan.page_axis,
            page_count=plan.page_count,
            revision_id=None if revision is None else revision.id,
            run_id=None if run is None else run.id,
        )
    if stale and run is not None:
        _reset_stale_run(db, run)
    return _write_legacy_evidence(
        db,
        document,
        payload=payload,
        plan=plan,
        span_specs=span_specs,
        candidate_specs=candidate_specs,
        content_hash=content_hash,
        idempotency_key=idempotency_key,
        revision=revision,
        run=run,
        flags_snapshot=snapshot,
        created_by=created_by,
    )


# ============================================================================
# 批量与续跑（C3）
# ============================================================================


def _as_uuid(value: uuid.UUID | str | None) -> uuid.UUID | None:
    if value is None:
        return None
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def iter_backfill_targets(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    contract_id: uuid.UUID | None = None,
    after_id: uuid.UUID | str | None = None,
    batch_size: int = 50,
    include_with_revision: bool = False,
) -> Iterator[Document]:
    """keyset（按 ``id`` 升序）逐行产出回填目标；**不做内容过滤**。

    内容判据（"有没有旧内容"）在单文档层用**唯一读旧列的函数**判定 ⇒ 本函数不必碰旧列名
    （AST 守卫因此可以钉得最紧：旧列名只出现在 ``_legacy_payload_of`` 里）。
    ``include_with_revision=False``（R5：本轮只做存量）时跳过**已有修订**的文档。
    """

    step = max(1, int(batch_size or 1))
    cursor = _as_uuid(after_id)
    while True:
        stmt = select(Document).where(Document.tenant_id == tenant_id)
        if contract_id is not None:
            stmt = stmt.where(Document.contract_id == contract_id)
        if cursor is not None:
            stmt = stmt.where(Document.id > cursor)
        if not include_with_revision:
            has_revision = (
                select(DocumentRevision.id)
                .where(
                    DocumentRevision.tenant_id == Document.tenant_id,
                    DocumentRevision.document_id == Document.id,
                )
                .exists()
            )
            stmt = stmt.where(~has_revision)
        rows = list(db.execute(stmt.order_by(Document.id).limit(step)).scalars())
        if not rows:
            return
        for row in rows:
            yield row
        if len(rows) < step:
            return
        cursor = rows[-1].id


def backfill_contract(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    contract_id: uuid.UUID,
    batch_size: int = 50,
    limit: int | None = None,
    dry_run: bool = False,
    created_by: str | None = None,
    after_id: uuid.UUID | str | None = None,
) -> BackfillReport:
    """按合同批量回填（keyset + 文档级事务 + 逐文档失败隔离）。

    开关快照在**批次开始时捕获一次**并透传给每个文档（运行期不读设置）；``off`` 档在
    迭代前就拒绝（空批次也不静默通过）。``after_id`` 是本轮**加性参数**（报告里的
    ``next_cursor`` 可原样回填），用于跨调用续扫；文档级续跑由 run 状态自愈，与它无关。
    """

    snapshot, _pipeline_version = capture_task_context(db, tenant_id, "ocr")
    if resolve_evidence_mode(snapshot) == MODE_OFF:
        raise EvidenceBackfillDisabled(
            "证据回填被拒绝：evidence.v2_mode 为 off（或 Kill Switch 打开）。"
            "回填从不写旧列，把该租户切到 shadow 即可安全回填（shadow 与 live 行为相同）。"
        )
    report = BackfillReport(applied=not dry_run)
    stop_at = None if limit is None else max(0, int(limit))
    last_id: uuid.UUID | None = None
    for document in iter_backfill_targets(
        db,
        tenant_id=tenant_id,
        contract_id=contract_id,
        after_id=after_id,
        batch_size=batch_size,
        include_with_revision=False,
    ):
        if stop_at is not None and report.documents_seen >= stop_at:
            break
        report.documents_seen += 1
        last_id = document.id
        try:
            outcome = backfill_document(
                db,
                document,
                flags_snapshot=snapshot,
                dry_run=dry_run,
                created_by=created_by,
            )
            db.commit()
        except EvidenceBackfillDisabled:
            db.rollback()
            raise
        except Exception as exc:  # 逐文档失败隔离：一条坏行不拖垮整批
            db.rollback()
            report.note_failure(document.id, "exception", f"{type(exc).__name__}: {exc}")
            continue
        report.merge_outcome(outcome)
    if stop_at is not None and report.documents_seen >= stop_at and last_id is not None:
        report.next_cursor = last_id
    return report


__all__ = [
    "ALIASES_SUFFIX",
    "BackfillOutcome",
    "BackfillReport",
    "CONTAINER_PAGE_NO",
    "EvidenceBackfillDisabled",
    "IDEMPOTENCY_KEY_MAX_LENGTH",
    "IMAGE_FILE_TYPES",
    "LEGACY_BACKFILL_READER_FUNCTIONS",
    "LEGACY_FIELD_SUFFIXES",
    "LEGACY_INTERNAL_FIELD_KEYS",
    "LEGACY_MISSING_KEY_SEMANTICS",
    "LEGACY_OVERRIDE_CONVERTER",
    "LEGACY_PAGE_UNIT",
    "LEGACY_PROJECTION",
    "LEGACY_PROJECTION_SCHEME",
    "LegacyCandidateSpec",
    "LegacyPage",
    "LegacyPagePlan",
    "LegacySpanSpec",
    "OCR_RAW_SUFFIX",
    "PAGE_AXIS_PAGES",
    "PAGE_AXIS_UNKNOWN",
    "SKIP_ALREADY_HAS_REVISION",
    "SKIP_DRY_RUN",
    "SKIP_NO_CONTENT",
    "SKIP_REVISION_CONFLICT",
    "SKIP_RUN_IN_PROGRESS",
    "SOURCE_SUFFIX",
    "STALE_RUN_ERROR",
    "backfill_contract",
    "backfill_document",
    "backfill_idempotency_key",
    "fields_digest",
    "digest_fields",
    "is_blank_legacy_value",
    "is_declared_internal_key",
    "is_internal_field_key",
    "iter_backfill_targets",
    "legacy_candidates",
    "legacy_content_hash",
    "legacy_field_counts",
    "legacy_has_content",
    "legacy_line_spans",
    "legacy_payload_digest",
    "legacy_raw_text",
    "legacy_render_kind",
    "plan_legacy_pages",
    "split_legacy_lines",
]
