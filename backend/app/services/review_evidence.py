# -*- coding: utf-8 -*-
"""证据包（Evidence Bundle）：把单据的 OCR 结果整理成"可引用的事实清单"。

设计（判定架构 P1，替代"字段名投影"）：

- 判定不再以"字段名字符串相等"作为规则侧与单据侧的接头，而是把**单据事实连同出处**
  （所属文件、字段名、值、原文行、置信度）整包交给大模型；
- 大模型的结论必须**引用包内事实**（citations），并声明它做过的比较（checks），
  Python 验证门按同一份包逐条核对/重算——包是提示词与验证的**唯一真相**；
- 原文出处取 documents.ocr_text（文本型 PDF/DOCX 与图片 OCR 统一存放），
  若 ocr_layout 有对应行则附归一化 bbox，便于前端高亮与人工复核。

对外接口：
- build_evidence_bundle(docs)：构建证据包
- resolve_citation(bundle, doc, key, value)：验证一条引用
- resolve_operand(bundle, operand)：按 operand 语法取值（支持多单聚合）
- candidate_keys(bundle, field)：为规则侧字段名找单据侧等价键（提示 + 学习信号）
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final, Iterable, Optional

from sqlalchemy import select

from ..models import (
    CanonicalFact,
    Document,
    DocumentPage,
    DocumentRevision,
    EvidenceSpan,
    FactCandidate,
)
from .doc_normalizer import normalize_field_name, strip_unit_qualifier

logger = logging.getLogger(__name__)

# 事实条数上限（防超长上下文；超出时按"值非空 + 有原文"优先保留）
MAX_FACTS_PER_DOC = 160
MAX_TEXT_CHARS_PER_DOC = 6000
# 引用值允许"部分引用"（如整格 "部门负责人 李强；财务负责人 未签字" 只引用前半段）的最小长度
MIN_PARTIAL_CITATION_CHARS = 4
# 数字比较相对容差
_NUM_REL_TOL = 1e-6

_WS_RE = re.compile(r"[\s\u3000]+")
_PUNCT_RE = re.compile(r"[，,。；;：:、（）()\[\]【】\"'“”‘’]")


def _norm_text(value: Any) -> str:
    """文本归一：去空白与常见标点、统一大小写（用于引用比对，不改变原值）。"""
    return _PUNCT_RE.sub("", _WS_RE.sub("", str(value if value is not None else ""))).lower()


def _to_number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = _WS_RE.sub("", str(value)).replace(",", "").replace("，", "")
    text = text.lstrip("¥￥$€£").rstrip("%％")
    try:
        return float(text)
    except ValueError:
        return None


_LEADING_NUMBER_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?")


def _to_quantity(value: Any) -> Optional[float]:
    """宽松数量解析（仅用于 checks 的阈值/操作数）："30日" → 30、"1,234.50 元" → 1234.5。

    引用比对不用这个（避免把 "24HCSP000000123" 这类编号误当数字），
    只用于"模型声明的门槛值"与"证据包里的数量值"之间的重算。
    """
    strict = _to_number(value)
    if strict is not None:
        return strict
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip().replace(",", "").replace("，", "").lstrip("¥￥$€£")
    match = _LEADING_NUMBER_RE.match(text)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _values_equal(a: Any, b: Any) -> tuple[bool, bool]:
    """值比对。Returns (相等, 是否部分引用)。"""
    na, nb = _to_number(a), _to_number(b)
    if na is not None and nb is not None:
        if abs(na - nb) <= _NUM_REL_TOL * max(1.0, abs(na), abs(nb)):
            return True, False
        return False, False
    sa, sb = _norm_text(a), _norm_text(b)
    if not sa or not sb:
        return False, False
    if sa == sb:
        return True, False
    # 部分引用：引用的是原件片段（如整格里的一段）
    if len(sb) >= MIN_PARTIAL_CITATION_CHARS and sb in sa:
        return True, True
    return False, False


def _layout_lines(doc: Document) -> list[dict]:
    """展平 layout 里的行，并给每行补上 ``page``（Task E4.2 / Q7①）。

    写侧一直只有 ``{"version":1,"pages":[{"page":n,"lines":[...]}]}``，而旧读侧只认**顶层**
    ``layout["lines"]`` ⇒ ``_layout_lines`` 恒为 ``[]``、``_bbox_of`` 恒 None、**证据包从来没有
    bbox**（零测试覆盖）。这里按写侧结构展平，并**容忍**历史/第三方写入的顶层 ``lines``。
    """

    layout = doc.ocr_layout or {}
    if not isinstance(layout, dict):
        return []
    lines: list[dict] = []
    pages = layout.get("pages")
    if isinstance(pages, list):
        for entry in pages:
            if not isinstance(entry, dict):
                continue
            page_no = entry.get("page")
            page_lines = entry.get("lines")
            if not isinstance(page_lines, list):
                continue
            for line in page_lines:
                if not isinstance(line, dict) or not line.get("text"):
                    continue
                item = dict(line)
                if page_no is not None:
                    item["page"] = page_no
                lines.append(item)
    if not lines:
        top = layout.get("lines")
        if isinstance(top, list):
            lines = [x for x in top if isinstance(x, dict) and x.get("text")]
    return lines


def _match_span(
    text_lines: list[str],
    layout_lines: list[dict],
    key: str,
    value: Any,
) -> tuple[Optional[str], Optional[int], Optional[list[float]], Optional[int]]:
    """在原文里定位该字段的出处行：同一行含 key 与 value > 含 key > 含 value。

    Returns: ``(原文行, 行号, 归一化 bbox, 页号)``。
    """
    key_norm = _norm_text(key)
    val_norm = _norm_text(value)
    key_hit: Optional[tuple[str, int]] = None
    val_hit: Optional[tuple[str, int]] = None
    for idx, line in enumerate(text_lines, start=1):
        line_norm = _norm_text(line)
        if key_norm and key_norm in line_norm:
            if val_norm and val_norm in line_norm:
                return line, idx, _bbox_of(layout_lines, line), _page_of(layout_lines, line)
            if key_hit is None:
                key_hit = (line, idx)
            continue
        if val_hit is None and val_norm and len(val_norm) >= MIN_PARTIAL_CITATION_CHARS and val_norm in line_norm:
            val_hit = (line, idx)
    hit = key_hit or val_hit
    if hit is None:
        return None, None, None, None
    return hit[0], hit[1], _bbox_of(layout_lines, hit[0]), _page_of(layout_lines, hit[0])


def _hit_line(layout_lines: list[dict], text: str) -> Optional[dict]:
    target = _norm_text(text)
    if not target:
        return None
    for line in layout_lines:
        if _norm_text(line.get("text")) == target:
            return line
    for line in layout_lines:
        lt = _norm_text(line.get("text"))
        if lt and (lt in target or target in lt):
            return line
    return None


def _bbox_of(layout_lines: list[dict], text: str) -> Optional[list[float]]:
    line = _hit_line(layout_lines, text)
    if line is None:
        return None
    bbox = line.get("bbox")
    return list(bbox) if isinstance(bbox, (list, tuple)) and len(bbox) == 4 else None


def _page_of(layout_lines: list[dict], text: str) -> Optional[int]:
    """命中行所属页号（Q7①：事实带 ``page``，citation 才能落到页）。"""

    line = _hit_line(layout_lines, text)
    if line is None:
        return None
    page = line.get("page")
    try:
        return None if page is None else int(page)
    except (TypeError, ValueError):
        return None


def _doc_facts(doc: Document, text_lines: list[str], layout_lines: list[dict]) -> list[dict]:
    fields = doc.extracted_fields or {}
    facts: list[dict] = []
    # 文档级事实：印章判断（has_stamp）是 OCR 的直接结论，也要能被引用与重算
    if doc.has_stamp is not None:
        facts.append({"key": "has_stamp", "value": bool(doc.has_stamp), "source": "doc_attribute"})
    # 签字/用印类字段：派生出"角色 → 签字"的可引用事实（忽略"未签字"这类否定表述），
    # 让"部门负责人已签、财务负责人未签"变成 LLM 可引用、机器可重算的证据。
    try:
        from .graph_review_service import iter_signature_roles  # 延迟导入避免循环

        for role, signer in iter_signature_roles(fields):
            derived = f"签字角色:{role}"
            if derived in fields:
                continue
            facts.append(
                {"key": derived, "value": signer, "derived_from": "signature_role"}
            )
    except Exception:  # pragma: no cover - 派生失败不影响主流程
        pass
    for key, value in fields.items():
        if not key or str(key).startswith("__"):
            continue
        if value is None or not str(value).strip():
            continue
        raw, line_no, bbox, page_no = _match_span(text_lines, layout_lines, str(key), value)
        fact: dict = {"key": str(key), "value": value}
        if raw:
            fact["raw"] = raw
        if line_no is not None:
            fact["line"] = line_no
        if bbox:
            fact["bbox"] = bbox
        if page_no is not None:
            fact["page"] = page_no
        facts.append(fact)
    # 优先保留有原文出处的事实（可引用性更强）
    if len(facts) > MAX_FACTS_PER_DOC:
        facts.sort(key=lambda f: 0 if f.get("raw") else 1)
        facts = facts[:MAX_FACTS_PER_DOC]
    return facts


def build_evidence_bundle(docs: Iterable[Document]) -> dict:
    """构建证据包。Returns {docs: [...], index: {...}, stats: {...}}。"""
    doc_entries: list[dict] = []
    index: dict[str, list[dict]] = {}
    for doc in docs:
        text = doc.ocr_text or ""
        text_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        layout_lines = _layout_lines(doc)
        facts = _doc_facts(doc, text_lines, layout_lines)
        entry = {
            "doc_id": str(getattr(doc, "id", "") or ""),
            "file_name": doc.file_name,
            "doc_type": doc.doc_type,
            "has_stamp": doc.has_stamp,
            "ocr_confidence": round(float(doc.ocr_confidence or 0.0), 2),
            "facts": facts,
        }
        if text and not facts:
            # 无结构化字段的定性材料（如纯文本说明），保留原文供定性判断
            entry["text_excerpt"] = text[:MAX_TEXT_CHARS_PER_DOC]
        doc_entries.append(entry)
        for fact in facts:
            index.setdefault(fact["key"], []).append(
                {"doc": doc.file_name, "doc_type": doc.doc_type, "value": fact["value"]}
            )
            base = strip_unit_qualifier(fact["key"])
            if base and base != fact["key"]:
                index.setdefault(base, []).append(
                    {
                        "doc": doc.file_name,
                        "doc_type": doc.doc_type,
                        "value": fact["value"],
                        "via_key": fact["key"],
                    }
                )
    bundle = {
        "docs": doc_entries,
        "index": index,
        "stats": {
            "docs": len(doc_entries),
            "facts": sum(len(d["facts"]) for d in doc_entries),
            "facts_with_raw": sum(
                1 for d in doc_entries for f in d["facts"] if f.get("raw")
            ),
        },
    }
    return bundle


# ============ 引用解析与验证 ============

def _facts_for_doc(bundle: dict, doc_name: str | None) -> list[dict]:
    out: list[dict] = []
    for entry in bundle.get("docs") or []:
        if doc_name and entry.get("file_name") != doc_name:
            continue
        for fact in entry.get("facts") or []:
            out.append({**fact, "doc": entry.get("file_name"), "doc_type": entry.get("doc_type")})
    return out


def candidate_keys(bundle: dict, field: str) -> list[dict]:
    """为规则侧字段名找单据侧等价键（单位/括号差异 + 完全同名）。"""
    base = strip_unit_qualifier(field)
    target = normalize_field_name(field)
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for entry in bundle.get("docs") or []:
        for fact in entry.get("facts") or []:
            key = normalize_field_name(fact.get("key"))
            if key == target:
                continue
            if strip_unit_qualifier(fact.get("key")) == base:
                marker = (entry["file_name"], fact["key"])
                if marker in seen:
                    continue
                seen.add(marker)
                out.append(
                    {
                        "doc": entry["file_name"],
                        "key": fact["key"],
                        "value": fact["value"],
                    }
                )
    return out


def resolve_citation(bundle: dict, doc: Any, key: Any, value: Any) -> dict:
    """验证一条引用。Returns {ok, reason, partial, fact_key, resolved_via}。

    - doc 必须指向包内单据；key 必须能落到该单据的事实（支持单位/括号等价键）；
    - value 必须与事实值一致（数值等值，或原文片段的部分引用）。
    """
    doc_name = str(doc or "").strip()
    key_name = str(key or "").strip()
    if not key_name:
        return {"ok": False, "reason": "citation_key_missing"}
    scoped = _facts_for_doc(bundle, doc_name or None)
    if doc_name and not scoped:
        return {"ok": False, "reason": f"citation_doc_not_found:{doc_name}"}
    if not scoped:
        return {"ok": False, "reason": "bundle_has_no_facts"}

    exact = [f for f in scoped if normalize_field_name(f["key"]) == normalize_field_name(key_name)]
    resolved_via = None
    if not exact:
        base = strip_unit_qualifier(key_name)
        exact = [f for f in scoped if strip_unit_qualifier(f["key"]) == base]
        if exact:
            resolved_via = exact[0]["key"]
    if not exact:
        # 允许"字段名互为包含"（如 所属公司 vs 所属公司名称）
        contains = [
            f
            for f in scoped
            if len(normalize_field_name(key_name)) >= 3
            and (
                normalize_field_name(key_name) in normalize_field_name(f["key"])
                or normalize_field_name(f["key"]) in normalize_field_name(key_name)
            )
        ]
        if len(contains) == 1:
            exact = contains
            resolved_via = contains[0]["key"]
    if not exact:
        return {"ok": False, "reason": f"citation_key_not_found:{key_name}"}
    if value is None or not str(value).strip():
        return {
            "ok": False,
            "reason": f"citation_value_missing:{key_name}",
            "fact_key": exact[0]["key"],
        }
    for fact in exact:
        same, partial = _values_equal(fact.get("value"), value)
        if same:
            return {
                "ok": True,
                "reason": "partial_value" if partial else "ok",
                "partial": partial,
                "fact_key": fact["key"],
                "fact_value": fact.get("value"),
                "doc": fact.get("doc"),
                "doc_type": fact.get("doc_type"),
                "resolved_via": resolved_via,
            }
    return {
        "ok": False,
        "reason": f"citation_value_mismatch:{key_name}",
        "fact_key": exact[0]["key"],
        "fact_value": exact[0].get("value"),
    }


# ============ operand 取值（checks 重算用） ============

_AGGREGATES = ("sum", "count", "min", "max", "first", "any", "all")

_TRUE_WORDS = ("true", "1", "是", "有", "已", "yes", "y")
_FALSE_WORDS = ("false", "0", "否", "无", "未", "no", "n", "")


def _as_bool(value: Any) -> Optional[bool]:
    """布尔/是否类取值：True/False、true/false、是/否 等。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in _TRUE_WORDS:
        return True
    if text in _FALSE_WORDS:
        return False
    return None


