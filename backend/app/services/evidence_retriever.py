# -*- coding: utf-8 -*-
"""Task E5.2：**基础证据检索与定向多模态重读**（先检索已有证据，只有缺失/低置信/冲突才重读原图）。

七层与停止条件（Q2 的机械形态）::

    ① exact    精确/别名/规范字段 —— 读已有 ``fact_candidates``（零 LLM / 零写）
    ② keyword  原文关键词与表格结构 —— 读已有 span / 表格行（零 LLM）
    ③ semantic 语义召回 —— LLM **只允许选行**（值逐字来自被选中的 span 文本）
    ④ anchor   锚点邻域 —— ①–③ 命中行的同页 ±2 行
    ⑤ region   高分辨率区域 VLM —— 定向裁剪 + 逐字转写（新 span，ordinal 偏移）
    ⑥ page     逐页全量语义读取（窗口化，不截断；窗口没跑完 ⇒ escalated）
    ⑦ escalated 最后才升级（六值原因码闭集）

**停止条件不是"某层命中"，而是"某层产出可接受证据"**：
``accepted ⇔ status=='present' ∧ 值非空 ∧ 无低置信标记 ∧ 门对该槽无 blocking_codes()
∧ 非 legacy 投影 ∧ 最新 run 有 stats.quality``。命中但不可接受（低置信/冲突/没跑过门）
⇒ **继续升级**——这就是"缺失/低置信/冲突才重读"的机械形态。

硬约束（逐条对应任务书）：

1. 重读产生**新** ``OcrRun``/``FactCandidate``，绝不覆盖旧证据：新 run ⇒ 候选唯一键
   ``(tenant, run, fingerprint)`` 必为新行；span 用 ``ordinal_offset`` 偏移（修订级指纹
   ``(revision,page,kind,ordinal,text_sha256)`` 会把同 ordinal 同文本的新 run 吞掉）；
   本模块**绝不**调用 ``project_document``、绝不写旧列（``extracted_fields``/``ocr_text``/
   ``ocr_layout``）。
2. 每次升级记录**触发原因与成本**：``ESCALATION_REASONS`` 六值闭集 + ``COST_KEYS``
   （``est_tokens = ceil(chars / CHARS_PER_TOKEN)``，**不货币化**：绝不引入单价/供应商价格表）。
3. 长文**分页/窗口化**，不截断到前 4000 字；窗口没跑完 ⇒ ``escalated``。
4. ``USD 1,234.50`` ⇒ ``{"amount": 1234.5, "currency": "USD"}`` 且 ``raw_text`` **逐字**保留；
   金额/币种的**唯一来源**是 ``evidence_quality_gate.extract_key_tokens`` 的
   ``money:<CUR>:<decimal>``（与 E4.3 门③**同源等价**，不写第二套金额/日期正则）。
5. ``not_found``（没查过 / 查不全）与 ``absent``（穷尽后票面没有）**机械区分**；
   缺 JSON key / legacy 投影 / ``page_count==0`` / 窗口没跑完 ⇒ 一律 ``not_found`` 或
   ``escalated``，**绝不 absent**。``absent`` 只写 ``CanonicalFact``（写者只有 E5.4/人工）
   ⇒ 本模块**一个 ``CanonicalFact`` 都不出现**（连读都不读；AST + 运行期双证）。
"""

from __future__ import annotations

import hashlib
import logging
import time
import uuid
from decimal import Decimal, InvalidOperation
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final

from sqlalchemy import func, select

from ..models import (
    DocumentPage,
    DocumentRevision,
    EvidenceSpan,
    ExtractionNeed,
    ExtractionPlan,
    FactCandidate,
    OcrRun,
    TableCell,
    TableRegion,
)
from ..models.evidence import CANDIDATE_ORIGINS, FACT_TYPES, candidate_fingerprint
from ..prompt_templates import get_prompt_default
from . import evidence_ingest_service as ingest
from . import evidence_planner as planner
from . import evidence_quality_gate as gate
from . import targeted_vision_reader as vision
from .ocr_service import (
    PDF_RENDER_DPI,
    PROMPT_WINDOW_LIMIT,
    PROMPT_WINDOW_OVERLAP,
    iter_prompt_windows,
)

logger = logging.getLogger(__name__)

# ============================================================================
# 版本 / 模式（**零新 mode 键**：复用 E5.1 的 review.evidence_plan_v2_mode）
# ============================================================================

RETRIEVER_VERSION: Final[str] = "evidence_retriever/1"

#: 模式来源与 E5.1 **同一个键**（``MODE_KEYS`` 恒 10；Q9）。
RETRIEVER_MODE_KEY: Final[str] = planner.PLANNER_MODE_KEY

MODE_OFF: Final[str] = planner.MODE_OFF
MODE_SHADOW: Final[str] = planner.MODE_SHADOW
MODE_LIVE: Final[str] = planner.MODE_LIVE

#: 本模块唯一使用的 run 类型（词表冻结 5 值，已在词表里）。
RUN_KIND_TARGETED: Final[str] = "targeted_reread"

#: 层名闭集（顺序即升级顺序；``escalated`` 是第 ⑦ 层）。
LAYER_EXACT: Final[str] = "exact"
LAYER_KEYWORD: Final[str] = "keyword"
LAYER_SEMANTIC: Final[str] = "semantic"
LAYER_ANCHOR: Final[str] = "anchor"
LAYER_REGION: Final[str] = "region"
LAYER_PAGE: Final[str] = "page"
LAYER_ESCALATED: Final[str] = "escalated"
LAYERS: Final[tuple[str, ...]] = (
    LAYER_EXACT,
    LAYER_KEYWORD,
    LAYER_SEMANTIC,
    LAYER_ANCHOR,
    LAYER_REGION,
    LAYER_PAGE,
    LAYER_ESCALATED,
)

#: 结局状态（``absent`` 是**裁决**：本模块只算不写）。
STATUS_PRESENT: Final[str] = "present"
STATUS_NOT_FOUND: Final[str] = "not_found"
STATUS_ABSENT: Final[str] = "absent"
STATUS_ESCALATED: Final[str] = "escalated"

#: 升级原因码（**六值闭集**；每次升级至少一条，绝不静默）。
ESCALATION_REASONS: Final[tuple[str, ...]] = (
    "budget_exhausted",
    "provider_failure",
    "window_incomplete",
    "geometry_unavailable",
    "conflict_unresolved",
    "illegible_unrecoverable",
)

#: 页坐标单位词表（与 ``PageMaterial.unit`` / ``ocr_service.UNIT_*`` 同值；
#: 相等性由测试与 ``PageMaterial()`` 默认值钉死——证据层不 import 旧 OCR 写路径）。
UNIT_PDF_POINTS: Final[str] = "pdf_points"
UNIT_IMAGE_PIXELS: Final[str] = "image_pixels"
UNIT_NONE: Final[str] = "none"

#: 未知单位时的兜底 dpi（与 ``ocr_service.PDF_RENDER_DPI`` 同值：页图是按它渲染的）。
DEFAULT_PAGE_DPI: Final[int] = PDF_RENDER_DPI

# ============================================================================
# 成本记账（**领域中立、不货币化**；Q2b）
# ============================================================================

#: ``est_tokens`` 的结构常量（不是"单价"，是字符↔token 的形态换算）。
CHARS_PER_TOKEN: Final[int] = 4

#: 成本的**闭键**（``ocr_runs.stats["retrieval"]["cost"]`` 与 rollup 同形）。
COST_KEYS: Final[tuple[str, ...]] = (
    "layers",
    "llm_calls",
    "vlm_calls",
    "images",
    "image_pixels",
    "pages_read",
    "rows_scanned",
    "prompt_chars",
    "response_chars",
    "windows_total",
    "windows_done",
    "est_tokens_prompt",
    "est_tokens_response",
    "est_tokens_total",
    "usage_source",
    "duration_ms",
    "escalations",
)

#: ``usage_source``：token 用量是"量出来的"（文本）或"图片没有 token 口径"。
USAGE_MEASURED: Final[str] = "measured"
USAGE_UNAVAILABLE_FOR_IMAGES: Final[str] = "unavailable_for_images"

#: 预算 KNOB（``get_setting`` + 默认 + 区间夹取；**不注册进设置 UI**，Q10）。
MAX_PAGES_PER_NEED_KNOB: Final[str] = "evidence.retrieve_max_pages_per_need"
MAX_LLM_CALLS_PER_NEED_KNOB: Final[str] = "evidence.retrieve_max_llm_calls_per_need"
MAX_CALLS_PER_TASK_KNOB: Final[str] = "evidence.retrieve_max_calls_per_task"

BUDGET_DEFAULTS: Final[Mapping[str, Any]] = {
    MAX_PAGES_PER_NEED_KNOB: 5,
    MAX_LLM_CALLS_PER_NEED_KNOB: 6,
    MAX_CALLS_PER_TASK_KNOB: 60,
}
BUDGET_BOUNDS: Final[Mapping[str, tuple[float, float]]] = {
    MAX_PAGES_PER_NEED_KNOB: (1, 200),
    MAX_LLM_CALLS_PER_NEED_KNOB: (0, 64),
    MAX_CALLS_PER_TASK_KNOB: (0, 2000),
}

#: ``high`` 风险**只放大预算，不改判据**（Q2）。
HIGH_RISK_BUDGET_FACTOR: Final[int] = 2

#: 预算快照在 ``run.config`` 里的键（与门的 ``quality_gate`` 同模式）。
BUDGET_CONFIG_KEY: Final[str] = "retrieval_budget"

#: run stats / plan stats 里的落点键（**零迁移、零新表**）。
RETRIEVAL_STATS_KEY: Final[str] = "retrieval"

# ============================================================================
# 可接受性判据（Q2）
# ============================================================================

#: 拒绝码闭集（命中但不可接受 ⇒ 继续升级，绝不静默"找到了"）。
ACCEPT_REJECT_CODES: Final[tuple[str, ...]] = (
    "status_not_present",
    "value_empty",
    "low_confidence",
    "gate_blocking",
    "legacy_projection",
    "gate_not_ran",
)

#: "看不清/没处理完"的候选状态（⑥ 穷尽判据的残留面）。
RESIDUAL_STATUSES: Final[tuple[str, ...]] = ("truncated", "unprocessed", "illegible")

#: 与残留状态对应的门码（门侧残留；⑥ 两个面都要干净）。
RESIDUAL_ANOMALY_CODES: Final[tuple[str, ...]] = (
    "truncated_region",
    "unprocessed_region",
    "low_legibility",
)

#: 穷尽证明的**六个布尔**（Q6；全真才允许 ``absent``）。
EXHAUSTIVE_KEYS: Final[tuple[str, ...]] = (
    "quality_stats_present",
    "page_rows_complete",
    "local_cover_complete",
    "page_read_complete",
    "no_runtime_faults",
    "no_residual_flags",
)

# ============================================================================
# 检索形态常量（结构常量，不是阈值）
# ============================================================================

#: 锚点邻域取同页上下各几行（④）。
ANCHOR_NEIGHBOUR_LINES: Final[int] = 2

#: 关键词匹配的最小词长（结构常量：太短的词会命中一切）。
MIN_TERM_CHARS: Final[int] = 2

#: 一次送进提示词的候选行上限（敌意/超长文档的安全阀；截断必须记账）。
MAX_RECALL_LINES: Final[int] = 200

#: 召回出参的**闭键**（多一个键整段不可用）。
RECALL_RESPONSE_KEYS: Final[tuple[str, ...]] = ("hits",)
RECALL_HIT_KEYS: Final[tuple[str, ...]] = ("line_id", "field_key")

#: 召回提示词键（``COMPILER_PROMPT_KEYS`` 仍 12：那是编译器自己的键）。
RECALL_PROMPT_KEYS: Final[tuple[str, str]] = (
    "evidence_retriever.recall.system",
    "evidence_retriever.recall.user",
)
RECALL_SYSTEM_KEY: Final[str] = RECALL_PROMPT_KEYS[0]
RECALL_USER_KEY: Final[str] = RECALL_PROMPT_KEYS[1]

#: 区域合并/收敛/外扩的结构常量（§3 定向区域）。
MERGE_GAP_RATIO: Final[float] = 0.02
MAX_REGIONS_PER_PAGE: Final[int] = 4
MAX_REGION_AREA_RATIO: Final[float] = 0.35
REGION_MARGIN_RATIO: Final[float] = 0.015

#: 幂等键的形态与硬上限（E4.2 踩过 ``DataError``：列宽 64）。
MAX_IDEMPOTENCY_KEY_CHARS: Final[int] = 64
IDEMPOTENCY_PREFIX: Final[str] = "rr"

#: 召回/区域调用的错误码（记进 stats；provider 故障绝不产生确定性结论）。
RETRIEVER_ERROR_CODES: Final[tuple[str, ...]] = (
    "llm_unavailable",
    "llm_invalid_response",
    "budget_exhausted",
    "no_pages",
    "geometry_unavailable",
    # 未接线（没有 client）**不是**供应商故障：独立原因码，绝不与 provider_failure 混用
    "client_unavailable",
)


