# -*- coding: utf-8 -*-
"""Task E2.5 / C1：语义去重与冲突候选检索的**纯库**契约测试（零 DB、零 LLM、零网络）。

**独立脚本入口**：:

    backend/.venv/bin/python tests/test_rule_semantic_dedup.py

``tests/conftest.py`` 在缺 ``TEST_DATABASE_URL`` 时会 ``pytest.exit(2)``；直接跑本文件不会
加载 conftest，因此本文件顶部先调 ``tests/db_safety.bind_test_database()``（**早于任何
``app.*`` 导入**）再注入 ``sys.path``，保证两种入口行为一致、且绝不误连开发库。

覆盖（计划 §10 的 C1 清单）：键规范化 / 通配 / aggregate 折叠 / 条件签名无序 /
scope 标签不作为唯一分组键 / 跨 scope 成候选 / 未限定 vs 具体对象成候选 / rules_unindexed /
配对去重与稳定排序 / 预算与桶溢出的结构化上报 / 亚二次增长 / 粗排只对候选调用 /
黄金集三集合召回 100% / 确定性 duplicate·threshold_conflict·overlap / 四值闭集 /
未知裁决 ⇒ undecided / 映射表全兜底 / proposal+impact 形状 / 纯层无物理合并（源码扫描）/
pair 渲染有界 / 配对指纹与顺序无关。
"""

from __future__ import annotations