def resolve_operand(bundle: dict, operand: Any) -> tuple[Any, Optional[str]]:
    """解析 check 的操作数。Returns (值, 错误码)。

    operand 语法：
      标量（数字/字符串）→ 原样；
      {"cite": "字段名", "doc"?: "文件名", "doc_type"?: "类型",
       "aggregate"?: "sum|count|min|max|first|any", "index"?: 0}
      {"date_diff": {"from": OPERAND, "to": OPERAND}} → 两个日期相差的天数（to - from），
        用于"…与…的间隔不得超过 N 日"这类区间规则。
    aggregate 用于多张同类型单据（如发票价税合计求和）；多值且未声明聚合 → 报歧义，
    由大模型补 aggregate 后重试（而不是由 Python 猜）。
    """
    if not isinstance(operand, dict):
        return operand, None
    if "date_diff" in operand:
        spec = operand.get("date_diff") or {}
        if not isinstance(spec, dict):
            return None, "operand_date_diff_invalid"
        start, err = resolve_operand(bundle, spec.get("from"))
        if err:
            return None, err
        end, err = resolve_operand(bundle, spec.get("to"))
        if err:
            return None, err
        first, second = _as_iso_date(start), _as_iso_date(end)
        if first is None or second is None:
            return None, "operand_date_diff_not_date"
        try:
            from datetime import date as _date

            delta = (_date.fromisoformat(second) - _date.fromisoformat(first)).days
        except ValueError:
            return None, "operand_date_diff_not_date"
        return float(delta), None
    cite = str(operand.get("cite") or "").strip()
    if not cite:
        return None, "operand_cite_missing"
    if cite in ("*", "__docs__"):
        # 单据计数：{"cite": "*", "doc_type": "行程单", "aggregate": "count"}
        entries = [
            d
            for d in (bundle.get("docs") or [])
            if (not operand.get("doc") or d.get("file_name") == operand.get("doc"))
            and (not operand.get("doc_type") or d.get("doc_type") == operand.get("doc_type"))
        ]
        return len(entries), None
    doc_filter = str(operand.get("doc") or "").strip() or None
    type_filter = str(operand.get("doc_type") or "").strip() or None
    aggregate = str(operand.get("aggregate") or "").strip().lower()
    facts = [
        f
        for f in _facts_for_doc(bundle, doc_filter)
        if not type_filter or f.get("doc_type") == type_filter
    ]
    matched = [
        f
        for f in facts
        if normalize_field_name(f["key"]) == normalize_field_name(cite)
        or strip_unit_qualifier(f["key"]) == strip_unit_qualifier(cite)
    ]
    if not matched:
        # 复合字段表达式（如 金额+税额、件数*数量）：按同一份单据的原子字段求值
        expr_value, expr_err = _eval_expression_operand(
            bundle, cite, doc_filter, type_filter, aggregate
        )
        if expr_err:
            return None, expr_err
        if expr_value is not None:
            return expr_value, None
        return None, f"operand_not_found:{cite}"
    if "index" in operand:
        try:
            idx = int(operand["index"])
        except (TypeError, ValueError):
            return None, f"operand_index_invalid:{cite}"
        if not (0 <= idx < len(matched)):
            return None, f"operand_index_out_of_range:{cite}"
        return matched[idx].get("value"), None
    if len(matched) == 1:
        return matched[0].get("value"), None
    if not aggregate:
        return None, f"operand_ambiguous:{cite}"
    if aggregate not in _AGGREGATES:
        return None, f"operand_aggregate_unsupported:{aggregate}"
    values = [f.get("value") for f in matched]
    if aggregate == "count":
        return len(values), None
    if aggregate == "first":
        return values[0], None
    if aggregate == "any":
        return values, None
    if aggregate == "all":
        # 布尔/是否类字段（如 has_stamp）：all=全部为真
        flags = [_as_bool(v) for v in values]
        if all(f is not None for f in flags):
            return all(flags), None  # type: ignore[arg-type]
        # 文本/数值类字段：all=多张单据取值是否一致；一致返回该值，不一致返回 None
        # （模型用它表达"每张发票的购货方都应与报销单所属公司一致"）
        normalized = {_norm_text(v) for v in values}
        return (values[0] if len(normalized) == 1 else None), None
    nums = [_to_number(v) for v in values]
    if any(n is None for n in nums):
        if aggregate in ("min", "max"):
            # 日期类字段（ISO 字符串可直接比大小）：min=最早、max=最晚
            dates = [_as_iso_date(v) for v in values]
            if all(d is not None for d in dates):
                return (min(dates) if aggregate == "min" else max(dates)), None
        if aggregate in ("min", "max", "sum"):
            return None, f"operand_not_numeric:{cite}"
        return values, None
    if aggregate == "sum":
        return sum(nums), None  # type: ignore[arg-type]
    if aggregate == "min":
        return min(nums), None  # type: ignore[arg-type]
    return max(nums), None  # type: ignore[arg-type]


def _eval_expression_operand(
    bundle: dict,
    expr: str,
    doc_filter: Optional[str],
    type_filter: Optional[str],
    aggregate: str = "",
) -> tuple[Optional[float], Optional[str]]:
    """把"金额+税额"这类复合字段表达式按单据原子字段求值。

    复用图谱引擎的拆词/求值（严格规则：`*`/`×` 直接当乘号，`+`/`-`/`/` 需两侧空白）；
    严格规则拆不动时再按"每个原子都是本单据字段"宽松拆一次（规则文本里常写"金额+税额"）。
    多张单据时按 aggregate 汇总；未声明聚合 → 报歧义（要求模型补 aggregate）。
    """
    text = str(expr or "")
    if not any(op in text for op in ("*", "×", "+", "/", "-", "－")):
        return None, None
    by_doc: dict[str, dict] = {}
    for fact in _facts_for_doc(bundle, doc_filter):
        if type_filter and fact.get("doc_type") != type_filter:
            continue
        by_doc.setdefault(str(fact.get("doc")), {})[str(fact.get("key"))] = fact.get("value")
    if not by_doc:
        return None, None
    values: list[float] = []
    for fields in by_doc.values():
        value = _eval_strict(fields, text)
        if value is None:
            value = _eval_loose(fields, text)
        if value is None:
            return None, None
        values.append(float(value))
    if len(values) == 1:
        return values[0], None
    if aggregate == "sum":
        return sum(values), None
    if aggregate == "count":
        return len(values), None
    if aggregate == "min":
        return min(values), None
    if aggregate == "max":
        return max(values), None
    if aggregate in ("first", "any"):
        return (values[0] if aggregate == "first" else values), None
    return None, f"operand_ambiguous:{expr}"


def _eval_strict(fields: dict, expr: str) -> Optional[float]:
    try:
        from .graph_review_service import _eval_field_expression  # 延迟导入避免循环

        shim = _BundleDoc(fields)
        value, _missing = _eval_field_expression(shim, expr)
        return value if isinstance(value, (int, float)) else None
    except Exception:
        return None