def est_tokens(chars: Any) -> int:
    """字符数 → 估算 token 数（``ceil(chars / CHARS_PER_TOKEN)``；结构换算，**不货币化**）。"""

    try:
        value = int(chars or 0)
    except (TypeError, ValueError):
        return 0
    if value <= 0:
        return 0
    return -(-value // CHARS_PER_TOKEN)


def _clamp_budget(key: str, value: Any, default: Any) -> Any:
    low, high = BUDGET_BOUNDS[key]
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    number = int(round(number))
    return int(max(low, min(high, number)))


def load_budget(db: Any, tenant_id: Any) -> dict[str, int]:
    """读三个预算 KNOB（夹到合法区间；读取失败一律回落默认值，绝不抛）。"""

    from . import settings_service  # noqa: PLC0415 - 只在这里用，避免模块级耦合

    values: dict[str, int] = {}
    for key, default in BUDGET_DEFAULTS.items():
        raw: Any = default
        try:
            if db is not None and tenant_id is not None:
                raw = settings_service.get_setting(db, tenant_id, key, default)
        except Exception:  # pragma: no cover - 设置读取失败不阻断检索
            raw = default
        values[key] = _clamp_budget(key, raw, default)
    return values


def resolve_retriever_mode(flags_snapshot: Any) -> str:
    """从任务启动快照解析检索模式（**与 E5.1 同一个键**；fail-closed ⇒ ``off``）。"""

    return planner.resolve_planner_mode(flags_snapshot)


# ============================================================================
# 成本账本
# ============================================================================


@dataclass
class CostLedger:
    """一次检索的成本账本（领域中立；**没有价格、没有供应商**）。"""

    layers: list[str] = field(default_factory=list)
    llm_calls: int = 0
    vlm_calls: int = 0
    images: int = 0
    image_pixels: int = 0
    pages_read: set[int] = field(default_factory=set)
    rows_scanned: int = 0
    prompt_chars: int = 0
    response_chars: int = 0
    windows_total: int = 0
    windows_done: int = 0
    escalations: list[str] = field(default_factory=list)
    #: 逐次升级记录（**不去重**）：``{from,to,reason_code,cost}`` —— 实现要求②
    escalation_log: list[dict[str, Any]] = field(default_factory=list)
    #: 当前所在的层（升级记录里的 ``from``）
    current_layer: str = ""
    duration_ms: int = 0

    def enter(self, layer: str) -> None:
        self.current_layer = layer
        if layer not in self.layers:
            self.layers.append(layer)

    def add_llm(self, *, prompt_chars: int, response_chars: int) -> None:
        self.llm_calls += 1
        self.prompt_chars += max(0, int(prompt_chars))
        self.response_chars += max(0, int(response_chars))

    def add_vlm(self, result: vision.RegionReadResult) -> None:
        self.vlm_calls += int(result.vlm_calls)
        self.images += int(result.images)
        self.image_pixels += int(result.image_pixels)
        self.prompt_chars += max(0, int(result.prompt_chars))
        self.response_chars += max(0, int(result.response_chars))

    def read_page(self, page_no: int | None) -> None:
        if page_no is not None:
            self.pages_read.add(int(page_no))

    def escalate(self, reason: str, *, layer: str | None = None) -> None:
        """记一次升级：**每次**都进 ``escalation_log``（含当时的成本快照），码表去重。"""

        if reason not in ESCALATION_REASONS:
            raise ValueError(f"非法升级原因码: {reason!r}（闭集六值）")
        snapshot = {
            key: value
            for key, value in self.as_stats().items()
            if key not in ("layers", "pages_read", "escalations", "usage_source")
        }
        self.escalation_log.append(
            {
                "from": str(layer or self.current_layer or ""),
                "to": LAYER_ESCALATED,
                "reason_code": str(reason),
                "cost": snapshot,
            }
        )
        if reason not in self.escalations:
            self.escalations.append(reason)

    def as_stats(self) -> dict[str, Any]:
        prompt_tokens = est_tokens(self.prompt_chars)
        response_tokens = est_tokens(self.response_chars)
        return {
            "layers": list(self.layers),
            "llm_calls": int(self.llm_calls),
            "vlm_calls": int(self.vlm_calls),
            "images": int(self.images),
            "image_pixels": int(self.image_pixels),
            "pages_read": sorted(int(no) for no in self.pages_read),
            "rows_scanned": int(self.rows_scanned),
            "prompt_chars": int(self.prompt_chars),
            "response_chars": int(self.response_chars),
            "windows_total": int(self.windows_total),
            "windows_done": int(self.windows_done),
            "est_tokens_prompt": prompt_tokens,
            "est_tokens_response": response_tokens,
            "est_tokens_total": prompt_tokens + response_tokens,
            # 有图片参与时 token 口径**不可用**（图片用 images/image_pixels 作代理）
            "usage_source": (
                USAGE_UNAVAILABLE_FOR_IMAGES if self.images else USAGE_MEASURED
            ),
            "duration_ms": int(self.duration_ms),
            "escalations": list(self.escalations),
        }


# ============================================================================
# 纯数据：need 视图 / 命中行 / 证据项 / 覆盖与穷尽
# ============================================================================


@dataclass(frozen=True)
class NeedView:
    """一条 need 的**只读视图**（E5.2 只读 ``semantic_query``/``object_scope``/``completion_condition``）。"""

    need_key: str
    semantic_query: str
    fields: tuple[str, ...] = ()
    doc_types: tuple[str, ...] = ()
    canonical: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    currency: str | None = None
    unit: str | None = None
    aggregate: str | None = None
    value_type: str | None = None
    fact_type: str | None = None
    query_source: str = ""
    risk_level: str = "medium"
    need_id: uuid.UUID | None = None
    need: Any = None

    @property
    def terms(self) -> tuple[str, ...]:
        """匹配用的**规范化**候选名（声明字段 ∪ 本体规范名 ∪ 本体别名；零人手表）。"""

        out: list[str] = []
        for name in (*self.fields, *self.canonical, *self.aliases):
            folded = gate.normalize_for_compare(name)
            if len(folded) >= MIN_TERM_CHARS and folded not in out:
                out.append(folded)
        return tuple(out)

    @property
    def primary_field(self) -> str:
        if self.fields:
            return str(self.fields[0])
        return self.need_key

    def allows_semantic_recall(self) -> bool:
        """③/⑥ 的入口闸门：``query_source != "llm"`` ⇒ **这条 need 没查过**（E5.1 登记）。"""

        return self.query_source == planner.QUERY_SOURCE_LLM

    def as_stats(self) -> dict[str, Any]:
        return {
            "need_key": self.need_key,
            "query_source": self.query_source,
            "fact_type": self.fact_type,
            "currency": self.currency,
            "unit": self.unit,
            "fields": list(self.fields),
            "terms": list(self.terms),
            "risk_level": self.risk_level,
        }


def view_of(need: Any) -> NeedView:
    """``ExtractionNeed`` 行（或同形 Mapping）→ :class:`NeedView`（纯函数）。"""

    def _get(source: Any, key: str, default: Any = None) -> Any:
        if isinstance(source, Mapping):
            return source.get(key, default)
        return getattr(source, key, default)

    scope = _get(need, "object_scope") or {}
    if not isinstance(scope, Mapping):
        scope = {}
    ontology = scope.get("ontology") if isinstance(scope.get("ontology"), Mapping) else {}
    completion = _get(need, "completion_condition") or {}
    fact_type = _get(need, "fact_type")
    if fact_type is None and isinstance(completion, Mapping):
        value_block = completion.get("value")
        if isinstance(value_block, Mapping):
            fact_type = value_block.get("fact_type")
    value_type = scope.get("value_type")
    if fact_type is None and value_type:
        fact_type = planner.fact_type_for(value_type)
    return NeedView(
        need_key=str(_get(need, "need_key", "") or ""),
        semantic_query=str(_get(need, "semantic_query", "") or ""),
        fields=tuple(str(name) for name in (scope.get("fields") or [])),
        doc_types=tuple(str(name) for name in (scope.get("doc_types") or [])),
        canonical=tuple(str(name) for name in (ontology.get("canonical") or [])),
        aliases=tuple(str(name) for name in (ontology.get("aliases") or [])),
        currency=(str(scope["currency"]).upper() if scope.get("currency") else None),
        unit=(str(scope["unit"]) if scope.get("unit") else None),
        aggregate=(str(scope["aggregate"]) if scope.get("aggregate") else None),
        value_type=(str(value_type) if value_type else None),
        fact_type=(str(fact_type) if fact_type else None),
        query_source=str(scope.get("query_source") or ""),
        risk_level=str(_get(need, "risk_level", "medium") or "medium"),
        need_id=_get(need, "id"),
        need=need,
    )


@dataclass(frozen=True)
class LineRef:
    """一条**可检索的本地行**（span 行或表格行拼接；逐字，不改写）。"""

    line_id: str
    page_no: int
    ordinal: int
    text: str
    span_ids: tuple[str, ...] = ()
    box: vision.Box | None = None
    confidence: float | None = None
    source: str = "span"

    @property
    def low_confidence(self) -> bool:
        return (
            self.confidence is not None
            and float(self.confidence) < float(gate.LOW_CONFIDENCE_SPAN_CEILING)
        )

    def as_prompt_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"line_id": self.line_id, "page": self.page_no, "text": self.text}
        if self.source != "span":
            payload["source"] = self.source
        return payload


@dataclass(frozen=True)
class SplitValue:
    """``_split_value`` 的结果（归一化值 + 币种 + **丢弃记录**）。"""

    value: Any = None
    currency: str | None = None
    dropped: tuple[Mapping[str, Any], ...] = ()
    tokens: tuple[str, ...] = ()

    @property
    def empty(self) -> bool:
        if self.value is None:
            return True
        if isinstance(self.value, Mapping):
            return not any(item is not None and item != "" for item in self.value.values())
        if isinstance(self.value, str):
            return not self.value.strip()
        return False


@dataclass(frozen=True)
class EvidenceItem:
    """一个**候选级命中**（写库前的纯数据；``raw_text`` 永远逐字）。"""

    field_key: str
    raw_text: str
    normalized_value: Any
    status: str = STATUS_PRESENT
    fact_type: str | None = None
    currency: str | None = None
    unit: str | None = None
    page_no: int | None = None
    sheet_name: str | None = None
    origin: str = "local_ocr"
    source_span_ids: tuple[str, ...] = ()
    layer: str = LAYER_KEYWORD
    line_id: str | None = None
    span_ordinal: int | None = None
    bbox: vision.Box | None = None
    bbox_source: str | None = None
    normalization: Mapping[str, Any] = field(default_factory=dict)
    #: ① 的命中来自**已有候选行** ⇒ 不回写（写路径只写新证据）；②③④⑥ 的命中要落新行。
    persist: bool = True