import os
import sys
import traceback
from pathlib import Path
from typing import Any, Callable, Mapping

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
_GOLDEN_DIR = _TEST_DIR / "golden"
_RULE_IR_DIR = _TEST_DIR / "rule_ir"
for _candidate in (str(_BACKEND_DIR), str(_TEST_DIR), str(_GOLDEN_DIR), str(_RULE_IR_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

#: 独立脚本入口：必须在任何 ``app.*`` 导入之前把 DATABASE_URL 指向 *_test 库。
if not os.environ.get("DATABASE_URL"):
    from db_safety import bind_test_database  # noqa: E402

    bind_test_database()

import pytest  # noqa: E402

import rule_ir_world as irw  # noqa: E402
from app.rule_ir.canonicalize import canonical_json  # noqa: E402
from app.services import rule_dedup_v2 as dedup  # noqa: E402
from app.services import rule_semantic_index as index_mod  # noqa: E402

MODULES = (
    Path(index_mod.__file__),
    Path(dedup.__file__),
)

IMPACT_FIELDS: tuple[str, ...] = (
    "affected_candidate_ids",
    "affected_rule_keys",
    "risk_level",
    "bulkable",
    "reversible",
    "batch_scope",
    "detection_layer",
    "decided_by",
    "cross_scope",
    "shared_keys",
    "scope_delta",
    "source_refs_union",
    "evidence_requirement_delta",
    "ontology_gap",
    "manual_touch_saved",
)


# ============================================================================
# 领域中立 AST 夹具（只在测试里出现业务词；生产模块零业务字面量）
# ============================================================================


def ast(
    *,
    atomic_id: str,
    statement: str = "alpha limit",
    subject: Mapping[str, Any] | None = None,
    obj: Mapping[str, Any] | None = None,
    obligation: str = "compare",
    operator: str = "le",
    condition: Any = (),
    exceptions: Any = (),
    group_kind: str | None = None,
    group_id: str | None = None,
    quantifier: str = "one",
    unit: str | None = None,
    currency: str | None = None,
    evidence: Any = (),
    aggregate: str | None = None,
    tolerance: Any = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": "2.0",
        "statement": statement,
        "subject": dict(subject or {"object_type": "alpha_record", "field": "alpha_amount"}),
        "object": dict(obj or {"object_type": "beta_record", "field": "beta_amount"}),
        "obligation": obligation,
        "operator": operator,
        "condition": list(condition),
        "exceptions": list(exceptions),
        "quantifier": quantifier,
        "evidence_requirements": list(evidence),
        "atomic_id": atomic_id,
        "source_refs": [{"source": "src.alpha", "block": "b1", "text_sha256": "a" * 64}],
    }
    if group_kind is not None:
        payload["group_kind"] = group_kind
    if group_id is not None:
        payload["group_id"] = group_id
    if unit is not None:
        payload["unit"] = unit
    if currency is not None:
        payload["currency"] = currency
    if aggregate is not None:
        payload["aggregate"] = aggregate
    if tolerance is not None:
        payload["tolerance"] = tolerance
    return payload


def golden_pairs() -> dict[str, list[list[str]]]:
    return irw.golden_dedup_expectations()


def golden_index() -> index_mod.SemanticIndex:
    atomics = irw.golden_atomics()
    return index_mod.build_index(
        {str(atomic["atomic_id"]): irw.golden_ast(atomic) for _, atomic in atomics}
    )


def pair_of(index: index_mod.SemanticIndex, left: str, right: str) -> index_mod.CandidatePair:
    key = tuple(sorted((left, right)))
    for pair in index.pairs:
        if (pair.left, pair.right) == key:
            return pair
    raise AssertionError(f"候选对缺失：{key}")


def ast_map() -> dict[str, Any]:
    return {
        str(atomic["atomic_id"]): irw.golden_ast(atomic) for _, atomic in irw.golden_atomics()
    }


# ============================================================================
# 键规范化
# ============================================================================


def test_keys_normalize_case_and_fold_doc_type_alias() -> None:
    """``doc_type`` 折叠为 ``object_type``；ot/field/unit/currency 一律 strip+lower。"""
    legacy = ast(
        atomic_id="a1",
        subject={"doc_type": "Alpha_Record", "field": " Alpha_Amount "},
        obj={"doc_type": "BETA_RECORD", "field": "Beta_Amount", "unit": "KG", "currency": "CNY"},
    )
    canonical = ast(
        atomic_id="a2",
        subject={"object_type": "alpha_record", "field": "alpha_amount"},
        obj={"object_type": "beta_record", "field": "beta_amount", "unit": "kg", "currency": "CNY"},
    )
    # ``signature`` 是 E2.1 自己的规范形态（E2.1 明确不把 doc_type 改写成 object_type），
    # 因此这里只对账**身份键**；身份位的 doc_type 折叠由本模块完成。
    assert index_mod.index_keys(legacy)[1:] == index_mod.index_keys(canonical)[1:]
    keys = index_mod.index_keys(legacy)
    assert "side_field|subject|alpha_record|alpha_amount" in keys
    assert "cross_side_field|beta_record|beta_amount" in keys
    assert "object_type|alpha_record" in keys and "object_type|beta_record" in keys
    assert "operator_object_type|le|alpha_record" in keys
    # 大小写与空白不得留下第二份键
    assert not any("Alpha" in key or " " in key for key in keys)


def test_empty_field_uses_wildcard_and_side_key_requires_identity() -> None:
    """空 field → ``*``；主客侧完全没有身份信息（无 ot 也无 field）时不产侧键。"""
    one = ast(atomic_id="a1", subject={"object_type": "alpha_record"}, obj={"literal": 30})
    keys = index_mod.index_keys(one)
    assert "side_field|subject|alpha_record|*" in keys
    assert "cross_side_field|alpha_record|*" in keys
    # object 侧只有 literal：不得产出 `*|*` 这种无区分度的侧键
    assert not any(key.startswith("side_field|object|*|*") for key in keys)
    assert not any(key.startswith("cross_side_field|*|*") for key in keys)


def test_aggregate_folds_into_operator_key() -> None:
    """有 ``aggregate`` 时算子键为 ``{aggregate}_{operator}``（计数与逐值判定不同键）。"""
    counted = ast(
        atomic_id="a1",
        subject={"object_type": "alpha_record", "field": "docs", "aggregate": "count"},
        operator="ge",
        aggregate="count",
    )
    plain = ast(atomic_id="a2", operator="ge")
    assert "operator_object_type|count_ge|alpha_record" in index_mod.index_keys(counted)
    assert "operator_object_type|ge|alpha_record" in index_mod.index_keys(plain)
    assert index_mod.index_keys(counted) != index_mod.index_keys(plain)


def test_clause_signature_is_order_insensitive_and_skips_empty() -> None:
    """条件/例外文本按 alnum-lower 归一后成**无序**集合签名；空集不产键。"""
    side = {"object_type": "alpha_record", "field": "alpha_amount"}
    first = ast(
        atomic_id="a1",
        subject=side,
        obj=side,
        condition=[{"text": "Alpha 已签署"}, {"text": "beta 已提交"}],
        exceptions=[{"text": "gamma 除外"}],
    )
    second = ast(
        atomic_id="a2",
        subject=side,
        obj=side,
        condition=[{"text": "BETA 已提交"}, {"text": "alpha已签署"}],
        exceptions=[{"text": "GAMMA  除外"}],
    )
    assert index_mod.clause_signature(first) == index_mod.clause_signature(second)
    assert f"clause|{index_mod.clause_signature(first)}" in index_mod.index_keys(first)
    # 空集哨兵只用于签名比较，**不产键**（否则会退化成全表桶 → 二次配对）
    assert index_mod.clause_signature(ast(atomic_id="a3")) == index_mod.EMPTY_SET_SENTINEL
    assert not any(
        key.startswith("clause|") for key in index_mod.index_keys(ast(atomic_id="a4"))
    )


def test_typical_rule_gets_every_layer_slot() -> None:
    """§3：7 层对**典型规则**必须都实际生效（强层不得把弱层挤出键预算）。"""

    typical = ast(
        atomic_id="a1",
        subject={"object_type": "alpha_record", "field": "alpha_amount"},
        obj={"object_type": "beta_record", "field": "beta_amount", "literal": 30},
        condition=[{"text": "alpha signed"}],
    )
    keys = index_mod.index_keys(typical)
    layers = {key.split("|", 1)[0] for key in keys}
    assert layers == set(index_mod.LAYERS), sorted(set(index_mod.LAYERS) - layers)
    assert len(keys) <= index_mod.MAX_KEYS_PER_RULE
    assert len(set(keys)) == len(keys)
    # 两侧对象 + 条件 + 证据的规则同样覆盖 7 层
    rich = ast(
        atomic_id="a2",
        subject={"object_type": "alpha_record", "field": "alpha_amount"},
        obj={"object_type": "beta_record", "field": "beta_amount", "literal": 30},
        condition=[{"text": "alpha signed"}],
        evidence=[
            {"need_id": "need.x1", "object_type": "gamma_record", "field": "gamma_field"},
            {"need_id": "need.x2", "object_type": "delta_record", "field": "delta_field"},
        ],
    )
    assert {key.split("|", 1)[0] for key in index_mod.index_keys(rich)} == set(
        index_mod.LAYERS
    )


def test_key_cap_is_reported_per_layer_not_silent() -> None:
    """键预算用尽时，被丢掉的**层**必须结构化上报（绝不静默丢层）。"""

    rule = ast(
        atomic_id="a1",
        evidence=[
            {"need_id": f"need.x{i}", "object_type": f"gamma_{i}", "field": f"f{i}"}
            for i in range(8)
        ],
    )
    keys = index_mod.index_keys(rule)
    assert len(keys) == index_mod.MAX_KEYS_PER_RULE
    assert keys[0].startswith("signature|")
    _, dropped = index_mod.select_keys(index_mod.raw_keys(rule))
    # 8 个证据对象类型 ⇒ object_type / operator_object_type 层的多余键装不下
    assert "object_type" in dropped and "operator_object_type" in dropped
    index = index_mod.build_index({"a1": rule})
    payload = index.to_payload()
    assert payload["dropped_layers"]["object_type"] == 1
    assert payload["dropped_layers"]["operator_object_type"] == 1
    # 层覆盖仍然优先：有键的层各有至少一个键（本规则无条件、无字面量 ⇒ 这两层无键）
    assert {key.split("|", 1)[0] for key in keys} == set(index_mod.LAYERS) - {
        "clause",
        "literal_set",
    }


# ============================================================================
# 候选生成：通道与去重
# ============================================================================


def test_scope_labels_never_used_as_index_key() -> None:
    """scope 标签不进键：同一 (object_type, field) 的两条规则即使 scope 不相交也成候选。"""
    left = ast(atomic_id="a1", subject={"object_type": "alpha_record", "field": "alpha_amount"})
    right = ast(atomic_id="a2", subject={"object_type": "alpha_record", "field": "alpha_amount"})
    left["scope"] = {"doc_types": ["alpha_doc"]}
    right["scope"] = {"doc_types": ["omega_doc"]}
    index = index_mod.build_index({"a1": left, "a2": right})
    assert [(pair.left, pair.right) for pair in index.pairs] == [("a1", "a2")]
    assert not any("alpha_doc" in key or "omega_doc" in key for key in index.keys_of("a1"))


def test_cross_scope_and_unscoped_pairs_are_candidates() -> None:
    """跨 scope（doc_types 不相交）与"未限定 vs 具体对象"都必须成为候选。"""
    concrete = ast(
        atomic_id="a1", subject={"object_type": "alpha_record", "field": "alpha_amount"}
    )
    unscoped = ast(atomic_id="a2", subject={"object_type": "alpha_record"})
    index = index_mod.build_index({"a1": concrete, "a2": unscoped})
    pair = pair_of(index, "a1", "a2")
    assert "object_type|alpha_record" in pair.shared_keys
    assert pair.layers  # 层名进 layers
    assert all(layer in index_mod.LAYERS for layer in pair.layers)


def test_pairs_are_deduped_and_stably_sorted() -> None:
    """同一对可被多层命中：全局去重、refs 升序、结果稳定。"""
    left = ast(
        atomic_id="a1",
        subject={"object_type": "alpha_record", "field": "alpha_amount"},
        obj={"object_type": "beta_record", "field": "beta_amount", "literal": 30},
    )
    right = ast(
        atomic_id="a2",
        subject={"object_type": "alpha_record", "field": "alpha_amount"},
        obj={"object_type": "beta_record", "field": "beta_amount", "literal": 45},
    )
    forward = index_mod.build_index({"a1": left, "a2": right})
    backward = index_mod.build_index({"a2": right, "a1": left})
    assert [pair.pair_id for pair in forward.pairs] == [pair.pair_id for pair in backward.pairs]
    pair = forward.pairs[0]
    assert (pair.left, pair.right) == ("a1", "a2")
    assert len(pair.layers) >= 2 and len(set(pair.layers)) == len(pair.layers)
    assert pair.shared_keys == tuple(sorted(pair.shared_keys))
    assert pair.pair_id == "a1|a2"
    assert pair.layer_priority == min(index_mod.LAYER_PRIORITY[layer] for layer in pair.layers)


def test_rules_without_any_key_are_reported_not_dropped() -> None:
    """无键规则（连 subject 都没有）必须显式上报并计入 incomplete，绝不静默丢弃。"""
    broken = {"schema_version": "2.0", "statement": "no identity"}
    index = index_mod.build_index({"a1": broken, "a2": ast(atomic_id="a2")})
    assert index.rules_unindexed == ("a1",)
    assert "dedup_rules_unindexed" in index.incomplete_reasons
    assert index.incomplete is True
    # 黄金集恒无无键规则（Q3：subject 是 E2.1 必填）
    assert golden_index().rules_unindexed == ()
    assert golden_index().incomplete is False


def test_pair_budget_is_reported_never_silently_truncated() -> None:
    """预算封顶必须结构化上报（truncated_layers + incomplete），绝不只留一句 warning。"""
    rules = {
        f"a{i}": ast(
            atomic_id=f"a{i}",
            subject={"object_type": "alpha_record", "field": f"field_{i}"},
            obj={"object_type": "alpha_record", "field": f"field_{i}", "literal": i},
        )
        for i in range(12)
    }
    index = index_mod.build_index(rules, max_pairs=3)
    assert len(index.pairs) == 3
    assert "pair_budget" in index.truncated_layers
    assert "dedup_pair_budget_exhausted" in index.incomplete_reasons
    assert index.incomplete is True
    payload = index.to_payload()
    assert payload["pairs_total"] == 3
    assert payload["pairs_truncated"] is True
    assert payload["truncated_layers"] == ["pair_budget"]
    # 未超限时不报 incomplete
    assert index_mod.build_index(rules, max_pairs=500).incomplete is False


def test_bucket_overflow_is_reported_and_capped() -> None:
    """桶度超限先切次级键；仍超限则截断并上报 bucket_overflow + incomplete。"""
    # 5 条规则共享同一个 object_type，且没有任何次级键区分（同 field、同算子、同字面量）
    rules = {
        f"a{i}": ast(
            atomic_id=f"a{i}",
            subject={"object_type": "alpha_record", "field": "alpha_amount"},
            obj={"object_type": "alpha_record", "field": "alpha_amount", "literal": 30},
        )
        for i in range(5)
    }
    # ① 切不动（全同键）+ 收集预算放不下整桶 ⇒ 截断 + BucketOverflow（含精确丢失对数）
    index = index_mod.build_index(
        rules, max_bucket_rules=3, max_pairs=1000, collection_cap=4
    )
    assert index.bucket_overflow, "桶度超限且装不下时必须上报"
    overflow = index.bucket_overflow[0]
    assert overflow.degree == 5 and overflow.kept == 3
    assert overflow.dropped_pairs == 10 - 3, "丢失对数必须精确"
    assert "dedup_bucket_overflow" in index.incomplete_reasons
    payload = index.to_payload()
    assert set(payload["bucket_overflow"][0]) == {
        "key",
        "degree",
        "kept",
        "dropped_layer",
        "dropped_pairs",
    }
    assert payload["bucket_overflow"][0]["dropped_pairs"] == 7

    # ② 可切分 + 剩余预算不足 ⇒ 子桶内 + 子桶之间的对都记账（BucketSplit）
    splittable = {
        f"b{i}": ast(
            atomic_id=f"b{i}",
            subject={"object_type": "alpha_record", "field": f"field_{i}"},
            obj={"object_type": "alpha_record", "field": f"field_{i}", "literal": i},
        )
        for i in range(5)
    }
    split = index_mod.build_index(
        splittable, max_bucket_rules=3, max_pairs=1000, collection_cap=4
    )
    assert split.bucket_overflow == ()
    assert split.bucket_split and split.bucket_split[0].dropped_pairs == 10 - 4
    assert split.bucket_split[0].singleton_groups > 0
    assert "dedup_bucket_split_loss" in split.incomplete_reasons
    # 汇总账目 == 逐桶账目之和（两个爆桶各丢 6 对）
    assert split.to_payload()["bucket_split_dropped_pairs"] == sum(
        item.dropped_pairs for item in split.bucket_split
    )

    # ③ 装得下整桶 ⇒ 不切分、不截断、零损失、不算 incomplete
    lossless = index_mod.build_index(splittable, max_bucket_rules=3, max_pairs=1000)
    assert lossless.bucket_overflow == () and lossless.bucket_split == ()
    assert lossless.pairs_total == 10 and lossless.incomplete is False


def test_candidate_pairs_grow_sub_quadratically() -> None:
    """桶度有界时 ``pairs(n)`` 随 n 线性（键度 2 的链式语料：每对邻居共享一个对象类型）。"""

    def chain(n: int) -> index_mod.SemanticIndex:
        rules = {
            f"a{i}": ast(
                atomic_id=f"a{i}",
                subject={"object_type": f"alpha_{i // 2}", "field": f"field_{i}"},
                obj={"object_type": f"alpha_{i // 2}", "field": f"field_{i}", "literal": i},
            )
            for i in range(n)
        }
        return index_mod.build_index(rules)

    def unbounded(n: int) -> index_mod.SemanticIndex:
        rules = {
            f"a{i}": ast(
                atomic_id=f"a{i}",
                subject={"object_type": f"alpha_{i // 2}", "field": f"field_{i}"},
                obj={"object_type": f"alpha_{i // 2}", "field": f"field_{i}", "literal": i},
            )
            for i in range(n)
        }
        return index_mod.build_index(rules, max_pairs=10**6)

    small, medium, large = unbounded(100), unbounded(200), unbounded(2000)
    counts = [len(small.pairs), len(medium.pairs), len(large.pairs)]
    assert counts == sorted(counts)
    assert counts[1] < 20 * max(1, counts[0])
    assert counts[2] < 20 * max(1, counts[1])
    assert counts[1] < (200 * 199 // 2) // 10
    assert counts[1] == 100 and counts[2] == 1000  # 每个对象类型桶恰 2 条 ⇒ O(n)
def test_bucket_degree_never_causes_a_silent_cliff() -> None:
    """审查阻塞 2：桶度跨过 ``MAX_BUCKET_RULES`` 时**不得**静默掉到 0 对。

    n=200 → 19900 对；n=201 → 20100 对（整桶对数仍装得进收集预算 ⇒ 整桶配对），
    两者连续且都 ``incomplete=False``；真正装不下时必须有精确 ``dropped_pairs`` 账目。
    """

    def corpus(n: int, *, field: str | None = None) -> dict[str, Any]:
        # field 给定 ⇒ 连 literal 也固定：这才让**所有**次级键都切不动（走截断路径）
        return {
            f"a{i}": ast(
                atomic_id=f"a{i}",
                subject={"object_type": "omega_record", "field": field or f"field_{i}"},
                obj={
                    "object_type": "omega_record",
                    "field": field or f"field_{i}",
                    "literal": 7 if field else i,
                },
            )
            for i in range(n)
        }

    small = index_mod.build_index(corpus(200), max_pairs=10**6)
    large = index_mod.build_index(corpus(201), max_pairs=10**6)
    assert small.pairs_total == 200 * 199 // 2 == 19900
    assert large.pairs_total == 201 * 200 // 2 == 20100, "n=201 不得掉到 0 对"
    assert small.incomplete is False and large.incomplete is False
    assert large.bucket_split == () or all(
        item.dropped_pairs == 0 for item in large.bucket_split
    )

    # 桶内对数超过**收集预算**：必须给出精确的 dropped_pairs 账目 + incomplete
    capped = index_mod.build_index(corpus(2000), max_pairs=10**6)
    assert capped.pairs_total == index_mod.HARD_MAX_COLLECTED_PAIRS
    assert capped.collection_capped is True
    assert capped.bucket_split, "切分必须留结构化事实"
    dropped = sum(item.dropped_pairs for item in capped.bucket_split)
    total_pairs = 2000 * 1999 // 2
    assert dropped > 0 and dropped <= 2 * total_pairs
    assert "dedup_bucket_split_loss" in capped.incomplete_reasons
    assert "dedup_collection_capped" in capped.incomplete_reasons
    payload = capped.to_payload()
    assert payload["bucket_split"][0]["dropped_pairs"] > 0
    assert payload["bucket_split_singletons"] > 0
    assert payload["collection_capped"] is True
    # 单桶全同（次级键切不动）⇒ 走截断 + BucketOverflow（含精确丢失对数）
    capped_overflow = index_mod.build_index(corpus(2000, field="same_field"), max_pairs=10**6)
    assert capped_overflow.bucket_overflow
    assert capped_overflow.bucket_overflow[0].dropped_pairs > 0
    assert "dedup_bucket_overflow" in capped_overflow.incomplete_reasons
    assert capped_overflow.pairs_generated <= index_mod.HARD_MAX_COLLECTED_PAIRS


def test_coarse_score_runs_exactly_once_per_generated_candidate_pair() -> None:
    """词面粗排**只**在"生成出来的候选对"上调用（真实语料，不是 1 对玩具）。

    口径：``coarse_calls == pairs_generated``（生成侧，预算封顶**之前**）——
    排序要靠分数，所以每个生成出来的对都必须打分；**非候选对一次都不许调用**。
    """

    scored: list[tuple[str, str]] = []

    def scorer(left: Mapping[str, Any], right: Mapping[str, Any]) -> float:
        scored.append((str(left.get("atomic_id")), str(right.get("atomic_id"))))
        return index_mod.coarse_score(left, right)

    rules = {
        f"a{i}": ast(
            atomic_id=f"a{i}",
            subject={"object_type": "alpha_record", "field": "alpha_amount"},
            obj={"object_type": "alpha_record", "field": "alpha_amount", "literal": i},
        )
        for i in range(150)
    }
    # 150 条同 (对象, 字段) 的规则：对象类型桶爆掉 → 必须切分/整桶配对
    index = index_mod.build_index(rules, max_pairs=600, scorer=scorer)
    assert len(index.pairs) == 600
    assert index.pairs_generated > len(index.pairs), "预算封顶必须真的发生"
    assert index.coarse_calls == index.pairs_generated == len(scored)
    assert len(set(scored)) == len(scored), "同一对不得重复打分"
    allowed = {(pair.left, pair.right) for pair in index.pairs}
    assert allowed <= set(scored)
    # 每个被打分的对必须真的共享至少一个倒排键（非候选对一次都不许调用）
    for left, right in scored:
        assert set(index.keys_of(left)) & set(index.keys_of(right)), (left, right)
    assert 0.0 <= index.pairs[0].coarse_score <= 1.0


def test_isolated_rule_is_never_scored() -> None:
    """没有任何共享键的规则不出现在候选里，也不进粗排。"""

    calls: list[tuple[str, str]] = []

    def scorer(left: Mapping[str, Any], right: Mapping[str, Any]) -> float:
        calls.append((str(left.get("atomic_id")), str(right.get("atomic_id"))))
        return index_mod.coarse_score(left, right)

    shared = {"object_type": "alpha_record", "field": "f1"}
    other = {"object_type": "zeta_record", "field": "f9"}
    rules = {
        "a1": ast(atomic_id="a1", subject=shared, obj=shared),
        "a2": ast(atomic_id="a2", subject=shared, obj=shared),
        "a3": ast(atomic_id="a3", subject=other, obj=other),
    }
    index = index_mod.build_index(rules, scorer=scorer)
    assert len(index.pairs) == 1
    assert index.coarse_calls == 1
    assert calls == [("a1", "a2")]


def test_plan_pages_is_stable_and_never_splits_a_pair() -> None:
    rules = {
        f"a{i}": ast(
            atomic_id=f"a{i}",
            subject={"object_type": f"alpha_{i // 2}", "field": f"field_{i // 2}"},
            obj={"object_type": f"alpha_{i // 2}", "field": f"field_{i // 2}", "literal": i // 2},
        )
        for i in range(10)
    }
    pairs = index_mod.build_index(rules).pairs
    pages = index_mod.plan_pages(pairs, 2)
    assert [len(page) for page in pages] == [2, 2, 1]
    flattened = [pair.pair_id for page in pages for pair in page]
    assert flattened == [pair.pair_id for pair in pairs]
    assert len(set(flattened)) == len(flattened)
    assert index_mod.plan_pages((), 4) == ()


def test_plan_pages_respects_render_budget_and_never_drops_a_pair() -> None:
    """渲染预算决定页大小：**页面里的每一对都必须真的出现在提示词里**（否则=漏项）。"""
    rules = {
        f"a{i}": ast(
            atomic_id=f"a{i}",
            statement="alpha " * 40 + f"variant {i}",
            subject={"object_type": "alpha_record", "field": "alpha_amount"},
            obj={"object_type": "alpha_record", "field": "alpha_amount", "literal": i},
        )
        for i in range(9)
    }
    index = index_mod.build_index(rules)
    assert len(index.pairs) > 4
    fingerprints = {ref: f"fp{index}" for index, ref in enumerate(sorted(rules))}
    budget = 260
    pages = index_mod.plan_pages(
        index.pairs,
        40,
        max_chars=budget,
        render=lambda pair: dedup.render_pair(
            pair, asts=rules, fingerprints=fingerprints, max_chars=budget
        ),
    )
    assert len(pages) > 1, "预算下必须切页"
    for page in pages:
        text = dedup.render_pairs(
            list(page), asts=rules, fingerprints=fingerprints, max_chars=budget
        )
        for pair in page:
            assert pair.pair_id in text, "页面内的对被静默丢掉了"
    flattened = [pair.pair_id for page in pages for pair in page]
    assert flattened == [pair.pair_id for pair in index.pairs]


# ============================================================================
# 黄金集：三集合召回 100%
# ============================================================================


def test_golden_dedup_recall_is_total() -> None:
    """§9.1：duplicate ∪ conflict ∪ distinct 的**每一对**都必须出现在候选里。"""
    expectations = golden_pairs()
    assert expectations["duplicate_pairs"] and expectations["distinct_pairs"]
    index = golden_index()
    found = {(pair.left, pair.right) for pair in index.pairs}
    missing: list[tuple[str, str]] = []
    for key in ("duplicate_pairs", "conflict_pairs", "distinct_pairs"):
        for left, right in expectations[key]:
            if tuple(sorted((left, right))) not in found:
                missing.append((left, right))
    assert missing == [], f"黄金集漏检候选对：{missing}"
    assert len(index.pairs) < 60, "20 条规则不应对出全量两两"


def test_golden_duplicate_pair_shares_signature_and_others_do_not() -> None:
    index = golden_index()
    duplicate = golden_pairs()["duplicate_pairs"][0]
    assert index_mod.structural_signature_of(
        ast_map()[duplicate[0]]
    ) == index_mod.structural_signature_of(ast_map()[duplicate[1]])
    for key in ("conflict_pairs", "distinct_pairs"):
        for left, right in golden_pairs()[key]:
            assert index_mod.structural_signature_of(
                ast_map()[left]
            ) != index_mod.structural_signature_of(ast_map()[right])


def test_golden_same_pattern_different_field_is_not_deterministic_duplicate() -> None:
    """§9.2：同句式异字段（condition 文本相同、只有 subject.field 不同）不得判重复。"""
    atoms = ast_map()
    left = atoms["atomic.expense.finance_signature_conditional"]
    right = atoms["atomic.expense.approval_level"]
    index = index_mod.build_index(
        {"atomic.expense.finance_signature_conditional": left, "atomic.expense.approval_level": right}
    )
    pair = pair_of(
        index, "atomic.expense.finance_signature_conditional", "atomic.expense.approval_level"
    )
    assert pair.layers, "同条件文本必须成为候选（否则 distinct 只是没看见）"
    assert dedup.deterministic_outcome(pair, left, right) is None
    assert index_mod.structural_signature_of(left) != index_mod.structural_signature_of(right)


# ============================================================================
# 确定性裁决 + 四值 → 15 值映射
# ============================================================================


def test_deterministic_threshold_conflict_on_golden_pair() -> None:
    atoms = ast_map()
    index = index_mod.build_index(atoms)
    pair = pair_of(index, "atomic.edge.terms_30_a", "atomic.edge.terms_45")
    outcome = dedup.deterministic_outcome(pair, atoms[pair.left], atoms[pair.right])
    assert outcome is not None
    assert outcome.verdict == "conflict"
    assert outcome.reason_code == "threshold_conflict"
    assert outcome.finding_type == "logical_contradiction"
    assert outcome.severity == "error" and outcome.blocking is True
    assert outcome.decided_by == "deterministic"


def test_deterministic_duplicate_is_warning_redundant() -> None:
    atoms = ast_map()
    index = index_mod.build_index(atoms)
    pair = pair_of(index, "atomic.edge.terms_30_a", "atomic.edge.terms_30_b")
    outcome = dedup.deterministic_outcome(pair, atoms[pair.left], atoms[pair.right])
    assert outcome is not None
    assert (outcome.finding_type, outcome.reason_code, outcome.severity, outcome.blocking) == (
        "redundant",
        "duplicate_statement",
        "warning",
        False,
    )


def test_deterministic_overlap_needs_same_literal_set_different_group_kind() -> None:
    left = ast(
        atomic_id="a1",
        obligation="require",
        operator="exists",
        subject={"object_type": "alpha_record", "field": "attached"},
        obj={"literal": ["item_a", "item_b"]},
        group_kind="or",
        group_id="group.alpha.or",
        quantifier="any",
    )
    right = ast(
        atomic_id="a2",
        obligation="require",
        operator="exists",
        subject={"object_type": "alpha_record", "field": "attached"},
        obj={"literal": ["item_a", "item_b"]},
        group_kind="and",
        group_id="group.alpha.and",
        quantifier="all",
    )
    index = index_mod.build_index({"a1": left, "a2": right})
    pair = pair_of(index, "a1", "a2")
    outcome = dedup.deterministic_outcome(pair, left, right)
    assert outcome is not None
    assert (outcome.verdict, outcome.reason_code, outcome.finding_type) == (
        "overlap",
        "threshold_overlap",
        "boundary_overlap",
    )
    assert outcome.severity == "warning" and outcome.blocking is False
    # 字面量集合不同 ⇒ 不得判 overlap（黄金集 distinct 对即此形）
    other = ast(
        atomic_id="a3",
        obligation="require",
        operator="exists",
        subject={"object_type": "alpha_record", "field": "attached"},
        obj={"literal": ["item_c", "item_b"]},
        group_kind="and",
        group_id="group.alpha.and",
        quantifier="all",
    )
    wide = index_mod.build_index({"a1": left, "a2": right, "a3": other})
    assert dedup.deterministic_outcome(pair_of(wide, "a1", "a3"), left, other) is None


def test_verdict_vocabulary_is_closed_and_unknown_becomes_undecided() -> None:
    left = ast(atomic_id="a1")
    right = ast(atomic_id="a2", obj={"object_type": "beta_record", "field": "beta_amount"})
    index = index_mod.build_index({"a1": left, "a2": right})
    pair = index.pairs[0]

    assert dedup.DEDUP_VERDICTS == ("duplicate", "overlap", "conflict", "distinct")
    assert dedup.VERDICT_UNDECIDED not in dedup.DEDUP_VERDICTS

    outcomes, reasons = dedup.normalize_adjudication(
        {"verdicts": [{"pair_id": pair.pair_id, "verdict": "maybe", "reason_code": "x"}]},
        [pair],
    )
    assert reasons == ("dedup_unknown_verdict",)
    assert outcomes[0].verdict == dedup.VERDICT_UNDECIDED
    assert outcomes[0].finding_type == "uncertainty"
    assert outcomes[0].reason_code == "dedup_incomplete"
    assert outcomes[0].blocking is True

    # 缺对 / 失败 / 非法 JSON 一律 undecided + incomplete，绝不冒充 distinct
    for payload, expected in (
        ({"verdicts": []}, "dedup_adjudication_missing_pairs"),
        (None, "dedup_json_invalid"),
        ({"nope": 1}, "dedup_json_invalid"),
    ):
        missing_outcomes, missing_reasons = dedup.normalize_adjudication(payload, [pair])
        assert expected in missing_reasons, (payload, missing_reasons)
        assert missing_outcomes[0].verdict == dedup.VERDICT_UNDECIDED
        assert missing_outcomes[0].verdict != "distinct"


def test_mapping_table_covers_every_slot_and_defaults_unknown_codes() -> None:
    """映射表全兜底：四值 × 细分条件都有行；未知 reason_code 不 KeyError。"""
    left = ast(
        atomic_id="a1",
        subject={"object_type": "alpha_record", "field": "alpha_amount"},
        obj={"object_type": "beta_record", "field": "beta_amount", "literal": 30},
        obligation="require",
        operator="exists",
    )
    right = ast(
        atomic_id="a2",
        subject={"object_type": "alpha_record", "field": "alpha_amount"},
        obj={"object_type": "beta_record", "field": "beta_amount", "literal": 45},
        obligation="prohibit",
        operator="absent",
    )
    index = index_mod.build_index({"a1": left, "a2": right})
    pair = index.pairs[0]

    conflict = dedup.outcome_from_verdict(
        pair, "conflict", left_ast=left, right_ast=right, confidence=0.9
    )
    assert (conflict.finding_type, conflict.reason_code, conflict.blocking) == (
        "logical_contradiction",
        "threshold_conflict",
        True,
    )
    obligation = dedup.outcome_from_verdict(
        pair,
        "conflict",
        left_ast=ast(atomic_id="a1", obligation="require", operator="exists"),
        right_ast=ast(atomic_id="a2", obligation="prohibit", operator="exists"),
        confidence=0.9,
    )
    assert obligation.reason_code == "obligation_conflict"
    semantic = dedup.outcome_from_verdict(
        pair,
        "conflict",
        left_ast=ast(atomic_id="a1"),
        right_ast=ast(atomic_id="a2", subject={"object_type": "gamma_record"}),
        confidence=0.9,
    )
    assert (semantic.finding_type, semantic.reason_code) == ("conflict", "semantic_conflict")
    overlap = dedup.outcome_from_verdict(
        pair, "overlap", left_ast=left, right_ast=right, confidence=0.5
    )
    assert (overlap.finding_type, overlap.reason_code) == ("boundary_overlap", "threshold_overlap")
    duplicate = dedup.outcome_from_verdict(
        pair, "duplicate", left_ast=left, right_ast=right, confidence=0.8
    )
    assert (duplicate.finding_type, duplicate.reason_code) == ("redundant", "duplicate_statement")
    identical = dedup.outcome_from_verdict(
        pair, "duplicate", left_ast=left, right_ast=dict(left), confidence=0.8
    )
    assert (identical.finding_type, identical.severity) == ("duplicate", "info")
    distinct = dedup.outcome_from_verdict(
        pair, "distinct", left_ast=left, right_ast=right, confidence=0.4
    )
    assert distinct.finding_type is None and distinct.blocking is False

    # 未知 reason_code ⇒ 回落该裁决的默认行（绝不 KeyError / 绝不改判）
    unknown = dedup.outcome_from_verdict(
        pair,
        "duplicate",
        left_ast=left,
        right_ast=right,
        confidence=0.8,
        reason_code="some_future_code",
    )
    assert unknown.reason_code == "duplicate_statement"


def test_impact_and_proposal_shape_follow_the_plan() -> None:
    left = ast(
        atomic_id="a1",
        subject={"object_type": "alpha_record", "field": "alpha_amount"},
        obj={"object_type": "beta_record", "field": "beta_amount", "literal": 30},
        condition=[{"text": "alpha present"}],
    )
    right = ast(
        atomic_id="a2",
        subject={"object_type": "alpha_record", "field": "alpha_amount"},
        obj={"object_type": "beta_record", "field": "beta_amount", "literal": 30},
        condition=[{"text": "alpha present"}],
        evidence=[{"need_id": "need.x", "object_type": "gamma_record", "field": "gamma_field"}],
    )
    index = index_mod.build_index({"a1": left, "a2": right})
    pair = index.pairs[0]
    outcome = dedup.deterministic_outcome(pair, left, right)
    assert outcome is not None
    assert set(outcome.impact) >= set(IMPACT_FIELDS)
    assert outcome.impact["detection_layer"] in index_mod.LAYERS
    assert outcome.impact["decided_by"] == "deterministic"
    assert outcome.impact["risk_level"] == "low"  # 结构签名相同
    assert outcome.impact["bulkable"] is True
    assert outcome.impact["affected_rule_keys"] == ["a1", "a2"]
    assert outcome.impact["evidence_requirement_delta"] == 1
    assert outcome.recommended_action == "reject"
    proposal = outcome.proposals[0]
    assert proposal["kind"] == "reject"
    assert proposal["survivor_ref"] in ("a1", "a2")
    assert proposal["target_ref"] != proposal["survivor_ref"]
    plan = proposal["merge_plan"]
    assert set(plan) == {
        "survivor",
        "merged",
        "scope_union",
        "evidence_requirements",
        "conflict_free",
    }
    assert plan["conflict_free"] is True

    # 跨 scope 或证据需求不同 ⇒ high + 不可批量
    cross = dedup.outcome_from_verdict(
        pair, "duplicate", left_ast=left, right_ast=right, confidence=0.9, cross_scope=True
    )
    assert cross.impact["risk_level"] == "high" and cross.impact["bulkable"] is False


def test_pair_identity_is_order_independent() -> None:
    """同一对无论左右顺序，target_ref 与 discriminator 必须一致（取较小指纹）。"""
    first = dedup.pair_identity("bbbb", "aaaa")
    second = dedup.pair_identity("aaaa", "bbbb")
    assert first == second
    target_ref, discriminator = first
    assert target_ref == "aaaa"
    assert discriminator == "aaaa|bbbb"
    assert dedup.cluster_key("threshold_conflict", ("k2", "k1")) == dedup.cluster_key(
        "threshold_conflict", ("k1", "k2")
    )
    assert len(dedup.cluster_key("threshold_conflict", ("k1",))) == 64


def test_render_pairs_is_bounded_and_carries_shared_keys() -> None:
    atoms = ast_map()
    index = index_mod.build_index(atoms)
    pair = pair_of(index, "atomic.edge.terms_30_a", "atomic.edge.terms_45")
    rendered = dedup.render_pairs(
        [pair],
        asts=atoms,
        fingerprints={ref: canonical_json({"ref": ref})[:16] for ref in atoms},
    )
    assert pair.pair_id in rendered
    assert "shared_keys" in rendered and "coarse_score" in rendered
    assert len(rendered) <= dedup.MAX_PAIR_CHARS + 64
    long_pair = index_mod.build_index(
        {
            "x1": {
                "schema_version": "2.0",
                "statement": "alpha " * 900,
                "subject": {"object_type": "alpha_record", "field": "alpha_amount"},
                "object": {"object_type": "alpha_record", "field": "alpha_amount", "literal": 1},
                "obligation": "compare",
                "operator": "le",
                "condition": [],
                "exceptions": [],
                "quantifier": "one",
            },
            "x2": {
                "schema_version": "2.0",
                "statement": "alpha " * 900 + "beta",
                "subject": {"object_type": "alpha_record", "field": "alpha_amount"},
                "object": {"object_type": "alpha_record", "field": "alpha_amount", "literal": 2},
                "obligation": "compare",
                "operator": "le",
                "condition": [],
                "exceptions": [],
                "quantifier": "one",
            },
        }
    ).pairs[0]
    clipped = dedup.render_pair(
        long_pair, asts={"x1": {}, "x2": {}}, fingerprints={"x1": "f1", "x2": "f2"}
    )
    assert long_pair.pair_id in clipped
    assert len(clipped) <= dedup.MAX_PAIR_CHARS + 16
    import json as _json

    payload = _json.loads(rendered)  # 未超长时必须是**合法 JSON**（pair_id 排最前）
    assert payload["pair_id"] == pair.pair_id
    assert set(payload) >= {"pair_id", "left", "right", "shared_keys", "coarse_score"}
    for ref in atoms:
        assert rendered.count(ref) <= 2  # 只送该对的双方


def test_dedup_mode_resolution_is_fail_closed() -> None:
    """旧链路替换随 ``rules.lifecycle_v2_mode``；空/非法/未声明一律 off。"""
    key = dedup.LIFECYCLE_MODE_KEY
    assert dedup.resolve_legacy_dedup_mode(None) == "off"
    assert dedup.resolve_legacy_dedup_mode({}) == "off"
    assert dedup.resolve_legacy_dedup_mode({"flags": {key: "shadow"}}) == "shadow"
    assert dedup.resolve_legacy_dedup_mode({"flags": {key: {"effective": "on"}}}) == "live"
    assert dedup.resolve_legacy_dedup_mode({"flags": {key: "canary"}}) == "live"
    assert dedup.resolve_legacy_dedup_mode({"flags": {key: "nonsense"}}) == "off"
    assert dedup.resolve_legacy_dedup_mode({"kill_switch": True, "flags": {key: "on"}}) == "off"


# ============================================================================
# 源码扫描：纯层不得物理合并 / 不得自建别名表
# ============================================================================


def test_pure_layer_never_merges_or_mutates_state() -> None:
    """Q8/Q10：两个新模块内不得出现 ``delete(`` / ``.status =`` / ``clear_``。"""
    for path in MODULES:
        source = path.read_text(encoding="utf-8")
        for forbidden in ("delete(", ".status =", "clear_"):
            assert forbidden not in source, (path.name, forbidden)
        assert "rule_lifecycle_service" not in source, path.name
        assert "alias" not in source.lower(), path.name


def test_pure_layer_has_no_business_identifiers() -> None:
    identifiers = irw.golden_business_identifiers()
    for path in MODULES:
        source = path.read_text(encoding="utf-8")
        hits = sorted(identifier for identifier in identifiers if identifier in source)
        assert hits == [], (path.name, hits[:5])


# ============================================================================
# 独立脚本入口
# ============================================================================


def _discover(namespace: Mapping[str, Any]) -> list[Callable[[], None]]:
    return [
        value
        for name, value in sorted(namespace.items())
        if name.startswith("test_") and callable(value)
    ]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    passed = failed = skipped = 0
    failures: list[str] = []
    for function in _discover(globals()):
        name = function.__name__
        try:
            function()
        except pytest.skip.Exception as exc:  # type: ignore[attr-defined]
            skipped += 1
            print(f"[SKIP] {name} -> {exc}")
        except Exception as exc:  # noqa: BLE001 - 独立脚本需要打印全部失败
            failed += 1
            failures.append(name)
            print(f"[FAIL] {name} -> {exc}")
            traceback.print_exc()
        else:
            passed += 1
            print(f"[PASS] {name}")
    print(f"[RULE-SEMANTIC-DEDUP] passed={passed} skipped={skipped} failed={failed}")
    if failures:
        print("失败用例: " + ", ".join(failures))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