def _eval_loose(fields: dict, expr: str) -> Optional[float]:
    """宽松表达式：+ - / 两侧无空白时，逐段要求"是同一份单据的数值字段"再计算。"""
    parts = re.split(r"([+\-－/])", str(expr))
    if len(parts) < 3 or len(parts) % 2 == 0:
        return None
    nums: list[float] = []
    ops: list[str] = []
    for index, token in enumerate(parts):
        if index % 2 == 0:
            value = _to_number(fields.get(token.strip()))
            if value is None:
                return None
            nums.append(value)
        else:
            ops.append({"－": "-"}.get(token, token))
    total = nums[0]
    for op, nxt in zip(ops, nums[1:]):
        if op == "+":
            total += nxt
        elif op == "-":
            total -= nxt
        elif op == "/" and nxt:
            total /= nxt
        else:
            return None
    return total


class _BundleDoc:
    """把证据包里的字段映射成 _eval_field_expression 需要的 Document 形状。"""

    def __init__(self, fields: dict):
        self.fields = dict(fields)
        self.extracted_fields = self.fields


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{1,2}-\d{1,2}")


def _as_iso_date(value: Any) -> Optional[str]:
    """把值识别成 ISO 日期字符串（日期排序按 ISO 字符串比较即可，无需转 datetime）。"""
    text = str(value).strip()
    if not _ISO_DATE_RE.match(text):
        return None
    return text[:10]


# ============ checks 重算（验证门的核心） ============

_CHECK_OPS = ("lt", "le", "gt", "ge", "eq", "ne", "contains", "in", "exists", "absent")

_CHECK_FUNCS = {
    "lt": lambda a, b: a < b,
    "le": lambda a, b: a <= b,
    "gt": lambda a, b: a > b,
    "ge": lambda a, b: a >= b,
    "eq": lambda a, b: a == b,
    "ne": lambda a, b: a != b,
    "contains": lambda a, b: str(b) in str(a),
    "in": lambda a, b: str(a) in str(b),
}


def evaluate_check(bundle: dict, check: dict) -> dict:
    """按证据包重算一条 check。Returns {ok, computed, reason}。

    ok=False 且 reason 为 *_mismatch 时，代表大模型声明的结论与证据包算出来的不符
    （验证门据此打回并要求重判）。
    """
    if not isinstance(check, dict):
        return {"ok": False, "reason": "check_invalid"}
    op = str(check.get("op") or "").strip().lower()
    if op not in _CHECK_OPS:
        return {"ok": False, "reason": f"check_op_unsupported:{op or '-'}"}
    declared = check.get("ok")
    if not isinstance(declared, bool):
        return {"ok": False, "reason": "check_ok_missing"}

    left, err = resolve_operand(bundle, check.get("left"))
    if op in ("exists", "absent"):
        # "字段不存在"本身就是存在性判断的依据，不当作操作数解析失败
        if err and err.startswith("operand_not_found"):
            present = False
        elif err:
            return {"ok": False, "reason": err}
        else:
            present = bool(left) and str(left).strip() not in ("", "None")
        computed = present if op == "exists" else not present
        if computed != declared:
            return {
                "ok": False,
                "reason": "check_recompute_mismatch",
                "computed": computed,
            }
        return {"ok": True, "computed": computed}
    if err:
        return {"ok": False, "reason": err}

    right, err = resolve_operand(bundle, check.get("right"))
    if err:
        return {"ok": False, "reason": err}
    func = _CHECK_FUNCS.get(op)
    if func is None:
        return {"ok": False, "reason": f"check_op_unsupported:{op}"}
    try:
        if op in ("eq", "ne"):
            same, _partial = _values_equal(left, right)
            computed = same if op == "eq" else not same
        elif op in ("lt", "le", "gt", "ge"):
            ln, rn = _to_number(left), _to_number(right)
            if ln is not None and rn is not None:
                computed = bool(func(ln, rn))
            else:
                # 先按日期比（ISO 日期必须先判定，否则 "2026-04-25" 会被宽松数量解析
                # 当成 2026 这个数字，得到错误结论）
                ld, rd = _as_iso_date(left), _as_iso_date(right)
                if ld is not None and rd is not None:
                    computed = bool(func(ld, rd))
                else:
                    # 容错：阈值可能写成 "30日"/"1,234.50 元" 这类带单位的数量
                    lq, rq = _to_quantity(left), _to_quantity(right)
                    if lq is not None and rq is not None:
                        computed = bool(func(lq, rq))
                    else:
                        return {"ok": False, "reason": f"check_not_comparable:{op}"}
        else:
            computed = bool(func(left, right))
    except Exception as e:  # pragma: no cover - 防御
        return {"ok": False, "reason": f"check_eval_error:{e}"}
    if computed != declared:
        return {
            "ok": False,
            "reason": "check_recompute_mismatch",
            "computed": computed,
            "left": left,
            "right": right,
        }
    return {"ok": True, "computed": computed}


def bundle_payload(bundle: dict, *, max_chars: int = 60000) -> dict:
    """给提示词用的紧凑包（超长时按单据裁剪原文，不裁剪字段事实）。"""
    payload = {"docs": [], "stats": bundle.get("stats")}
    for entry in bundle.get("docs") or []:
        item = {k: v for k, v in entry.items() if k != "text_excerpt"}
        if entry.get("text_excerpt"):
            item["text_excerpt"] = str(entry["text_excerpt"])[:2000]
        payload["docs"].append(item)
    import json as _json

    if len(_json.dumps(payload, ensure_ascii=False, default=str)) > max_chars:
        for item in payload["docs"]:
            item.pop("text_excerpt", None)
    return payload


# ============================================================================
# Task E5.3：Evidence Bundle V2 与不可变 Citation
#
# 判定不再"按字段名猜引用"，而是**引用证据行的 ID**：
#
# - 模型只提供 ``{fact_id, span_ids?}``（可选 ``rule_field`` 便于留痕）；
#   ``page`` / ``bbox`` / ``raw`` / ``normalized`` / ``document_revision_id``
#   **一律由投影器从证据表写**，模型自报的这些键不被采用（给错仍取 DB 值并记
#   ``payload_mismatch``）——**不伪造是结构性的，不靠过滤**；
# - 字段名的**包含匹配只允许出现在召回函数**（:func:`recall_facts_v2`），
#   绝不进入校验/审计链（旧链路的污染点在 V1 的 ``resolve_citation``：V2 永不调用它）；
# - 整个 V2 读路径**不碰旧投影列**、**零 ``CanonicalFact`` 写**、**不 import
#   ``graph_review_service``**（甩掉手写角色/否定词表，红线 1 的"触即迁"）。
# ============================================================================

#: 开关：**复用既有 mode 键**（``MODE_KEYS`` 恒 10，零新 KNOB）。
BUNDLE_MODE_KEY: Final[str] = "review.evidence_bundle_v2_mode"

BUNDLE_MODE_OFF: Final[str] = "off"
BUNDLE_MODE_SHADOW: Final[str] = "shadow"
BUNDLE_MODE_CANARY: Final[str] = "canary"
BUNDLE_MODE_ON: Final[str] = "on"
BUNDLE_MODES: Final[tuple[str, ...]] = (
    BUNDLE_MODE_OFF,
    BUNDLE_MODE_SHADOW,
    BUNDLE_MODE_CANARY,
    BUNDLE_MODE_ON,
)
#: V2 权威档（``shadow`` 仍是 V1 权威 + V2 dry-run）。
BUNDLE_V2_MODES: Final[tuple[str, ...]] = (BUNDLE_MODE_CANARY, BUNDLE_MODE_ON)

BUNDLE_SCHEMA_VERSION: Final[str] = "evidence_bundle/2"
CITATION_SCHEMA_VERSION: Final[str] = "2"

#: V2 引用元素的**必填 7 键**（模型只能提供 ``fact_id`` / ``span_ids``）。
CITATION_REQUIRED_KEYS: Final[tuple[str, ...]] = (
    "fact_id",
    "span_ids",
    "document_revision_id",
    "page",
    "bbox",
    "raw",
    "normalized",
)
#: 其余全部键**只由投影器写**（审计面）。
CITATION_AUDIT_KEYS: Final[tuple[str, ...]] = (
    "schema_version",
    "canonical_fact_id",
    "field_key",
    "fact_type",
    "evidence_grade",
    "page_suppressed",
    "bbox_source",
    "value_origin",
    "rule_field",
    "payload_mismatch",
)
#: 引用元素的**键闭集**（多一个键即违规；前端泛化渲染，所以闭集必须自证）。
CITATION_KEYS: Final[tuple[str, ...]] = CITATION_REQUIRED_KEYS + CITATION_AUDIT_KEYS
#: ``citation_resolution`` 元素键闭集（**没有 ``resolved_via``**：那是 V1 的字段名消解产物）。
CITATION_RESOLUTION_KEYS: Final[tuple[str, ...]] = CITATION_KEYS + ("reason", "ok")
#: 模型**允许**提供的键（其余一律忽略并记 ``payload_mismatch``）。
MODEL_CITATION_KEYS: Final[tuple[str, ...]] = ("fact_id", "span_ids", "rule_field")

PAGE_SUPPRESSED_CONTAINER: Final[str] = "container_page"
PAGE_SUPPRESSED_ROW_MISSING: Final[str] = "page_row_missing"
PAGE_SUPPRESSED_NO_REVISION: Final[str] = "document_without_revision"

GRADE_VERBATIM: Final[str] = "verbatim"
GRADE_FIELD_ONLY: Final[str] = "field_only"
EVIDENCE_GRADES: Final[tuple[str, ...]] = (GRADE_VERBATIM, GRADE_FIELD_ONLY)

#: 单条判定允许的引用上限（超限**丢弃 grade 最低者并记账**，绝不静默）。
MAX_CITATIONS_PER_VERDICT: Final[int] = 20

#: 引用/操作数**拒收码闭集**（``snake_case``；跨租户与跨合同**共用** ``fact_not_found``
#: ⇒ 不给出跨租户存在性预言机）。
CITATION_REJECT_CODES: Final[tuple[str, ...]] = (
    "citation_not_object",
    "citation_fact_id_missing",
    "fact_not_found",
    "document_without_revision",
    "revision_mismatch",
    "fact_not_present",
    "legacy_only",
    "span_not_found",
    "not_selected_by_canonical",
    "citation_tampered",
    "not_replayable",
    "normalized_mismatch",
)

OPERAND_REJECT_CODES: Final[tuple[str, ...]] = (
    "operand_cite_missing",
    "operand_not_found",
    "operand_status_not_present",
    "operand_legacy_only",
    "operand_not_replayable",
    "operand_conflicting",
    "operand_index_invalid",
    "operand_index_out_of_range",
    "operand_aggregate_unsupported",
    "operand_not_numeric",
    "operand_date_diff_invalid",
    "operand_date_diff_not_date",
    "operand_fact_not_found",
    # 有裁决但作用域（页 / 工作表）与操作数对不上 ⇒ **显式报错**，绝不静默回落候选
    "operand_canonical_scope_ambiguous",
)