@dataclass
class RetrievalCoverage:
    """本次检索**实际读到哪**（③④ 的输入；DB 里没有这个事实）。"""

    local_pages: set[int] = field(default_factory=set)
    read_pages: set[int] = field(default_factory=set)
    region_pages: set[int] = field(default_factory=set)
    expected_pages: set[int] = field(default_factory=set)
    #: L2/L4 是否**跑完**了全部页行（预算中断 ⇒ False）
    local_complete: bool = False
    #: L6/L5 是否覆盖了每一页（窗口跑完 / 纯图页由 L5 读过）
    read_complete: bool = False
    windows_total: int = 0
    windows_done: int = 0
    searched_rows: int = 0
    faults: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def searched_scope(self) -> tuple[int, ...]:
        return tuple(sorted({*self.local_pages, *self.read_pages, *self.region_pages}))

    def as_stats(self) -> dict[str, Any]:
        return {
            "local_pages": sorted(int(no) for no in self.local_pages),
            "read_pages": sorted(int(no) for no in self.read_pages),
            "region_pages": sorted(int(no) for no in self.region_pages),
            "expected_pages": sorted(int(no) for no in self.expected_pages),
            "searched_scope": list(self.searched_scope),
            "searched_rows": int(self.searched_rows),
            "local_complete": bool(self.local_complete),
            "read_complete": bool(self.read_complete),
            "windows_total": int(self.windows_total),
            "windows_done": int(self.windows_done),
            "faults": list(self.faults),
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class ExhaustiveProof:
    """穷尽证明（六个布尔 + 明细；``exhaustive ⇔ 六个全真``）。"""

    quality_stats_present: bool = False
    page_rows_complete: bool = False
    local_cover_complete: bool = False
    page_read_complete: bool = False
    no_runtime_faults: bool = False
    no_residual_flags: bool = False
    detail: Mapping[str, Any] = field(default_factory=dict)
    searched_rows: int = 0
    searched_scope: tuple[int, ...] = ()

    @property
    def keys(self) -> dict[str, bool]:
        return {key: bool(getattr(self, key)) for key in EXHAUSTIVE_KEYS}

    @property
    def exhaustive(self) -> bool:
        return all(self.keys.values())

    @property
    def first_false(self) -> str | None:
        for key in EXHAUSTIVE_KEYS:
            if not getattr(self, key):
                return key
        return None

    def as_stats(self) -> dict[str, Any]:
        payload: dict[str, Any] = dict(self.keys)
        payload["exhaustive"] = self.exhaustive
        payload["first_false"] = self.first_false
        payload["searched_rows"] = int(self.searched_rows)
        payload["searched_scope"] = list(self.searched_scope)
        payload["detail"] = dict(self.detail)
        return payload


def classify_outcome(
    proof: ExhaustiveProof | None,
    accepted_ids: Sequence[Any],
    *,
    allow_absent: bool = True,
) -> tuple[str, str]:
    """机械判据：``present`` / ``not_found`` / ``absent``（**保守方向**：缺一即 not_found）。

    - 有可接受证据 ⇒ ``present``；
    - ``absent`` ⇔ **无**可接受证据 ∧ 六个布尔全真 ∧ **实际检索过证据**（``searched_rows>0``）
      ∧ ``allow_absent``（``query_source != "llm"`` ⇒ 这条 need **没查过** ⇒ 不得 absent）；
    - 其余 ⇒ ``not_found``（"没查过 / 查不全"，绝不是"票面没有"）。
    """

    if accepted_ids:
        return STATUS_PRESENT, "accepted"
    if proof is None:
        return STATUS_NOT_FOUND, "no_proof"
    if not allow_absent:
        return STATUS_NOT_FOUND, "query_source_not_llm"
    if int(proof.searched_rows) <= 0:
        return STATUS_NOT_FOUND, "searched_nothing"
    if proof.exhaustive:
        return STATUS_ABSENT, "exhausted"
    return STATUS_NOT_FOUND, proof.first_false or "not_exhaustive"


# ============================================================================
# 幂等键 / run
# ============================================================================


def _idempotency_scope(need: Any, document: Any, revision: Any) -> str:
    """幂等键的**公共前缀**（``rr:<sha16>:<doc hex16>:``）——键与"上次是哪一跑"同源。"""

    digest = hashlib.sha256(
        f"{getattr(need, 'need_key', '')}|{getattr(need, 'id', '') or ''}|"
        f"{getattr(revision, 'id', '') or ''}".encode("utf-8")
    ).hexdigest()[:16]
    document_id = getattr(document, "id", None)
    doc_hex = (
        document_id.hex[:16] if isinstance(document_id, uuid.UUID) else str(document_id or "")[:16]
    )
    return f"{IDEMPOTENCY_PREFIX}:{digest}:{doc_hex}:"


def retarget_idempotency_key(
    need: Any,
    document: Any,
    revision: Any,
    attempt: int,
) -> str:
    """定向重读的幂等键（``rr:<sha16>:<doc hex16>:a<attempt>``，**函数内硬断言 ≤64**）。"""

    key = f"{_idempotency_scope(need, document, revision)}a{int(attempt)}"
    if len(key) > MAX_IDEMPOTENCY_KEY_CHARS:  # pragma: no cover - 形态固定，防回归
        raise ValueError(f"幂等键超过 {MAX_IDEMPOTENCY_KEY_CHARS} 字符: {len(key)}")
    return key


def _targeted_runs(db: Any, *, document: Any) -> list[OcrRun]:
    """该文档的定向重读 run（新 → 旧；同事务打平时按 ``attempt desc`` 才是真时间序）。"""

    return list(
        db.execute(
            select(OcrRun)
            .where(
                OcrRun.tenant_id == document.tenant_id,
                OcrRun.document_id == document.id,
                OcrRun.run_kind == RUN_KIND_TARGETED,
            )
            .order_by(OcrRun.created_at.desc(), OcrRun.attempt.desc(), OcrRun.id.desc())
        ).scalars()
    )


def _next_attempt(db: Any, *, need: Any, document: Any, revision: Any) -> int:
    """同 ``(need, document, revision)`` 已有多少次定向重读 ⇒ 本次 attempt（**自己算**，Q4）。"""

    if getattr(need, "id", None) is None:  # pragma: no cover - 计划外的裸对象
        return 1
    prefix = _idempotency_scope(need, document, revision)
    mine = 0
    for row in _targeted_runs(db, document=document):
        key = str(row.idempotency_key or "")
        if key.startswith(prefix):
            mine = max(mine, int(row.attempt or 0))
    return mine + 1


def open_targeted_run(
    db: Any,
    *,
    document: Any,
    revision: Any,
    need: Any,
    attempt: int,
    parent_run_id: uuid.UUID | None,
    page_scope: Sequence[int],
    flags_snapshot: Mapping[str, Any] | None = None,
    idempotency_key: str | None = None,
    budget: Mapping[str, Any] | None = None,
    model_name: str | None = None,
) -> OcrRun:
    """开一次 ``targeted_reread`` run（幂等键重放命中；``attempt``/``parent`` 显式传入）。"""

    key = idempotency_key or retarget_idempotency_key(need, document, revision, attempt)
    if len(key) > MAX_IDEMPOTENCY_KEY_CHARS:
        raise ValueError(f"幂等键超过 {MAX_IDEMPOTENCY_KEY_CHARS} 字符: {len(key)}")
    config: dict[str, Any] = {"dpi": vision.REGION_DPI, "retriever_version": RETRIEVER_VERSION}
    if budget is not None:
        config[BUDGET_CONFIG_KEY] = dict(budget)
    return ingest.claim_run(
        db,
        document=document,
        revision=revision,
        run_kind=RUN_KIND_TARGETED,
        page_scope=sorted(int(no) for no in page_scope),
        flags_snapshot=dict(flags_snapshot or {}),
        engine="evidence_retriever",
        model_name=model_name,
        config=config,
        stats={RETRIEVAL_STATS_KEY: {"version": RETRIEVER_VERSION, "status": "running"}},
        attempt=int(attempt),
        parent_run_id=parent_run_id,
        idempotency_key=key,
    )


def _parent_run_id(db: Any, *, need: Any, document: Any, revision: Any) -> uuid.UUID | None:
    """父 run：同 ``(need, document)`` 上次 targeted；否则该修订的**基线 run**（显式传，Q4）。"""

    prefix = _idempotency_scope(need, document, revision)
    for row in _targeted_runs(db, document=document):
        if str(row.idempotency_key or "").startswith(prefix):
            return row.id
    baseline = base_run(db, revision)
    return None if baseline is None else baseline.id


# ============================================================================
# 质量门 stats 反读（**不重算**；门 helper 单一来源）
# ============================================================================


def quality_result_from_stats(stats: Any) -> gate.QualityGateResult | None:
    """``ocr_runs.stats["quality"]`` → :class:`gate.QualityGateResult`（反读，不重算）。

    反读的唯一目的是调用门的 :meth:`QualityGateResult.reread_pages` /
    :meth:`QualityGateResult.blocking_codes`：判定逻辑只有门一份实现。
    """

    if not isinstance(stats, Mapping):
        return None
    payload = stats.get(gate.QUALITY_STATS_KEY)
    if not isinstance(payload, Mapping):
        return None
    anomalies = []
    for row in payload.get("anomalies") or []:
        if not isinstance(row, Mapping):
            continue
        anomalies.append(
            gate.QualityAnomaly(
                code=str(row.get("code") or ""),
                page=(int(row["page"]) if row.get("page") is not None else None),
                severity=str(row.get("severity") or gate.UNREGISTERED_SEVERITY),
                detail=dict(row.get("detail") or {}),
            )
        )
    conflicts = []
    for row in payload.get("conflicts") or []:
        if not isinstance(row, Mapping):
            continue
        conflicts.append(
            gate.ValueConflict(
                field_key=str(row.get("field_key") or ""),
                page=(int(row["page"]) if row.get("page") is not None else None),
                pages=tuple(int(item) for item in row.get("pages") or []),
                values=tuple(str(item) for item in row.get("values") or []),
                candidates=tuple(str(item) for item in row.get("candidate_ids") or []),
                sheet_name=row.get("sheet_name"),
                scope=str(row.get("scope") or "multi_page"),
            )
        )
    token_gaps = []
    for row in payload.get("token_gaps") or []:
        if not isinstance(row, Mapping):
            continue
        token_gaps.append(
            gate.TokenGap(
                page=int(row.get("page") or 0),
                token=str(row.get("token") or ""),
                form=str(row.get("form") or ""),
                reason=str(row.get("reason") or ""),
                basis=str(row.get("basis") or ""),
                context=str(row.get("context") or ""),
                value_key=str(row.get("value_key") or ""),
                candidates=int(row.get("candidates") or 0),
                segment=str(row.get("segment") or "page"),
            )
        )
    return gate.QualityGateResult(
        anomalies=anomalies,
        conflicts=conflicts,
        token_gaps=token_gaps,
        metrics=dict(payload.get("metrics") or {}),
        incomplete_reasons=[str(item) for item in payload.get("incomplete_reasons") or []],
        unregistered=dict(payload.get("unregistered_anomalies") or {}),
        thresholds=dict(payload.get("thresholds") or {}),
    )


def gate_blocking_for(
    result: gate.QualityGateResult | None,
    *,
    field_key: str,
    page_no: int | None,
) -> list[str]:
    """门对该槽位/页的阻塞码（空 ⇒ 不阻塞）。"""

    if result is None:
        return []
    blocking = set(result.blocking_codes())
    codes: set[str] = set()
    for anomaly in result.anomalies:
        if anomaly.code not in blocking:
            continue
        detail = anomaly.detail or {}
        same_field = str(detail.get("field_key") or "") == field_key
        same_page = page_no is not None and anomaly.page == int(page_no)
        if same_field or same_page:
            codes.add(anomaly.code)
    for conflict in result.conflicts:
        if conflict.field_key == field_key:
            codes.add("multi_page_value_conflict")
    return sorted(codes)


def acceptance_reasons(
    *,
    status: str,
    value: Any,
    normalization: Mapping[str, Any] | None = None,
    origin: str = "",
    gate_codes: Sequence[str] = (),
    gate_ran: bool = True,
) -> list[str]:
    """可接受性的**机械判据**（Q2）：返回空表才算"可接受证据"。"""

    reasons: list[str] = []
    if status != STATUS_PRESENT:
        reasons.append("status_not_present")
    if value is None or (isinstance(value, Mapping) and not any(
        item is not None and item != "" for item in value.values()
    )) or (isinstance(value, str) and not value.strip()):
        reasons.append("value_empty")
    flags = [str(item) for item in (normalization or {}).get("flags") or []]
    if gate_codes:
        reasons.append("gate_blocking")
    if ingest.LOW_CONFIDENCE_FLAG in flags:
        reasons.append("low_confidence")
    if origin == "legacy_projection":
        reasons.append("legacy_projection")
    if not gate_ran:
        reasons.append("gate_not_ran")
    return reasons


# ============================================================================
# 值拆分（④ 的唯一实现：与门③ **同源等价**）
# ============================================================================


def _money_parts(token: gate.KeyToken) -> tuple[str | None, float | None]:
    """``money:<CUR|sign>:<decimal>`` → ``(币种, 数值)``（不重写正则，只按分隔符切）。"""

    parts = str(token.value_key or "").split(":", 2)
    if len(parts) != 3:
        return None, None
    currency = parts[1]
    if currency == "sign":
        currency = None
    try:
        amount = float(parts[2])
    except (TypeError, ValueError):  # pragma: no cover - 比较键由门产出
        return currency, None
    return currency, amount


def _number_of(token: gate.KeyToken) -> float | None:
    parts = str(token.value_key or "").split(":", 2)
    raw = parts[2] if len(parts) == 3 else parts[-1]
    try:
        return float(raw)
    except (TypeError, ValueError):  # pragma: no cover
        return None


def _split_value(raw_text: Any, view: NeedView) -> SplitValue:
    """把一行**逐字**原文拆成归一化值（**唯一来源**：门的 ``extract_key_tokens``）。

    - ``money`` ⇒ ``{"amount": <float>, "currency": <ISO|None>}``（币种缺失 ⇒ 仍 present，
    并记 ``dropped=[{"key":"currency","reason":"sign_only"}]``）；
    - ``number``/``count``/``quantity``/``duration`` ⇒ ``{"value": <float>[, "unit"]}``；
    - ``date``/``datetime`` ⇒ ``{"date": "YYYY-MM-DD"}``；
    - ``boolean``/``signature`` ⇒ ``{"value": true}``（存在性问题：看到了就是成立）；
    - ``identifier`` ⇒ ``{"value": <比较侧文本>}``；带声明币种的文本 ⇒ ``{"currency": <ISO>}``；
    - 其余文本 ⇒ ``{"text": <比较侧文本>}``。

    文本类的**归一化值**取比较侧归一化（NFKC + 折叠空白，与门同一套
    :func:`evidence_quality_gate.normalize_for_compare`）；``raw_text`` 永远**逐字**。
    """

    tokens = gate.extract_key_tokens(raw_text)
    dropped: list[Mapping[str, Any]] = []
    money = [token for token in tokens if token.form == "money"]
    date_tokens = [token for token in tokens if token.form == "date"]
    number_tokens = [token for token in tokens if token.form in ("number", "percent", "money")]
    body = gate.normalize_for_compare(raw_text)
    fact_type = view.fact_type or ("text" if view.currency else "")

    if fact_type == "money":
        chosen = None
        if view.currency:
            chosen = next(
                (token for token in money if _money_parts(token)[0] == view.currency), None
            )
        chosen = chosen or (money[0] if money else None)
        if chosen is None:
            # 币种在同一行但**超出 token 邻接距离**（如"合计金额（CNY） | 909,300.00"）：
            # 只在"声明币种确实出现在本行文本里"时用声明币种补齐（结构判据，不是词表）
            number = number_tokens[0] if number_tokens else None
            if (
                number is not None
                and view.currency
                and view.currency in body
                and _number_of(number) is not None
            ):
                dropped.append({"key": "currency", "reason": "declared_not_adjacent"})
                return SplitValue(
                    value={"amount": _number_of(number), "currency": view.currency},
                    currency=view.currency,
                    dropped=tuple(dropped),
                    tokens=tuple(token.text for token in tokens),
                )
            dropped.append({"key": "amount", "reason": "no_money_token"})
            return SplitValue(value=None, dropped=tuple(dropped))
        token_currency, amount = _money_parts(chosen)
        currency = token_currency or view.currency
        if currency is None:
            dropped.append({"key": "currency", "reason": "sign_only"})
        if amount is None:
            dropped.append({"key": "amount", "reason": "unparsable"})
            return SplitValue(value=None, currency=currency, dropped=tuple(dropped))
        return SplitValue(
            value={"amount": amount, "currency": currency},
            currency=currency,
            dropped=tuple(dropped),
            tokens=tuple(token.text for token in tokens),
        )

    if fact_type in ("number", "count", "quantity", "duration"):
        chosen = number_tokens[0] if number_tokens else None
        if chosen is None:
            dropped.append({"key": "value", "reason": "no_number_token"})
            return SplitValue(value=None, dropped=tuple(dropped))
        number = _number_of(chosen)
        if number is None:  # pragma: no cover
            return SplitValue(value=None, dropped=tuple(dropped))
        value: dict[str, Any] = {"value": number}
        if view.unit:
            value["unit"] = view.unit
        return SplitValue(value=value, dropped=tuple(dropped))

    if fact_type in ("date", "datetime"):
        if not date_tokens:
            dropped.append({"key": "date", "reason": "no_date_token"})
            return SplitValue(value=None, dropped=tuple(dropped))
        key = str(date_tokens[0].value_key or "")
        return SplitValue(
            value={"date": key.split(":", 1)[1] if ":" in key else key},
            dropped=tuple(dropped),
        )

    if fact_type in ("boolean", "signature"):
        return SplitValue(value={"value": True}, dropped=tuple(dropped))

    if view.currency and money:
        currency = _money_parts(money[0])[0] or view.currency
        if _money_parts(money[0])[0] is None:
            dropped.append({"key": "currency", "reason": "sign_only"})
        return SplitValue(value={"currency": currency}, currency=currency, dropped=tuple(dropped))

    if not body:
        return SplitValue(value=None, dropped=tuple(dropped))
    if fact_type == "identifier":
        return SplitValue(value={"value": body}, dropped=tuple(dropped))
    return SplitValue(value={"text": body}, dropped=tuple(dropped))


# ============================================================================
# Task E5.3 验证门②：``normalized`` 的可重放性（只读 + 登记闭集）
# ============================================================================


@dataclass(frozen=True)
class ReplayResult:
    """一次归一化重放的结论（**纯数据**；不写任何证据行）。"""

    ok: bool
    reason: str
    converter: str = ""
    strategy: str = ""
    #: ``split`` / ``declared_number`` / ``declared_text`` / ``declared_bool`` / ``human``
    basis: str = ""
    replayed: Any = None
    declared: Any = None

    def as_stats(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "reason": self.reason,
            "converter": self.converter,
            "strategy": self.strategy,
            "basis": self.basis,
        }


#: 重放策略闭集：
#: - ``split``：用检索器的 ``_split_value`` 从 ``raw_text`` **重新推导**（同源等价）；
#: - ``declared``：生产者声明式归一（LLM 抽字段 / 存量投影）——要求声明的值**确实能从原文推出**
#:   （数字/日期必须出现在 ``extract_key_tokens`` 里，文本必须能从比较侧键找到），
#:   篡改过的 ``normalized`` 因此仍然过不去；
#: - ``human``：人工修正（红线 2 的沉淀结论）——**人类权威**，如实记 ``basis="human"``，
#:   不假装机器能重算人的判断。
REPLAY_STRATEGY_SPLIT: Final[str] = "split"
REPLAY_STRATEGY_DECLARED: Final[str] = "declared"
REPLAY_STRATEGY_HUMAN: Final[str] = "human"

#: **转换器注册表**（每个生产者都要在这里登记；未登记/``replayable:false`` ⇒ 不可重放）。
#: 值 = ``(strategy, 默认 replayable)``。
REPLAY_CONVERTERS: Final[Mapping[str, tuple[str, bool]]] = {
    f"{RETRIEVER_VERSION}/split": (REPLAY_STRATEGY_SPLIT, True),
    "llm_field_extract": (REPLAY_STRATEGY_DECLARED, True),
    "legacy_projection": (REPLAY_STRATEGY_DECLARED, True),
    "human_correction": (REPLAY_STRATEGY_HUMAN, True),
    # 下面两个只在**不被引用**的写侧出现（冲突裁决 / 文件名覆盖）：登记但不可重放
    "quality_gate": (REPLAY_STRATEGY_DECLARED, False),
    "legacy_filename_override": (REPLAY_STRATEGY_DECLARED, False),
}

#: 重放拒收码闭集（``ok=False`` 时只会是这两个之一）。
REPLAY_REJECT_CODES: Final[tuple[str, ...]] = ("not_replayable", "normalized_mismatch")


def _replay_decimal(value: Any) -> Decimal | None:
    """比较侧十进制（**复用门的数字形态**，不写第二套正则）。"""

    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float, Decimal)):
        return Decimal(str(value))
    text = gate.normalize_for_compare(value).replace(",", "").rstrip("%").strip()
    if not text or not gate._NUMERIC_TEXT_RE.fullmatch(text):
        return None
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError):  # pragma: no cover - 形态正则已挡住
        return None


def _replay_close(left: Decimal, right: Decimal) -> bool:
    return abs(left - right) <= Decimal("1e-6") * max(Decimal(1), abs(left), abs(right))


