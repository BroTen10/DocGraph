# -*- coding: utf-8 -*-
"""Task E2.5 / C1：语义去重的**裁决契约与确定性判定**（纯库：stdlib + :mod:`app.rule_ir`
+ E2.3 的纯契约模块 :mod:`app.services.rule_compiler_stages`）。

四件事，一件也不多：

1. **4 值闭集**（:data:`DEDUP_VERDICTS`）：``duplicate / overlap / conflict / distinct``；
   另有内部第 5 值 :data:`VERDICT_UNDECIDED`——**漏项、失败、非法一律 undecided**，
   绝不冒充当 ``distinct``（Q4）。
2. **确定性优先**（不花 LLM）：结构签名相同 ⇒ duplicate；同 ``(object_type, field)`` 阈值不同
   ⇒ conflict；同字面量集合不同 ``group_kind`` ⇒ overlap。剩下的才送 LLM 精排。
3. **四值 → 15 值 Finding 映射**（计划 §4 表）+ **proposal / impact**（计划 §7）：
   只出 Finding + 提案，**绝不物理合并、绝不改候选、绝不写状态**（Q10）。
4. **旧链路替换的模式解析**（:func:`resolve_legacy_dedup_mode`，随
   ``rules.lifecycle_v2_mode``；空 / 非法 / Kill Switch 一律 fail-closed 到 off）。

指纹与归属（与顺序无关，Q8）：

- ``target_ref`` = 双方指纹较小者；
- ``discriminator`` = ``f"{fp_a}|{fp_b}"``（升序拼接）；
- ``cluster_key`` = ``sha256(reason_code + "|" + "|".join(sorted(shared_keys)))[:64]``
  （供 E6.2"整簇一次决策"）。
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from ..rule_ir import EXISTENCE_OPERATORS
from ..rule_ir.canonicalize import canonicalize_ast
from .rule_compiler_stages import FindingDraft
from .rule_semantic_index import (
    CandidatePair,
    clause_signature,
    conditions_compatible,
    literal_set_signature,
    side_fingerprints,
    structural_signature_of,
    threshold_of,
)

# ============================================================================
# 词表与常量（单一真源）
# ============================================================================

#: LLM 只在这四个值里选（闭集）。
DEDUP_VERDICTS: tuple[str, ...] = ("duplicate", "overlap", "conflict", "distinct")

#: 内部第 5 值：漏项 / 调用失败 / 非法 JSON / 未知裁决。**绝不是 distinct**。
VERDICT_UNDECIDED: Final[str] = "undecided"

DECIDED_BY_DETERMINISTIC: Final[str] = "deterministic"
DECIDED_BY_LLM: Final[str] = "llm"
DECIDED_BY_UNDECIDED: Final[str] = "undecided"

#: 原因码（全部落在 ``models.rule_lifecycle.REASON_CODE_PATTERN_TEXT`` 内）。
REASON_DUPLICATE_STATEMENT: Final[str] = "duplicate_statement"
REASON_THRESHOLD_OVERLAP: Final[str] = "threshold_overlap"
REASON_THRESHOLD_CONFLICT: Final[str] = "threshold_conflict"
REASON_OBLIGATION_CONFLICT: Final[str] = "obligation_conflict"
REASON_SEMANTIC_CONFLICT: Final[str] = "semantic_conflict"
REASON_DEDUP_INCOMPLETE: Final[str] = "dedup_incomplete"
REASON_LLM_FAILED: Final[str] = "dedup_llm_failed"
REASON_JSON_INVALID: Final[str] = "dedup_json_invalid"

#: incomplete 原因码（进 stage payload / run 级 Finding / 发布门）。
INCOMPLETE_REASONS: tuple[str, ...] = (
    "dedup_rules_unindexed",
    "dedup_bucket_overflow",
    "dedup_bucket_split_loss",
    "dedup_collection_capped",
    "dedup_pair_budget_exhausted",
    REASON_LLM_FAILED,
    REASON_JSON_INVALID,
    "dedup_adjudication_missing_pairs",
    "dedup_unknown_verdict",
    "dedup_page_budget_exhausted",
)

#: **诊断类**原因码（只记进 payload / warnings，**不判 incomplete**）：
#: 模型多答了没问过的对、或同一对答了两次，都不会造成漏检，因此不该阻断发布；
#: 但它们必须可见（不静默）。
ADJUDICATION_DIAGNOSTICS: tuple[str, ...] = (
    "dedup_adjudication_unknown_pairs",
    "dedup_adjudication_duplicate_pairs",
)


def is_incomplete_reason(reason_code: str) -> bool:
    """该原因码是否使本次去重**未完成**（``incomplete``）。"""

    return str(reason_code) in INCOMPLETE_REASONS

#: 15 值 Finding 词表内的映射行（**全兜底**：未知 kind / 未知 reason_code 都不 KeyError）。
ROW_DUPLICATE_SIGNATURE: Mapping[str, Any] = {
    "finding_type": "redundant",
    "reason_code": REASON_DUPLICATE_STATEMENT,
    "severity": "warning",
    "blocking": False,
}
ROW_DUPLICATE_CONTENT: Mapping[str, Any] = {
    "finding_type": "duplicate",
    "reason_code": REASON_DUPLICATE_STATEMENT,
    "severity": "info",
    "blocking": False,
}
ROW_OVERLAP: Mapping[str, Any] = {
    "finding_type": "boundary_overlap",
    "reason_code": REASON_THRESHOLD_OVERLAP,
    "severity": "warning",
    "blocking": False,
}
ROW_CONFLICT_THRESHOLD: Mapping[str, Any] = {
    "finding_type": "logical_contradiction",
    "reason_code": REASON_THRESHOLD_CONFLICT,
    "severity": "error",
    "blocking": True,
}
ROW_CONFLICT_OBLIGATION: Mapping[str, Any] = {
    "finding_type": "logical_contradiction",
    "reason_code": REASON_OBLIGATION_CONFLICT,
    "severity": "error",
    "blocking": True,
}
ROW_CONFLICT_SEMANTIC: Mapping[str, Any] = {
    "finding_type": "conflict",
    "reason_code": REASON_SEMANTIC_CONFLICT,
    "severity": "error",
    "blocking": True,
}
ROW_UNDECIDED: Mapping[str, Any] = {
    "finding_type": "uncertainty",
    "reason_code": REASON_DEDUP_INCOMPLETE,
    "severity": "error",
    "blocking": True,
}

#: 映射表：细分 kind → 行。
DEDUP_FINDING_ROWS: Mapping[str, Mapping[str, Any]] = {
    "duplicate_signature": ROW_DUPLICATE_SIGNATURE,
    "duplicate_content": ROW_DUPLICATE_CONTENT,
    "overlap": ROW_OVERLAP,
    "conflict_threshold": ROW_CONFLICT_THRESHOLD,
    "conflict_obligation": ROW_CONFLICT_OBLIGATION,
    "conflict_semantic": ROW_CONFLICT_SEMANTIC,
    "undecided": ROW_UNDECIDED,
}

#: 全兜底行（未登记 kind 一律走这里，绝不静默丢）。
DEDUP_FINDING_DEFAULT_ROW: Mapping[str, Any] = ROW_UNDECIDED

#: 每个裁决允许保留的 LLM 原因码（其余回落映射表默认，避免自由文本进 reason_code）。
DEDUP_KNOWN_REASON_CODES: Mapping[str, frozenset[str]] = {
    "duplicate": frozenset({REASON_DUPLICATE_STATEMENT}),
    "overlap": frozenset({REASON_THRESHOLD_OVERLAP}),
    "conflict": frozenset(
        {REASON_THRESHOLD_CONFLICT, REASON_OBLIGATION_CONFLICT, REASON_SEMANTIC_CONFLICT}
    ),
    VERDICT_UNDECIDED: frozenset({REASON_DEDUP_INCOMPLETE}),
}

#: 单对渲染进提示词的字符上限（与 E2.3 的渲染同口径，防超长提示词）。
MAX_PAIR_CHARS: Final[int] = 1600

#: 候选级 stage 行 payload 里最多保留几对明细（超出显式 ``truncated=true``）。
PAYLOAD_PAIRS_PER_CANDIDATE: Final[int] = 20

#: 单批裁决对数默认值（真源是 KNOB ``rules.dedup_pairs_per_call``）。
DEDUP_PAIRS_PER_CALL_DEFAULT: Final[int] = 12

#: 候选对预算默认值（真源是 KNOB ``rules.dedup_max_candidate_pairs``）。
DEDUP_MAX_CANDIDATE_PAIRS_DEFAULT: Final[int] = 600

#: ontology_gap 的词面分门槛（"高分但字段不同"⇒ 交给 E2.6 判本体，R3：**不建别名表**）。
ONTOLOGY_GAP_COARSE_THRESHOLD: Final[float] = 0.5

#: 旧链路替换跟随的模式开关（``rules.lifecycle_v2_mode``）。
LIFECYCLE_MODE_KEY: Final[str] = "rules.lifecycle_v2_mode"

#: 义务相反对（数据驱动：义务词表 + 算子存在性族，**不是**业务关键词表）。
OPPOSITE_OBLIGATIONS: frozenset[frozenset[str]] = frozenset(
    {frozenset({"require", "prohibit"})}
)

#: 旧链路 defects 的描述文本（**按原因码确定性生成**，绝不用 LLM 自由文本做去重键）。
LEGACY_REASON_DESCRIPTIONS: Mapping[str, str] = {
    REASON_DUPLICATE_STATEMENT: "两条规则结构与组合语义相同，属重复规则，建议合并",
    REASON_THRESHOLD_OVERLAP: "两条规则的边界/容差存在交叠，同时命中时结论可能不同",
    REASON_THRESHOLD_CONFLICT: "两条规则对同一对象同一字段给出了不同阈值，结论直接矛盾",
    REASON_OBLIGATION_CONFLICT: "两条规则的义务相反（要求 vs 禁止），不可能同时满足",
    REASON_SEMANTIC_CONFLICT: "两条规则适用范围可能同时命中且结论相反，语义冲突",
}

#: 旧链路 defects 类型（与 `apply_conflicts_as_defects` 既有词表一致）。
LEGACY_DEFECT_TYPES: Mapping[str, str] = {
    "redundant": "redundant",
    "duplicate": "redundant",
    "boundary_overlap": "boundary_overlap",
    "logical_contradiction": "logical_contradiction",
    "conflict": "logical_contradiction",
    "uncertainty": "logical_contradiction",
}


# ============================================================================
# 指纹与归属（与顺序无关）
# ============================================================================


def pair_identity(left_fingerprint: str, right_fingerprint: str) -> tuple[str, str]:
    """``(target_ref, discriminator)``：双方指纹排序后取较小者为 ``target_ref``。"""

    first, second = sorted((str(left_fingerprint), str(right_fingerprint)))
    return first, f"{first}|{second}"


def page_char_budget(pairs_per_call: int) -> int:
    """一页提示词的字符预算 = ``单对上限 × 单批对数``（计划 §5：单对 ≤1600，单批 ≤N 对）。

    不要用 :data:`MAX_PAIR_CHARS` 直接当**整页**预算：那会把每页压到 1–2 对，
    与"单批 12 对"的契约不符，也会把 LLM 调用次数放大好几倍。
    """

    return max(1, int(pairs_per_call or 1)) * MAX_PAIR_CHARS


def cluster_key(reason_code: str, shared_keys: Iterable[str]) -> str:
    """E6.2 整簇决策键：同一原因码 + 同一共享键集合 ⇒ 同一簇。"""

    payload = f"{reason_code}|{'|'.join(sorted(str(key) for key in shared_keys))}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:64]


# ============================================================================
# 结构比较（领域中立；只用 AST 事实）
# ============================================================================


def _canonical(ast: Any) -> dict[str, Any]:
    return canonicalize_ast(ast if isinstance(ast, Mapping) else {})


def _obligation(ast: Mapping[str, Any]) -> str:
    return str(ast.get("obligation") or "").strip().lower()


def _operator(ast: Mapping[str, Any]) -> str:
    return str(ast.get("operator") or "").strip().lower()


def _evidence_keys(ast: Mapping[str, Any]) -> frozenset[str]:
    requirements = ast.get("evidence_requirements")
    keys: set[str] = set()
    if isinstance(requirements, (list, tuple)):
        for item in requirements:
            if isinstance(item, Mapping):
                keys.add(str(item.get("need_id") or item.get("field") or item))
            else:
                keys.add(str(item))
    return frozenset(keys)


def _source_keys(ast: Mapping[str, Any]) -> frozenset[str]:
    refs = ast.get("source_refs")
    keys: set[str] = set()
    if isinstance(refs, (list, tuple)):
        for item in refs:
            if isinstance(item, Mapping):
                keys.add(
                    "|".join(
                        str(item.get(key) or "")
                        for key in ("source", "block", "text_sha256")
                    )
                )
    return frozenset(keys)


def _content_digest(ast: Mapping[str, Any]) -> str:
    from ..rule_ir.canonicalize import canonical_json

    return hashlib.sha256(canonical_json(_canonical(ast)).encode("utf-8")).hexdigest()


def obligations_opposite(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """义务相反：``require↔prohibit`` 或存在性算子 ``exists↔absent``（数据驱动词表）。"""

    pair = frozenset({_obligation(left), _obligation(right)})
    if len(pair) == 2 and pair in OPPOSITE_OBLIGATIONS:
        return True
    operators = {_operator(left), _operator(right)}
    return len(operators) == 2 and operators == set(EXISTENCE_OPERATORS)


def conflict_kind(left: Mapping[str, Any], right: Mapping[str, Any]) -> str:
    """冲突细分：阈值不同 → threshold；义务相反 → obligation；其余 → semantic。"""

    left_threshold = threshold_of(left)
    right_threshold = threshold_of(right)
    if (
        left_threshold is not None
        and right_threshold is not None
        and left_threshold[:2] == right_threshold[:2]
        and left_threshold[2] != right_threshold[2]
    ):
        return "conflict_threshold"
    if obligations_opposite(left, right):
        return "conflict_obligation"
    return "conflict_semantic"


def _same_threshold_field(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    left_threshold = threshold_of(left)
    right_threshold = threshold_of(right)
    return (
        left_threshold is not None
        and right_threshold is not None
        and left_threshold[:2] == right_threshold[:2]
        and left_threshold[2] != right_threshold[2]
    )


def _overlapping_literal_group(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    left_signature = literal_set_signature(left)
    right_signature = literal_set_signature(right)
    if left_signature == "∅" or right_signature == "∅":
        return False
    if left_signature != right_signature:
        return False
    left_kind = str(left.get("group_kind") or "").strip().lower()
    right_kind = str(right.get("group_kind") or "").strip().lower()
    return bool(left_kind and right_kind and left_kind != right_kind)


def cross_scope_of(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """适用范围是否不相交（E2.5 的结构口径：对象类型集合完全不相交）。

    AST v2 没有 ``scope`` 字段（那是 legacy Rule 的列），因此"范围"由主客侧与证据需求里的
    ``object_type`` 集合表达；集合不相交 ⇒ 两条规则面向完全不同的业务对象。
    """

    left_types = {item[0] for item in side_fingerprints(left)}
    right_types = {item[0] for item in side_fingerprints(right)}
    left_types.discard("*")
    right_types.discard("*")
    if not left_types or not right_types:
        return False
    return not (left_types & right_types)


def scope_delta_of(left: Mapping[str, Any], right: Mapping[str, Any]) -> dict[str, Any]:
    left_types = {item[0] for item in side_fingerprints(left)}
    right_types = {item[0] for item in side_fingerprints(right)}
    return {
        "only_left": sorted(left_types - right_types),
        "only_right": sorted(right_types - left_types),
        "shared": sorted(left_types & right_types),
        "conditions_equal": clause_signature(left) == clause_signature(right),
    }


def ontology_gap_of(
    left: Mapping[str, Any], right: Mapping[str, Any], *, coarse: float
) -> bool:
    """本体缺口证据（R3）：同一对象类型、字段不同、词面分高 ⇒ 交 E2.6 判本体。

    本模块**不建别名表、不建关键词表**，只把这个事实写成 ``impact.ontology_gap``。
    """

    if coarse < ONTOLOGY_GAP_COARSE_THRESHOLD:
        return False
    left_fields = {item for item in side_fingerprints(left) if item[1] != "*"}
    right_fields = {item for item in side_fingerprints(right) if item[1] != "*"}
    shared_types = {item[0] for item in left_fields} & {item[0] for item in right_fields}
    if not shared_types:
        return False
    left_named = {(ot, fld) for ot, fld in left_fields if ot in shared_types}
    right_named = {(ot, fld) for ot, fld in right_fields if ot in shared_types}
    return bool(left_named and right_named and left_named != right_named)


# ============================================================================
# 结果对象
# ============================================================================


@dataclass(frozen=True)
class PairOutcome:
    """一对候选的裁决结果（Finding 的全部输入事实）。"""

    left: str
    right: str
    verdict: str
    kind: str = ""
    decided_by: str = DECIDED_BY_UNDECIDED
    reason_code: str | None = None
    finding_type: str | None = None
    severity: str | None = None
    blocking: bool = False
    confidence: float | None = None
    rationale: str | None = None
    evidence: tuple[Mapping[str, Any], ...] = ()
    layers: tuple[str, ...] = ()
    shared_keys: tuple[str, ...] = ()
    coarse_score: float = 0.0
    cross_scope: bool = False
    ontology_gap: bool = False
    target_ref: str = ""
    discriminator: str = ""
    cluster: str | None = None
    impact: Mapping[str, Any] = field(default_factory=dict)
    proposals: tuple[Mapping[str, Any], ...] = ()
    recommended_action: str | None = None

    @property
    def pair_id(self) -> str:
        return f"{self.left}|{self.right}"

    @property
    def determined(self) -> bool:
        """是否已真正裁决（``distinct`` 也算裁决，``undecided`` 不算）。"""

        return self.verdict in DEDUP_VERDICTS


# ============================================================================
# 确定性判定（Q4：这三类不调 LLM）
# ============================================================================


def deterministic_kind(
    pair: CandidatePair, left_ast: Mapping[str, Any], right_ast: Mapping[str, Any]
) -> str | None:
    """确定性裁决的细分 kind（``None`` ⇒ 交 LLM 精排）。"""

    left = _canonical(left_ast)
    right = _canonical(right_ast)
    if structural_signature_of(left) == structural_signature_of(right):
        return "duplicate_signature"
    if not conditions_compatible(left, right):
        # 双方都有条件且文本集合不同 ⇒ "条件能否同时成立"属语义判断，交 LLM
        return None
    if _same_threshold_field(left, right):
        return "conflict_threshold"
    if _overlapping_literal_group(left, right):
        return "overlap"
    return None


def deterministic_outcome(
    pair: CandidatePair,
    left_ast: Mapping[str, Any],
    right_ast: Mapping[str, Any],
    *,
    fingerprints: Mapping[str, str] | None = None,
) -> PairOutcome | None:
    """结构可判的三类（重复 / 阈值冲突 / 边界交叠）→ 结果；其余返回 ``None``。"""

    kind = deterministic_kind(pair, left_ast, right_ast)
    if kind is None:
        return None
    row = DEDUP_FINDING_ROWS.get(kind, DEDUP_FINDING_DEFAULT_ROW)
    verdict = {
        "duplicate_signature": "duplicate",
        "duplicate_content": "duplicate",
        "overlap": "overlap",
    }.get(kind, "conflict")
    left_fingerprint, right_fingerprint = _pair_fingerprints(pair, fingerprints)
    return _build_outcome(
        pair,
        verdict=verdict,
        kind=kind,
        decided_by=DECIDED_BY_DETERMINISTIC,
        left_ast=_canonical(left_ast),
        right_ast=_canonical(right_ast),
        confidence=1.0,
        rationale=None,
        evidence=(),
        row=row,
        left_fingerprint=left_fingerprint,
        right_fingerprint=right_fingerprint,
    )


# ============================================================================
# 结果构造（映射表 + impact + proposal）
# ============================================================================


def _risk_level(*, kind: str, cross_scope: bool, evidence_delta: int) -> str:
    """风险等级：跨 scope 最高；结构签名相同最低；证据需求有差异一律 high。

    「结构签名相同」与「跨 scope」可能同时成立（同一结构套在不同业务对象上）——
    此时取**更保守**的 high：E6.2 的批量决策绝不能把跨范围合并当低风险。
    """

    if cross_scope:
        return "high"
    if kind == "duplicate_signature":
        return "low"
    if evidence_delta != 0:
        return "high"
    return "medium" if kind.startswith("duplicate") else "high"


def _merge_plan(
    survivor_ref: str, merged_ref: str, left_ast: Mapping[str, Any], right_ast: Mapping[str, Any]
) -> dict[str, Any]:
    requirements = sorted(_evidence_keys(left_ast) | _evidence_keys(right_ast))
    return {
        "survivor": survivor_ref,
        "merged": merged_ref,
        "scope_union": sorted(
            {item[0] for item in side_fingerprints(left_ast)}
            | {item[0] for item in side_fingerprints(right_ast)}
        ),
        "evidence_requirements": requirements[:32],
        # 确定性重复（结构签名相同）⇒ 合并后不可能自相矛盾
        "conflict_free": structural_signature_of(left_ast) == structural_signature_of(right_ast),
    }


def _build_outcome(
    pair: CandidatePair,
    *,
    verdict: str,
    kind: str,
    decided_by: str,
    left_ast: Mapping[str, Any],
    right_ast: Mapping[str, Any],
    confidence: float | None,
    rationale: str | None,
    evidence: Sequence[Mapping[str, Any]],
    row: Mapping[str, Any],
    left_key: str | None = None,
    right_key: str | None = None,
    reason_code: str | None = None,
    left_fingerprint: str | None = None,
    right_fingerprint: str | None = None,
) -> PairOutcome:
    left_key = left_key or pair.left
    right_key = right_key or pair.right
    left_digest = _content_digest(left_ast)
    right_digest = _content_digest(right_ast)
    # 身份口径：优先用**候选指纹**（E1.1：candidate → 候选 AST 指纹）；缺失时回落内容哈希
    target_ref, discriminator = pair_identity(
        left_fingerprint or left_digest, right_fingerprint or right_digest
    )
    cross_scope = cross_scope_of(left_ast, right_ast)
    left_evidence, right_evidence = _evidence_keys(left_ast), _evidence_keys(right_ast)
    evidence_delta = len(left_evidence ^ right_evidence)
    is_distinct = verdict == "distinct" and kind == "distinct"
    finding_type = None if is_distinct else str(row.get("finding_type") or "uncertainty")
    severity = None if is_distinct else str(row.get("severity") or "warning")
    blocking = False if is_distinct else bool(row.get("blocking"))
    resolved_reason = None if is_distinct else _resolve_reason_code(verdict, kind, row, reason_code)
    source_union = len(_source_keys(left_ast) | _source_keys(right_ast))
    proposals: tuple[Mapping[str, Any], ...] = ()
    recommended_action: str | None = None
    if kind in ("duplicate_signature", "duplicate_content"):
        # survivor：来源引用更多者（信息更全），平局取指纹较小者（确定性）
        survivor_key, merged_key = (
            (left_key, right_key)
            if (len(_source_keys(left_ast)), right_digest) >= (len(_source_keys(right_ast)), left_digest)
            else (right_key, left_key)
        )
        survivor_ast = left_ast if survivor_key == left_key else right_ast
        merged_ast = right_ast if survivor_key == left_key else left_ast
        proposals = (
            {
                "proposal_id": f"p.{target_ref[:12]}",
                "kind": "reject",
                "target_ref": merged_key,
                "survivor_ref": survivor_key,
                "merge_plan": _merge_plan(survivor_key, merged_key, survivor_ast, merged_ast),
                "confidence": round(float(confidence if confidence is not None else 1.0), 6),
            },
        )
        recommended_action = "reject"
    impact = {
        "affected_candidate_ids": [],
        "affected_rule_keys": sorted({str(left_key), str(right_key)}),
        "risk_level": _risk_level(
            kind=kind, cross_scope=cross_scope, evidence_delta=evidence_delta
        ),
        "bulkable": False,
        "reversible": True,
        "batch_scope": "run",
        "detection_layer": (pair.layers[0] if pair.layers else ""),
        "decided_by": decided_by,
        "cross_scope": cross_scope,
        "shared_keys": list(pair.shared_keys),
        "scope_delta": scope_delta_of(left_ast, right_ast),
        "source_refs_union": source_union,
        "evidence_requirement_delta": evidence_delta,
        "ontology_gap": ontology_gap_of(left_ast, right_ast, coarse=pair.coarse_score),
        "manual_touch_saved": 1 if kind.startswith("duplicate") else 0,
    }
    impact["bulkable"] = impact["risk_level"] != "high"
    return PairOutcome(
        left=str(pair.left),
        right=str(pair.right),
        verdict=verdict,
        kind=kind,
        decided_by=decided_by,
        reason_code=resolved_reason,
        finding_type=finding_type,
        severity=severity,
        blocking=blocking,
        confidence=confidence,
        rationale=(str(rationale)[:240] if rationale else None),
        evidence=tuple(evidence),
        layers=tuple(pair.layers),
        shared_keys=tuple(pair.shared_keys),
        coarse_score=float(pair.coarse_score),
        cross_scope=cross_scope,
        ontology_gap=bool(impact["ontology_gap"]),
        target_ref=target_ref,
        discriminator=discriminator,
        cluster=(
            None
            if resolved_reason is None
            else cluster_key(resolved_reason, pair.shared_keys)
        ),
        impact=impact,
        proposals=proposals,
        recommended_action=recommended_action,
    )


def _resolve_reason_code(
    verdict: str,
    kind: str,
    row: Mapping[str, Any],
    candidate: str | None,
) -> str:
    """LLM 给的原因码只在**该裁决的已知集合**内被采纳，其余回落映射表（绝不自由文本）。"""

    default = str(row.get("reason_code") or REASON_DEDUP_INCOMPLETE)
    if not candidate:
        return default
    text = str(candidate).strip()
    # 只接受**该裁决闭集内**的原因码（LLM 的细分仍落在词表内）；其余一律回落映射表
    if text in DEDUP_KNOWN_REASON_CODES.get(verdict, frozenset()):
        return text
    return default


def _pair_fingerprints(
    pair: CandidatePair, fingerprints: Mapping[str, str] | None
) -> tuple[str | None, str | None]:
    if not fingerprints:
        return None, None
    return fingerprints.get(pair.left), fingerprints.get(pair.right)


def finding_row_for(kind: str) -> Mapping[str, Any]:
    """细分 kind → 映射行（未登记 kind 走全兜底行）。"""

    return DEDUP_FINDING_ROWS.get(str(kind), DEDUP_FINDING_DEFAULT_ROW)


def outcome_from_verdict(
    pair: CandidatePair,
    verdict: str,
    *,
    left_ast: Mapping[str, Any],
    right_ast: Mapping[str, Any],
    confidence: float | None = None,
    rationale: str | None = None,
    evidence: Sequence[Mapping[str, Any]] = (),
    reason_code: str | None = None,
    left_key: str | None = None,
    right_key: str | None = None,
    cross_scope: bool | None = None,
    fingerprints: Mapping[str, str] | None = None,
) -> PairOutcome:
    """LLM 的 4 值裁决 → 结果（含细分与映射表兜底）。未知裁决 ⇒ undecided。"""

    left = _canonical(left_ast)
    right = _canonical(right_ast)
    left_fingerprint, right_fingerprint = _pair_fingerprints(pair, fingerprints)
    normalized = str(verdict or "").strip().lower()
    if normalized not in DEDUP_VERDICTS:
        return undecided_outcome(
            pair,
            REASON_DEDUP_INCOMPLETE,
            left_ast=left,
            right_ast=right,
            fingerprints=fingerprints,
        )
    if normalized == "distinct":
        outcome = _build_outcome(
            pair,
            verdict="distinct",
            kind="distinct",
            decided_by=DECIDED_BY_LLM,
            left_ast=left,
            right_ast=right,
            confidence=confidence,
            rationale=rationale,
            evidence=evidence,
            row=DEDUP_FINDING_DEFAULT_ROW,
            left_key=left_key,
            right_key=right_key,
            left_fingerprint=left_fingerprint,
            right_fingerprint=right_fingerprint,
        )
        return _with_cross_scope(outcome, cross_scope)
    if normalized == "duplicate":
        kind = (
            "duplicate_content"
            if _content_digest(left) == _content_digest(right)
            else "duplicate_signature"
        )
    elif normalized == "overlap":
        kind = "overlap"
    else:
        kind = conflict_kind(left, right)
    outcome = _build_outcome(
        pair,
        verdict=normalized,
        kind=kind,
        decided_by=DECIDED_BY_LLM,
        left_ast=left,
        right_ast=right,
        confidence=confidence,
        rationale=rationale,
        evidence=evidence,
        row=finding_row_for(kind),
        left_key=left_key,
        right_key=right_key,
        reason_code=reason_code,
        left_fingerprint=left_fingerprint,
        right_fingerprint=right_fingerprint,
    )
    return _with_cross_scope(outcome, cross_scope)


def _with_cross_scope(outcome: PairOutcome, cross_scope: bool | None) -> PairOutcome:
    if cross_scope is None or bool(cross_scope) == outcome.cross_scope:
        return outcome
    impact = dict(outcome.impact)
    impact["cross_scope"] = bool(cross_scope)
    impact["risk_level"] = _risk_level(
        kind=outcome.kind,
        cross_scope=bool(cross_scope),
        evidence_delta=int(impact.get("evidence_requirement_delta") or 0),
    )
    impact["bulkable"] = impact["risk_level"] != "high"
    return PairOutcome(
        **{
            **outcome.__dict__,
            "cross_scope": bool(cross_scope),
            "impact": impact,
        }
    )


def undecided_outcome(
    pair: CandidatePair,
    reason_code: str,
    *,
    left_ast: Mapping[str, Any] | None = None,
    right_ast: Mapping[str, Any] | None = None,
    rationale: str | None = None,
    fingerprints: Mapping[str, str] | None = None,
) -> PairOutcome:
    """未裁决：一律 :data:`ROW_UNDECIDED`（blocking），**绝不冒充 distinct**。"""

    left = _canonical(left_ast if left_ast is not None else {})
    right = _canonical(right_ast if right_ast is not None else {})
    left_fingerprint, right_fingerprint = _pair_fingerprints(pair, fingerprints)
    return _build_outcome(
        pair,
        verdict=VERDICT_UNDECIDED,
        kind="undecided",
        decided_by=DECIDED_BY_UNDECIDED,
        left_ast=left,
        right_ast=right,
        confidence=None,
        rationale=rationale,
        evidence=(),
        row=ROW_UNDECIDED,
        reason_code=reason_code,
        left_fingerprint=left_fingerprint,
        right_fingerprint=right_fingerprint,
    )


def undecided_outcomes(
    pairs: Sequence[CandidatePair],
    reason_code: str,
    *,
    asts: Mapping[str, Mapping[str, Any]] | None = None,
    fingerprints: Mapping[str, str] | None = None,
    rationale: str | None = None,
) -> tuple[PairOutcome, ...]:
    """整页降级：LLM 失败 / 非法 JSON ⇒ 该页每一对都是 undecided（带真实指纹）。"""

    resolved = asts or {}
    return tuple(
        undecided_outcome(
            pair,
            reason_code,
            left_ast=resolved.get(pair.left),
            right_ast=resolved.get(pair.right),
            rationale=rationale,
            fingerprints=fingerprints,
        )
        for pair in pairs
    )


# ============================================================================
# LLM 出参归一（纯函数，不 import pydantic：出参形状由调用方模型保证）
# ============================================================================


def normalize_adjudication(
    payload: Any,
    pairs: Sequence[CandidatePair],
    *,
    asts: Mapping[str, Mapping[str, Any]] | None = None,
    fingerprints: Mapping[str, str] | None = None,
) -> tuple[tuple[PairOutcome, ...], tuple[str, ...]]:
    """把 LLM 出参归一为逐对结果。

    - 非法 JSON（``None`` / 非映射 / ``verdicts`` 不是数组）⇒ 全部 undecided +
      :data:`REASON_JSON_INVALID`；
    - **缺 pair_id / 漏项** ⇒ 该对 undecided + ``dedup_adjudication_missing_pairs``；
    - 未知裁决值 ⇒ 该对 undecided + ``dedup_unknown_verdict``；
    - 同一 ``pair_id`` 重复出现 ⇒ 首次胜出 + ``dedup_adjudication_duplicate_pairs``。
    """

    pairs_by_id = {pair.pair_id: pair for pair in pairs}
    resolved_asts = asts or {}
    if not isinstance(payload, Mapping) or not isinstance(payload.get("verdicts"), list):
        return (
            tuple(
                undecided_outcome(
                    pair,
                    REASON_JSON_INVALID,
                    left_ast=resolved_asts.get(pair.left),
                    right_ast=resolved_asts.get(pair.right),
                    fingerprints=fingerprints,
                )
                for pair in pairs
            ),
            (REASON_JSON_INVALID,),
        )

    seen: set[str] = set()
    outcomes: dict[str, PairOutcome] = {}
    reasons: list[str] = []
    for raw in payload.get("verdicts") or ():
        if not isinstance(raw, Mapping):
            reasons.append(REASON_JSON_INVALID)
            continue
        pair_id = str(raw.get("pair_id") or "").strip()
        pair = pairs_by_id.get(pair_id)
        if pair is None:
            # 缺 pair_id / 指了本页不存在的对：该条无法归属 ⇒ 单独记账（**不等于漏项**：
            # 漏项由下面"页内没被回答的对"统一判定，两者混在一起会让"多答"看起来像"漏答"）
            reasons.append("dedup_adjudication_unknown_pairs")
            continue
        if pair_id in seen:
            reasons.append("dedup_adjudication_duplicate_pairs")
            continue
        seen.add(pair_id)
        verdict = str(raw.get("verdict") or "").strip().lower()
        if verdict not in DEDUP_VERDICTS:
            reasons.append("dedup_unknown_verdict")
            outcomes[pair_id] = undecided_outcome(
                pair,
                REASON_DEDUP_INCOMPLETE,
                left_ast=resolved_asts.get(pair.left),
                right_ast=resolved_asts.get(pair.right),
                fingerprints=fingerprints,
                rationale=raw.get("rationale"),
            )
            continue
        outcomes[pair_id] = outcome_from_verdict(
            pair,
            verdict,
            left_ast=resolved_asts.get(pair.left) or {},
            right_ast=resolved_asts.get(pair.right) or {},
            fingerprints=fingerprints,
            confidence=_coerce_confidence(raw.get("confidence")),
            rationale=raw.get("rationale"),
            evidence=tuple(
                item for item in (raw.get("evidence") or ()) if isinstance(item, Mapping)
            ),
            reason_code=raw.get("reason_code"),
        )

    missing = [pair for pair in pairs if pair.pair_id not in seen]
    if missing:
        reasons.append("dedup_adjudication_missing_pairs")
        for pair in missing:
            outcomes[pair.pair_id] = undecided_outcome(
                pair,
                REASON_DEDUP_INCOMPLETE,
                left_ast=resolved_asts.get(pair.left),
                right_ast=resolved_asts.get(pair.right),
                fingerprints=fingerprints,
            )
    ordered = tuple(outcomes[pair.pair_id] for pair in pairs if pair.pair_id in outcomes)
    return ordered, tuple(dict.fromkeys(reasons))


def _coerce_confidence(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, min(1.0, number))


# ============================================================================
# 提示词渲染（有界）
# ============================================================================


def _pair_payload(
    pair: CandidatePair,
    asts: Mapping[str, Mapping[str, Any]],
    fingerprints: Mapping[str, str],
) -> dict[str, Any]:
    def side(ref: str) -> dict[str, Any]:
        ast = _canonical(asts.get(ref) or {})
        return {
            "ref": ref,
            "fingerprint": str(fingerprints.get(ref) or ""),
            "statement": str(ast.get("statement") or "")[:400],
            "subject": ast.get("subject"),
            "object": ast.get("object"),
            "obligation": ast.get("obligation"),
            "operator": ast.get("operator"),
            "quantifier": ast.get("quantifier"),
            "condition": ast.get("condition") or [],
            "exceptions": ast.get("exceptions") or [],
        }

    return {
        "pair_id": pair.pair_id,
        "left": side(pair.left),
        "right": side(pair.right),
        "shared_keys": list(pair.shared_keys),
        "coarse_score": round(float(pair.coarse_score), 6),
    }


def render_pair(
    pair: CandidatePair,
    *,
    asts: Mapping[str, Mapping[str, Any]],
    fingerprints: Mapping[str, str],
    max_chars: int = MAX_PAIR_CHARS,
) -> str:
    """**一对**候选的渲染块（≤ ``max_chars``；``pair_id`` 永远排在最前，绝不被截掉）。

    单对内容超长时截断的是"事实明细"，不是这一对本身：模型仍必须给出该对的裁决。
    """

    from ..rule_ir.canonicalize import canonical_json

    payload = _pair_payload(pair, asts, fingerprints)
    pair_id = payload.pop("pair_id")
    # canonical_json 按键排序 ⇒ 单独拼：把 pair_id 提到最前，保证截断后仍逐字可读
    head = canonical_json({"pair_id": pair_id})[:-1] + ","
    body = canonical_json(payload)[1:]
    limit = max(1, int(max_chars))
    text = head + body
    if len(text) > limit:
        keep = max(0, limit - len(head) - len('…（已截断）"}'))
        text = head + body[:keep] + '…（已截断）"}'
    return text


def render_pairs(
    pairs: Sequence[CandidatePair],
    *,
    asts: Mapping[str, Mapping[str, Any]],
    fingerprints: Mapping[str, str],
    max_chars: int = MAX_PAIR_CHARS,
) -> str:
    """把候选对渲染成提示词文本。

    **每一对都必须出现**（页面由 :func:`rule_semantic_index.plan_pages` 按渲染预算切分，
    见那里的说明）：这里只对单对做有界渲染，绝不在整体上截断而丢掉后面的对。
    """

    return "\n".join(
        render_pair(pair, asts=asts, fingerprints=fingerprints, max_chars=max_chars)
        for pair in pairs
    )


# ============================================================================
# Finding / 旧链路 defects
# ============================================================================


def finding_drafts_from_outcomes(
    outcomes: Sequence[PairOutcome],
    *,
    targets: Mapping[str, Mapping[str, Any]] | None = None,
    run_ref: str = "",
) -> tuple[FindingDraft, ...]:
    """只为**实际裁决过**的对产出 Finding（``distinct`` / 无行不产）。

    - ``target_kind="candidate"``、``target_ref`` = 双方指纹较小者、
      ``discriminator`` = 升序指纹对；
    - ``candidate_id`` 挂到 ``target_ref`` 对应的候选（找不到则 ``None``，Finding 仍成立）。
    """

    resolved = targets or {}
    drafts: list[FindingDraft] = []
    for outcome in outcomes:
        if outcome.finding_type is None or outcome.reason_code is None:
            continue
        host_ref = outcome.left if resolved.get(outcome.left) else outcome.right
        host = resolved.get(host_ref) or {}
        host_fingerprint = str(host.get("fingerprint") or "")
        if host_fingerprint and host_fingerprint != outcome.target_ref:
            host_ref = outcome.right if host_ref == outcome.left else outcome.left
            host = resolved.get(host_ref) or {}
        impact = dict(outcome.impact)
        impact["affected_candidate_ids"] = sorted(
            str(resolved[ref]["candidate_id"])
            for ref in (outcome.left, outcome.right)
            if ref in resolved and resolved[ref].get("candidate_id")
        )
        impact["batch_scope"] = impact.get("batch_scope") or "run"
        drafts.append(
            FindingDraft(
                finding_type=outcome.finding_type,
                reason_code=outcome.reason_code,
                severity=outcome.severity or "warning",
                blocking=bool(outcome.blocking),
                target_kind="candidate",
                target_ref=outcome.target_ref or run_ref,
                discriminator=outcome.discriminator or None,
                evidence=tuple(outcome.evidence),
                impact=impact,
                proposals=tuple(outcome.proposals),
                recommended_action=outcome.recommended_action,
                cluster_key=outcome.cluster,
                candidate_no=host.get("candidate_no"),
                stage="semantic_dedup",
            )
        )
    return tuple(drafts)


def incomplete_findings(
    reasons: Sequence[str], *, run_ref: str
) -> tuple[FindingDraft, ...]:
    """incomplete 的 run 级载体：**无论 Finding 是否被 resolve，stage 行仍是独立事实源**。"""

    unique = tuple(dict.fromkeys(str(reason) for reason in reasons if reason))
    if not unique:
        return ()
    return (
        FindingDraft(
            finding_type="uncertainty",
            reason_code=REASON_DEDUP_INCOMPLETE,
            severity="error",
            blocking=True,
            target_kind="run",
            target_ref=run_ref or REASON_DEDUP_INCOMPLETE,
            discriminator=f"{REASON_DEDUP_INCOMPLETE}:{'|'.join(unique)}"[:128],
            evidence=(
                {
                    "kind": "dedup_incomplete",
                    "ref": {"reasons": list(unique)},
                },
            ),
            impact={
                "stage": "semantic_dedup",
                "incomplete_reasons": list(unique),
                "risk_level": "high",
                "bulkable": False,
                "reversible": True,
            },
            recommended_action="recompile",
            stage="semantic_dedup",
        ),
    )


def legacy_conflict_from_outcome(
    outcome: PairOutcome,
    *,
    left_code: str,
    right_code: str,
) -> dict[str, Any] | None:
    """旧链路：结果 → ``apply_conflicts_as_defects`` 吃的冲突字典。

    描述文本按**原因码确定性生成**（不用 LLM 自由文本），因为旧链路用描述做去重键：
    措辞一变就会把同一条冲突判成"新冲突"并反复重开缺陷。
    """

    if outcome.finding_type is None or outcome.reason_code is None:
        return None
    description = LEGACY_REASON_DESCRIPTIONS.get(
        outcome.reason_code, "两条规则被判定为相互冲突"
    )
    return {
        "rule_ids": [str(outcome.left), str(outcome.right)],
        "rule_codes": [str(left_code), str(right_code)],
        "type": LEGACY_DEFECT_TYPES.get(outcome.finding_type, "logical_contradiction"),
        "severity": outcome.severity or "error",
        "description": (
            f"涉及规则 {left_code}、{right_code}：{description}"
            f"（{outcome.reason_code}）"
        ),
    }


# ============================================================================
# 模式解析（随 rules.lifecycle_v2_mode；fail-closed）
# ============================================================================


def _flag_entry(payload: Any) -> Any:
    if payload is None:
        return None
    if hasattr(payload, "flag"):  # PipelineFlagsSnapshot（鸭子类型，不反向依赖）
        try:
            return payload.flag(LIFECYCLE_MODE_KEY)
        except Exception:  # pragma: no cover - 快照实现不应抛
            return None
    if isinstance(payload, Mapping):
        for container_key in ("flags", "modes", "effective"):
            inner = payload.get(container_key)
            if isinstance(inner, Mapping) and LIFECYCLE_MODE_KEY in inner:
                return inner[LIFECYCLE_MODE_KEY]
        if LIFECYCLE_MODE_KEY in payload:
            return payload[LIFECYCLE_MODE_KEY]
    return None


def _kill_switch_on(payload: Any) -> bool:
    if not isinstance(payload, Mapping):
        return False
    for container in (payload, payload.get("global")):
        if isinstance(container, Mapping) and container.get("kill_switch") is True:
            return True
    return False


def _entry_effective(entry: Any) -> str | None:
    if entry is None:
        return None
    if isinstance(entry, str):
        return entry.strip().lower() or None
    if isinstance(entry, Mapping):
        for key in ("effective", "mode", "value"):
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip().lower()
        return None
    for attribute in ("effective", "mode"):
        value = getattr(entry, attribute, None)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return None


def resolve_legacy_dedup_mode(flags_snapshot: Any) -> str:
    """``off`` / ``shadow`` / ``live``（``canary`` 命中由快照解析后等同 ``on``）。

    fail-closed：空快照、缺键、非法值、Kill Switch ⇒ ``off``（旧链路逐字节不变）。
    """

    if _kill_switch_on(flags_snapshot):
        return "off"
    effective = _entry_effective(_flag_entry(flags_snapshot))
    if effective == "shadow":
        return "shadow"
    if effective in ("on", "canary"):
        return "live"
    return "off"


__all__ = [
    "DECIDED_BY_DETERMINISTIC",
    "DECIDED_BY_LLM",
    "DECIDED_BY_UNDECIDED",
    "DEDUP_FINDING_DEFAULT_ROW",
    "DEDUP_FINDING_ROWS",
    "DEDUP_KNOWN_REASON_CODES",
    "DEDUP_MAX_CANDIDATE_PAIRS_DEFAULT",
    "DEDUP_PAIRS_PER_CALL_DEFAULT",
    "DEDUP_VERDICTS",
    "ADJUDICATION_DIAGNOSTICS",
    "INCOMPLETE_REASONS",
    "is_incomplete_reason",
    "LEGACY_DEFECT_TYPES",
    "LEGACY_REASON_DESCRIPTIONS",
    "LIFECYCLE_MODE_KEY",
    "MAX_PAIR_CHARS",
    "ONTOLOGY_GAP_COARSE_THRESHOLD",
    "OPPOSITE_OBLIGATIONS",
    "PAYLOAD_PAIRS_PER_CANDIDATE",
    "PairOutcome",
    "REASON_DEDUP_INCOMPLETE",
    "REASON_DUPLICATE_STATEMENT",
    "REASON_JSON_INVALID",
    "REASON_LLM_FAILED",
    "REASON_OBLIGATION_CONFLICT",
    "REASON_SEMANTIC_CONFLICT",
    "REASON_THRESHOLD_CONFLICT",
    "REASON_THRESHOLD_OVERLAP",
    "ROW_DUPLICATE_CONTENT",
    "ROW_DUPLICATE_SIGNATURE",
    "ROW_OVERLAP",
    "ROW_UNDECIDED",
    "VERDICT_UNDECIDED",
    "cluster_key",
    "conflict_kind",
    "cross_scope_of",
    "deterministic_kind",
    "deterministic_outcome",
    "finding_drafts_from_outcomes",
    "finding_row_for",
    "incomplete_findings",
    "legacy_conflict_from_outcome",
    "normalize_adjudication",
    "obligations_opposite",
    "ontology_gap_of",
    "outcome_from_verdict",
    "page_char_budget",
    "pair_identity",
    "render_pair",
    "render_pairs",
    "resolve_legacy_dedup_mode",
    "scope_delta_of",
    "undecided_outcome",
    "undecided_outcomes",
]