#: V2 判定面**禁止**的 check 算子：``absent``（"票面没有"属 E5.4 的缺口闭环，E5.3 不判不写）。
CHECK_OP_FORBIDDEN_IN_V2: Final[str] = "absent"

# ---- check 拒收码**闭集**（消费方可以穷举；跨模块只引用常量，不写字面量）----
CHECK_INVALID: Final[str] = "check_invalid"
CHECK_OK_MISSING: Final[str] = "check_ok_missing"
CHECK_OP_UNSUPPORTED: Final[str] = "check_op_unsupported"
CHECK_OP_ABSENT_FORBIDDEN: Final[str] = "check_op_absent_forbidden"
#: ``left`` 不是证据形状（``{fact_id|cite|date_diff}``）⇒ 拒收（纯标量比较没有证据底座）
CHECK_LEFT_NOT_EVIDENCE: Final[str] = "check_left_not_evidence"
#: 这条 check **一条证据行都没读到** ⇒ 拒收（"操作数只来自 DB"是结构性的，靠过滤不算数）
CHECK_NOT_EVIDENCE_BACKED: Final[str] = "check_not_evidence_backed"
CHECK_RECOMPUTE_MISMATCH: Final[str] = "check_recompute_mismatch"
CHECK_NOT_COMPARABLE: Final[str] = "check_not_comparable"
CHECK_EVAL_ERROR: Final[str] = "check_eval_error"

CHECK_REJECT_CODES: Final[tuple[str, ...]] = (
    CHECK_INVALID,
    CHECK_OK_MISSING,
    CHECK_OP_UNSUPPORTED,
    CHECK_OP_ABSENT_FORBIDDEN,
    CHECK_LEFT_NOT_EVIDENCE,
    CHECK_NOT_EVIDENCE_BACKED,
    CHECK_RECOMPUTE_MISMATCH,
    CHECK_NOT_COMPARABLE,
    CHECK_EVAL_ERROR,
)

#: 操作数里"能指向证据行"的键（缺一不可地决定"这是不是证据形状的操作数"）。
EVIDENCE_OPERAND_KEYS: Final[tuple[str, ...]] = ("fact_id", "cite", "date_diff")

#: V2 入口函数（AST 守卫面）：旧列名在这些函数里**零命中**，``graph_review_service`` 零 import。
V2_BUNDLE_FUNCTIONS: Final[tuple[str, ...]] = (
    "resolve_bundle_mode",
    "_current_revisions",
    "load_case_evidence",
    "build_evidence_bundle_v2",
    "bundle_payload_v2",
    "_project_fact_v2",
    "_citation_body_v2",
    "_page_of_fact",
    "_bbox_of_spans",
    "_evidence_grade",
    "_spans_of_fact",
)
V2_CITATION_FUNCTIONS: Final[tuple[str, ...]] = (
    "project_citation",
    "resolve_citation_v2",
)
V2_VERDICT_FUNCTIONS: Final[tuple[str, ...]] = V2_CITATION_FUNCTIONS + (
    "recall_facts_v2",
    "resolve_operand_v2",
    "evaluate_check_v2",
)
#: 包含匹配**唯一允许**出现的地方（召回面；含 V1 的候选召回函数与 V1 旧引用消解）。
RECALL_ALLOWED_FUNCTIONS: Final[tuple[str, ...]] = (
    "candidate_keys",
    "resolve_citation",
    "recall_facts_v2",
)
#: V1 审计链函数（AST 哈希冻结；本 Task 一个字节都不改）。
V1_FROZEN_FUNCTIONS: Final[tuple[str, ...]] = (
    "_doc_facts",
    "build_evidence_bundle",
    "candidate_keys",
    "resolve_citation",
    "resolve_operand",
    "evaluate_check",
)


# ============================================================================
# 模式解析（只读任务启动快照；fail-closed）
# ============================================================================


def _declared_bundle_mode(flags_snapshot: Any) -> str:
    """从启动快照读**声明**档位（非法值/缺键/Kill Switch ⇒ ``off``）。"""

    from . import review_version_pin  # 延迟导入避免环

    view = review_version_pin.stored_flags_view(flags_snapshot)
    if view.kill_switch:
        return BUNDLE_MODE_OFF
    effective = str(view.modes.get(BUNDLE_MODE_KEY) or "").strip().lower()
    return effective if effective in BUNDLE_MODES else BUNDLE_MODE_OFF


def resolve_bundle_mode(
    flags_snapshot: Any = None,
    *,
    db: Any = None,
    tenant_id: Any = None,
    contract_id: Any = None,
) -> str:
    """解析 V2 bundle 档位：``db`` / ``tenant_id`` / 合同任一缺失 ⇒ **强制 off**。

    强制 off 是硬约束（不是优化）：没有案件作用域就不可能在证据表里自证
    "这条 fact 属于本案"，此时唯一诚实的档位是旧链路。
    """

    if db is None or tenant_id is None or contract_id is None:
        return BUNDLE_MODE_OFF
    return _declared_bundle_mode(flags_snapshot)


def mode_is_v2(mode: Any) -> bool:
    return str(mode) in BUNDLE_V2_MODES


def mode_is_shadow(mode: Any) -> bool:
    return str(mode) == BUNDLE_MODE_SHADOW


# ============================================================================
# 案件作用域与证据索引（**一次性批量取全**，避免 N+1）
# ============================================================================


@dataclass(frozen=True)
class CaseScope:
    """本案的证据作用域：哪些文档、各自**当前修订**（``MAX(revision_no)``）。"""

    tenant_id: Any
    contract_id: Any
    #: document_id(str) → 当前修订 id(str)
    revision_ids: Mapping[str, str]
    #: document_id(str) → (file_name, doc_type)
    document_names: Mapping[str, tuple[str, str]]
    #: 有文档但**没有修订**的（引用一律 ``document_without_revision``）
    missing_revision: tuple[str, ...] = ()

    @property
    def document_ids(self) -> tuple[str, ...]:
        return tuple(self.document_names.keys())

    def revision_of(self, document_id: Any) -> Optional[str]:
        return self.revision_ids.get(str(document_id))


@dataclass(frozen=True)
class CaseEvidence:
    """本案证据索引（纯数据；运行期状态不在这里）。"""

    scope: CaseScope
    facts: Mapping[str, Any]
    spans: Mapping[str, Any]
    span_ids_by_fact: Mapping[str, tuple[str, ...]]
    canonicals: Mapping[str, Any]
    #: document_id(str) → 该文档的 active canonical（等价字段名 / 页级作用域匹配用）
    canonicals_by_document: Mapping[str, tuple[Any, ...]]
    pages: Mapping[str, Any]
    revisions: Mapping[str, Any]
    bundle: Mapping[str, Any]
    #: 非当前修订的候选（**不进引用面**，只计数：修订不符的原因留痕）
    stale_facts: int = 0


def _as_str(value: Any) -> str:
    return "" if value is None else str(value)


def _field_names_equivalent(left: Any, right: Any) -> bool:
    """字段名等价（与候选面**同一套**口径）：归一相等，或去单位/括号限定后相等。

    **不含包含匹配**：包含关系只允许出现在召回函数（``RECALL_ALLOWED_FUNCTIONS``）。
    """

    left_key, right_key = normalize_field_name(left), normalize_field_name(right)
    if left_key and left_key == right_key:
        return True
    left_base, right_base = strip_unit_qualifier(left), strip_unit_qualifier(right)
    return bool(left_base) and left_base == right_base


def _parse_slot_key(slot_key: Any) -> tuple[str, Optional[int], Optional[str]]:
    """``slot_key`` → ``(字段名, page_no, sheet_name)``。

    ``evidence_ingest_service._slot_key`` 的形态是 ``field@document`` /
    ``field@page:N`` / ``field@page:N:sheet:X``（``page`` 段可省）。V2 必须**看得见**
    page/sheet 段：否则 E5.4 一旦写下页级裁决，引用面就会静默漏掉它。
    """

    text = _as_str(slot_key)
    field, sep, scope_text = text.rpartition("@")
    if not sep or not field:
        return text, None, None
    page_no: Optional[int] = None
    sheet_name: Optional[str] = None
    parts = scope_text.split(":")
    index = 0
    while index < len(parts):
        if parts[index] == "page" and index + 1 < len(parts):
            try:
                page_no = int(parts[index + 1])
            except (TypeError, ValueError):  # pragma: no cover - 写侧恒为整数
                page_no = None
            index += 2
            continue
        if parts[index] == "sheet" and index + 1 < len(parts):
            sheet_name = parts[index + 1]
            index += 2
            continue
        index += 1
    return field, page_no, sheet_name


def _canonical_rows_for(evidence: CaseEvidence, document_id: Any, field: Any) -> list[Any]:
    """该文档上**字段名等价**的 active canonical 行（按 id 稳定排序）。"""

    rows = [
        row
        for row in (evidence.canonicals_by_document.get(_as_str(document_id)) or ())
        if _field_names_equivalent(_parse_slot_key(getattr(row, "slot_key", ""))[0], field)
    ]
    rows.sort(key=lambda row: _as_str(getattr(row, "id", "")))
    return rows


def _slot_matches_fact(row: Any, fact: Any) -> bool:
    """canonical 的作用域是否**正好**落在该事实的页/表上（页级优先于文档级）。"""

    field, page_no, sheet_name = _parse_slot_key(getattr(row, "slot_key", ""))
    del field
    if page_no is None and sheet_name is None:
        return False
    fact_page = getattr(fact, "page_no", None)
    fact_sheet = getattr(fact, "sheet_name", None)
    if page_no is not None and (fact_page is None or int(page_no) != int(fact_page)):
        return False
    if sheet_name is not None and _as_str(fact_sheet) != sheet_name:
        return False
    return True


def _canonical_for_fact(evidence: CaseEvidence, fact: Any) -> tuple[Any, str]:
    """该事实对应的 active canonical：``(行, "one"|"none"|"ambiguous"|"incompatible")``。

    - 作用域**正好**落在事实的页/表上 ⇒ 优先；否则退文档级；
    - 有等价字段的裁决、但作用域两者都对不上 ⇒ ``incompatible``（**显式拒收**，
      绝不"静默当作没有裁决"）；
    - 同层多于一条 ⇒ ``ambiguous``（同样拒收，不猜）。
    """

    rows = _canonical_rows_for(evidence, getattr(fact, "document_id", ""), getattr(fact, "field_key", ""))
    if not rows:
        return None, "none"
    exact = [row for row in rows if _slot_matches_fact(row, fact)]
    document_scope = [
        row
        for row in rows
        if _parse_slot_key(getattr(row, "slot_key", ""))[1] is None
        and _parse_slot_key(getattr(row, "slot_key", ""))[2] is None
    ]
    for group in (exact, document_scope):
        if len(group) == 1:
            return group[0], "one"
        if len(group) > 1:
            return None, "ambiguous"
    return None, "incompatible"