def _replay_declared(
    raw_text: Any,
    declared: Any,
    *,
    fact_type: str | None,
    converter: str,
) -> ReplayResult:
    """生产者声明式归一的重放：**声明的值必须能从逐字原文推出来**。

    只复用门的 :func:`evidence_quality_gate.extract_key_tokens` /
    :func:`evidence_quality_gate.normalize_for_compare` /
    :func:`evidence_quality_gate.comparable_value_key`（**不写第二套正则**）。
    因此"生产时说得通、事后被篡改"的 ``normalized`` 一定过不去。
    """

    tokens = gate.extract_key_tokens(raw_text)
    numbers = [
        _number_of(token)
        for token in tokens
        if token.form in ("number", "percent", "money")
    ]
    numbers = [number for number in numbers if number is not None]
    currencies = {
        parts[0]
        for parts in (_money_parts(token) for token in tokens if token.form == "money")
        if parts[0]
    }
    raw_key = gate.comparable_value_key(raw_text)

    def _ok(basis: str) -> ReplayResult:
        return ReplayResult(
            ok=True,
            reason="ok",
            converter=converter,
            strategy=REPLAY_STRATEGY_DECLARED,
            basis=basis,
            replayed=declared,
            declared=declared,
        )

    def _bad(basis: str) -> ReplayResult:
        return ReplayResult(
            ok=False,
            reason="normalized_mismatch",
            converter=converter,
            strategy=REPLAY_STRATEGY_DECLARED,
            basis=basis,
            replayed=None,
            declared=declared,
        )

    if isinstance(declared, bool):
        if gate.comparable_value_key(declared) == raw_key:
            return _ok("declared_bool")
        numeric = _replay_decimal(raw_text)
        if numeric is not None and numeric == (Decimal(1) if declared else Decimal(0)):
            return _ok("declared_bool")
        return _bad("declared_bool")
    amount = (
        declared.get("amount", declared.get("value"))
        if isinstance(declared, Mapping)
        else declared
    )
    declared_currency = declared.get("currency") if isinstance(declared, Mapping) else None
    declared_decimal = _replay_decimal(amount)
    if declared_decimal is not None:
        hit = any(
            _replay_close(declared_decimal, Decimal(str(number))) for number in numbers
        )
        if not hit:
            # 裸整数不是"关键 token"（``30`` 不关键）：仍要求它**逐字出现在原文里**
            bare = format(declared_decimal.normalize(), "f")
            hit = bool(bare) and bare in raw_key
        if not hit:
            return _bad("declared_number")
        if declared_currency and currencies and str(declared_currency) not in currencies:
            return _bad("declared_currency")
        return _ok("declared_number")
    declared_key = gate.comparable_value_key(declared)
    if not declared_key:
        return _bad("declared_empty")
    if declared_key == raw_key or declared_key in raw_key:
        return _ok("declared_text")
    if fact_type in ("date", "datetime"):
        for token in tokens:
            if token.form != "date":
                continue
            value_key = str(token.value_key or "")
            if declared_key == value_key.split(":", 1)[-1]:
                return _ok("declared_date")
    return _bad("declared_text")


def replay_normalized(
    raw_text: Any,
    normalized_value: Any,
    *,
    fact_type: str | None = None,
    currency: str | None = None,
    unit: str | None = None,
    normalization: Mapping[str, Any] | None = None,
) -> ReplayResult:
    """验证门②（E5.3）：``normalized`` 能否由 ``raw_text`` + **转换链**重放。

    - 转换器未登记 / ``replayable: false`` ⇒ ``not_replayable``（**拒收**，绝不降级成
      "unverifiable"——那会把伪造面留在 detail 里）；
    - ``normalized`` 为 NULL ⇒ ``not_replayable``（"归一化不了就留 NULL"是**证据的**诚实，
      但 NULL 不能被引用）；
    - 能重放但与声明不符 ⇒ ``normalized_mismatch``。
    """

    meta = dict(normalization or {})
    converter = str(meta.get("converter") or "")
    spec = REPLAY_CONVERTERS.get(converter)
    if spec is None:
        return ReplayResult(ok=False, reason="not_replayable", converter=converter)
    strategy, default_replayable = spec
    # fail-closed：注册表说"不可重放"就**永远**不可重放（生产者写错 replayable 也救不回来）
    replayable = bool(default_replayable) and bool(meta.get("replayable", default_replayable))
    if not replayable:
        return ReplayResult(
            ok=False, reason="not_replayable", converter=converter, strategy=strategy
        )
    if normalized_value is None:
        return ReplayResult(
            ok=False, reason="not_replayable", converter=converter, strategy=strategy,
            basis="normalized_null",
        )
    if strategy == REPLAY_STRATEGY_HUMAN:
        return ReplayResult(
            ok=True,
            reason="ok",
            converter=converter,
            strategy=strategy,
            basis="human",
            replayed=normalized_value,
            declared=normalized_value,
        )
    view = NeedView(
        need_key="<replay>",
        semantic_query="",
        fact_type=fact_type,
        currency=currency,
        unit=unit,
    )
    if strategy == REPLAY_STRATEGY_SPLIT:
        split = _split_value(raw_text, view)
        if split.value is None:
            return ReplayResult(
                ok=False,
                reason="not_replayable",
                converter=converter,
                strategy=strategy,
                basis="split_empty",
            )
        same = gate.comparable_value_key(split.value) == gate.comparable_value_key(
            normalized_value
        )
        return ReplayResult(
            ok=same,
            reason="ok" if same else "normalized_mismatch",
            converter=converter,
            strategy=strategy,
            basis="split",
            replayed=split.value,
            declared=normalized_value,
        )
    return _replay_declared(
        raw_text, normalized_value, fact_type=fact_type, converter=converter
    )


# ============================================================================
# 本地行读取（② 的输入；span 逐字 + 表格行拼接）
# ============================================================================


def _box_of_row(row: Any) -> vision.Box | None:
    return vision.box_of(
        [
            getattr(row, "bbox_left", None),
            getattr(row, "bbox_top", None),
            getattr(row, "bbox_right", None),
            getattr(row, "bbox_bottom", None),
        ]
    )


def load_lines(db: Any, revision: Any) -> dict[int, list[LineRef]]:
    """逐页本地行（span 行 + 表格行拼接）；表格行按 ``row_index`` 用 ``" | "`` 连接。"""

    out: dict[int, list[LineRef]] = {}
    spans = db.execute(
        select(EvidenceSpan)
        .where(
            EvidenceSpan.tenant_id == revision.tenant_id,
            EvidenceSpan.revision_id == revision.id,
        )
        .order_by(EvidenceSpan.page_no, EvidenceSpan.ordinal)
    ).scalars()
    for span in spans:
        page_no = int(span.page_no or 0)
        if page_no < 1:
            continue
        out.setdefault(page_no, []).append(
            LineRef(
                line_id=f"p{page_no}l{int(span.ordinal or 0)}",
                page_no=page_no,
                ordinal=int(span.ordinal or 0),
                text=str(span.text or ""),
                span_ids=(str(span.id),),
                box=_box_of_row(span),
                confidence=(None if span.confidence is None else float(span.confidence)),
                source="span",
            )
        )
    cells = db.execute(
        select(TableCell, TableRegion)
        .join(
            TableRegion,
            (TableRegion.id == TableCell.region_id)
            & (TableRegion.tenant_id == TableCell.tenant_id),
        )
        .where(
            TableCell.tenant_id == revision.tenant_id,
            TableRegion.revision_id == revision.id,
        )
        .order_by(TableRegion.page_no, TableCell.row_index, TableCell.col_index)
    ).all()
    grouped: dict[tuple[int, int, str, int], list[Any]] = {}
    for cell, region in cells:
        page_no = int(region.page_no or 0)
        if page_no < 1:
            continue
        key = (page_no, int(cell.row_index or 0), str(region.id), int(region.row_count or 0))
        grouped.setdefault(key, []).append(cell)
    for (page_no, row_index, region_id, _rows), row_cells in grouped.items():
        ordered = sorted(row_cells, key=lambda item: int(item.col_index or 0))
        text = " | ".join(str(cell.text or "") for cell in ordered if str(cell.text or "").strip())
        if not text.strip():
            continue
        first = ordered[0]
        out.setdefault(page_no, []).append(
            LineRef(
                line_id=f"p{page_no}r{row_index}",
                page_no=page_no,
                ordinal=row_index,
                text=text,
                span_ids=tuple(str(cell.id) for cell in ordered),
                box=_box_of_row(first),
                confidence=(None if first.confidence is None else float(first.confidence)),
                source="table_row",
            )
        )
    for page_no in out:
        out[page_no].sort(key=lambda ref: (ref.ordinal, ref.line_id))
    return out


def _line_matches(ref: LineRef, view: NeedView) -> tuple[str, ...]:
    """行的匹配依据（空 ⇒ 不匹配）：声明词命中 / 声明币种的金额形态命中。"""

    haystack = gate.normalize_for_compare(ref.text)
    hits: list[str] = []
    if any(term in haystack for term in view.terms):
        hits.append("term")
    if view.currency:
        for token in gate.extract_key_tokens(ref.text):
            if token.form != "money":
                continue
            if _money_parts(token)[0] == view.currency:
                hits.append("currency_form")
                break
    return tuple(hits)


# ============================================================================
# ①–④ 与 ⑥ 的层实现（读 + LLM；**不写库**）
# ============================================================================


def _load_existing_candidates(db: Any, *, document: Any, revision: Any) -> list[FactCandidate]:
    return list(
        db.execute(
            select(FactCandidate)
            .where(
                FactCandidate.tenant_id == document.tenant_id,
                FactCandidate.revision_id == revision.id,
            )
            .order_by(FactCandidate.created_at.asc(), FactCandidate.id.asc())
        ).scalars()
    )


def _layer_exact(
    db: Any,
    *,
    document: Any,
    revision: Any,
    view: NeedView,
    quality: gate.QualityGateResult | None,
    cost: CostLedger,
) -> tuple[list[EvidenceItem], list[str], int]:
    """① 精确/别名/规范字段：读已有候选（**legacy 投影不检索**，零 LLM）。"""

    cost.enter(LAYER_EXACT)
    rows = _load_existing_candidates(db, document=document, revision=revision)
    cost.rows_scanned += len(rows)
    terms = set(view.terms)
    items: list[EvidenceItem] = []
    rejections: list[str] = []
    legacy = 0
    legacy_field_hits = 0
    for row in rows:
        matched = gate.normalize_for_compare(row.field_key) in terms
        if str(row.origin or "") == "legacy_projection":
            # legacy 投影**不检索**（没查过 ≠ 票面没有）；但**字段级**命中必须记账：
            # 它会让这条 need 永远不许判 absent（只有 E5.4/人工能把它变成 not_found 裁决）
            legacy += 1
            if matched:
                legacy_field_hits += 1
            continue
        if not matched:
            continue
        reasons = acceptance_reasons(
            status=str(row.status or ""),
            value=row.normalized_value,
            normalization=row.normalization,
            origin=str(row.origin or ""),
            gate_codes=gate_blocking_for(
                quality, field_key=str(row.field_key), page_no=row.page_no
            ),
            gate_ran=quality is not None,
        )
        if reasons:
            rejections.extend(reasons)
            continue
        items.append(
            EvidenceItem(
                field_key=str(row.field_key),
                raw_text=str(row.raw_text or ""),
                normalized_value=row.normalized_value,
                status=str(row.status),
                fact_type=row.fact_type,
                currency=row.currency,
                unit=row.unit,
                page_no=(None if row.page_no is None else int(row.page_no)),
                sheet_name=row.sheet_name,
                origin=str(row.origin or ""),
                source_span_ids=tuple(str(item) for item in row.source_span_ids or []),
                layer=LAYER_EXACT,
                persist=False,
            )
        )
        cost.read_page(row.page_no)
    return items, rejections, legacy, legacy_field_hits


def _layer_keyword(
    lines_by_page: Mapping[int, Sequence[LineRef]],
    *,
    view: NeedView,
    cost: CostLedger,
    pages: Sequence[int] | None = None,
) -> tuple[list[EvidenceItem], list[LineRef]]:
    """② 原文关键词与表格结构：既有 span / 表格行**逐字**派生候选（零 LLM）。"""

    cost.enter(LAYER_KEYWORD)
    items: list[EvidenceItem] = []
    matched: list[LineRef] = []
    allowed = None if pages is None else {int(no) for no in pages}
    for page_no in sorted(lines_by_page):
        if allowed is not None and int(page_no) not in allowed:
            continue
        for ref in lines_by_page[page_no]:
            cost.rows_scanned += 1
            if not _line_matches(ref, view):
                continue
            matched.append(ref)
            cost.read_page(ref.page_no)
            split = _split_value(ref.text, view)
            if split.empty:
                continue
            items.append(_item_from_ref(ref, view, split, layer=LAYER_KEYWORD))
    return items, matched


def _item_from_ref(
    ref: LineRef,
    view: NeedView,
    split: SplitValue,
    *,
    layer: str,
    field_key: str | None = None,
    window: tuple[int, int] | None = None,
) -> EvidenceItem:
    normalization: dict[str, Any] = {
        "converter": f"{RETRIEVER_VERSION}/split",
        "replayable": True,
        "layer": layer,
        "line_id": ref.line_id,
    }
    if window is not None:
        # 窗口偏移（页文本坐标）：证明"分页读过这一行"，而不是"截断到前 4000 字"
        normalization["window"] = [int(window[0]), int(window[1])]
    if split.dropped:
        normalization["dropped"] = [dict(item) for item in split.dropped]
    if ref.low_confidence:
        normalization["flags"] = [ingest.LOW_CONFIDENCE_FLAG]
    return EvidenceItem(
        field_key=field_key or view.primary_field,
        raw_text=str(ref.text),
        normalized_value=split.value,
        status=STATUS_PRESENT,
        fact_type=view.fact_type,
        currency=split.currency,
        unit=view.unit,
        page_no=ref.page_no,
        origin=("native_text" if ref.source == "table_row" else "local_ocr"),
        source_span_ids=tuple(ref.span_ids),
        layer=layer,
        line_id=ref.line_id,
        span_ordinal=ref.ordinal,
        bbox=ref.box,
        bbox_source=None,
        normalization=normalization,
    )


def _layer_anchor(
    lines_by_page: Mapping[int, Sequence[LineRef]],
    *,
    view: NeedView,
    anchors: Sequence[LineRef],
    cost: CostLedger,
    already: set[str],
) -> list[EvidenceItem]:
    """④ 锚点邻域：锚点行的同页 ±:data:`ANCHOR_NEIGHBOUR_LINES` 行（零 LLM）。"""

    cost.enter(LAYER_ANCHOR)
    items: list[EvidenceItem] = []
    for anchor in anchors:
        neighbours = lines_by_page.get(int(anchor.page_no)) or []
        for ref in neighbours:
            if ref.line_id in already or ref.line_id == anchor.line_id:
                continue
            if abs(int(ref.ordinal) - int(anchor.ordinal)) > ANCHOR_NEIGHBOUR_LINES:
                continue
            cost.rows_scanned += 1
            # 邻域的判据是**值的形态**（而不是关键词）：锚点给位置，邻行给值 ——
            # 这正是"标签行 + 值行"两张行的形态，② 的关键词匹配天然抓不到。
            split = _split_value(ref.text, view)
            if split.empty:
                continue
            already.add(ref.line_id)
            cost.read_page(ref.page_no)
            item = _item_from_ref(ref, view, split, layer=LAYER_ANCHOR)
            items.append(
                replace(
                    item,
                    normalization={
                        **dict(item.normalization),
                        "anchor_line_id": anchor.line_id,
                        "anchor_text": anchor.text,
                    },
                )
            )
    return items


# ============================================================================
# ③⑥ 语义召回（LLM **只许选行**；值逐字来自被选中的行）
# ============================================================================


@dataclass
class RecallOutcome:
    """一次语义召回的产物（选中的行 + 成本 + 错误码；**没有分数**）。"""

    refs: list[LineRef] = field(default_factory=list)
    calls: int = 0
    prompt_chars: int = 0
    response_chars: int = 0
    windows_total: int = 0
    windows_done: int = 0
    error_code: str | None = None
    notes: list[str] = field(default_factory=list)
    unknown_line_ids: int = 0
    #: 选中行所在窗口的 ``(start, end)``（页文本偏移；记进候选 ``normalization``）
    line_windows: dict[str, tuple[int, int]] = field(default_factory=dict)


def _prompts_of(prompts: Mapping[str, str] | None) -> dict[str, str]:
    values = {key: get_prompt_default(key) for key in RECALL_PROMPT_KEYS}
    for key, value in (prompts or {}).items():
        if key in values and isinstance(value, str) and value.strip():
            values[key] = value
    return values


