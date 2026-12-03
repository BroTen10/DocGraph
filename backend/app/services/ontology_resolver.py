# -*- coding: utf-8 -*-
"""Task E2.6 / C2：本体自动解析、负知识与 provisional 状态（**唯一别名写入器所在模块**）。

目标：新文档类型 / 检查意图 / 字段**不再一律逐条 pending_review**。

状态机（四路径）::

    observed → matched_existing        （唯一高置信 + 无冲突 ⇒ 自动沉淀别名）
    observed → provisional_active → active   （观测数 + 独立来源数达标后晋升；**不阻塞编译**）
    observed → escalated_collision → merged | new | rejected_tombstone
    observed → rejected_tombstone      （负知识：不建不升级，只 tombstone_hits+1）

三条硬约束（计划 §1.3 / §2-Q8）：

1. **人工不可直接维护全局别名表**：别名只有一个写入器 :func:`apply_alias_mutation`，
   它必须过写路径闸门 :func:`audit_alias_mutation`（来源可归属 + 新增条目必须被授权；
   **删除/收紧一律放行**）。人只提供 Resolution，由服务生成数据变更。
2. **解析器内不出现业务字面量 / 别名表**：五维召回的语料全部是入参（``ObservedRef`` /
   ``RecallTarget`` / ``Tombstone``），归一化只有一个入口 :func:`fold_name`。
**发布门与"不阻塞编译"的关系（E6.3 复审裁决，行为变更已登记）**：``provisional_active``
    **不阻塞编译**（阶段照跑、候选照记），但 E6.3 起发布门除状态外**还要求该 ref 的注册目标
    存在且 ``active``**（见 :func:`ontology_publish_blockers_for_run` 的 ①b）。方向是刻意的：
    人工裁决必须**真的解锁**（D2），但"解锁到一个引擎用不了的目标"比阻塞更糟——那会让规则
    带着一个不可用概念发布出去。代价：field ref 的归属文档类型缺失/停用时，``provisional_active``
    **由放行变为阻塞**（旧行为放行），已在 E6.3 完成记录里登记该行为变更与风险。

3. **零歧义 ⇒ 零 LLM 调用**：LLM 只裁决歧义带（``floor ≤ top1 < auto`` 或边际不足），
   四值闭集 ``{match_existing, new_provisional, reject_tombstone, undecided}``；
   LLM 失败 / 漏答一律 blocking，**绝不冒充 matched_existing 或 novel**；只 upsert 不 delete。

五维召回与置信度（Q3 / Q4，全部常量 + ``ONTOLOGY_FORMULA_VERSION``）：

- 维度权重 ``name 0.34 / neighborhood 0.24 / context 0.18 / description 0.14 / pedigree 0.10``；
- **缺维权重归一**（不是补 0），维数 < 3 ⇒ ``basis="partial"`` 且硬上限 0.80；
- 显式别名命中或 fold 相等 ⇒ 短路到 1.0（``basis="alias"``）；
- 弱来源（OCR / 分类）一律 ≤ 0.60（低于默认自动匹配阈值）；
- 同族负知识（fold 相似度 ≥ 0.80）⇒ ``score × 0.60`` + 禁止自动匹配（**不硬过滤**）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import unicodedata
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict

from ..models.ontology_candidate import (
    ONTOLOGY_CANDIDATE_KINDS,
    ONTOLOGY_CANDIDATE_STATUSES,
    ONTOLOGY_SOURCE_KINDS,
)
from .rule_compiler_stages import (
    DEFAULT_ONTOLOGY_AUTO_MATCH_THRESHOLD,
    DEFAULT_ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS,
    DEFAULT_ONTOLOGY_RECALL_FLOOR,
    DEFAULT_ONTOLOGY_RECALL_TOP_K,
    ONTOLOGY_AUTO_MATCH_THRESHOLD_KNOB,
    ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS_KNOB,
    ONTOLOGY_RECALL_FLOOR_KNOB,
    ONTOLOGY_RECALL_TOP_K_KNOB,
    ONTOLOGY_STAGE,
    digest_payload,
    ontology_auto_match_threshold_from,
    ontology_promote_after_from,
    ontology_recall_floor_from,
    ontology_recall_top_k_from,
)

logger = logging.getLogger(__name__)

#: 公式版本（进候选行 ``confidence_version`` 与审计；算法一变就升版）。
ONTOLOGY_FORMULA_VERSION: Final[str] = "e26.v1"

#: 五维权重（常量；缺失维度**权重重归一**，绝不补 0.5/1.0）。
ONTOLOGY_WEIGHTS: Mapping[str, float] = {
    "name": 0.34,
    "neighborhood": 0.24,
    "context": 0.18,
    "description": 0.14,
    "pedigree": 0.10,
}

#: 维度名（顺序固定，便于快照与测试）。
ONTOLOGY_DIMENSIONS: tuple[str, ...] = tuple(ONTOLOGY_WEIGHTS)

#: 依据：别名短路 / 五维齐备 / 缺维 partial。
ONTOLOGY_BASES: tuple[str, ...] = ("alias", "full", "partial")

#: ``basis="partial"``（维数 < :data:`MIN_FULL_DIMENSIONS`）的硬上限。
PARTIAL_BASIS_CAP: Final[float] = 0.80

#: 齐备依据所需的最小维数。
MIN_FULL_DIMENSIONS: Final[int] = 3

#: 弱来源（OCR / 分类）与置信度硬上限（低于默认自动匹配阈值）。
WEAK_SOURCE_KINDS: tuple[str, ...] = ("ocr_extraction", "doc_classification")
WEAK_SOURCE_CAP: Final[float] = 0.60

#: 负知识三档（Q3b）。
TOMBSTONE_FAMILY_SIMILARITY: Final[float] = 0.80
TOMBSTONE_FAMILY_FACTOR: Final[float] = 0.60
TOMBSTONE_REOBSERVED_HITS: Final[int] = 3

#: 自动匹配的边际要求（top1 与 top2 的最小差距）。
AUTO_MATCH_MIN_GAP: Final[float] = 0.08

#: provisional → active 需要的**独立来源数**（与观测数并列，R7）。
DISTINCT_SOURCES_REQUIRED: Final[int] = 2

#: 单次解析的 ref 上限（超出 ⇒ ``payload.incomplete`` + run 级 blocking）。
MAX_ONTOLOGY_REFS: Final[int] = 1000

#: 载荷里逐 ref 明细上限（超出显式标注 ``truncated``）。
MAX_REFS_IN_PAYLOAD: Final[int] = 20

#: LLM 裁决四值闭集。
ONTOLOGY_VERDICTS: tuple[str, ...] = (
    "match_existing",
    "new_provisional",
    "reject_tombstone",
    "undecided",
)

#: 注册行里"不可作为自动匹配目标"的状态。
NON_TARGET_STATUSES: tuple[str, ...] = ("pending_review", "rejected")

#: Finding 原因码 → (type, severity, blocking)（表见计划 §4；全部落在 15 值词表）。
ONTOLOGY_FINDING_MAP: Mapping[str, tuple[str, str, bool]] = {
    "ontology_ambiguous_match": ("ontology_collision", "error", True),
    "ontology_alias_conflict": ("ontology_collision", "error", True),
    "ontology_llm_failed": ("uncertainty", "error", True),
    "ontology_json_invalid": ("uncertainty", "error", True),
    "ontology_tombstone_reobserved": ("uncertainty", "info", False),
    "ontology_ref_unnamed": ("missing_value", "warning", False),
    "ontology_alias_revoked": ("ontology_collision", "warning", False),
    "ontology_scan_truncated": ("uncertainty", "error", True),
}

#: 全部本体原因码（只读取键；未登记码一律走全兜底，绝不 KeyError）。
ONTOLOGY_FINDING_TYPES: tuple[str, ...] = tuple(ONTOLOGY_FINDING_MAP)
ONTOLOGY_FINDING_DEFAULT: Final[tuple[str, str, bool]] = ("uncertainty", "error", True)

#: 原因码形态（与 ``models.rule_lifecycle.REASON_CODE_PATTERN_TEXT`` 同口径）。
FINDING_REASON_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,47}$")

#: 发布门阻塞码（Q5：函数给 E2.7 接线）。
PUBLISH_BLOCKER_REF_UNRESOLVED: Final[str] = "ontology_ref_unresolved"
PUBLISH_BLOCKER_PROVISIONAL_DETERMINISTIC: Final[str] = "ontology_ref_provisional_deterministic"
PUBLISH_BLOCKER_ESCALATED: Final[str] = "ontology_ref_escalated"

#: 解析通过（可发布）的候选状态。
RESOLVED_STATUSES: tuple[str, ...] = ("matched_existing", "provisional_active", "active", "merged", "new")

#: 写路径闸门的**合法来源**（Q8；词表外一律 ``alias_origin_unknown``）。
ONTOLOGY_ORIGINS: tuple[str, ...] = (
    "resolver_auto",
    "binding_promotion",
    "resolution",
    "legacy_seed",
)

#: 候选状态里"provisional 事实"（读取侧零分叉：注册行在 live 档建为 active）。
PROVISIONAL_STATUSES: tuple[str, ...] = ("observed", "provisional_active")

#: E8.2 I1：legacy 别名种子回填的来源标记（``ONTOLOGY_ORIGINS`` 成员；不需要 resolution_id）。
LEGACY_ALIAS_ORIGIN: Final[str] = "legacy_seed"

#: E8.2 I1：别名写入的审计动作（审计读侧据此把"来源"贴回每一条真实写入）。
AUDIT_ACTION_ALIAS_MUTATION: Final[str] = "alias.mutation"

#: E8.2 I1：种子数据文件（``constants.py`` 两张遗留别名表的**逐字冻结副本**，纯数据）。
#: 回填与对账只读它 ⇒ 不依赖 constants，E8.4 删常量后回填/对账照常可用。
LEGACY_ALIAS_SEED_PATH: Final[Path] = (
    Path(__file__).resolve().parents[1] / "data" / "legacy_alias_seed.json"
)

#: 种子文件 schema 版本（结构一改就升版：绝不把结构不符的文件静默读成空）。
LEGACY_ALIAS_SEED_SCHEMA: Final[str] = "e8.2.v1"

#: 注册表 / 遗留常量表都查不到该别名时的来源标记（审计读侧如实显示"查不到"，不猜）。
ALIAS_SOURCE_UNKNOWN: Final[str] = "unknown"

#: ``target_ref`` 长度上限（``rule_findings.target_ref`` 列宽）。
MAX_TARGET_REF_CHARS: Final[int] = 255

#: ``fold_name`` 折叠掉的标点/空白（NFKC 之后逐字符丢弃；CJK 不做分词）。
_FOLD_STRIP: Final[str] = " \t\r\n\u3000_-—–·.,:;!?/\\|()[]{}<>\"'`~@#$%^&*+=“”‘’《》【】（）"

#: 两张遗留别名表的规模基线（S3 冻结；数值来自 constants.py 的**只读**遗留表）。
FROZEN_ALIAS_SCALE: Mapping[str, tuple[int, int]] = {
    "DOC_TYPE_ALIASES": (2, 5),
    "FIELD_ALIASES": (3, 14),
}

#: 两张遗留别名表的**内容摘要**基线（``sha256(DOC_TYPE_ALIASES) + "-" + sha256(FIELD_ALIASES)``，
#: 规范化 JSON 口径）。规模相同但换取值 / 改指到别的规范名同样违规——"只冻结规模"
#: 抓不到同规模换值，这是审查指出的 S3 弱点。
FROZEN_ALIAS_DIGEST: Final[str] = (
    "dd02fbbe1017f672e9f34c4812a3a8813ae362f6d543a250caa1c59ecea585c0"
    "-56fc3e8efae24f625fda9bf833069316b573645f52d2499470c3f341e72827a6"
)

#: S1 允许出现 ``aliases`` / ``field_aliases`` 赋值的**唯一**文件。
#: E8.2 I1 起收紧到唯一写入器本身：``database.py``（``_migrate_canonical_types``）与
#: ``settings_service.py``（``seed_tenant_defaults``）的**直写已改走闸门**，不再需要豁免
#: ——豁免面越窄，"注册表别名列只有唯一写入器"这句才越接近机械事实。
ALIAS_ASSIGNMENT_ALLOWED_FILES: frozenset[str] = frozenset({"ontology_resolver.py"})

#: S2 扫描的 router 模块（Create/Update 入参契约）。
ROUTER_DIR: Final[str] = "routers"
SCHEMA_DIR: Final[str] = "schemas"
#: 入参契约必须**不含**的别名字段（``*Out`` 保留只读展示）。
FORBIDDEN_INPUT_FIELDS: frozenset[str] = frozenset({"aliases", "field_aliases"})
INPUT_SCHEMA_SUFFIXES: tuple[str, ...] = ("Create", "Update", "Patch", "Request", "In")


# ============================================================================
# C2-① 纯函数：归一化与相似度
# ============================================================================


def fold_name(value: Any) -> str:
    """**唯一归一源**：NFKC + 去空白/标点 + casefold（CJK 不分词）。

    ``fold`` 相等 = 同一叫法（大小写、全半角、连字符、空白差异都不算新概念）。
    """

    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value))
    return "".join(ch for ch in text if ch not in _FOLD_STRIP).casefold()


def _bigrams(text: str) -> list[str]:
    if len(text) < 2:
        return [text] if text else []
    return [text[index : index + 2] for index in range(len(text) - 1)]


def edit_similarity(left: Any, right: Any) -> float:
    """归一化编辑距离相似度（1 - 距离 / 较长长度）。"""

    a, b = fold_name(left), fold_name(right)
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    previous = list(range(len(b) + 1))
    for i, ch_a in enumerate(a, start=1):
        current = [i]
        for j, ch_b in enumerate(b, start=1):
            current.append(
                min(
                    previous[j] + 1,
                    current[j - 1] + 1,
                    previous[j - 1] + (0 if ch_a == ch_b else 1),
                )
            )
        previous = current
    return max(0.0, 1.0 - previous[-1] / max(len(a), len(b)))


def dice_coefficient(left: Any, right: Any) -> float:
    """二元组 Dice 系数（对 CJK 与英文同样有效）。"""

    a, b = _bigrams(fold_name(left)), _bigrams(fold_name(right))
    if not a or not b:
        return 1.0 if fold_name(left) == fold_name(right) else 0.0
    from collections import Counter

    shared = sum((Counter(a) & Counter(b)).values())
    return max(0.0, min(1.0, 2 * shared / (len(a) + len(b))))


def name_score(observed: Any, canonical: Any) -> float:
    """名称维度：编辑距离与 Dice 的平均（fold 相等 ⇒ 1.0）。"""

    if fold_name(observed) == fold_name(canonical) and fold_name(observed):
        return 1.0
    return round(
        0.5 * edit_similarity(observed, canonical) + 0.5 * dice_coefficient(observed, canonical),
        6,
    )


def _set_dice(left: Iterable[Any], right: Iterable[Any]) -> float:
    a = {fold_name(item) for item in left if fold_name(item)}
    b = {fold_name(item) for item in right if fold_name(item)}
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def neighborhood_score(observed: Iterable[Any], canonical: Iterable[Any]) -> float:
    """字段邻域维度：两侧字段集合的 Jaccard。"""

    return _set_dice(observed, canonical)


def context_score(observed: Iterable[Any], canonical: Iterable[Any]) -> float:
    """来源上下文维度：来源标识集合的 Jaccard。"""

    return _set_dice(observed, canonical)


def description_score(observed: Any, canonical: Any) -> float:
    """描述维度：二元组 Dice（描述为空 ⇒ 该维缺失，由调用方丢弃）。"""

    if not str(observed or "").strip() or not str(canonical or "").strip():
        return 0.0
    return dice_coefficient(observed, canonical)


def pedigree_score(observed: Iterable[Any], canonical: Iterable[Any]) -> float:
    """来源谱系维度：来源类别集合的 Jaccard（``legacy_seed`` / 规则 / 人工…）。"""

    return _set_dice(observed, canonical)


# ============================================================================
# C2-② 纯函数：五维召回
# ============================================================================


@dataclass(frozen=True)
class ObservedRef:
    """一次"观察到的叫法"（语料全部来自入参，解析器内零业务字面量）。"""

    kind: str
    observed_name: str
    owner_name: str = ""
    description: str = ""
    context: tuple[str, ...] = ()
    neighborhood: tuple[str, ...] = ()
    pedigree: tuple[str, ...] = ()
    source_kind: str = "rule_import"
    source_ref: str | None = None
    #: 该 ref 是否被确定性执行路径使用（发布门"高风险执行"判据，Q5）。
    deterministic: bool = True
    #: 同一批里的稳定编号（LLM 裁决按它对齐；缺省由编排层给出）。
    ref_id: str = ""

    @property
    def owner_key(self) -> str:
        return str(self.owner_name or "") if self.kind == "field" else ""

    @property
    def normalized(self) -> str:
        return fold_name(self.observed_name)


@dataclass(frozen=True)
class RecallTarget:
    """一个"已确认的注册概念"（别名表由注册行提供，解析器不自建词表）。"""

    kind: str
    canonical: str
    registry_id: Any = None
    owner_name: str = ""
    description: str = ""
    context: tuple[str, ...] = ()
    neighborhood: tuple[str, ...] = ()
    pedigree: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    active: bool = True
    conflict: bool = False


@dataclass(frozen=True)
class Tombstone:
    """负知识（被拒绝的概念）：三档过滤的输入。"""

    kind: str
    observed_name: str
    owner_name: str = ""
    canonical: str = ""
    hits: int = 0
    source_kind: str = "human_request"
    candidate_id: Any = None

    @property
    def normalized(self) -> str:
        return fold_name(self.observed_name)


@dataclass(frozen=True)
class RecallHit:
    """一条召回命中（分量与依据可审计）。"""

    canonical: str
    registry_id: Any
    score: float
    basis: str
    components: tuple[tuple[str, float], ...]
    aliases: tuple[str, ...] = ()
    active: bool = True
    conflict: bool = False
    alias_hit: bool = False
    exact: bool = False
    family_blocked: bool = False
    weak_source: bool = False
    owner_name: str = ""

    @property
    def dimensions(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.components)

    def to_payload(self) -> dict[str, Any]:
        return {
            "canonical": self.canonical,
            "score": round(float(self.score), 6),
            "basis": self.basis,
            "components": {name: round(float(value), 6) for name, value in self.components},
            "alias_hit": self.alias_hit,
            "active": self.active,
            "conflict": self.conflict,
            "family_blocked": self.family_blocked,
            "weak_source": self.weak_source,
        }


@dataclass(frozen=True)
class RecallOutcome:
    """一次召回的全部结论（hits 保序：``(-score, canonical)``）。"""

    hits: tuple[RecallHit, ...] = ()
    filtered: tuple[tuple[str, str], ...] = ()
    floor: float = DEFAULT_ONTOLOGY_RECALL_FLOOR
    top_k: int = DEFAULT_ONTOLOGY_RECALL_TOP_K

    @property
    def best(self) -> RecallHit | None:
        return self.hits[0] if self.hits else None

    @property
    def second(self) -> RecallHit | None:
        return self.hits[1] if len(self.hits) > 1 else None

    @property
    def gap(self) -> float | None:
        if self.best is None or self.second is None:
            return None
        return round(float(self.best.score) - float(self.second.score), 6)

    @property
    def band(self) -> str:
        """``tombstoned`` / ``auto`` / ``ambiguous`` / ``below``。"""

        if any(reason == "tombstone_exact" for _, reason in self.filtered):
            return "tombstoned"
        best = self.best
        if best is None or best.score < self.floor:
            return "below"
        return "ambiguous"

    def to_payload(self) -> list[dict[str, Any]]:
        return [hit.to_payload() for hit in self.hits]


def _observed_components(observed: ObservedRef) -> dict[str, Any]:
    return {
        "name": observed.observed_name,
        "neighborhood": tuple(observed.neighborhood or ()),
        "context": tuple(observed.context or ()),
        "description": observed.description or "",
        "pedigree": tuple(observed.pedigree or ()),
    }


def _target_components(target: RecallTarget) -> dict[str, Any]:
    return {
        "name": target.canonical,
        "neighborhood": tuple(target.neighborhood or ()),
        "context": tuple(target.context or ()),
        "description": target.description or "",
        "pedigree": tuple(target.pedigree or ()),
    }


def _dimension_present(dimension: str, value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (tuple, list, set, frozenset)):
        return bool(value)
    return value is not None


def recall_ontology(
    observed: ObservedRef,
    targets: Sequence[RecallTarget],
    tombstones: Sequence[Tombstone] = (),
    *,
    floor: float | None = None,
    top_k: int | None = None,
) -> RecallOutcome:
    """五维召回 + 负知识三档过滤（**纯函数**：零 DB、零 LLM、零时钟）。

    档位：
    1. **精确 tombstone ⇒ 硬过滤**（该 ref 不建不升级，调用方只做 ``tombstone_hits+1``）；
    2. **目标概念被 tombstone ⇒ 从候选剔除**；
    3. **同族（fold 相似度 ≥ 0.80）⇒ 得分 ×0.60 + 禁止自动匹配**（不硬过滤）。
    """

    resolved_floor = float(DEFAULT_ONTOLOGY_RECALL_FLOOR if floor is None else floor)
    resolved_top_k = int(DEFAULT_ONTOLOGY_RECALL_TOP_K if top_k is None else top_k)
    filtered: list[tuple[str, str]] = []
    normalized = observed.normalized
    if not normalized:
        return RecallOutcome(filtered=(("", "unnamed"),), floor=resolved_floor, top_k=resolved_top_k)

    relevant = [
        item
        for item in tombstones
        if item.kind == observed.kind
        and (observed.kind != "field" or str(item.owner_name or "") == observed.owner_key)
    ]
    for item in relevant:
        if item.normalized and item.normalized == normalized:
            filtered.append((item.observed_name, "tombstone_exact"))
            return RecallOutcome(
                filtered=tuple(filtered), floor=resolved_floor, top_k=resolved_top_k
            )
    tombstoned_targets = {fold_name(item.canonical) for item in relevant if item.canonical}
    family_names = [item.observed_name for item in relevant if item.observed_name]

    hits: list[RecallHit] = []
    weak_source = observed.source_kind in WEAK_SOURCE_KINDS
    for item in targets:
        if item.kind != observed.kind:
            continue
        if observed.kind == "field" and str(item.owner_name or "") != observed.owner_key:
            continue
        if fold_name(item.canonical) in tombstoned_targets:
            filtered.append((item.canonical, "tombstone_target"))
            continue
        target_values = _target_components(item)
        observed_values = _observed_components(observed)
        components: list[tuple[str, float]] = []
        alias_hit = any(fold_name(alias) == normalized for alias in (item.aliases or ()))
        exact = fold_name(item.canonical) == normalized
        if exact or alias_hit:
            components = [("name", 1.0)]
            score = 1.0
            basis = "alias"
        else:
            for dimension in ONTOLOGY_DIMENSIONS:
                left = observed_values[dimension]
                right = target_values[dimension]
                if not _dimension_present(dimension, left) or not _dimension_present(
                    dimension, right
                ):
                    continue
                if dimension == "name":
                    value = name_score(left, right)
                elif dimension == "neighborhood":
                    value = neighborhood_score(left, right)
                elif dimension == "context":
                    value = context_score(left, right)
                elif dimension == "description":
                    value = description_score(left, right)
                else:
                    value = pedigree_score(left, right)
                components.append((dimension, round(float(value), 6)))
            weight_sum = sum(ONTOLOGY_WEIGHTS[name] for name, _ in components)
            if weight_sum <= 0:
                continue
            score = sum(
                ONTOLOGY_WEIGHTS[name] * value for name, value in components
            ) / weight_sum
            basis = "full" if len(components) >= MIN_FULL_DIMENSIONS else "partial"
            if basis == "partial":
                score = min(score, PARTIAL_BASIS_CAP)
        if weak_source:
            score = min(score, WEAK_SOURCE_CAP)
        family_blocked = any(
            name_score(observed.observed_name, family) >= TOMBSTONE_FAMILY_SIMILARITY
            for family in family_names
        ) or any(
            name_score(item.canonical, family) >= TOMBSTONE_FAMILY_SIMILARITY
            for family in family_names
        )
        if family_blocked:
            score = score * TOMBSTONE_FAMILY_FACTOR
        hits.append(
            RecallHit(
                canonical=item.canonical,
                registry_id=item.registry_id,
                score=round(float(score), 6),
                basis=basis,
                components=tuple(components),
                aliases=tuple(item.aliases or ()),
                active=bool(item.active),
                conflict=bool(item.conflict),
                alias_hit=alias_hit,
                exact=exact,
                family_blocked=family_blocked,
                weak_source=weak_source,
                owner_name=str(item.owner_name or ""),
            )
        )

    hits.sort(key=lambda hit: (-hit.score, hit.canonical))
    kept: list[RecallHit] = []
    for index, hit in enumerate(hits):
        if hit.score < resolved_floor and not hit.family_blocked:
            # 同族负知识的命中**不因低于下限被丢弃**：这正是"需要裁决"的信号，
            # 静默丢掉会让"同族 ⇒ 禁自动匹配 + 出 Finding"落空（Q3b 第三档）。
            filtered.append((hit.canonical, "below_floor"))
            continue
        if len(kept) >= resolved_top_k:
            filtered.append((hit.canonical, "top_k"))
            continue
        kept.append(hit)
    return RecallOutcome(
        hits=tuple(kept), filtered=tuple(filtered), floor=resolved_floor, top_k=resolved_top_k
    )


# ============================================================================
# C2-③ 纯函数：Finding 映射与 ref 键
# ============================================================================


def target_ref_for(kind: str, observed_name: Any, owner_name: Any = "") -> str:
    """Finding ``target_ref``：``doc_type.<fold>`` / ``intent.<fold>`` / ``field.<owner>.<name>``。

    超长（> 255，``rule_findings.target_ref`` 列宽）候选一律折叠为 ``f"{kind}.{sha256[:24]}"``。
    """

    prefix = {"doc_type": "doc_type", "check_intent": "intent", "field": "field"}.get(
        str(kind or "doc_type"), str(kind or "doc_type")
    )
    folded = fold_name(observed_name)
    if str(kind) == "field" and fold_name(owner_name):
        ref = f"{prefix}.{fold_name(owner_name)}.{folded}"
    else:
        ref = f"{prefix}.{folded}"
    if len(ref) > MAX_TARGET_REF_CHARS:
        digest = hashlib.sha256(fold_name(observed_name).encode("utf-8")).hexdigest()[:24]
        return f"{prefix}.{digest}"
    return ref


def discriminator_for(kind: str, observed_name: Any, owner_name: Any = "") -> str | None:
    """Finding ``discriminator``（同一 run 内逐 ref 区分；空名返回 ``None``）。"""

    folded = fold_name(observed_name)
    if not folded:
        return None
    if str(kind) == "field" and fold_name(owner_name):
        return f"{fold_name(owner_name)}.{folded}"
    return folded


def cluster_key_for(reason_code: str, kind: str, owner_name: Any = "") -> str:
    """同簇决策键：``sha256(f"{reason_code}|{kind}|{owner}")[:64]``（E6.2 一次决策整簇）。"""

    payload = f"{reason_code}|{kind}|{owner_name or ''}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:64]


def finding_for_reason(
    reason_code: str,
    *,
    kind: str,
    observed_name: Any,
    owner_name: Any = "",
    canonical: str | None = None,
    confidence: float | None = None,
    confidence_gap: float | None = None,
    candidates: Sequence[Mapping[str, Any]] = (),
    options: Sequence[Mapping[str, Any]] = (),
    detail: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """原因码 → Finding 草稿（**只 upsert 不 delete**；未登记码走全兜底）。

    返回的键与 :class:`~app.services.rule_compiler_stages.FindingDraft` 字段**逐字对应**，
    编排层可直接 ``FindingDraft(**payload)``。
    """

    finding_type, severity, blocking = ONTOLOGY_FINDING_MAP.get(
        reason_code, ONTOLOGY_FINDING_DEFAULT
    )
    impact: dict[str, Any] = {
        "ontology_kind": str(kind),
        "owner": str(owner_name or ""),
        "observed": str(observed_name or ""),
        "normalized": fold_name(observed_name),
        "canonical": canonical,
        "confidence": None if confidence is None else round(float(confidence), 6),
        "confidence_gap": None if confidence_gap is None else round(float(confidence_gap), 6),
        "candidates": [dict(item) for item in candidates],
        "ontology_options": [dict(item) for item in options],
        "formula_version": ONTOLOGY_FORMULA_VERSION,
    }
    if detail:
        impact.update(dict(detail))
    proposals: tuple[Mapping[str, Any], ...] = ()
    if reason_code in ("ontology_ambiguous_match", "ontology_alias_conflict"):
        proposals = ({"kind": "reject"},)
    return {
        "finding_type": finding_type,
        "reason_code": reason_code,
        "severity": severity,
        "blocking": bool(blocking),
        "target_kind": "ontology",
        "target_ref": target_ref_for(kind, observed_name, owner_name),
        "discriminator": discriminator_for(kind, observed_name, owner_name),
        "evidence": (),
        "impact": impact,
        "proposals": proposals,
        "recommended_action": None,
        "confidence_gap": None if confidence_gap is None else round(float(confidence_gap), 6),
        "cluster_key": cluster_key_for(reason_code, kind, owner_name),
        "candidate_no": None,
        "stage": ONTOLOGY_STAGE,
    }


def truncation_finding(
    *, run_id: Any, refs_total: int, refs_kept: int
) -> dict[str, Any]:
    """**run 级阻塞** Finding：ref 数超上限 ⇒ ``ontology_scan_truncated``。

    漏检纪律（Q6）：超出上限的 ref **绝不静默丢弃**——只记 payload 不够，
    必须出一条 run 级 blocking，发布门据此拒绝发布。
    """

    ref = str(run_id) if run_id else "run.unscoped"
    return {
        "finding_type": ONTOLOGY_FINDING_MAP["ontology_scan_truncated"][0],
        "reason_code": "ontology_scan_truncated",
        "severity": ONTOLOGY_FINDING_MAP["ontology_scan_truncated"][1],
        "blocking": ONTOLOGY_FINDING_MAP["ontology_scan_truncated"][2],
        "target_kind": "run",
        "target_ref": ref[:MAX_TARGET_REF_CHARS],
        "discriminator": None,
        "evidence": (),
        "impact": {
            "refs_total": int(refs_total),
            "refs_kept": int(refs_kept),
            "max_refs": MAX_ONTOLOGY_REFS,
            "formula_version": ONTOLOGY_FORMULA_VERSION,
        },
        "proposals": (),
        "recommended_action": None,
        "confidence_gap": None,
        "cluster_key": cluster_key_for("ontology_scan_truncated", "run", ""),
        "candidate_no": None,
        "stage": ONTOLOGY_STAGE,
    }


def ontology_mode_for_tenant(
    db: Any, tenant_id: uuid.UUID, *, rule_set_id: uuid.UUID | None = None
) -> str:
    """租户的编译模式（``off`` / ``shadow`` / ``live``；**不新增 mode key**）。

    与编译器同一把开关（``rules.parser_v2_mode``）与同一套 fail-closed 解析：
    读不到 / 无会话 / 读失败一律 ``off``。
    """

    from . import settings_service
    from .rule_compiler_stages import resolve_compiler_mode

    try:
        flags = settings_service.get_pipeline_flags(db, tenant_id, rule_set_id=rule_set_id)
    except Exception:  # pragma: no cover - 读取失败一律 off（fail-closed）
        logger.warning("读取流水线开关失败，本体解析按 off 处理", exc_info=True)
        return "off"
    return resolve_compiler_mode(flags).mode


# ============================================================================
# C2-④ 纯函数：状态机
# ============================================================================


@dataclass(frozen=True)
class ResolutionDecision:
    """一条 ref 的解析结论（纯数据；落库由编排层负责）。"""

    action: str
    status: str
    canonical: str | None = None
    registry_id: Any = None
    confidence: float = 0.0
    confidence_gap: float | None = None
    basis: str = "partial"
    reason_code: str | None = None
    finding: Mapping[str, Any] | None = None
    authorized_alias: tuple[tuple[str, str], ...] = ()
    options: tuple[Mapping[str, Any], ...] = ()
    candidates: tuple[Mapping[str, Any], ...] = ()
    #: 精确 tombstone 硬过滤：**不建不升级**，调用方只做 ``tombstone_hits+1``。
    hard_filtered: bool = False

    @property
    def blocking(self) -> bool:
        return bool(self.finding and self.finding.get("blocking"))


def _options_from(outcome: RecallOutcome) -> tuple[Mapping[str, Any], ...]:
    options: list[Mapping[str, Any]] = []
    for hit in outcome.hits:
        options.append(
            {
                "kind": "merge_into",
                "canonical": hit.canonical,
                "score": round(float(hit.score), 6),
                "basis": hit.basis,
                "alias_hit": hit.alias_hit,
            }
        )
    options.append({"kind": "new"})
    options.append({"kind": "reject"})
    return tuple(options)


def decide_resolution(
    observed: ObservedRef,
    outcome: RecallOutcome,
    *,
    auto_threshold: float | None = None,
    floor: float | None = None,
    llm_verdict: str | None = None,
    llm_failed: bool = False,
    observation_count: int = 1,
    distinct_source_count: int = 1,
    promote_after: int | None = None,
    mapping_conflict: bool = False,
) -> ResolutionDecision:
    """状态机判据（**纯函数**；LLM 只裁决歧义带，四值闭集）。

    自动匹配必须**全部满足**：``top1 ≥ 阈值`` ∧ （``basis != partial`` ∨ ``alias_hit``）
    ∧ （无 top2 ∨ ``gap ≥ 0.08``）∧ 目标 active ∧ 无冲突 ∧ 非同族负知识命中。
    """

    resolved_auto = float(
        DEFAULT_ONTOLOGY_AUTO_MATCH_THRESHOLD if auto_threshold is None else auto_threshold
    )
    resolved_floor = float(
        outcome.floor if floor is None else floor
    )
    resolved_promote = int(
        DEFAULT_ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS if promote_after is None else promote_after
    )
    best = outcome.best
    options = _options_from(outcome)
    candidates_payload = outcome.to_payload()

    if outcome.band == "tombstoned":
        return ResolutionDecision(
            action="rejected_tombstone",
            status="rejected_tombstone",
            confidence=0.0,
            basis="partial",
            options=options,
            hard_filtered=True,
        )

    def _escalate(reason_code: str) -> ResolutionDecision:
        finding = finding_for_reason(
            reason_code,
            kind=observed.kind,
            observed_name=observed.observed_name,
            owner_name=observed.owner_key,
            canonical=best.canonical if best is not None else None,
            confidence=best.score if best is not None else 0.0,
            confidence_gap=outcome.gap,
            candidates=candidates_payload,
            options=options,
        )
        return ResolutionDecision(
            action="escalated_collision",
            status="escalated_collision",
            confidence=float(best.score) if best is not None else 0.0,
            confidence_gap=outcome.gap,
            basis=best.basis if best is not None else "partial",
            reason_code=reason_code,
            finding=finding,
            options=options,
            candidates=candidates_payload,
        )

    # 同族负知识：软降权但**不硬过滤**，禁止自动匹配（避免把合法新概念静默丢掉）
    if best is not None and best.family_blocked:
        return _escalate("ontology_ambiguous_match")

    if llm_verdict is not None:
        verdict = str(llm_verdict)
        if verdict not in ONTOLOGY_VERDICTS:
            return _escalate("ontology_json_invalid")
        if verdict == "reject_tombstone":
            return ResolutionDecision(
                action="rejected_tombstone",
                status="rejected_tombstone",
                canonical=best.canonical if best is not None else None,
                confidence=float(best.score) if best is not None else 0.0,
                confidence_gap=outcome.gap,
                basis=best.basis if best is not None else "partial",
                options=options,
            )
        if verdict == "undecided":
            return _escalate("ontology_ambiguous_match")
        if verdict == "new_provisional":
            return ResolutionDecision(
                action="provisional_active",
                status="provisional_active",
                confidence=float(best.score) if best is not None else 0.0,
                confidence_gap=outcome.gap,
                basis=best.basis if best is not None else "partial",
                options=options,
                candidates=candidates_payload,
            )
        # match_existing：仍必须过结构与安全判据（LLM 不能越过 active/冲突/负知识）
        if best is None or not best.active or best.conflict or mapping_conflict:
            return _escalate("ontology_alias_conflict")
        return ResolutionDecision(
            action="matched_existing",
            status="matched_existing",
            canonical=best.canonical,
            registry_id=best.registry_id,
            confidence=float(best.score),
            confidence_gap=outcome.gap,
            basis=best.basis,
            authorized_alias=((str(observed.observed_name), best.canonical),),
            options=options,
            candidates=candidates_payload,
        )

    if llm_failed:
        return _escalate("ontology_llm_failed")

    promoted = (
        int(observation_count) >= resolved_promote
        and int(distinct_source_count) >= DISTINCT_SOURCES_REQUIRED
    )

    if best is None:
        return ResolutionDecision(
            action="active" if promoted else "provisional_active",
            status="active" if promoted else "provisional_active",
            confidence=0.0,
            basis="partial",
            options=options,
        )

    if best.score < resolved_floor:
        return ResolutionDecision(
            action="active" if promoted else "provisional_active",
            status="active" if promoted else "provisional_active",
            confidence=float(best.score),
            confidence_gap=outcome.gap,
            basis=best.basis,
            options=options,
            candidates=candidates_payload,
        )

    # 覆盖冲突：该叫法已被别的 live 概念占用（或映射指向别的概念）
    if best.conflict or mapping_conflict:
        return _escalate("ontology_alias_conflict")

    # live 解析可能紧跟在导入解析之后执行：导入器会先把 LLM 提取的概念建成一条
    # ``pending_review`` 注册行，编译器再从原始条款独立提取同一 ref。精确同名且无冲突
    # 是两阶段数据结论，不是“命中一个不可用的别名目标”；继续送入歧义带会导致 1.0
    # 精确命中反而升级为 collision。这里收敛为 active，并保留候选证据与召回分量。
    exact_self_match = (
        best.score >= resolved_auto
        and fold_name(best.canonical) == fold_name(observed.observed_name)
        and best.basis != "partial"
        and not best.active
    )
    if exact_self_match:
        return ResolutionDecision(
            action="active",
            status="active",
            canonical=best.canonical,
            registry_id=best.registry_id,
            confidence=float(best.score),
            confidence_gap=outcome.gap,
            basis=best.basis,
            options=options,
            candidates=candidates_payload,
        )

    gap_ok = outcome.gap is None or outcome.gap >= AUTO_MATCH_MIN_GAP
    if (
        best.score >= resolved_auto
        and (best.basis != "partial" or best.alias_hit)
        and gap_ok
        and best.active
    ):
        return ResolutionDecision(
            action="matched_existing",
            status="matched_existing",
            canonical=best.canonical,
            registry_id=best.registry_id,
            confidence=float(best.score),
            confidence_gap=outcome.gap,
            basis=best.basis,
            authorized_alias=((str(observed.observed_name), best.canonical),),
            options=options,
            candidates=candidates_payload,
        )

    # 歧义带（floor ≤ top1 < 阈值，或边际不足）：交 LLM 裁决，**绝不自作主张**
    if best.score >= resolved_auto and not gap_ok:
        return ResolutionDecision(
            action="llm_required",
            status="escalated_collision",
            confidence=float(best.score),
            confidence_gap=outcome.gap,
            basis=best.basis,
            options=options,
            candidates=candidates_payload,
        )
    if best.score >= resolved_floor:
        return ResolutionDecision(
            action="llm_required",
            status="escalated_collision",
            confidence=float(best.score),
            confidence_gap=outcome.gap,
            basis=best.basis,
            options=options,
            candidates=candidates_payload,
        )

    # 歧义带之外、低于下限的弱命中：新概念（观测充分则直接晋升）
    return ResolutionDecision(
        action="active" if promoted else "provisional_active",
        status="active" if promoted else "provisional_active",
        confidence=float(best.score),
        confidence_gap=outcome.gap,
        basis=best.basis,
        options=options,
        candidates=candidates_payload,
    )


# ============================================================================
# C2-⑤ 写路径闸门（Q8）+ 唯一写入器
# ============================================================================


def _alias_map(value: Any) -> dict[str, str]:
    """注册行的别名载荷 → ``{alias: canonical}``（列表形态按元素自身为 canonical）。"""

    if isinstance(value, Mapping):
        return {
            str(key): str(item.get("field") if isinstance(item, Mapping) else item)
            for key, item in value.items()
            if str(key).strip()
        }
    if isinstance(value, (list, tuple, set)):
        return {str(item): str(item) for item in value if str(item).strip()}
    return {}


def alias_scale(mapping: Any) -> tuple[int, int]:
    """别名表规模 ``(外层键数, 条目数)``（S3 冻结基线的度量）。"""

    if not isinstance(mapping, Mapping):
        return (0, 0)
    entries = 0
    for value in mapping.values():
        if isinstance(value, Mapping):
            entries += len(value)
        elif isinstance(value, (list, tuple, set)):
            entries += len(value)
    return (len(mapping), entries)


def audit_alias_mutation(
    before: Any,
    after: Any,
    *,
    origin: str,
    resolution_id: Any,
    resolver_type: str | None,
    authorized: Any,
    kind: str = "",
) -> tuple[str, ...]:
    """写路径闸门：**唯一别名写入器**的执法点。

    - ``origin ∉ ONTOLOGY_ORIGINS`` ⇒ ``alias_origin_unknown``；
    - ``origin == "resolution"`` 且缺 ``resolution_id`` ⇒ ``alias_resolution_missing``；
    - **任何新增条目（别名键此前不存在）不在 ``authorized``** ⇒
      ``alias_unattributed:<kind>.<canonical>.<alias>``；
    - **删除 / 收紧 / 改指一律放行**（``authorized`` 只约束"新增知识"，
      改指由候选行的 ``_mapping_conflict`` 判据与 Resolution 收据兜住）。
    """

    violations: list[str] = []
    if origin not in ONTOLOGY_ORIGINS:
        violations.append("alias_origin_unknown")
    if origin == "resolution" and resolution_id is None:
        violations.append("alias_resolution_missing")
    allowed = _alias_map(authorized if not isinstance(authorized, Mapping) else dict(authorized))
    if not isinstance(authorized, Mapping):
        allowed = {
            str(alias): str(canonical)
            for alias, canonical in (authorized or ())
        }
    before_map, after_map = _alias_map(before), _alias_map(after)
    for alias, canonical in after_map.items():
        if alias in before_map:
            # 已存在的别名：改指 = 收紧/纠偏，一律放行（闸门只约束"新增知识"）
            continue
        if allowed.get(alias) == canonical:
            continue
        violations.append(f"alias_unattributed:{kind}.{canonical}.{alias}")
    return tuple(dict.fromkeys(violations))


def _lifecycle_validation_error(message: str, *, code: str, details: Mapping[str, Any]):
    from .rule_lifecycle_service import LifecycleValidationError

    return LifecycleValidationError(message, code=code, details=dict(details))


def _field_alias_payload(
    before_raw: Any,
    before_map: Mapping[str, str],
    after_map: Mapping[str, str],
    additions_raw: Any = None,
) -> dict[str, Any]:
    """``field_aliases`` 的**保值**回写载荷（D3 修复 + E8.2 I1 新增条目保值）。

    dict 形取值的条目（``{"field": "数量", "aggregate": "SUM"}``）里，``field`` 之外的键
    （``aggregate`` 等）是**读侧语义**：旧实现一律 ``dict(after_map)`` 回写 ⇒ 只要写**任一**
    字段别名，同表的 ``aggregate=SUM`` 全部静默丢失。这里逐条保留：

    - 该别名的语义没变（``before_map[alias] == after_map[alias]``）⇒ **原值原样保留**；
    - 语义变了（改指到别的规范字段）⇒ 保留其余键、只改 ``field``；
    - **新增条目**：取值形态取自 ``additions_raw``（原始载荷）⇒ 传 dict 形载荷时
      ``aggregate`` 等语义键**逐字保留**；传元组/字符串形态时与旧行为一致（写字符串）。
    """

    raw = dict(before_raw) if isinstance(before_raw, Mapping) else {}
    seeded = dict(additions_raw) if isinstance(additions_raw, Mapping) else {}
    payload: dict[str, Any] = {}
    for alias, canonical in after_map.items():
        original = raw.get(alias)
        if isinstance(original, Mapping):
            if before_map.get(alias) == canonical:
                payload[alias] = dict(original)
            else:
                payload[alias] = {**dict(original), "field": canonical}
            continue
        source = seeded.get(alias)
        if isinstance(source, Mapping):
            payload[alias] = {**dict(source), "field": canonical}
        else:
            payload[alias] = canonical
    return payload


def apply_alias_mutation(
    db: Any,
    *,
    row: Any,
    kind: str,
    origin: str,
    additions: Any = (),
    removals: Iterable[str] = (),
    resolution_id: Any = None,
    resolver_type: str | None = None,
    authorized: Any = (),
) -> dict[str, Any]:
    """**唯一别名写入器**：先过闸门，再写既有注册表 JSONB 列（不建新别名表）。

    - ``kind="field"`` 写 ``field_aliases``（``{doc_key: canonical_field}``）；
    - 其余写 ``aliases``（字符串列表）；
    - 违规抛 :class:`~app.services.rule_lifecycle_service.LifecycleValidationError`
      （``code="alias_write_denied"``）；**只写别名，绝不合并 / 删除概念**。
    """

    attribute = "field_aliases" if kind == "field" else "aliases"
    before_raw = getattr(row, attribute, None)
    before_map = _alias_map(before_raw)
    if kind != "field":
        # ``aliases`` 是列表形态：``_alias_map`` 只能给出"元素指向自身"，而注册行里每条别名
        # 的语义都是"指向本行规范名"。不修正的话，**已存在的别名每次都会被误判成"新增"**
        # ——幂等（第二次 ``added == {}``）与"一次真实新增 1 条审计"会同时破。
        canonical_name = str(getattr(row, "name", "") or "")
        before_map = {alias: canonical_name for alias in before_map}
    after_map = dict(before_map)
    for alias in removals or ():
        after_map.pop(str(alias), None)
    additions_raw = dict(additions) if isinstance(additions, Mapping) else dict(additions or ())
    normalized_additions = _alias_map(additions_raw)
    for alias, canonical in normalized_additions.items():
        if alias and canonical:
            after_map[alias] = canonical
    violations = audit_alias_mutation(
        before_map,
        after_map,
        origin=origin,
        resolution_id=resolution_id,
        resolver_type=resolver_type,
        authorized=authorized,
        kind=kind,
    )
    if violations:
        raise _lifecycle_validation_error(
            f"别名写入被拒（{origin}）：{'；'.join(violations)}",
            code="alias_write_denied",
            details={
                "origin": origin,
                "kind": kind,
                "violations": list(violations),
                "canonical": str(getattr(row, "name", "") or ""),
            },
        )
    if kind == "field":
        # D3：``aggregate`` 等 dict 形语义**保值回写**（不是 ``dict(after_map)``）
        row.field_aliases = _field_alias_payload(
            before_raw, before_map, after_map, additions_raw
        )
    else:
        row.aliases = list(after_map)
    try:
        db.flush()
    except Exception:  # pragma: no cover - flush 失败交给调用方事务处理
        raise
    added = {
        alias: canonical
        for alias, canonical in after_map.items()
        if before_map.get(alias) != canonical
    }
    return {
        "kind": kind,
        "attribute": attribute,
        "canonical": str(getattr(row, "name", "") or ""),
        "before": dict(before_map),
        "after": dict(after_map),
        "added": added,
        "removed": sorted(set(before_map) - set(after_map)),
        "origin": origin,
    }


# ============================================================================
# E8.2 I1：legacy 别名种子（数据）→ 注册表（唯一写入器 + 来源留痕 + 对账）
# ============================================================================


def legacy_alias_seed(path: Any = None) -> dict[str, Any]:
    """读入 legacy 别名种子：``{doc_type_aliases, field_aliases}``（纯数据，只读）。

    结构不符（非映射 / schema 版本不符 / 缺两表）一律**报错**，绝不静默读成空表
    ——"读成空"会让回填与对账同时变成空转。
    """

    target = Path(path) if path is not None else LEGACY_ALIAS_SEED_PATH
    with open(target, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, Mapping):
        raise ValueError(f"legacy 别名种子必须是 JSON 映射: {target}")
    if str(data.get("schema_version") or "") != LEGACY_ALIAS_SEED_SCHEMA:
        raise ValueError(
            f"legacy 别名种子 schema_version 应为 {LEGACY_ALIAS_SEED_SCHEMA!r}: {target}"
        )
    for key in ("doc_type_aliases", "field_aliases"):
        if not isinstance(data.get(key), Mapping):
            raise ValueError(f"legacy 别名种子缺 {key!r}: {target}")
    return dict(data)


def _seed_doc_type_additions(
    seed: Mapping[str, Any],
) -> dict[str, tuple[tuple[str, str], ...]]:
    """``{规范类型: ((别名, 规范类型), ...)}``（列表形态按"别名指向本类型"展开）。"""

    out: dict[str, tuple[tuple[str, str], ...]] = {}
    for canonical, aliases in dict(seed.get("doc_type_aliases") or {}).items():
        items = aliases if isinstance(aliases, (list, tuple, set)) else [aliases]
        out[str(canonical)] = tuple(
            (str(alias), str(canonical)) for alias in items if str(alias).strip()
        )
    return out


def _seed_field_additions(seed: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """``{规范类型: {字段别名: 规范字段 或 {"field":…, "aggregate":…}}}``（取值形态逐字保留）。"""

    return {
        str(canonical): dict(mapping or {})
        for canonical, mapping in dict(seed.get("field_aliases") or {}).items()
    }


def _legacy_seed_stamps(
    db: Any, *, tenant_id: Any, target_id: Any, kind: str
) -> set[str]:
    """**迁移账**：该注册行历史上被 legacy 种子写过的条目（读 ``alias.mutation`` 审计）。

    用来区分两种"当前不存在"：**从未迁移**（要补）与**迁移过但被 LLM/人删除**（绝不复活）。
    没有账本就分不清这两者，而后者是 LLM 维护通道的产物、必须被尊重。
    """

    from sqlalchemy import select

    from ..models import AuditLog

    if tenant_id is None or target_id is None:
        return set()
    stamped: set[str] = set()
    payloads = db.execute(
        select(AuditLog.metadata_json).where(
            AuditLog.tenant_id == tenant_id,
            AuditLog.action == AUDIT_ACTION_ALIAS_MUTATION,
            AuditLog.target_type == "document_types",
            AuditLog.target_id == target_id,
        )
    ).scalars()
    for metadata in payloads:
        if not isinstance(metadata, Mapping):
            continue
        if str(metadata.get("origin") or "") != LEGACY_ALIAS_ORIGIN:
            continue
        if str(metadata.get("kind") or "") != str(kind):
            continue
        added = metadata.get("added")
        if isinstance(added, Mapping):
            stamped.update(str(alias) for alias in added)
    return stamped


def apply_legacy_seed_aliases(
    db: Any,
    *,
    row: Any,
    kind: str,
    additions: Any,
    audit: bool = True,
) -> dict[str, Any]:
    """把一批 legacy 种子别名写进注册表：**只补"从未写过"的条目 + 唯一写入器 + 1 条来源审计**。

    口径（Lead 裁决 = 方案 ②，**种子是"一次性搬运"，不是每次启动的"重 assert"**）：

    - **已存在的指向一律保留**（含 ``resolution`` / ``binding_promotion`` 的改指）⇒ 绝不覆盖；
    - **迁移账里有、当前却不在**的条目（``undo_alias_mutation`` / 人工删除）⇒ **不复活**；
    - 只有"当前没有 **且** 迁移账里也没有"的条目才补 ⇒ **新种子条目仍能到达老租户**（迁移不卡死）。

    分歧**不静默**：保留之后由 :func:`registry_parity_report` 报红（``missing`` / ``mismatch``）；
    ``kept``（保留人的决定）与 ``revoked``（认出"被删过"）在返回值里逐条登记。
    """

    attribute = "field_aliases" if kind == "field" else "aliases"
    current = _alias_map(getattr(row, attribute, None))
    if kind != "field":
        # 列表形态：每条别名的语义都是"指向本行规范名"（见 ``apply_alias_mutation`` 的同一修正）。
        canonical_name = str(getattr(row, "name", "") or "")
        current = {alias: canonical_name for alias in current}
    raw_additions = dict(additions) if isinstance(additions, Mapping) else dict(additions or ())
    wanted = _alias_map(raw_additions)
    stamped = _legacy_seed_stamps(
        db,
        tenant_id=getattr(row, "tenant_id", None),
        target_id=getattr(row, "id", None),
        kind=kind,
    )
    kept = {alias: canonical for alias, canonical in wanted.items() if alias in current}
    revoked = sorted(
        alias for alias in wanted if alias not in current and alias in stamped
    )
    missing = {
        alias: canonical
        for alias, canonical in wanted.items()
        if alias not in current and alias not in stamped
    }
    base = {
        "kind": kind,
        "attribute": attribute,
        "canonical": str(getattr(row, "name", "") or ""),
        "origin": LEGACY_ALIAS_ORIGIN,
        "kept": kept,
        "revoked": revoked,
    }
    if not missing:
        return {
            **base,
            "before": dict(current),
            "after": dict(current),
            "added": {},
            "removed": [],
            "audited": False,
        }
    # 传**原始载荷**（不是归一后的 alias→canonical）：``_field_alias_payload`` 靠它逐字保留
    # ``{"field": …, "aggregate": "SUM"}`` 的语义键。
    missing_raw = {alias: raw_additions[alias] for alias in missing}
    result = apply_alias_mutation(
        db,
        row=row,
        kind=kind,
        origin=LEGACY_ALIAS_ORIGIN,
        additions=missing_raw,
        authorized=additions,
    )
    result["audited"] = False
    if audit and result["added"]:
        from . import audit_service

        audit_service.record(
            db,
            getattr(row, "tenant_id", None),
            None,
            AUDIT_ACTION_ALIAS_MUTATION,
            target_type="document_types",
            target_id=getattr(row, "id", None),
            metadata={
                "origin": LEGACY_ALIAS_ORIGIN,
                "kind": str(kind),
                "canonical": str(result.get("canonical") or ""),
                "added": dict(result["added"]),
            },
        )
        result["audited"] = True
    result["kept"] = kept
    result["revoked"] = revoked
    return result


def _backfill_tenant_ids(db: Any, tenant_id: uuid.UUID | None) -> list[uuid.UUID]:
    """待回填租户。**会话已绑定别的租户时直接报错**：静默返回空集等于把回填做成空转。"""

    from sqlalchemy import select

    from ..models import Tenant
    from ..tenant_scope import current_tenant_id

    bound = current_tenant_id(db)
    if tenant_id is not None:
        if bound is not None and bound != tenant_id:
            raise ValueError(
                "回填会话已绑定到别的租户：请先解绑或改用与该租户一致的会话（否则查询会被租户过滤成空集）"
            )
        return [tenant_id]
    if bound is not None:
        raise ValueError("全量回填不接受已绑定租户的会话：请解绑（bind_tenant(db, None)）后重试")
    return [row_id for row_id in db.execute(select(Tenant.id).order_by(Tenant.id)).scalars()]


def backfill_legacy_alias_registry(
    db: Any,
    *,
    tenant_id: uuid.UUID | None = None,
    seed: Mapping[str, Any] | None = None,
    audit: bool = True,
) -> dict[str, Any]:
    """**幂等回填**：把 legacy 别名种子写进注册表（只写既有 JSONB 列，零 DDL）。

    - 规范名在注册表里没有行 ⇒ 记进 ``skipped``（``no_registry_row``），**绝不新建概念行**
      （建行是租户初始化的职责，回填只搬别名知识）；
    - **不是每次启动的"重 assert"**：已存在的指向一律保留（``kept``），迁移账里有过、
      当前却不在的条目一律不复活（``revoked``）——LLM/人的删除与改指不会被常量表改回去；
    - 返回值 ``added`` 是本次**真实新增**：``{ "<tenant>|<kind>|<canonical>": {别名: 规范名} }``，
      **第二次运行 ``added == {}``**（幂等的机械判据）；
    - 每次真实新增恰好 1 条 ``audit_logs(action="alias.mutation")``（``audited`` 里逐条登记）。
    """

    from sqlalchemy import select

    from ..models import DocumentType

    data = legacy_alias_seed() if seed is None else dict(seed)
    doc_additions = _seed_doc_type_additions(data)
    field_additions = _seed_field_additions(data)
    tenant_ids = _backfill_tenant_ids(db, tenant_id)
    added: dict[str, dict[str, Any]] = {}
    kept: dict[str, dict[str, Any]] = {}
    revoked: dict[str, list[str]] = {}
    skipped: dict[str, str] = {}
    audited: list[str] = []
    for tid in tenant_ids:
        rows = {
            str(item.name): item
            for item in db.execute(
                select(DocumentType).where(DocumentType.tenant_id == tid)
            ).scalars()
        }
        batches: list[tuple[str, str, Any]] = [
            ("doc_type", canonical, additions)
            for canonical, additions in doc_additions.items()
            if additions
        ]
        batches.extend(
            ("field", canonical, additions)
            for canonical, additions in field_additions.items()
            if additions
        )
        for kind, canonical, additions in batches:
            row = rows.get(canonical)
            if row is None:
                skipped[f"{tid}|{kind}|{canonical}"] = "no_registry_row"
                continue
            result = apply_legacy_seed_aliases(
                db, row=row, kind=kind, additions=additions, audit=audit
            )
            key = f"{tid}|{kind}|{canonical}"
            if result.get("kept"):
                kept[key] = dict(result["kept"])
            if result.get("revoked"):
                revoked[key] = list(result["revoked"])
            if not result["added"]:
                continue
            added[key] = dict(result["added"])
            if result.get("audited"):
                audited.append(key)
    return {
        "origin": LEGACY_ALIAS_ORIGIN,
        "tenants": tuple(str(item) for item in tenant_ids),
        "added": added,
        "kept": kept,
        "revoked": revoked,
        "skipped": skipped,
        "audited": tuple(audited),
    }


@dataclass(frozen=True)
class AliasParityReport:
    """注册表 ↔ legacy 别名的对账结果：**三集合全空 = 迁移完整**。

    - ``missing``：种子声明、注册表**该规范名下没有**的条目；
    - ``extra``：注册表在种子声明的规范名上多出来的条目（同规模换值 / 未登记增长）；
    - ``mismatch``：**改指**——别名两边都有、却指到别的规范名。两类都覆盖：
      ① 同一行内改指（``field_aliases`` 把 ``币种`` 改指别的规范字段；``doc_type`` 的
      ``{别名: 行名}`` 是自指，**结构上不可能**行内改指）；
      ② **跨行改指**（别名被搬到别的 active 行），此时该别名同时进 ``missing`` 与 ``mismatch``
      （``mismatch`` 里带上真实指向，便于定界）。
    - ``fallback_sources``：**登记项，不计违规**——当前仍由遗留常量表兜底供应的别名
      （``doc_normalizer.doc_type_alias_sources`` 的产物，E8.4 的判据输入）。
    """

    tenants: tuple[str, ...]
    scope: tuple[str, ...]
    missing: tuple[str, ...]
    extra: tuple[str, ...]
    mismatch: tuple[str, ...]
    fallback_sources: tuple[str, ...] = ()

    def violations(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.missing, *self.extra, *self.mismatch)))

    def is_empty(self) -> bool:
        return not self.violations()

    def as_payload(self) -> dict[str, Any]:
        return {
            "tenants": list(self.tenants),
            "scope": list(self.scope),
            "missing": list(self.missing),
            "extra": list(self.extra),
            "mismatch": list(self.mismatch),
            "fallback_sources": list(self.fallback_sources),
        }


def _registry_alias_tables(
    db: Any, tenant_id: uuid.UUID
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    """注册表侧的两张索引（**只认 active 行**，与读路径口径一致）：

    ``{规范类型: {别名: 规范类型}}`` 与 ``{规范类型: {字段别名: 规范字段}}``。
    """

    from sqlalchemy import select

    from ..models import DocumentType

    doc_map: dict[str, dict[str, str]] = {}
    field_map: dict[str, dict[str, str]] = {}
    for row in db.execute(
        select(DocumentType).where(DocumentType.tenant_id == tenant_id)
    ).scalars():
        if str(row.status or "") != "active":
            continue
        name = str(row.name)
        doc_map[name] = {
            str(alias): name
            for alias in (row.aliases or [])
            if str(alias).strip() and str(alias) != name
        }
        field_map[name] = {
            str(alias): str(
                value.get("field") if isinstance(value, Mapping) else value
            )
            for alias, value in dict(row.field_aliases or {}).items()
            if str(alias).strip()
        }
    return doc_map, field_map


def _parity_sets(
    kind: str,
    expected: Mapping[str, Mapping[str, str]],
    actual: Mapping[str, Mapping[str, str]],
    tenant: str,
    *,
    elsewhere: Mapping[str, Any] | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """逐规范名对账：``(missing, extra, mismatch)``（条目串带租户与类型前缀）。

    ``elsewhere``：``{别名: {指向...}}``（**该租户全部 active 行**的别名索引）——
    用来抓"别名被搬到别的行"这种**跨行改指**（行内改指由逐规范名比较直接抓）。
    """

    missing: list[str] = []
    extra: list[str] = []
    mismatch: list[str] = []
    for canonical, wanted in expected.items():
        got = dict(actual.get(str(canonical)) or {})
        for alias, target in wanted.items():
            if alias not in got:
                missing.append(f"{tenant}|{kind}|{canonical}|{alias}")
                others = {str(item) for item in (elsewhere or {}).get(alias, ())}
                if others and target not in others:
                    mismatch.append(
                        f"{tenant}|{kind}|{alias}|{target}|{'/'.join(sorted(others))}"
                    )
            elif got[alias] != target:
                mismatch.append(f"{tenant}|{kind}|{alias}|{target}|{got[alias]}")
        for alias in got:
            if alias not in wanted:
                extra.append(f"{tenant}|{kind}|{canonical}|{alias}")
    return missing, extra, mismatch


def _alias_targets_by_alias(
    tables: Mapping[str, Mapping[str, str]],
) -> dict[str, set[str]]:
    """``{别名: {它指向的规范名...}}``（跨全部 active 行；用于跨行改指判定）。"""

    out: dict[str, set[str]] = {}
    for mapping in tables.values():
        for alias, target in mapping.items():
            out.setdefault(str(alias), set()).add(str(target))
    return out


def registry_parity_report(
    db: Any,
    *,
    tenant_id: uuid.UUID | None = None,
    seed: Mapping[str, Any] | None = None,
) -> AliasParityReport:
    """**对账**：注册表索引 vs legacy 别名种子（默认读数据文件；可传入 ``/tmp`` 副本做反向探针）。

    判据**不放宽**：种子声明的每一条都必须在注册表里**指向同一个规范名**（``missing`` /
    ``mismatch``），注册表在种子规范名上不得多出未登记条目（``extra``）。三条都空才叫
    "注册表 ≡ legacy 种子"。

    **如实边界（E8.1 登记）**：本函数**没有运行期调用方**（只有 CI/离线对账与测试用它）；
    ⇒ 种子与注册表的分歧是"CI 期报红"，不是"运行期信号"。生产侧唯一的运行期读取方是
    ``routers/tenant_audit.list_audit_logs``（审计读侧的别名来源）。
    """

    data = legacy_alias_seed() if seed is None else dict(seed)
    expected_doc = {
        canonical: {alias: canonical for alias, _target in items}
        for canonical, items in _seed_doc_type_additions(data).items()
    }
    expected_field = {
        canonical: _alias_map(mapping)
        for canonical, mapping in _seed_field_additions(data).items()
    }
    tenant_ids = _backfill_tenant_ids(db, tenant_id)
    missing: list[str] = []
    extra: list[str] = []
    mismatch: list[str] = []
    fallback: list[str] = []
    for tid in tenant_ids:
        doc_map, field_map = _registry_alias_tables(db, tid)
        for kind, expected, actual in (
            ("doc_type", expected_doc, doc_map),
            ("field", expected_field, field_map),
        ):
            part_missing, part_extra, part_mismatch = _parity_sets(
                kind,
                expected,
                actual,
                str(tid),
                elsewhere=_alias_targets_by_alias(actual),
            )
            missing.extend(part_missing)
            extra.extend(part_extra)
            mismatch.extend(part_mismatch)
        from .doc_normalizer import doc_type_alias_sources

        for alias, source in sorted(
            doc_type_alias_sources(db, tid).items()
        ):
            if str(source) == LEGACY_ALIAS_ORIGIN:
                fallback.append(f"{tid}|doc_type|{alias}")
    return AliasParityReport(
        tenants=tuple(str(item) for item in tenant_ids),
        scope=tuple(sorted({*expected_doc, *expected_field})),
        missing=tuple(missing),
        extra=tuple(extra),
        mismatch=tuple(mismatch),
        fallback_sources=tuple(fallback),
    )


# ============================================================================
# C2-⑥ 守卫 S1 / S2 / S3（有牙齿）
# ============================================================================


def _default_source_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _iter_python_files(paths: Sequence[Any] | None, *, subdir: str | None = None) -> list[Path]:
    if paths:
        resolved: list[Path] = []
        for item in paths:
            path = Path(item)
            if path.is_dir():
                resolved.extend(sorted(path.rglob("*.py")))
            elif path.suffix == ".py":
                resolved.append(path)
        return resolved
    root = _default_source_root()
    target = root / subdir if subdir else root
    return sorted(target.rglob("*.py"))


def scan_alias_assignment_violations(paths: Sequence[Any] | None = None) -> list[str]:
    """**S1（回归探针，不是完备防线）**：扫别名写入形态，只允许唯一写入器的三个文件。

    覆盖的形态（这是**已知形态的清单，不是穷举**；新增写法必须同步扩这里）：

    - 赋值 / 注解赋值 / 增量赋值到 ``.aliases`` / ``.field_aliases``（含下标形态）；
    - ``.aliases.append/.extend/.insert/.update/.setdefault/.pop/.remove/.clear/.sort``；
    - ``setattr(x, "aliases", …)`` / ``flag_modified(x, "aliases")``；
    - 构造器 kwarg：``DocumentType(aliases=<非空>)`` / ``CheckIntent(field_aliases=<非空>)``；
    - 原生 SQL 字符串里同时出现 ``aliases`` 与 ``UPDATE``/``INSERT``。

    **如实边界**：本函数是"防止 E2.6 收口被悄悄绕回去"的回归探针——动态属性名
    （``setattr(x, name, …)`` 且 ``name`` 来自变量）、反射改 ``__dict__``、以及
    经 ORM 事件/原生驱动写入都**抓不到**。真正的强约束是"注册表别名列只有唯一写入器
    ＋ 写入必须过闸门 ＋ 前端/入参契约不暴露别名"，本扫描只是回归网。

    返回 ``["<file>:<line>:<attr>", ...]``（按文件、行号排序）。
    """

    import ast as py_ast

    registry_models = {"DocumentType", "CheckIntent", "FieldBinding"}
    mutating = {
        "append",
        "extend",
        "insert",
        "update",
        "setdefault",
        "pop",
        "remove",
        "clear",
        "sort",
        "reverse",
        "__setitem__",
    }
    violations: list[str] = []

    def _alias_attr(node: Any) -> ast.Attribute | None:
        while isinstance(node, py_ast.Subscript):
            node = node.value
        if isinstance(node, py_ast.Attribute) and node.attr in FORBIDDEN_INPUT_FIELDS:
            return node
        return None

    for path in _iter_python_files(paths):
        if path.name in ALIAS_ASSIGNMENT_ALLOWED_FILES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
            tree = py_ast.parse(text)
        except SyntaxError:  # pragma: no cover - 语法错误由别的守卫负责
            continue
        for node in py_ast.walk(tree):
            found: ast.AST | None = None
            if isinstance(node, (py_ast.Assign, py_ast.AnnAssign, py_ast.AugAssign)):
                targets = (
                    list(node.targets) if isinstance(node, py_ast.Assign) else [node.target]
                )
                for item in targets:
                    attr = _alias_attr(item)
                    if attr is not None:
                        found = attr
                        break
            elif isinstance(node, py_ast.Call):
                func = node.func
                if isinstance(func, py_ast.Attribute) and func.attr in mutating:
                    attr = _alias_attr(func.value)
                    if attr is not None:
                        found = attr
                elif isinstance(func, py_ast.Name) and func.id in ("setattr", "flag_modified"):
                    args = list(node.args)
                    if len(args) >= 2 and isinstance(args[1], py_ast.Constant):
                        if str(args[1].value) in FORBIDDEN_INPUT_FIELDS:
                            found = args[1]
                    if (
                        len(args) >= 3
                        and isinstance(args[1], py_ast.Constant)
                        and str(args[1].value) in FORBIDDEN_INPUT_FIELDS
                    ):
                        value = args[2]
                        if not _is_empty_alias_literal(value):
                            found = args[1]
                elif isinstance(func, py_ast.Name) and func.id in registry_models:
                    for keyword in node.keywords:
                        if keyword.arg in FORBIDDEN_INPUT_FIELDS and not _is_empty_alias_literal(
                            keyword.value
                        ):
                            found = keyword.value
            if found is not None:
                violations.append(
                    f"{path.name}:{getattr(found, 'lineno', 0)}:"
                    f"{getattr(found, 'attr', None) or getattr(found, 'value', 'aliases')}"
                )
        # 原生 SQL：字符串字面量里同时出现别名列与写语句
        for node in py_ast.walk(tree):
            if isinstance(node, py_ast.Constant) and isinstance(node.value, str):
                lowered = node.value.lower()
                if (
                    any(name in lowered for name in FORBIDDEN_INPUT_FIELDS)
                    and ("update " in lowered or "insert " in lowered)
                ):
                    violations.append(f"{path.name}:{node.lineno}:raw_sql")
    return sorted(
        set(violations),
        key=lambda item: (item.split(":")[0], int(item.split(":")[1])),
    )


def _is_empty_alias_literal(node: Any) -> bool:
    """``[]`` / ``{}`` / ``None`` / ``""`` / ``list()`` / ``dict()`` = 空初始化（不算知识写入）。"""

    import ast as py_ast

    if isinstance(node, py_ast.Constant):
        return node.value is None or node.value == "" or node.value == [] or node.value == {}
    if isinstance(node, (py_ast.List, py_ast.Set, py_ast.Tuple)):
        return not node.elts
    if isinstance(node, py_ast.Dict):
        return not node.keys
    if isinstance(node, py_ast.Call) and isinstance(node.func, py_ast.Name):
        return node.func.id in ("list", "dict", "set", "tuple")
    return False


def scan_router_schema_violations(paths: Sequence[Any] | None = None) -> list[str]:
    """**S2（回归探针）**：请求体契约里不得出现 ``aliases`` / ``field_aliases``。

    判定"请求体类"的两条并集（不靠类名后缀白名单）：

    1. **签名用法**：出现在 router 装饰函数参数注解里的类（FastAPI 的 body 位置）；
    2. **命名约定兜底**：类名以 ``Create`` / ``Update`` / ``Patch`` / ``Request`` / ``In`` 结尾。

    只看 ``BaseModel`` 子类（``*Out`` / ``Response`` / ``Item`` 等读模型不在此列，
    它们**保留**只读展示字段）。字段形态含注解赋值（``aliases: list[str] = []``）
    与裸赋值（``aliases = []``）。

    **如实边界**：靠源码静态形态识别请求体类——动态构造（``create_model``）、
    继承自非 ``BaseModel`` 基类、或把别名字段藏在 ``**kwargs`` 里都抓不到。
    """

    import ast as py_ast

    violations: list[str] = []
    files = _iter_python_files(paths)
    if not paths:
        root = _default_source_root()
        files = sorted(
            list((root / ROUTER_DIR).rglob("*.py")) + list((root / SCHEMA_DIR).rglob("*.py"))
        )
    for path in files:
        try:
            tree = py_ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:  # pragma: no cover
            continue
        models: dict[str, py_ast.ClassDef] = {}
        for node in py_ast.walk(tree):
            if isinstance(node, py_ast.ClassDef) and _is_base_model(node):
                models[node.name] = node
        request_names = {
            name
            for name in models
            if name.endswith(INPUT_SCHEMA_SUFFIXES)
        }
        for node in py_ast.walk(tree):
            if isinstance(node, (py_ast.FunctionDef, py_ast.AsyncFunctionDef)):
                if not any(_is_router_decorator(item) for item in node.decorator_list):
                    continue
                for argument in list(node.args.args) + list(node.args.kwonlyargs):
                    annotation = argument.annotation
                    if isinstance(annotation, py_ast.Name) and annotation.id in models:
                        request_names.add(annotation.id)
        for name in sorted(request_names):
            for statement in models[name].body:
                target = None
                if isinstance(statement, py_ast.AnnAssign) and isinstance(
                    statement.target, py_ast.Name
                ):
                    target = statement.target.id
                elif isinstance(statement, py_ast.Assign):
                    for item in statement.targets:
                        if isinstance(item, py_ast.Name):
                            target = item.id
                            break
                if target in FORBIDDEN_INPUT_FIELDS:
                    violations.append(f"{path.name}:{name}:{target}")
    return sorted(set(violations))


def _is_base_model(node: Any) -> bool:
    import ast as py_ast

    return any(
        (isinstance(base, py_ast.Name) and base.id == "BaseModel")
        or (isinstance(base, py_ast.Attribute) and base.attr == "BaseModel")
        for base in node.bases
    )


def _is_router_decorator(node: Any) -> bool:
    import ast as py_ast

    if not isinstance(node, py_ast.Call):
        return False
    func = node.func
    return isinstance(func, py_ast.Attribute) and func.attr.upper() in {
        "GET",
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
    }


def alias_table_digest(doc_type_aliases: Any, field_aliases: Any) -> str:
    """两张别名表的规范化内容摘要（``sha256`` 十六进制，``-`` 分隔）。"""

    import json

    def _digest(mapping: Any) -> str:
        payload = {
            str(key): (dict(value) if isinstance(value, Mapping) else list(value))
            for key, value in dict(mapping or {}).items()
        }
        text = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    return f"{_digest(doc_type_aliases)}-{_digest(field_aliases)}"


def frozen_alias_scale_violations(
    *, doc_type_aliases: Any = None, field_aliases: Any = None
) -> list[str]:
    """**S3（回归探针）**：冻结 ``constants.py`` 两张遗留别名表的规模**与内容**。

    只读冻结（E8.2 迁数据）：规模变化与"同规模换取值/改指"都报违规。

    **如实边界**：冻结的是**这两张表**；其它形式的领域词表（新增模块级常量、
    写进提示词、写进 Skill YAML）不在本探针范围内——按 AGENTS.md 红线由评审把关。
    """

    from .. import constants as C

    types_table = C.DOC_TYPE_ALIASES if doc_type_aliases is None else doc_type_aliases
    fields_table = C.FIELD_ALIASES if field_aliases is None else field_aliases
    checked = {
        "DOC_TYPE_ALIASES": alias_scale(types_table),
        "FIELD_ALIASES": alias_scale(fields_table),
    }
    violations: list[str] = []
    for name, scale in checked.items():
        if scale != FROZEN_ALIAS_SCALE[name]:
            violations.append(
                f"alias_scale_changed:{name}:{scale[0]}x{scale[1]}!={FROZEN_ALIAS_SCALE[name][0]}x{FROZEN_ALIAS_SCALE[name][1]}"
            )
    digest = alias_table_digest(types_table, fields_table)
    if digest != FROZEN_ALIAS_DIGEST:
        violations.append("alias_content_changed")
    return violations


# ============================================================================
# C2-⑦ LLM 歧义带裁决（四值闭集；失败一律 blocking）
# ============================================================================


class OntologyVerdictSpec(BaseModel):
    """单条 ref 的裁决（``extra="forbid"``：多一个键整段输出不可用）。"""

    model_config = ConfigDict(extra="forbid")

    ref_id: str
    verdict: Literal["match_existing", "new_provisional", "reject_tombstone", "undecided"]
    canonical: str | None = None
    rationale: str | None = None


class OntologyAdjudication(BaseModel):
    """一次本体裁决的完整出参。"""

    model_config = ConfigDict(extra="forbid")

    verdicts: list[OntologyVerdictSpec] = []


@dataclass(frozen=True)
class _Adjudication:
    verdicts: Mapping[str, str]
    canonical: Mapping[str, str] = field(default_factory=dict)
    error_code: str | None = None
    calls: int = 1


def adjudicate_ambiguous(
    entries: Sequence[tuple[str, ObservedRef, RecallOutcome]],
    *,
    llm: Any,
    prompts: Any,
    call_params: Mapping[str, Any] | None = None,
) -> _Adjudication:
    """歧义带一次性裁决（**单次调用**；漏答/失败一律 blocking，绝不冒充结论）。"""

    from .rule_compiler_prompts import render_ontology_refs, render_ontology_user

    if llm is None:
        return _Adjudication(verdicts={}, error_code="llm_unavailable", calls=0)
    refs_text = render_ontology_refs(entries)
    messages = [
        {"role": "system", "content": str(getattr(prompts, "ontology_system", "") or "")},
        {
            "role": "user",
            "content": render_ontology_user(
                prompts, refs_text=refs_text, ref_count=len(entries)
            ),
        },
    ]
    try:
        raw = llm.chat_json(messages, **dict(call_params or {}))
    except Exception:  # noqa: BLE001 - 任何调用异常都按"LLM 不可用"处理
        logger.warning("本体歧义裁决 LLM 调用失败", exc_info=True)
        return _Adjudication(verdicts={}, error_code="llm_unavailable", calls=1)
    if not isinstance(raw, Mapping):
        return _Adjudication(verdicts={}, error_code="llm_output_invalid", calls=1)
    try:
        parsed = OntologyAdjudication.model_validate(dict(raw))
    except Exception:  # noqa: BLE001 - 非法 JSON / 未知取值一律 blocking
        return _Adjudication(verdicts={}, error_code="llm_output_invalid", calls=1)
    verdicts: dict[str, str] = {}
    canonical: dict[str, str] = {}
    for item in parsed.verdicts:
        verdicts[item.ref_id] = item.verdict
        if item.canonical:
            canonical[item.ref_id] = item.canonical
    return _Adjudication(verdicts=verdicts, canonical=canonical, calls=1)


# ============================================================================
# C2-⑧ 注册表读写（本模块是别名的唯一写入路径）
# ============================================================================


@dataclass(frozen=True)
class _RegistryView:
    targets: Mapping[str, tuple[RecallTarget, ...]]
    tombstones: Mapping[str, tuple[Tombstone, ...]]
    alias_index: Mapping[tuple[str, str], str]
    rows: Mapping[tuple[str, str], Any]
    #: ``fold(文档类型名) -> DocumentType 行``：field 候选写别名 / 追加 key_fields 的归属锚点
    document_types_by_fold: Mapping[str, Any] = field(default_factory=dict)
    #: ``(kind, fold(规范名)) -> 注册行``：**按 fold** 判定"概念是否已存在"，
    #: 避免同一概念因大小写/分隔差异被反复建行
    rows_by_fold: Mapping[tuple[str, str], Any] = field(default_factory=dict)


def _load_registry(db: Any, tenant_id: uuid.UUID) -> _RegistryView:
    from sqlalchemy import select

    from ..models import CheckIntent, DocumentType

    targets: dict[str, list[RecallTarget]] = {kind: [] for kind in ONTOLOGY_CANDIDATE_KINDS}
    alias_index: dict[tuple[str, str], str] = {}
    rows: dict[tuple[str, str], Any] = {}
    document_types_by_fold: dict[str, Any] = {}
    rows_by_fold: dict[tuple[str, str], Any] = {}
    document_types = list(
        db.execute(
            select(DocumentType).where(DocumentType.tenant_id == tenant_id)
        ).scalars()
    )
    for row in document_types:
        if row.status == "rejected":
            continue
        rows[("doc_type", row.name)] = row
        document_types_by_fold.setdefault(fold_name(row.name), row)
        rows_by_fold.setdefault(("doc_type", fold_name(row.name)), row)
        targets["doc_type"].append(
            RecallTarget(
                kind="doc_type",
                canonical=row.name,
                registry_id=row.id,
                description=str(row.description or row.business_meaning or ""),
                context=(str(row.source or ""),),
                neighborhood=tuple(str(item) for item in (row.key_fields or [])),
                pedigree=(str(row.source or "manual"),),
                aliases=tuple(str(item) for item in (row.aliases or [])),
                active=row.status == "active",
            )
        )
        alias_index[("doc_type", fold_name(row.name))] = row.name
        for alias in row.aliases or []:
            alias_index.setdefault(("doc_type", fold_name(alias)), row.name)
        field_names: list[str] = [str(item) for item in (row.key_fields or [])]
        for key, value in dict(row.field_aliases or {}).items():
            canonical_field = (
                str(value.get("field")) if isinstance(value, Mapping) else str(value)
            )
            if canonical_field:
                field_names.append(canonical_field)
            alias_index.setdefault(("field", fold_name(key)), canonical_field)
        for name in dict.fromkeys(field_names):
            if not name:
                continue
            targets["field"].append(
                RecallTarget(
                    kind="field",
                    canonical=name,
                    registry_id=row.id,
                    owner_name=row.name,
                    context=(str(row.source or ""),),
                    neighborhood=tuple(str(item) for item in (row.key_fields or [])),
                    pedigree=(str(row.source or "manual"),),
                    active=row.status == "active",
                )
            )
            alias_index.setdefault(("field", fold_name(name)), name)

    for row in db.execute(select(CheckIntent).where(CheckIntent.tenant_id == tenant_id)).scalars():
        if row.status == "rejected":
            continue
        rows[("check_intent", row.name)] = row
        rows_by_fold.setdefault(("check_intent", fold_name(row.name)), row)
        targets["check_intent"].append(
            RecallTarget(
                kind="check_intent",
                canonical=row.name,
                registry_id=row.id,
                description=str(row.description or ""),
                context=(str(row.source or ""),),
                pedigree=(str(row.source or "manual"),),
                aliases=tuple(str(item) for item in (row.aliases or [])),
                active=row.status == "active",
            )
        )
        alias_index[("check_intent", fold_name(row.name))] = row.name
        for alias in row.aliases or []:
            alias_index.setdefault(("check_intent", fold_name(alias)), row.name)

    candidates = _load_candidate_rows(db, tenant_id)
    tombstones: dict[str, list[Tombstone]] = {kind: [] for kind in ONTOLOGY_CANDIDATE_KINDS}
    for row in candidates.values():
        if row.status != "rejected_tombstone":
            continue
        tombstones.setdefault(row.kind, []).append(
            Tombstone(
                kind=row.kind,
                observed_name=row.observed_name,
                owner_name=row.owner_name,
                canonical=str(row.matched_canonical or ""),
                hits=int(row.tombstone_hits or 0),
                source_kind=str(row.source_kind or ""),
                candidate_id=row.id,
            )
        )
    return _RegistryView(
        targets={kind: tuple(items) for kind, items in targets.items()},
        tombstones={kind: tuple(items) for kind, items in tombstones.items()},
        alias_index=alias_index,
        rows=rows,
        document_types_by_fold=document_types_by_fold,
        rows_by_fold=rows_by_fold,
    )


@dataclass(frozen=True)
class OntologyView:
    """本体注册表的**只读视图**（Task E5.1 / Q4）。

    ``targets`` / ``tombstones`` / ``alias_index`` 就是 :func:`recall_ontology` 与
    :func:`decide_resolution` 吃的那份数据；``digest`` 是**内容摘要**（进计划摘要，
    本体一变计划摘要就变）。

    **绝不读** ``DocumentType.ocr_extra_fields`` / ``ocr_extract_instructions``
    （E8.2 的退役对象）：本视图只由注册行的名称 / 别名 / 关键字段 / 来源构出。
    """

    targets: Mapping[str, tuple[RecallTarget, ...]]
    tombstones: Mapping[str, tuple[Tombstone, ...]]
    alias_index: Mapping[tuple[str, str], str]
    digest: str
    counts: Mapping[str, int] = field(default_factory=dict)

    def canonical_for(self, kind: str, name: Any) -> str | None:
        """别名 / 规范名 → 规范名（查不到如实 ``None``，绝不猜）。"""

        text = str(name or "")
        if not text:
            return None
        return self.alias_index.get((str(kind), fold_name(text)))

    def as_payload(self) -> dict[str, Any]:
        return {
            "digest": self.digest,
            "counts": dict(self.counts),
            "canonical": {
                kind: [str(item.canonical) for item in items]
                for kind, items in sorted(self.targets.items())
            },
        }


def registry_view(db: Any, *, tenant_id: uuid.UUID) -> OntologyView:
    """读一份**只读**的本体视图（零写、零 LLM；读失败由调用方按"本体查不到"处理）。"""

    registry = _load_registry(db, tenant_id)
    counts = {kind: len(items) for kind, items in sorted(registry.targets.items())}
    payload = {
        "targets": {
            kind: [
                {
                    "canonical": str(item.canonical),
                    "owner_name": str(item.owner_name or ""),
                    "active": bool(item.active),
                    "aliases": sorted(str(alias) for alias in (item.aliases or ())),
                }
                for item in items
            ]
            for kind, items in sorted(registry.targets.items())
        },
        "tombstones": {
            kind: sorted(
                f"{item.observed_name}|{item.owner_name}|{item.canonical}" for item in items
            )
            for kind, items in sorted(registry.tombstones.items())
        },
        "aliases": sorted(
            f"{kind}|{name}|{canonical}"
            for (kind, name), canonical in registry.alias_index.items()
        ),
    }
    return OntologyView(
        targets=registry.targets,
        tombstones=registry.tombstones,
        alias_index=registry.alias_index,
        digest=digest_payload(payload),
        counts=counts,
    )


def _load_candidate_rows(db: Any, tenant_id: uuid.UUID) -> dict[tuple[str, str, str], Any]:
    from sqlalchemy import select

    from ..models import OntologyCandidate

    rows = db.execute(
        select(OntologyCandidate).where(OntologyCandidate.tenant_id == tenant_id)
    ).scalars()
    return {
        (row.kind, str(row.owner_name or ""), row.normalized_name): row for row in rows
    }


def _prior_counts(row: Any, ref: ObservedRef) -> tuple[int, int]:
    """``(本次观察后的观测数, 本次观察后的独立来源数)``（新行从 1 起算）。"""

    if row is None:
        return 1, 1
    evidence = [
        item for item in list(getattr(row, "evidence", None) or []) if isinstance(item, Mapping)
    ]
    sources = {str(item.get("source_kind") or "") for item in evidence}
    sources.discard("")
    sources.add(ref.source_kind)
    return int(getattr(row, "observation_count", 0) or 0) + 1, max(len(sources), 1)


def _mapping_conflict(row: Any, canonical: str | None) -> bool:
    """该 ref 是否已指向**别的**概念（覆盖冲突判据之一）。"""

    if row is None:
        return False
    matched = str(row.matched_canonical or "")
    if not matched or canonical is None:
        return False
    return matched != canonical and str(row.status) in (
        "matched_existing",
        "active",
        "merged",
        "new",
        "provisional_active",
    )


def _upsert_candidate(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    observed: ObservedRef,
    run_id: uuid.UUID | None,
    existing: Any,
) -> Any:
    from ..models import OntologyCandidate

    if existing is not None:
        return existing
    row = OntologyCandidate(
        tenant_id=tenant_id,
        kind=observed.kind,
        owner_name=observed.owner_key,
        observed_name=str(observed.observed_name or ""),
        normalized_name=observed.normalized,
        status="observed",
        source_kind=observed.source_kind
        if observed.source_kind in ONTOLOGY_SOURCE_KINDS
        else "rule_import",
        source_ref=observed.source_ref,
        first_run_id=run_id,
        last_run_id=run_id,
        confidence_version=ONTOLOGY_FORMULA_VERSION,
        rationale={},
    )
    db.add(row)
    db.flush()
    return row


def _with_gap_fields(
    observed: ObservedRef, current: tuple[str, ...], gap_fields: Mapping[str, set[str]]
) -> tuple[str, ...]:
    """把 ``ontology_gap`` 邻域并入观察项（doc_type 用自身名、field 用 owner 定位）。"""

    anchor = observed.observed_name if observed.kind == "doc_type" else observed.owner_key
    extra = sorted(gap_fields.get(fold_name(anchor), set()))
    if not extra:
        return current
    merged = list(current)
    known = {fold_name(item) for item in merged}
    for item in extra:
        if fold_name(item) not in known:
            merged.append(item)
            known.add(fold_name(item))
    return tuple(merged)


def _evidence_entry(observed: ObservedRef) -> dict[str, Any]:
    return {
        "source_kind": observed.source_kind,
        "source_ref": observed.source_ref,
        "description": (observed.description or "")[:200],
        "context": list(observed.context or ())[:8],
        "neighborhood": list(observed.neighborhood or ())[:16],
    }


def append_key_fields(db: Any, *, row: Any, names: Iterable[str]) -> list[str]:
    """把新字段追加到归属文档类型的 ``key_fields``（**字段清单的沉淀路径**）。

    与别名同一纪律：只在 live 档调用、只增不删、幂等去重、**绝不新建概念**。
    返回本次真正追加的字段名（用于候选行收据与 payload 计数）。
    """

    current = [str(item) for item in (getattr(row, "key_fields", None) or [])]
    known = {fold_name(item) for item in current}
    appended: list[str] = []
    for name in names:
        value = str(name or "").strip()
        if not value or fold_name(value) in known:
            continue
        current.append(value)
        known.add(fold_name(value))
        appended.append(value)
    if appended:
        row.key_fields = current
        try:
            db.flush()
        except Exception:  # pragma: no cover - flush 失败交给调用方事务
            raise
    return appended


def _owner_document_type(registry: _RegistryView, observed: ObservedRef) -> Any | None:
    """field 候选的归属文档类型行（按 fold 匹配；找不到返回 ``None``）。"""

    if observed.kind != "field":
        return None
    return registry.document_types_by_fold.get(fold_name(observed.owner_key))


def _ensure_registry_row(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    observed: ObservedRef,
    registry: _RegistryView,
) -> Any | None:
    """新概念在 live 档建为 ``active`` 注册行（读取侧零分叉；provisional 只记候选行）。

    field 候选**不新建概念行**：它落到归属文档类型的 ``key_fields``（见
    :func:`append_key_fields`），归属缺失时只记候选行（登记给 E6.3/E8.2）。
    """

    from ..models import CheckIntent, DocumentType

    if observed.kind == "field":
        return None
    name = str(observed.observed_name or "").strip()
    if not name or len(name) > 64:
        return None
    # 先按 fold 找：同一概念的另一种写法（大小写/分隔差异）**绝不**新建第二个概念
    existing = registry.rows_by_fold.get((observed.kind, fold_name(name)))
    if existing is None:
        existing = registry.rows.get((observed.kind, name))
    if existing is not None:
        # live 是最终产品路径；同名 pending 行由本体状态机确认后直接成为读取侧可用
        # 注册项，provisional 风险只保留在 ontology_candidates，不制造第二套人工确认流。
        if getattr(existing, "status", None) == "pending_review":
            existing.status = "active"
            db.flush()
        return existing
    # 保留“导入解析”与“编译器观察”的来源差异，供两阶段精确确认使用；把二者都压成
    # rule_import 会丢失独立流水线阶段这一事实，并让 provisional 无法安全收敛。
    source = (
        observed.source_kind
        if observed.source_kind in ("rule_import", "compiler_ast")
        else "manual"
    )
    if observed.kind == "doc_type":
        row = DocumentType(
            tenant_id=tenant_id,
            name=name,
            key_fields=[],
            aliases=[],
            field_aliases={},
            source=source,
            status="active",
        )
    else:
        row = CheckIntent(
            tenant_id=tenant_id,
            name=name,
            aliases=[],
            sort_order=100,
            source=source,
            status="active",
        )
    db.add(row)
    db.flush()
    return row


# ============================================================================
# C2-⑨ 批级编排（逐 ref 结论 + 候选行 + Finding 草稿）
# ============================================================================


@dataclass(frozen=True)
class OntologyBatchOutcome:
    """一次本体解析的批级结论（stage payload 与 Finding 草稿的唯一来源）。"""

    mode: str = "live"
    refs_total: int = 0
    auto_matched: int = 0
    provisional: int = 0
    promoted: int = 0
    escalated: int = 0
    tombstoned: int = 0
    unnamed: int = 0
    conflicts: int = 0
    llm_calls: int = 0
    incomplete: bool = False
    incomplete_reasons: tuple[str, ...] = ()
    usage_risk_refs: int = 0
    registry_writes: int = 0
    alias_writes: int = 0
    #: 追加到归属文档类型 ``key_fields`` 的字段数（字段清单沉淀路径）
    field_writes: int = 0
    #: 自动匹配但写不进别名（归属行缺失）的 ref 数——>0 说明知识没落库，必须可观测
    alias_write_skipped: int = 0
    #: 本次解析产生的 Finding 草稿数（live 档由调用方 ``upsert_finding`` 落库；
    #: shadow 档只进载荷 ``shadow_findings``，结构上不写 ``rule_findings``）
    findings_written: int = 0
    refs: tuple[Mapping[str, Any], ...] = ()
    refs_truncated: bool = False
    findings: tuple[Mapping[str, Any], ...] = ()

    @property
    def shadow(self) -> bool:
        return self.mode != "live"

    @property
    def no_registry_writes(self) -> bool:
        return self.shadow

    def to_payload(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "refs_total": self.refs_total,
            "auto_matched": self.auto_matched,
            "provisional": self.provisional,
            "promoted": self.promoted,
            "escalated": self.escalated,
            "tombstoned": self.tombstoned,
            "unnamed": self.unnamed,
            "conflicts": self.conflicts,
            "llm_calls": self.llm_calls,
            "incomplete": self.incomplete,
            "incomplete_reasons": list(self.incomplete_reasons),
            "usage_risk_refs": self.usage_risk_refs,
            "shadow": self.shadow,
            "no_registry_writes": self.no_registry_writes,
            "registry_writes": self.registry_writes,
            "alias_writes": self.alias_writes,
            "field_writes": self.field_writes,
            "alias_write_skipped": self.alias_write_skipped,
            "findings_written": self.findings_written,
            "shadow_findings": [dict(item) for item in self.findings],
            "refs": [dict(item) for item in self.refs],
            "refs_truncated": self.refs_truncated,
            "confidence_version": ONTOLOGY_FORMULA_VERSION,
            "stage": ONTOLOGY_STAGE,
        }


def _ref_payload(
    observed: ObservedRef,
    decision: ResolutionDecision,
    *,
    self_canonical: str | None = None,
) -> dict[str, Any]:
    return {
        "ref_id": observed.ref_id,
        # 同一概念已落地的规范名（fold 相同 ⇒ 不是新概念，也不是匹配到别的概念）
        "self_canonical": self_canonical,
        "kind": observed.kind,
        "owner": observed.owner_key,
        "observed": observed.observed_name,
        "normalized": observed.normalized,
        "source_kind": observed.source_kind,
        "status": decision.status,
        "action": decision.action,
        "canonical": decision.canonical,
        "confidence": round(float(decision.confidence or 0.0), 6),
        "confidence_gap": decision.confidence_gap,
        "basis": decision.basis,
        "reason_code": decision.reason_code,
        "deterministic": bool(observed.deterministic),
        "options": [dict(item) for item in decision.options],
    }


@dataclass(frozen=True)
class _PlannedRef:
    """规划阶段的**逐 ref 结论**（落库阶段只读它，绝不复用循环外的游离变量）。

    历史缺陷（E6.3 复审）：``self_canonical`` / ``self_registry_id`` / ``prior_observations``
    曾由**规划循环**赋值、**落库循环**读取 ⇒ 落库时读到的永远是**本批最后一个 ref** 的值：
    ``matched_canonical`` 被写成别的概念名（发布门误报），``observation_count`` 被写成别的
    ref 的计数（概念**过早晋升 active 并建出 live 注册行**）。把它们钉进每一条 plan 记录里，
    这类"陈旧变量"泄漏**由构造消除**，而不是靠人眼复查。
    """

    ref: ObservedRef
    outcome: RecallOutcome
    decision: ResolutionDecision
    row: Any
    self_canonical: str | None
    self_registry_id: Any
    prior_observations: int


def _new_concept_registry_row(
    db: Any, *, tenant_id: uuid.UUID, observed: ObservedRef
) -> Any:
    """``new_provisional`` / ``provide_term``（无 canonical）的注册行：**只复用 active**。

    复审阻塞项（D4 残留）：``_ensure_registry_row`` 按 fold 复用**任何**非 rejected 同名行，
    于是同一名字若已在 ``pending_review``，人工动作会"复用"它并把候选写成
    ``matched_canonical`` 指向一个**不可用**的概念——动作承诺（"作为新概念 provisional"）
    没有兑现，下游只能靠发布门 ①b 拦住。

    这里把口径补齐（**只在本函数内**改变复用策略，自动路径 `resolve_observations` 不动）：

    - ``active`` ⇒ 原样复用；
    - ``pending_review`` ⇒ **人工动作即确认**：置为 ``active``（这正是"人工确认待审概念"）；
    - ``rejected`` ⇒ **明确拒绝**（``ontology_target_rejected``）：绝不能靠一次"新建"动作
      悄悄复活一条负知识，人应先撤销该拒绝（``undo``）或换一个规范名。
    """

    name = str(observed.observed_name or "").strip()
    if observed.kind in ("doc_type", "check_intent"):
        # ``_load_registry`` **跳过 rejected 行** ⇒ ``_ensure_registry_row`` 看不到它，
        # 会尝试 INSERT 同名行并撞 ``uq_*_tenant_name``（Ungrouped IntegrityError ⇒ 502）。
        # 所以拒绝态必须在建行之前按**精确名**先查一次。
        exact = _find_registry_row(
            db, tenant_id=tenant_id, kind=observed.kind, canonical=name, active_only=False
        )
        if exact is not None and str(exact.status) == "rejected":
            raise _lifecycle_validation_error(
                f"同名概念 {name!r} 已被拒绝（rejected）：不能借新建动作复活负知识；"
                "请先 undo 该拒绝，或换一个规范名",
                code="ontology_target_rejected",
                details={"kind": observed.kind, "name": name},
            )
    created = _ensure_registry_row(
        db,
        tenant_id=tenant_id,
        observed=observed,
        registry=_load_registry(db, tenant_id),
    )
    status = str(getattr(created, "status", "") or "")
    if created is None or not status or status == "active":
        return created
    if status == "rejected":
        raise _lifecycle_validation_error(
            f"同名概念 {str(getattr(created, 'name', '') or '')!r} 已被拒绝（rejected）："
            "不能借新建动作复活负知识；请先 undo 该拒绝，或换一个规范名",
            code="ontology_target_rejected",
            details={"kind": observed.kind, "name": str(getattr(created, "name", "") or "")},
        )
    created.status = "active"
    db.flush()
    return created


def resolve_observations(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID | None,
    run_id: uuid.UUID | None,
    observations: Sequence[ObservedRef],
    mode: str = "live",
    llm: Any = None,
    prompts: Any = None,
    knobs: Mapping[str, Any] | None = None,
    call_params: Mapping[str, Any] | None = None,
    extra_neighborhood: Sequence[tuple[str, str]] = (),
) -> OntologyBatchOutcome:
    """对一批"观察到的叫法"做本体解析（**live 写数据，shadow 零注册表写入**）。

    ``shadow``：只写候选行与阶段载荷；**不**建注册行、**不**写别名、**不**落 Finding
    （候选级结论与"本来会产生的 Finding"都进 ``payload``）。
    """

    write_enabled = str(mode) == "live"
    settings = knobs or {}
    auto_threshold = ontology_auto_match_threshold_from(settings)
    floor = ontology_recall_floor_from(settings)
    top_k = ontology_recall_top_k_from(settings)
    promote_after = ontology_promote_after_from(settings)

    kind_order = {kind: index for index, kind in enumerate(ONTOLOGY_CANDIDATE_KINDS)}
    actual = sorted(
        observations, key=lambda item: kind_order.get(str(item.kind), len(kind_order))
    )
    refs_total = len(actual)
    incomplete = refs_total > MAX_ONTOLOGY_REFS
    reasons: list[str] = []
    if incomplete:
        reasons.append("ontology_scan_truncated")
        actual = actual[:MAX_ONTOLOGY_REFS]

    registry = _load_registry(db, tenant_id)
    existing = _load_candidate_rows(db, tenant_id)
    # E2.5 ``ontology_gap`` 的只读消费：``(object_type, field)`` 对并入字段邻域
    gap_fields: dict[str, set[str]] = {}
    for object_type, field_name in extra_neighborhood or ():
        if str(field_name or "").strip():
            gap_fields.setdefault(fold_name(object_type), set()).add(str(field_name))

    plans: list[_PlannedRef] = []
    findings: list[Mapping[str, Any]] = []
    if incomplete:
        # 漏检纪律：超限**绝不静默**——run 级 blocking Finding（Q6）
        findings.append(
            truncation_finding(
                run_id=run_id, refs_total=refs_total, refs_kept=len(actual)
            )
        )
    counts = {
        "auto_matched": 0,
        "provisional": 0,
        "promoted": 0,
        "escalated": 0,
        "tombstoned": 0,
        "unnamed": 0,
        "conflicts": 0,
        "usage_risk": 0,
        "alias_conflicts": 0,
        "field_writes": 0,
        "alias_write_skipped": 0,
        "registry_writes": 0,
        "alias_writes": 0,
    }
    for index, observed in enumerate(actual, start=1):
        # 邻域统一并入 E2.5 ``ontology_gap`` 的共现字段（无论调用方是否给了 ref_id）
        ref = ObservedRef(
            kind=observed.kind,
            observed_name=observed.observed_name,
            owner_name=observed.owner_name,
            description=observed.description,
            context=tuple(observed.context or ()),
            neighborhood=_with_gap_fields(
                observed, tuple(observed.neighborhood or ()), gap_fields
            ),
            pedigree=tuple(observed.pedigree or ()),
            source_kind=observed.source_kind,
            source_ref=observed.source_ref,
            deterministic=observed.deterministic,
            ref_id=observed.ref_id or f"r{index}",
        )
        if not ref.normalized:
            counts["unnamed"] += 1
            findings.append(
                finding_for_reason(
                    "ontology_ref_unnamed",
                    kind=ref.kind,
                    observed_name=ref.observed_name,
                    owner_name=ref.owner_key,
                )
            )
            continue
        row = existing.get((ref.kind, ref.owner_key, ref.normalized))
        # 自己那条 provisional/active 注册行不是"别的概念"（否则会自匹配成 matched_existing）；
        # 但它确实是"这个 ref 已经落地的概念"，单独记下来（同一概念的再次观察 = 延续）
        self_canonical: str | None = None
        self_registry_id: Any = None
        self_confirmed_by_import = False
        kept_targets = []
        for item in registry.targets.get(ref.kind, ()):
            is_self = (
                row is not None
                and str(getattr(row, "status", "")) in ("provisional_active", "active", "observed")
                and fold_name(item.canonical) == ref.normalized
            )
            if is_self:
                if self_canonical is None:
                    self_canonical = item.canonical
                    self_registry_id = item.registry_id
                    self_confirmed_by_import = bool(
                        item.active and "rule_import" in tuple(item.context or ())
                    )
                continue
            kept_targets.append(item)
        targets = tuple(kept_targets)
        outcome = recall_ontology(
            ref,
            targets,
            registry.tombstones.get(ref.kind, ()),
            floor=floor,
            top_k=top_k,
        )
        top = outcome.best
        canonical = str(top.canonical) if top is not None else None
        prior_observations, prior_sources = _prior_counts(row, ref)
        decision = decide_resolution(
            ref,
            outcome,
            auto_threshold=auto_threshold,
            floor=floor,
            observation_count=prior_observations,
            distinct_source_count=prior_sources,
            promote_after=promote_after,
            mapping_conflict=_mapping_conflict(row, canonical),
        )
        # active 是单调终态：同一 ref 在同 run 的修复轮或后续 run 再次出现时，注册目标
        # 会被上面的 self 过滤排除，不能因此被“无其它召回候选”误降回 provisional。
        if (
            row is not None
            and str(getattr(row, "status", "")) == "active"
            and self_canonical is not None
        ):
            decision = ResolutionDecision(
                action="active",
                status="active",
                canonical=self_canonical,
                registry_id=self_registry_id,
                confidence=1.0,
                basis="alias",
                options=decision.options,
                candidates=decision.candidates,
            )
        elif (
            row is not None
            and str(getattr(row, "status", "")) == "provisional_active"
            and ref.source_kind == "compiler_ast"
            and self_canonical is not None
            and self_confirmed_by_import
        ):
            # 规则导入 LLM 已登记 active 注册事实，编译器又从原始条款独立抽取出同名 ref：
            # 两阶段精确一致足以收敛 provisional，无需人工逐条确认。
            decision = ResolutionDecision(
                action="active",
                status="active",
                canonical=self_canonical,
                registry_id=self_registry_id,
                confidence=1.0,
                basis="alias",
                options=decision.options,
                candidates=decision.candidates,
            )
        # 覆盖冲突：该叫法已被**别的** live 概念占用（别名索引是权威）⇒ 一律交裁决
        claimed = registry.alias_index.get((ref.kind, ref.normalized))
        if (
            claimed
            and canonical is not None
            and fold_name(claimed) != fold_name(canonical)
            and decision.action in ("matched_existing", "provisional_active", "active")
        ):
            decision = decide_resolution(
                ref, outcome, llm_verdict="match_existing", mapping_conflict=True
            )
            counts["conflicts"] += 1
        plans.append(
            _PlannedRef(
                ref=ref,
                outcome=outcome,
                decision=decision,
                row=row,
                self_canonical=self_canonical,
                self_registry_id=self_registry_id,
                prior_observations=prior_observations,
            )
        )

    # ---- 歧义带：**单次** LLM 调用（零歧义 ⇒ 零调用） ----
    ambiguous = [item for item in plans if item.decision.action == "llm_required"]
    llm_calls = 0
    if ambiguous:
        adjudication = adjudicate_ambiguous(
            [(item.ref.ref_id, item.ref, item.outcome) for item in ambiguous],
            llm=llm,
            prompts=prompts,
            call_params=call_params,
        )
        llm_calls += adjudication.calls
        resolved: list[_PlannedRef] = []
        for plan in plans:
            ref, outcome, decision = plan.ref, plan.outcome, plan.decision
            if decision.action != "llm_required":
                resolved.append(plan)
                continue
            verdict = adjudication.verdicts.get(ref.ref_id)
            if verdict is None:
                reason = (
                    "ontology_json_invalid"
                    if adjudication.error_code == "llm_output_invalid"
                    else "ontology_llm_failed"
                )
                failed = decide_resolution(
                    ref,
                    outcome,
                    auto_threshold=auto_threshold,
                    floor=floor,
                    llm_failed=reason == "ontology_llm_failed",
                    llm_verdict=None if reason == "ontology_llm_failed" else "not_a_verdict",
                )
                resolved.append(replace(plan, decision=failed))
                continue
            resolved.append(
                replace(
                    plan,
                    decision=decide_resolution(
                        ref,
                        outcome,
                        auto_threshold=auto_threshold,
                        floor=floor,
                        llm_verdict=verdict,
                        promote_after=promote_after,
                    ),
                )
            )
        plans = resolved
        if adjudication.error_code == "llm_output_invalid":
            reasons.append("ontology_json_invalid")
        elif adjudication.error_code is not None:
            reasons.append("ontology_llm_failed")

    # ---- 落库（live 写注册表与别名；shadow 只写候选行） ----
    ref_payloads: list[dict[str, Any]] = []
    for plan in plans:
        ref, outcome, decision, row = plan.ref, plan.outcome, plan.decision, plan.row
        self_canonical, self_registry_id = plan.self_canonical, plan.self_registry_id
        if decision.hard_filtered and row is not None:
            # 精确 tombstone：**不建不升级**，只 `tombstone_hits+1`（Q3b 第一档）
            row.tombstone_hits = int(row.tombstone_hits or 0) + 1
            row.last_run_id = run_id
            counts["tombstoned"] += 1
            if int(row.tombstone_hits) >= TOMBSTONE_REOBSERVED_HITS:
                findings.append(
                    finding_for_reason(
                        "ontology_tombstone_reobserved",
                        kind=ref.kind,
                        observed_name=ref.observed_name,
                        owner_name=ref.owner_key,
                        confidence=0.0,
                        detail={"tombstone_hits": int(row.tombstone_hits)},
                    )
                )
            db.flush()
            ref_payloads.append(_ref_payload(ref, decision, self_canonical=self_canonical))
            continue
        ontology_row = _upsert_candidate(
            db, tenant_id=tenant_id, observed=ref, run_id=run_id, existing=row
        )
        ontology_row.normalized_name = ref.normalized
        ontology_row.last_run_id = run_id
        if ontology_row.first_run_id is None:
            ontology_row.first_run_id = run_id
        ontology_row.observation_count = plan.prior_observations
        evidence = list(ontology_row.evidence or [])
        sources = {
            str(item.get("source_kind") or "")
            for item in evidence
            if isinstance(item, Mapping)
        }
        sources.add(ref.source_kind)
        sources.discard("")
        ontology_row.distinct_source_count = max(len(sources), 1)
        ontology_row.evidence = (evidence + [_evidence_entry(ref)])[-20:]
        ontology_row.confidence = round(float(decision.confidence or 0.0), 6)
        ontology_row.confidence_gap = decision.confidence_gap
        ontology_row.basis = decision.basis if decision.basis in ONTOLOGY_BASES else "partial"
        ontology_row.recall_components = {
            name: round(float(value), 6)
            for name, value in (outcome.best.components if outcome.best else ())
        }
        ontology_row.recall_candidates = [
            dict(item) for item in decision.candidates
        ] or [hit.to_payload() for hit in outcome.hits]
        ontology_row.confidence_version = ONTOLOGY_FORMULA_VERSION
        ontology_row.source_kind = (
            ref.source_kind if ref.source_kind in ONTOLOGY_SOURCE_KINDS else "rule_import"
        )
        ontology_row.source_ref = ref.source_ref

        action = decision.action
        if action == "matched_existing" and decision.canonical:
            ontology_row.status = "matched_existing"
            ontology_row.matched_canonical = decision.canonical
            ontology_row.matched_registry_id = decision.registry_id
            counts["auto_matched"] += 1
            if write_enabled:
                if ref.kind == "field":
                    # 字段别名写在**归属文档类型**的 field_aliases（不是 canonical 字段名索引）
                    registry_row = _owner_document_type(registry, ref)
                else:
                    registry_row = registry.rows.get((ref.kind, decision.canonical))
                if registry_row is not None:
                    apply_alias_mutation(
                        db,
                        row=registry_row,
                        kind=ref.kind,
                        additions=((str(ref.observed_name), decision.canonical),),
                        origin="resolver_auto",
                        resolver_type="system",
                        authorized=decision.authorized_alias,
                    )
                    ontology_row.alias_written = True
                    ontology_row.promoted_alias = str(ref.observed_name)
                    counts["alias_writes"] += 1
                else:
                    # 归属行缺失（字段找不到 owner）：只记候选行，**显式计数**绝不静默
                    counts["alias_write_skipped"] += 1
                    ontology_row.rationale = {
                        **dict(ontology_row.rationale or {}),
                        "alias_write_skipped": "owner_row_missing",
                    }
                    logger.warning(
                        "本体自动匹配未写别名（归属注册行缺失）: kind=%s owner=%s observed=%s",
                        ref.kind,
                        ref.owner_key,
                        ref.observed_name,
                    )
        elif action in ("provisional_active", "active"):
            ontology_row.status = action
            # 同一概念的再次观察（不同写法但 fold 相同）⇒ 记下它已落地的规范名
            ontology_row.matched_canonical = self_canonical
            ontology_row.matched_registry_id = self_registry_id
            if write_enabled:
                if ref.kind == "field":
                    # 新字段：追加到归属文档类型的 key_fields（只增不删、幂等去重）
                    owner_row = _owner_document_type(registry, ref)
                    if owner_row is not None:
                        appended = append_key_fields(db, row=owner_row, names=[ref.observed_name])
                        if appended:
                            counts["field_writes"] += len(appended)
                            ontology_row.rationale = {
                                **dict(ontology_row.rationale or {}),
                                "key_fields_appended": appended,
                            }
                else:
                    created = _ensure_registry_row(
                        db, tenant_id=tenant_id, observed=ref, registry=registry
                    )
                    if (
                        created is not None
                        and (ref.kind, created.name) not in registry.rows
                        and (ref.kind, fold_name(created.name)) not in registry.rows_by_fold
                    ):
                        registry.rows[(ref.kind, created.name)] = created
                        registry.rows_by_fold[(ref.kind, fold_name(created.name))] = created
                        if ref.kind == "doc_type":
                            registry.document_types_by_fold.setdefault(
                                fold_name(created.name), created
                            )
                        counts["registry_writes"] += 1
            if action == "active":
                counts["promoted"] += 1
            else:
                counts["provisional"] += 1
        elif action == "rejected_tombstone":
            ontology_row.status = "rejected_tombstone"
            ontology_row.tombstone_hits = int(ontology_row.tombstone_hits or 0) + 1
            ontology_row.rationale = {
                **dict(ontology_row.rationale or {}),
                "rejected": True,
                "canonical": decision.canonical,
                "formula_version": ONTOLOGY_FORMULA_VERSION,
            }
            counts["tombstoned"] += 1
            if ontology_row.tombstone_hits >= TOMBSTONE_REOBSERVED_HITS:
                findings.append(
                    finding_for_reason(
                        "ontology_tombstone_reobserved",
                        kind=ref.kind,
                        observed_name=ref.observed_name,
                        owner_name=ref.owner_key,
                        confidence=0.0,
                        detail={"tombstone_hits": int(ontology_row.tombstone_hits)},
                    )
                )
        elif action == "escalated_collision" and decision.reason_code == "ontology_alias_conflict":
            counts["alias_conflicts"] += 1
            ontology_row.status = "escalated_collision"
            ontology_row.collision_count = int(ontology_row.collision_count or 0) + 1
            ontology_row.escalated_at = datetime.now(timezone.utc).replace(tzinfo=None)
            counts["escalated"] += 1
            if decision.finding:
                findings.append(dict(decision.finding))
        elif action == "escalated_collision":
            ontology_row.status = "escalated_collision"
            ontology_row.collision_count = int(ontology_row.collision_count or 0) + 1
            ontology_row.escalated_at = datetime.now(timezone.utc).replace(tzinfo=None)
            counts["escalated"] += 1
            if decision.finding:
                findings.append(dict(decision.finding))
        else:  # pragma: no cover - 状态机不产生别的动作
            ontology_row.status = "observed"
        if ref.deterministic and ontology_row.status in PROVISIONAL_STATUSES + ("active",):
            counts["usage_risk"] += 1
        db.flush()
        ref_payloads.append(_ref_payload(ref, decision, self_canonical=self_canonical))

    payload_refs = ref_payloads[:MAX_REFS_IN_PAYLOAD]
    return OntologyBatchOutcome(
        mode=str(mode),
        refs_total=refs_total,
        auto_matched=counts["auto_matched"],
        provisional=counts["provisional"],
        promoted=counts["promoted"],
        escalated=counts["escalated"],
        tombstoned=counts["tombstoned"],
        unnamed=counts["unnamed"],
        conflicts=counts["alias_conflicts"],
        llm_calls=llm_calls,
        incomplete=incomplete,
        incomplete_reasons=tuple(dict.fromkeys(reasons)),
        usage_risk_refs=counts["usage_risk"],
        registry_writes=counts["registry_writes"],
        alias_writes=counts["alias_writes"],
        field_writes=counts["field_writes"],
        alias_write_skipped=counts["alias_write_skipped"],
        findings_written=0 if not write_enabled else len(findings),
        refs=tuple(payload_refs),
        refs_truncated=len(ref_payloads) > len(payload_refs),
        findings=tuple(dict(item) for item in findings),
    )


# ============================================================================
# C2-⑩ 撤销 / 反悔（三条路径全走 Resolution）
# ============================================================================


def undo_alias_mutation(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    ontology_row: Any,
    rationale: Mapping[str, Any] | None = None,
    resolver_type: str = "human",
    resolver_id: str | None = None,
) -> dict[str, Any]:
    """撤销一次自动匹配：删别名（**删除一律放行**）并把候选打回 provisional。"""

    kind = str(ontology_row.kind)
    alias = str(ontology_row.promoted_alias or ontology_row.observed_name or "")
    canonical = str(ontology_row.matched_canonical or "")
    removed: list[str] = []
    registry_row = None
    if canonical or kind == "field":
        # D8：field 候选的 ``matched_canonical`` 是**字段名**（不是注册表行的 name），
        # 旧实现按它查 ``DocumentType`` ⇒ 恒 None ⇒ ``removed=[]``（别名没删、UI 显示已撤销）。
        # 字段别名写在**归属文档类型**的 ``field_aliases`` ⇒ 定位 owner 行（与 reject 分支同口径）。
        # 撤销路径按 ``active_only=False`` 定位：删除一律放行，只要行还在就得把别名收干净。
        if kind == "field":
            registry_row = _find_registry_row(
                db,
                tenant_id=tenant_id,
                kind="doc_type",
                canonical=str(ontology_row.owner_name or ""),
                active_only=False,
            )
        else:
            registry_row = _find_registry_row(
                db,
                tenant_id=tenant_id,
                kind=kind,
                canonical=canonical,
                active_only=False,
            )
    if registry_row is not None and alias:
        result = apply_alias_mutation(
            db,
            row=registry_row,
            kind=kind,
            removals=(alias,),
            origin="resolution",
            resolution_id=ontology_row.resolution_id or ontology_row.id,
            resolver_type=resolver_type,
            authorized=(),
        )
        removed = list(result["removed"])
    ontology_row.status = "provisional_active"
    ontology_row.alias_written = False
    ontology_row.promoted_alias = None
    ontology_row.resolution_action = "undo"
    ontology_row.resolver_type = resolver_type
    ontology_row.resolver_id = resolver_id
    ontology_row.resolved_at = datetime.now(timezone.utc).replace(tzinfo=None)
    ontology_row.rationale = {
        **dict(ontology_row.rationale or {}),
        "undo": dict(rationale or {}),
    }
    db.flush()
    return {"removed": removed, "status": ontology_row.status, "alias": alias}


#: 人能对本体候选做的动作（Q4c；人工**只**提供 Resolution，服务生成数据变更）。
#: E6.3 由"三动作"扩到**五动作**：新增 ``new_provisional``（作为新概念 provisional）与
#: ``request_sample``（请求补样例，**零知识资产写入**）。``undo`` 仍是**已裁决**候选的退出路径。
ONTOLOGY_RESOLUTION_ACTIONS: tuple[str, ...] = (
    "undo",
    "provide_term",
    "new_provisional",
    "reject",
    "request_sample",
)

#: 可**撤销**的候选状态（``undo`` 的合法前置；其余状态一律 ``ontology_nothing_to_undo``）。
UNDOABLE_STATUSES: tuple[str, ...] = (
    "matched_existing",
    "merged",
    "new",
    "rejected_tombstone",
)

#: 仍需人工裁决、且**还没有任何结论**的状态（收件箱里能看到的那两种）。
PENDING_RESOLUTION_STATUSES: tuple[str, ...] = ("observed", "escalated_collision")

#: 已按观测自动沉淀（provisional / active）：人仍可改指或否决，但"作为新概念 provisional"
#: 对它们没有意义（已经是 provisional/active）。
SETTLED_RESOLUTION_STATUSES: tuple[str, ...] = ("provisional_active", "active")


def resolution_actions_for(status: Any) -> tuple[str, ...]:
    """该候选状态下**合法且可达**的人工动作闭集（纯函数；Q8 前端按钮逐字取此值）。

    判据只有一条：**读侧状态决定退出路径**——已裁决的候选只能 ``undo``（收件箱里看不到，
    因为已裁决的 ref 不再是待决策项），未裁决的候选只能提供结论。``active``（观测充分已晋升）
    不给 ``undo``：没有人工裁决可撤，但人仍可 ``provide_term`` 改指或 ``reject`` 否决。
    """

    value = str(status or "").strip()
    if value in UNDOABLE_STATUSES:
        return ("undo",)
    if value in PENDING_RESOLUTION_STATUSES:
        return ("provide_term", "new_provisional", "reject", "request_sample")
    if value in SETTLED_RESOLUTION_STATUSES:
        return ("provide_term", "reject", "request_sample")
    return ()


def recommended_canonical_for(row: Any) -> str | None:
    """服务端算出的**推荐规范名**（Q8：前端不自选 top1）。

    取 ``recall_candidates`` 里得分最高且带 ``canonical`` 的那条（召回清单已按分排序，
    这里只做"取第一条有规范名的"，**不再算分**）；没有可用候选 ⇒ ``None``（不编造）。
    """

    best: tuple[float, str] | None = None
    for item in list(getattr(row, "recall_candidates", None) or []):
        if not isinstance(item, Mapping):
            continue
        canonical = str(item.get("canonical") or "").strip()
        if not canonical:
            continue
        try:
            score = float(item.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        if best is None or score > best[0]:
            best = (score, canonical)
    return None if best is None else best[1]


def _find_registry_row(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    kind: str,
    canonical: str,
    active_only: bool = True,
) -> Any:
    """按 ``(tenant, name)`` 定位注册行。

    ``active_only=True``（默认，D4 修复）：**只认 ``status='active'``** —— 人工
    ``provide_term`` 的合并目标是"将来的执行依据"，把 ref 并进 ``pending_review`` /
    ``rejected`` 概念等于把知识写进不可用目标（发布门也会因此拒绝放行）。
    ``active_only=False``：仅供**回收已写别名**（删除一律放行）时定位持有别名的行。
    """

    from sqlalchemy import select

    from ..models import CheckIntent, DocumentType

    model = DocumentType if kind in ("doc_type", "field") else CheckIntent
    stmt = select(model).where(model.tenant_id == tenant_id, model.name == canonical)
    if active_only:
        stmt = stmt.where(model.status == "active")
    return db.execute(stmt).scalars().first()


def open_resolution_receipt(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    observed: "ObservedRef",
    run_id: uuid.UUID | None = None,
) -> Any:
    """打开（或复用）一条**人工裁决收据**候选行（D1 修复 + R6 裁决）。

    人工动作（check_intent 合并 / 字段绑定冲突裁决）都要一条"收据行"落 Resolution 身份。
    旧实现无条件 ``INSERT`` ⇒ 一旦该 ref **已被编译器观测过**（唯一约束
    ``uq_ontology_candidates_ref`` 上已有行），合并就撞唯一键 ⇒ ``IntegrityError`` ⇒ 500，
    而"合并已被观测过的检查项"**正是本页要治的场景**。

    新实现三步：先按唯一键 SELECT（幂等主路径）→ 没有才 INSERT → 并发撞键
    （``IntegrityError``）回滚到 SAVEPOINT 后**重查返回既有行**。
    **不引入新表 / 新列 / 锁**；同一 ref 永远只有一行收据。
    """

    from sqlalchemy import select
    from sqlalchemy.exc import IntegrityError

    from ..models import OntologyCandidate

    def _load() -> Any:
        return (
            db.execute(
                select(OntologyCandidate).where(
                    OntologyCandidate.tenant_id == tenant_id,
                    OntologyCandidate.kind == observed.kind,
                    OntologyCandidate.owner_name == observed.owner_key,
                    OntologyCandidate.normalized_name == observed.normalized,
                )
            )
            .scalars()
            .first()
        )

    existing = _load()
    if existing is not None:
        return existing
    try:
        with db.begin_nested():
            return _upsert_candidate(
                db, tenant_id=tenant_id, observed=observed, run_id=run_id, existing=None
            )
    except IntegrityError:
        row = _load()
        if row is None:  # pragma: no cover - 唯一键冲突后必然能查到那一行
            raise
        return row


def _open_ontology_finding(db: Any, *, tenant_id: uuid.UUID, ontology_row: Any) -> Any:
    """该候选对应的**待决策** Finding（``escalated`` / ``open``；只查不改）。"""

    from sqlalchemy import select

    from ..models import RuleFinding

    if ontology_row.last_run_id is None:
        return None
    target_ref = target_ref_for(
        str(ontology_row.kind), ontology_row.observed_name, ontology_row.owner_name
    )
    return (
        db.execute(
            select(RuleFinding)
            .where(
                RuleFinding.tenant_id == tenant_id,
                RuleFinding.run_id == ontology_row.last_run_id,
                RuleFinding.target_kind == "ontology",
                RuleFinding.target_ref == target_ref,
                RuleFinding.status.in_(("open", "escalated", "auto_repairing")),
            )
            .order_by(RuleFinding.created_at)
        )
        .scalars()
        .first()
    )


def apply_resolution(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    ontology_row: Any,
    action: str,
    canonical: str | None = None,
    reason: str = "",
    resolver_type: str = "human",
    resolver_id: str | None = None,
    actor_user_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """人工裁决入口（Q4c/Q8）：``undo`` / ``provide_term`` / ``reject``。

    - ``undo``：撤销自动匹配（删别名，删除一律放行）或反悔负知识 ⇒ 候选回 ``provisional_active``；
    - ``provide_term``：给出规范名 ⇒ 写别名（``origin="resolution"`` + 收据）后 ``merged``；
      不给规范名 ⇒ 按观察到的叫法建新概念 ⇒ ``new``；
    - ``reject``：撤掉已写别名 + 记 tombstone ⇒ ``rejected_tombstone``（防同类再升级）。

    有对应 ``escalated`` Finding 时同步走 E1.2 的 ``resolve_finding``（写 FindingResolution、
    CAS Finding 状态、解除 blocking）；没有 Finding 的自动匹配/负知识用候选行自身作收据。
    **人只提供裁决，数据变更一律由本模块生成。**
    """

    normalized = str(action or "").strip()
    if normalized not in ONTOLOGY_RESOLUTION_ACTIONS:
        raise _lifecycle_validation_error(
            f"未知的本体裁决动作 {normalized!r}（只允许 {list(ONTOLOGY_RESOLUTION_ACTIONS)}）",
            code="ontology_resolution_action_unknown",
            details={"action": normalized},
        )
    summary = str(reason or "").strip() or f"ontology {normalized}"
    rationale = {"summary": summary[:240], "decided_by": resolver_id or resolver_type}
    receipt_id = ontology_row.resolution_id or ontology_row.id
    changed: dict[str, Any] = {"action": normalized, "status": ontology_row.status}

    if normalized == "undo":
        if str(ontology_row.status) in ("matched_existing", "merged", "new"):
            changed.update(
                undo_alias_mutation(
                    db,
                    tenant_id=tenant_id,
                    ontology_row=ontology_row,
                    rationale=rationale,
                    resolver_type=resolver_type,
                    resolver_id=resolver_id,
                )
            )
        elif str(ontology_row.status) == "rejected_tombstone":
            changed.update(
                undo_tombstone(
                    db,
                    tenant_id=tenant_id,
                    ontology_row=ontology_row,
                    rationale=rationale,
                    resolver_type=resolver_type,
                    resolver_id=resolver_id,
                )
            )
        else:
            raise _lifecycle_validation_error(
                f"候选处于 {ontology_row.status}，无可撤销的裁决"
                "（未裁决的候选请走 provide_term / new_provisional / reject / request_sample）",
                code="ontology_nothing_to_undo",
                details={"status": str(ontology_row.status)},
            )
        ontology_row.resolution_action = "undo"
        ontology_row.resolver_type = resolver_type
        ontology_row.resolver_id = resolver_id
        db.flush()
        changed["status"] = ontology_row.status
        return changed

    if normalized == "reject":
        removed: list[str] = []
        if ontology_row.alias_written and ontology_row.promoted_alias:
            # 已写出的别名必须回收（删除一律放行）：字段找 owner、其余找命中概念。
            # 这里用 ``active_only=False``：概念可能已被停用，但别名仍挂在行上，撤销要收干净。
            if str(ontology_row.kind) == "field":
                row = _find_registry_row(
                    db,
                    tenant_id=tenant_id,
                    kind="doc_type",
                    canonical=str(ontology_row.owner_name),
                    active_only=False,
                )
            else:
                row = _find_registry_row(
                    db,
                    tenant_id=tenant_id,
                    kind=str(ontology_row.kind),
                    canonical=str(ontology_row.matched_canonical or ""),
                    active_only=False,
                )
            if row is not None:
                result = apply_alias_mutation(
                    db,
                    row=row,
                    kind=str(ontology_row.kind),
                    removals=(str(ontology_row.promoted_alias),),
                    origin="resolution",
                    resolution_id=receipt_id,
                    resolver_type=resolver_type,
                )
                removed = list(result["removed"])
            ontology_row.alias_written = False
            ontology_row.promoted_alias = None
        ontology_row.status = "rejected_tombstone"
        ontology_row.tombstone_hits = max(1, int(ontology_row.tombstone_hits or 0))
        ontology_row.resolution_action = "reject"
        ontology_row.resolver_type = resolver_type
        ontology_row.resolver_id = resolver_id
        ontology_row.resolved_at = datetime.now(timezone.utc).replace(tzinfo=None)
        ontology_row.rationale = {
            **dict(ontology_row.rationale or {}),
            "rejected": True,
            "reason": summary[:240],
        }
        db.flush()
        changed.update({"removed": removed, "status": ontology_row.status})
        resolve_linked_finding(
            db,
            tenant_id=tenant_id,
            ontology_row=ontology_row,
            action="reject",
            rationale=rationale,
            resolver_type=resolver_type,
            resolver_id=resolver_id,
            actor_user_id=actor_user_id,
        )
        changed["resolution_id"] = (
            str(ontology_row.resolution_id) if ontology_row.resolution_id else None
        )
        return changed

    if normalized == "request_sample":
        # ④ 请求补样例（Q3）：**零知识资产写入**——只记 JSONB 事实与计数，``status`` 不变
        # （候选仍在收件箱，如实表示"仍待裁决"），**不动 Finding**（联动 Finding 保持 escalated）。
        previous = dict(ontology_row.rationale or {})
        count = int(previous.get("sample_request_count") or 0) + 1
        ontology_row.rationale = {
            **previous,
            "sample_request": {
                "summary": summary[:240],
                "requested_by": resolver_id or resolver_type,
                "requested_at": datetime.now(timezone.utc)
                .replace(tzinfo=None)
                .isoformat(),
                "count": count,
                "status_at_request": str(ontology_row.status),
            },
            "sample_request_count": count,
        }
        ontology_row.resolution_action = "request_sample"
        ontology_row.resolver_type = resolver_type
        ontology_row.resolver_id = resolver_id
        db.flush()
        changed.update({"status": ontology_row.status, "sample_request_count": count})
        changed["resolution_id"] = (
            str(ontology_row.resolution_id) if ontology_row.resolution_id else None
        )
        return changed

    if normalized == "new_provisional":
        # ② 作为新概念 provisional（Q2 裁决）：复用 ``_ensure_registry_row``（live 建档为
        # ``active`` 注册行）+ ``append_key_fields``；候选停 ``provisional_active``（**不阻塞编译**）。
        observed = ObservedRef(
            kind=str(ontology_row.kind),
            observed_name=str(ontology_row.observed_name),
            owner_name=str(ontology_row.owner_name or ""),
            source_kind="human_request",
        )
        created = _new_concept_registry_row(db, tenant_id=tenant_id, observed=observed)
        if created is None and observed.kind == "field":
            owner = _find_registry_row(
                db,
                tenant_id=tenant_id,
                kind="doc_type",
                canonical=str(ontology_row.owner_name or ""),
            )
            if owner is not None:
                appended = append_key_fields(
                    db, row=owner, names=[str(ontology_row.observed_name)]
                )
                created = owner
                if appended:
                    changed["key_fields_appended"] = appended
        ontology_row.status = "provisional_active"
        ontology_row.matched_canonical = str(getattr(created, "name", "") or "") or None
        ontology_row.matched_registry_id = getattr(created, "id", None)
        ontology_row.alias_written = False
        ontology_row.promoted_alias = None
        ontology_row.resolution_action = "new_provisional"
        ontology_row.resolver_type = resolver_type
        ontology_row.resolver_id = resolver_id
        ontology_row.resolved_at = datetime.now(timezone.utc).replace(tzinfo=None)
        ontology_row.rationale = {
            **dict(ontology_row.rationale or {}),
            "new_provisional": summary[:240],
        }
        db.flush()
        resolve_linked_finding(
            db,
            tenant_id=tenant_id,
            ontology_row=ontology_row,
            # Finding 侧动作词表是 E1.1 冻结的七值；"人已给出结论"落在语义最近的
            # ``provide_term``（**不为本体动作新增 Finding 动作**，避免动冻结词表）。
            action="provide_term",
            rationale=rationale,
            resolver_type=resolver_type,
            resolver_id=resolver_id,
            actor_user_id=actor_user_id,
        )
        changed.update({"canonical": ontology_row.matched_canonical, "status": ontology_row.status})
        changed["resolution_id"] = (
            str(ontology_row.resolution_id) if ontology_row.resolution_id else None
        )
        return changed

    # provide_term
    term = str(canonical or "").strip()
    if term:
        row = _find_registry_row(db, tenant_id=tenant_id, kind=str(ontology_row.kind), canonical=term)
        if row is None and ontology_row.kind == "field":
            row = _find_registry_row(
                db, tenant_id=tenant_id, kind="doc_type", canonical=str(ontology_row.owner_name)
            )
        if row is None:
            raise _lifecycle_validation_error(
                f"规范名 {term!r} 不存在或不是 active 概念（D4：不可用目标不得并入）："
                "请改用既有 active 规范名，或走 new_provisional 建新概念",
                code="ontology_target_unknown",
                details={"canonical": term, "kind": str(ontology_row.kind)},
            )
        additions = ((str(ontology_row.observed_name), term),)
        apply_alias_mutation(
            db,
            row=row,
            kind=str(ontology_row.kind),
            additions=additions,
            origin="resolution",
            resolution_id=receipt_id,
            resolver_type=resolver_type,
            authorized=additions,
        )
        ontology_row.status = "merged"
        ontology_row.matched_canonical = term
        ontology_row.matched_registry_id = getattr(row, "id", None)
        ontology_row.alias_written = True
        ontology_row.promoted_alias = str(ontology_row.observed_name)
        changed.update({"canonical": term, "status": ontology_row.status})
    else:
        created = _new_concept_registry_row(
            db,
            tenant_id=tenant_id,
            observed=ObservedRef(
                kind=str(ontology_row.kind),
                observed_name=str(ontology_row.observed_name),
                owner_name=str(ontology_row.owner_name or ""),
                source_kind="human_request",
            ),
        )
        if created is None and ontology_row.kind == "field":
            owner = _find_registry_row(
                db, tenant_id=tenant_id, kind="doc_type", canonical=str(ontology_row.owner_name)
            )
            if owner is not None:
                append_key_fields(db, row=owner, names=[str(ontology_row.observed_name)])
                created = owner
        ontology_row.status = "new"
        ontology_row.matched_canonical = (
            str(getattr(created, "name", "") or "") or str(ontology_row.observed_name)
        )
        ontology_row.matched_registry_id = getattr(created, "id", None)
        changed.update({"canonical": ontology_row.matched_canonical, "status": ontology_row.status})
    ontology_row.resolution_action = "provide_term"
    ontology_row.resolver_type = resolver_type
    ontology_row.resolver_id = resolver_id
    ontology_row.resolved_at = datetime.now(timezone.utc).replace(tzinfo=None)
    ontology_row.rationale = {
        **dict(ontology_row.rationale or {}),
        "provided_term": summary[:240],
    }
    db.flush()
    resolve_linked_finding(
        db,
        tenant_id=tenant_id,
        ontology_row=ontology_row,
        action="provide_term",
        rationale=rationale,
        resolver_type=resolver_type,
        resolver_id=resolver_id,
        actor_user_id=actor_user_id,
    )
    changed["resolution_id"] = (
        str(ontology_row.resolution_id) if ontology_row.resolution_id else None
    )
    return changed


def resolve_linked_finding(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    ontology_row: Any,
    action: str,
    rationale: Mapping[str, Any],
    resolver_type: str,
    resolver_id: str | None,
    actor_user_id: uuid.UUID | None,
) -> None:
    """把裁决同步到对应的 escalated Finding（E1.2 ``resolve_finding``；找不到就跳过）。

    E6.3 复审后**公开**：字段绑定冲突裁决（``field_binding_service.resolve_binding_conflict``）
    复用同一行候选做收据时，也必须把同身份的 escalated Finding 收掉——否则 ① 收件箱里
    同一条冲突仍需人**再判一次**，与"同一类修正第二次不再需要人"直接冲突。
    """

    finding = _open_ontology_finding(db, tenant_id=tenant_id, ontology_row=ontology_row)
    if finding is None:
        return
    from .rule_lifecycle_service import resolve_finding

    result = resolve_finding(
        db,
        tenant_id=tenant_id,
        finding_id=finding.id,
        action=action,
        rationale={"summary": str(rationale.get("summary") or "ontology resolution")[:240]},
        resolver_type=resolver_type,
        resolver_id=resolver_id or "ontology-resolver",
        actor_user_id=actor_user_id,
    )
    ontology_row.resolution_id = result.resolution_id
    db.flush()


def undo_tombstone(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    ontology_row: Any,
    rationale: Mapping[str, Any] | None = None,
    resolver_type: str = "human",
    resolver_id: str | None = None,
) -> dict[str, Any]:
    """反悔一条负知识：同 ref 可重新走 provisional（负知识不删除，只解除状态）。"""

    ontology_row.status = "provisional_active"
    ontology_row.resolution_action = "undo"
    ontology_row.resolver_type = resolver_type
    ontology_row.resolver_id = resolver_id
    ontology_row.resolved_at = datetime.now(timezone.utc).replace(tzinfo=None)
    ontology_row.rationale = {
        **dict(ontology_row.rationale or {}),
        "tombstone_reverted": dict(rationale or {}),
    }
    db.flush()
    return {
        "status": ontology_row.status,
        "tombstone_hits": int(ontology_row.tombstone_hits or 0),
    }


# ============================================================================
# C2-⑪ 发布门（E2.7 接线）与 E2.5 的 ontology_gap 消费
# ============================================================================


def _ast_refs(ast: Mapping[str, Any] | None) -> list[tuple[str, str]]:
    """从 canonical AST 里提取 ``(object_type, field)`` 对（含证据需求）。"""

    out: list[tuple[str, str]] = []
    if not isinstance(ast, Mapping):
        return out
    for key in ("subject", "object"):
        side = ast.get(key)
        if not isinstance(side, Mapping):
            continue
        object_type = str(side.get("object_type") or side.get("doc_type") or "").strip()
        field_name = str(side.get("field") or "").strip()
        if object_type:
            out.append((object_type, field_name))
    for need in ast.get("evidence_requirements") or ():
        if not isinstance(need, Mapping):
            continue
        object_type = str(need.get("object_type") or need.get("doc_type") or "").strip()
        field_name = str(need.get("field") or "").strip()
        if object_type:
            out.append((object_type, field_name))
    return out


def ast_object_refs(ast: Mapping[str, Any] | None) -> list[tuple[str, str]]:
    """公开入口：canonical AST → ``[(object_type, field), ...]``（E2.3 编排侧共用）。"""

    return _ast_refs(ast)


def ontology_gap_neighborhood(
    db: Any, *, tenant_id: uuid.UUID, run_id: uuid.UUID
) -> tuple[tuple[str, str], ...]:
    """只读消费 E2.5 的 ``impact.ontology_gap``：取两侧 ``(object_type, field)`` 作邻域输入。

    **绝不修改 E2.5 的 Finding**（只 SELECT），也不新建任何别名 / 关键词表。
    """

    from sqlalchemy import select

    from ..models import RuleFinding

    rows = db.execute(
        select(RuleFinding).where(
            RuleFinding.tenant_id == tenant_id,
            RuleFinding.run_id == run_id,
            RuleFinding.impact["ontology_gap"].astext == "true",
        )
    ).scalars()
    pairs: list[tuple[str, str]] = []
    for row in rows:
        impact = dict(row.impact or {})
        for key in ("left", "right"):
            side = impact.get(key)
            if isinstance(side, Mapping):
                object_type = str(side.get("object_type") or "").strip()
                field_name = str(side.get("field") or "").strip()
                if object_type:
                    pairs.append((object_type, field_name))
    return tuple(dict.fromkeys(pairs))


def _registry_target_of(row: Any) -> tuple[str, str]:
    """已裁决候选的注册目标 ``(查表 kind, 目标名)``（发布门"目标可用性"判据的输入）。

    - ``field`` 候选的落点是**归属文档类型的 ``field_aliases``** ⇒ 目标是 owner 文档类型；
    - 其余取 ``matched_canonical``（自动匹配 / ``provide_term`` / ``new_provisional`` 写入的
      规范名），缺省回退到 ``observed_name``（``provisional_active`` / ``active`` 是"自身即概念"，
      注册行在 live 档由 ``_ensure_registry_row`` 按观察名建为 ``active``）。
    """

    kind = str(getattr(row, "kind", "") or "")
    if kind == "field":
        return "doc_type", str(getattr(row, "owner_name", "") or "")
    if kind not in ("doc_type", "check_intent"):
        return "", ""
    return kind, str(getattr(row, "matched_canonical", "") or getattr(row, "observed_name", "") or "")


def _active_registry_folds(db: Any, *, tenant_id: uuid.UUID, kind: str) -> set[str]:
    """该 ``kind`` 下**存在且 active** 的注册行名集合（fold 后比较）。

    概念身份全仓按 :func:`fold_name` 归一（``_load_registry`` 的 ``rows_by_fold``、
    ``_owner_document_type`` 都是 fold 口径）⇒ 可用性判据必须同口径，否则"大小写/全半角/
    标点差异"会被误判成"目标不可用"（那正是发布门最不该有的假阳）。
    """

    from sqlalchemy import select

    from ..models import CheckIntent, DocumentType

    if kind not in ("doc_type", "check_intent"):
        return set()
    model = DocumentType if kind == "doc_type" else CheckIntent
    rows = db.execute(
        select(model.name).where(model.tenant_id == tenant_id, model.status == "active")
    ).scalars()
    return {fold_name(item) for item in rows if str(item or "").strip()}


def ontology_publish_blockers_for_run(
    db: Any,
    *,
    tenant_id: uuid.UUID,
    run_id: uuid.UUID,
    candidate_revision_ids: Iterable[uuid.UUID] | None = None,
) -> tuple[dict[str, Any], ...]:
    """发布门输入（E2.7 接线）：本 run 观察到的 ref 里哪些**不能**作为高风险执行依据。

    ① ref 状态 ∉ ``RESOLVED_STATUSES`` ⇒ ``ontology_ref_unresolved``。
       **D2 修复**：``merged`` / ``new``（人工裁决的结论）与 ``matched_existing`` 一样算**已解决**，
       否则"合并为推荐概念"对流水线完全无效（人工做完仍然阻塞发布，违背红线 2 的闭环沉淀）。
       但 ``observed``（自动登记、**未裁决**）**绝不放行**；``escalated_collision`` 单独成码。
    ①b **目标可用性**（D4 同口径）：已裁决 ref 的注册目标不存在 / 非 ``active`` ⇒ 同样
       ``ontology_ref_unresolved``（"目标不可用不得放行"；``active_only`` 的 provide_term 也据此）。
    ② provisional 且该 ref 出现在**叶子确定性候选**的 subject/object/evidence field ⇒
       ``ontology_ref_provisional_deterministic``（"高风险执行" = 确定性引擎执行）；
    ③ ``escalated_collision`` **一律阻塞发布**。
    """

    from sqlalchemy import select

    from ..models import CandidateRuleRevision, OntologyCandidate

    candidates = list(
        db.execute(
            select(OntologyCandidate).where(
                OntologyCandidate.tenant_id == tenant_id,
                OntologyCandidate.last_run_id == run_id,
            )
        ).scalars()
    )
    deterministic: set[tuple[str, str, str]] = set()
    revision_stmt = select(CandidateRuleRevision).where(
            CandidateRuleRevision.tenant_id == tenant_id,
            CandidateRuleRevision.run_id == run_id,
        )
    if candidate_revision_ids is not None:
        revision_stmt = revision_stmt.where(
            CandidateRuleRevision.id.in_(tuple(candidate_revision_ids))
        )
    revisions = db.execute(revision_stmt).scalars()
    for revision in revisions:
        for object_type, field_name in _ast_refs(revision.canonical_ast):
            deterministic.add(("doc_type", "", fold_name(object_type)))
            if field_name:
                deterministic.add(("field", fold_name(object_type), fold_name(field_name)))
    # ---- 已裁决 ref 的注册目标可用性（每 kind 一次查表，零 N+1） ----
    target_of: dict[uuid.UUID, tuple[str, str]] = {}
    wanted: set[str] = set()
    for row in candidates:
        if row.status not in RESOLVED_STATUSES:
            continue
        kind, name = _registry_target_of(row)
        target_of[row.id] = (kind, name)
        if kind:
            wanted.add(kind)
    available = {
        kind: _active_registry_folds(db, tenant_id=tenant_id, kind=kind) for kind in wanted
    }
    blockers: list[dict[str, Any]] = []
    for row in candidates:
        row_ref = (
            "field",
            fold_name(row.owner_name),
            fold_name(row.observed_name),
        ) if row.kind == "field" else (
            row.kind,
            "",
            fold_name(row.observed_name),
        )
        # 可用子集发布只检查 enabled 叶子实际引用的本体；坏候选已经 disabled，
        # 其本体问题保留在 Finding/候选账本里，但不能继续阻塞其它候选。
        if candidate_revision_ids is not None and row_ref not in deterministic:
            continue
        if row.status in ("escalated_collision",):
            blockers.append(
                {
                    "code": PUBLISH_BLOCKER_ESCALATED,
                    "kind": row.kind,
                    "owner": row.owner_name,
                    "ref": row.observed_name,
                    "status": row.status,
                    "candidate_id": str(row.id),
                }
            )
            continue
        if row.status not in RESOLVED_STATUSES:
            blockers.append(
                {
                    "code": PUBLISH_BLOCKER_REF_UNRESOLVED,
                    "kind": row.kind,
                    "owner": row.owner_name,
                    "ref": row.observed_name,
                    "status": row.status,
                    "candidate_id": str(row.id),
                }
            )
            continue
        kind, name = target_of.get(row.id, ("", ""))
        if not name or fold_name(name) not in available.get(kind, set()):
            blockers.append(
                {
                    "code": PUBLISH_BLOCKER_REF_UNRESOLVED,
                    "kind": row.kind,
                    "owner": row.owner_name,
                    "ref": row.observed_name,
                    "status": row.status,
                    "candidate_id": str(row.id),
                    "target": name or None,
                    "target_unavailable": True,
                }
            )
            continue
        if row.status != "provisional_active":
            continue
        key = (
            "field",
            fold_name(row.owner_name),
            fold_name(row.observed_name),
        )
        as_type = ("doc_type", "", fold_name(row.observed_name))
        if key in deterministic or as_type in deterministic:
            blockers.append(
                {
                    "code": PUBLISH_BLOCKER_PROVISIONAL_DETERMINISTIC,
                    "kind": row.kind,
                    "owner": row.owner_name,
                    "ref": row.observed_name,
                    "status": row.status,
                    "candidate_id": str(row.id),
                }
            )
    return tuple(blockers)


__all__ = [
    "ALIAS_ASSIGNMENT_ALLOWED_FILES",
    "ALIAS_SOURCE_UNKNOWN",
    "AUDIT_ACTION_ALIAS_MUTATION",
    "AUTO_MATCH_MIN_GAP",
    "AliasParityReport",
    "DISTINCT_SOURCES_REQUIRED",
    "FINDING_REASON_PATTERN",
    "FROZEN_ALIAS_SCALE",
    "LEGACY_ALIAS_ORIGIN",
    "LEGACY_ALIAS_SEED_PATH",
    "LEGACY_ALIAS_SEED_SCHEMA",
    "MAX_ONTOLOGY_REFS",
    "MAX_REFS_IN_PAYLOAD",
    "MIN_FULL_DIMENSIONS",
    "ONTOLOGY_BASES",
    "ONTOLOGY_DIMENSIONS",
    "ONTOLOGY_FINDING_MAP",
    "ONTOLOGY_FINDING_TYPES",
    "ONTOLOGY_FORMULA_VERSION",
    "ONTOLOGY_ORIGINS",
    "ONTOLOGY_VERDICTS",
    "ONTOLOGY_WEIGHTS",
    "PARTIAL_BASIS_CAP",
    "PROVISIONAL_STATUSES",
    "PUBLISH_BLOCKER_ESCALATED",
    "PUBLISH_BLOCKER_PROVISIONAL_DETERMINISTIC",
    "PUBLISH_BLOCKER_REF_UNRESOLVED",
    "PENDING_RESOLUTION_STATUSES",
    "SETTLED_RESOLUTION_STATUSES",
    "RESOLVED_STATUSES",
    "UNDOABLE_STATUSES",
    "TOMBSTONE_FAMILY_FACTOR",
    "TOMBSTONE_FAMILY_SIMILARITY",
    "TOMBSTONE_REOBSERVED_HITS",
    "WEAK_SOURCE_CAP",
    "WEAK_SOURCE_KINDS",
    "ObservedRef",
    "OntologyView",
    "OntologyAdjudication",
    "OntologyBatchOutcome",
    "OntologyVerdictSpec",
    "RecallHit",
    "RecallOutcome",
    "RecallTarget",
    "ResolutionDecision",
    "Tombstone",
    "adjudicate_ambiguous",
    "alias_scale",
    "apply_alias_mutation",
    "apply_legacy_seed_aliases",
    "append_key_fields",
    "apply_resolution",
    "ast_object_refs",
    "audit_alias_mutation",
    "backfill_legacy_alias_registry",
    "cluster_key_for",
    "context_score",
    "decide_resolution",
    "description_score",
    "dice_coefficient",
    "discriminator_for",
    "edit_similarity",
    "finding_for_reason",
    "fold_name",
    "alias_table_digest",
    "frozen_alias_scale_violations",
    "legacy_alias_seed",
    "name_score",
    "neighborhood_score",
    "ontology_gap_neighborhood",
    "ontology_publish_blockers_for_run",
    "open_resolution_receipt",
    "pedigree_score",
    "recall_ontology",
    "recommended_canonical_for",
    "registry_parity_report",
    "registry_view",
    "resolution_actions_for",
    "resolve_linked_finding",
    "resolve_observations",
    "scan_alias_assignment_violations",
    "scan_router_schema_violations",
    "target_ref_for",
    "undo_alias_mutation",
    "undo_tombstone",
]