def _canonical_for_cite(evidence: CaseEvidence, document_id: Any, cite: Any) -> tuple[Any, str]:
    """``{"cite": 字段名}`` 操作数对应的 active canonical：``(行, "one"|"none"|"ambiguous"|"scoped_only")``。

    操作数**没有声明页** ⇒ 只有文档级裁决可用；只有页/表级裁决时返回 ``scoped_only``，
    由调用方**显式报错**（``operand_canonical_scope_ambiguous``），而不是悄悄回落候选。
    """

    rows = _canonical_rows_for(evidence, document_id, cite)
    if not rows:
        return None, "none"
    document_scope = [
        row
        for row in rows
        if _parse_slot_key(getattr(row, "slot_key", ""))[1] is None
        and _parse_slot_key(getattr(row, "slot_key", ""))[2] is None
    ]
    if len(document_scope) == 1:
        return document_scope[0], "one"
    if len(document_scope) > 1:
        return None, "ambiguous"
    return None, "scoped_only"


def _spans_of_fact(fact: Any, spans: Mapping[str, Any]) -> tuple[str, ...]:
    """候选的**可引用 span** = ``source_span_ids`` ∩ 同修订真实存在的 span 行。

    ``source_span_ids`` **没有外键**（登记 E8 孤儿清理）⇒ 必须自证：不在表里的 id
    一律不投影（模型因此**没有机会**引用伪造 span）。
    """

    declared = [_as_str(item) for item in (getattr(fact, "source_span_ids", None) or [])]
    revision_id = _as_str(getattr(fact, "revision_id", ""))
    rows = [
        spans[span_id]
        for span_id in declared
        if span_id in spans and _as_str(getattr(spans[span_id], "revision_id", "")) == revision_id
    ]
    rows.sort(key=lambda row: (int(getattr(row, "page_no", 0) or 0), int(getattr(row, "ordinal", 0) or 0), _as_str(row.id)))
    raw_key = _norm_text(getattr(fact, "raw_text", ""))
    covering = [row for row in rows if raw_key and _norm_text(row.text) == raw_key]
    ordered = covering + [row for row in rows if row not in covering]
    seen: list[str] = []
    for row in ordered:
        span_id = _as_str(row.id)
        if span_id and span_id not in seen:
            seen.append(span_id)
    return tuple(seen)


def _page_of_fact(
    fact: Any, revision: Any, pages: Mapping[str, Any]
) -> tuple[Optional[int], Optional[str]]:
    """事实的页号（**容器页与缺页行一律抑制成 null**，绝不用页尺寸/文档级信息推）。"""

    if revision is None:
        return None, PAGE_SUPPRESSED_NO_REVISION
    if int(getattr(revision, "page_count", 0) or 0) == 0:
        # E4.4 硬契约：``page_count==0`` ⇒ 抑制容器页号（这一修订根本没有页模型）
        return None, PAGE_SUPPRESSED_CONTAINER
    page_no = getattr(fact, "page_no", None)
    if page_no is None:
        return None, None
    page = pages.get(f"{_as_str(getattr(fact, 'revision_id', ''))}:{int(page_no)}")
    if page is None:
        return None, PAGE_SUPPRESSED_ROW_MISSING
    if _as_str(getattr(page, "page_kind", "page")) != "page":
        # 工作表（XLSX）是**容器页**：它承载内容，但不是可引用的 PDF 页
        return None, PAGE_SUPPRESSED_CONTAINER
    return int(page_no), None


def _bbox_of_spans(
    spans: Mapping[str, Any], span_ids: Iterable[str]
) -> tuple[Optional[list[float]], Optional[str]]:
    """bbox：**四个坐标全非 NULL 才给**；否则 ``null`` + ``bbox_source: null``。"""

    for span_id in span_ids:
        span = spans.get(_as_str(span_id))
        if span is None:
            continue
        values = [
            getattr(span, "bbox_left", None),
            getattr(span, "bbox_top", None),
            getattr(span, "bbox_right", None),
            getattr(span, "bbox_bottom", None),
        ]
        if all(value is not None for value in values):
            source = getattr(span, "bbox_source", None)
            return [float(value) for value in values], (None if source is None else str(source))
    return None, None


def _evidence_grade(
    fact: Any, spans: Mapping[str, Any], span_ids: Iterable[str]
) -> str:
    """证据等级：有 span 且**逐字对齐** ⇒ ``verbatim``；否则 ``field_only``。"""

    raw_key = _norm_text(getattr(fact, "raw_text", ""))
    if raw_key:
        for span_id in span_ids:
            span = spans.get(_as_str(span_id))
            if span is not None and _norm_text(getattr(span, "text", "")) == raw_key:
                return GRADE_VERBATIM
    return GRADE_FIELD_ONLY


def _citation_body_v2(
    evidence: CaseEvidence, fact: Any, span_ids: Iterable[str]
) -> dict:
    """**引用元素的唯一构造点**：7 必填键 + 审计键，全部取自 DB 证据行。"""

    revision = evidence.revisions.get(_as_str(getattr(fact, "document_id", "")))
    selected = tuple(_as_str(item) for item in span_ids)
    page, suppressed = _page_of_fact(fact, revision, evidence.pages)
    bbox, bbox_source = _bbox_of_spans(evidence.spans, selected)
    grade = _evidence_grade(fact, evidence.spans, selected)
    canonical, _canonical_status = _canonical_for_fact(evidence, fact)
    return {
        "fact_id": _as_str(getattr(fact, "id", "")),
        "span_ids": list(selected),
        "document_revision_id": None if revision is None else _as_str(getattr(revision, "id", "")),
        "page": page,
        "bbox": bbox,
        "raw": getattr(fact, "raw_text", None),
        "normalized": getattr(fact, "normalized_value", None),
        "schema_version": CITATION_SCHEMA_VERSION,
        "canonical_fact_id": None if canonical is None else _as_str(getattr(canonical, "id", "")),
        "field_key": getattr(fact, "field_key", None),
        "fact_type": getattr(fact, "fact_type", None),
        "evidence_grade": grade,
        "page_suppressed": suppressed,
        "bbox_source": bbox_source,
        "value_origin": getattr(fact, "origin", None),
        "rule_field": None,
        "payload_mismatch": None,
    }


def _project_fact_v2(evidence: CaseEvidence, fact: Any) -> dict:
    """一条候选事实 → bundle 里的引用候选（**含全部可引用 span**）。"""

    span_ids = evidence.span_ids_by_fact.get(_as_str(getattr(fact, "id", "")), ())
    entry = _citation_body_v2(evidence, fact, span_ids)
    entry["document_id"] = _as_str(getattr(fact, "document_id", ""))
    entry["status"] = getattr(fact, "status", None)
    entry["confidence"] = getattr(fact, "confidence", None)
    entry["currency"] = getattr(fact, "currency", None)
    entry["unit"] = getattr(fact, "unit", None)
    entry["origin"] = getattr(fact, "origin", None)
    entry["normalization"] = dict(getattr(fact, "normalization", None) or {})
    return entry


def build_evidence_bundle_v2(evidence: CaseEvidence) -> dict:
    """V2 证据包（**纯投影**）：只有证据行的 ID、逐字原文与投影出来的引用面。"""

    doc_entries: list[dict] = []
    index: dict[str, list[dict]] = {}
    facts_total = 0
    facts_with_raw = 0
    legacy_only = 0
    replay_unavailable = 0
    truncated_total = 0
    with_spans = 0
    for document_id in evidence.scope.document_ids:
        file_name, doc_type = evidence.scope.document_names[document_id]
        revision_id = evidence.scope.revision_of(document_id)
        revision = evidence.revisions.get(document_id)
        doc_facts = [
            fact
            for fact in evidence.facts.values()
            if _as_str(getattr(fact, "document_id", "")) == document_id
        ]
        doc_facts.sort(key=lambda fact: _as_str(getattr(fact, "id", "")))
        entries = [_project_fact_v2(evidence, fact) for fact in doc_facts]
        # 与 V1 同口径：优先保留有原文/有 span 的事实（截断必须记账）
        if len(entries) > MAX_FACTS_PER_DOC:
            entries.sort(key=lambda item: 0 if (item.get("raw") and item.get("span_ids")) else 1)
            truncated = len(entries) - MAX_FACTS_PER_DOC
            entries = entries[:MAX_FACTS_PER_DOC]
        else:
            truncated = 0
        truncated_total += truncated
        for entry in entries:
            facts_total += 1
            if entry.get("raw"):
                facts_with_raw += 1
            if entry.get("span_ids"):
                with_spans += 1
            if entry.get("value_origin") == "legacy_projection":
                legacy_only += 1
            if not bool((entry.get("normalization") or {}).get("replayable", True)):
                replay_unavailable += 1
            index.setdefault(_norm_text(entry.get("field_key")), []).append(
                {
                    "fact_id": entry.get("fact_id"),
                    "document_id": document_id,
                    "value": entry.get("normalized"),
                }
            )
        doc_entries.append(
            {
                "document_id": document_id,
                "file_name": file_name,
                "doc_type": doc_type,
                "document_revision_id": revision_id,
                "page_count": None if revision is None else int(getattr(revision, "page_count", 0) or 0),
                "facts": entries,
                "facts_truncated": truncated,
            }
        )
    return {
        "schema_version": BUNDLE_SCHEMA_VERSION,
        "contract_id": _as_str(evidence.scope.contract_id),
        "docs": doc_entries,
        "index": index,
        "stats": {
            "docs": len(doc_entries),
            "facts": facts_total,
            "facts_with_raw": facts_with_raw,
            "facts_with_spans": with_spans,
            "legacy_only": legacy_only,
            "replay_unavailable": replay_unavailable,
            "facts_truncated": truncated_total,
            "stale_facts": int(evidence.stale_facts),
            "canonicals": len(evidence.canonicals),
            "missing_revision": list(evidence.scope.missing_revision),
        },
    }


def _current_revisions(
    db: Any, *, tenant_id: Any, document_ids: Sequence[str]
) -> dict[str, Any]:
    """**一次**取全每个文档的当前修订（``MAX(revision_no)``）——绝不逐文档 N+1。

    与投影侧同一判据（``revision_no`` 最大者）；本模块**不 import 投影模块**。
    """

    if not document_ids:
        return {}
    rows = db.execute(
        select(DocumentRevision)
        .where(
            DocumentRevision.tenant_id == tenant_id,
            DocumentRevision.document_id.in_(list(document_ids)),
        )
        .order_by(DocumentRevision.document_id.asc(), DocumentRevision.revision_no.desc())
    ).scalars()
    out: dict[str, Any] = {}
    for row in rows:
        out.setdefault(_as_str(row.document_id), row)  # 先到者即最大 revision_no
    return out