class _SafeFormat(dict):
    def __missing__(self, key: str) -> str:
        return ""


def _render(template: str, values: Mapping[str, Any]) -> str:
    try:
        return template.format_map(_SafeFormat(values))
    except Exception:  # noqa: BLE001 - 模板非法时原样返回（绝不因模板中断检索）
        return template


def recall_lines(
    llm: Any,
    *,
    view: NeedView,
    lines_by_page: Mapping[int, Sequence[LineRef]],
    pages: Sequence[int],
    cost: CostLedger,
    prompts: Mapping[str, str] | None = None,
    max_tokens: int = 2048,
    max_calls: int | None = None,
) -> tuple[list[LineRef], RecallOutcome]:
    """③⑥ 共用的语义召回：按页窗口化送**行清单**，模型只回 ``line_id``（+可选 ``field_key``）。

    - 窗口来自 ``ocr_service.iter_prompt_windows``（**单一实现**：与旧链路同一套窗口语义）；
    - 模型**不能**提供文本：值逐字来自被选中的行 ⇒ 幻觉无从进入证据；
    - 窗口没跑完（调用失败 / provider 错误）⇒ ``error_code`` 非空，调用方必须 ``escalated``。
    """

    outcome = RecallOutcome()
    rendered = _prompts_of(prompts)
    index: dict[str, LineRef] = {}
    for page_no in pages:
        for ref in lines_by_page.get(int(page_no)) or []:
            index[ref.line_id] = ref
    if not index:
        outcome.error_code = "no_pages"
        return [], outcome
    offered_all = list(index.values())[:MAX_RECALL_LINES]
    if len(index) > MAX_RECALL_LINES:
        outcome.notes.append("lines_truncated")
    text = "\n".join(ref.text for ref in offered_all)
    offsets: list[tuple[int, int, LineRef]] = []
    cursor = 0
    for ref in offered_all:
        offsets.append((cursor, cursor + len(ref.text), ref))
        cursor += len(ref.text) + 1
    windows = list(iter_prompt_windows(text, PROMPT_WINDOW_LIMIT, PROMPT_WINDOW_OVERLAP))
    outcome.windows_total = len(windows)
    for start, end, chunk in windows:
        if max_calls is not None and outcome.calls >= max_calls:
            outcome.error_code = "budget_exhausted"
            outcome.notes.append("budget_exhausted")
            break
        if llm is None:
            outcome.error_code = "llm_unavailable"
            break
        window_lines = [
            ref
            for (left, right, ref) in offsets
            if right > start and left < end
        ]
        if not window_lines:
            outcome.windows_done += 1
            continue
        values = {
            "need_key": view.need_key,
            "semantic_query": view.semantic_query,
            "fields": ", ".join(view.fields),
            "window_index": outcome.windows_done + 1,
            "window_total": len(windows),
            "lines": _canonical_json([ref.as_prompt_payload() for ref in window_lines]),
        }
        messages = [
            {"role": "system", "content": rendered[RECALL_SYSTEM_KEY]},
            {"role": "user", "content": _render(rendered[RECALL_USER_KEY], values)},
        ]
        prompt_chars = sum(
            len(str(message.get("content")))
            for message in messages
            if isinstance(message, dict)
        )
        try:
            payload = llm.chat_json(
                messages=messages, temperature=0.0, max_tokens=max_tokens
            )
        except Exception as exc:  # noqa: BLE001 - provider 错误只记码（绝不抛给审查管线）
            logger.warning("语义召回调用失败 need=%s: %s", view.need_key, exc)
            outcome.error_code = "llm_unavailable"
            break
        outcome.calls += 1
        cost.add_llm(prompt_chars=prompt_chars, response_chars=len(str(payload)))
        if not isinstance(payload, Mapping) or (
            {str(key) for key in payload} - set(RECALL_RESPONSE_KEYS)
        ):
            outcome.error_code = "llm_invalid_response"
            break
        hits = payload.get("hits")
        if not isinstance(hits, list):
            outcome.error_code = "llm_invalid_response"
            break
        allowed = {ref.line_id for ref in window_lines}
        for hit in hits:
            if not isinstance(hit, Mapping):
                continue
            if {str(key) for key in hit} - set(RECALL_HIT_KEYS):
                outcome.notes.append("hit_unknown_keys")
                continue
            line_id = str(hit.get("line_id") or "")
            if line_id not in allowed:
                outcome.unknown_line_ids += 1
                continue
            ref = index[line_id]
            if all(existing.line_id != ref.line_id for existing in outcome.refs):
                outcome.refs.append(ref)
                outcome.line_windows[ref.line_id] = (int(start), int(end))
        outcome.windows_done += 1
    if outcome.error_code is None and outcome.windows_done < outcome.windows_total:
        outcome.error_code = "window_incomplete"
    return outcome.refs, outcome


def _canonical_json(payload: Any) -> str:
    import json  # noqa: PLC0415

    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# ============================================================================
# ⑤ 定向区域（区域计划 + 裁剪 + VLM）
# ============================================================================


def plan_regions(
    page_no: int,
    boxes: Sequence[vision.Box],
    *,
    anchors: Sequence[vision.Box] = (),
    page_width: float | None = None,
    page_height: float | None = None,
) -> vision.RegionPlan:
    """区域计划：y 排序 + 间隙合并（≤ ``MERGE_GAP_RATIO × 页高``）+ 条数/面积收敛（记账）。"""

    height = float(page_height) if page_height else 0.0
    gap = MERGE_GAP_RATIO * height
    merged, merges = vision.merge_boxes_by_gap(list(boxes), gap=gap)
    area = (float(page_width) * height) if (page_width and height) else None
    plan = vision.converge_regions(
        page_no,
        merged,
        anchors=list(anchors),
        page_area=area,
        max_regions=MAX_REGIONS_PER_PAGE,
        max_area_ratio=MAX_REGION_AREA_RATIO,
    )
    if not merges and not plan.truncated:
        return plan
    return vision.RegionPlan(
        page_no=plan.page_no,
        regions=plan.regions,
        anchors=plan.anchors,
        truncated=plan.truncated,
        merges=merges,
        area_ratio=plan.area_ratio,
        notes=plan.notes,
    )


@dataclass(frozen=True)
class RegionEvidence:
    """一段由 VLM **逐字转写**的区域证据（写 span 用；没 hint ⇒ bbox 全 NULL）。"""

    page_no: int
    field_key: str
    text: str
    bbox: vision.Box | None = None
    bbox_source: str | None = None


@dataclass
class RegionOutcome:
    evidence: list[RegionEvidence] = field(default_factory=list)
    plans: list[vision.RegionPlan] = field(default_factory=list)
    pages_read: list[int] = field(default_factory=list)
    error_code: str | None = None
    notes: list[str] = field(default_factory=list)


def _page_unit_scale(page: Any) -> tuple[float, str]:
    """页单位 → 像素的换算因子（``pdf_points`` ⇒ ``dpi/72``；其它 ⇒ 1.0）。"""

    quality = getattr(page, "quality", None)
    quality = quality if isinstance(quality, Mapping) else {}
    unit = str(quality.get("unit") or "")
    if unit == UNIT_PDF_POINTS:
        dpi = quality.get("dpi")
        try:
            dpi_value = int(dpi) if dpi else DEFAULT_PAGE_DPI
        except (TypeError, ValueError):  # pragma: no cover
            dpi_value = DEFAULT_PAGE_DPI
        return float(dpi_value) / 72.0, unit
    if unit in (UNIT_IMAGE_PIXELS, UNIT_NONE):
        return 1.0, unit
    render_kind = str(getattr(page, "render_kind", "") or "")
    if render_kind == "raster":
        return float(DEFAULT_PAGE_DPI) / 72.0, "unknown"
    return 1.0, "unknown"


def read_regions(
    llm: Any,
    *,
    document: Any,
    view: NeedView,
    pages_by_no: Mapping[int, DocumentPage],
    anchor_boxes: Mapping[int, Sequence[vision.Box]],
    quality: gate.QualityGateResult | None,
    cost: CostLedger,
    prompts: Mapping[str, str] | None = None,
    low_confidence_boxes: Mapping[int, Sequence[vision.Box]] | None = None,
    max_regions: int | None = None,
) -> RegionOutcome:
    """⑤ 高分辨率区域 VLM：区域来源 = ``reread_pages()`` ∪ ①②③④ 命中 bbox ∪ ``token_gaps`` ∪ 低置信 span。

    **几何缺失 ⇒ 记 ``geometry_unavailable``**（该页交给 ⑥ 或升级），绝不猜框。
    """

    cost.enter(LAYER_REGION)
    outcome = RegionOutcome()
    low_confidence_boxes = low_confidence_boxes or {}
    pages_from_quality: set[int] = set()
    if quality is not None:
        pages_from_quality |= {int(no) for no in quality.reread_pages()}
        pages_from_quality |= {int(gap.page) for gap in quality.token_gaps if gap.page}
    candidate_pages = sorted(
        {
            *pages_from_quality,
            *anchor_boxes.keys(),
            *low_confidence_boxes.keys(),
        }
    )
    geometry_pages = sorted({*anchor_boxes.keys(), *low_confidence_boxes.keys()})
    pdf_path = str(getattr(document, "file_path", "") or "")
    import os  # noqa: PLC0415

    pdf_ok = bool(pdf_path) and os.path.exists(pdf_path) and pdf_path.lower().endswith(".pdf")
    image_pages = {
        int(no)
        for no, page in pages_by_no.items()
        if str(getattr(page, "render_kind", "") or "") in gate.IMAGE_RENDER_KINDS
    }

    def _targetable(page_no: int) -> bool:
        page = pages_by_no.get(int(page_no))
        if page is None:
            return False
        if vision.page_image_path(page) is not None:
            return True
        return pdf_ok

    # 只有**内容只存在于像素里**的页（图页）才因为"定位不到"升级：文本页交给 ⑥
    missing = [
        no for no in candidate_pages if no not in geometry_pages and no in image_pages
    ]
    if missing:
        outcome.notes.append(f"geometry_unavailable:{','.join(str(no) for no in missing)}")
        cost.escalate("geometry_unavailable")
    for page_no in geometry_pages:
        page = pages_by_no.get(int(page_no))
        if page is None:
            continue
        if not _targetable(int(page_no)):
            if int(page_no) in image_pages:
                # 图页却既没有可解析的页图、也没有可渲染的 PDF ⇒ 内容不可恢复（R3/E4.5）
                outcome.notes.append(f"region_unavailable:{page_no}")
                cost.escalate("geometry_unavailable")
            continue
        width = getattr(page, "width", None)
        height = getattr(page, "height", None)
        boxes = [*anchor_boxes.get(int(page_no), ()), *low_confidence_boxes.get(int(page_no), ())]
        plan = plan_regions(
            int(page_no),
            boxes,
            anchors=anchor_boxes.get(int(page_no), ()),
            page_width=width,
            page_height=height,
        )
        outcome.plans.append(plan)
        if not plan.regions:
            continue
        for region in plan.regions:
            if max_regions is not None and len(outcome.pages_read) >= max_regions:
                outcome.error_code = "budget_exhausted"
                outcome.notes.append("budget_exhausted")
                cost.escalate("budget_exhausted")
                break
            clip = vision.expand_box(
                region, margin_ratio=REGION_MARGIN_RATIO, page_width=width, page_height=height
            )
            rendered = _render_clip(
                page=page, pdf_path=pdf_path, clip=clip, page_width=width, page_height=height
            )
            if rendered is None:
                outcome.notes.append(f"region_unavailable:{page_no}")
                cost.escalate("geometry_unavailable")
                continue
            cost.read_page(int(page_no))
            result = vision.read_region(
                llm, need=view.need, region=rendered, prompts=prompts
            )
            cost.add_vlm(result)
            if result.error_code:
                outcome.error_code = result.error_code
                cost.escalate("provider_failure")
                continue
            if not result.found:
                outcome.notes.append(f"region_found_false:{page_no}")
                outcome.pages_read.append(int(page_no))
                continue
            hint = vision.map_hint_to_page(result.bbox_hint, rendered)
            outcome.evidence.append(
                RegionEvidence(
                    page_no=int(page_no),
                    field_key=view.primary_field,
                    text=str(result.text),
                    bbox=hint,
                    bbox_source=("vlm_estimate" if hint is not None else None),
                )
            )
            outcome.pages_read.append(int(page_no))
    return outcome

def _render_clip(
    *,
    page: Any,
    pdf_path: str,
    clip: vision.Box,
    page_width: float | None,
    page_height: float | None,
) -> vision.RenderedRegion | None:
    """页图优先（PIL crop）→ PDF clip（``dpi=300``）兜底。"""

    import os  # noqa: PLC0415

    image_path = vision.page_image_path(page)
    if image_path is not None:
        scale, unit = _page_unit_scale(page)
        cropped = vision.crop_page_image(
            image_path, clip, scale=scale, page_width=page_width, page_height=page_height
        )
        if cropped is not None:
            data, width, height, actual = cropped
            return vision.RenderedRegion(
                page_no=int(getattr(page, "page_no", 0) or 0),
                image_bytes=data,
                pixel_width=int(width),
                pixel_height=int(height),
                clip=actual,
                scale=scale,
                dpi=vision.REGION_DPI,
                page_width=page_width,
                page_height=page_height,
                coord_space=str(getattr(page, "coord_space", "absolute") or "absolute"),
                source=f"page_image:{unit}",
            )
    if pdf_path and os.path.exists(pdf_path) and pdf_path.lower().endswith(".pdf"):
        return vision.render_page_region(pdf_path, int(page.page_no), clip, dpi=vision.REGION_DPI)
    return None


# ============================================================================
# 写路径（唯一：候选 + L5 的新 span；**绝不碰旧列**）
# ============================================================================


def persist_evidence_items(
    db: Any,
    *,
    document: Any,
    revision: Any,
    run: OcrRun,
    items: Sequence[EvidenceItem],
    need_id: uuid.UUID | None = None,
) -> list[FactCandidate]:
    """落候选（``(tenant, run, fingerprint)`` 幂等；``confidence`` 永远 NULL，**不编造**）。"""

    known = {
        str(row)
        for row in db.execute(
            select(FactCandidate.candidate_fingerprint).where(
                FactCandidate.tenant_id == document.tenant_id,
                FactCandidate.ocr_run_id == run.id,
            )
        ).scalars()
    }
    created: list[FactCandidate] = []
    for item in items:
        # 与 ``persist_candidates`` **同口径**的入参校验（两条写路径不得漂移）
        if item.origin not in CANDIDATE_ORIGINS:
            raise ValueError(f"非法候选来源: {item.origin!r}")
        if item.fact_type is not None and item.fact_type not in FACT_TYPES:
            raise ValueError(f"非法 fact_type: {item.fact_type!r}")
        if item.status != STATUS_PRESENT or not str(item.raw_text or "").strip():
            continue
        fingerprint = candidate_fingerprint(
            field_key=item.field_key,
            page_no=item.page_no,
            sheet_name=item.sheet_name,
            raw_text=item.raw_text,
            normalized_value=item.normalized_value,
            status=item.status,
        )
        if fingerprint in known:
            continue
        row = FactCandidate(
            tenant_id=document.tenant_id,
            document_id=document.id,
            revision_id=revision.id,
            ocr_run_id=run.id,
            need_id=need_id,
            field_key=item.field_key,
            fact_type=item.fact_type,
            raw_text=item.raw_text,
            normalized_value=item.normalized_value,
            normalization=dict(item.normalization or {}),
            status=item.status,
            confidence=None,
            currency=item.currency,
            unit=item.unit,
            page_no=item.page_no,
            sheet_name=item.sheet_name,
            source_span_ids=[str(span_id) for span_id in item.source_span_ids],
            origin=item.origin,
            candidate_fingerprint=fingerprint,
        )
        db.add(row)
        known.add(fingerprint)
        created.append(row)
    db.flush()
    return created


