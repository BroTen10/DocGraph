# -*- coding: utf-8 -*-
"""Task E2.5 / C1：规则结构索引与**候选对生成**（纯库：只 import stdlib + :mod:`app.rule_ir`）。

本模块取代"按 doc_type 分组 + 组内全量两两比较"的候选生成方式，做三件事：

1. **7 层倒排键**（:data:`LAYERS`，任一层同桶即互为候选）：

   ==================== ==========================================================
   ``signature``         E2.1 ``structural_signature``（结构 + 组合语义）
   ``side_field``        主客侧分别的 ``(object_type, field)``（带 subject/object 标签）
   ``cross_side_field``  **不分主客侧**的 ``(object_type, field)``——覆盖"跨 scope 但可能同时适用"
   ``clause``            条件 + 例外文本的**无序**集合签名（空集不产键）
   ``object_type``       AST 任意位置出现过的每个 ``object_type``（含 evidence_requirements）
   ``operator_object_type`` 规范化算子（有 ``aggregate`` 时为 ``{aggregate}_{operator}``）+ 对象类型
   ``literal_set``       AST 里出现的每个字面量元素（逐元素成键 ⇒ 共享一个选项词即可召回）
   ==================== ==========================================================

2. **桶度有界**（:data:`MAX_BUCKET_RULES`）：桶度超限先按次级键（``side_field`` →
   ``operator_object_type`` → ``literal_set``）切分；仍超限则**截断并按
   :class:`BucketOverflow` 结构化上报**，计入 ``incomplete``——绝不静默截断。
3. **亚二次配对**：全局去重 + 稳定排序 + 词面粗排（只对候选对调用）+ 预算封顶
   （:data:`DEFAULT_MAX_CANDIDATE_PAIRS`），超预算同样结构化上报。

复杂度：每规则 ≤ :data:`MAX_KEYS_PER_RULE` 个键 ⇒ 键→规则入射是 O(n)；桶度 ≤ ``C`` 时
配对数 ≤ ``n·K·(C−1)/2``（``K=8, C=200`` ⇒ 线性上界）；桶度超限走截断，上界仍是线性。

**领域中立**：本模块没有任何业务字面量、别名表或关键词表（红线 1）；键只由 AST 的结构与值
拼出。**不合并、不改候选、不写状态**（E2.5 只出 Finding + proposal + impact）。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Callable, Final

from ..rule_ir.canonicalize import (
    canonical_json,
    canonicalize_ast,
    structural_signature,
)

#: 7 层候选通道（顺序 = 优先级 = 分页排序的第一关键字）。
LAYERS: tuple[str, ...] = (
    "signature",
    "side_field",
    "cross_side_field",
    "clause",
    "object_type",
    "operator_object_type",
    "literal_set",
)

#: 层名 → 优先级（越小越强）。
LAYER_PRIORITY: Mapping[str, int] = {layer: order for order, layer in enumerate(LAYERS)}

#: 每条规则的键数上限（按 :data:`LAYERS` 顺序取前 N 个；超出只影响层覆盖，不影响身份）。
MAX_KEYS_PER_RULE: Final[int] = 8

#: 单桶规则数上限（**结构性守卫常量**，不开放人工调参：超出走切分 → 截断 + 上报）。
MAX_BUCKET_RULES: Final[int] = 200

#: 候选对预算默认值（真源是 KNOB ``rules.dedup_max_candidate_pairs``）。
DEFAULT_MAX_CANDIDATE_PAIRS: Final[int] = 600

#: 单批裁决对数默认值（真源是 KNOB ``rules.dedup_pairs_per_call``）。
DEFAULT_PAIRS_PER_CALL: Final[int] = 12

#: 空集哨兵（条件 / 例外签名用；**不产键**，只用于签名比较）。
EMPTY_SET_SENTINEL: Final[str] = "∅"

#: 桶度超限时优先尝试的次级切分键（按此顺序逐个尝试）。
SECONDARY_LAYERS: tuple[str, ...] = ("side_field", "operator_object_type", "literal_set")

#: 候选对**收集**阶段的全局安全上限（防止"全表同键"语料把内存/时间打爆）。
#: 触顶即停并计入 ``incomplete``（``dedup_collection_capped``）——绝不静默。
DEFAULT_MAX_COLLECTED_PAIRS: Final[int] = 20_000
HARD_MAX_COLLECTED_PAIRS: Final[int] = 200_000

#: 每规则允许"丢键"的层数上限：**每层先各占一槽**（见 :func:`index_keys`），
#: 余量再按层优先级补同层的第 2、3…个键。§9.1 的召回靠"层覆盖"而非"键数量"。
RESERVED_LAYER_SLOTS: Final[int] = len(LAYERS)

#: 粗排字符 n-gram 长度（词面近似，不做语义判定）。
_NGRAM: Final[int] = 3

_ALNUM_RE = re.compile(r"[0-9a-z]+")


# ============================================================================
# AST 视图（纯函数：只读 AST，绝不改写）
# ============================================================================


def structural_signature_of(ast: Mapping[str, Any]) -> str:
    """E2.1 结构签名（``statement`` / 身份 / 出处不参与）。"""

    return structural_signature(ast if isinstance(ast, Mapping) else {})


def _side_of(ast: Mapping[str, Any], name: str) -> Mapping[str, Any] | None:
    side = ast.get(name)
    return side if isinstance(side, Mapping) else None


def side_object_type(side: Mapping[str, Any] | None) -> str:
    """侧的对象类型：``object_type`` 优先，``doc_type`` 是 legacy 折叠来源。"""

    if not isinstance(side, Mapping):
        return ""
    for key in ("object_type", "doc_type"):
        value = side.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().lower()
    return ""


def side_field(side: Mapping[str, Any] | None) -> str:
    """侧的字段（空 ⇒ 通配 ``*``）。"""

    if not isinstance(side, Mapping):
        return "*"
    value = side.get("field")
    if isinstance(value, str) and value.strip():
        return value.strip().lower()
    return "*"


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        try:
            return canonical_json(value).strip('"')
        except (TypeError, ValueError):  # pragma: no cover - 非有限浮点
            return str(value)
    return str(value).strip()


def literal_text(value: Any) -> str:
    """字面量的归一文本（桶键用；大小写与空白不影响召回，精确比较另用 canonical 形式）。"""

    if isinstance(value, (list, tuple)):
        return "|".join(literal_text(item) for item in value)
    return _text(value).lower()


def literal_values(ast: Mapping[str, Any]) -> tuple[str, ...]:
    """AST 主客侧声明的字面量（有序、去重；空集返回 ``()``）。"""

    values: list[str] = []
    for name in ("subject", "object"):
        side = _side_of(ast, name)
        if side is None or "literal" not in side:
            continue
        raw = side.get("literal")
        items = raw if isinstance(raw, (list, tuple)) else [raw]
        for item in items:
            text = literal_text(item)
            if text and text not in values:
                values.append(text)
    return tuple(values)


def literal_set_signature(ast: Mapping[str, Any]) -> str:
    """字面量集合签名（空集 ⇒ :data:`EMPTY_SET_SENTINEL`）。"""

    values = literal_values(ast)
    return "|".join(sorted(values)) if values else EMPTY_SET_SENTINEL


def _clause_entry_text(item: Any) -> str:
    if isinstance(item, Mapping):
        text = item.get("text")
        if isinstance(text, str) and text.strip():
            return text
        parts = [
            _text(item.get(key))
            for key in ("field", "operator", "value")
            if item.get(key) is not None
        ]
        return " ".join(part for part in parts if part)
    return _text(item)


def normalized_text_set(values: Iterable[Any]) -> tuple[str, ...]:
    """文本集合签名：只留字母数字、小写、去重、排序（**顺序无关**）。"""

    normalized: set[str] = set()
    for value in values or ():
        text = _clause_entry_text(value)
        tokens = _ALNUM_RE.findall(text.lower())
        joined = "".join(tokens)
        if joined:
            normalized.add(joined)
    return tuple(sorted(normalized))


def clause_signature(ast: Mapping[str, Any]) -> str:
    """条件 + 例外的文本集合签名（空集 ⇒ :data:`EMPTY_SET_SENTINEL`）。"""

    values: list[Any] = []
    for key in ("condition", "exceptions"):
        raw = ast.get(key)
        if isinstance(raw, (list, tuple)):
            values.extend(raw)
        elif raw not in (None, "", {}, []):
            values.append(raw)
    normalized = normalized_text_set(values)
    return "|".join(normalized) if normalized else EMPTY_SET_SENTINEL


def conditions_compatible(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """条件是否**可能同时成立**（确定性判定只吃这一条；其余交 LLM）。

    只有"双方都有条件且文本集合不同"时才认为需要 LLM 裁决；一方无条件（或双方条件一致）
    视为可能同时适用。这不是关键词表，只是文本集合的相等/空集判定。
    """

    left_sig = clause_signature(left)
    right_sig = clause_signature(right)
    if left_sig == EMPTY_SET_SENTINEL or right_sig == EMPTY_SET_SENTINEL:
        return True
    return left_sig == right_sig


def object_types_of(ast: Mapping[str, Any]) -> tuple[str, ...]:
    """AST **任意位置**出现过的对象类型（主客侧 + ``evidence_requirements``）。"""

    found: list[str] = []
    for name in ("subject", "object"):
        value = side_object_type(_side_of(ast, name))
        if value and value not in found:
            found.append(value)
    requirements = ast.get("evidence_requirements")
    if isinstance(requirements, (list, tuple)):
        for item in requirements:
            if not isinstance(item, Mapping):
                continue
            for key in ("object_type", "doc_type"):
                value = item.get(key)
                if isinstance(value, str) and value.strip():
                    text = value.strip().lower()
                    if text not in found:
                        found.append(text)
                    break
    return tuple(found)


def operator_key(ast: Mapping[str, Any]) -> str:
    """规范化算子键：有 ``aggregate`` 时为 ``{aggregate}_{operator}``。"""

    canonical = canonicalize_ast(ast if isinstance(ast, Mapping) else {})
    operator = _text(canonical.get("operator")).lower() or "*"
    aggregate = _text(canonical.get("aggregate")).lower()
    return f"{aggregate}_{operator}" if aggregate else operator


def side_fingerprints(ast: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    """两侧的 ``(object_type, field)``（去重、保序）；没有身份信息的侧不产生条目。"""

    pairs: list[tuple[str, str]] = []
    for name in ("subject", "object"):
        side = _side_of(ast, name)
        if not isinstance(side, Mapping):
            continue
        object_type = side_object_type(side)
        field_name = side_field(side)
        if not object_type and field_name == "*":
            continue
        pair = (object_type or "*", field_name)
        if pair not in pairs:
            pairs.append(pair)
    return tuple(pairs)


def threshold_of(ast: Mapping[str, Any]) -> tuple[str, str, str] | None:
    """规则声明的**阈值身份**：``(object_type, field, literal)``。

    取"带字段的一侧 + 另一侧的字面量"；缺任一项返回 ``None``（无可比阈值）。
    """

    subject = _side_of(ast, "subject")
    obj = _side_of(ast, "object")
    candidates = (
        (subject, obj),
        (obj, subject),
    )
    for anchor, counter in candidates:
        if not isinstance(anchor, Mapping) or not isinstance(counter, Mapping):
            continue
        object_type = side_object_type(anchor)
        field_name = side_field(anchor)
        if not object_type or field_name == "*":
            continue
        raw_literal = counter.get("literal")
        if isinstance(raw_literal, (list, tuple, dict)) or raw_literal is None:
            # 集合型字面量是"成员清单"不是"阈值"：不参与阈值冲突判定（交集/包含属语义判断）
            continue
        literal = literal_text(raw_literal)
        if not literal:
            continue
        return (object_type, field_name, literal)
    return None


# ============================================================================
# 7 层键
# ============================================================================


def raw_keys(ast: Mapping[str, Any]) -> dict[str, tuple[str, ...]]:
    """一条规则的**全部**候选键（按层分组，未做数量截断）。"""

    canonical = canonicalize_ast(ast if isinstance(ast, Mapping) else {})
    grouped: dict[str, list[str]] = {layer: [] for layer in LAYERS}
    grouped["signature"].append(f"signature|{structural_signature(canonical)}")

    for name in ("subject", "object"):
        side = _side_of(canonical, name)
        if not isinstance(side, Mapping):
            continue
        object_type = side_object_type(side)
        field_name = side_field(side)
        if not object_type and field_name == "*":
            continue
        grouped["side_field"].append(f"side_field|{name}|{object_type or '*'}|{field_name}")
    for object_type, field_name in side_fingerprints(canonical):
        grouped["cross_side_field"].append(f"cross_side_field|{object_type}|{field_name}")

    clause = clause_signature(canonical)
    if clause != EMPTY_SET_SENTINEL:
        grouped["clause"].append(f"clause|{clause}")

    object_types = object_types_of(canonical)
    for object_type in object_types:
        grouped["object_type"].append(f"object_type|{object_type}")

    operator = operator_key(canonical)
    for object_type in object_types:
        grouped["operator_object_type"].append(
            f"operator_object_type|{operator}|{object_type}"
        )

    for literal in literal_values(canonical):
        grouped["literal_set"].append(f"literal_set|{literal}")

    return {
        layer: tuple(dict.fromkeys(values)) for layer, values in grouped.items() if values
    }


def index_keys(ast: Mapping[str, Any], *, max_keys: int = MAX_KEYS_PER_RULE) -> tuple[str, ...]:
    """一条规则的倒排键（≤ ``max_keys``；**每层先各占一槽** ⇒ 弱层不被强层挤掉）。"""

    selected, _dropped = select_keys(raw_keys(ast), max_keys=max_keys)
    return selected


def keys_by_layer(ast: Mapping[str, Any]) -> dict[str, tuple[str, ...]]:
    """按层分组的键（未截断；供"层覆盖"断言与丢键上报使用）。"""

    canonical = canonicalize_ast(ast if isinstance(ast, Mapping) else {})
    grouped: dict[str, list[str]] = {layer: [] for layer in LAYERS}
    for key in index_keys(canonical, max_keys=10**6):
        grouped.setdefault(key.split("|", 1)[0], []).append(key)
    return {layer: tuple(values) for layer, values in grouped.items()}


def select_keys(
    grouped: Mapping[str, Sequence[str]], *, max_keys: int = MAX_KEYS_PER_RULE
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """挑键：**每层先各占一槽**（弱层不再被强层挤掉），余量再按层优先级补同层键。

    Returns:
        ``(selected_keys, dropped_layers)``——``dropped_layers`` 是本规则**确实有键但没装下**
        的层（结构化上报进 stage payload，不静默）。
    """

    limit = max(1, int(max_keys))
    selected: list[str] = []
    for layer in LAYERS:  # 第一轮：每层一个槽位（层覆盖优先）
        values = grouped.get(layer) or ()
        if values:
            selected.append(values[0])
    for layer in LAYERS:  # 第二轮：余量按层优先级补同层键
        for key in (grouped.get(layer) or ())[1:]:
            if len(selected) >= limit:
                break
            selected.append(key)
        if len(selected) >= limit:
            break
    selected = list(dict.fromkeys(selected))[:limit]
    chosen = set(selected)
    dropped = tuple(
        layer
        for layer in LAYERS
        if any(key not in chosen for key in (grouped.get(layer) or ()))
    )
    return tuple(selected), dropped


# ============================================================================
# 词面粗排（可替换接口）
# ============================================================================


def _ngrams(text: str) -> set[str]:
    normalized = "".join(_ALNUM_RE.findall(str(text or "").lower()))
    if len(normalized) < _NGRAM:
        return {normalized} if normalized else set()
    return {normalized[i : i + _NGRAM] for i in range(len(normalized) - _NGRAM + 1)}


def _lexical_text(ast: Mapping[str, Any]) -> str:
    parts = [
        _text(ast.get("statement")),
        " ".join(normalized_text_set(ast.get("condition") or ())),
        " ".join(normalized_text_set(ast.get("exceptions") or ())),
    ]
    return " ".join(part for part in parts if part)


def coarse_score(left: Mapping[str, Any], right: Mapping[str, Any]) -> float:
    """词面粗排分（字符 3-gram Jaccard，0..1）。**只对候选对调用**。"""

    first = _ngrams(_lexical_text(left))
    second = _ngrams(_lexical_text(right))
    if not first or not second:
        return 0.0
    return len(first & second) / len(first | second)


# ============================================================================
# 候选对 / 索引结果
# ============================================================================


@dataclass(frozen=True)
class IndexedRule:
    """一条被索引的规则（ref → 结构事实）。"""

    ref: str
    ast: Mapping[str, Any] = field(default_factory=dict)
    keys: tuple[str, ...] = ()
    signature: str = ""
    statement: str = ""
    object_types: tuple[str, ...] = ()
    literal_set: tuple[str, ...] = ()
    content_digest: str = ""
    #: 有键但没装进 ``MAX_KEYS_PER_RULE`` 的层（结构化上报，不静默）
    dropped_layers: tuple[str, ...] = ()

    def shares(self, layer: str) -> bool:
        return any(key.startswith(f"{layer}|") for key in self.keys)


@dataclass(frozen=True)
class CandidatePair:
    """一对候选规则（``left`` < ``right``，稳定；同一对只出现一次）。"""

    left: str
    right: str
    layers: tuple[str, ...] = ()
    shared_keys: tuple[str, ...] = ()
    coarse_score: float = 0.0

    @property
    def pair_id(self) -> str:
        return f"{self.left}|{self.right}"

    @property
    def layer_priority(self) -> int:
        return min((LAYER_PRIORITY.get(layer, 99) for layer in self.layers), default=99)


@dataclass(frozen=True)
class BucketOverflow:
    """桶度超限（次级键切不动）的结构化记录（**绝不静默截断**）。"""

    key: str
    degree: int
    kept: int
    dropped_layer: str
    #: 该桶内**没有被送进候选集**的对数（精确值，不静默）
    dropped_pairs: int = 0


@dataclass(frozen=True)
class BucketSplit:
    """桶度超限但**切分成功**的结构化记录。

    切分成功不等于"没有损失"：子桶之间的对（尤其是 size=1 的子桶）可能装不进收集预算。
    这里把"本桶未送出的对数"记成事实并计入 ``incomplete``——审查发现的
    "n=200→19900 / n=201→0 且 incomplete=False"就是这样漏出去的。

    ``dropped_pairs`` 是**本桶口径**（保守）：同一对若已由其它键的桶送出，仍可能被本桶
    记一次；真正决定召回的是候选集本身，本字段只用于"哪里有损失"的定位。
    """

    key: str
    degree: int
    groups: int
    singleton_groups: int
    emitted_pairs: int
    dropped_pairs: int


@dataclass(frozen=True)
class SemanticIndex:
    """一次索引的完整结果（含全部截断事实与 incomplete 判定）。"""

    rules: tuple[IndexedRule, ...] = ()
    pairs: tuple[CandidatePair, ...] = ()
    truncated_layers: tuple[str, ...] = ()
    bucket_overflow: tuple[BucketOverflow, ...] = ()
    bucket_split: tuple[BucketSplit, ...] = ()
    rules_unindexed: tuple[str, ...] = ()
    coarse_calls: int = 0
    max_bucket_rules: int = MAX_BUCKET_RULES
    #: 桶内配对**生成**的对数（预算封顶**之前**；``coarse_calls == pairs_generated``）
    pairs_generated: int = 0
    #: 收集阶段触顶（``dedup_collection_capped``）
    collection_capped: bool = False

    # ----- 查询 -----

    def rule(self, ref: str) -> IndexedRule | None:
        for item in self.rules:
            if item.ref == ref:
                return item
        return None

    def keys_of(self, ref: str) -> tuple[str, ...]:
        item = self.rule(ref)
        return item.keys if item is not None else ()

    def ast_of(self, ref: str) -> Mapping[str, Any]:
        item = self.rule(ref)
        return item.ast if item is not None else {}

    def pairs_of(self, ref: str) -> tuple[CandidatePair, ...]:
        return tuple(pair for pair in self.pairs if ref in (pair.left, pair.right))

    # ----- 完成度 -----

    @property
    def pairs_total(self) -> int:
        return len(self.pairs)

    @property
    def incomplete_reasons(self) -> tuple[str, ...]:
        reasons: list[str] = []
        if self.rules_unindexed:
            reasons.append("dedup_rules_unindexed")
        if self.bucket_overflow:
            reasons.append("dedup_bucket_overflow")
        # 只按**实际丢弃**判 incomplete：切分出 size=1 的子桶本身不等于丢对
        # （子桶之间的对已按确定性顺序补送；真的没送进去才由 dropped_pairs 记账）
        if any(item.dropped_pairs > 0 for item in self.bucket_split):
            reasons.append("dedup_bucket_split_loss")
        if "pair_budget" in self.truncated_layers:
            reasons.append("dedup_pair_budget_exhausted")
        if self.collection_capped:
            reasons.append("dedup_collection_capped")
        return tuple(reasons)

    @property
    def incomplete(self) -> bool:
        return bool(self.incomplete_reasons)

    def to_payload(self) -> dict[str, Any]:
        """阶段行 / 报告用的结构化事实（distinct 判决同样只进这里，R2）。"""

        dropped_layers: dict[str, int] = {}
        for rule in self.rules:
            for layer in rule.dropped_layers:
                dropped_layers[layer] = dropped_layers.get(layer, 0) + 1
        return {
            "rules_indexed": len(self.rules),
            "rules_unindexed": list(self.rules_unindexed),
            "pairs_total": self.pairs_total,
            "pairs_generated": self.pairs_generated,
            "pairs_truncated": "pair_budget" in self.truncated_layers,
            "truncated_layers": list(self.truncated_layers),
            "collection_capped": self.collection_capped,
            "bucket_overflow": [
                {
                    "key": item.key,
                    "degree": item.degree,
                    "kept": item.kept,
                    "dropped_layer": item.dropped_layer,
                    "dropped_pairs": item.dropped_pairs,
                }
                for item in self.bucket_overflow
            ],
            "bucket_split": [
                {
                    "key": item.key,
                    "degree": item.degree,
                    "groups": item.groups,
                    "singleton_groups": item.singleton_groups,
                    "emitted_pairs": item.emitted_pairs,
                    "dropped_pairs": item.dropped_pairs,
                }
                for item in self.bucket_split
            ],
            "bucket_split_singletons": sum(
                item.singleton_groups for item in self.bucket_split
            ),
            "bucket_split_dropped_pairs": sum(
                item.dropped_pairs for item in self.bucket_split
            ),
            # 键槽位不足而丢掉的层（按规则计数；E2.5 每层先各占一槽，正常应为空）
            "dropped_layers": dropped_layers,
            "max_bucket_rules": self.max_bucket_rules,
            "coarse_score_calls": self.coarse_calls,
            "layers": list(LAYERS),
        }


def _rule_sort_key(ref: str) -> tuple[str, str]:
    return (ref, ref)


def _split_bucket(
    members: Sequence[str],
    *,
    keys_by_ref: Mapping[str, tuple[str, ...]],
    max_bucket_rules: int,
) -> list[tuple[str, list[str]]] | None:
    """桶度超限：按次级键逐层切分；任一层可切到全部 ≤ 上限即返回，否则 ``None``。"""

    for layer in SECONDARY_LAYERS:
        groups: dict[str, list[str]] = {}
        for ref in members:
            sub_keys = [key for key in keys_by_ref.get(ref, ()) if key.startswith(f"{layer}|")]
            if not sub_keys:
                groups.setdefault(f"{layer}|<none>", []).append(ref)
                continue
            for sub_key in sub_keys:
                groups.setdefault(sub_key, []).append(ref)
        if groups and all(len(group) <= max_bucket_rules for group in groups.values()):
            return sorted(groups.items())
    return None


def _pairs_within(members: Sequence[str]) -> Iterable[tuple[str, str]]:
    """桶内（升序成员）的所有无序对。"""

    for position, left in enumerate(members):
        for right in members[position + 1 :]:
            yield (left, right)


def _collect_pairs(
    buckets: Mapping[str, Sequence[str]],
    *,
    keys_by_ref: Mapping[str, tuple[str, ...]],
    max_bucket_rules: int,
    collection_cap: int,
) -> tuple[
    dict[tuple[str, str], set[str]],
    list[BucketOverflow],
    list[BucketSplit],
    list[str],
    bool,
]:
    """桶内配对（**有界且全部有账**）。

    四种情形都有结构化记录：

    1. 桶度 ≤ ``C``：桶内两两配对（≤ ``C(C-1)/2``）；
    2. 桶度 > ``C`` 但**整桶对数装得进剩余收集预算**：整桶配对（最优召回，不切分、无损失）；
    3. 桶度 > ``C`` 且必须切分：先配子桶内的对，再按确定性顺序补**子桶之间**的对
       （两者都受剩余预算约束）→ 未送进候选集的对数**精确记账**为
       :class:`BucketSplit.dropped_pairs`（``dropped_pairs > 0`` ⇒ incomplete）；
    4. 桶度 > ``C`` 且切分失败：截断到前 ``C`` 条 + :class:`BucketOverflow`（含丢失对数）。

    全局收集上限 ``collection_cap`` 触顶即停并返回 ``capped=True``（判 incomplete）——
    这是内存/时间安全阀，不是"静默优化"。

    **不变量**：任何 ``degree > C`` 的桶，要么把桶内对全部送进候选集，要么给出
    ``dropped_pairs > 0`` 的结构化事实；不存在"既没送、也没账"的桶。
    """

    pair_layers: dict[tuple[str, str], set[str]] = {}
    overflow: list[BucketOverflow] = []
    splits: list[BucketSplit] = []
    truncated: list[str] = []
    collected = 0
    capped = False

    def _emit(pair: tuple[str, str], layer: str) -> bool:
        nonlocal collected
        if collected >= collection_cap:
            return False
        pair_layers.setdefault(pair, set()).add(layer)
        collected += 1
        return True

    for key in sorted(buckets):
        layer = key.split("|", 1)[0]
        members = sorted(buckets[key], key=_rule_sort_key)
        degree = len(members)
        total = degree * (degree - 1) // 2
        if degree <= max_bucket_rules or total <= collection_cap - collected:
            # 桶度不超限，或整桶对数仍装得进剩余预算 ⇒ 整桶配对（不切分、零损失）
            for pair in _pairs_within(members):
                if not _emit(pair, layer):
                    capped = True
                    break
            continue

        split = _split_bucket(
            members, keys_by_ref=keys_by_ref, max_bucket_rules=max_bucket_rules
        )
        if split is None:
            kept = members[:max_bucket_rules]
            emitted = 0
            for pair in _pairs_within(kept):
                if not _emit(pair, layer):
                    capped = True
                    break
                emitted += 1
            overflow.append(
                BucketOverflow(
                    key=key,
                    degree=degree,
                    kept=len(kept),
                    dropped_layer=SECONDARY_LAYERS[-1],
                    dropped_pairs=max(0, total - emitted),
                )
            )
            if key not in truncated:
                truncated.append(key)
            continue

        # 必须切分：子桶内 + 子桶之间（都受剩余预算约束），损失精确记账
        emitted = 0
        seen: set[tuple[str, str]] = set()
        for _sub_key, sub_members in split:
            if len(sub_members) < 2:
                continue
            for pair in _pairs_within(sorted(sub_members, key=_rule_sort_key)):
                if pair in seen:
                    continue
                seen.add(pair)
                if not _emit(pair, layer):
                    capped = True
                    break
                emitted += 1
            if capped:
                break
        if not capped:
            for pair in _pairs_within(members):
                if pair in seen:
                    continue
                seen.add(pair)
                if not _emit(pair, layer):
                    capped = True
                    break
                emitted += 1
        splits.append(
            BucketSplit(
                key=key,
                degree=degree,
                groups=len(split),
                singleton_groups=sum(1 for _sub, sub in split if len(sub) == 1),
                emitted_pairs=emitted,
                dropped_pairs=max(0, total - emitted),
            )
        )
    return pair_layers, overflow, splits, truncated, capped


def collection_cap_for(max_pairs: int) -> int:
    """收集阶段的安全上限：``max(4·预算, 20000)``，硬顶 :data:`HARD_MAX_COLLECTED_PAIRS`。"""

    return min(
        HARD_MAX_COLLECTED_PAIRS,
        max(4 * max(0, int(max_pairs)), DEFAULT_MAX_COLLECTED_PAIRS),
    )


def build_index(
    rules: Mapping[str, Mapping[str, Any]] | Iterable[tuple[str, Mapping[str, Any]]],
    *,
    max_pairs: int = DEFAULT_MAX_CANDIDATE_PAIRS,
    max_bucket_rules: int = MAX_BUCKET_RULES,
    max_keys: int = MAX_KEYS_PER_RULE,
    scorer: Callable[[Mapping[str, Any], Mapping[str, Any]], float] | None = None,
    collection_cap: int | None = None,
) -> SemanticIndex:
    """建倒排索引并生成候选对（**绝不全量两两比较**）。

    Args:
        rules: ``ref → AST``（或 ``(ref, AST)`` 序列）；``ref`` 由调用方决定
            （编译器用 ``c{candidate_no}``，旧链路用规则 id）。
        max_pairs: 候选对预算（KNOB ``rules.dedup_max_candidate_pairs``）。
        max_bucket_rules: 单桶规则数上限（结构性守卫常量）。
        max_keys: 每规则键数上限（**每层先各占一槽**，余量再补同层键）。
        scorer: 词面粗排实现（**可替换接口**；默认 :func:`coarse_score`）。
        collection_cap: 收集阶段安全上限（默认 :func:`collection_cap_for`）。

    Returns:
        :class:`SemanticIndex`（含 ``truncated_layers`` / ``bucket_overflow`` /
        ``rules_unindexed`` 等**结构化**截断事实）。
    """

    items: list[tuple[str, Mapping[str, Any]]] = (
        list(rules.items()) if isinstance(rules, Mapping) else list(rules)
    )
    items.sort(key=lambda item: _rule_sort_key(str(item[0])))

    indexed: list[IndexedRule] = []
    buckets: dict[str, list[str]] = {}
    keys_by_ref: dict[str, tuple[str, ...]] = {}
    unindexed: list[str] = []
    asts: dict[str, Mapping[str, Any]] = {}

    for raw_ref, raw_ast in items:
        ref = str(raw_ref)
        canonical = canonicalize_ast(raw_ast if isinstance(raw_ast, Mapping) else {})
        grouped = raw_keys(canonical)
        keys, dropped_layers = select_keys(grouped, max_keys=max_keys)
        asts[ref] = canonical
        keys_by_ref[ref] = keys
        # 只有 signature 键 = 没有任何身份/范围线索（E2.1 下 subject 必填，正常不存在）
        if not [key for key in keys if not key.startswith("signature|")]:
            unindexed.append(ref)
        for key in keys:
            buckets.setdefault(key, []).append(ref)
        indexed.append(
            IndexedRule(
                ref=ref,
                ast=canonical,
                keys=keys,
                signature=structural_signature(canonical),
                statement=_text(canonical.get("statement")),
                object_types=object_types_of(canonical),
                literal_set=literal_values(canonical),
                content_digest=hashlib.sha256(
                    canonical_json(canonical).encode("utf-8")
                ).hexdigest(),
                dropped_layers=dropped_layers,
            )
        )

    cap = int(collection_cap) if collection_cap is not None else collection_cap_for(max_pairs)
    pair_layers, overflow, splits, truncated, capped = _collect_pairs(
        buckets,
        keys_by_ref=keys_by_ref,
        max_bucket_rules=max(1, int(max_bucket_rules)),
        collection_cap=max(1, cap),
    )

    score_of = scorer or coarse_score
    scored: list[CandidatePair] = []
    coarse_calls = 0
    for (left, right), layers in pair_layers.items():
        score = float(score_of(asts[left], asts[right]))
        coarse_calls += 1
        shared = tuple(
            sorted(
                key
                for key in set(keys_by_ref[left]) & set(keys_by_ref[right])
                if key.split("|", 1)[0] in layers
            )
        )
        ordered_layers = tuple(
            sorted(layers, key=lambda layer: (LAYER_PRIORITY.get(layer, 99), layer))
        )
        scored.append(
            CandidatePair(
                left=left,
                right=right,
                layers=ordered_layers,
                shared_keys=shared,
                coarse_score=score,
            )
        )

    scored.sort(
        key=lambda pair: (
            pair.layer_priority,
            -pair.coarse_score,
            pair.left,
            pair.right,
        )
    )
    budget = max(0, int(max_pairs))
    if budget and len(scored) > budget:
        scored = scored[:budget]
        if "pair_budget" not in truncated:
            truncated.append("pair_budget")

    return SemanticIndex(
        rules=tuple(indexed),
        pairs=tuple(scored),
        truncated_layers=tuple(truncated),
        bucket_overflow=tuple(overflow),
        bucket_split=tuple(splits),
        rules_unindexed=tuple(unindexed),
        coarse_calls=coarse_calls,
        max_bucket_rules=max(1, int(max_bucket_rules)),
        pairs_generated=len(pair_layers),
        collection_capped=bool(capped),
    )


def plan_pages(
    pairs: Sequence[CandidatePair],
    pairs_per_call: int,
    *,
    max_chars: int | None = None,
    render: Callable[[CandidatePair], str] | None = None,
) -> tuple[tuple[CandidatePair, ...], ...]:
    """稳定分页：同一对只出现在一页（``key`` 去重），页内保序 ⇒ 分页不完漏。

    ``max_chars`` + ``render`` 同时给出时，页还要满足**渲染预算**：绝不允许"页面里
    有 6 对、提示词只装得下 2 对"——那会让剩下 4 对变成"模型没答"（= incomplete）。
    单对渲染本身就超预算时仍单独成页（**宁可超预算也不丢对**）。
    """

    size = max(1, int(pairs_per_call or 1))
    ordered = sorted(
        pairs,
        key=lambda pair: (pair.layer_priority, -pair.coarse_score, pair.pair_id),
    )
    seen: set[str] = set()
    unique: list[CandidatePair] = []
    for pair in ordered:
        if pair.pair_id in seen:
            continue
        seen.add(pair.pair_id)
        unique.append(pair)

    if render is None or not max_chars:
        return tuple(
            tuple(unique[index : index + size]) for index in range(0, len(unique), size)
        )

    budget = max(1, int(max_chars))
    pages: list[tuple[CandidatePair, ...]] = []
    current: list[CandidatePair] = []
    used = 0
    for pair in unique:
        cost = len(str(render(pair) or ""))
        if current and (len(current) >= size or used + cost > budget):
            pages.append(tuple(current))
            current = []
            used = 0
        current.append(pair)
        used += cost
    if current:
        pages.append(tuple(current))
    return tuple(pages)


__all__ = [
    "LAYERS",
    "LAYER_PRIORITY",
    "MAX_KEYS_PER_RULE",
    "MAX_BUCKET_RULES",
    "DEFAULT_MAX_CANDIDATE_PAIRS",
    "DEFAULT_MAX_COLLECTED_PAIRS",
    "HARD_MAX_COLLECTED_PAIRS",
    "RESERVED_LAYER_SLOTS",
    "BucketSplit",
    "collection_cap_for",
    "keys_by_layer",
    "raw_keys",
    "select_keys",
    "DEFAULT_PAIRS_PER_CALL",
    "EMPTY_SET_SENTINEL",
    "SECONDARY_LAYERS",
    "BucketOverflow",
    "CandidatePair",
    "IndexedRule",
    "SemanticIndex",
    "build_index",
    "clause_signature",
    "coarse_score",
    "conditions_compatible",
    "index_keys",
    "literal_set_signature",
    "literal_text",
    "literal_values",
    "normalized_text_set",
    "object_types_of",
    "operator_key",
    "plan_pages",
    "side_field",
    "side_fingerprints",
    "side_object_type",
    "structural_signature_of",
    "threshold_of",
]