def _load_documents_scope(
    db: Any, *, tenant_id: Any, contract_id: Any, documents: Iterable[Any]
) -> tuple[list[Any], CaseScope, dict[str, Any]]:
    """本案文档（**同租户 ∧ 同合同**；其余一律不进索引 ⇒ 跨租户/跨合同不可区分）。

    Returns ``(文档, 作用域, 当前修订行)``：修订**一次批量**取全并复用（零重复查询）。
    """

    scoped: list[Any] = []
    names: dict[str, tuple[str, str]] = {}
    for document in documents:
        if _as_str(getattr(document, "tenant_id", "")) != _as_str(tenant_id):
            continue
        if _as_str(getattr(document, "contract_id", "")) != _as_str(contract_id):
            continue
        document_id = _as_str(getattr(document, "id", ""))
        if not document_id or document_id in names:
            continue
        scoped.append(document)
        names[document_id] = (
            _as_str(getattr(document, "file_name", "")),
            _as_str(getattr(document, "doc_type", "")),
        )
    revisions = _current_revisions(db, tenant_id=tenant_id, document_ids=list(names))
    revision_ids = {
        document_id: _as_str(row.id)
        for document_id, row in revisions.items()
    }
    missing = tuple(document_id for document_id in names if document_id not in revisions)
    return scoped, CaseScope(
        tenant_id=tenant_id,
        contract_id=contract_id,
        revision_ids=revision_ids,
        document_names=names,
        missing_revision=missing,
    ), revisions


def load_case_evidence(
    db: Any, *, tenant_id: Any, contract_id: Any, documents: Iterable[Any]
) -> CaseEvidence:
    """**批量一次取全**（Q3：避免 N+1）：修订 / 页 / 候选 / span / active canonical。"""

    scoped, scope, revisions = _load_documents_scope(
        db, tenant_id=tenant_id, contract_id=contract_id, documents=documents
    )
    document_ids = list(scope.document_ids)
    pages: dict[str, Any] = {}
    facts: dict[str, Any] = {}
    spans: dict[str, Any] = {}
    canonicals: dict[str, Any] = {}
    canonicals_by_document: dict[str, list[Any]] = {}
    stale_facts = 0
    revision_ids = list(scope.revision_ids.values())
    if revision_ids:
        page_rows = db.execute(
            select(DocumentPage).where(DocumentPage.revision_id.in_(revision_ids))
        ).scalars()
        for row in page_rows:
            pages[f"{_as_str(row.revision_id)}:{int(row.page_no)}"] = row
    if document_ids:
        candidate_rows = list(
            db.execute(
                select(FactCandidate).where(
                    FactCandidate.tenant_id == tenant_id,
                    FactCandidate.document_id.in_(document_ids),
                )
            ).scalars()
        )
        source_span_ids: set[str] = set()
        for row in candidate_rows:
            document_id = _as_str(row.document_id)
            if _as_str(row.revision_id) != scope.revision_of(document_id):
                # 非当前修订的候选：**不进引用面**（禁止混修订），只计数留痕
                stale_facts += 1
                continue
            facts[_as_str(row.id)] = row
            source_span_ids.update(_as_str(item) for item in (row.source_span_ids or []))
        if source_span_ids:
            span_rows = db.execute(
                select(EvidenceSpan).where(
                    EvidenceSpan.tenant_id == tenant_id,
                    EvidenceSpan.id.in_(list(source_span_ids)),
                    EvidenceSpan.revision_id.in_(list(scope.revision_ids.values())),
                )
            ).scalars()
            for row in span_rows:
                spans[_as_str(row.id)] = row
        canonical_rows = db.execute(
            select(CanonicalFact).where(
                CanonicalFact.tenant_id == tenant_id,
                CanonicalFact.document_id.in_(document_ids),
                CanonicalFact.superseded_by_fact_id.is_(None),
            )
        ).scalars()
        for row in canonical_rows:
            canonicals[f"{_as_str(row.document_id)}@{_as_str(row.slot_key)}"] = row
            canonicals_by_document.setdefault(_as_str(row.document_id), []).append(row)
        for rows in canonicals_by_document.values():
            rows.sort(key=lambda row: _as_str(getattr(row, "id", "")))
    span_ids_by_fact = {
        fact_id: _spans_of_fact(fact, spans) for fact_id, fact in facts.items()
    }
    evidence = CaseEvidence(
        scope=scope,
        facts=facts,
        spans=spans,
        span_ids_by_fact=span_ids_by_fact,
        canonicals=canonicals,
        canonicals_by_document={
            document_id: tuple(rows) for document_id, rows in canonicals_by_document.items()
        },
        pages=pages,
        revisions=revisions,
        bundle={},
        stale_facts=stale_facts,
    )
    return replace(evidence, bundle=build_evidence_bundle_v2(evidence))


def bundle_payload_v2(bundle: Mapping[str, Any], *, max_chars: int = 60000) -> dict:
    """V2 提示词包（结构与 bundle 同形；超长时**只裁** ``normalization`` 细节）。"""

    import json as _json

    payload = {
        "schema_version": bundle.get("schema_version"),
        "docs": [],
        "stats": bundle.get("stats"),
    }
    for entry in bundle.get("docs") or []:
        item = dict(entry)
        payload["docs"].append(item)
    if len(_json.dumps(payload, ensure_ascii=False, default=str)) > max_chars:
        for item in payload["docs"]:
            for fact in item.get("facts") or []:
                fact.pop("normalization", None)
                fact.pop("confidence", None)
    return payload


# ============================================================================
# 召回（**唯一允许包含匹配的地方**）：只产出 fact_id，绝不成为审计证据
# ============================================================================


def recall_facts_v2(
    evidence: CaseEvidence,
    field: Any,
    *,
    doc_type: Any = None,
    document_id: Any = None,
    limit: int = 5,
) -> list[dict]:
    """按规则侧字段名**召回**候选 fact（提示与沉淀用）。

    阶梯与旧链路一致（精确 → 单位/括号等价 → 互为包含），但**产出的是 fact_id**：
    包含匹配到此为止，引用是否成立只由 :func:`resolve_citation_v2` 判定。
    """

    target = normalize_field_name(field)
    if not target:
        return []
    base = strip_unit_qualifier(field)
    exact: list[tuple[Any, str]] = []
    unit: list[tuple[Any, str]] = []
    contains: list[tuple[Any, str]] = []
    for fact in evidence.facts.values():
        if document_id is not None and _as_str(getattr(fact, "document_id", "")) != _as_str(document_id):
            continue
        if doc_type:
            entry = evidence.scope.document_names.get(_as_str(getattr(fact, "document_id", "")))
            if entry is None or entry[1] != _as_str(doc_type):
                continue
        key = normalize_field_name(getattr(fact, "field_key", ""))
        if key == target:
            exact.append((fact, "exact"))
            continue
        if base and strip_unit_qualifier(getattr(fact, "field_key", "")) == base:
            unit.append((fact, "unit_equivalent"))
            continue
        if len(target) >= 3 and (target in key or key in target):
            contains.append((fact, "contains"))
    picked = exact or unit
    if not picked and len(contains) == 1:
        # 互为包含且唯一命中：只作为**召回**（旧链路在这里直接判"引用有效"，V2 不再这么干）
        picked = contains
    out: list[dict] = []
    for fact, via in picked[: max(0, int(limit))]:
        fact_id = _as_str(getattr(fact, "id", ""))
        entry = evidence.scope.document_names.get(_as_str(getattr(fact, "document_id", "")))
        out.append(
            {
                "fact_id": fact_id,
                "field_key": getattr(fact, "field_key", None),
                "value": getattr(fact, "normalized_value", None),
                "raw": getattr(fact, "raw_text", None),
                "page": getattr(fact, "page_no", None),
                "status": getattr(fact, "status", None),
                "document_id": _as_str(getattr(fact, "document_id", "")),
                "doc": None if entry is None else entry[0],
                "doc_type": None if entry is None else entry[1],
                "recall_via": via,
                # 召回结果**只能**用来提示模型；能否引用由验证门决定
                "citable": False,
                "span_ids": list(evidence.span_ids_by_fact.get(fact_id, ())),
            }
        )
    return out


# ============================================================================
# 验证门①②：投影（模型说什么不算）与不可变引用校验
# ============================================================================


def _same_payload(left: Any, right: Any) -> bool:
    from . import evidence_quality_gate as gate  # 延迟导入避免环

    return gate.comparable_value_key(left) == gate.comparable_value_key(right)


def project_citation(
    evidence: CaseEvidence, model_cite: Any
) -> tuple[dict, str]:
    """把模型给的一条引用**投影**成不可变 citation。

    模型只有两个有效输入：``fact_id``（必填）与 ``span_ids``（可选子集，必须
    ⊆ 该候选的源 span 集合）。其余键（``page``/``bbox``/``raw``/``normalized``/
    ``document_revision_id`` ...）**一律忽略**并记进 ``payload_mismatch``。
    """

    if not isinstance(model_cite, Mapping):
        return {}, "citation_not_object"
    fact_id = _as_str(model_cite.get("fact_id")).strip()
    if not fact_id:
        return {}, "citation_fact_id_missing"
    fact = evidence.facts.get(fact_id)
    if fact is None:
        return {}, "fact_not_found"
    citable = evidence.span_ids_by_fact.get(fact_id, ())
    claimed = [_as_str(item) for item in (model_cite.get("span_ids") or []) if _as_str(item).strip()]
    selected = [span_id for span_id in claimed if span_id in citable]
    if not selected:
        selected = list(citable)
    citation = _citation_body_v2(evidence, fact, selected)
    citation["rule_field"] = (
        None if model_cite.get("rule_field") in (None, "") else str(model_cite.get("rule_field"))
    )
    mismatches: list[dict] = []
    if claimed and set(claimed) != set(selected):
        mismatches.append(
            {"key": "span_ids", "claimed": claimed, "applied": list(selected)}
        )
    for key in CITATION_KEYS:
        if key in ("fact_id", "span_ids", "rule_field"):
            continue
        if key not in model_cite:
            continue
        if not _same_payload(model_cite.get(key), citation.get(key)):
            mismatches.append({"key": key, "claimed": model_cite.get(key)})
    citation["payload_mismatch"] = mismatches or None
    return citation, ""


def _verify_citation_spans(
    evidence: CaseEvidence, fact: Any, citation: Mapping[str, Any]
) -> Optional[str]:
    declared = {_as_str(item) for item in (getattr(fact, "source_span_ids", None) or [])}
    revision_id = _as_str(getattr(fact, "revision_id", ""))
    for item in citation.get("span_ids") or []:
        span_id = _as_str(item)
        span = evidence.spans.get(span_id)
        if span_id not in declared or span is None:
            return "span_not_found"
        if _as_str(getattr(span, "revision_id", "")) != revision_id:
            return "span_not_found"
    return None