def next_ordinal_offset(db: Any, *, revision: Any, page_no: int) -> int:
    """该页下一个可用 ordinal（span 指纹是**修订级**的 ⇒ 新 run 必须偏移，Q4b③）。"""

    current = db.execute(
        select(func.max(EvidenceSpan.ordinal)).where(
            EvidenceSpan.tenant_id == revision.tenant_id,
            EvidenceSpan.revision_id == revision.id,
            EvidenceSpan.page_no == int(page_no),
        )
    ).scalar()
    # 注意 ``ordinal == 0`` 是合法值：不能用 ``current or -1``（0 会被当假值 ⇒ 偏移失效）
    return 0 if current is None else int(current) + 1


def persist_region_spans(
    db: Any,
    *,
    revision: Any,
    pages_by_no: Mapping[int, DocumentPage],
    run: OcrRun,
    evidence: Sequence[RegionEvidence],
) -> dict[int, list[EvidenceSpan]]:
    """把 VLM 逐字转写落成**新 span**（按页偏移 ordinal；没 hint ⇒ bbox 全 NULL）。"""

    created: dict[int, list[EvidenceSpan]] = {}
    for page_no in sorted({int(item.page_no) for item in evidence}):
        page = pages_by_no.get(page_no)
        if page is None:
            continue
        offset = next_ordinal_offset(db, revision=revision, page_no=page_no)
        lines = []
        for item in [row for row in evidence if int(row.page_no) == page_no]:
            box = item.bbox
            lines.append(
                {
                    "text": item.text,
                    "bbox": None if box is None else box.as_list(),
                    "bbox_source": item.bbox_source,
                    "confidence": None,
                }
            )
        material = ingest.PageMaterial(
            page_no=page_no,
            render_kind=str(getattr(page, "render_kind", "text_layer") or "text_layer"),
            coord_space=str(getattr(page, "coord_space", "absolute") or "absolute"),
            unit=str(
                ((getattr(page, "quality", None) or {}) if isinstance(getattr(page, "quality", None), Mapping) else {}).get("unit")
                or UNIT_NONE
            ),
            width=getattr(page, "width", None),
            height=getattr(page, "height", None),
            lines=lines,
        )
        bucket = ingest.persist_spans(
            db,
            revision=revision,
            pages_by_no={page_no: page},
            run=run,
            materials=[material],
            ordinal_offset=offset,
        )
        created[page_no] = list(bucket.get(page_no) or [])
    return created


# ============================================================================
# 穷尽证明（Q6）
# ============================================================================


def runs_of_revision(db: Any, revision: Any) -> list[OcrRun]:
    """该修订的全部 run，**按时间序**（新 → 旧）。

    ``created_at`` 在同一事务里会被 PostgreSQL 打平成同一个 ``now()`` ⇒ 只用它排不出
    先后（``uuid4`` 是随机的，用 ``id`` 兜底等于随机序）。``attempt`` 是同一
    ``(revision, run_kind, tenant)`` 内的自增序号（``claim_run`` 的算法）⇒ 用它做
    同打平下的时间序兜底，最后才用 ``id`` 保证确定性。
    """

    return list(
        db.execute(
            select(OcrRun)
            .where(
                OcrRun.tenant_id == revision.tenant_id,
                OcrRun.revision_id == revision.id,
            )
            .order_by(OcrRun.created_at.desc(), OcrRun.attempt.desc(), OcrRun.id.desc())
        ).scalars()
    )


def base_run(db: Any, revision: Any) -> OcrRun | None:
    """该修订的**基线 run**：最新的非定向重读 run（质量门的落点）。

    为什么不能直接用 ``latest_run``：定向重读也会发 run（且往往是最新的一条），
    它**没有** ``stats.quality``（门只跑在基础抽取上）⇒ 用 ``latest_run`` 取质量
    会把"刚重读过"误判成"没跑过门"，于是所有证据都不可接受。
    """

    rows = runs_of_revision(db, revision)
    for row in rows:
        if str(row.run_kind or "") != RUN_KIND_TARGETED:
            return row
    return rows[0] if rows else None


def quality_run(db: Any, revision: Any) -> OcrRun | None:
    """**质量基线 run** = :func:`base_run`（最新**非定向重读** run）**且**它带 ``stats.quality``。

    两条都必要：

    - 定向重读 run 永远没有 ``stats.quality``（门只跑在基础抽取上）⇒ 字面取"最新 run"
      会把"刚重读过"误判成"没跑过门"；
    - 反过来，**不许**往前找更老的、带 quality 的 run：更新的基线 run 若没跑门（或失败），
      "最新基线没查过"就必须如实报"没查过"（R2：宁可"没查过"也不伪造"没有"）。
    """

    row = base_run(db, revision)
    if row is None:
        return None
    stats = row.stats if isinstance(row.stats, Mapping) else {}
    if isinstance(stats.get(gate.QUALITY_STATS_KEY), Mapping):
        return row
    return None


def _current_revision(db: Any, document: Any) -> DocumentRevision | None:
    return db.execute(
        select(DocumentRevision)
        .where(
            DocumentRevision.tenant_id == document.tenant_id,
            DocumentRevision.document_id == document.id,
        )
        .order_by(DocumentRevision.revision_no.desc(), DocumentRevision.created_at.desc())
        .limit(1)
    ).scalars().first()


def exhaustive_proof(
    db: Any,
    *,
    need: Any,
    documents: Sequence[Any],
    coverage: RetrievalCoverage | None = None,
) -> ExhaustiveProof:
    """穷尽证明：``exhaustive ⇔ 六个布尔全真``（**缺一面就 not_found，绝不 absent**）。

    ③④ 的输入是"本次检索实际读到哪"（DB 里没有这个事实）⇒ ``coverage=None`` 时两键为
    ``False``（保守：**不知道 = 没查过**）。``searched_rows`` 是"实际检索过的证据条数"，
    ``classify_outcome`` 还要求它 ``> 0``——这就是"没有 JSON key ≠ 票面不存在"的代码形态。
    """

    detail: dict[str, Any] = {"documents": []}
    quality_ok = True
    pages_ok = True
    runtime_ok = True
    residual_ok = True
    for document in documents:
        entry: dict[str, Any] = {"document_id": str(getattr(document, "id", ""))}
        revision = _current_revision(db, document)
        if revision is None:
            entry["revision"] = None
            quality_ok = pages_ok = residual_ok = False
            detail["documents"].append(entry)
            continue
        entry["revision_id"] = str(revision.id)
        entry["page_count"] = int(getattr(revision, "page_count", 0) or 0)
        run = quality_run(db, revision)
        entry["run_id"] = None if run is None else str(run.id)
        entry["run_status"] = None if run is None else str(run.status)
        # ① 判据落在**质量基线 run**上（最新带 stats.quality 的 run）：定向重读没有
        # stats.quality，若按字面取"最新 run"，重读一次之后永远不可能穷尽/absent
        entry["quality_run_kind"] = None if run is None else str(run.run_kind)
        quality = quality_result_from_stats(None if run is None else run.stats)
        entry["gate_ran"] = None if quality is None else bool(quality.gate_ran)
        entry["incomplete_reasons"] = (
            [] if quality is None else list(quality.incomplete_reasons)
        )
        if quality is None or not quality.gate_ran:
            quality_ok = False
        if run is None or str(run.status) not in ("done", "partial"):
            runtime_ok = False
        pages = list(
            db.execute(
                select(DocumentPage.page_no)
                .where(
                    DocumentPage.tenant_id == document.tenant_id,
                    DocumentPage.revision_id == revision.id,
                )
                .order_by(DocumentPage.page_no)
            ).scalars()
        )
        expected = int(getattr(revision, "page_count", 0) or 0)
        entry["pages"] = [int(no) for no in pages]
        if expected < 1 or len(set(int(no) for no in pages)) != expected:
            pages_ok = False
        residual = db.execute(
            select(func.count(FactCandidate.id)).where(
                FactCandidate.tenant_id == document.tenant_id,
                FactCandidate.revision_id == revision.id,
                FactCandidate.status.in_(RESIDUAL_STATUSES),
            )
        ).scalar()
        residual_codes = (
            []
            if quality is None
            else [item.code for item in quality.anomalies if item.code in RESIDUAL_ANOMALY_CODES]
        )
        entry["residual_candidates"] = int(residual or 0)
        entry["residual_codes"] = residual_codes
        if int(residual or 0) > 0 or residual_codes:
            residual_ok = False
        detail["documents"].append(entry)
    if not documents:  # pragma: no cover - 任务无文档时调用方已跳过
        quality_ok = pages_ok = runtime_ok = residual_ok = False
    coverage_stats = None if coverage is None else coverage.as_stats()
    if coverage_stats is not None:
        detail["coverage"] = coverage_stats
        if coverage.faults:
            runtime_ok = False
    detail["need_key"] = str(getattr(need, "need_key", "") or "")
    return ExhaustiveProof(
        quality_stats_present=quality_ok,
        page_rows_complete=pages_ok,
        local_cover_complete=bool(coverage is not None and coverage.local_complete),
        page_read_complete=bool(coverage is not None and coverage.read_complete),
        no_runtime_faults=runtime_ok,
        no_residual_flags=residual_ok,
        detail=detail,
        searched_rows=int(0 if coverage is None else coverage.searched_rows),
        searched_scope=tuple([] if coverage is None else coverage.searched_scope),
    )


# ============================================================================
# 预算（三层：页 / 单 need 调用 / 单任务调用；超限 ⇒ escalated，绝不降级成"没找到"）
# ============================================================================


@dataclass(frozen=True)
class Budget:
    """一次检索的预算上限（``high`` 风险只放大它，**不改判据**——Q2）。"""

    max_pages: int
    max_calls: int
    task_calls_left: int | None = None

    def calls_left(self, cost: CostLedger) -> int:
        left = int(self.max_calls) - (int(cost.llm_calls) + int(cost.vlm_calls))
        if self.task_calls_left is not None:
            left = min(left, int(self.task_calls_left))
        return max(0, left)

    def pages_left(self, cost: CostLedger) -> int:
        return max(0, int(self.max_pages) - len(cost.pages_read))

    def as_stats(self) -> dict[str, Any]:
        return {
            "max_pages": int(self.max_pages),
            "max_calls": int(self.max_calls),
            "task_calls_left": (
                None if self.task_calls_left is None else int(self.task_calls_left)
            ),
        }


def budget_for(
    view: NeedView,
    knobs: Mapping[str, Any],
    *,
    task_calls_left: int | None = None,
) -> Budget:
    """按 need 风险等级放大预算（``high`` ×2；判据不变）。"""

    factor = HIGH_RISK_BUDGET_FACTOR if view.risk_level == "high" else 1
    return Budget(
        max_pages=int(knobs[MAX_PAGES_PER_NEED_KNOB]) * factor,
        max_calls=int(knobs[MAX_LLM_CALLS_PER_NEED_KNOB]) * factor,
        task_calls_left=None if task_calls_left is None else int(task_calls_left),
    )


# ============================================================================
# 一次 (need × 文档) 的检索：七层顺序 + 停止条件
# ============================================================================


def _acceptable(item: EvidenceItem, *, quality: gate.QualityGateResult | None) -> bool:
    return not acceptance_reasons(
        status=item.status,
        value=item.normalized_value,
        normalization=item.normalization,
        origin=item.origin,
        gate_codes=gate_blocking_for(quality, field_key=item.field_key, page_no=item.page_no),
        gate_ran=quality is not None,
    )


def _acceptable_all(
    items: Sequence[EvidenceItem], *, quality: gate.QualityGateResult | None
) -> list[EvidenceItem]:
    return [item for item in items if _acceptable(item, quality=quality)]


def _recall_pages(
    *,
    lines_by_page: Mapping[int, Sequence[LineRef]],
    matched: Sequence[LineRef],
    budget_pages: int,
) -> tuple[list[int], int]:
    """③ 的页序：先"② 有命中的页"，再其余页；返回 ``(选用页, 因预算未选的页数)``。"""

    preferred: list[int] = []
    for ref in matched:
        if int(ref.page_no) not in preferred:
            preferred.append(int(ref.page_no))
    rest = [int(no) for no in sorted(lines_by_page) if int(no) not in preferred]
    ordered = [*preferred, *rest]
    selected = ordered[: max(0, int(budget_pages))]
    return selected, max(0, len(ordered) - len(selected))


def _local_complete(
    *,
    lines_by_page: Mapping[int, Sequence[LineRef]],
    pages_by_no: Mapping[int, DocumentPage],
    scan_complete: bool,
) -> bool:
    """③ 的覆盖事实：全部页行扫完 ∧ 每页要么有本地行、要么是可解析的图页。"""

    if not scan_complete:
        return False
    for page_no, page in pages_by_no.items():
        if lines_by_page.get(int(page_no)):
            continue
        kind = str(getattr(page, "render_kind", "") or "")
        if kind in gate.IMAGE_RENDER_KINDS and vision.page_image_path(page) is not None:
            continue
        return False
    return True


def _read_complete(
    coverage: RetrievalCoverage, pages_by_no: Mapping[int, DocumentPage]
) -> bool:
    """④ 的覆盖事实：文本页由 ⑥ 读完，图页必须由 ⑤ 真的读过像素。"""

    if not pages_by_no:
        return False
    for page_no, page in pages_by_no.items():
        kind = str(getattr(page, "render_kind", "") or "")
        if kind in gate.IMAGE_RENDER_KINDS:
            if int(page_no) not in coverage.region_pages:
                return False
        elif int(page_no) not in coverage.read_pages:
            return False
    return True


def _field_in_scope(field_key: Any, view: NeedView) -> bool:
    """字段键是否落在本 need 的检索面里（声明字段 ∪ 本体规范名 ∪ 别名）。"""

    folded = gate.normalize_for_compare(field_key)
    if not folded:
        return False
    return folded in set(view.terms)


def _residual_field_rows(db: Any, *, document: Any, revision: Any, view: NeedView) -> int:
    """本 need 检索面上的**残留候选**（``truncated``/``unprocessed``/``illegible``）条数。"""

    terms = set(view.terms)
    if not terms:
        return 0
    rows = db.execute(
        select(FactCandidate.field_key).where(
            FactCandidate.tenant_id == document.tenant_id,
            FactCandidate.revision_id == revision.id,
            FactCandidate.status.in_(list(RESIDUAL_STATUSES)),
        )
    ).scalars()
    return sum(1 for field_key in rows if gate.normalize_for_compare(field_key) in terms)


def residual_escalations(
    db: Any,
    *,
    document: Any,
    revision: Any,
    view: NeedView,
    quality: gate.QualityGateResult | None,
    searched_pages: Sequence[int] = (),
) -> list[str]:
    """层穷尽后仍有**该槽的**门冲突 / 残留 ⇒ 升级码（六值闭集里的两个生产者）。

    - ``conflict_unresolved``：门报同字段多页/同页异值（证据在手上、只是互相矛盾）；
    - ``illegible_unrecoverable``：该槽有 ``truncated``/``unprocessed``/``illegible`` 残留
      候选，或该槽相关的门码是这三态。

    两者都只按**本 need 的检索面**取（不把别的字段的问题算到这条 need 头上）。
    """

    reasons: list[str] = []
    if quality is not None:
        if any(_field_in_scope(conflict.field_key, view) for conflict in quality.conflicts):
            reasons.append("conflict_unresolved")
        pages = {int(no) for no in searched_pages}
        for anomaly in quality.anomalies:
            if anomaly.code not in RESIDUAL_ANOMALY_CODES:
                continue
            detail = anomaly.detail or {}
            if _field_in_scope(detail.get("field_key"), view) or (
                anomaly.page is not None and int(anomaly.page) in pages
            ):
                reasons.append("illegible_unrecoverable")
                break
    if _residual_field_rows(db, document=document, revision=revision, view=view):
        reasons.append("illegible_unrecoverable")
    return reasons


