# -*- coding: utf-8 -*-
"""统一判定（Unified Review Judgement）：一条判定路径 + 一个验证门 + 一个反馈环。

替代此前"图引擎 → B-2 语义复核 → B-3 语义裁决 → B-4 全量复核 → 兜底收口"的
多路径串联（每段一个候选筛选器，每段都可能静默丢弃）：

    intent（条款 + 意图 + 确定性初判）
      + evidence bundle（全部单据事实，带出处的唯一真相）
      └─► 大模型判定（必须带 citations / checks / bindings）
            └─► Python 验证门（引用存在性 + 数值/日期重算 + 规则一致性）
                  ├─ 通过 → 落库（overrides 显式留痕）
                  └─ 不通过 → 带失败原因重试一次 → 仍不通过 → 人工确认
            └─► 绑定沉淀（下次遇到同样说法不必再改代码）

关键点：**大模型负责理解与判定，Python 负责算术/存在性/一致性的机器验证**。
验证门让"模型是否说错"变成可检测事件，而不是审计风险。
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Optional

from sqlalchemy.orm import Session

from ..llm_client import LLMError, get_llm_client
from ..models import Document, ReviewResult, Rule
from . import result_meta
from .evidence_gap_resolver import GAP_AWAITING, GAP_ESCALATED
from .field_binding_service import (
    DEFAULT_PROMOTE_THRESHOLD,
    learned_role_fields,
    promote_bindings,
    record_bindings,
)
from .review_evidence import (
    BUNDLE_MODE_OFF,
    BUNDLE_MODE_SHADOW,
    CHECK_RECOMPUTE_MISMATCH,
    GRADE_VERBATIM,
    MAX_CITATIONS_PER_VERDICT,
    build_evidence_bundle,
    bundle_payload,
    bundle_payload_v2,
    candidate_keys,
    evaluate_check,
    evaluate_check_v2,
    load_case_evidence,
    mode_is_shadow,
    mode_is_v2,
    project_citation,
    recall_facts_v2,
    resolve_bundle_mode,
    resolve_citation,
    resolve_citation_v2,
)
from .review_intent import compile_intents, intent_payload
from .settings_service import get_prompt, get_setting

logger = logging.getLogger(__name__)

#: V2 判定提示词键（**新键**：``off`` 档连提示词字节都不变）。
JUDGE_SYSTEM_V2_KEY = "review.judge_system_v2"
#: V1 判定提示词键（原样，不新增/不改写）。
JUDGE_SYSTEM_V1_KEY = "review.judge_system"

# 置信度护栏：与我们没有证据时的"猜"相比，"判不了"更诚实
FAIL_CONFIDENCE_THRESHOLD = 0.8
PASS_CONFIDENCE_THRESHOLD = 0.6
# 单批意图数：控制单次上下文规模
JUDGE_BATCH_SIZE = 8
# 未通过验证门时的重试次数（带失败原因重问）。重试只针对没过的条目，成本很小；
# 实测给到 2 次能把"check 写法不可重算"这类问题收敛掉。
JUDGE_MAX_RETRIES = 2

_VERDICTS = ("pass", "fail", "unverifiable")


def _rule_requested_fields(intents: list[dict]) -> tuple[str, ...]:
    """收集规则本身声明需要的字段。

    字段名来自 LLM 编译后的规则意图，而不是人工维护的关键词表；
    这个集合只限定“本次需要索引哪些原文事实”，不参与结论判定。
    """

    fields: list[str] = []
    for intent in intents:
        for need in intent.get("evidence_needed") or []:
            if not isinstance(need, dict):
                continue
            field_name = str(need.get("field") or "").strip()
            if field_name and field_name not in fields:
                fields.append(field_name)
    return tuple(fields)


def _raw_key_values(text: str, field_name: str) -> list[tuple[str, int, str]]:
    """在 OCR 原文中定位通用的 ``字段:值`` 片段。

    只接受规则已声明的完整字段名，且必须有明确分隔符；这是对 OCR
    原文的通用结构化投影，不猜同义词、不猜文档类型、不产生判定。
    """

    if not text or not field_name:
        return []
    label = re.escape(field_name)
    # 值截止于下一个“空白 + 字段名 + 分隔符”或行尾。
    pattern = re.compile(
        rf"(?:^|\s){label}\s*[:：=]\s*(?P<value>.+?)"
        rf"(?=(?:\s+[\w\u4e00-\u9fff（）()/.\-·]{{1,40}}\s*[:：=])|$)"
    )
    found: list[tuple[str, int, str]] = []
    seen: set[str] = set()
    for line_no, raw_line in enumerate(str(text).splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        for match in pattern.finditer(line):
            value = match.group("value").strip().rstrip("，,;；")
            if not value or value in seen:
                continue
            seen.add(value)
            found.append((value, line_no, line))
    return found


def _enrich_legacy_bundle_from_rule_fields(
    bundle: dict, docs: list[Document], intents: list[dict]
) -> int:
    """把原文中“规则需要但 OCR 结构化字段漏提”的事实加入 V1 证据包。

    仅作 legacy 证据包的就地补索引；无损 V2 有自己的检索/裁决链路。
    补入后仍必须经过 Judge 语义判断与 Python 验证门重算。
    """

    requested = _rule_requested_fields(intents)
    if not requested:
        return 0
    docs_by_name = {str(doc.file_name): doc for doc in docs}
    added = 0
    index = bundle.setdefault("index", {})
    for entry in bundle.get("docs") or []:
        if not isinstance(entry, dict):
            continue
        doc = docs_by_name.get(str(entry.get("file_name") or ""))
        if doc is None:
            continue
        facts = entry.setdefault("facts", [])
        existing = {str(fact.get("key") or "") for fact in facts if isinstance(fact, dict)}
        for field_name in requested:
            if field_name in existing:
                continue
            for value, line_no, raw_line in _raw_key_values(doc.ocr_text or "", field_name):
                fact = {
                    "key": field_name,
                    "value": value,
                    "raw": raw_line,
                    "line": line_no,
                    "source": "ocr_key_value_recovery",
                }
                facts.append(fact)
                index.setdefault(field_name, []).append(
                    {
                        "doc": entry.get("file_name"),
                        "doc_type": entry.get("doc_type"),
                        "value": value,
                    }
                )
                added += 1
            if any(
                isinstance(fact, dict) and str(fact.get("key") or "") == field_name
                for fact in facts
            ):
                existing.add(field_name)
    if added:
        stats = bundle.setdefault("stats", {})
        stats["facts"] = sum(
            len(entry.get("facts") or [])
            for entry in bundle.get("docs") or []
            if isinstance(entry, dict)
        )
        stats["facts_with_raw"] = sum(
            1
            for entry in bundle.get("docs") or []
            if isinstance(entry, dict)
            for fact in entry.get("facts") or []
            if isinstance(fact, dict) and fact.get("raw")
        )
        stats["ocr_key_value_recovered"] = added
    return added


def _rewrite_unique_document_type_operand(bundle: dict, operand: Any) -> Any:
    """验证前把类型名不一致但证据来源唯一的操作数改写为实际类型。"""

    if not isinstance(operand, dict):
        return operand
    if "date_diff" in operand and isinstance(operand.get("date_diff"), dict):
        return {
            **operand,
            "date_diff": {
                key: _rewrite_unique_document_type_operand(value,)
                if key in ("from", "to") else value
                for key, value in operand["date_diff"].items()
            },
        }
    cite = str(operand.get("cite") or "").strip()
    requested_type = str(operand.get("doc_type") or "").strip()
    if not cite or not requested_type:
        return operand
    candidates = []
    for entry in bundle.get("docs") or []:
        for fact in entry.get("facts") or []:
            key = str(fact.get("key") or "")
            if key == cite or key.rstrip("（元）") == cite.rstrip("（元"):
                candidates.append((str(entry.get("doc_type") or ""), entry.get("file_name")))
    actual_types = {kind for kind, _name in candidates if kind}
    if len(actual_types) != 1 or requested_type in actual_types:
        return operand
    return {**operand, "doc_type": next(iter(actual_types))}


class JudgeReport:
    """一次统一判定的可观测结果（写入审查任务摘要与日志）。"""

    def __init__(self) -> None:
        self.enabled = True
        self.items_total = 0
        self.items_sent = 0
        self.items_skipped = 0
        self.verified = 0
        self.overrides = 0
        self.created = 0
        self.retried = 0
        self.escalated = 0
        self.llm_error = 0
        self.citation_errors = 0
        self.recompute_errors = 0
        self.bindings_recorded = 0
        self.bindings_promoted = 0
        self.bindings_dropped = 0
        # E6.3（D6/Q5）：绑定**晋升**被跳过时的原因分布（``conflict_group`` /
        # ``owner_row_missing`` / ``existing_mapping_differs``）。空字典 ⇒ 不入 summary
        # （与 E5.4 ``gap`` 同口径：off 档逐键不变）。
        self.bindings_dropped_reasons: dict = {}
        self.role_bindings = 0
        # Task E5.3：V2 档位与影子差异指标（**只进 summary**：影子档绝不改任何 ReviewResult 行）
        self.v2_mode = BUNDLE_MODE_OFF
        self.v2_shadow: dict = {}
        self.citations_truncated = 0
        self.citations_truncated_invalid = 0
        self.citation_contract_version = 1
        # Task E5.4：证据缺口三态的记账（**没有 gap report 时恒为空字典** ⇒ off 档无新键值）
        self.gap: dict = {}

    def as_dict(self) -> dict:
        payload = {
            "enabled": self.enabled,
            "items_total": self.items_total,
            "items_sent": self.items_sent,
            "items_skipped": self.items_skipped,
            "verified": self.verified,
            "overrides": self.overrides,
            "created": self.created,
            "retried": self.retried,
            "escalated": self.escalated,
            "llm_error": self.llm_error,
            "citation_errors": self.citation_errors,
            "recompute_errors": self.recompute_errors,
            "bindings_recorded": self.bindings_recorded,
            "bindings_promoted": self.bindings_promoted,
            "bindings_dropped": self.bindings_dropped,
            "role_bindings": self.role_bindings,
            # E5.3 新增（旧键值一字不改：off 档逐字节证明靠这一点）
            "v2_mode": self.v2_mode,
            "v2_shadow": dict(self.v2_shadow),
            "citations_truncated": self.citations_truncated,
            "citations_truncated_invalid": self.citations_truncated_invalid,
            "citation_contract_version": self.citation_contract_version,
        }
        # E5.4：**空值不入 dict**（无缺口报告的 `off` 档与引入前逐键相同）
        if self.gap:
            payload["gap"] = dict(self.gap)
        # E6.3：同上口径——没有"被跳过的晋升"就不多键
        if self.bindings_dropped_reasons:
            payload["bindings_dropped_reasons"] = dict(self.bindings_dropped_reasons)
        return payload


# ============ 结果定位与落地 ============

def result_rule_id(r: ReviewResult) -> str:
    """从结果里取出规则流水号（图谱结果历史上只把它放在证据链里）。"""
    detail = r.detail or {}
    for candidate in (
        detail.get("rule_id"),
        (detail.get("rule") or {}).get("rule_id") if isinstance(detail.get("rule"), dict) else None,
        ((detail.get("evidence") or {}).get("rule") or {}).get("rule_id")
        if isinstance(detail.get("evidence"), dict)
        else None,
    ):
        if candidate:
            return str(candidate)
    return ""


def _prelim_index(results: list[ReviewResult]) -> dict[tuple[str, str, str], ReviewResult]:
    out: dict[tuple[str, str, str], ReviewResult] = {}
    for r in results:
        rid = result_rule_id(r)
        if rid:
            out[(rid, str(r.graph_source or ""), str(r.graph_target or ""))] = r
    return out


def _locate_result(
    intent: dict,
    prelim_index: dict[tuple[str, str, str], ReviewResult],
) -> Optional[ReviewResult]:
    """按 (规则流水号, 图谱节点对) 找到对应结果；退化为同规则同节点、再退化为同规则同条款。"""
    rid = str(intent.get("rule_id") or "")
    nodes = intent.get("graph_nodes") or {}
    src, tgt = str(nodes.get("source") or ""), str(nodes.get("target") or "")
    hit = prelim_index.get((rid, src, tgt))
    if hit is not None:
        return hit
    # 节点名可能带 |SUM 等聚合后缀：按前缀再试一次
    for (r_id, r_src, r_tgt), r in prelim_index.items():
        if r_id != rid:
            continue
        if src and r_src.split("|", 1)[0] == src.split("|", 1)[0] and \
                tgt and r_tgt.split("|", 1)[0] == tgt.split("|", 1)[0]:
            return r
    # 同规则且条款一致（自由文本/齐套/用印类意图）
    clause = str(intent.get("clause") or "")
    for (r_id, _s, _t), r in prelim_index.items():
        if r_id == rid and clause and str(r.rule_text or "") == clause:
            return r
    return None


def escalate_result(
    r: ReviewResult,
    reason: str,
    errors: Optional[list[str]] = None,
    *,
    challenged: bool = True,
) -> None:
    """验证门不通过 → 显性交人工（**Task E5.4 的公共实现**：resolver 与 judge 共用这一份）。

    关键取舍：若该条已有**可复现的确定性结论**（source=graph 且 result ∈ pass/fail），
    保留结论并标「需人工复核」——大模型没能给出可验证的判定，不构成推翻确定性结论的理由；
    把 pass/fail 降级成"无法核验"是信息损失（历史上就是这么丢结论的）。
    只有本来就没结论（unverifiable / 新建）的条目才落到 unverifiable。

    ``challenged``（**加性、默认 True**）：是否"模型给过结论而未被采信"。
    等证据（``awaiting_evidence``）路径**没有模型结论**，传 False ⇒ 不写 ``judge_challenged``，
    行为与既有调用方逐字节相同。
    """

    detail = dict(r.detail or {})
    detail["manual_review_required"] = True
    detail["manual_review_reason"] = reason
    if errors:
        detail["judge_errors"] = errors[:8]
    keep_deterministic = r.source == "graph" and r.result in ("pass", "fail")
    if keep_deterministic:
        if challenged:
            detail["judge_challenged"] = True
        r.detail = detail
        if reason and reason not in (r.issue_desc or ""):
            r.issue_desc = f"{r.issue_desc}；{reason}" if r.issue_desc else reason
        r.status = "open"
        r.severity, r.deviation = result_meta.compute_severity(
            r.result, r.check_category, detail
        )
        return
    r.detail = detail
    r.result = "unverifiable"
    r.issue_desc = reason
    r.status = "open"
    r.severity, r.deviation = result_meta.compute_severity(r.result, r.check_category, detail)


#: 兼容别名（既有调用点与测试用旧名；**不允许第二份实现**）。
_escalate = escalate_result


def _apply_verdict(
    r: ReviewResult,
    intent: dict,
    verdict: dict,
    *,
    citation_meta: list[dict],
    citations: Optional[list[dict]] = None,
    checks: Optional[list[dict]] = None,
    contract_version: int = 1,
    truncated: int = 0,
    truncated_invalid: int = 0,
) -> None:
    """把通过验证门的判定落到结果上。

    E5.3 只加**两个可选入参**：V2 档把**投影后的** citations / 带来源留痕的 checks 传进来
    （``contract_version=2`` 进 ``detail["judge"]``，**不新增顶层 detail 键**）。
    缺省入参下（off 档）行为与引入前逐字节相同。
    """
    old = r.result
    new_result = verdict["verdict"]
    detail = dict(r.detail or {})
    judge_detail = {
        "intent_id": intent.get("intent_id"),
        "verified": True,
        "confidence": verdict.get("confidence"),
        "reason": verdict.get("reason"),
        "checks": verdict.get("checks") or [] if checks is None else checks,
        "citations": verdict.get("citations") or [] if citations is None else citations,
        "citation_resolution": citation_meta,
        "condition_met": verdict.get("condition_met"),
        "modeling_warnings": intent.get("warnings") or [],
    }
    if contract_version == 2:
        # 消费方据此区分引用元素形状（**不新增顶层 detail 键**）
        judge_detail["citation_contract_version"] = 2
        if truncated:
            judge_detail["citations_truncated"] = int(truncated)
        if truncated_invalid:
            judge_detail["citations_truncated_invalid"] = int(truncated_invalid)
    detail["judge"] = judge_detail
    if old != new_result:
        change = {
            "from": old,
            "to": new_result,
            "why": verdict.get("reason"),
            # override：推翻了确定性的 pass/fail；resolved：把"判不了"收敛成结论
            "kind": "override" if old in ("pass", "fail") else "resolved",
        }
        detail["adjudicated_from"] = old
        detail["original_issue"] = r.issue_desc or ""
        detail["judge_decision"] = change
        if old in ("pass", "fail"):
            detail["judge_override"] = change
    r.result = new_result
    r.issue_desc = _issue_text(intent, verdict)
    r.confidence = verdict.get("confidence")
    r.detail = detail
    r.source = "judge"
    r.status = result_meta.default_status(new_result)
    r.severity, r.deviation = result_meta.compute_severity(new_result, r.check_category, detail)
    if new_result == "unverifiable":
        detail["manual_review_required"] = True
        detail["manual_review_reason"] = "判定结论为无法核验，需人工确认"
        r.detail = detail


def _issue_text(intent: dict, verdict: dict) -> str:
    reason = str(verdict.get("reason") or "").strip()
    if verdict["verdict"] == "pass":
        if verdict.get("condition_met") is False:
            return f"触发条件不成立，规则不适用（判定依据：{reason}）" if reason else "触发条件不成立，规则不适用"
        return f"判定通过（依据：{reason}）" if reason else "判定通过"
    if verdict["verdict"] == "fail":
        return f"不符合规则要求（依据：{reason}）" if reason else "不符合规则要求"
    return f"无法核验：{reason}" if reason else "无法核验"


# ============ 验证门 ============

def verify_verdict(
    bundle: dict,
    intent: dict,
    verdict: Any,
) -> tuple[bool, list[str], list[dict], list[dict]]:
    """验证一条判定。Returns (通过, 错误清单, 引用解析明细, 被丢弃的绑定)。

    致命项（打回重判）：结论取值、置信度护栏、checks 重算、citations 存在性、结论自洽。
    非致命项（丢弃并留痕）：bindings —— 它只喂"字段名等价"学习，不影响结论正确性，
    指向不存在字段的绑定直接丢掉（避免污染本体，也不该因此让人工重判）。
    """
    errors: list[str] = []
    citation_meta: list[dict] = []
    dropped_bindings: list[dict] = []
    if not isinstance(verdict, dict):
        return False, ["verdict_not_object"], citation_meta, dropped_bindings
    result = str(verdict.get("verdict") or "").strip()
    if result not in _VERDICTS:
        errors.append(f"verdict_invalid:{result or '-'}")
        return False, errors, citation_meta

    confidence = verdict.get("confidence")
    try:
        confidence = float(confidence) if confidence is not None else None
    except (TypeError, ValueError):
        confidence = None
    if result == "fail" and (confidence is None or confidence < FAIL_CONFIDENCE_THRESHOLD):
        errors.append(f"fail_confidence_too_low:{confidence}")
    if result == "pass" and (confidence is None or confidence < PASS_CONFIDENCE_THRESHOLD):
        errors.append(f"pass_confidence_too_low:{confidence}")

    condition_met = verdict.get("condition_met")
    if condition_met is False and result != "pass":
        errors.append("condition_not_met_but_verdict_not_pass")
    if condition_met not in (True, False, None):
        errors.append("condition_met_invalid")

    # 1) checks：大模型声明的比较/算术，按证据包重算
    checks = verdict.get("checks") or []
    if not isinstance(checks, list):
        errors.append("checks_not_list")
        checks = []
    failed_checks = 0
    for check in checks:
        if isinstance(check, dict):
            check = dict(check)
            if "left" in check:
                check["left"] = _rewrite_unique_document_type_operand(bundle, check["left"])
            if "right" in check:
                check["right"] = _rewrite_unique_document_type_operand(bundle, check["right"])
        outcome = evaluate_check(bundle, check)
        if not outcome.get("ok"):
            errors.append(f"check_failed:{outcome.get('reason')}")
        elif isinstance(check, dict) and check.get("ok") is False:
            failed_checks += 1
    # 结论必须与自己声明的比较自洽：全部 check 通过却说"不通过"（或反之）属自相矛盾，
    # 打回重判——这类"理由说通过、字段写不通过"的输出此前会直接污染结论。
    if result == "fail" and checks and failed_checks == 0:
        errors.append("fail_without_failing_check")
    if result == "pass" and failed_checks:
        errors.append("pass_with_failing_check")
    # 2) citations：必须逐字来自证据包
    citations = verdict.get("citations") or []
    if not isinstance(citations, list):
        errors.append("citations_not_list")
        citations = []
    if result in ("pass", "fail") and not citations:
        errors.append("citations_required")
    for cite in citations:
        if not isinstance(cite, dict):
            errors.append("citation_not_object")
            continue
        outcome = resolve_citation(
            bundle, cite.get("doc"), cite.get("key"), cite.get("value")
        )
        if not outcome.get("ok"):
            errors.append(f"citation_invalid:{outcome.get('reason')}")
            continue
        citation_meta.append(
            {
                # cited_key：模型写的规则侧字段名；key：证据包里实际命中的单据字段名
                "cited_key": str(cite.get("key") or ""),
                "doc": outcome.get("doc"),
                "doc_type": outcome.get("doc_type"),
                "key": outcome.get("fact_key"),
                "value": outcome.get("fact_value"),
                "resolved_via": outcome.get("resolved_via"),
                "partial": outcome.get("partial", False),
            }
        )
    # 3) bindings：只能绑定证据包里真实存在的单据字段（不存在的直接丢弃并留痕）
    all_keys = {
        str(f.get("key"))
        for d in bundle.get("docs") or []
        for f in d.get("facts") or []
    }
    for binding in verdict.get("bindings") or []:
        if not isinstance(binding, dict):
            dropped_bindings.append({"reason": "binding_not_object", "binding": binding})
            continue
        doc_key = str(binding.get("doc_key") or "").strip()
        if not doc_key or doc_key not in all_keys:
            dropped_bindings.append(
                {"reason": f"binding_key_not_found:{doc_key or '-'}", "binding": binding}
            )

    # 4) 条款一致性：intent 必须是我们发出去的那条
    if intent.get("rule_id") and verdict.get("rule_id"):
        if str(verdict["rule_id"]) != str(intent["rule_id"]):
            errors.append(f"rule_id_mismatch:{verdict['rule_id']}")
    return (not errors), errors, citation_meta, dropped_bindings


# ============ 验证门 V2（E5.3：引用 fact/span ID + 证据行重算） ============


@dataclass
class V2Verification:
    """一条 V2 判定的验证结果（纯数据）。"""

    ok: bool
    errors: list[str] = field(default_factory=list)
    #: **投影后的**不可变引用（键闭集 7 必填 + 审计键）
    citations: list[dict] = field(default_factory=list)
    #: 逐条引用的校验留痕（键闭集，**没有 resolved_via**）
    resolution: list[dict] = field(default_factory=list)
    #: 带来源留痕的 checks（``source`` / ``canonical_fact_id``）
    checks: list[dict] = field(default_factory=list)
    dropped_bindings: list[dict] = field(default_factory=list)
    #: 超出 ``MAX_CITATIONS_PER_VERDICT`` 被丢弃的条数（**不静默**）
    truncated: int = 0
    #: 被丢弃的条里**没能通过校验**的条数（错误已收集，这里只做量化）
    truncated_invalid: int = 0


def verify_verdict_v2(
    evidence: Any,
    intent: dict,
    verdict: Any,
) -> V2Verification:
    """验证门①②③：引用必须是本案证据行、必须可重放、checks 必须按证据行重算。

    与 V1 的三点结构性差别（这是 E5.3 的全部要害）：

    1. **引用只有 ID**：模型提供的 ``fact_id`` / ``span_ids`` 由投影器补齐
       ``page``/``bbox``/``raw``/``normalized``/``document_revision_id``；
       模型自报的这些键一律忽略并记 ``payload_mismatch``；
    2. **没有字段名消解**：V2 路径**永不**调用 ``resolve_citation``（含包含匹配）
       ——字段名只用于召回（``recall_facts_v2``）；
    3. **``fail`` 至少一条 ``verbatim`` 引用**：页/原文对齐的证据才允许支撑"不符合"。
    """

    errors: list[str] = []
    entries: list[dict] = []
    dropped_bindings: list[dict] = []
    annotated_checks: list[dict] = []
    truncated = 0
    truncated_invalid = 0
    if not isinstance(verdict, dict):
        return V2Verification(False, ["verdict_not_object"])
    result = str(verdict.get("verdict") or "").strip()
    if result not in _VERDICTS:
        return V2Verification(False, [f"verdict_invalid:{result or '-'}"])

    confidence = verdict.get("confidence")
    try:
        confidence = float(confidence) if confidence is not None else None
    except (TypeError, ValueError):
        confidence = None
    if result == "fail" and (confidence is None or confidence < FAIL_CONFIDENCE_THRESHOLD):
        errors.append(f"fail_confidence_too_low:{confidence}")
    if result == "pass" and (confidence is None or confidence < PASS_CONFIDENCE_THRESHOLD):
        errors.append(f"pass_confidence_too_low:{confidence}")

    condition_met = verdict.get("condition_met")
    if condition_met is False and result != "pass":
        errors.append("condition_not_met_but_verdict_not_pass")
    if condition_met not in (True, False, None):
        errors.append("condition_met_invalid")

    # 1) citations：投影（模型说什么不算）→ 校验（属于本案 + 可重放）
    raw_citations = verdict.get("citations") or []
    if not isinstance(raw_citations, list):
        errors.append("citations_not_list")
        raw_citations = []
    if result in ("pass", "fail") and not raw_citations:
        errors.append("citations_required")
    for item in raw_citations:
        citation, code = project_citation(evidence, item)
        if code:
            fact_id = item.get("fact_id") if isinstance(item, dict) else None
            entries.append(
                {
                    "ok": False,
                    "citation": None,
                    "resolution": {
                        "fact_id": None if fact_id is None else str(fact_id),
                        "reason": code,
                    },
                    "error": f"citation_invalid:{code}",
                }
            )
            continue
        outcome = resolve_citation_v2(evidence, citation)
        if not outcome.get("ok"):
            entries.append(
                {
                    "ok": False,
                    "citation": citation,
                    "resolution": {**citation, "reason": outcome.get("reason")},
                    "error": f"citation_invalid:{outcome.get('reason')}",
                }
            )
            continue
        entries.append(
            {
                "ok": True,
                "citation": citation,
                "resolution": {**citation, "reason": "ok"},
                "error": None,
            }
        )
    # **先收集错误再截断**：超限被丢弃的引用不能把它的拒收原因一起"洗掉"
    # （否则模型只要多塞引用就能把伪造引用藏进截断里）。
    errors.extend(entry["error"] for entry in entries if entry["error"])
    # 截断**必须记账**：丢 grade 最低者（verbatim 优先保留），保序
    if len(entries) > MAX_CITATIONS_PER_VERDICT:
        order = sorted(
            range(len(entries)),
            key=lambda index: (
                0 if (entries[index]["citation"] or {}).get("evidence_grade") == GRADE_VERBATIM else 1,
                index,
            ),
        )
        keep = set(order[:MAX_CITATIONS_PER_VERDICT])
        dropped = [entry for index, entry in enumerate(entries) if index not in keep]
        truncated = len(dropped)
        # 被砍掉且**本身有问题**的条数单独记账（消费方据此知道"截断里有坏条"）
        truncated_invalid = sum(1 for entry in dropped if entry["error"])
        entries = [entry for index, entry in enumerate(entries) if index in keep]
    kept_citations = [entry["citation"] for entry in entries if entry["citation"] is not None]
    resolution = [entry["resolution"] for entry in entries]
    if result == "fail" and not any(
        entry["ok"] and (entry["citation"] or {}).get("evidence_grade") == GRADE_VERBATIM
        for entry in entries
    ):
        errors.append("fail_without_verbatim_citation")

    # 2) checks：按证据行重算，并把来源写进 checks（Q5③）
    checks = verdict.get("checks") or []
    if not isinstance(checks, list):
        errors.append("checks_not_list")
        checks = []
    failed_checks = 0
    for check in checks:
        outcome = evaluate_check_v2(evidence, check)
        left_meta = outcome.get("left_meta") or {}
        item = {**check} if isinstance(check, dict) else {"raw": check}
        item["source"] = left_meta.get("source")
        item["canonical_fact_id"] = left_meta.get("canonical_fact_id")
        if outcome.get("left_meta") is not None:
            item["left_meta"] = outcome.get("left_meta")
        if outcome.get("right_meta") is not None:
            item["right_meta"] = outcome.get("right_meta")
        if not outcome.get("ok"):
            errors.append(f"check_failed:{outcome.get('reason')}")
        elif isinstance(check, dict) and check.get("ok") is False:
            failed_checks += 1
        annotated_checks.append(item)
    if result == "fail" and annotated_checks and failed_checks == 0:
        errors.append("fail_without_failing_check")
    if result == "pass" and failed_checks:
        errors.append("pass_with_failing_check")

    # 3) bindings：只能绑定证据包里真实存在的单据字段
    all_keys = {
        str(fact.get("field_key"))
        for doc in (evidence.bundle.get("docs") or [])
        for fact in doc.get("facts") or []
    }
    for binding in verdict.get("bindings") or []:
        if not isinstance(binding, dict):
            dropped_bindings.append({"reason": "binding_not_object", "binding": binding})
            continue
        doc_key = str(binding.get("doc_key") or "").strip()
        if not doc_key or doc_key not in all_keys:
            dropped_bindings.append(
                {"reason": f"binding_key_not_found:{doc_key or '-'}", "binding": binding}
            )

    # 4) 条款一致性：intent 必须是我们发出去的那条
    if intent.get("rule_id") and verdict.get("rule_id"):
        if str(verdict["rule_id"]) != str(intent["rule_id"]):
            errors.append(f"rule_id_mismatch:{verdict['rule_id']}")
    return V2Verification(
        ok=not errors,
        errors=errors,
        citations=kept_citations,
        resolution=resolution,
        checks=annotated_checks,
        dropped_bindings=dropped_bindings,
        truncated=truncated,
        truncated_invalid=truncated_invalid,
    )


def _shadow_probe_v2(
    evidence: Any,
    intent: dict,
    verdict: dict,
    citation_meta: list[dict],
    report: JudgeReport,
) -> None:
    """``shadow`` 档的 dry-run：**只量化**"若切 V2 会怎样"，绝不改任何结果行。

    量化面（R3 要求："canary 前用 ``v2_shadow`` 差异指标量化"）：
    引用能否投影成 fact_id、能否过门①②、checks 能否按证据行重算、
    以及 bundle 级的 ``legacy_only`` / ``replay_unavailable`` 计数。
    """

    if evidence is None:  # 防御：没有证据面就没有影子指标（调用点已把它压成 off）
        return
    counters = report.v2_shadow

    def _bump(key: str) -> None:
        counters[key] = int(counters.get(key) or 0) + 1

    _bump("verdicts")
    for meta in citation_meta or []:
        _bump("v1_citations")
        key = meta.get("cited_key") or meta.get("key")
        recalled = recall_facts_v2(evidence, key, limit=3)
        if not recalled:
            _bump("fact_not_found")
            continue
        top = recalled[0]
        citation, code = project_citation(
            evidence, {"fact_id": top["fact_id"], "span_ids": top["span_ids"]}
        )
        if code:
            _bump(code)
            continue
        outcome = resolve_citation_v2(evidence, citation)
        if outcome.get("ok"):
            _bump("projected")
        else:
            _bump(str(outcome.get("reason") or "unknown"))
    for check in verdict.get("checks") or []:
        _bump("v1_checks")
        outcome = evaluate_check_v2(evidence, check)
        if not outcome.get("ok"):
            code = str(outcome.get("reason") or "unknown").split(":", 1)[0]
            _bump(f"check_{code}")


# ============ 主流程 ============

def judge_system_prompt(db: Optional[Session], tenant_id: Optional[uuid.UUID], base_prompt: str) -> str:
    """判定系统提示词 = 配置的提示词 + 人工纠正回灌。

    人工纠正只作为**数据**注入（结论变化 + 规则摘要 + 人工理由），
    不在 Python 里为任何情形写死判定分支；账本读取失败时退回原提示词。
    """
    if db is None or tenant_id is None:
        return base_prompt
    try:
        from .correction_ledger import judge_corrections_digest

        digest = judge_corrections_digest(db, tenant_id)
    except Exception:  # pragma: no cover - 账本异常不应阻断判定
        logger.warning("读取人工判定纠正失败（不影响判定）", exc_info=True)
        return base_prompt
    if not digest:
        return base_prompt
    return (
        base_prompt
        + "\n\n### 人工纠正过的判定记录\n"
        + "先理解人工理由并核对当前证据；若理由要求补充或重读证据，应先补证，"
        + "不得只复刻历史结论。仅在事实与适用范围一致时参考人工结论。\n"
        + digest
    )


def run_unified_judgement(
    db: Optional[Session],
    tenant_id: Optional[uuid.UUID],
    docs: list[Document],
    rules: list[Rule],
    prelim_results: list[ReviewResult],
    *,
    graph_data: Optional[dict] = None,
    progress_callback: Optional[Callable[[int, int], None]] = None,
    contract: Any = None,
    flags_snapshot: Any = None,
    gap_report: Any = None,
) -> JudgeReport:
    """统一判定入口。就地改写 prelim_results / 追加新结果并返回报告。

    Task E5.3 只加**两个可选入参**（``contract`` / ``flags_snapshot``）：
    档位来自任务启动快照的既有键 ``review.evidence_bundle_v2_mode``
    （``off``=旧链路；``shadow``=旧链路权威 + V2 dry-run 只进 summary；
    ``canary|on``=V2 权威）。``db`` / ``tenant_id`` / 合同任一缺失 ⇒ **强制 off**。

    Task E5.4 只加**一个可选入参** ``gap_report``（E5.4 的 :class:`GapReport`）：

    - ``awaiting_evidence`` 的意图**不进 LLM 批次**（``items_sent`` 不含它），直接落
      ``unverifiable`` + 需人工（动作是补材料/重跑，不是替模型选 pass/fail）；
    - ``escalated`` 的意图**仍送审**（红线 4），但模型给的 pass/fail **不采信** ⇒ 降级走
      :func:`escalate_result`（要求②的机械保证；要求③的 graph 确定性结论由同一实现保留）；
    - ``shadow`` 档的缺口报告**只进 summary**（零 gate、零人工队列影响，R7）。

    progress_callback(batches_done, batches_total)：每处理完一批意图回调一次。
    """
    report = JudgeReport()
    if not docs or not rules:
        report.enabled = False
        return report
    if db is not None and tenant_id is not None:
        enabled = get_setting(db, tenant_id, "review.judge_enabled", True)
    else:
        enabled = True
    if not enabled:
        report.enabled = False
        logger.info("统一判定已关闭（review.judge_enabled=false），保留确定性结论")
        return report

    # Task E5.4：缺口报告只在**非影子档**参与 gate（影子档只进 summary；R7）
    gap_gate = None if gap_report is None else gap_report
    if gap_gate is not None and bool(getattr(gap_gate, "shadow", False)):
        gap_gate = None
    if gap_report is not None:
        report.gap = dict(gap_report.as_stats())
        report.gap.update(
            {
                "gated": gap_gate is not None,
                "sent": 0,
                "skipped_awaiting": 0,
                "skipped_escalated": 0,
                "challenged": 0,
            }
        )

    contract_id = None if contract is None else getattr(contract, "id", None)
    mode = resolve_bundle_mode(
        flags_snapshot, db=db, tenant_id=tenant_id, contract_id=contract_id
    )
    report.v2_mode = mode
    evidence = None
    if mode != BUNDLE_MODE_OFF:
        try:
            evidence = load_case_evidence(
                db, tenant_id=tenant_id, contract_id=contract_id, documents=docs
            )
        except Exception:  # noqa: BLE001 - V2 索引失败 ⇒ 如实退回旧链路（绝不静默）
            logger.warning("V2 证据索引加载失败：本任务退回旧证据包", exc_info=True)
            evidence = None
            report.v2_shadow["error"] = "evidence_load_failed"
    if evidence is None:
        # 索引拿不到 ⇒ **无条件退回旧链路**（shadow 也不例外）：影子档同样需要证据面，
        # 拿不到就只能退回"旧链路权威、零影子指标"，绝不把整段判定变成静默跳过。
        mode = BUNDLE_MODE_OFF
        report.v2_mode = mode
    v2_authoritative = evidence is not None and mode_is_v2(mode)
    if evidence is not None:
        # bundle 级计数（观测面）：shadow 档是"差异指标"，V2 档是"本次证据面统计"
        stats = evidence.bundle.get("stats") or {}
        for key in (
            "facts",
            "facts_with_spans",
            "legacy_only",
            "replay_unavailable",
            "stale_facts",
            "canonicals",
        ):
            report.v2_shadow.setdefault(key, stats.get(key))
    # V2 权威档**不构造旧证据包**（那会读旧投影列）；shadow 与 off 档照旧
    bundle = {} if v2_authoritative else build_evidence_bundle(docs)
    intents = compile_intents(
        rules,
        graph_data,
        prelim_results,
        need_keys_by_rule=(
            None if gap_gate is None else getattr(gap_gate, "need_keys_by_rule", None)
        ),
    )
    report.items_total = len(intents)
    if not intents:
        report.enabled = False
        return report
    if not v2_authoritative:
        # legacy 投影可能因旧 OCR 字段模板漏掉规则后来要求的字段。
        # 在送审前按“规则声明的需求”补索引 OCR 原文，使模型引用与
        # 机器重算看到同一份证据；不为任何客户/单据/规则写专用分支。
        _enrich_legacy_bundle_from_rule_fields(bundle, docs, intents)

    override_deterministic = True
    if db is not None and tenant_id is not None:
        override_deterministic = bool(
            get_setting(db, tenant_id, "review.judge_override_deterministic", True)
        )
    prelim_index = _prelim_index(prelim_results)

    # 送审范围：默认全部送审（不允许静默丢弃）；关闭覆盖时只送"未结案"的
    send: list[dict] = []
    awaiting: list[dict] = []
    for intent in intents:
        if gap_gate is not None and gap_gate.state_for_intent(intent) == GAP_AWAITING:
            # 要求①：缺材料/没查过 ⇒ **不送审**（人看到的是"证据面缺什么"，不是"模型判不了"）
            awaiting.append(intent)
            report.items_skipped += 1
            if report.gap:
                report.gap["skipped_awaiting"] = int(report.gap["skipped_awaiting"]) + 1
            continue
        if gap_gate is not None and gap_gate.state_for_intent(intent) == GAP_ESCALATED:
            # 要求②/红线 4：升级项**仍送审**，但模型给的 pass/fail 不会被采信
            intent["gap_escalated"] = True
        has_prelim = intent.get("prelim") is not None
        if not has_prelim or override_deterministic:
            send.append(intent)
        elif intent["prelim"].get("result") == "unverifiable":
            send.append(intent)
        else:
            report.items_skipped += 1
    report.items_sent = len(send)
    if gap_gate is not None:
        # E5.5 接口：把 need 级裁决（present / **exhaustive_absence** / not_found / conflicting）
        # 作为 `evidence_rulings` 呈现给模型。条件键：只在有缺口报告时出现 ⇒ 旧链路提示词不变。
        for intent in send:
            rulings = gap_gate.rulings_for_intent(intent)
            if rulings:
                intent["evidence_rulings"] = list(rulings)
    if report.gap:
        report.gap["sent"] = len(send)
        report.gap["states_by_intent"] = (
            {} if gap_gate is None else gap_gate.states_by_intent(intents)
        )
    # 等证据的意图在这里就地落 unverifiable（复用既有 escalate 路径，**不写 judge 键**）
    for intent in awaiting:
        result, old_result = _materialize_and_await(
            prelim_index, prelim_results, intent, gap_gate
        )
        if intent.get("prelim") is None:
            report.created += 1
        elif old_result != result.result:
            # 等证据把确定性结论降级同样算覆盖（legacy 结论不在要求③白名单里）⇒ 不得少报
            report.overrides += 1
    if not send:
        return report

    # 批次进度记账：首轮批次数先按送审项估算，重试会追加批次（total 随之上调，
    # 调用方按"只增不减"的方式换算百分比，避免出现进度回退）。
    total_batches = (len(send) + JUDGE_BATCH_SIZE - 1) // JUDGE_BATCH_SIZE
    batches_done = 0

    def _report_progress() -> None:
        if progress_callback is None:
            return
        try:
            progress_callback(batches_done, max(total_batches, batches_done))
        except Exception:  # pragma: no cover - 进度回报失败不影响判定
            logger.debug("统一判定进度回调失败", exc_info=True)

    if v2_authoritative:
        payload_bundle = bundle_payload_v2(evidence.bundle)
        system_prompt = judge_system_prompt(
            db, tenant_id, get_prompt(db, tenant_id, JUDGE_SYSTEM_V2_KEY)
        )
    else:
        # ``off`` 与 ``shadow`` 都用**旧提示词键**：off 档提示词字节与引入前完全相同
        payload_bundle = bundle_payload(bundle)
        system_prompt = judge_system_prompt(
            db, tenant_id, get_prompt(db, tenant_id, JUDGE_SYSTEM_V1_KEY)
        )
    _report_progress()

    pending = list(send)
    last_failures: dict[str, list[str]] = {}
    llm_error_ids: set[str] = set()
    rejected: dict[str, dict] = {}  # 最近一次被验证门打回的原始判定（留痕供人工复核）
    for attempt in range(JUDGE_MAX_RETRIES + 1):
        if not pending:
            break
        failures: dict[str, list[str]] = {}
        for start_idx in range(0, len(pending), JUDGE_BATCH_SIZE):
            batch = pending[start_idx:start_idx + JUDGE_BATCH_SIZE]
            # V2 档才多传证据索引：off/shadow 档的调用形状与引入前逐字节相同
            call_kwargs = {"evidence": evidence} if v2_authoritative else {}
            raw = _call_judge(
                system_prompt,
                payload_bundle,
                bundle,
                batch,
                last_failures if attempt else None,
                **call_kwargs,
            )
            if raw is None:
                for intent in batch:
                    if intent["intent_id"] not in llm_error_ids:
                        llm_error_ids.add(intent["intent_id"])
                        report.llm_error += 1
                    failures.setdefault(intent["intent_id"], ["llm_call_failed"])
                continue
            handled: set[str] = set()
            for item in raw:
                if not isinstance(item, dict):
                    continue
                intent_id = str(item.get("intent_id") or "").strip()
                intent = next((x for x in batch if x.get("intent_id") == intent_id), None)
                if intent is None:
                    continue
                handled.add(intent_id)
                verification: Optional[V2Verification] = None
                if v2_authoritative:
                    verification = verify_verdict_v2(evidence, intent, item)
                    # 截断与坏条计数**在验证阶段就记账**：不依赖这条判定最终是否通过
                    # （被拒收的判定同样"发生过截断"，不能让数字只统计幸运的那部分）
                    report.citations_truncated += int(verification.truncated)
                    report.citations_truncated_invalid += int(verification.truncated_invalid)
                    ok, errors = verification.ok, verification.errors
                    citation_meta, dropped_bindings = (
                        verification.resolution,
                        verification.dropped_bindings,
                    )
                else:
                    ok, errors, citation_meta, dropped_bindings = verify_verdict(
                        bundle, intent, item
                    )
                if dropped_bindings:
                    report.bindings_dropped += len(dropped_bindings)
                    # 只按"能取到 doc_key 的 dict 绑定"剔除；模型偶尔会把 bindings 写成
                    # 字符串数组（非致命，已在验证门记为 binding_not_object），这里不能
                    # 假定它一定是 dict——否则整个判定阶段会抛 AttributeError 中断。
                    dropped_keys = {
                        str(d["binding"].get("doc_key") or "")
                        for d in dropped_bindings
                        if isinstance(d.get("binding"), dict)
                    }
                    item = {**item, "bindings": [
                        b
                        for b in (item.get("bindings") or [])
                        if isinstance(b, dict)
                        and str(b.get("doc_key") or "").strip() not in dropped_keys
                    ]}
                if not ok:
                    for err in errors:
                        if err.startswith(f"check_failed:{CHECK_RECOMPUTE_MISMATCH}"):
                            report.recompute_errors += 1
                        elif err.startswith("citation_invalid"):
                            report.citation_errors += 1
                    failures[intent_id] = errors
                    rejected[intent_id] = {
                        "verdict": item.get("verdict"),
                        "confidence": item.get("confidence"),
                        "reason": item.get("reason"),
                        "checks": item.get("checks"),
                        "citations": item.get("citations"),
                    }
                    continue
                target = _materialize(prelim_index, prelim_results, intent)
                old_result = target.result
                gap_escalated = bool(intent.get("gap_escalated")) and gap_gate is not None
                if gap_escalated and str(item.get("verdict") or "") in ("pass", "fail"):
                    # 要求②的机械保证：证据面升级（供应商/预算/窗口/冲突/不可辨认）⇒
                    # 模型**不能**给出确定性结论。原判留痕（既有 judge_rejected 键），
                    # 降级走**同一个** escalate_result（要求③的 graph 结论因此原样保留）。
                    report.escalated += 1
                    if report.gap:
                        report.gap["skipped_escalated"] = (
                            int(report.gap["skipped_escalated"]) + 1
                        )
                        report.gap["challenged"] = int(report.gap["challenged"]) + 1
                    _reject_verdict_against_gap(target, intent, item, gap_gate)
                    # 改判同样计入 overrides：source=legacy 的确定性 fail 会被降级成
                    # unverifiable（要求③白名单**只**覆盖 source=="graph"），摘要不得少报。
                    if old_result != target.result and intent.get("prelim") is not None:
                        report.overrides += 1
                    continue
                if verification is not None:
                    report.citation_contract_version = 2
                    _apply_verdict(
                        target,
                        intent,
                        item,
                        citation_meta=citation_meta,
                        citations=verification.citations,
                        checks=verification.checks,
                        contract_version=2,
                        truncated=verification.truncated,
                        truncated_invalid=verification.truncated_invalid,
                    )
                else:
                    _apply_verdict(target, intent, item, citation_meta=citation_meta)
                    if mode_is_shadow(mode):
                        # 影子档：**只**往 summary 记差异指标，绝不改这一行的任何字段
                        _shadow_probe_v2(evidence, intent, item, citation_meta, report)
                if gap_escalated:
                    # 送审了但结论不是确定性的 ⇒ 如实记账（**不冒充已解决**）
                    if report.gap:
                        report.gap["skipped_escalated"] = (
                            int(report.gap["skipped_escalated"]) + 1
                        )
                    _attach_gap_detail(target, gap_gate, intent, challenged=False)
                if old_result != target.result and intent.get("prelim") is not None:
                    report.overrides += 1
                if intent.get("prelim") is None:
                    report.created += 1
                report.verified += 1
                _sediment_bindings(
                    db, tenant_id, intent, item, citation_meta, docs, report
                )
            for intent in batch:
                if intent.get("intent_id") in handled:
                    continue
                failures.setdefault(intent["intent_id"], ["judge_returned_no_verdict"])
            batches_done += 1
            _report_progress()

        # 只有"确实没结案"的条目才进入重试/交人工——已落库的不再重复处理
        unresolved = [x for x in pending if x.get("intent_id") in failures]
        last_failures = failures
        if unresolved and attempt < JUDGE_MAX_RETRIES:
            report.retried += len(unresolved)
            pending = unresolved
            total_batches = batches_done + (len(unresolved) + JUDGE_BATCH_SIZE - 1) // JUDGE_BATCH_SIZE
            _report_progress()
            logger.info("统一判定：%d 项未通过验证门，带失败原因重试一次", len(unresolved))
            continue
        for intent in unresolved:
            errors = failures.get(intent.get("intent_id") or "", [])
            if errors and all(e == "llm_call_failed" for e in errors):
                reason = "LLM 判定调用失败，需人工确认"
            elif errors:
                reason = "判定未通过验证门（" + "；".join(errors[:4]) + "），需人工确认"
            else:
                reason = "判定未返回结论，需人工确认"
            _materialize_and_escalate(
                prelim_index, prelim_results, intent, reason, errors,
                rejected.get(intent.get("intent_id") or ""),
                # **gap_gate**（不是 gap_report）：影子档的缺口报告**绝不改结果行任何字段**
                gap_gate=gap_gate,
            )
            report.escalated += 1
        pending = []

    if db is not None and tenant_id is not None:
        threshold = get_setting(
            db, tenant_id, "review.binding_promote_threshold", DEFAULT_PROMOTE_THRESHOLD
        )
        try:
            from . import ontology_resolver as _onto

            # E6.3（D6/Q5）：把三处静默 ``continue`` 变成可观测明细，记进**既有键**
            # ``bindings_dropped``（+ 原因分布 ``bindings_dropped_reasons``）。
            skips: list[dict] = []
            promoted = promote_bindings(
                db,
                tenant_id,
                threshold=threshold,
                mode=_onto.ontology_mode_for_tenant(db, tenant_id),
                skipped=skips,
            )
            report.bindings_promoted += len(promoted)
            if skips:
                report.bindings_dropped += len(skips)
                reasons = dict(report.bindings_dropped_reasons)
                for item in skips:
                    code = str(item.get("reason") or "unknown")
                    reasons[code] = int(reasons.get(code) or 0) + 1
                report.bindings_dropped_reasons = reasons
                logger.info("字段绑定晋升被跳过 %d 条：%s", len(skips), reasons)
        except Exception as e:  # pragma: no cover - 沉淀失败不影响审查结论
            logger.warning("字段绑定升级失败（不影响本次判定）：%s", e)
    return report


def _call_judge(
    system_prompt: str,
    payload_bundle: dict,
    bundle: dict,
    batch: list[dict],
    previous_failures: Optional[dict[str, list[str]]],
    *,
    evidence: Any = None,
) -> Optional[list[dict]]:
    """调用大模型判定一批意图。Returns results 列表或 None（调用失败）。

    ``evidence`` 非空 ⇒ V2 档：字段名提示来自 :func:`recall_facts_v2`（**召回**），
    提示里给的是 ``fact_id``——模型引用时只能填 ID，不再"按字段名猜"。
    """
    items = []
    for intent in batch:
        item = intent_payload(intent)
        if intent.get("evidence_rulings"):
            # E5.5 接口：``absent`` 等**裁决**以证据裁决形式呈现（``docs[].facts`` 里不伪造行）
            item["evidence_rulings"] = list(intent["evidence_rulings"])
        hints: dict[str, Any] = {}
        for need in intent.get("evidence_needed") or []:
            field = need.get("field")
            if not field:
                continue
            if evidence is not None:
                recalled = recall_facts_v2(evidence, str(field), limit=3)
                if recalled:
                    hints[str(field)] = [
                        {
                            "fact_id": row.get("fact_id"),
                            "field_key": row.get("field_key"),
                            "value": row.get("value"),
                            "page": row.get("page"),
                        }
                        for row in recalled
                    ]
            else:
                candidates = candidate_keys(bundle, str(field))
                if candidates:
                    hints[str(field)] = candidates[:3]
        if hints:
            item["field_hints"] = hints
        if previous_failures and intent.get("intent_id") in previous_failures:
            item["verification_failed_last_time"] = previous_failures[intent["intent_id"]][:6]
            item["instruction"] = "上次提交的判定未通过机器验证，请按失败原因修正后重新判定"
        items.append(item)

    pack_intro = (
        "证据包（本案全部单据的**证据行**；citations 只能引用 fact_id 与 span_ids）：\n"
        if evidence is not None
        else "证据包（本案全部单据事实，citations 必须严格取自这里）：\n"
    )
    user_prompt = (
        pack_intro
        + f"{json.dumps(payload_bundle, ensure_ascii=False, default=str)}\n\n"
        f"待判定项：\n{json.dumps(items, ensure_ascii=False, default=str)}\n\n"
        "请输出 JSON。"
    )
    try:
        llm = get_llm_client()
        resp = llm.chat_json(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.1,
            max_tokens=4096,
            disable_thinking=True,
        )
    except (LLMError, ValueError, json.JSONDecodeError) as e:
        logger.warning("统一判定调用失败（保留确定性结论并交人工）: %s", e)
        return None
    results = resp.get("results")
    if not isinstance(results, list):
        return None
    return results


def _materialize(
    prelim_index: dict[tuple[str, str, str], ReviewResult],
    prelim_results: list[ReviewResult],
    intent: dict,
) -> ReviewResult:
    """找到或创建该意图对应的结果对象。"""
    hit = _locate_result(intent, prelim_index)
    if hit is not None:
        return hit
    nodes = intent.get("graph_nodes") or {}
    r = ReviewResult(
        rule_text=intent.get("clause"),
        doc_type=intent.get("doc_type"),
        check_category=intent.get("check_category"),
        result="unverifiable",
        status="open",
        status_history=[
            {
                "status": "open",
                "at": datetime.now().isoformat(timespec="seconds"),
                "by": "judge",
                "note": "统一判定生成",
            }
        ],
        source="judge",
        graph_source=nodes.get("source"),
        graph_target=nodes.get("target"),
        issue_desc="待判定",
        detail={"rule_id": intent.get("rule_id"), "reason": "judge_pending"},
    )
    prelim_results.append(r)
    key = (
        str(intent.get("rule_id") or ""),
        str(nodes.get("source") or ""),
        str(nodes.get("target") or ""),
    )
    prelim_index[key] = r
    return r


def _gap_detail(
    gap_gate: Any, intent: dict, *, challenged: bool
) -> Optional[dict]:
    """``detail["evidence_gap"]`` 的**闭键**形状（Q4：状态区分落这里，不新增第四 verdict）。"""

    if gap_gate is None:
        return None
    keys = tuple(intent.get("need_keys") or ())
    resolutions = [
        item
        for key in keys
        for item in (gap_gate.resolution_for(key),)
        if item is not None
    ]
    states = [item.state for item in resolutions]
    reasons = [item.reason_code for item in resolutions]
    blocking = [code for item in resolutions for code in (item.blocking_codes or ())]
    quality = next(
        (item.quality_decision for item in resolutions if item.quality_decision), None
    )
    state = gap_gate.state_for_intent(intent)
    reason = gap_gate.reason_for_intent(intent)
    return {
        "state": state,
        "reason_code": reason,
        "need_keys": list(keys),
        "need_statuses": {item.need_key: item.need_status for item in resolutions},
        "quality_decision": quality,
        "blocking_codes": sorted(set(blocking)),
        "attempts": max([int(item.attempts) for item in resolutions] or [0]),
        "plan_id": None if gap_gate.plan_id is None else str(gap_gate.plan_id),
        "challenged": bool(challenged),
        "need_states": dict(zip(keys, states)),
        "need_reasons": dict(zip(keys, reasons)),
    }


def _attach_gap_detail(
    r: ReviewResult, gap_gate: Any, intent: dict, *, challenged: bool
) -> None:
    """只把缺口事实写进 ``detail``（**不改结论**；没有缺口报告时零写入）。"""

    payload = _gap_detail(gap_gate, intent, challenged=challenged)
    if payload is None:
        return
    detail = dict(r.detail or {})
    detail["evidence_gap"] = payload
    r.detail = detail


def _await_reason(gap_gate: Any, intent: dict) -> str:
    reason = None if gap_gate is None else gap_gate.reason_for_intent(intent)
    return (
        f"证据缺口未闭环（{reason or '-'}）：需补齐材料或重跑证据检索后判定，"
        "不要求人工替模型给出 pass/fail"
    )


def _materialize_and_await(
    prelim_index: dict[tuple[str, str, str], ReviewResult],
    prelim_results: list[ReviewResult],
    intent: dict,
    gap_gate: Any,
) -> tuple[ReviewResult, str]:
    """要求①：``awaiting_evidence`` ⇒ 不送审，落 ``unverifiable`` + 需人工（不写 ``judge`` 键）。

    Returns ``(结果行, 判定前的结论)``：调用方据此把"降级了确定性结论"计入 ``overrides``。
    """

    r = _materialize(prelim_index, prelim_results, intent)
    old_result = r.result
    detail = dict(r.detail or {})
    detail.setdefault("rule_id", intent.get("rule_id"))
    r.detail = detail
    _attach_gap_detail(r, gap_gate, intent, challenged=False)
    payload = _gap_detail(gap_gate, intent, challenged=False) or {}
    escalate_result(
        r,
        _await_reason(gap_gate, intent),
        [f"evidence_gap:{payload.get('reason_code') or '-'}"],
        challenged=False,
    )
    return r, old_result


def _reject_verdict_against_gap(
    r: ReviewResult, intent: dict, verdict: dict, gap_gate: Any
) -> None:
    """要求②：升级项的模型结论**不采信**（原判留痕，降级走同一个 ``escalate_result``）。"""

    detail = dict(r.detail or {})
    detail.setdefault("rule_id", intent.get("rule_id"))
    detail["judge_rejected"] = {
        "verdict": verdict.get("verdict"),
        "confidence": verdict.get("confidence"),
        "reason": verdict.get("reason"),
        "checks": verdict.get("checks"),
        "citations": verdict.get("citations"),
        "rejected_by": "evidence_gap",
    }
    r.detail = detail
    _attach_gap_detail(r, gap_gate, intent, challenged=True)
    payload = _gap_detail(gap_gate, intent, challenged=True) or {}
    escalate_result(
        r,
        f"证据面升级（{payload.get('reason_code') or '-'}）：模型判定不采信，需人工确认",
        [f"evidence_gap:{payload.get('reason_code') or '-'}"],
        challenged=True,
    )


def _materialize_and_escalate(
    prelim_index: dict[tuple[str, str, str], ReviewResult],
    prelim_results: list[ReviewResult],
    intent: dict,
    reason: str,
    errors: Optional[list[str]] = None,
    rejected: Optional[dict] = None,
    gap_gate: Any = None,
) -> None:
    """验证门不通过/调用失败 ⇒ 交人工。

    ``gap_gate`` **必须是过滤过 shadow 的 gate 对象**（影子档传 ``None``）：
    影子档只准往 summary 记差异指标，结果行的 ``detail`` 一个键都不许多。
    """

    r = _materialize(prelim_index, prelim_results, intent)
    detail = dict(r.detail or {})
    detail.setdefault("rule_id", intent.get("rule_id"))
    if rejected:
        # 被打回的原始判定一并留痕：人工能看到"模型当时说了什么、为什么没过机器验证"
        detail["judge_rejected"] = rejected
    detail["judge"] = {"intent_id": intent.get("intent_id"), "verified": False}
    r.detail = detail
    if gap_gate is not None:
        _attach_gap_detail(
            r, gap_gate, intent, challenged=intent.get("gap_escalated") is True
        )
    escalate_result(r, reason, errors)


def _sediment_bindings(
    db: Optional[Session],
    tenant_id: Optional[uuid.UUID],
    intent: dict,
    verdict: dict,
    citation_meta: list[dict],
    docs: list[Document],
    report: JudgeReport,
) -> None:
    """把验证通过的等价映射沉淀为绑定知识（下一次不必再靠模型现场发现）。"""
    if db is None or tenant_id is None:
        return
    def _bare_field(name: Any) -> str:
        """字段名去掉"文件类型."前缀（证据里可能是节点名）。"""
        text = str(name or "").strip()
        if "." in text and not text.startswith("."):
            head, _, tail = text.partition(".")
            if tail and head and " " not in head:
                return tail.strip()
        return text

    fallback_type = intent.get("doc_type")
    if not fallback_type:
        doc_types = {d.doc_type for d in docs}
        fallback_type = sorted(doc_types)[0] if len(doc_types) == 1 else None

    by_type: dict[str, list[dict]] = {}

    def _add(doc_type: Any, rule_field: Any, doc_key: Any, kind: str) -> None:
        dt = str(doc_type or fallback_type or "").strip()
        rf, dk = _bare_field(rule_field), _bare_field(doc_key)
        if not dt or not rf or not dk or rf == dk:
            return
        by_type.setdefault(dt, []).append({"rule_field": rf, "doc_key": dk, "kind": kind})

    for item in verdict.get("bindings") or []:
        if isinstance(item, dict):
            _add(
                item.get("doc_type") or fallback_type,
                item.get("rule_field"),
                item.get("doc_key"),
                str(item.get("kind") or "alias"),
            )
    # 引用解析时发现的"规则字段名 → 单据字段名"等价，同样沉淀
    # （模型写"报销金额"、证据包里实际命中"报销金额（元）"→ 这是一条可复用的绑定知识）。
    # V2 引用没有 ``cited_key``/``key``（它引用的是 fact_id），但模型可以在引用里带
    # ``rule_field``：字段名等价同样沉淀成数据（红线 2 的学习环在 V2 不断）。
    for meta in citation_meta or []:
        cited = str(meta.get("cited_key") or meta.get("rule_field") or "").strip()
        fact_key = str(meta.get("key") or meta.get("field_key") or "").strip()
        if cited and fact_key and cited != fact_key:
            _add(meta.get("doc_type"), cited, fact_key, "alias")

    if not by_type:
        return
    total = 0
    try:
        for doc_type, items in by_type.items():
            total += record_bindings(
                db,
                tenant_id,
                doc_type,
                items,
                rule_id=str(intent.get("rule_id") or ""),
            )
    except Exception as e:  # pragma: no cover - 沉淀失败不影响结论
        logger.warning("字段绑定沉淀失败（不影响判定）：%s", e)
        return
    report.bindings_recorded += total
    report.role_bindings += sum(
        1
        for items in by_type.values()
        for b in items
        if str(b.get("kind")) == "role_signature"
    )