def resolve_citation_v2(evidence: CaseEvidence, citation: Any) -> dict:
    """验证门①②：一条 citation 是否**属于本案且可重放**（拒收码闭集）。"""

    if not isinstance(citation, Mapping):
        return {"ok": False, "reason": "citation_not_object"}
    fact_id = _as_str(citation.get("fact_id")).strip()
    if not fact_id:
        return {"ok": False, "reason": "citation_fact_id_missing"}
    # 跨租户 / 跨合同**共用** fact_not_found：索引里只有本案事实 ⇒ 不可区分
    fact = evidence.facts.get(fact_id)
    if fact is None:
        return {"ok": False, "reason": "fact_not_found", "fact_id": fact_id}
    document_id = _as_str(getattr(fact, "document_id", ""))
    current = evidence.scope.revision_of(document_id)
    if current is None:
        return {"ok": False, "reason": "document_without_revision", "fact_id": fact_id}
    if _as_str(getattr(fact, "revision_id", "")) != current:
        return {"ok": False, "reason": "revision_mismatch", "fact_id": fact_id}
    if _as_str(citation.get("document_revision_id")) != current:
        return {"ok": False, "reason": "revision_mismatch", "fact_id": fact_id}
    if _as_str(getattr(fact, "status", "")) != "present":
        return {"ok": False, "reason": "fact_not_present", "fact_id": fact_id}
    if _as_str(getattr(fact, "origin", "")) == "legacy_projection":
        # E4.4 契约：存量投影**可重放但不可引用**（它没查过票面）
        return {"ok": False, "reason": "legacy_only", "fact_id": fact_id}
    span_reason = _verify_citation_spans(evidence, fact, citation)
    if span_reason:
        return {"ok": False, "reason": span_reason, "fact_id": fact_id}
    expected = _citation_body_v2(evidence, fact, citation.get("span_ids") or [])
    expected["rule_field"] = citation.get("rule_field")
    canonical, canonical_status = _canonical_for_fact(evidence, fact)
    if canonical_status in ("ambiguous", "incompatible"):
        # 有等价字段的裁决，但作用域对不上 / 同层多条 ⇒ 无法归属，**显式拒收**
        return {
            "ok": False,
            "reason": "not_selected_by_canonical",
            "fact_id": fact_id,
            "canonical_status": canonical_status,
        }
    if canonical is not None:
        selected_id = _as_str(getattr(canonical, "selected_candidate_id", ""))
        if not selected_id or selected_id != fact_id:
            # 已有 active 裁决且**选中的不是这一条**（含 absent/not_found/conflicting）⇒ 拒收
            return {"ok": False, "reason": "not_selected_by_canonical", "fact_id": fact_id}
    for key in CITATION_KEYS:
        if key in ("payload_mismatch", "rule_field"):
            continue
        if key not in citation:
            if expected.get(key) is None:
                continue
            return {
                "ok": False,
                "reason": "citation_tampered",
                "fact_id": fact_id,
                "key": key,
            }
        if not _same_payload(citation.get(key), expected.get(key)):
            return {
                "ok": False,
                "reason": "citation_tampered",
                "fact_id": fact_id,
                "key": key,
            }
    # 验证门②：normalized 必须能由 raw + 转换链重放
    replay = replay_of_fact(fact)
    if not replay.ok:
        return {
            "ok": False,
            "reason": replay.reason,
            "fact_id": fact_id,
            "basis": replay.basis,
        }
    return {"ok": True, **expected, "reason": "ok"}


def replay_of_fact(fact: Any) -> Any:
    """候选事实的 ``normalized`` 重放（**复用检索器的注册表**，不写第二套正则）。"""

    from . import evidence_retriever  # 延迟导入避免环

    return evidence_retriever.replay_normalized(
        getattr(fact, "raw_text", ""),
        getattr(fact, "normalized_value", None),
        fact_type=getattr(fact, "fact_type", None),
        currency=getattr(fact, "currency", None),
        unit=getattr(fact, "unit", None),
        normalization=getattr(fact, "normalization", None) or {},
    )


# ============================================================================
# 验证门③：checks 的**证据行重算**（操作数一律来自 DB，绝不采信模型给的 normalized）
# ============================================================================


def _v2_field_facts(evidence: CaseEvidence, cite: str) -> list[Any]:
    """按字段名在**本案证据索引**里找候选（等价键只做单位/括号归一，**不做包含匹配**）。"""

    target = normalize_field_name(cite)
    base = strip_unit_qualifier(cite)
    out: list[Any] = []
    for fact in evidence.facts.values():
        key = normalize_field_name(getattr(fact, "field_key", ""))
        if key == target:
            out.append(fact)
            continue
        if base and strip_unit_qualifier(getattr(fact, "field_key", "")) == base:
            out.append(fact)
    out.sort(key=lambda fact: _as_str(getattr(fact, "id", "")))
    return out


def _v2_fact_operand(fact: Any) -> tuple[Any, Optional[str], dict]:
    """单条候选 → 操作数（**状态 / legacy / 可重放性**三关都要过）。"""

    fact_id = _as_str(getattr(fact, "id", ""))
    meta = {
        "source": "candidate",
        "fact_id": fact_id,
        "canonical_fact_id": None,
        "document_id": _as_str(getattr(fact, "document_id", "")),
    }
    value, err = _v2_fact_value(fact)
    return value, err, meta


def _v2_fact_value(fact: Any) -> tuple[Any, Optional[str]]:
    if _as_str(getattr(fact, "origin", "")) == "legacy_projection":
        return None, "operand_legacy_only"
    if _as_str(getattr(fact, "status", "")) != "present":
        return None, "operand_status_not_present"
    if not replay_of_fact(fact).ok:
        return None, "operand_not_replayable"
    return getattr(fact, "normalized_value", None), None


def _v2_cite_values(
    evidence: CaseEvidence,
    cite: str,
    *,
    document_id: Any = None,
    doc_type: Any = None,
    allow_multi: bool = False,
) -> tuple[list[dict], Optional[str]]:
    """``cite`` → 每份单据一个取值（active canonical 优先，其次可引用候选）。

    同一份单据上多个**不同**取值 ⇒ ``operand_conflicting``：要求模型**显式选取**
    （给 ``fact_id``），Python 绝不替它猜。
    """

    facts = _v2_field_facts(evidence, cite)
    if document_id is not None:
        wanted = _as_str(document_id)
        facts = [fact for fact in facts if _as_str(getattr(fact, "document_id", "")) == wanted]
    if doc_type:
        wanted_type = _as_str(doc_type)
        facts = [
            fact
            for fact in facts
            if (_as_str(evidence.scope.document_names.get(_as_str(getattr(fact, "document_id", "")), ("", ""))[1]) == wanted_type)
        ]
    if not facts:
        # 文档级 active canonical（``absent``/``not_found`` 也在这里如实呈现，不冒充"看到值"）
        for document_key in evidence.scope.document_ids:
            if document_id is not None and document_key != _as_str(document_id):
                continue
            canonical, status = _canonical_for_cite(evidence, document_key, cite)
            if status == "one" and canonical is not None:
                return [], _v2_canonical_error(canonical)
            if status == "ambiguous":
                return [], f"operand_conflicting:{cite}"
            if status == "scoped_only":
                # 只有页/表级裁决 ⇒ **显式报错**（绝不静默回落候选）
                return [], f"operand_canonical_scope_ambiguous:{cite}"
        return [], f"operand_not_found:{cite}"
    values: list[dict] = []
    for document_key in evidence.scope.document_ids:
        doc_facts = [
            fact for fact in facts if _as_str(getattr(fact, "document_id", "")) == document_key
        ]
        if not doc_facts:
            continue
        canonical, canonical_status = _canonical_for_cite(evidence, document_key, cite)
        if canonical_status == "ambiguous":
            return [], f"operand_conflicting:{cite}"
        if canonical_status == "scoped_only":
            # 有页级裁决而操作数没声明页 ⇒ 显式报错（E5.4 写页级裁决后不会静默漏掉）
            return [], f"operand_canonical_scope_ambiguous:{cite}"
        if (
            canonical is not None
            and _as_str(getattr(canonical, "status", "")) == "present"
            and getattr(canonical, "normalized_value", None) is not None
        ):
            values.append(
                {
                    "document_id": document_key,
                    "value": getattr(canonical, "normalized_value", None),
                    "canonical_fact_id": _as_str(getattr(canonical, "id", "")),
                    "fact_id": _as_str(getattr(canonical, "selected_candidate_id", "")),
                }
            )
            continue
        if canonical is not None:
            return [], _v2_canonical_error(canonical)
        distinct: dict[str, Any] = {}
        for fact in doc_facts:
            value, err = _v2_fact_value(fact)
            if err:
                continue
            from . import evidence_quality_gate as gate  # 延迟导入避免环

            distinct.setdefault(gate.comparable_value_key(value), {"fact": fact, "value": value})
        if not distinct:
            any_legacy = any(
                _as_str(getattr(fact, "origin", "")) == "legacy_projection" for fact in doc_facts
            )
            return [], f"{'operand_legacy_only' if any_legacy else 'operand_status_not_present'}:{cite}"
        if len(distinct) > 1 and not allow_multi:
            # 同单据多值：要求**显式选取**（``fact_id`` 或 ``index``），Python 绝不替它猜
            return [], f"operand_conflicting:{cite}"
        # 确定性顺序（比较键排序）：``index`` 选取才有可复现语义
        for key in sorted(distinct):
            fact = distinct[key]["fact"]
            values.append(
                {
                    "document_id": document_key,
                    "value": distinct[key]["value"],
                    "canonical_fact_id": None,
                    "fact_id": _as_str(getattr(fact, "id", "")),
                }
            )
    if not values:
        return [], f"operand_not_found:{cite}"
    return values, None


def _v2_canonical_error(canonical: Any) -> str:
    """active canonical 不是 ``present`` ⇒ 如实成码（``absent``/``not_found`` 绝不判成"没这条"）。"""

    status = _as_str(getattr(canonical, "status", ""))
    if status in ("absent", "not_found"):
        return "operand_status_not_present"
    return "operand_conflicting"


def _v2_aggregate(values: list[Any], aggregate: str, cite: str) -> tuple[Any, Optional[str]]:
    """聚合口径（与 V1 同一套语义；未声明聚合的多值 ⇒ 要求显式选取）。

    结构化值按 :func:`_operand_scalar` 取可比较标量（如 ``{"amount":1234.5}`` ⇒ ``1234.5``），
    这样"多张发票价税合计求和"才能真的算出来。
    """

    if aggregate not in _AGGREGATES:
        return None, f"operand_aggregate_unsupported:{aggregate}"
    if aggregate == "count":
        return len(values), None
    scalars = [_operand_scalar(value) for value in values]
    if aggregate == "first":
        return scalars[0], None
    if aggregate == "any":
        return scalars, None
    if aggregate == "all":
        flags = [_as_bool(value) for value in scalars]
        if all(flag is not None for flag in flags):
            return all(flags), None
        normalized = {_norm_text(value) for value in scalars}
        return (scalars[0] if len(normalized) == 1 else None), None
    numbers = [_to_number(value) for value in scalars]
    if any(number is None for number in numbers):
        if aggregate in ("min", "max"):
            dates = [_as_iso_date(value) for value in scalars]
            if all(date is not None for date in dates):
                return (min(dates) if aggregate == "min" else max(dates)), None
        return None, f"operand_not_numeric:{cite}"
    if aggregate == "sum":
        return sum(numbers), None
    if aggregate == "min":
        return min(numbers), None
    return max(numbers), None


