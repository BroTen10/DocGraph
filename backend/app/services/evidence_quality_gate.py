# -*- coding: utf-8 -*-
"""基础 OCR 覆盖与质量门（Task E4.3 / Q2–Q8 裁决）。

**要发现的东西**：本地 OCR 明明看到了关键 token（金额 / 日期 / 币种），结构字段与 VLM
却什么都没返回——今天这是**静默**的（本地 OCR 文本只用于 bbox / 行序，从不作为文本来源）。
本模块把这一步补成**确定性、可重放、零业务词表**的质量门。

五条门（判据全部是形态与相对量，**没有任何业务词表**）：

1. **页数 / 渲染完整性**：缺页（``page_missing``）、图不可解析（``render_missing``）、
   图片页几何未知（``render_geometry_unknown``）。**页数未知不伪造**（降级为"没查过"）；
   DOCX 尺寸 NULL **不算异常**（没有横向几何是事实，不是缺陷）。
2. **空白区域与文本覆盖**：按 span 包围盒的并集面积算页覆盖率，与**同文档其它页的中位数**
   比较（相对判据）：零 span 零文本 ⇒ ``blank_region``；低于 ``中位数 × coverage_ratio``
   ⇒ ``text_coverage_gap``。**单页文档 / 几何未知页跳过**（没有基线可比）。
3. **本地 OCR 与 VLM 的关键 token 差异**（本任务的目标场景）：**只在**
   ``render_kind ∈ {raster, embedded_image}`` 的页上跑（文本 PDF 两侧是不同提取器）。
   关键 token = 日期（全收）+ 数字（**仅**带小数 / 千分位 / 币种邻接 / 带百分号；
   **裸整数是噪声，排除**）+ 币种（3 位大写字母且与数字字符距离 ≤3 ∪ 币符）。
   本地 token 在 VLM 侧（本页原文 + 本页字段原文）按**上下文配对**：配不上且值也没出现
   ⇒ ``token_coverage_gap``；同上下文**唯一**配对但值不同 ⇒ ``token_value_mismatch``；
   命中 ≥2 候选（歧义）⇒ **不报**，只计 ``unpaired``。
4. **输出截断 / 未处理区域 / 低置信区域**：``truncated_region`` / ``unprocessed_region`` /
   ``low_legibility`` 来自候选状态（文档级候选在单页文档里归属该页、多页文档按末页/空页号）；
   页 ``failed`` / ``skipped`` ⇒ ``unprocessed_region``；低置信 span 占比 ⇒
   ``low_confidence_region``（**置信度全 NULL 不报**——不知道就不判）。
5. **多页同字段冲突**：按 ``(field_key, sheet_name)`` 分组 ``present`` 候选，**多页异值** ⇒
   ``multi_page_value_conflict``(error) + 文档级槽位的 canonical ``conflicting`` 裁决
   （``decided_by='system'``、``selected_candidate_id=NULL``、``raw_text`` 按页序 ``" / "`` 连接）；
   **同页多值** ⇒ ``same_page_value_conflict``(warning)。``illegible/truncated/unprocessed``
   不参与冲突，``has_stamp`` 排除（印章只在某一页是正常事实）。

三条硬规则：

- **零业务词表**：本模块只有**形态**（正则 / 字符类 / 阈值），非 ASCII 白名单只有
  日历字 ``年月日`` 与币符；禁止 import ``doc_normalizer`` / ``graph_review_service`` /
  ``seed_rules`` / ``file_classifier``（历史人手维护表所在处），由 AST 守卫钉住。
- **比较归比较，证据永远逐字**：:func:`normalize_for_compare`（NFKC + 空白折叠）与
  :func:`comparable_value_key`（Decimal / ISO 规范化）**只用于比较**；
  ``evidence_spans.text`` 一个字节都不改（有反向用例）。
- **落点零迁移**：结果落 ``ocr_runs.stats["quality"]``（**merge** 语义，绝不写
  ``document_pages.quality`` 这个内容列）；四个阈值真源是 KNOB，冻结进
  ``run.config["quality_gate"]`` 与 ``stats.quality.thresholds``，**不进幂等键**。

**决策**（``QUALITY_DECISIONS``）：``ready`` 只在"门跑过 ∧ 基础数据齐 ∧ 零异常"时出现；
``gate_ran=False``（``incomplete_reasons`` 非空）或任何"缺失类"结论 ⇒ ``awaiting_evidence``，
**绝不报 ready**；未登记的码降级为 ``info`` 且只计数（不进 ``anomalies[]``），
同样强制 ``awaiting_evidence`` ⇒ 新码零改动生效。

**门③ 的检出面边界（如实登记，别误读为"结构字段覆盖门"）**：

1. 配对只看**值 + 上下文**：VLM 原文**任意位置**出现同值即视为覆盖 ⇒ 会掩盖"同一值
   出现在错行 / 该抽取却没抽"的情形（值在、位置不对，本门看不见）；
2. **本地 token 出现在 VLM 原文、而结构字段为空**时门③ **不报**：那属于 E5 的
   "字段抽取缺口"（本地文本 → 结构字段），本门的判据是"本地 OCR 与 VLM 原文的差异"。
   本任务标题里的"结构字段没返回"正是由**这两种情形**共同覆盖缺口时才会被本门抓到；
3. 低于 ``min_confidence=0.35`` 的本地 OCR 行**根本不入库** ⇒ 门③ 看不到它们
   （检出下界，登记 R8）；
4. 本地页有关键 token 却拿不到 VLM 侧基线（调用方没传且投影回填不到）⇒ 登记
   ``token_comparison_not_evaluated``（基础数据不全）⇒ 强制 ``awaiting_evidence``。
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from statistics import median
from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Document
from ..models.evidence import (
    QUALITY_ANOMALY_CODES,
    QUALITY_DECISIONS,
    QUALITY_INCOMPLETE_REASONS,
    QUALITY_TOKEN_GAP_FACT_STATE,
    DocumentPage,
    DocumentRevision,
    EvidenceSpan,
    FactCandidate,
    OcrRun,
)
from . import evidence_ingest_service as ingest
from . import settings_service
from . import evidence_projection as projection
from .evidence_projection import HAS_STAMP_FIELD_KEY, current_revision

logger = logging.getLogger(__name__)

#: ``ocr_runs.stats`` 里的落点键（零迁移：不新增表 / 不新增列 / 不新增开关）。
QUALITY_STATS_KEY = "quality"

#: 报告 schema 版本与门算法版本（阈值是 KNOB，形态常量编进门版本）。
QUALITY_SCHEMA_VERSION = "1.0"
GATE_VERSION = "1.0"

#: 四个阈值的 KNOB 真源（分组"证据质量门"；**不进幂等键**，只影响事后纯函数）。
COVERAGE_RATIO_KNOB = "evidence.quality_coverage_ratio"
LOW_CONFIDENCE_SPAN_RATIO_KNOB = "evidence.quality_low_conf_span_ratio"
LOW_CONFIDENCE_SPAN_MIN_KNOB = "evidence.quality_low_conf_span_min"
TOKEN_GAP_MIN_KNOB = "evidence.quality_token_gap_min"

#: 阈值默认值（与 :data:`settings_service.KNOBS` 的 default 必须一致；无 DB 也能算）。
DEFAULT_THRESHOLDS: dict[str, Any] = {
    COVERAGE_RATIO_KNOB: 0.25,
    LOW_CONFIDENCE_SPAN_RATIO_KNOB: 0.30,
    LOW_CONFIDENCE_SPAN_MIN_KNOB: 3,
    TOKEN_GAP_MIN_KNOB: 1,
}

#: 阈值合法区间（读取端夹取；非法值一律回落默认值，绝不抛）。
THRESHOLD_BOUNDS: dict[str, tuple[float, float]] = {
    COVERAGE_RATIO_KNOB: (0.0, 1.0),
    LOW_CONFIDENCE_SPAN_RATIO_KNOB: (0.0, 1.0),
    LOW_CONFIDENCE_SPAN_MIN_KNOB: (1, 10000),
    TOKEN_GAP_MIN_KNOB: (1, 10000),
}

#: 阈值快照在 ``run.config`` 里的键。
QUALITY_CONFIG_KEY = "quality_gate"

# ---- 结构常量（不是阈值：编进 GATE_VERSION，改动即换门版本） --------------------

#: 页覆盖率与 token 配对只在这些渲染形态的页上做（本地 OCR 真实存在之处）。
IMAGE_RENDER_KINDS: tuple[str, ...] = ("raster", "embedded_image")

#: 覆盖率相对判据至少要有几页可比（**单页文档跳过**：没有中位数基线）。
MIN_PAGES_FOR_COVERAGE = 2

#: "低置信 span"的置信度上限（结构常量；置信度为 NULL 的 span 不参与统计）。
LOW_CONFIDENCE_SPAN_CEILING = 0.5

#: anomaly 条数上限（封顶必须被上报，绝不静默丢）。
MAX_ANOMALIES = 200

#: token 配对上下文左右各取多少字符（比较侧；证据侧不截断）。
CONTEXT_CHARS = 6

#: 币种码与数字的最大字符距离（复用 ``rule_ir.CURRENCY_RE`` 的"3 位大写＝币种"语义）。
CURRENCY_DISTANCE = 3

#: 参与"多页 / 同页异值"判定的候选状态（**唯一真源**，``_conflict_groups`` 直接引用）。
CONFLICT_INCLUDED_STATUSES: tuple[str, ...] = ("present",)

#: 明确**不**参与冲突的状态：``illegible`` / ``truncated`` / ``unprocessed`` 会误报
#: （门④ 的夹具就是这种形态）；``not_found`` / ``absent`` 只可能出现在裁决上，不是候选观测。
#: 与 :data:`CONFLICT_INCLUDED_STATUSES` 互补，且**被** ``_conflict_groups`` 取证式引用
#: ——"排除了什么"不允许只活在注释里。
CONFLICT_EXCLUDED_STATUSES: tuple[str, ...] = (
    "illegible",
    "truncated",
    "unprocessed",
    "not_found",
    "absent",
)

#: 参与"值"判断的候选状态（与投影 ``_VALUE_STATUSES`` 同口径）。
VALUE_STATUSES: tuple[str, ...] = ("present", "truncated")

#: 冲突排除的字段键：印章只在某一页是正常事实（复用投影的同一常量，不另写字面量）。
CONFLICT_EXCLUDED_FIELD_KEYS: tuple[str, ...] = (HAS_STAMP_FIELD_KEY,)

#: token 形态闭集（**零业务词表**：只有日历字与币符是非 ASCII，且都是形态不是词）。
_DATE_DASH_RE = re.compile(r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}")
_DATE_CJK_RE = re.compile(r"\d{4}年\d{1,2}月(?:\d{1,2}日)?")
_NUMBER_RE = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+\.\d+|\d+")
_CURRENCY_CODE_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z]{3}(?![A-Za-z0-9])")
_CURRENCY_SIGNS = "¥￥$€£₩₽₹₪₫฿₺₴₦₱₡₲₸₼₾"
_WHITESPACE_RE = re.compile(r"\s+")
_NUMERIC_TEXT_RE = re.compile(r"\d[\d,]*(?:\.\d+)?%?")
_MONEY_KEY_RE = re.compile(r"money:([^:]*):(.*)")


def token_values_equivalent(left: str, right: str) -> bool:
    """比较键的**等价判定**（只用于比较）。

    币符（``money:sign:``）不携带 ISO 币种码 ⇒ 与币种码相比时**只比数值**
    （"¥" 与 "CNY" 的对应是业务知识，红线 5 禁止写进代码）；两个币种码之间仍严格
    比币种 + 数值。
    """

    if left == right:
        return True
    left_match, right_match = _MONEY_KEY_RE.fullmatch(left), _MONEY_KEY_RE.fullmatch(right)
    if not left_match or not right_match:
        return False
    left_currency, left_number = left_match.group(1), left_match.group(2)
    right_currency, right_number = right_match.group(1), right_match.group(2)
    if left_number != right_number:
        return False
    if left_currency == "sign" or right_currency == "sign":
        return True
    return left_currency == right_currency

#: 决策序（取最严重者）。
_DECISION_RANK: dict[str, int] = {
    "ready": 0,
    "attention": 1,
    "awaiting_evidence": 2,
}

# ---- 门码 ⇄ 严重度 / 决策（**全兜底**映射表；未登记码 ⇒ info + 只计数） ----------
#
# 黄金四码的 severity 由 ``tests/test_evidence_quality_gate.py`` 从
# ``tests/golden/manifest.yaml`` **实测**比对（不手抄、不漂移）。

QUALITY_SEVERITY_BY_CODE: dict[str, str] = {
    # ---- 黄金四码（severity 实测于 manifest）----
    "truncated_region": "warning",
    "unprocessed_region": "warning",
    "low_legibility": "error",
    "multi_page_value_conflict": "error",
    # ---- 通用形态码 ----
    "page_missing": "error",
    "render_missing": "error",
    "render_geometry_unknown": "warning",
    "blank_region": "warning",
    "text_coverage_gap": "warning",
    "token_coverage_gap": "warning",
    "token_value_mismatch": "warning",
    "low_confidence_region": "warning",
    "same_page_value_conflict": "warning",
}

#: 决策**全兜底**：未登记的码一律 ``awaiting_evidence``（"不知道是什么"绝不报 ready）。
QUALITY_DECISION_BY_CODE: dict[str, str] = {
    # 冲突类：证据在手上、只是互相矛盾 ⇒ 交 E5.4 定向重读（不是"没查过"）。
    "multi_page_value_conflict": "attention",
    "same_page_value_conflict": "attention",
    # 其余一律"没查全 / 没查到" ⇒ 等证据。
    "truncated_region": "awaiting_evidence",
    "unprocessed_region": "awaiting_evidence",
    "low_legibility": "awaiting_evidence",
    "page_missing": "awaiting_evidence",
    "render_missing": "awaiting_evidence",
    "render_geometry_unknown": "awaiting_evidence",
    "blank_region": "awaiting_evidence",
    "text_coverage_gap": "awaiting_evidence",
    "token_coverage_gap": "awaiting_evidence",
    "token_value_mismatch": "awaiting_evidence",
    "low_confidence_region": "awaiting_evidence",
}

#: 未登记码的严重度（只计数，不进 ``anomalies[]``）。
UNREGISTERED_SEVERITY = "info"

#: 缺失类 anomaly 漏给 ``basis`` 时的占位串：**出现即缺陷**，测试必须反证它不出现
#: （否则"每条缺失类都有依据"会因为兜底串而永远为真）。
MISSING_BASIS_PLACEHOLDER = "missing-class code without basis (gate defect)"

#: 缺失类 detail 必须带 ``basis``（"为什么说它缺失"）。
_MISSING_CLASS_CODES = frozenset(
    code
    for code in QUALITY_ANOMALY_CODES
    if QUALITY_DECISION_BY_CODE.get(code) == "awaiting_evidence"
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _as_float(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


# ============================================================================
# 比较侧归一化（**只用于比较**；证据侧永远逐字）
# ============================================================================


def normalize_for_compare(value: Any) -> str:
    """文本的比较侧归一化：NFKC（全角→半角、兼容字符）+ 折叠空白。

    **只用于比较**：``evidence_spans.text`` / ``table_cells.text`` /
    候选 ``raw_text`` 一个字节都不经它改写（反向用例钉住）。
    """

    text = unicodedata.normalize("NFKC", str(value if value is not None else ""))
    return _WHITESPACE_RE.sub(" ", text).strip()


def _decimal_key(raw: str) -> str:
    """数字的比较键（Decimal 等值：``1,234.50`` / ``1234.5`` / ``1234.500`` 同键）。"""

    digits = str(raw or "").replace(",", "").rstrip("%")
    try:
        value = Decimal(digits)
    except (InvalidOperation, ValueError):  # pragma: no cover - 形态正则已挡住
        return digits
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def comparable_value_key(value: Any) -> str:
    """值的比较键（**只用于比较**）：数字走 Decimal、字符串走 :func:`normalize_for_compare`、
    映射 / 序列按排序后的结构递归规范化。

    两个语义等价的候选（``{"amount": 120000.0}`` 与 ``{"amount": 120000}``）必须得到同键
    ——否则门⑤会因为浮点写法差异报假冲突。
    """

    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, Decimal)):
        return _decimal_key(format(Decimal(str(value)), "f"))
    if isinstance(value, str):
        text = normalize_for_compare(value)
        # 纯数字字符串与数字等价（"120000.00" ⇒ 120000）
        if _NUMERIC_TEXT_RE.fullmatch(text):
            return _decimal_key(text)
        return text
    if isinstance(value, Mapping):
        parts = [f"{normalize_for_compare(key)}={comparable_value_key(value[key])}" for key in value]
        return "{" + ",".join(sorted(parts)) + "}"
    if isinstance(value, (list, tuple, set)):
        return "[" + ",".join(comparable_value_key(item) for item in value) + "]"
    return normalize_for_compare(value)


# ============================================================================
# 关键 token 抽取（纯形态闭集；零业务词表）
# ============================================================================


@dataclass(frozen=True)
class KeyToken:
    """一个**关键 token**（日期 / 数字 / 币种与金额的组合）。

    ``text`` 是比较侧文本（归一化后切片），``value_key`` 是 Decimal / ISO 规范化后的比较键。
    两者**都不会**写回任何证据行。
    """

    form: str
    text: str
    start: int
    end: int
    value_key: str

    def context_key(self, text: str) -> tuple[str, str]:
        left = text[max(0, self.start - CONTEXT_CHARS) : self.start]
        right = text[self.end : self.end + CONTEXT_CHARS]
        return (normalize_for_compare(left), normalize_for_compare(right))


def _iso_date_key(raw: str) -> str:
    parts = [part for part in re.split(r"[-/.]|年|月|日", raw) if part.strip()]
    numbers = [int(part) for part in parts if part.strip().isdigit()]
    if not numbers:
        return normalize_for_compare(raw)
    year = f"{numbers[0]:04d}"
    month = f"{numbers[1]:02d}" if len(numbers) > 1 else ""
    day = f"{numbers[2]:02d}" if len(numbers) > 2 else ""
    return "date:" + "-".join(part for part in (year, month, day) if part)


def _number_spans(text: str) -> list[tuple[int, int, str]]:
    """数字出现位置（含裸整数——它们只是**不关键**，但要参与币种邻接判定）。"""

    out: list[tuple[int, int, str]] = []
    for match in _NUMBER_RE.finditer(text):
        start, end = match.start(), match.end()
        if text[end : end + 1] == "%":
            end += 1
        out.append((start, end, text[start:end]))
    return out


def _number_is_key(raw: str) -> bool:
    body = raw.rstrip("%")
    return "." in body or "," in body or raw.endswith("%")


def _currency_code_spans(text: str) -> list[tuple[int, int, str]]:
    return [(m.start(), m.end(), m.group(0)) for m in _CURRENCY_CODE_RE.finditer(text)]


def _currency_sign_spans(text: str) -> list[tuple[int, int, str]]:
    return [
        (index, index + 1, char) for index, char in enumerate(text) if char in _CURRENCY_SIGNS
    ]


def _pair_distance(left: tuple[int, int, str], right: tuple[int, int, str]) -> int:
    if left[1] <= right[0]:
        return right[0] - left[1]
    if right[1] <= left[0]:
        return left[0] - right[1]
    return 0


def extract_key_tokens(text: Any) -> list[KeyToken]:
    """从**一段文本**里抽出关键 token（先走 :func:`normalize_for_compare`，再纯形态匹配）。

    形态闭集（无业务词表）：

    - **日期**：``\\d{4}[-/.]\\d{1,2}[-/.]\\d{1,2}`` ∪ ``\\d{4}年\\d{1,2}月(\\d{1,2}日)?``
      （``年月日`` 是日历形态，不是业务词）；日期**全收**。
    - **数字**：千分位 / 小数 / 带 ``%`` 形态；**裸整数只在币种邻接时才关键**。
    - **币种**：3 位大写字母（复用 ``rule_ir`` 的 "3 位大写＝币种形态" 语义）且与数字
      字符距离 ≤ :data:`CURRENCY_DISTANCE`，或币符字符类；与数字**合并为一个 token**
      （``CNY 1,200.00`` / ``¥1,200.00``），比较键含币种。
    """

    normalized = normalize_for_compare(text)
    if not normalized:
        return []
    numbers = _number_spans(normalized)
    codes = _currency_code_spans(normalized)
    signs = _currency_sign_spans(normalized)
    currencies = [(start, end, raw, "code") for start, end, raw in codes] + [
        (start, end, raw, "sign") for start, end, raw in signs
    ]
    taken: set[int] = set()
    tokens: list[KeyToken] = []

    for index, (n_start, n_end, n_raw) in enumerate(numbers):
        partner = None
        partner_at = None
        for cursor, currency in enumerate(currencies):
            if cursor in taken:
                continue
            distance = _pair_distance(currency, (n_start, n_end, n_raw))
            if distance > CURRENCY_DISTANCE:
                continue
            if partner is None or distance < partner[0]:
                partner = (distance, currency)
                partner_at = cursor
        if partner is not None and partner_at is not None:
            currency = partner[1]
            taken.add(partner_at)
            start = min(n_start, currency[0])
            end = max(n_end, currency[1])
            body = normalized[start:end]
            currency_key = "sign" if currency[3] == "sign" else currency[2]
            tokens.append(
                KeyToken(
                    form="money",
                    text=body,
                    start=start,
                    end=end,
                    value_key=f"money:{currency_key}:{_decimal_key(n_raw)}",
                )
            )
            continue
        if _number_is_key(n_raw):
            form = "percent" if n_raw.endswith("%") else "number"
            tokens.append(
                KeyToken(
                    form=form,
                    text=n_raw,
                    start=n_start,
                    end=n_end,
                    value_key=f"{form}:{_decimal_key(n_raw)}",
                )
            )

    for match in _DATE_DASH_RE.finditer(normalized):
        tokens.append(
            KeyToken(
                form="date",
                text=match.group(0),
                start=match.start(),
                end=match.end(),
                value_key=_iso_date_key(match.group(0)),
            )
        )
    for match in _DATE_CJK_RE.finditer(normalized):
        tokens.append(
            KeyToken(
                form="date",
                text=match.group(0),
                start=match.start(),
                end=match.end(),
                value_key=_iso_date_key(match.group(0)),
            )
        )
    tokens.sort(key=lambda token: (token.start, token.end, token.form))
    return tokens


def token_context_index(text: Any) -> dict[tuple[str, str], list[KeyToken]]:
    """把一段文本的关键 token 按**上下文键**索引（门③ 的配对表）。"""

    normalized = normalize_for_compare(text)
    index: dict[tuple[str, str], list[KeyToken]] = {}
    for token in extract_key_tokens(normalized):
        index.setdefault(token.context_key(normalized), []).append(token)
    return index


def segment_context_index(segments: Iterable[Any]) -> dict[tuple[str, str], list[KeyToken]]:
    """按**行段**建上下文索引（本地 span 是一行、VLM 原文按行切段）。

    为什么必须分段落：上下文窗口在**段边界**会截短。若把 VLM 原文摊平成一段，
    行首 token 的窗口会吃进上一行的尾巴，与本地行首 token 的窗口**系统性不同** ⇒
    假 gap。分段后"同一条文本行"两侧窗口同形，对得上就配对、对不上走值兜底。
    """

    index: dict[tuple[str, str], list[KeyToken]] = {}
    for segment in segments:
        for key, tokens in token_context_index(segment).items():
            index.setdefault(key, []).extend(tokens)
    return index


def segments_tokens(segments: Iterable[Any]) -> list[KeyToken]:
    """行段集合里的全部关键 token（值兜底判定用）。"""

    out: list[KeyToken] = []
    for segment in segments:
        out.extend(extract_key_tokens(segment))
    return out


def candidate_value_keys(value: Any, raw_text: Any = None) -> tuple[str, ...]:
    """候选的**比较键**（多元组）：有归一化值用它；没有就从原文抽关键 token。

    从原文抽 token 是"数值先归一化再比"的形态实现：``金额：CNY 100.00`` 与
    ``合计：CNY 100.00`` 在标签不同但金额相同时**不得**判成冲突。
    """

    if value is not None:
        return (comparable_value_key(value),)
    tokens = extract_key_tokens(raw_text)
    if tokens:
        return tuple(sorted(f"{token.form}:{token.value_key}" for token in tokens))
    return (normalize_for_compare(raw_text),)


# ============================================================================
# 结果对象（纯数据；``as_stats`` 落 ``ocr_runs.stats["quality"]``）
# ============================================================================


@dataclass
class QualityAnomaly:
    code: str
    page: int | None
    severity: str
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "page": self.page,
            "severity": self.severity,
            "detail": dict(self.detail),
        }


@dataclass
class TokenGap:
    """一个**没被 VLM 覆盖**（或值不同）的本地 OCR 关键 token。

    ``fact_state`` **只允许** ``not_found``（"没查到"，不是"票面没有"）——Q8。
    """

    page: int
    token: str
    form: str
    reason: str
    basis: str
    context: str = ""
    value_key: str = ""
    candidates: int = 0
    segment: str = "page"
    fact_state: str = QUALITY_TOKEN_GAP_FACT_STATE

    def as_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "token": self.token,
            "form": self.form,
            "reason": self.reason,
            "fact_state": QUALITY_TOKEN_GAP_FACT_STATE,
            "basis": self.basis,
            "context": self.context,
            "value_key": self.value_key,
            "candidates": self.candidates,
            "segment": self.segment,
        }


@dataclass
class ValueConflict:
    field_key: str
    page: int | None
    pages: tuple[int, ...]
    values: tuple[str, ...]
    candidates: tuple[str, ...] = ()
    sheet_name: str | None = None
    scope: str = "multi_page"

    def as_dict(self) -> dict[str, Any]:
        return {
            "field_key": self.field_key,
            "sheet_name": self.sheet_name,
            "scope": self.scope,
            "page": self.page,
            "pages": list(self.pages),
            "values": list(self.values),
            "candidate_ids": list(self.candidates),
        }


@dataclass
class QualityGateResult:
    """一次门评估的完整结果（纯数据；``decision`` 由映射表推出）。"""

    thresholds: dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_THRESHOLDS))
    anomalies: list[QualityAnomaly] = field(default_factory=list)
    conflicts: list[ValueConflict] = field(default_factory=list)
    token_gaps: list[TokenGap] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    incomplete_reasons: list[str] = field(default_factory=list)
    unregistered: dict[str, int] = field(default_factory=dict)
    computed_at: datetime | None = None
    previous_thresholds: dict[str, Any] | None = None
    anomalies_dropped: int = 0
    anomalies_deduplicated: int = 0
    _seen: set[tuple[str, int | None]] = field(default_factory=set, repr=False)

    # ---- 记录 ---------------------------------------------------------------

    def record(
        self, code: str, *, page: int | None = None, detail: Mapping[str, Any] | None = None
    ) -> bool:
        """记一条 anomaly；**未登记的码不落 ``anomalies[]``**（只计数，决策强制等证据）。"""

        payload = dict(detail or {})
        if code not in QUALITY_SEVERITY_BY_CODE:
            self.unregistered[code] = int(self.unregistered.get(code, 0)) + 1
            return False
        payload.setdefault("basis", "")
        if code in _MISSING_CLASS_CODES and not payload.get("basis"):
            payload["basis"] = MISSING_BASIS_PLACEHOLDER
        if (code, page) in self._seen:
            # anomalies 的形状是 (code, page)（与黄金集同构）⇒ 同码同页只留一条；
            # 每个冲突分组的明细在 ``conflicts[]`` 里一条不少，这里只计数不静默。
            self.anomalies_deduplicated += 1
            return True
        if len(self.anomalies) >= MAX_ANOMALIES:
            self.anomalies_dropped += 1
            return True
        self._seen.add((code, page))
        self.anomalies.append(
            QualityAnomaly(
                code=code,
                page=page,
                severity=QUALITY_SEVERITY_BY_CODE[code],
                detail=payload,
            )
        )
        return True

    def incomplete(self, reason: str) -> None:
        if reason in QUALITY_INCOMPLETE_REASONS and reason not in self.incomplete_reasons:
            self.incomplete_reasons.append(reason)

    # ---- 派生 ---------------------------------------------------------------

    @property
    def gate_ran(self) -> bool:
        return not self.incomplete_reasons

    @property
    def decision(self) -> str:
        if not self.gate_ran or self.unregistered:
            return "awaiting_evidence"
        rank = _DECISION_RANK["ready"]
        for anomaly in self.anomalies:
            rank = max(rank, _DECISION_RANK.get(QUALITY_DECISION_BY_CODE.get(anomaly.code, "awaiting_evidence"), 2))
        return [name for name, value in _DECISION_RANK.items() if value == rank][0]

    def blocking_codes(self) -> list[str]:
        """需要"再拿证据"的码（含未登记码）——E5.4 的输入。"""

        codes = {
            anomaly.code
            for anomaly in self.anomalies
            if QUALITY_DECISION_BY_CODE.get(anomaly.code) == "awaiting_evidence"
        }
        codes |= set(self.unregistered)
        return sorted(codes)

    def reread_pages(self) -> list[int]:
        """建议定向重读的页（有页归属的异常页 ∪ 冲突涉及页）。"""

        pages: set[int] = set()
        for anomaly in self.anomalies:
            if anomaly.page is not None:
                pages.add(int(anomaly.page))
        for conflict in self.conflicts:
            for page in conflict.pages:
                pages.add(int(page))
        return sorted(pages)

    def as_stats(self) -> dict[str, Any]:
        metrics = dict(self.metrics)
        metrics["anomalies_recorded"] = len(self.anomalies)
        metrics["anomalies_dropped"] = int(self.anomalies_dropped)
        metrics["anomalies_truncated"] = bool(self.anomalies_dropped)
        metrics["anomalies_deduplicated"] = int(self.anomalies_deduplicated)
        metrics["unregistered_anomalies"] = dict(sorted(self.unregistered.items()))
        metrics["unregistered_count"] = int(sum(self.unregistered.values()))
        payload: dict[str, Any] = {
            "version": QUALITY_SCHEMA_VERSION,
            "gate_version": GATE_VERSION,
            "decision": self.decision,
            "anomalies": [anomaly.as_dict() for anomaly in self.anomalies],
            "conflicts": [conflict.as_dict() for conflict in self.conflicts],
            "token_gaps": [gap.as_dict() for gap in self.token_gaps],
            "metrics": metrics,
            "thresholds": dict(self.thresholds),
            "incomplete_reasons": list(self.incomplete_reasons),
            "gate_ran": bool(self.gate_ran),
            "computed_at": _iso(self.computed_at) or _iso(_utcnow()),
        }
        if self.previous_thresholds is not None:
            payload["previous_thresholds"] = dict(self.previous_thresholds)
        return payload


# ============================================================================
# 阈值（KNOB 真源；读取失败回落默认值，绝不抛）
# ============================================================================


def _clamp(key: str, value: Any, default: Any) -> Any:
    low, high = THRESHOLD_BOUNDS[key]
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if isinstance(default, int) and not isinstance(default, bool):
        number = int(round(number))
    return type(default)(max(low, min(high, number)))


def load_thresholds(db: Session | None, tenant_id: Any) -> dict[str, Any]:
    """读四个 KNOB（夹到合法区间；任何读取失败一律回落默认值）。"""

    values: dict[str, Any] = {}
    for key, default in DEFAULT_THRESHOLDS.items():
        raw = default
        try:
            if db is not None and tenant_id is not None:
                raw = settings_service.get_setting(db, tenant_id, key, default)
        except Exception:  # pragma: no cover - 设置读取失败不阻断门
            raw = default
        values[key] = _clamp(key, raw, default)
    return values


# ============================================================================
# 门① 页数与渲染完整性；门② 空白与文本覆盖；门④ 截断 / 未处理 / 低置信
# ============================================================================


def _page_no_of(page: Any) -> int:
    try:
        return int(getattr(page, "page_no", 0) or 0)
    except (TypeError, ValueError):  # pragma: no cover - 脏数据
        return 0


def _rect_union_area(boxes: Sequence[Sequence[float]]) -> float:
    """矩形并集面积（扫描线；坐标为绝对单位，与页宽高同尺度）。"""

    rects: list[tuple[float, float, float, float]] = []
    for box in boxes:
        if len(box) != 4:
            continue
        left, top, right, bottom = (float(value) for value in box)
        if right <= left or bottom <= top:
            continue
        rects.append((left, top, right, bottom))
    if not rects:
        return 0.0
    xs = sorted({edge for rect in rects for edge in (rect[0], rect[2])})
    area = 0.0
    for index in range(len(xs) - 1):
        left, right = xs[index], xs[index + 1]
        if right <= left:
            continue
        spans = sorted(
            (rect[1], rect[3])
            for rect in rects
            if rect[0] <= left and rect[2] >= right
        )
        covered = 0.0
        cursor_start: float | None = None
        cursor_end: float | None = None
        for start, end in spans:
            if cursor_start is None:
                cursor_start, cursor_end = start, end
            elif start <= cursor_end:
                cursor_end = max(cursor_end, end)
            else:
                covered += cursor_end - cursor_start
                cursor_start, cursor_end = start, end
        if cursor_start is not None and cursor_end is not None:
            covered += cursor_end - cursor_start
        area += (right - left) * covered
    return area


def _span_boxes(spans: Sequence[Any]) -> list[list[float]]:
    boxes: list[list[float]] = []
    for span in spans:
        values = [
            _as_float(getattr(span, "bbox_left", None)),
            _as_float(getattr(span, "bbox_top", None)),
            _as_float(getattr(span, "bbox_right", None)),
            _as_float(getattr(span, "bbox_bottom", None)),
        ]
        if any(value is None for value in values):
            continue
        boxes.append([float(value) for value in values])
    return boxes


def _last_page_no(pages: Sequence[Any], fallback: int = 1) -> int:
    numbers = [_page_no_of(page) for page in pages if _page_no_of(page) >= 1]
    return max(numbers) if numbers else int(fallback)


def _candidate_page_no(
    candidate: Any,
    *,
    single_page: bool,
    last_page: int,
    fallback_last: bool = False,
) -> int | None:
    """候选 → 页归属。

    显式页号优先；**文档级**候选：单页文档归属该页（黄金 ``unprocessed`` 用例），
    多页文档只有"截断"按**末页**归属（窗口化抽取在全文末尾断），其余如实留 ``None``
    ——绝不把"不知道在哪一页"伪造成某一页。
    """

    raw = getattr(candidate, "page_no", None)
    if raw is not None:
        try:
            page_no = int(raw)
        except (TypeError, ValueError):  # pragma: no cover - 脏数据
            page_no = 0
        if page_no >= 1:
            return page_no
    if single_page or fallback_last:
        return last_page
    return None


def _apply_completeness_gate(
    result: QualityGateResult,
    *,
    revision: Any,
    run: Any,
    pages: Sequence[Any],
    pages_by_no: Mapping[int, Any],
    unreadable_pages: Iterable[int],
) -> None:
    """门①：缺页 / 不可解析图 / 图片页几何未知（页数未知一律降级为"没查过"）。"""

    expected = int(getattr(revision, "page_count", 0) or 0)
    if expected <= 0:
        result.incomplete("page_count_unknown")
    else:
        missing = [page_no for page_no in range(1, expected + 1) if page_no not in pages_by_no]
        for page_no in missing:
            result.record(
                "page_missing",
                page=page_no,
                detail={
                    "basis": f"revision.page_count={expected} but missing page rows {missing}",
                    "page_count": expected,
                },
            )
    ref_unknown: list[int] = []
    for page in pages:
        page_no = _page_no_of(page)
        render_kind = str(getattr(page, "render_kind", "") or "")
        if render_kind not in IMAGE_RENDER_KINDS:
            continue
        if not getattr(page, "image_ref", None):
            # render_kind='raster' 由 CHECK 挡住（无图不允许落行）；`embedded_image`
            # 的原文件不在 upload_root 内时引用**如实为 NULL**（"没记位置"不是"渲染缺失"）
            # ⇒ 不当异常，但必须**可观测**，否则这类页永远不进任何账。
            ref_unknown.append(page_no)
            continue
        if page_no in set(unreadable_pages):
            # "不可解析图"＝记了引用却定位不到 / 读不到；`embedded_image` 的引用可以是
            # 诚实的 NULL（原文件不在 upload_root 内）——那是"没记位置"，不是"渲染缺失"。
            result.record(
                "render_missing",
                page=page_no,
                detail={
                    "basis": (
                        f"page {page_no} render_kind={render_kind} "
                        f"image_ref={getattr(page, 'image_ref', None)!r} unresolvable or missing"
                    ),
                    "render_kind": render_kind,
                },
            )
            result.incomplete("image_unreadable")
        width = _as_float(getattr(page, "width", None))
        height = _as_float(getattr(page, "height", None))
        if not width or not height or width <= 0 or height <= 0:
            result.record(
                "render_geometry_unknown",
                page=page_no,
                detail={
                    "basis": f"page {page_no} is an image page with unknown page size",
                    "render_kind": render_kind,
                },
            )
    result.metrics["render_ref_unknown_pages"] = sorted(ref_unknown)
    result.metrics["render_ref_unknown_count"] = len(ref_unknown)
    status = str(getattr(run, "status", "") or "")
    if run is not None and status not in ("done", "partial", "failed", "cancelled"):
        result.incomplete("run_not_terminal")
    for page in pages:
        if str(getattr(page, "ingest_status", "") or "") in ("pending", "running"):
            result.incomplete("pages_incomplete")
            break


def _apply_coverage_gate(
    result: QualityGateResult,
    *,
    pages: Sequence[Any],
    spans_by_page: Mapping[int, Sequence[Any]],
    page_texts: Mapping[int, str] | None,
    thresholds: Mapping[str, Any],
    single_page: bool,
) -> None:
    """门②：空白页 / 文本覆盖相对不足（单页文档没有中位数基线 ⇒ 跳过）。"""

    measurable: list[tuple[int, float, int]] = []
    for page in pages:
        page_no = _page_no_of(page)
        width = _as_float(getattr(page, "width", None))
        height = _as_float(getattr(page, "height", None))
        if not width or not height or width <= 0 or height <= 0:
            continue
        boxes = _span_boxes(spans_by_page.get(page_no, ()))
        coverage = min(1.0, _rect_union_area(boxes) / (width * height))
        measurable.append((page_no, coverage, len(spans_by_page.get(page_no, ()))))
    result.metrics["coverage_pages"] = len(measurable)
    if single_page or len(measurable) < MIN_PAGES_FOR_COVERAGE:
        result.metrics["coverage_median"] = None
        result.metrics["coverage_skipped"] = True
        return
    result.metrics["coverage_skipped"] = False
    baseline = median([coverage for _page_no, coverage, _count in measurable])
    result.metrics["coverage_median"] = round(float(baseline), 6)
    ratio = float(thresholds.get(COVERAGE_RATIO_KNOB, DEFAULT_THRESHOLDS[COVERAGE_RATIO_KNOB]))
    texts = {int(key): str(value or "") for key, value in dict(page_texts or {}).items()}
    unknown_text_pages = 0
    for page_no, coverage, span_count in measurable:
        has_text = bool(normalize_for_compare(texts.get(page_no, "")))
        if span_count == 0:
            if page_texts is None:
                # 零 span 且 VLM 原文未知 ⇒ "没查过"：不判空白、也不判覆盖不足
                unknown_text_pages += 1
                continue
            if not has_text:
                result.record(
                    "blank_region",
                    page=page_no,
                    detail={
                        "basis": f"page {page_no} has zero spans and empty VLM text (coverage 0.0000)",
                        "coverage": round(coverage, 6),
                        "spans": 0,
                    },
                )
                continue
        if baseline > 0 and coverage < baseline * ratio:
            result.record(
                "text_coverage_gap",
                page=page_no,
                detail={
                    "basis": (
                        f"page {page_no} coverage {coverage:.4f} < median {baseline:.4f} * {ratio}"
                    ),
                    "coverage": round(coverage, 6),
                    "median": round(float(baseline), 6),
                    "ratio": ratio,
                },
            )
    result.metrics["coverage_skipped_unknown_text"] = unknown_text_pages


def _apply_region_gate(
    result: QualityGateResult,
    *,
    pages: Sequence[Any],
    candidates: Sequence[Any],
    spans_by_page: Mapping[int, Sequence[Any]],
    single_page: bool,
    last_page: int,
    run: Any,
    thresholds: Mapping[str, Any],
) -> None:
    """门④：截断 / 未处理 / 不可辨认 / 低置信（候选状态是事实源，页状态是补充）。"""

    for candidate in candidates:
        status = str(getattr(candidate, "status", "") or "")
        field_key = str(getattr(candidate, "field_key", "") or "")
        page_no = _candidate_page_no(
            candidate,
            single_page=single_page,
            last_page=last_page,
            fallback_last=status == "truncated",
        )
        raw = str(getattr(candidate, "raw_text", "") or "")
        if status == "truncated":
            result.record(
                "truncated_region",
                page=page_no,
                detail={
                    "basis": f"candidate {field_key} output truncated (status=truncated)",
                    "field_key": field_key,
                    "raw_text": raw[:200],
                },
            )
        elif status == "unprocessed":
            result.record(
                "unprocessed_region",
                page=page_no,
                detail={
                    "basis": f"candidate {field_key} region unprocessed (status=unprocessed)",
                    "field_key": field_key,
                },
            )
        elif status == "illegible":
            result.record(
                "low_legibility",
                page=page_no,
                detail={
                    "basis": f"candidate {field_key} illegible (status=illegible)",
                    "field_key": field_key,
                    "raw_text": raw[:200],
                },
            )
    for page in pages:
        page_no = _page_no_of(page)
        page_status = str(getattr(page, "ingest_status", "") or "")
        if page_status in ("failed", "skipped"):
            result.record(
                "unprocessed_region",
                page=page_no,
                detail={
                    "basis": f"page {page_no} ingest_status={page_status} (page not fully processed)",
                    "ingest_status": page_status,
                    "error": str(getattr(page, "error", "") or "")[:200],
                },
            )
    tops = getattr(run, "stats", None) or {}
    if isinstance(tops, Mapping) and tops.get("prompt_output_truncated"):
        result.record(
            "truncated_region",
            page=last_page,
            detail={
                "basis": "run had failed prompt windows (run.stats.prompt_output_truncated)",
                "source": "run_stats",
            },
        )
    ceiling = LOW_CONFIDENCE_SPAN_CEILING
    min_count = int(
        thresholds.get(LOW_CONFIDENCE_SPAN_MIN_KNOB, DEFAULT_THRESHOLDS[LOW_CONFIDENCE_SPAN_MIN_KNOB])
    )
    ratio = float(
        thresholds.get(LOW_CONFIDENCE_SPAN_RATIO_KNOB, DEFAULT_THRESHOLDS[LOW_CONFIDENCE_SPAN_RATIO_KNOB])
    )
    for page_no in sorted(spans_by_page):
        measured = [
            _as_float(getattr(span, "confidence", None))
            for span in spans_by_page[page_no]
        ]
        measured = [value for value in measured if value is not None]
        if not measured:
            continue  # 置信度全 NULL：不知道就不判（不伪造低置信）
        low = [value for value in measured if value < ceiling]
        if len(low) >= min_count and (len(low) / len(measured)) >= ratio:
            result.record(
                "low_confidence_region",
                page=page_no,
                detail={
                    "basis": (
                        f"page {page_no} low-confidence spans {len(low)}/{len(measured)} "
                        f"(< {ceiling}, min {min_count}, ratio >= {ratio})"
                    ),
                    "low": len(low),
                    "total": len(measured),
                    "ceiling": ceiling,
                    "ratio": ratio,
                    "min_count": min_count,
                },
            )


# ============================================================================
# 门③ 本地 OCR 与 VLM 的关键 token 差异
# ============================================================================


def _vlm_segments(
    page_no: int,
    *,
    page_texts: Mapping[int, str] | None,
    candidates_by_page: Mapping[int, Sequence[Any]],
) -> list[str]:
    """VLM 侧的比较**行段**：本页运行原文按行 + 本页字段原文（都是 VLM 的产物）。"""

    segments: list[str] = []
    if page_texts is not None:
        raw = str(dict(page_texts).get(page_no, "") or "")
        segments.extend(raw.splitlines())
    for candidate in candidates_by_page.get(page_no, ()):
        if str(getattr(candidate, "status", "") or "") not in VALUE_STATUSES:
            continue
        segments.append(str(getattr(candidate, "raw_text", "") or ""))
    return [segment for segment in segments if segment.strip()]


def _apply_token_gate(
    result: QualityGateResult,
    *,
    pages: Sequence[Any],
    spans_by_page: Mapping[int, Sequence[Any]],
    candidates_by_page: Mapping[int, Sequence[Any]],
    page_texts: Mapping[int, str] | None,
    thresholds: Mapping[str, Any],
) -> None:
    """门③：**只在** raster / embedded_image 页上跑（文本 PDF 两侧是不同提取器）。"""

    gap_min = int(thresholds.get(TOKEN_GAP_MIN_KNOB, DEFAULT_THRESHOLDS[TOKEN_GAP_MIN_KNOB]))
    known_text_pages = None if page_texts is None else {int(key) for key in dict(page_texts)}
    metrics = {
        "token_pages_evaluated": 0,
        "token_pages_skipped_unknown_text": 0,
        "key_tokens": 0,
        "tokens_covered": 0,
        "tokens_unpaired": 0,
        "token_gaps": 0,
        "token_mismatches": 0,
    }
    for page in pages:
        render_kind = str(getattr(page, "render_kind", "") or "")
        if render_kind not in IMAGE_RENDER_KINDS:
            continue
        page_no = _page_no_of(page)
        spans = sorted(
            spans_by_page.get(page_no, ()),
            key=lambda span: (int(getattr(span, "ordinal", 0) or 0), str(getattr(span, "id", ""))),
        )
        local: list[tuple[Any, KeyToken, str]] = []
        for span in spans:
            text = normalize_for_compare(getattr(span, "text", "") or "")
            for token in extract_key_tokens(text):
                local.append((span, token, text))
        if not local:
            continue
        if known_text_pages is None or page_no not in known_text_pages:
            # 本地这一页**确有关键 token**，却没有 VLM 侧比较基线（调用方没传、投影也
            # 回填不到）⇒ 这一页是"**没查过**"：不但不报 gap，还要把整次评估登记为
            # 基础数据不全 ⇒ 决策强制 awaiting_evidence，绝不因为"没报案"回落 ready。
            metrics["token_pages_skipped_unknown_text"] += 1
            result.incomplete("token_comparison_not_evaluated")
            continue
        metrics["token_pages_evaluated"] += 1
        vlm_segments = _vlm_segments(
            page_no, page_texts=page_texts, candidates_by_page=candidates_by_page
        )
        index = segment_context_index(vlm_segments)
        vlm_tokens = segments_tokens(vlm_segments)
        metrics["key_tokens"] += len(local)
        gaps_here = 0
        mismatches_here = 0
        for span, token, text in local:
            context = token.context_key(text)
            matched = index.get(context, [])
            if len(matched) == 1:
                if token_values_equivalent(token.value_key, matched[0].value_key):
                    metrics["tokens_covered"] += 1
                else:
                    mismatches_here += 1
                    metrics["token_mismatches"] += 1
                    result.token_gaps.append(
                        TokenGap(
                            page=page_no,
                            token=token.text,
                            form=token.form,
                            reason="mismatch",
                            basis=(
                                f"local OCR and VLM disagree in the same context: "
                                f"{token.value_key} != {matched[0].value_key}"
                            ),
                            context=" | ".join(context),
                            value_key=token.value_key,
                            candidates=1,
                        )
                    )
                continue
            if len(matched) > 1:
                # 歧义上下文（≥2 候选）⇒ 不报，只计 unpaired
                metrics["tokens_unpaired"] += 1
                continue
            if any(
                token_values_equivalent(token.value_key, other.value_key)
                for other in vlm_tokens
            ):
                # 值在 VLM 侧出现过，只是上下文对不上 ⇒ 视为已覆盖但未配对
                metrics["tokens_unpaired"] += 1
                continue
            gaps_here += 1
            metrics["token_gaps"] += 1
            result.token_gaps.append(
                TokenGap(
                    page=page_no,
                    token=token.text,
                    form=token.form,
                    reason="uncovered",
                    basis=(
                        f"local OCR key token absent from VLM text and page field texts "
                        f"(span ordinal={int(getattr(span, 'ordinal', 0) or 0)})"
                    ),
                    context=" | ".join(context),
                    value_key=token.value_key,
                    candidates=0,
                )
            )
        if gaps_here >= gap_min:
            result.record(
                "token_coverage_gap",
                page=page_no,
                detail={
                    "basis": (
                        f"{gaps_here} local OCR key tokens uncovered by the VLM side "
                        f"(min {gap_min}; local tokens {len(local)})"
                    ),
                    "count": gaps_here,
                    "local_tokens": len(local),
                    "gap_min": gap_min,
                },
            )
        if mismatches_here:
            result.record(
                "token_value_mismatch",
                page=page_no,
                detail={
                    "basis": f"{mismatches_here} key tokens with different values in the same context",
                    "count": mismatches_here,
                },
            )
    result.metrics.update(metrics)


# ============================================================================
# 门⑤ 多页同字段冲突（+ 同页多值）
# ============================================================================


def _conflict_groups(
    candidates: Sequence[Any],
) -> list[tuple[tuple[str, str | None], dict[int, list[Any]]]]:
    grouped: dict[tuple[str, str | None], dict[int, list[Any]]] = {}
    for candidate in candidates:
        status = str(getattr(candidate, "status", "") or "")
        if status in CONFLICT_EXCLUDED_STATUSES or status not in CONFLICT_INCLUDED_STATUSES:
            continue
        field_key = str(getattr(candidate, "field_key", "") or "")
        if not field_key or field_key in CONFLICT_EXCLUDED_FIELD_KEYS:
            continue
        raw_page = getattr(candidate, "page_no", None)
        if raw_page is None:
            continue  # 文档级候选不参与"多页/同页"判定
        try:
            page_no = int(raw_page)
        except (TypeError, ValueError):  # pragma: no cover - 脏数据
            continue
        if page_no < 1:
            continue
        sheet_name = getattr(candidate, "sheet_name", None)
        grouped.setdefault((field_key, sheet_name), {}).setdefault(page_no, []).append(candidate)
    return sorted(grouped.items(), key=lambda item: (item[0][0], str(item[0][1] or "")))


def _value_labels(rows: Sequence[Any]) -> list[str]:
    """冲突涉及的值标签：**逐字**取候选原文（证据侧不改写；归一化只用于比较）。"""

    labels: list[str] = []
    for row in rows:
        raw = str(getattr(row, "raw_text", "") or "")
        labels.append(raw or str(getattr(row, "id", "")))
    return labels


def _apply_conflict_gate(
    result: QualityGateResult, *, candidates: Sequence[Any]
) -> None:
    metrics = {"conflict_groups": 0, "multi_page_conflicts": 0, "same_page_conflicts": 0}
    for (field_key, sheet_name), by_page in _conflict_groups(candidates):
        metrics["conflict_groups"] += 1
        page_keys: dict[int, tuple[str, ...]] = {}
        for page_no, rows in sorted(by_page.items()):
            keys = {
                tuple(candidate_value_keys(getattr(row, "normalized_value", None), getattr(row, "raw_text", "")))
                for row in rows
            }
            if len(keys) > 1:
                metrics["same_page_conflicts"] += 1
                labels = _value_labels(rows)
                result.conflicts.append(
                    ValueConflict(
                        field_key=field_key,
                        page=page_no,
                        pages=(page_no,),
                        values=tuple(dict.fromkeys(labels)),
                        candidates=tuple(str(getattr(row, "id", "")) for row in rows),
                        sheet_name=sheet_name,
                        scope="same_page",
                    )
                )
                result.record(
                    "same_page_value_conflict",
                    page=page_no,
                    detail={
                        "basis": (
                            f"field {field_key} has {len(keys)} distinct values on page {page_no}"
                        ),
                        "field_key": field_key,
                        "values": labels,
                    },
                )
            page_keys[page_no] = tuple(sorted(keys)[0]) if keys else ()
        if len(page_keys) < 2:
            continue
        distinct = {value for value in page_keys.values() if value}
        if len(distinct) < 2:
            continue
        metrics["multi_page_conflicts"] += 1
        pages = tuple(sorted(page_keys))
        rows_ordered = [row for page_no in pages for row in by_page[page_no]]
        labels = _value_labels(rows_ordered)
        result.conflicts.append(
            ValueConflict(
                field_key=field_key,
                page=max(pages),
                pages=pages,
                values=tuple(dict.fromkeys(labels)),
                candidates=tuple(str(getattr(row, "id", "")) for row in rows_ordered),
                sheet_name=sheet_name,
                scope="multi_page",
            )
        )
        result.record(
            "multi_page_value_conflict",
            page=max(pages),
            detail={
                "basis": f"field {field_key} has different values on pages {list(pages)}",
                "field_key": field_key,
                "pages": list(pages),
                "values": labels,
            },
        )
    result.metrics.update(metrics)


# ============================================================================
# 纯函数入口
# ============================================================================


def _group_by_page(rows: Iterable[Any]) -> dict[int, list[Any]]:
    grouped: dict[int, list[Any]] = {}
    for row in rows:
        try:
            page_no = int(getattr(row, "page_no", 0) or 0)
        except (TypeError, ValueError):  # pragma: no cover - 脏数据
            continue
        if page_no >= 1:
            grouped.setdefault(page_no, []).append(row)
    return grouped


def evaluate_document(
    *,
    revision: Any,
    run: Any = None,
    pages: Sequence[Any] = (),
    spans: Sequence[Any] = (),
    candidates: Sequence[Any] = (),
    page_texts: Mapping[int, str] | None = None,
    thresholds: Mapping[str, Any] | None = None,
    unreadable_pages: Iterable[int] = (),
    computed_at: datetime | None = None,
    previous_thresholds: Mapping[str, Any] | None = None,
) -> QualityGateResult:
    """**纯函数**：只看传进来的行，算出五条门的结果（不碰 session、不写库、不读文件）。

    ``page_texts`` 是本次运行**逐页的 VLM 原文**（``{page_no: text}``）。E4.2 刻意只把
    原文哈希与页区间投影到旧列，证据表里没有正文 ⇒ 门③ 的 VLM 侧由调用方（run 的
    持有者）传入；**不传 = 该门未评**（``metrics.token_pages_skipped_unknown_text``），
    **绝不**把"没查过"当成"缺失"。
    """

    resolved = dict(DEFAULT_THRESHOLDS)
    resolved.update({key: value for key, value in dict(thresholds or {}).items() if key in resolved})
    result = QualityGateResult(
        thresholds=resolved,
        computed_at=computed_at,
        previous_thresholds=dict(previous_thresholds) if previous_thresholds is not None else None,
    )
    pages = list(pages)
    spans = list(spans)
    candidates = list(candidates)
    pages_by_no = {_page_no_of(page): page for page in pages if _page_no_of(page) >= 1}
    spans_by_page = _group_by_page(spans)
    candidates_by_page = _group_by_page(candidates)
    single_page = len(pages_by_no) <= 1
    last_page = _last_page_no(pages)
    result.metrics.update(
        {
            "pages": len(pages),
            "spans": len(spans),
            "candidates": len(candidates),
            "expected_pages": int(getattr(revision, "page_count", 0) or 0),
        }
    )
    _apply_completeness_gate(
        result,
        revision=revision,
        run=run,
        pages=pages,
        pages_by_no=pages_by_no,
        unreadable_pages=unreadable_pages,
    )
    _apply_coverage_gate(
        result,
        pages=pages,
        spans_by_page=spans_by_page,
        page_texts=page_texts,
        thresholds=resolved,
        single_page=single_page,
    )
    _apply_region_gate(
        result,
        pages=pages,
        candidates=candidates,
        spans_by_page=spans_by_page,
        single_page=single_page,
        last_page=last_page,
        run=run,
        thresholds=resolved,
    )
    _apply_token_gate(
        result,
        pages=pages,
        spans_by_page=spans_by_page,
        candidates_by_page=candidates_by_page,
        page_texts=page_texts,
        thresholds=resolved,
    )
    _apply_conflict_gate(result, candidates=candidates)
    return result


# ============================================================================
# 落库接线（两处调用点各自已提交后、独立事务、**绝不 raise**）
# ============================================================================


def _load_pages(db: Session, revision: DocumentRevision) -> list[DocumentPage]:
    return list(
        db.execute(
            select(DocumentPage)
            .where(
                DocumentPage.tenant_id == revision.tenant_id,
                DocumentPage.revision_id == revision.id,
            )
            .order_by(DocumentPage.page_no)
        ).scalars()
    )


def _load_spans(db: Session, revision: DocumentRevision) -> list[EvidenceSpan]:
    return list(
        db.execute(
            select(EvidenceSpan)
            .where(
                EvidenceSpan.tenant_id == revision.tenant_id,
                EvidenceSpan.revision_id == revision.id,
            )
            .order_by(EvidenceSpan.page_no, EvidenceSpan.ordinal)
        ).scalars()
    )


def _load_candidates(db: Session, revision: DocumentRevision) -> list[FactCandidate]:
    return list(
        db.execute(
            select(FactCandidate)
            .where(
                FactCandidate.tenant_id == revision.tenant_id,
                FactCandidate.revision_id == revision.id,
            )
            .order_by(FactCandidate.page_no, FactCandidate.created_at)
        ).scalars()
    )


def _page_texts_baseline(
    document: Document, page_texts: Mapping[int, str] | None
) -> tuple[dict[int, str] | None, str]:
    """门③ 的 VLM 侧比较基线：**调用方本次 run 的原文优先，投影自证回填补缺**。

    返回 ``(page_texts, source)``；``source ∈ {"run", "run+projection", "projection",
    "run_empty", "unknown"}``。

    - **续跑档**：本次 run 只重读了一部分页，done 页的原文由投影补上 ⇒ 那些页的 span
      照常参与门③，不会"读了却没人评"；
    - **重算档**：没有本次 run 原文，全靠 :func:`evidence_projection.recover_page_texts`
      回填（只在 marker 自证描述的就是当前旧列文本时才回填）；
    - **回填不到** ⇒ ``unknown`` ⇒ 该门如实未评，由 ``token_comparison_not_evaluated``
      强制等证据，绝不把"没查过"当"缺失"、也绝不因为"没报案"回落 ``ready``。
    """

    provided = (
        {int(key): str(value or "") for key, value in dict(page_texts).items()}
        if page_texts
        else {}
    )
    try:
        recovered = {
            int(key): str(value or "")
            for key, value in dict(projection.recover_page_texts(document)).items()
        }
    except Exception:  # pragma: no cover - 回填失败一律按"没查过"
        recovered = {}
    merged = dict(recovered)
    merged.update(provided)  # 本次 run 的观测优先（哪怕值是空串 = "VLM 这一页没返回文本"）
    if provided and recovered:
        source = "run+projection"
    elif provided:
        source = "run"
    elif recovered:
        source = "projection"
    elif page_texts is not None:
        source = "run_empty"
    else:
        source = "unknown"
    if merged:
        return merged, source
    if page_texts is not None:
        return {}, source
    return None, source


def _unreadable_pages(pages: Sequence[DocumentPage]) -> set[int]:
    """图片页的图能不能解析（文件系统探测留在适配层，纯函数不读盘）。"""

    unreadable: set[int] = set()
    for page in pages:
        if str(getattr(page, "render_kind", "") or "") not in IMAGE_RENDER_KINDS:
            continue
        ref = getattr(page, "image_ref", None)
        if not ref:
            continue
        try:
            path = ingest.resolve_evidence_image_ref(ref)
        except Exception:
            unreadable.add(_page_no_of(page))
            continue
        if not path.exists():
            unreadable.add(_page_no_of(page))
    return unreadable


def _frozen_thresholds(run: Any) -> dict[str, Any] | None:
    config = getattr(run, "config", None) or {}
    frozen = config.get(QUALITY_CONFIG_KEY) if isinstance(config, Mapping) else None
    if isinstance(frozen, Mapping) and isinstance(frozen.get("thresholds"), Mapping):
        return dict(frozen["thresholds"])
    return None


def _conflict_payload(conflict: ValueConflict, candidates_by_id: Mapping[str, Any]) -> dict[str, Any]:
    rows = [candidates_by_id[key] for key in conflict.candidates if key in candidates_by_id]
    raw_text = " / ".join(str(getattr(row, "raw_text", "") or "") for row in rows)
    currencies = {
        str(getattr(row, "currency", "") or "") for row in rows if getattr(row, "currency", None)
    }
    currency = currencies.pop() if len(currencies) == 1 else None
    source_span_ids: list[str] = []
    for row in rows:
        for span_id in getattr(row, "source_span_ids", None) or []:
            source_span_ids.append(str(span_id))
    return {
        "field_key": conflict.field_key,
        "raw_text": raw_text,
        "page_no": conflict.page,
        "sheet_name": conflict.sheet_name,
        "currency": currency,
        "supporting_candidate_ids": [str(getattr(row, "id", "")) for row in rows],
        "source_span_ids": source_span_ids,
    }


def evaluate_and_record(
    db: Session,
    *,
    document: Document,
    revision: DocumentRevision | None = None,
    run: OcrRun | None = None,
    mode: str,
    recompute: bool = False,
    commit: bool = True,
    page_texts: Mapping[int, str] | None = None,
) -> dict[str, Any]:
    """评估并把结果 merge 进 ``ocr_runs.stats["quality"]``（**绝不 raise**）。

    - ``off`` 档**一次都不会被调用**（调用点前置判断）⇒ 旧链路逐字节不变；
    - ``shadow`` 档只写影子 run 的 stats（**不写 canonical**，官方结果零副作用）；
    - ``live`` 档额外把多页冲突落成 canonical ``conflicting``（``decided_by='system'``），
      复用 :func:`evidence_ingest_service.upsert_conflicting_canonical_fact`（与 E5 共槽）。
    - 门内部任何失败 ⇒ 只记 ``gate_error`` + ``gate_ran=False`` + ``awaiting_evidence``，
      **绝不上抛**（调用方的 OCR 结果不受影响）。
    """

    try:
        revision = revision or current_revision(db, document)
        if revision is None:
            return _gate_error_stats(db, document=document, run=run, error="no revision row (not checked)")
        run = run or ingest.latest_run(db, revision)
        if run is None:
            return _gate_error_stats(db, document=document, run=run, error="no run row (not checked)")
        pages = _load_pages(db, revision)
        spans = _load_spans(db, revision)
        candidates = _load_candidates(db, revision)
        frozen = None if recompute else _frozen_thresholds(run)
        previous = _frozen_thresholds(run) if recompute else None
        thresholds = frozen or load_thresholds(db, document.tenant_id)
        baseline_texts, baseline_source = _page_texts_baseline(document, page_texts)
        result = evaluate_document(
            revision=revision,
            run=run,
            pages=pages,
            spans=spans,
            candidates=candidates,
            page_texts=baseline_texts,
            thresholds=thresholds,
            unreadable_pages=_unreadable_pages(pages),
            computed_at=_utcnow(),
            previous_thresholds=previous if previous != thresholds else None,
        )
        result.metrics["page_texts_source"] = baseline_source
        stats = result.as_stats()
        config = dict(getattr(run, "config", None) or {})
        config[QUALITY_CONFIG_KEY] = {
            "gate_version": GATE_VERSION,
            "schema_version": QUALITY_SCHEMA_VERSION,
            "thresholds": dict(thresholds),
            "frozen_at": _iso(_utcnow()),
        }
        run.config = config
        run.stats = {**(getattr(run, "stats", None) or {}), QUALITY_STATS_KEY: stats}
        db.flush()
        if mode == ingest.MODE_LIVE:
            _write_conflicts(db, document=document, run=run, result=result, candidates=candidates)
        if commit:
            db.commit()
        return stats
    except Exception as exc:  # pragma: no cover - 门失败绝不能影响主流程
        logger.warning("quality gate evaluation failed (recorded, not raised): %s", exc, exc_info=True)
        try:
            db.rollback()
        except Exception:  # pragma: no cover
            pass
        return _gate_error_stats(db, document=document, run=run, error=str(exc), commit=commit)


def _write_conflicts(
    db: Session,
    *,
    document: Document,
    run: OcrRun,
    result: QualityGateResult,
    candidates: Sequence[FactCandidate],
) -> int:
    """多页冲突 ⇒ 文档级槽位的 canonical ``conflicting`` 裁决（两段式取代）。"""

    by_id = {str(getattr(row, "id", "")): row for row in candidates}
    written = 0
    for conflict in result.conflicts:
        if conflict.scope != "multi_page":
            continue
        payload = _conflict_payload(conflict, by_id)
        ingest.upsert_conflicting_canonical_fact(
            db,
            document,
            field_key=payload["field_key"],
            raw_text=payload["raw_text"],
            page_no=payload["page_no"],
            sheet_name=payload["sheet_name"],
            currency=payload["currency"],
            supporting_candidate_ids=payload["supporting_candidate_ids"],
            source_span_ids=payload["source_span_ids"],
            run=run,
        )
        written += 1
    return written


def _gate_error_stats(
    db: Session | None,
    *,
    document: Any,
    run: OcrRun | None,
    error: str,
    commit: bool = True,
) -> dict[str, Any]:
    """门失败 / 无法评估时的如实报告（``gate_ran=False`` ⇒ 决策强制等证据）。"""

    result = QualityGateResult(computed_at=_utcnow())
    result.incomplete("gate_error")
    result.metrics["error"] = str(error)[:300]
    stats = result.as_stats()
    if db is not None and run is not None:
        try:
            run.stats = {**(getattr(run, "stats", None) or {}), QUALITY_STATS_KEY: stats}
            db.flush()
            if commit:
                db.commit()
        except Exception:  # pragma: no cover - 连错误都写不进去时只留日志
            logger.warning("quality gate error report write failed", exc_info=True)
            try:
                db.rollback()
            except Exception:  # pragma: no cover
                pass
    return stats


# ============================================================================
# 导出
# ============================================================================

__all__ = [
    "CONFLICT_EXCLUDED_STATUSES",
    "CONFLICT_INCLUDED_STATUSES",
    "CONTEXT_CHARS",
    "COVERAGE_RATIO_KNOB",
    "CURRENCY_DISTANCE",
    "DEFAULT_THRESHOLDS",
    "GATE_VERSION",
    "IMAGE_RENDER_KINDS",
    "KeyToken",
    "LOW_CONFIDENCE_SPAN_CEILING",
    "LOW_CONFIDENCE_SPAN_MIN_KNOB",
    "LOW_CONFIDENCE_SPAN_RATIO_KNOB",
    "MAX_ANOMALIES",
    "MISSING_BASIS_PLACEHOLDER",
    "MIN_PAGES_FOR_COVERAGE",
    "QUALITY_ANOMALY_CODES",
    "QUALITY_CONFIG_KEY",
    "QUALITY_DECISIONS",
    "QUALITY_DECISION_BY_CODE",
    "QUALITY_INCOMPLETE_REASONS",
    "QUALITY_SCHEMA_VERSION",
    "QUALITY_SEVERITY_BY_CODE",
    "QUALITY_STATS_KEY",
    "QualityAnomaly",
    "QualityGateResult",
    "THRESHOLD_BOUNDS",
    "TOKEN_GAP_MIN_KNOB",
    "TokenGap",
    "ValueConflict",
    "candidate_value_keys",
    "comparable_value_key",
    "evaluate_and_record",
    "evaluate_document",
    "extract_key_tokens",
    "load_thresholds",
    "normalize_for_compare",
    "segment_context_index",
    "segments_tokens",
    "token_context_index",
    "token_values_equivalent",
]