def _page_text(lines_by_page: Mapping[int, Sequence[LineRef]], page_no: int) -> str:
    """页文本 = 该页的 span 行按 ``ordinal`` 拼接（与投影页文本同形态）。"""

    refs = sorted(
        lines_by_page.get(int(page_no)) or [], key=lambda ref: (ref.ordinal, ref.line_id)
    )
    return "\n".join(ref.text for ref in refs)


@dataclass
class NeedOutcome:
    """一次 ``(need, document)`` 检索的完整结果（**纯数据**：状态/层/成本/覆盖/穷尽）。"""

    need_key: str
    need_id: uuid.UUID | None
    document_id: uuid.UUID | None
    revision_id: uuid.UUID | None
    status: str
    reason: str
    layer: str | None
    accepted: tuple[EvidenceItem, ...]
    items: tuple[EvidenceItem, ...]
    coverage: RetrievalCoverage
    proof: ExhaustiveProof | None
    cost: CostLedger
    escalations: tuple[str, ...]
    budget: Budget | None = None
    run_id: uuid.UUID | None = None
    legacy_skipped: int = 0
    #: **字段级** legacy 命中数（只有它才让这条 need 不许 absent；与全修订计数分开）
    legacy_field_hits: int = 0
    dry_run: bool = False
    notes: tuple[str, ...] = ()
    mode: str = MODE_LIVE

    def as_stats(self) -> dict[str, Any]:
        return {
            "version": RETRIEVER_VERSION,
            "mode": self.mode,
            "dry_run": bool(self.dry_run),
            "need_key": self.need_key,
            "need_id": None if self.need_id is None else str(self.need_id),
            "document_id": None if self.document_id is None else str(self.document_id),
            "revision_id": None if self.revision_id is None else str(self.revision_id),
            "run_id": None if self.run_id is None else str(self.run_id),
            "status": self.status,
            "reason": self.reason,
            "layer": self.layer,
            "accepted": len(self.accepted),
            "items": len(self.items),
            "legacy_skipped": int(self.legacy_skipped),
            "legacy_field_hits": int(self.legacy_field_hits),
            "budget": None if self.budget is None else self.budget.as_stats(),
            "escalation_log": [dict(item) for item in self.cost.escalation_log],
            "coverage": self.coverage.as_stats(),
            "exhaustive": None if self.proof is None else self.proof.as_stats(),
            "cost": self.cost.as_stats(),
            "escalations": list(self.escalations),
            "notes": list(self.notes),
        }


def _region_items(region: RegionOutcome, view: NeedView) -> list[EvidenceItem]:
    """区域 VLM 的逐字转写 → 候选级证据（``bbox_source='vlm_estimate'`` 或 bbox 全 NULL）。"""

    items: list[EvidenceItem] = []
    for evidence in region.evidence:
        split = _split_value(evidence.text, view)
        normalization: dict[str, Any] = {
            "converter": f"{RETRIEVER_VERSION}/split",
            "replayable": True,
            "layer": LAYER_REGION,
            "source": "vlm_reread",
        }
        if split.dropped:
            normalization["dropped"] = [dict(item) for item in split.dropped]
        items.append(
            EvidenceItem(
                field_key=evidence.field_key,
                raw_text=str(evidence.text),
                normalized_value=split.value,
                status=STATUS_PRESENT,
                fact_type=view.fact_type,
                currency=split.currency,
                unit=view.unit,
                page_no=int(evidence.page_no),
                origin="vision_reread",
                layer=LAYER_REGION,
                bbox=evidence.bbox,
                bbox_source=evidence.bbox_source,
                normalization=normalization,
            )
        )
    return items


def retrieve_for_need(
    db: Any,
    *,
    document: Any,
    revision: Any,
    need: Any,
    budget: Budget,
    mode: str = MODE_LIVE,
    llm: Any = None,
    prompts: Mapping[str, str] | None = None,
    dry_run: bool | None = None,
    flags_snapshot: Mapping[str, Any] | None = None,
) -> NeedOutcome:
    """七层顺序检索；**产出可接受证据才停**（否则继续升级；预算/供应商问题 ⇒ escalated）。"""

    started = time.perf_counter()
    shadow = (mode == MODE_SHADOW) if dry_run is None else bool(dry_run)
    view = view_of(need)
    cost = CostLedger()
    coverage = RetrievalCoverage()
    notes: list[str] = []
    pages_by_no = {
        int(page.page_no): page
        for page in db.execute(
            select(DocumentPage)
            .where(
                DocumentPage.tenant_id == revision.tenant_id,
                DocumentPage.revision_id == revision.id,
            )
            .order_by(DocumentPage.page_no)
        ).scalars()
    }
    coverage.expected_pages = set(pages_by_no)
    if not pages_by_no:
        notes.append("no_pages")
    lines_by_page = load_lines(db, revision)
    latest = quality_run(db, revision)
    quality = quality_result_from_stats(None if latest is None else latest.stats)

    items: list[EvidenceItem] = []
    accepted: list[EvidenceItem] = []
    anchors: list[LineRef] = []
    matched: list[LineRef] = []
    region = RegionOutcome()
    legacy_skipped = 0

    # ---- ① 精确/别名/规范字段（零 LLM / 零写） ----
    l1_items, rejections, legacy_skipped, legacy_field_hits = _layer_exact(
        db, document=document, revision=revision, view=view, quality=quality, cost=cost
    )
    items.extend(l1_items)
    accepted = _acceptable_all(l1_items, quality=quality)
    if rejections and not accepted:
        notes.extend(f"l1_reject:{code}" for code in sorted(set(rejections)))
    anchors.extend(
        LineRef(
            line_id=f"p{item.page_no}l{item.span_ordinal}",
            page_no=int(item.page_no or 0),
            ordinal=int(item.span_ordinal or 0),
            text=item.raw_text,
            span_ids=tuple(item.source_span_ids),
            box=item.bbox,
        )
        for item in l1_items
        if item.page_no is not None
    )

    # ---- ② 原文关键词与表格结构（零 LLM） ----
    if not accepted:
        l2_items, matched = _layer_keyword(lines_by_page, view=view, cost=cost)
        coverage.local_pages |= {int(no) for no in lines_by_page}
        items.extend(l2_items)
        accepted = _acceptable_all(l2_items, quality=quality)
        anchors.extend(matched)
    coverage.local_complete = _local_complete(
        lines_by_page=lines_by_page,
        pages_by_no=pages_by_no,
        scan_complete=bool(coverage.local_pages),
    )

    llm_missing = llm is None
    if llm_missing:
        # 没接线**不是**供应商故障：如实标注"这一层没跑"，不许伪装成 provider_failure
        notes.append("client_unavailable")
        coverage.faults = (*coverage.faults, "client_unavailable")

    # ---- ③ 语义召回（LLM **只许选行**；值逐字来自被选中的行） ----
    if not accepted:
        if not view.allows_semantic_recall():
            notes.append("semantic:query_source_not_llm")
        elif llm_missing:
            notes.append("semantic:client_unavailable")
        else:
            selected, skipped = _recall_pages(
                lines_by_page=lines_by_page,
                matched=matched,
                budget_pages=budget.pages_left(cost),
            )
            if skipped:
                notes.append(f"semantic:pages_skipped={skipped}")
            if shadow:
                notes.append(f"dry_run:semantic:pages={len(selected)}")
            else:
                refs, recall = recall_lines(
                    llm,
                    view=view,
                    lines_by_page=lines_by_page,
                    pages=selected,
                    cost=cost,
                    prompts=prompts,
                    max_calls=budget.calls_left(cost),
                )
                coverage.windows_total += recall.windows_total
                coverage.windows_done += recall.windows_done
                notes.extend(f"semantic:{note}" for note in recall.notes)
                if recall.unknown_line_ids:
                    notes.append(f"semantic:unknown_line_ids={recall.unknown_line_ids}")
                if "lines_truncated" in recall.notes:
                    notes.append("semantic:lines_truncated")
                if recall.error_code in ("llm_unavailable", "llm_invalid_response"):
                    cost.escalate("provider_failure")
                elif recall.error_code == "budget_exhausted":
                    cost.escalate("budget_exhausted")
                elif recall.error_code == "window_incomplete":
                    cost.escalate("window_incomplete")
                elif recall.error_code == "no_pages":
                    notes.append("semantic:no_pages")
                sem_items: list[EvidenceItem] = []
                for ref in refs:
                    split = _split_value(ref.text, view)
                    if split.empty:
                        continue
                    sem_items.append(
                        _item_from_ref(
                            ref,
                            view,
                            split,
                            layer=LAYER_SEMANTIC,
                            window=recall.line_windows.get(ref.line_id),
                        )
                    )
                    cost.read_page(ref.page_no)
                items.extend(sem_items)
                accepted = _acceptable_all(sem_items, quality=quality)
                anchors.extend(refs)

    # ---- ④ 锚点邻域（零 LLM） ----
    if not accepted and anchors:
        anchor_items = _layer_anchor(
            lines_by_page,
            view=view,
            anchors=anchors,
            cost=cost,
            already={ref.line_id for ref in anchors},
        )
        items.extend(anchor_items)
        accepted = _acceptable_all(anchor_items, quality=quality)

    # ---- ⑤ 高分辨率区域 VLM（定向裁剪；几何缺失记码） ----
    if not accepted and pages_by_no and not llm_missing:
        low_confidence_boxes: dict[int, list[vision.Box]] = {}
        for page_no, refs in lines_by_page.items():
            for ref in refs:
                if ref.low_confidence and ref.box is not None:
                    low_confidence_boxes.setdefault(int(page_no), []).append(ref.box)
        anchor_boxes: dict[int, list[vision.Box]] = {}
        for item in items:
            if item.page_no is not None and item.bbox is not None:
                anchor_boxes.setdefault(int(item.page_no), []).append(item.bbox)
        for ref in [*matched, *anchors]:
            if ref.box is not None:
                anchor_boxes.setdefault(int(ref.page_no), []).append(ref.box)
        if shadow:
            geometry_pages = sorted({*anchor_boxes, *low_confidence_boxes})
            quality_pages = sorted(
                set() if quality is None else {int(no) for no in quality.reread_pages()}
            )
            notes.append(
                "dry_run:regions:pages="
                f"{len(set(geometry_pages) | set(quality_pages))}:geometry={len(geometry_pages)}"
            )
        else:
            region = read_regions(
                llm,
                document=document,
                view=view,
                pages_by_no=pages_by_no,
                anchor_boxes=anchor_boxes,
                quality=quality,
                cost=cost,
                prompts=prompts,
                low_confidence_boxes=low_confidence_boxes,
                max_regions=budget.calls_left(cost),
            )
            coverage.region_pages |= {int(no) for no in region.pages_read}
            notes.extend(f"region:{note}" for note in region.notes)
            if region.error_code == "budget_exhausted":
                cost.escalate("budget_exhausted")
            elif region.error_code:
                cost.escalate("provider_failure")
            region_items = _region_items(region, view)
            items.extend(region_items)
            accepted = _acceptable_all(region_items, quality=quality)

    # ---- ⑥ 逐页全量语义读取（窗口化；窗口没跑完 ⇒ escalated） ----
    if not accepted and pages_by_no:
        if not view.allows_semantic_recall():
            notes.append("page:query_source_not_llm")
        elif llm_missing:
            notes.append("page:client_unavailable")
        else:
            # 文本页必须逐页语义读；图页若 ⑤ 已读过像素，⑥ 不再重复读它的 OCR 文本
            unread = []
            for page_no in sorted(pages_by_no):
                if int(page_no) in coverage.read_pages:
                    continue
                kind = str(getattr(pages_by_no[int(page_no)], "render_kind", "") or "")
                if kind in gate.IMAGE_RENDER_KINDS and int(page_no) in coverage.region_pages:
                    continue
                unread.append(int(page_no))
            selected = unread[: budget.pages_left(cost)]
            if len(selected) < len(unread):
                notes.append(f"page:pages_skipped={len(unread) - len(selected)}")
                if not shadow:
                    cost.escalate("budget_exhausted")
            if shadow:
                planned = sum(
                    len(
                        list(
                            iter_prompt_windows(
                                _page_text(lines_by_page, page_no),
                                PROMPT_WINDOW_LIMIT,
                                PROMPT_WINDOW_OVERLAP,
                            )
                        )
                    )
                    for page_no in selected
                )
                notes.append(f"dry_run:page:pages={len(selected)}:windows={planned}")
            elif not selected:
                notes.append("page:nothing_to_read")
            else:
                refs, recall = recall_lines(
                    llm,
                    view=view,
                    lines_by_page=lines_by_page,
                    pages=selected,
                    cost=cost,
                    prompts=prompts,
                    max_calls=budget.calls_left(cost),
                )
                coverage.windows_total += recall.windows_total
                coverage.windows_done += recall.windows_done
                notes.extend(f"page:{note}" for note in recall.notes)
                if recall.error_code in ("llm_unavailable", "llm_invalid_response"):
                    cost.escalate("provider_failure")
                elif recall.error_code == "budget_exhausted":
                    cost.escalate("budget_exhausted")
                elif recall.error_code == "window_incomplete":
                    cost.escalate("window_incomplete")
                elif recall.error_code == "no_pages":
                    notes.append("page:no_pages")
                line_truncated = "lines_truncated" in recall.notes
                if line_truncated:
                    # 候选行被安全阀截断 ⇒ 尾部**从未进入语义层**：不许算"读过"，更不许 absent
                    notes.append("page:lines_truncated")
                    coverage.notes = (*coverage.notes, "lines_truncated")
                    coverage.faults = (*coverage.faults, "lines_truncated")
                    cost.escalate("window_incomplete")
                elif recall.error_code is None:
                    coverage.read_pages |= {int(no) for no in selected}
                if coverage.windows_done < coverage.windows_total:
                    # 覆盖**后果**码：这一页的窗口没跑完 ⇒ 穷尽判据不许通过（与原因码并存）
                    cost.escalate("window_incomplete")
                page_items: list[EvidenceItem] = []
                for ref in refs:
                    split = _split_value(ref.text, view)
                    if split.empty:
                        continue
                    page_items.append(
                        _item_from_ref(
                            ref,
                            view,
                            split,
                            layer=LAYER_PAGE,
                            window=recall.line_windows.get(ref.line_id),
                        )
                    )
                    cost.read_page(ref.page_no)
                items.extend(page_items)
                accepted = _acceptable_all(page_items, quality=quality)

    # ---- ⑦ 层穷尽后的残留检查（冲突 / 不可辨认 ⇒ 六值闭集里另两个码的生产者） ----
    if not accepted and not shadow:
        for residual_reason in residual_escalations(
            db,
            document=document,
            revision=revision,
            view=view,
            quality=quality,
            searched_pages=coverage.searched_scope,
        ):
            cost.escalate(residual_reason)

    # ---- ⑦ escalated / 结局（**保守方向**：缺一即 not_found） ----
    coverage.searched_rows = int(cost.rows_scanned)
    coverage.faults = tuple(
        dict.fromkeys(
            [
                *coverage.faults,
                *(
                    reason
                    for reason in cost.escalations
                    if reason in ("provider_failure", "budget_exhausted")
                ),
            ]
        )
    )
    coverage.read_complete = _read_complete(coverage, pages_by_no)
    cost.duration_ms = int((time.perf_counter() - started) * 1000)
    proof: ExhaustiveProof | None = None
    if accepted:
        status, reason, layer = STATUS_PRESENT, "accepted", accepted[0].layer
    elif cost.escalations:
        status, reason, layer = STATUS_ESCALATED, cost.escalations[0], LAYER_ESCALATED
    elif shadow:
        status, reason, layer = STATUS_NOT_FOUND, "dry_run", None
    elif "client_unavailable" in coverage.faults:
        # 没接线 ⇒ "没查过"（**不**冒充供应商故障、更不冒充"票面没有"）
        status, reason, layer = STATUS_NOT_FOUND, "client_unavailable", None
    elif not view.terms:
        # 没有任何可对账的检索面（无声明字段、无本体名）⇒ 不知道"找的是什么"就别说"没有"
        status, reason, layer = STATUS_NOT_FOUND, "no_declared_scope", None
    elif legacy_field_hits:
        # 该槽只被 legacy 投影覆盖 ⇒ 没查过（E5.1 登记：legacy.projection_status="not_found"）
        status, reason, layer = STATUS_NOT_FOUND, "legacy_projection_only", None
    else:
        proof = exhaustive_proof(db, need=view.need, documents=[document], coverage=coverage)
        status, reason = classify_outcome(
            proof,
            [],
            allow_absent=(
                view.allows_semantic_recall() and bool(view.terms) and not legacy_field_hits
            ),
        )
        layer = LAYER_ESCALATED if status == STATUS_ESCALATED else None
    outcome = NeedOutcome(
        need_key=view.need_key,
        need_id=view.need_id,
        document_id=getattr(document, "id", None),
        revision_id=getattr(revision, "id", None),
        status=status,
        reason=reason,
        layer=layer,
        accepted=tuple(accepted),
        items=tuple(items),
        coverage=coverage,
        proof=proof,
        cost=cost,
        escalations=tuple(cost.escalations),
        budget=budget,
        legacy_skipped=int(legacy_skipped),
        legacy_field_hits=int(legacy_field_hits),
        dry_run=shadow,
        notes=tuple(notes),
        mode=mode,
    )
    if not shadow:
        run = _persist_need(
            db,
            document=document,
            revision=revision,
            need=need,
            pages_by_no=pages_by_no,
            outcome=outcome,
            region=region,
            flags_snapshot=flags_snapshot,
            budget=budget,
        )
        outcome.run_id = None if run is None else run.id
        if run is not None:
            ingest.finish_run(
                db,
                run,
                status=("partial" if cost.escalations else "done"),
                stats={RETRIEVAL_STATS_KEY: outcome.as_stats()},
            )
    return outcome