def resolve_operand_v2(
    evidence: CaseEvidence, operand: Any
) -> tuple[Any, Optional[str], dict]:
    """解析 check 的操作数（V2）：Returns ``(值, 错误码, 来源留痕)``。

    与 V1 的差别是**取值面**：``{"fact_id": ...}`` 直接取该证据行；``{"cite": 字段名}``
    只在 DB 证据里找（单位/括号等价，无包含匹配），active canonical 优先。
    """

    if not isinstance(operand, Mapping):
        return operand, None, {"source": "scalar"}
    if "date_diff" in operand:
        spec = operand.get("date_diff") or {}
        if not isinstance(spec, Mapping):
            return None, "operand_date_diff_invalid", {"source": "date_diff"}
        start, err, start_meta = resolve_operand_v2(evidence, spec.get("from"))
        if err:
            return None, err, start_meta
        end, err, end_meta = resolve_operand_v2(evidence, spec.get("to"))
        if err:
            return None, err, end_meta
        first, second = _as_iso_date(start), _as_iso_date(end)
        if first is None or second is None:
            return None, "operand_date_diff_not_date", {"source": "date_diff"}
        try:
            from datetime import date as _date

            delta = (_date.fromisoformat(second) - _date.fromisoformat(first)).days
        except ValueError:
            return None, "operand_date_diff_not_date", {"source": "date_diff"}
        return float(delta), None, {
            "source": "date_diff",
            "from": start_meta,
            "to": end_meta,
        }
    fact_id = _as_str(operand.get("fact_id")).strip()
    if fact_id:
        fact = evidence.facts.get(fact_id)
        if fact is None:
            return None, "operand_fact_not_found", {"source": "fact_id", "fact_id": fact_id}
        value, err, meta = _v2_fact_operand(fact)
        return value, err, meta
    cite = _as_str(operand.get("cite")).strip()
    if not cite:
        return None, "operand_cite_missing", {"source": "cite"}
    document_id = _as_str(operand.get("doc_id")).strip() or None
    doc_type = _as_str(operand.get("doc_type")).strip() or None
    aggregate = _as_str(operand.get("aggregate")).strip().lower()
    if cite in ("*", "__docs__"):
        entries = [
            document_key
            for document_key in evidence.scope.document_ids
            if (document_id is None or document_key == document_id)
            and (
                not doc_type
                or _as_str(evidence.scope.document_names[document_key][1]) == doc_type
            )
        ]
        return len(entries), None, {"source": "documents", "documents": entries}
    values, err = _v2_cite_values(
        evidence,
        cite,
        document_id=document_id,
        doc_type=doc_type,
        # 给了 ``index`` ⇒ "显式选取"已经发生：多值由调用方按下标挑，无需再报冲突
        allow_multi="index" in operand,
    )
    if err:
        return None, err, {"source": "cite", "cite": cite}
    if "index" in operand:
        try:
            idx = int(operand["index"])
        except (TypeError, ValueError):
            return None, f"operand_index_invalid:{cite}", {"source": "cite", "cite": cite}
        if not (0 <= idx < len(values)):
            return None, f"operand_index_out_of_range:{cite}", {"source": "cite", "cite": cite}
        picked = values[idx]
        return picked["value"], None, {
            "source": "candidate",
            "fact_id": picked["fact_id"],
            "canonical_fact_id": picked["canonical_fact_id"],
            "document_id": picked["document_id"],
        }
    if len(values) == 1:
        picked = values[0]
        return picked["value"], None, {
            "source": "canonical" if picked["canonical_fact_id"] else "candidate",
            "fact_id": picked["fact_id"],
            "canonical_fact_id": picked["canonical_fact_id"],
            "document_id": picked["document_id"],
        }
    if not aggregate:
        # 多值且未声明聚合：要求模型**显式选取**（fact_id / index / aggregate），Python 不猜
        return None, f"operand_conflicting:{cite}", {"source": "cite", "cite": cite}
    value, agg_err = _v2_aggregate([item["value"] for item in values], aggregate, cite)
    if agg_err:
        return None, agg_err, {"source": "aggregate", "aggregate": aggregate}
    return value, None, {
        "source": "aggregate",
        "aggregate": aggregate,
        "fact_ids": [item["fact_id"] for item in values],
        "canonical_fact_ids": [item["canonical_fact_id"] for item in values],
        "documents": [item["document_id"] for item in values],
    }


#: 结构化归一值里"可比较的标量"键（金额/数量/日期/文本）——比较算子按它取值。
_SCALAR_VALUE_KEYS: Final[tuple[str, ...]] = ("amount", "value", "date", "text")


def _is_evidence_operand(value: Any) -> bool:
    """``left`` 必须是**证据形状**：``{"fact_id": ...}`` / ``{"cite": ...}`` / ``{"date_diff": ...}``。

    纯标量比较（``{"op":"gt","left":999999,"right":1}``）没有证据底座 ⇒ 一律拒收
    （Q5："操作数一律来自 DB"必须是**结构性**的，不能只靠约定）。
    """

    return isinstance(value, Mapping) and any(key in value for key in EVIDENCE_OPERAND_KEYS)


def _operand_reads_evidence(meta: Any) -> bool:
    """该操作数是否**真的读到了证据行**（``scalar`` / 空来源 ⇒ 没有）。"""

    if not isinstance(meta, Mapping):
        return False
    source = str(meta.get("source") or "")
    if source == "date_diff":
        return _operand_reads_evidence(meta.get("from")) or _operand_reads_evidence(meta.get("to"))
    return source not in ("", "scalar")


def _operand_scalar(value: Any) -> Any:
    """取结构化值的**可比较标量**（``{"amount": 1234.5, "currency": "USD"}`` ⇒ ``1234.5``）。

    这是纯取值口径，不改变任何证据行；两侧都是 Mapping 时**不**拆（保持结构化比较）。
    """

    if isinstance(value, Mapping):
        for key in _SCALAR_VALUE_KEYS:
            if key in value:
                return value[key]
    return value


def evaluate_check_v2(evidence: CaseEvidence, check: Any) -> dict:
    """按**证据行**重算一条 check（Returns ``{ok, computed, reason, ...}``）。

    - ``absent`` **不接受**（"票面没有"是 E5.4 的缺口闭环，E5.3 不判）；
    - 模型在 check 里自报的 ``normalized`` / ``value`` 一律不参与计算；
    - 每条 check 的结果带 ``left_meta`` / ``right_meta``（来源 + canonical id 留痕）。
    """

    if not isinstance(check, Mapping):
        return {"ok": False, "reason": CHECK_INVALID}
    op = _as_str(check.get("op")).strip().lower()
    if op not in _CHECK_OPS:
        return {"ok": False, "reason": f"{CHECK_OP_UNSUPPORTED}:{op or '-'}"}
    if op == CHECK_OP_FORBIDDEN_IN_V2:
        return {"ok": False, "reason": CHECK_OP_ABSENT_FORBIDDEN}
    declared = check.get("ok")
    if not isinstance(declared, bool):
        return {"ok": False, "reason": CHECK_OK_MISSING}
    if not _is_evidence_operand(check.get("left")):
        # 左侧必须是证据形状（右侧允许是门槛字面量：``{"right": 5000}``）
        return {"ok": False, "reason": CHECK_LEFT_NOT_EVIDENCE}
    left, err, left_meta = resolve_operand_v2(evidence, check.get("left"))
    if op == "exists":
        if err and err.startswith("operand_not_found"):
            present = False
        elif err:
            # 状态不是 present / legacy / 不可重放 / 冲突：**存在性无从判断**（绝不判"不存在"）
            return {"ok": False, "reason": err, "left_meta": left_meta}
        else:
            present = bool(left) and str(left).strip() not in ("", "None")
        if not _operand_reads_evidence(left_meta):
            return {"ok": False, "reason": CHECK_NOT_EVIDENCE_BACKED, "left_meta": left_meta}
        computed = present
        if computed != declared:
            return {
                "ok": False,
                "reason": CHECK_RECOMPUTE_MISMATCH,
                "computed": computed,
                "left_meta": left_meta,
            }
        return {"ok": True, "computed": computed, "left_meta": left_meta}
    if err:
        return {"ok": False, "reason": err, "left_meta": left_meta}
    right, err, right_meta = resolve_operand_v2(evidence, check.get("right"))
    if err:
        return {"ok": False, "reason": err, "right_meta": right_meta}
    if not (_operand_reads_evidence(left_meta) or _operand_reads_evidence(right_meta)):
        # 两侧都没读到证据行 ⇒ 这条 check 只是"模型自己算了一遍"，不构成证据
        return {
            "ok": False,
            "reason": CHECK_NOT_EVIDENCE_BACKED,
            "left_meta": left_meta,
            "right_meta": right_meta,
        }
    func = _CHECK_FUNCS.get(op)
    if func is None:  # pragma: no cover - 闭集已在上面拦掉
        return {"ok": False, "reason": f"{CHECK_OP_UNSUPPORTED}:{op}"}
    left_scalar, right_scalar = _operand_scalar(left), _operand_scalar(right)
    try:
        if op in ("eq", "ne"):
            if isinstance(left, Mapping) and isinstance(right, Mapping):
                same = _same_payload(left, right)
            else:
                same, _partial = _values_equal(left_scalar, right_scalar)
            computed = same if op == "eq" else not same
        elif op in ("lt", "le", "gt", "ge"):
            ln, rn = _to_number(left_scalar), _to_number(right_scalar)
            if ln is not None and rn is not None:
                computed = bool(func(ln, rn))
            else:
                ld, rd = _as_iso_date(left_scalar), _as_iso_date(right_scalar)
                if ld is not None and rd is not None:
                    computed = bool(func(ld, rd))
                else:
                    lq, rq = _to_quantity(left_scalar), _to_quantity(right_scalar)
                    if lq is not None and rq is not None:
                        computed = bool(func(lq, rq))
                    else:
                        return {"ok": False, "reason": f"check_not_comparable:{op}"}
        else:
            computed = bool(func(left_scalar, right_scalar))
    except Exception as e:  # pragma: no cover - 防御
        return {"ok": False, "reason": f"check_eval_error:{e}"}
    if computed != declared:
        return {
            "ok": False,
            "reason": "check_recompute_mismatch",
            "computed": computed,
            "left": left,
            "right": right,
            "left_meta": left_meta,
            "right_meta": right_meta,
        }
    return {
        "ok": True,
        "computed": computed,
        "left": left,
        "right": right,
        "left_meta": left_meta,
        "right_meta": right_meta,
    }