def _persist_need(
    db: Any,
    *,
    document: Any,
    revision: Any,
    need: Any,
    pages_by_no: Mapping[int, DocumentPage],
    outcome: NeedOutcome,
    region: RegionOutcome,
    flags_snapshot: Mapping[str, Any] | None,
    budget: Budget,
) -> OcrRun | None:
    """写路径：**新 run + 新候选（+ ⑤ 的新 span）**；没有任何新证据 ⇒ 不开 run。"""

    new_items = [item for item in outcome.items if item.persist]
    did_work = bool(
        outcome.cost.escalations or outcome.cost.llm_calls or outcome.cost.vlm_calls
    )
    if not new_items and not region.evidence and not did_work:
        # 纯确定性层、零新证据、零升级 ⇒ 没有"重读"这回事，不开 run（成本账走 plan rollup）
        return None
    attempt = _next_attempt(db, need=need, document=document, revision=revision)
    parent_run_id = _parent_run_id(db, need=need, document=document, revision=revision)
    page_scope = sorted(
        {
            *outcome.cost.pages_read,
            *(int(item.page_no) for item in new_items if item.page_no is not None),
        }
    )
    run = open_targeted_run(
        db,
        document=document,
        revision=revision,
        need=need,
        attempt=attempt,
        parent_run_id=parent_run_id,
        page_scope=page_scope,
        flags_snapshot=flags_snapshot,
        budget=budget.as_stats(),
    )
    created_spans = persist_region_spans(
        db, revision=revision, pages_by_no=pages_by_no, run=run, evidence=region.evidence
    )
    patched: list[EvidenceItem] = []
    for item in new_items:
        if item.origin != "vision_reread":
            patched.append(item)
            continue
        ids = tuple(
            str(span.id)
            for span in created_spans.get(int(item.page_no or -1), [])
            if str(span.text) == item.raw_text
        )
        patched.append(replace(item, source_span_ids=ids))
    persist_evidence_items(
        db,
        document=document,
        revision=revision,
        run=run,
        items=patched,
        need_id=getattr(need, "id", None),
    )
    return run


# ============================================================================
# 任务级检索（接线入口；shadow 只读 dry-run，off 一次 DB 都不碰）
# ============================================================================


@dataclass
class TaskOutcome:
    """一次任务级检索的结果（每个 need 一本账；rollup 落 ``plan.stats``）。"""

    mode: str
    plan_id: uuid.UUID | None
    needs: tuple[NeedOutcome, ...]
    skipped: str | None = None
    run_ids: tuple[uuid.UUID, ...] = ()
    plan_recorded: bool = False
    duration_ms: int = 0
    #: 是否影子档（**字段而不是现算的 mode 比较**：模式分支只留在两个入口函数里）
    shadow: bool = False

    @property
    def cost(self) -> dict[str, Any]:
        return _sum_costs([outcome.cost for outcome in self.needs])

    def as_stats(self) -> dict[str, Any]:
        return {
            "version": RETRIEVER_VERSION,
            "mode": self.mode,
            "shadow": bool(self.shadow),
            "plan_id": None if self.plan_id is None else str(self.plan_id),
            "skipped": self.skipped,
            "runs": [str(item) for item in self.run_ids],
            "duration_ms": int(self.duration_ms),
            "cost": self.cost,
            "needs": [outcome.as_stats() for outcome in self.needs],
        }


def _sum_costs(ledgers: Sequence[CostLedger]) -> dict[str, Any]:
    """多本账求和（图片口径不可用时如实标 ``unavailable_for_images``）。"""

    total = CostLedger()
    for ledger in ledgers:
        for layer in ledger.layers:
            total.enter(layer)
        total.llm_calls += int(ledger.llm_calls)
        total.vlm_calls += int(ledger.vlm_calls)
        total.images += int(ledger.images)
        total.image_pixels += int(ledger.image_pixels)
        total.pages_read |= set(ledger.pages_read)
        total.rows_scanned += int(ledger.rows_scanned)
        total.prompt_chars += int(ledger.prompt_chars)
        total.response_chars += int(ledger.response_chars)
        total.windows_total += int(ledger.windows_total)
        total.windows_done += int(ledger.windows_done)
        for reason in ledger.escalations:
            total.escalate(reason)
        total.duration_ms += int(ledger.duration_ms)
    payload = total.as_stats()
    payload["needs"] = len(ledgers)
    return payload


def _load_plan(
    db: Any, *, tenant_id: Any, task: Any, plan_result: Any = None
) -> ExtractionPlan | None:
    plan_id = getattr(plan_result, "plan_id", None)
    if plan_id is not None:
        row = db.execute(
            select(ExtractionPlan).where(
                ExtractionPlan.tenant_id == tenant_id, ExtractionPlan.id == plan_id
            )
        ).scalar_one_or_none()
        if row is not None:
            return row
    task_id = getattr(task, "id", None)
    if task_id is None:
        return None
    return db.execute(
        select(ExtractionPlan)
        .where(
            ExtractionPlan.tenant_id == tenant_id,
            ExtractionPlan.review_task_id == task_id,
            ExtractionPlan.schema_version == planner.PLAN_SCHEMA_VERSION,
            ExtractionPlan.planner_version == planner.PLANNER_VERSION,
        )
        .order_by(ExtractionPlan.created_at.desc())
        .limit(1)
    ).scalars().first()


def retrieve_for_task(
    db: Any,
    *,
    tenant_id: Any,
    task: Any,
    documents: Sequence[Any],
    plan_result: Any = None,
    mode: str | None = None,
    llm: Any = None,
    prompts: Mapping[str, str] | None = None,
    budget_knobs: Mapping[str, Any] | None = None,
) -> TaskOutcome | None:
    """任务级入口：对计划里的每个 open need × 每份文档检索一次。

    - ``off`` ⇒ **返回 ``None`` 且一次 DB 都不碰**（零读零写零 LLM）；
    - ``shadow`` ⇒ 只读 L1–L4 dry-run（零 run / 零候选 / 零 LLM / 零 VLM），
      只把"将读的页/区域/预估成本"并入 ``plan.stats["retrieval"]``（Q9）；
    - ``live`` ⇒ 真检索 + 真重读（新 run + 新候选，绝不覆盖旧证据）。
    """

    started = time.perf_counter()
    resolved = (
        mode
        if mode is not None
        else resolve_retriever_mode(getattr(task, "feature_flags_snapshot", None))
    )
    if resolved == MODE_OFF:
        return None
    knobs = dict(budget_knobs or load_budget(db, tenant_id))
    shadow = resolved == MODE_SHADOW
    plan = _load_plan(db, tenant_id=tenant_id, task=task, plan_result=plan_result)
    if plan is None:
        return TaskOutcome(mode=resolved, plan_id=None, needs=(), skipped="no_plan")
    needs = list(
        db.execute(
            select(ExtractionNeed)
            .where(
                ExtractionNeed.tenant_id == tenant_id,
                ExtractionNeed.plan_id == plan.id,
                ExtractionNeed.status.notin_(list(planner.TERMINAL_NEED_STATUSES)),
            )
            .order_by(ExtractionNeed.need_key.asc())
        ).scalars()
    )
    if not needs:
        return TaskOutcome(mode=resolved, plan_id=plan.id, needs=(), skipped="no_open_needs")
    flags_snapshot = getattr(task, "feature_flags_snapshot", None)
    outcomes: list[NeedOutcome] = []
    run_ids: list[uuid.UUID] = []
    used_calls = 0
    for document in documents:
        # 防御：只处理本租户的文档（调用方传错文档时不得跨租户写证据行）
        if getattr(document, "tenant_id", None) != tenant_id:
            continue
        revision = _current_revision(db, document)
        if revision is None:
            continue
        for need in needs:
            view = view_of(need)
            budget = budget_for(
                view,
                knobs,
                task_calls_left=max(0, int(knobs[MAX_CALLS_PER_TASK_KNOB]) - int(used_calls)),
            )
            outcome = retrieve_for_need(
                db,
                document=document,
                revision=revision,
                need=need,
                budget=budget,
                mode=resolved,
                llm=llm,
                prompts=prompts,
                dry_run=shadow,
                flags_snapshot=flags_snapshot,
            )
            used_calls += int(outcome.cost.llm_calls) + int(outcome.cost.vlm_calls)
            if outcome.run_id is not None:
                run_ids.append(outcome.run_id)
            outcomes.append(outcome)
    task_outcome = TaskOutcome(
        mode=resolved,
        plan_id=plan.id,
        needs=tuple(outcomes),
        skipped=None,
        run_ids=tuple(run_ids),
        duration_ms=int((time.perf_counter() - started) * 1000),
        shadow=shadow,
    )
    _record_plan_rollup(db, plan, task_outcome)
    task_outcome.plan_recorded = True
    return task_outcome


def _record_plan_rollup(db: Any, plan: ExtractionPlan, outcome: TaskOutcome) -> None:
    """把任务级检索账并入 ``plan.stats["retrieval"]``（重规划覆盖可接受；Q2b/R7）。"""

    stats = dict(plan.stats or {})
    stats[RETRIEVAL_STATS_KEY] = outcome.as_stats()
    plan.stats = stats
    db.flush()


__all__ = [
    "ACCEPT_REJECT_CODES",
    "Budget",
    "ANCHOR_NEIGHBOUR_LINES",
    "BUDGET_BOUNDS",
    "BUDGET_CONFIG_KEY",
    "BUDGET_DEFAULTS",
    "CHARS_PER_TOKEN",
    "COST_KEYS",
    "ESCALATION_REASONS",
    "EXHAUSTIVE_KEYS",
    "HIGH_RISK_BUDGET_FACTOR",
    "LAYERS",
    "LAYER_ANCHOR",
    "LAYER_ESCALATED",
    "LAYER_EXACT",
    "LAYER_KEYWORD",
    "LAYER_PAGE",
    "LAYER_REGION",
    "LAYER_SEMANTIC",
    "MAX_CALLS_PER_TASK_KNOB",
    "MAX_IDEMPOTENCY_KEY_CHARS",
    "MAX_LLM_CALLS_PER_NEED_KNOB",
    "MAX_PAGES_PER_NEED_KNOB",
    "MAX_RECALL_LINES",
    "MAX_REGIONS_PER_PAGE",
    "MAX_REGION_AREA_RATIO",
    "MERGE_GAP_RATIO",
    "MIN_TERM_CHARS",
    "MODE_LIVE",
    "MODE_OFF",
    "MODE_SHADOW",
    "RECALL_HIT_KEYS",
    "RECALL_SYSTEM_KEY",
    "RECALL_USER_KEY",
    "RECALL_PROMPT_KEYS",
    "RECALL_RESPONSE_KEYS",
    "REGION_MARGIN_RATIO",
    "RESIDUAL_ANOMALY_CODES",
    "RESIDUAL_STATUSES",
    "RETRIEVAL_STATS_KEY",
    "RETRIEVER_ERROR_CODES",
    "RETRIEVER_MODE_KEY",
    "RETRIEVER_VERSION",
    "RUN_KIND_TARGETED",
    "STATUS_ABSENT",
    "STATUS_ESCALATED",
    "STATUS_NOT_FOUND",
    "STATUS_PRESENT",
    "UNIT_IMAGE_PIXELS",
    "UNIT_NONE",
    "UNIT_PDF_POINTS",
    "USAGE_MEASURED",
    "USAGE_UNAVAILABLE_FOR_IMAGES",
    "CostLedger",
    "EvidenceItem",
    "ExhaustiveProof",
    "LineRef",
    "NeedOutcome",
    "NeedView",
    "REPLAY_CONVERTERS",
    "REPLAY_REJECT_CODES",
    "REPLAY_STRATEGY_DECLARED",
    "REPLAY_STRATEGY_HUMAN",
    "REPLAY_STRATEGY_SPLIT",
    "RecallOutcome",
    "RegionEvidence",
    "RegionOutcome",
    "ReplayResult",
    "RetrievalCoverage",
    "SplitValue",
    "TaskOutcome",
    "acceptance_reasons",
    "base_run",
    "budget_for",
    "classify_outcome",
    "est_tokens",
    "exhaustive_proof",
    "gate_blocking_for",
    "load_budget",
    "load_lines",
    "open_targeted_run",
    "persist_evidence_items",
    "persist_region_spans",
    "plan_regions",
    "quality_run",
    "residual_escalations",
    "quality_result_from_stats",
    "read_regions",
    "recall_lines",
    "replay_normalized",
    "resolve_retriever_mode",
    "runs_of_revision",
    "retrieve_for_need",
    "retrieve_for_task",
    "retarget_idempotency_key",
    "view_of",
]
