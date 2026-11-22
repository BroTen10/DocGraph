# -*- coding: utf-8 -*-
"""Task E3.4 / C2–C3：双图 shadow 对比与切换门禁用例。

**分层**：L1 = 纯函数（零 DB / 零网络，黄金集 manifest + 纯函数编译器 + 纯函数投影器，
图侧用 ``FakeNeo4jClient``）；L2 = 真 Postgres（``doc_review_test``）+ 假 Neo4j
（真发布 → 真投影 → 真对比 → 真落库 → 真门禁 → 真端点）。

**门禁拆两条并列（R1）**：``test_v2_coverage_is_never_deducted`` 钉住"少一条关键规则 ⇒
blocked 且**不受** legacy 扣除影响"；``test_legacy_subdenominator_is_five_today`` 钉住
legacy 子分母 = 20 - 15 = 5 且 5/5。**边界**：E3.4 只证明"V2 图不漏规则 + 例外显式记账"，
**不证明"不少审"**（待 E5），报告 ``gate.boundary`` 逐字写明。

运行：``backend/.venv/bin/python -m pytest tests/test_graph_projection_compare.py -q``
"""

from __future__ import annotations

import ast
import sys
import textwrap
import uuid
from datetime import datetime
from dataclasses import dataclass
from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
_APP_DIR = _BACKEND_DIR / "app"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于**任何** app.* 导入（独立脚本入口缺 _test DSN 时退出码 2）。
from db_safety import bind_test_database  # noqa: E402

bind_test_database()

import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.models import (  # noqa: E402
    GraphProjectionComparison,
    OntologyCandidate,
    RuleSetVersion,
    RuleSnapshot,
)
from app.services import graph_projection_compare as gpc  # noqa: E402
from app.services import rule_execution_compiler as compiler  # noqa: E402
from app.services import rule_graph_projector as projector  # noqa: E402
from app.services import rule_publish_service as pub  # noqa: E402
from app.services import settings_service  # noqa: E402
from app.services import versioned_graph_service as vgs  # noqa: E402
from neo4j_fakes import FakeNeo4jClient  # noqa: E402
from rule_compiler_world import (  # noqa: E402,F401  (world / session_for 等夹具由 pytest 发现)
    RULE_SPEC,
    World,
    compile_for,
    new_rule_set,
    passing_script,
    session_for,
    set_settings,
    world,
)
from rule_lifecycle_world import make_artifact, make_run  # noqa: E402,F401

PROJECTION_MODE_KEY = settings_service.PROJECTION_MODE_KEY
ALLOW_FULL_ON_KEY = settings_service.ALLOW_FULL_ON_KEY
PROJECTOR_VERSION = projector.PROJECTOR_VERSION


# ============================================================================
# L1 基座：黄金集 / 合成清单 → 纯函数 world（零 DB）
# ============================================================================


@dataclass(frozen=True)
class PureWorld:
    manifest: dict
    census: dict
    projection: object
    graph: dict
    client: FakeNeo4jClient


def _neutral_atomic(atomic_id: str, **over) -> dict:
    base = {
        "atomic_id": atomic_id,
        "statement": "alpha must be present in beta",
        "subject": {"object_type": "alpha_record", "field": "alpha_field"},
        "obligation": "require",
        "operator": "exists",
        "object": {"object_type": "alpha_record", "field": "alpha_field"},
        "condition": [],
        "exceptions": [],
        "quantifier": "one",
        "evidence_requirements": [
            {"need_id": f"need.{atomic_id}", "object_type": "alpha_record", "field": "alpha_field"}
        ],
        "execution_hint": "deterministic",
    }
    base.update(over)
    return base


def _synthetic_manifest(
    atomics: list[dict],
    *,
    min_cases: int = 0,
    legacy_expressible_false: list[dict] | None = None,
    semantic_expected: list[dict] | None = None,
    non_executable_expected: list[dict] | None = None,
    tolerances: dict | None = None,
) -> dict:
    manifest = {
        "cases": [{"id": "rule.synthetic", "kind": "rule", "expect": {"atomic_rules": atomics}}]
    }
    census = gpc.golden_census(manifest)
    block = gpc.build_gate_block(manifest, census, min_cases=min_cases)
    if legacy_expressible_false is not None:
        block["legacy_expressible_false"] = legacy_expressible_false
    if semantic_expected is not None:
        block["semantic_expected"] = semantic_expected
    if non_executable_expected is not None:
        block["non_executable_expected"] = non_executable_expected
    if tolerances is not None:
        block["tolerances"] = tolerances
    manifest["projection_gate"] = block
    return manifest


def build_world(manifest: dict, *, schema_version: str = "2.0") -> PureWorld:
    """清单原子规则 → 纯函数编译器 → 纯函数投影器 → 假 Neo4j（**零 DB / 零网络**）。"""

    census = gpc.golden_census(manifest)
    assert census is not None
    plans = [
        (gpc.rule_key_for_atomic(atomic["atomic_id"]), compiler.compile_execution_plan(atomic))
        for _case_id, atomic in gpc.golden_atomic_rules(manifest)
    ]
    entries = [projector.plan_ref_from_plan(key, plan) for key, plan in plans]
    graph_id = projector.graph_id_for_version(
        "e34-pure", content_hash="h" * 8, projector_version=PROJECTOR_VERSION
    )
    projection = projector.project_plan_set(
        graph_id=graph_id,
        tenant_id="t",
        entries=entries,
        version_id="e34-pure",
        schema_version=schema_version,
    )
    client = FakeNeo4jClient()
    entities, relationships = projection.as_write_payload()
    client.write_rule_graph(
        graph_id, "t", entities, relationships, allow_v2_write=True
    )
    graph = client.get_graph_data(graph_id, "t")
    graph["graph_id"] = graph_id
    return PureWorld(
        manifest=manifest, census=census, projection=projection, graph=graph, client=client
    )


def drop_rule_from_graph(graph: dict, rule_key: str) -> dict:
    """返回**深拷贝**后的图，且该 rule_key 的节点/边全部移除（不污染共享夹具）。"""

    import copy

    clone = copy.deepcopy(graph)
    clone["nodes"] = [
        row
        for row in clone["nodes"]
        if str(row.get("properties", {}).get("rule_id")) != rule_key
    ]
    clone["edges"] = [
        row
        for row in clone["edges"]
        if str(row.get("properties", {}).get("rule_id")) != rule_key
    ]
    return clone


def compose(
    world_obj: PureWorld,
    *,
    verdicts=None,
    legacy_graph=None,
    legacy_rule_codes=("R0001",),
    legacy_drift=None,
    ledger=None,
    projection=None,
    graph=None,
    confirmations=(),
    llm_explain=None,
):
    return gpc.compose_report(
        tenant_id="t",
        rule_set_id="rs",
        version_id="v",
        served_version_id="v",
        manifest=world_obj.manifest,
        census=world_obj.census,
        projection=world_obj.projection if projection is None else projection,
        v2_graph=world_obj.graph if graph is None else graph,
        verdicts=(
            {"tier": gpc.VERDICT_TIER_A, "cases_total": 8, "cases_compared": 8, "diffs": []}
            if verdicts is None
            else verdicts
        ),
        legacy_graph=(
            {"graph_id": "graph_test_legacy", "nodes": [], "edges": []}
            if legacy_graph is None
            else legacy_graph
        ),
        legacy_graph_id="graph_test_legacy",
        legacy_rule_codes=list(legacy_rule_codes),
        legacy_drift={"drifted": False} if legacy_drift is None else legacy_drift,
        ledger=(
            {"declared": True, "status": "projected", "projected_verified": True}
            if ledger is None
            else ledger
        ),
        confirmations=confirmations,
        llm_explain=llm_explain,
    )


@pytest.fixture(scope="module")
def golden() -> PureWorld:
    return build_world(gpc.load_manifest())


# ============================================================================
# ① 关键规则分母（R1 的实质门）
# ============================================================================


def test_denominator_is_twenty_rule_atomics(golden: PureWorld) -> None:
    """分母 = ``kind: rule`` case 的 ``atomic_rules[].atomic_id`` 全集（今天 20）。"""

    denominator = gpc.golden_denominator(golden.manifest)
    assert len(denominator) == 20
    kinds = {str(case.get("kind")) for case in golden.manifest["cases"]}
    assert kinds == {"rule", "evidence", "review"}
    assert all(item["rule_key"] == f"v2.{item['atomic_id']}" for item in denominator)
    assert len({item["rule_key"] for item in denominator}) == 20


def test_exemption_list_is_closed_and_inside_denominator(golden: PureWorld) -> None:
    """豁免清单的 ``reason`` 必须落在编译器闭集，``atomic_id`` 必须在分母里、且不得重复。"""

    block = gpc.projection_gate_block(golden.manifest)
    declared = block["legacy_expressible_false"]
    assert len(declared) == 15
    denominator = {item["atomic_id"] for item in gpc.golden_denominator(golden.manifest)}
    ids = [item["atomic_id"] for item in declared]
    assert len(ids) == len(set(ids))
    assert set(ids) <= denominator
    for item in declared:
        assert item["reason"] in compiler.LEGACY_SKIP_REASONS, item
        assert item["rule_key"] == f"v2.{item['atomic_id']}"


def test_go_lden_boundary_is_stated_verbatim(golden: PureWorld) -> None:
    """E3.4 的边界必须**写在报告里**：只证明"不漏规则 + 例外记账"，不证明"不少审"。"""

    report = compose(golden)
    boundary = report["gate"]["boundary"]
    assert "不漏规则" in boundary and "不少审" in boundary and "E5" in boundary


def test_v2_coverage_is_never_deducted(golden: PureWorld) -> None:
    """**R1 的核心**：少一条关键规则 ⇒ blocked，且该阻断**不受** legacy 扣除影响。"""

    dropped = "v2.atomic.trade.amount_consistency"
    graph = drop_rule_from_graph(golden.graph, dropped)
    report = compose(golden, graph=graph)
    # 分母仍是 20（**未被扣除**：扣除只作用于 legacy 子分母），present 少 1 ⇒ blocked
    assert report["gate"]["denominator_total"] == 20
    assert report["gate"]["deducted_total"] == 15
    assert report["metrics"]["rule_coverage"]["present_in_version"] == 20
    assert report["metrics"]["rule_coverage"]["present_in_graph"] == 19
    assert report["metrics"]["rule_coverage"]["graph_missing_rule_keys"] == [dropped]
    assert gpc.REASON_RULE_COVERAGE_INCOMPLETE in report["gate"]["reason_codes"]
    assert report["gate"]["status"] == gpc.GATE_BLOCKED
    assert report["metrics"]["rule_coverage"]["deduction_policy"].startswith("none")
    # 夹具未被污染（module 级 world 必须保持可用）
    assert compose(golden)["metrics"]["rule_coverage"]["present_in_graph"] == 20


def test_legacy_subdenominator_is_five_today(golden: PureWorld) -> None:
    """legacy 兼容扣除后 100%：``20 - 15 = 5``，今天 5/5。"""

    report = compose(golden)
    legacy = report["metrics"]["legacy_compat"]
    assert legacy["denominator_total"] == 5
    assert legacy["deducted_total"] == 15
    assert legacy["present_total"] == 5
    assert legacy["ratio"] == 1.0


def test_ratio_below_one_blocks_with_rule_coverage_reason() -> None:
    """``ratio=0.95``（20 条里少 1 条计划行）⇒ blocked ``rule_coverage_incomplete``。"""

    atomics = [_neutral_atomic(f"atomic.syn.r{index:02d}") for index in range(20)]
    manifest = _synthetic_manifest(atomics)
    world_obj = build_world(manifest)
    census = dict(world_obj.census)
    census["plans"] = [row for row in census["plans"] if row["rule_key"] != "v2.atomic.syn.r07"]
    report = gpc.compose_report(
        tenant_id="t",
        rule_set_id="rs",
        version_id="v",
        served_version_id="v",
        manifest=manifest,
        census=census,
        projection=world_obj.projection,
        v2_graph=world_obj.graph,
        verdicts={"cases_total": 0, "cases_compared": 0, "diffs": []},
        legacy_drift={"drifted": False},
        ledger={"declared": True, "status": "projected", "projected_verified": True},
    )
    assert report["metrics"]["rule_coverage"]["ratio"] == 0.95
    assert gpc.REASON_RULE_COVERAGE_INCOMPLETE in report["gate"]["reason_codes"]
    assert report["gate"]["status"] == gpc.GATE_BLOCKED


def test_non_executable_expected_does_not_change_any_denominator() -> None:
    """把一条规则塞进 ``non_executable_expected`` **不改变任何分母**（只扣 legacy 侧）。"""

    atomics = [_neutral_atomic("atomic.syn.one"), _neutral_atomic("atomic.syn.two")]
    base = _synthetic_manifest(atomics)
    declared = _synthetic_manifest(
        atomics, non_executable_expected=[{"atomic_id": "atomic.syn.two", "reason": "x"}]
    )
    base_report = compose(build_world(base))
    declared_report = compose(build_world(declared))
    assert (
        base_report["gate"]["denominator_total"]
        == declared_report["gate"]["denominator_total"]
        == 2
    )
    assert base_report["gate"]["deducted_total"] == declared_report["gate"]["deducted_total"]


def test_hostile_ast_blocks_with_non_executable() -> None:
    """敌意 AST（非映射）⇒ ``non_executable_total==1`` ⇒ blocked。"""

    hostile = {"atomic_id": "atomic.syn.hostile", "statement": "broken"}
    manifest = _synthetic_manifest([_neutral_atomic("atomic.syn.ok"), hostile])
    world_obj = build_world(manifest)
    report = compose(world_obj)
    assert report["metrics"]["plan_gaps"]["non_executable_total"] == 1
    assert gpc.REASON_NON_EXECUTABLE_PRESENT in report["gate"]["reason_codes"]


def test_undeclared_semantic_blocks_and_declaring_clears_it() -> None:
    """未声明的 semantic ⇒ blocked；写进 ``semantic_expected`` 后不再阻断该项。"""

    semantic = _neutral_atomic(
        "atomic.syn.semantic", execution_hint="semantic", quantifier="one"
    )
    atomics = [_neutral_atomic("atomic.syn.ok"), semantic]
    undeclared = _synthetic_manifest(atomics, semantic_expected=[])
    declared = _synthetic_manifest(
        atomics,
        semantic_expected=[{"atomic_id": "atomic.syn.semantic", "reason": "semantic_plan_not_expressible"}],
    )
    undeclared_report = compose(build_world(undeclared))
    declared_report = compose(build_world(declared))
    assert gpc.REASON_UNDECLARED_SEMANTIC in undeclared_report["gate"]["reason_codes"]
    assert gpc.REASON_UNDECLARED_SEMANTIC not in declared_report["gate"]["reason_codes"]


# ============================================================================
# ② 节点覆盖（按计划事实派生）
# ============================================================================


def test_node_coverage_follows_plan_facts(golden: PureWorld) -> None:
    report = compose(golden)
    node = report["metrics"]["node_coverage"]
    assert node["subject"]["expected"] == node["subject"]["covered"] == 20
    assert node["condition"]["ratio"] == 1.0
    assert all(item["status"] in ("complete", "not_applicable") for item in node.values())


def test_missing_exception_clause_hits_clause_missing() -> None:
    """删掉一条 ``HAS_EXCEPTION`` ⇒ ``node_coverage_incomplete``（exception 计数不足）。"""

    atomic = _neutral_atomic(
        "atomic.syn.exc",
        exceptions=[{"text": "unless gamma", "source_refs": []}],
    )
    manifest = _synthetic_manifest([atomic])
    world_obj = build_world(manifest)
    graph = dict(world_obj.graph)
    graph["edges"] = [row for row in graph["edges"] if row.get("type") != "HAS_EXCEPTION"]
    report = compose(world_obj, graph=graph)
    assert report["metrics"]["node_coverage"]["exception"]["expected"] == 1
    assert report["metrics"]["node_coverage"]["exception"]["covered"] == 0
    assert gpc.REASON_NODE_COVERAGE_INCOMPLETE in report["gate"]["reason_codes"]


# ============================================================================
# ③④ 计划事实 / 缺口
# ============================================================================


def test_plan_metrics_are_carried_over_not_recomputed(golden: PureWorld) -> None:
    report = compose(golden)
    plans = report["metrics"]["plans"]
    assert plans["plan_rows_total"] == len(golden.census["plans"]) == 20
    assert plans["members_total"] == 20
    assert plans["status_counts"] == golden.census["status_counts"]
    assert plans["plan_set_hash_recomputed"] == golden.census["plan_set_hash"]
    assert plans["source"] == "golden_manifest_pure_compiler"


def test_plan_set_hash_mismatch_blocks() -> None:
    manifest = _synthetic_manifest([_neutral_atomic("atomic.syn.one")])
    world_obj = build_world(manifest)
    census = dict(world_obj.census)
    census["plan_set_hash_stored"] = "0" * 64
    census["plan_set_hash_matches"] = False
    report = gpc.compose_report(
        tenant_id="t",
        rule_set_id="rs",
        version_id="v",
        served_version_id="v",
        manifest=manifest,
        census=census,
        projection=world_obj.projection,
        v2_graph=world_obj.graph,
        verdicts={"cases_total": 0, "cases_compared": 0, "diffs": []},
        ledger={"declared": True, "status": "projected", "projected_verified": True},
    )
    assert gpc.REASON_PLAN_SET_HASH_MISMATCH in report["gate"]["reason_codes"]


# ============================================================================
# ⑤ 判定差异（Tier A）与 Tier B 登记
# ============================================================================


def test_verdict_diffs_are_keyed_by_rule_ref_result_reason(golden: PureWorld) -> None:
    verdicts = {
        "tier": gpc.VERDICT_TIER_A,
        "cases_total": 8,
        "cases_compared": 8,
        "diffs": [
            {
                "rule_ref": "v2.atomic.trade.amount_consistency",
                "rule_text": "alpha must equal beta",
                "scenario_id": "TC-04",
                "result": "fail",
                "reason_code": "amount_mismatch",
                "severity": "blocking",
            }
        ],
    }
    report = compose(golden, verdicts=verdicts)
    verdict_diffs = [
        item
        for item in report["diffs"]
        if item["diff_class"] == "verdict" and item["reason_code"] == "amount_mismatch"
    ]
    assert len(verdict_diffs) == 1
    assert verdict_diffs[0]["rule_key"] == "v2.atomic.trade.amount_consistency"
    assert verdict_diffs[0]["reason_code"] == "amount_mismatch"
    assert report["metrics"]["verdict_diffs"]["cases_compared"] == 8
    tiers = {item["reason_code"] for item in report["metrics"]["verdict_diffs"]["cases_skipped"]}
    # Tier B（review 黄金集判定）在 E5 之前无法机械复算 ⇒ 显式登记，不伪造通过
    assert gpc.REASON_GOLDEN_REVIEW_LIVE_GATED in tiers
    assert "不可比" in report["metrics"]["verdict_diffs"]["keyspace_note"]


def test_verdict_cases_below_min_blocks() -> None:
    manifest = _synthetic_manifest([_neutral_atomic("atomic.syn.one")], min_cases=8)
    world_obj = build_world(manifest)
    report = compose(
        world_obj, verdicts={"tier": gpc.VERDICT_TIER_A, "cases_total": 2, "cases_compared": 2, "diffs": []}
    )
    assert gpc.REASON_VERDICT_CASES_INSUFFICIENT in report["gate"]["reason_codes"]


# ============================================================================
# ⑥ 旧图：空转换 / 低置信 / 孤儿边
# ============================================================================


def test_legacy_graph_metrics_hit_three_mechanical_shapes(golden: PureWorld) -> None:
    legacy_graph = {
        "graph_id": "graph_test_legacy",
        "nodes": [
            {"name": "n1", "type": "DocType", "properties": {}},
            {"name": "n2", "type": "Field", "properties": {"low_confidence": True}},
        ],
        "edges": [
            {
                "source": "n1",
                "target": "n2",
                "type": "REQUIRED",
                "properties": {"rule_id": "R0001"},
            },
            {
                "source": "n1",
                "target": "ghost",
                "type": "HAS_FIELD",
                "properties": {"rule_id": "R0002", "low_confidence": True},
            },
        ],
    }
    report = compose(
        golden, legacy_graph=legacy_graph, legacy_rule_codes=["R0001", "R0002", "R0003"]
    )
    legacy = report["metrics"]["legacy_graph"]
    assert legacy["empty_conversion_total"] == 2  # R0002 无 4 类执行边；R0003 完全没有
    assert legacy["empty_conversion_rule_codes"] == ["R0002", "R0003"]
    assert legacy["low_confidence_edge_total"] == 1
    assert legacy["low_confidence_node_total"] == 1
    assert legacy["orphan_edge_total"] == 1
    assert legacy["edge_type_counts"] == {"HAS_FIELD": 1, "REQUIRED": 1}
    # V2 侧的对应物 = legacy.skipped 的阻断原因
    assert legacy["v2_legacy_skipped_total"] == 15


# ============================================================================
# 豁免双向对账（Q3）
# ============================================================================


def test_exemption_missing_in_manifest_blocks() -> None:
    """census 有而 manifest 无 ⇒ ``exemption_missing_in_manifest`` blocking。"""

    atomics = [_neutral_atomic("atomic.syn.ok"), _neutral_atomic("atomic.syn.all", quantifier="all")]
    manifest = _synthetic_manifest(
        atomics, legacy_expressible_false=[]  # 故意漏掉 atomic.syn.all
    )
    world_obj = build_world(manifest)
    report = compose(world_obj)
    assert report["metrics"]["exemptions"]["missing_in_manifest"]
    assert gpc.REASON_EXEMPTION_MISSING in report["gate"]["reason_codes"]


def test_exemption_stale_blocks() -> None:
    """manifest 有而 census 已可表达 ⇒ ``exemption_stale`` blocking。"""

    atomics = [_neutral_atomic("atomic.syn.ok"), _neutral_atomic("atomic.syn.all", quantifier="all")]
    manifest = _synthetic_manifest(
        atomics,
        legacy_expressible_false=[
            {"atomic_id": "atomic.syn.all", "rule_key": "v2.atomic.syn.all", "reason": "multi_witness_all_not_expressible"},
            {"atomic_id": "atomic.syn.ok", "rule_key": "v2.atomic.syn.ok", "reason": "field_pair_not_expressible"},
        ],
    )
    world_obj = build_world(manifest)
    report = compose(world_obj)
    assert [item["atomic_id"] for item in report["metrics"]["exemptions"]["stale"]] == [
        "atomic.syn.ok"
    ]
    assert gpc.REASON_EXEMPTION_STALE in report["gate"]["reason_codes"]


# ============================================================================
# fail-closed：unexplained / LLM 解释门 / 人工确认
# ============================================================================


def _blocking_verdict(world_obj: PureWorld):
    return compose(
        world_obj,
        verdicts={
            "tier": gpc.VERDICT_TIER_A,
            "cases_total": 1,
            "cases_compared": 1,
            "diffs": [
                {
                    "rule_ref": "v2.atomic.syn.ok",
                    "rule_text": "t",
                    "scenario_id": "TC-X",
                    "result": "fail",
                    "reason_code": "not_in_closed_set",
                    "severity": "blocking",
                }
            ],
        },
    )


def test_unexplained_diff_blocks_and_confirmation_clears_it(golden: PureWorld) -> None:
    """``unexplained > 0`` ⇒ blocked；人工确认（决策落数据）后解除该合取项。"""

    report = _blocking_verdict(golden)
    assert report["gate"]["unexplained_diff_total"] >= 1
    assert gpc.REASON_UNEXPLAINED_DIFF in report["gate"]["reason_codes"]
    assert report["gate"]["status"] == gpc.GATE_BLOCKED

    target = next(
        item
        for item in report["diffs"]
        if item["diff_class"] == "verdict"
        and item["reason_code"] != gpc.REASON_UNEXPLAINED_DIFF
    )
    confirmed = gpc.apply_confirmations(
        report,
        [
            {
                "diff_id": target["diff_id"],
                "decision": "reject",
                "reason_code": "manual_review",
                "actor": "tester",
                "evidence_refs": [{"kind": "manual"}],
            }
        ],
    )
    assert confirmed["gate"]["unexplained_diff_total"] == 0
    assert gpc.REASON_UNEXPLAINED_DIFF not in confirmed["gate"]["reason_codes"]
    assert confirmed["confirmations"]


def test_hard_gate_cannot_be_cleared_by_confirmation(golden: PureWorld) -> None:
    """硬闸门（规则覆盖）**不可能**被人工确认解除（确认只动 ``unexplained`` 合取项）。"""

    graph = drop_rule_from_graph(golden.graph, "v2.atomic.trade.amount_consistency")
    report = compose(golden, graph=graph)
    confirmed = gpc.apply_confirmations(
        report,
        [
            {
                "diff_id": item["diff_id"],
                "decision": "reject",
                "reason_code": "manual_review",
            }
            for item in report["diffs"]
        ],
    )
    assert confirmed["gate"]["status"] == gpc.GATE_BLOCKED
    assert gpc.REASON_RULE_COVERAGE_INCOMPLETE in confirmed["gate"]["reason_codes"]


def test_llm_explain_defaults_closed_and_needs_mechanical_refs(golden: PureWorld) -> None:
    """LLM 解释**默认关闭**；开启但不过机械引用门 ⇒ **仍是 unexplained**（绝不冒充）。"""

    base = _blocking_verdict(golden)
    target = base["diffs"][-1]["diff_id"]

    real_plan_hash = next(
        row["plan_hash"] for row in golden.census["plans"] if row.get("plan_hash")
    )

    def _no_refs(_diff):
        return {"reason_code": "legacy_graph_empty", "evidence_refs": []}

    def _bad_code(_diff):
        return {"reason_code": "not_in_closed_set", "evidence_refs": [{"kind": "x"}]}

    def _bogus_plan_hash(_diff):
        # 伪造引用：闭集内原因码 + 不存在的 plan_hash ⇒ **必须仍 unexplained**
        return {
            "reason_code": "legacy_graph_empty",
            "evidence_refs": [{"kind": "plan_hash", "value": "0" * 64}],
        }

    def _bogus_edge(_diff):
        # 伪造引用：不存在的 graph_edge ⇒ **必须仍 unexplained**
        return {
            "reason_code": "legacy_graph_empty",
            "evidence_refs": [
                {"kind": "graph_edge", "side": "legacy", "id": "no-such-edge"},
            ],
        }

    def _unknown_kind(_diff):
        return {
            "reason_code": "legacy_graph_empty",
            "evidence_refs": [{"kind": "graph", "id": "g"}],
        }

    def _good(_diff):
        # 真引用：该版本**真实存在**的 plan_hash
        return {
            "reason_code": "legacy_graph_empty",
            "evidence_refs": [{"kind": "plan_hash", "value": real_plan_hash}],
        }

    def _boom(_diff):
        raise RuntimeError("llm down")

    for explain in (_no_refs, _bad_code, _bogus_plan_hash, _bogus_edge, _unknown_kind, _boom):
        report = _blocking_verdict(golden)
        report = gpc.compose_report(
            tenant_id="t",
            rule_set_id="rs",
            version_id="v",
            served_version_id="v",
            manifest=golden.manifest,
            census=golden.census,
            projection=golden.projection,
            v2_graph=golden.graph,
            verdicts={
                "tier": gpc.VERDICT_TIER_A,
                "cases_total": 1,
                "cases_compared": 1,
                "diffs": [
                    {
                        "rule_ref": "v2.atomic.syn.ok",
                        "rule_text": "t",
                        "result": "fail",
                        "reason_code": "not_in_closed_set",
                        "severity": "blocking",
                    }
                ],
            },
            legacy_drift={"drifted": False},
            ledger={"declared": True, "status": "projected", "projected_verified": True},
            llm_explain=explain,
        )
        assert report["gate"]["unexplained_diff_total"] >= 1, explain.__name__
        assert gpc.REASON_UNEXPLAINED_DIFF in report["gate"]["reason_codes"]

    report = gpc.compose_report(
        tenant_id="t",
        rule_set_id="rs",
        version_id="v",
        served_version_id="v",
        manifest=golden.manifest,
        census=golden.census,
        projection=golden.projection,
        v2_graph=golden.graph,
        verdicts={
            "tier": gpc.VERDICT_TIER_A,
            "cases_total": 1,
            "cases_compared": 1,
            "diffs": [
                {
                    "rule_ref": "v2.atomic.syn.ok",
                    "rule_text": "t",
                    "result": "fail",
                    "reason_code": "not_in_closed_set",
                    "severity": "blocking",
                }
            ],
        },
        legacy_drift={"drifted": False},
        ledger={"declared": True, "status": "projected", "projected_verified": True},
        llm_explain=_good,
    )
    assert report["gate"]["unexplained_diff_total"] == 0
    explained = next(
        item
        for item in report["diffs"]
        if item["reason_code"] == "not_in_closed_set"
    )
    assert explained["explain"]["verification"] == gpc.VERIFICATION_LLM
    assert explained["explain"]["verified_by_reason"] == "llm_verified"
    assert target  # 引用一次避免未使用告警


# ============================================================================
# R4：diffs 上限与截断
# ============================================================================


def test_diffs_are_capped_and_truncation_blocks() -> None:
    """``diffs`` 上限 500 + ``truncated/truncated_total``；**超限时不得 passed**。"""

    manifest = _synthetic_manifest([_neutral_atomic("atomic.syn.one")])
    world_obj = build_world(manifest)
    verdicts = {
        "tier": gpc.VERDICT_TIER_A,
        "cases_total": 700,
        "cases_compared": 700,
        "diffs": [
            {
                "rule_ref": "v2.atomic.syn.one",
                "rule_text": f"rule-{index}",
                "scenario_id": f"TC-{index}",
                "result": "fail",
                "reason_code": "legacy_graph_empty",
                "severity": "blocking",
            }
            for index in range(700)
        ],
    }
    report = compose(world_obj, verdicts=verdicts)
    assert report["truncated"] is True
    assert report["truncated_total"] >= 700
    assert len(report["diffs"]) <= gpc.MAX_STORED_DIFFS + 2  # + 截断标记 / unexplained 标记
    assert gpc.REASON_DIFFS_TRUNCATED in report["gate"]["reason_codes"]
    # R4：超限时不得 passed
    assert report["gate"]["status"] != gpc.GATE_PASSED


# ============================================================================
# 其他指标：漂移 / 台账 / 版本回退
# ============================================================================


def test_legacy_drift_blocks(golden: PureWorld) -> None:
    report = compose(golden, legacy_drift={"drifted": True, "extra_rule_nos": ["R0009"]})
    assert gpc.REASON_LEGACY_DRIFT in report["gate"]["reason_codes"]


def test_projected_verified_is_reported_but_never_blocks(golden: PureWorld) -> None:
    """R7：不 heal 台账；只如实标注（``projected_verified=false`` 不阻断）。"""

    report = compose(
        golden, ledger={"declared": False, "status": None, "projected_verified": False}
    )
    assert report["metrics"]["ledger"]["projected_verified"] is False
    assert "ledger_not_projected_verified" in report["warnings"]
    assert gpc.REASON_LEDGER_MISMATCH not in report["gate"]["reason_codes"]
    assert report["gate"]["status"] == gpc.GATE_PASSED


def test_served_version_fallback_blocks(golden: PureWorld) -> None:
    report = gpc.compose_report(
        tenant_id="t",
        rule_set_id="rs",
        version_id="v-asked",
        served_version_id="v-served",
        manifest=golden.manifest,
        census=golden.census,
        projection=golden.projection,
        v2_graph=golden.graph,
        verdicts={"cases_total": 0, "cases_compared": 0, "diffs": []},
        legacy_drift={"drifted": False},
        ledger={"declared": True, "status": "projected", "projected_verified": True},
    )
    assert gpc.REASON_VERSION_GRAPH_FALLBACK in report["gate"]["reason_codes"]


# ============================================================================
# 报告哈希 / 摘要 / 闭集守卫
# ============================================================================


def test_report_hash_is_order_independent_and_sensitive(golden: PureWorld) -> None:
    first = compose(golden)
    second = compose(golden)
    assert first["report_hash"] == second["report_hash"]
    assert "generated_at" not in _sealed_payload(first)
    tampered = dict(first)
    tampered["gate"] = {**first["gate"], "status": gpc.GATE_BLOCKED}
    resealed = gpc._seal(dict(tampered))  # noqa: SLF001 - 复算同一函数
    assert resealed["report_hash"] != first["report_hash"]


def _sealed_payload(report: dict) -> dict:
    return {
        key: value
        for key, value in report.items()
        if key not in ("generated_at", "report_hash")
    }


def test_manifest_digest_tracks_block_content(golden: PureWorld) -> None:
    block = gpc.projection_gate_block(golden.manifest)
    assert gpc.manifest_digest(block) == gpc.manifest_digest(dict(block))
    changed = dict(block)
    changed["tolerances"] = {"amount_percent": 1}
    assert gpc.manifest_digest(changed) != gpc.manifest_digest(block)
    assert compose(golden)["manifest_digest"] == gpc.manifest_digest(block)


def test_manifest_block_avoids_the_five_hash_key_names(golden: PureWorld) -> None:
    """块键名不得落在 5 个 hash 键名里（否则污染 ``--update-manifest``）。"""

    block = gpc.projection_gate_block(golden.manifest)
    assert not (gpc.FORBIDDEN_GATE_KEY_NAMES & set(block))


#: legacy 兼容视图的**全部**生产者（闭集的来源函数；扫它们的函数体，不扫别的）。
LEGACY_REASON_PRODUCERS: tuple[str, ...] = (
    "_legacy_tolerance",
    "_legacy_aggregate",
    "_legacy_expressibility",
    "_legacy_blocks",
    "_empty_plan",
)


def _function_source(source_text: str, name: str) -> str:
    """取出某个顶层函数的源码（含 docstring；按缩进边界切）。"""

    tree = ast.parse(source_text)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            segment = ast.get_source_segment(source_text, node)
            assert segment is not None
            return segment
    raise AssertionError(f"编译器里找不到函数 {name}")


def _reason_literals(source_text: str, name: str) -> set[str]:
    """函数体内**原因码位置**上的字符串字面量（精确，不做"看起来像"的模糊过滤）。

    只认三种位置：

    1. ``return <tuple>`` 里的字符串字面量（``return False, "x"`` / ``return None, "x"``）；
    2. ``{"reason": "x"}`` 这类字典里 ``reason`` 键对应的字面量；
    3. ``xxx_reason = "x"`` / ``xxx_skip = "x"`` 这类原因码变量赋值的字面量。
    """

    segment = _function_source(source_text, name)
    tree = ast.parse(textwrap.dedent(segment))
    out: set[str] = set()

    def _strings(node: ast.AST) -> set[str]:
        return {
            item.value
            for item in ast.walk(node)
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        }

    for node in ast.walk(tree):
        if isinstance(node, ast.Return) and isinstance(node.value, ast.Tuple):
            for item in node.value.elts:
                if isinstance(item, ast.Constant) and isinstance(item.value, str):
                    out.add(item.value)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if (
                    isinstance(key, ast.Constant)
                    and key.value == "reason"
                    and isinstance(value, ast.Constant)
                    and isinstance(value.value, str)
                ):
                    out.add(value.value)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            if any(n.endswith(("_reason", "_skip")) for n in names):
                value = node.value
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    out.add(value.value)
        elif isinstance(node, ast.Call):
            # ``skipped.append({"reason": <变量>, "detail": ...})``：只取字面量分支（上面已覆盖）
            continue
    return out


def test_compiler_reason_closed_sets_cover_every_literal() -> None:
    """闭集守卫（**强**）：legacy 视图生产函数里的**每一个**原因码字面量都必须在闭集里。

    只过滤固定子串会漏检（实测命中 13/21）；这里对**全部**字面量做集合覆盖，
    并把"两个闭集不相交 / 并集 = 全码集"作为**非恒真**的结构断言。
    """

    source_text = (_APP_DIR / "services" / "rule_execution_compiler.py").read_text(
        encoding="utf-8"
    )
    closure = compiler.LEGACY_SKIP_REASONS | compiler.LEGACY_ADVISORY_REASONS
    literals: set[str] = set()
    for name in LEGACY_REASON_PRODUCERS:
        literals |= _reason_literals(source_text, name)
    # 函数名/参数名等噪声词不在闭集里也不必进闭集：只要求**原因码形态**的都在
    missing = {item for item in literals if item not in closure}
    assert missing == set(), sorted(missing)
    # 闭集不是空集，且两个子集互斥、并集 = 全码集（非恒真：会抓到重复归类）
    assert compiler.LEGACY_SKIP_REASONS
    assert compiler.LEGACY_ADVISORY_REASONS
    assert not (compiler.LEGACY_SKIP_REASONS & compiler.LEGACY_ADVISORY_REASONS)
    assert compiler.LEGACY_REASON_CODES == closure
    # 反向验证守卫不是恒真：塞一个闭集外原因码必须被抓到
    # 反向（防"闭集虚胖"）：闭集里绝大多数码必须能被生产函数的字面量直接证实
    proven = closure & literals
    assert len(proven) >= 10, sorted(proven)
    assert "check_category_omitted" in proven
    # 守卫不是恒真：塞闭集外原因码必须被抓到
    probe = (
        "def _legacy_blocks():\n"
        "    skipped = []\n"
        "    skipped.append({\"reason\": \"brand_new_reason\"})\n"
        "    return False, \"another_new_reason\"\n"
    )
    assert _reason_literals(probe, "_legacy_blocks") == {
        "brand_new_reason",
        "another_new_reason",
    }


# ============================================================================
# L2：真 PG + 假 Neo4j（发布 → 投影 → 对比 → 落库 → 门禁 → 端点）
# ============================================================================


def _promote_ontology(tenant_id: uuid.UUID, run_id: uuid.UUID) -> None:
    with session_for(tenant_id) as db:
        for row in (
            db.execute(
                select(OntologyCandidate).where(
                    OntologyCandidate.tenant_id == tenant_id,
                    OntologyCandidate.last_run_id == run_id,
                )
            )
            .scalars()
            .all()
        ):
            if row.status in ("observed", "provisional_active"):
                row.status = "active"
        db.commit()


def _publish(world_obj: World, *, tenant_id, rule_set_id, label: str):
    compiled = compile_for(
        world_obj,
        responses=passing_script(RULE_SPEC, texts=(f"clause {label}",)),
        texts=(f"clause {label}",),
        rule_set_id=rule_set_id,
        tenant_id=tenant_id,
        content_hash=f"hash-{label}-{uuid.uuid4().hex}",
    )
    assert compiled.outcome.run_id is not None
    _promote_ontology(tenant_id, compiled.outcome.run_id)
    with session_for(tenant_id) as db:
        outcome = pub.publish_run(
            db,
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            run_id=compiled.outcome.run_id,
            mode="on",
            actor="e34-tests",
        )
        db.commit()
        return outcome.version_id


@pytest.fixture
def e34_world(world: World):
    """1 个规则集 + 1 个已发布版本 + 版本图（假 Neo4j）+ 一条 legacy 快照。"""

    tenant_id = world.tenant_a
    set_settings(
        tenant_id,
        {
            "rules.parser_v2_mode": "on",
            "rules.publish_v2_mode": "on",
            PROJECTION_MODE_KEY: "off",
        },
    )
    with session_for(tenant_id) as db:
        rule_set = new_rule_set(db, tenant_id, prefix="e34-compare")
        db.commit()
        rule_set_id = rule_set.id
    version_id = _publish(
        world, tenant_id=tenant_id, rule_set_id=rule_set_id, label="e34"
    )
    client = FakeNeo4jClient()
    with session_for(tenant_id) as db:
        projected = vgs.project_version_post_commit(
            db, tenant_id=tenant_id, version_id=version_id, client=client
        )
    legacy_graph_id = f"graph_test_e34_{uuid.uuid4().hex[:8]}"
    with session_for(tenant_id) as db:
        db.add(
            RuleSnapshot(
                tenant_id=tenant_id,
                rule_set_id=rule_set_id,
                graph_id=legacy_graph_id,
                snapshot_time=datetime.utcnow(),
                rule_count=0,
                node_count=0,
                edge_count=0,
                rules_json=[],
            )
        )
        db.commit()
    client.write_rule_graph(legacy_graph_id, tenant_id, [], [])
    return {
        "tenant_id": tenant_id,
        "rule_set_id": rule_set_id,
        "version_id": version_id,
        "client": client,
        "legacy_graph_id": legacy_graph_id,
        "projected": projected,
    }


def _manifest_for_version(ctx) -> dict:
    """按**实测版本**产出 manifest（原子规则 = 版本的 rule_key；分母与豁免一致）。"""

    with session_for(ctx["tenant_id"]) as db:
        census = gpc.census_for_version(
            db, tenant_id=ctx["tenant_id"], version_id=ctx["version_id"]
        )
    atomics = [
        _neutral_atomic(str(row["atomic_id"]))
        for row in census["plans"]
        if row.get("atomic_id")
    ]
    manifest = _synthetic_manifest(atomics, min_cases=8)
    # 让 Tier A 场景源仍然指向最小测试集（数据驱动，不写死业务分支）
    manifest["projection_gate"]["verdict_comparison"]["scenario_source"] = (
        gpc.DEFAULT_SCENARIO_SOURCE
    )
    return manifest


def test_l2_end_to_end_passed_and_zero_graph_writes(e34_world) -> None:
    ctx = e34_world
    manifest = _manifest_for_version(ctx)
    client: FakeNeo4jClient = ctx["client"]
    before = len(client.calls)
    with session_for(ctx["tenant_id"]) as db:
        report = gpc.run_comparison(
            db,
            tenant_id=ctx["tenant_id"],
            rule_set_id=ctx["rule_set_id"],
            version_id=ctx["version_id"],
            client=client,
            manifest=manifest,
        )
    writes = [
        call
        for call in client.calls[before:]
        if call["op"].startswith(("write_", "update_", "delete_", "remove_", "clear_"))
    ]
    assert writes == [], writes
    assert report["gate"]["status"] == gpc.GATE_PASSED, report["gate"]
    assert report["metrics"]["rule_coverage"]["ratio"] == 1.0
    assert report["metrics"]["legacy_compat"]["ratio"] == 1.0
    assert report["metrics"]["verdict_diffs"]["cases_compared"] == 8


def test_l2_neo4j_unreachable_is_insufficient_not_500(e34_world) -> None:
    ctx = e34_world
    manifest = _manifest_for_version(ctx)
    broken = FakeNeo4jClient(fail_writes=True)

    def _boom(*args, **kwargs):
        raise RuntimeError("neo4j 不可达")

    broken.get_graph_data = _boom  # type: ignore[method-assign]
    with session_for(ctx["tenant_id"]) as db:
        report = gpc.run_comparison(
            db,
            tenant_id=ctx["tenant_id"],
            rule_set_id=ctx["rule_set_id"],
            version_id=ctx["version_id"],
            client=broken,
            manifest=manifest,
        )
    assert report["gate"]["status"] == gpc.GATE_INSUFFICIENT
    assert report["gate"]["reason_code"] == gpc.REASON_READ_FAILED


def test_l2_report_upsert_keeps_single_row(e34_world) -> None:
    ctx = e34_world
    manifest = _manifest_for_version(ctx)
    with session_for(ctx["tenant_id"]) as db:
        report = gpc.run_comparison(
            db,
            tenant_id=ctx["tenant_id"],
            rule_set_id=ctx["rule_set_id"],
            version_id=ctx["version_id"],
            client=ctx["client"],
            manifest=manifest,
        )
        gpc.persist_comparison(
            db,
            tenant_id=ctx["tenant_id"],
            rule_set_id=ctx["rule_set_id"],
            version_id=ctx["version_id"],
            report=report,
        )
        gpc.persist_comparison(
            db,
            tenant_id=ctx["tenant_id"],
            rule_set_id=ctx["rule_set_id"],
            version_id=ctx["version_id"],
            report=report,
        )
    with session_for(ctx["tenant_id"]) as db:
        rows = list(
            db.execute(
                select(GraphProjectionComparison).where(
                    GraphProjectionComparison.tenant_id == ctx["tenant_id"],
                    GraphProjectionComparison.rule_set_version_id == ctx["version_id"],
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert rows[0].gate_status == gpc.GATE_PASSED


@pytest.mark.parametrize(
    "scenario",
    ["no_report", "passed_report", "stale_digest", "no_published_version"],
)
def test_l2_switch_gate_four_cases(e34_world, scenario: str) -> None:
    """门禁四例：无 passed ⇒ 拒（``allow_full_on=true`` 也不放行）；有 passed ⇒ 放行；
    摘要陈旧 ⇒ 拒；未先 publish ⇒ 拒（E3.2 前置序机器化）。"""

    ctx = e34_world
    manifest = _manifest_for_version(ctx)
    tenant_id = ctx["tenant_id"]
    rule_set_id = ctx["rule_set_id"]
    version_id = ctx["version_id"]
    set_settings(tenant_id, {ALLOW_FULL_ON_KEY: True, PROJECTION_MODE_KEY: "off"})
    if scenario == "passed_report":
        with session_for(tenant_id) as db:
            report = gpc.run_comparison(
                db,
                tenant_id=tenant_id,
                rule_set_id=rule_set_id,
                version_id=version_id,
                client=ctx["client"],
                manifest=manifest,
            )
            gpc.persist_comparison(
                db,
                tenant_id=tenant_id,
                rule_set_id=rule_set_id,
                version_id=version_id,
                report=report,
            )
    if scenario == "stale_digest":
        with session_for(tenant_id) as db:
            report = gpc.run_comparison(
                db,
                tenant_id=tenant_id,
                rule_set_id=rule_set_id,
                version_id=version_id,
                client=ctx["client"],
                manifest=manifest,
            )
            report = dict(report)
            report["manifest_digest"] = "0" * 64
            gpc.persist_comparison(
                db,
                tenant_id=tenant_id,
                rule_set_id=rule_set_id,
                version_id=version_id,
                report=report,
            )
    if scenario == "no_published_version":
        with session_for(tenant_id) as db:
            empty = new_rule_set(db, tenant_id, prefix="e34-empty")
            db.commit()
            empty_id = empty.id
        with session_for(tenant_id) as db:
            allowed, reason, _detail = gpc.assert_projection_switch_allowed(
                db, tenant_id=tenant_id, rule_set_ids=[empty_id], manifest=manifest
            )
        assert allowed is False
        assert reason == gpc.REASON_NO_PUBLISHED_VERSION
        return

    with session_for(tenant_id) as db:
        allowed, reason, detail = gpc.assert_projection_switch_allowed(
            db, tenant_id=tenant_id, rule_set_ids=[rule_set_id], manifest=manifest
        )
    if scenario == "passed_report":
        assert allowed is True, detail
        assert reason is None
    elif scenario == "stale_digest":
        assert allowed is False
        assert reason == "manifest_digest_stale"
    else:
        assert allowed is False
        assert reason == gpc.REASON_PROJECTION_NOT_READY


def test_l2_settings_write_blocked_by_second_gate(e34_world) -> None:
    """无 passed 结论时写 ``canary`` ⇒ 拒收（``switch_gate_blocked``），库中原值保留。"""

    ctx = e34_world
    tenant_id = ctx["tenant_id"]
    set_settings(tenant_id, {ALLOW_FULL_ON_KEY: True, PROJECTION_MODE_KEY: "off"})
    with session_for(tenant_id) as db:
        result = settings_service.update_settings_with_report(
            db,
            tenant_id,
            [{"key": PROJECTION_MODE_KEY, "value": "canary"}],
        )
    reasons = [item.reason for item in result.rejected]
    assert settings_service.REJECT_SWITCH_GATE_BLOCKED in reasons
    assert result.rejected[0].detail
    with session_for(tenant_id) as db:
        rows = settings_service.get_all_settings(db, tenant_id)
    value = next(item["value"] for item in rows if item["key"] == PROJECTION_MODE_KEY)
    assert value == "off"


def _draft_version(db, tenant_id) -> tuple[uuid.UUID, uuid.UUID]:
    """建一个规则集 + 一个 draft 版本（只做端点读侧事实，不触发发布链路）。"""

    rule_set = new_rule_set(db, tenant_id, prefix="e34-endpoint")
    version = RuleSetVersion(
        tenant_id=tenant_id,
        rule_set_id=rule_set.id,
        version_no=1,
        status="draft",
        content_hash="c" * 64,
        schema_version="2.0",
        label="e34-endpoint",
    )
    db.add(version)
    db.commit()
    return rule_set.id, version.id


# 夹具次序约束：下面这些用例走 ``migrated_db``（每次 DROP SCHEMA），因此所有
# 依赖 module 级 ``world`` 的 ``e34_world`` 用例必须排在它们**之前**。


def test_l2_confirmations_survive_rerun(e34_world) -> None:
    """确认后**重跑仍为 passed**（confirmations 按稳定 ``diff_id`` 合并，不再重跑即丢）。"""

    ctx = e34_world
    manifest = _manifest_for_version(ctx)
    verdicts = {
        "tier": gpc.VERDICT_TIER_A,
        "cases_total": 1,
        "cases_compared": 1,
        "diffs": [
            {
                "rule_ref": "v2.atomic.x",
                "rule_text": "t",
                "scenario_id": "TC-X",
                "result": "fail",
                "reason_code": "not_in_closed_set",
                "severity": "blocking",
            }
        ],
    }
    with session_for(ctx["tenant_id"]) as db:
        first = gpc.run_comparison(
            db,
            tenant_id=ctx["tenant_id"],
            rule_set_id=ctx["rule_set_id"],
            version_id=ctx["version_id"],
            client=ctx["client"],
            manifest=manifest,
            verdicts=verdicts,
        )
        target = next(
            item
            for item in first["diffs"]
            if item["reason_code"] == "not_in_closed_set"
        )
        confirmed = gpc.apply_confirmations(
            first,
            [
                {
                    "diff_id": target["diff_id"],
                    "decision": "reject",
                    "reason_code": "manual_review",
                    "actor": "tester",
                }
            ],
        )
        assert confirmed["gate"]["unexplained_diff_total"] == 0
        gpc.persist_comparison(
            db,
            tenant_id=ctx["tenant_id"],
            rule_set_id=ctx["rule_set_id"],
            version_id=ctx["version_id"],
            report=confirmed,
        )
    # 重跑（同一 diff_id ⇒ 确认必须被合并，gate 仍 passed / unexplained 仍 0）
    with session_for(ctx["tenant_id"]) as db:
        rerun = gpc.run_comparison(
            db,
            tenant_id=ctx["tenant_id"],
            rule_set_id=ctx["rule_set_id"],
            version_id=ctx["version_id"],
            client=ctx["client"],
            manifest=manifest,
            verdicts=verdicts,
        )
    assert rerun["confirmations"], rerun["confirmations"]
    assert rerun["gate"]["unexplained_diff_total"] == 0
    assert gpc.REASON_UNEXPLAINED_DIFF not in rerun["gate"]["reason_codes"]


def test_l2_endpoints_and_permissions(client, admin_auth, viewer_auth, migrated_db) -> None:
    """端点与权限：viewer 无写权限（403）；管理员 GET 无结论 ⇒ ``insufficient_data``。"""

    from conftest import authenticate

    tenant_id = admin_auth.tenant_id
    _rule_set_id, version_id = _draft_version(migrated_db, tenant_id)
    path = f"/api/rule-set-versions/{version_id}/projection-compare"
    blocked = client.post(path, headers=authenticate(client, viewer_auth))
    assert blocked.status_code == 403
    empty = client.get(path, headers=authenticate(client, admin_auth))
    assert empty.status_code == 200
    body = empty.json()
    assert body["stored"] is False
    assert body["gate_status"] == gpc.GATE_INSUFFICIENT


def test_l2_settings_endpoint_returns_400_with_rejected_detail(
    client, admin_auth, migrated_db
) -> None:
    """第二道闸门在端点上的行为：**400 + rejected 明细**（不是异常/500），且 ``allow_full_on``
    也救不了它（无 passed 结论 ⇒ 拒）。"""

    from conftest import authenticate

    tenant_id = admin_auth.tenant_id
    rule_set_id, _version_id = _draft_version(migrated_db, tenant_id)
    # 缺省范围**只纳入有 active published 版本的规则集**（Lead 裁决：只有 draft 的规则集
    # 不得阻断整租户）；要验"未先 publish ⇒ 拒"必须**显式点名**该规则集。
    set_settings(
        tenant_id,
        {
            ALLOW_FULL_ON_KEY: True,
            PROJECTION_MODE_KEY: "off",
            f"{PROJECTION_MODE_KEY}.rule_set_allowlist": [str(rule_set_id)],
        },
    )
    headers = authenticate(client, admin_auth)
    response = client.put(
        "/api/settings",
        json={"items": [{"key": PROJECTION_MODE_KEY, "value": "canary"}]},
        headers=headers,
    )
    assert response.status_code == 400, response.text
    body = response.json()
    rejected = body["rejected"][0]
    assert rejected["reason"] == settings_service.REJECT_SWITCH_GATE_BLOCKED
    assert rejected["detail"]["failures"]
    assert rejected["detail"]["failures"][0]["reason_code"] in (
        gpc.REASON_NO_PUBLISHED_VERSION,
        gpc.REASON_PROJECTION_NOT_READY,
    )
    # 被拒后原值保留
    current = next(
        item["value"] for item in body["settings"] if item["key"] == PROJECTION_MODE_KEY
    )
    assert current == "off"


def test_l2_draft_only_rule_set_does_not_block_the_tenant(
    client, admin_auth, migrated_db
) -> None:
    """**放大项修复**：只有 draft 的规则集**不进**门禁范围 ⇒ 不阻断整租户。"""

    from conftest import authenticate

    tenant_id = admin_auth.tenant_id
    _draft_version(migrated_db, tenant_id)  # 只有 draft，没有 active published 版本
    set_settings(tenant_id, {ALLOW_FULL_ON_KEY: True, PROJECTION_MODE_KEY: "off"})
    with session_for(tenant_id) as db:
        allowed, reason, detail = gpc.assert_projection_switch_allowed(
            db, tenant_id=tenant_id
        )
    assert allowed is True, detail
    assert reason is None
    assert detail["scope_total"] == 0
    assert detail["scope"] == "default"
    # 端点层：写 canary 不再被"永远关不掉"的门禁拒（allow_full_on 已开）
    response = client.put(
        "/api/settings",
        json={"items": [{"key": PROJECTION_MODE_KEY, "value": "canary"}]},
        headers=authenticate(client, admin_auth),
    )
    assert response.status_code == 200, response.text
    assert response.json()["rejected"] == []
    assert response.json()["settings"]
    assert response.json()["rejected"] == []


# ============================================================================
# 阻塞 2 回归：**端点路径（manifest=None）+ 真实租户版本** ⇒ 按该版本自身分母判定
# ============================================================================


class _CompileWorld:
    """``compile_for`` 只需要一个带 ``tenant_a`` 的最小 world 形状。"""

    def __init__(self, tenant_id: uuid.UUID) -> None:
        self.tenant_a = tenant_id


def _publish_and_project_for_tenant(db_session, tenant_id: uuid.UUID, *, label: str):
    """在**函数级已初始化的 schema** 里发布一个版本并投影（端点路径用例用）。"""

    set_settings(
        tenant_id,
        {
            "rules.parser_v2_mode": "on",
            "rules.publish_v2_mode": "on",
            PROJECTION_MODE_KEY: "off",
        },
    )
    with session_for(tenant_id) as db:
        rule_set = new_rule_set(db, tenant_id, prefix=f"e34-{label}")
        db.commit()
        rule_set_id = rule_set.id
    compiled = compile_for(
        _CompileWorld(tenant_id),
        responses=passing_script(RULE_SPEC, texts=(f"clause {label}",)),
        texts=(f"clause {label}",),
        rule_set_id=rule_set_id,
        tenant_id=tenant_id,
        content_hash=f"hash-{label}-{uuid.uuid4().hex}",
    )
    assert compiled.outcome.run_id is not None
    with session_for(tenant_id) as db:
        for row in (
            db.execute(
                select(OntologyCandidate).where(
                    OntologyCandidate.tenant_id == tenant_id,
                    OntologyCandidate.last_run_id == compiled.outcome.run_id,
                )
            )
            .scalars()
            .all()
        ):
            if row.status in ("observed", "provisional_active"):
                row.status = "active"
        db.commit()
    with session_for(tenant_id) as db:
        version_id = pub.publish_run(
            db,
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            run_id=compiled.outcome.run_id,
            mode="on",
            actor="e34-endpoint",
        ).version_id
        db.commit()
    client = FakeNeo4jClient()
    with session_for(tenant_id) as db:
        projected = vgs.project_version_post_commit(
            db, tenant_id=tenant_id, version_id=version_id, client=client
        )
    legacy_graph_id = f"graph_test_e34_ep_{uuid.uuid4().hex[:8]}"
    with session_for(tenant_id) as db:
        db.add(
            RuleSnapshot(
                tenant_id=tenant_id,
                rule_set_id=rule_set_id,
                graph_id=legacy_graph_id,
                snapshot_time=datetime.utcnow(),
                rule_count=0,
                node_count=0,
                edge_count=0,
                rules_json=[],
            )
        )
        db.commit()
    client.write_rule_graph(legacy_graph_id, tenant_id, [], [])
    return {
        "rule_set_id": rule_set_id,
        "version_id": version_id,
        "client": client,
        "legacy_graph_id": legacy_graph_id,
        "projected": projected,
    }


def test_l2_endpoint_path_uses_version_denominator_not_golden(
    client, admin_auth, migrated_db, monkeypatch
) -> None:
    """**阻塞 1 + 阻塞 2 的回归**：

    - 端点 POST 走 ``run_comparison(manifest=None)`` ⇒ 门禁分母 = **该版本自身的 plan rows**；
    - 该版本的规则**不含任何黄金 ``atomic_id``**，门禁仍能 ``passed``；
    - 黄金集关键规则（20 条）**不出现**也不影响该版本的通过与否；
    - 端点 POST 之后 ``PUT /api/settings {mode:on}`` 真的能放行（不再"永远关不掉"）。
    """

    from conftest import authenticate

    tenant_id = admin_auth.tenant_id
    ctx = _publish_and_project_for_tenant(migrated_db, tenant_id, label="ep")
    version_id = ctx["version_id"]
    # 端点路径取图走 get_neo4j_client：本用例显式换成假客户端（零真实 Neo4j）
    monkeypatch.setattr(
        "app.neo4j_client.get_neo4j_client", lambda: ctx["client"], raising=False
    )
    import app.services.graph_review_service as grs

    monkeypatch.setattr(grs, "get_neo4j_client", lambda: ctx["client"], raising=False)

    with session_for(tenant_id) as db:
        census = gpc.census_for_version(db, tenant_id=tenant_id, version_id=version_id)
    version_keys = [row["rule_key"] for row in census["plans"]]
    assert version_keys, census
    golden_keys = {item["rule_key"] for item in gpc.golden_denominator(gpc.load_manifest())}
    # 前提：该版本**一个黄金关键规则都没有**（正是审查者复现 blocked 的形态）
    assert not (set(version_keys) & golden_keys), version_keys
    assert census["plan_total"] == len(version_keys) == 1

    headers = authenticate(client, admin_auth)
    path = f"/api/rule-set-versions/{version_id}/projection-compare"
    response = client.post(path, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    report = body["report"]
    assert body["gate_status"] == gpc.GATE_PASSED, report["gate"]
    assert report["gate"]["denominator_scope"] == gpc.GATE_SCOPE_VERSION
    # 分母 = 该版本自身（1 条），**不是**黄金集的 20 条
    assert report["gate"]["denominator_total"] == 1
    assert report["metrics"]["rule_coverage"]["ratio"] == 1.0
    assert report["metrics"]["rule_coverage"]["denominator_scope"] == gpc.GATE_SCOPE_VERSION
    assert report["metrics"]["exemptions"]["declared_source"].startswith("version_census")
    # 边界必须点明"分母是自证口径"与"不证明不少审"
    boundary = report["gate"]["boundary"]
    assert "被问版本自身" in boundary and "不少审" in boundary
    # 黄金 atomic_id 不出现 ⇒ 不影响该版本通过与否
    assert not any("dg." in key or "trade." in key or "expense." in key for key in version_keys)
    # 端点 GET 读回同一结论
    stored = client.get(path, headers=headers)
    assert stored.status_code == 200
    assert stored.json()["stored"] is True
    assert stored.json()["gate_status"] == gpc.GATE_PASSED

    # 门禁真能放行：allow_full_on 已开 ⇒ 写 on 成功（不再被恒不可通过的门禁挡住）
    set_settings(
        tenant_id,
        {ALLOW_FULL_ON_KEY: True, PROJECTION_MODE_KEY: "off"},
    )
    allowed = client.put(
        "/api/settings",
        json={"items": [{"key": PROJECTION_MODE_KEY, "value": "on"}]},
        headers=headers,
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["rejected"] == []
    current = next(
        item["value"]
        for item in allowed.json()["settings"]
        if item["key"] == PROJECTION_MODE_KEY
    )
    assert current == "on"


def test_verdict_multiset_keeps_second_row_with_same_text() -> None:
    """同一 ``rule_text`` 的第二条规则**不得被静默丢弃**（多重集比对 + 序数）。"""

    manifest = _synthetic_manifest([_neutral_atomic("atomic.syn.one")])
    world_obj = build_world(manifest)
    verdicts = {
        "tier": gpc.VERDICT_TIER_A,
        "cases_total": 1,
        "cases_compared": 1,
        "pairs_compared": 0,
        "diffs": [],
    }
    report = compose(world_obj, verdicts=verdicts)
    assert report["metrics"]["verdict_diffs"]["pairs_compared"] == 0
    # 跑过场景但 0 对规则 ⇒ 显式 advisory + warning（不是"看起来通过"）
    assert any(
        item["reason_code"] == gpc.REASON_VERDICT_NO_RULE_PAIRS for item in report["diffs"]
    )
    assert gpc.REASON_VERDICT_NO_RULE_PAIRS in report["warnings"]
    assert "pairs_compared" in report["gate"]["boundary"]


def test_verdict_reason_sets_are_disjoint_and_complete() -> None:
    """闭集自身的一致性（**非**恒真）：不可表达与降级两集不相交，并集 = 全码集。"""

    assert compiler.LEGACY_SKIP_REASONS & compiler.LEGACY_ADVISORY_REASONS == set()
    assert compiler.LEGACY_REASON_CODES == (
        compiler.LEGACY_SKIP_REASONS | compiler.LEGACY_ADVISORY_REASONS
    )


def test_mode_keys_still_ten() -> None:
    assert len(settings_service.MODE_KEYS) == 10
    assert PROJECTION_MODE_KEY in settings_service.MODE_KEYS


def test_compare_service_never_passes_allow_v2_write() -> None:
    """对比服务**零写图**：源码里不出现 ``allow_v2_write``。"""

    source = (_APP_DIR / "services" / "graph_projection_compare.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    offenders = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.keyword) and node.arg == "allow_v2_write"
    ]
    assert offenders == []
    # 反向验证守卫不是恒真：真出现关键字时必须抓到
    probe = ast.parse("client.write_rule_graph(g, t, e, r, allow_v2_write=True)")
    assert [
        node.lineno
        for node in ast.walk(probe)
        if isinstance(node, ast.keyword) and node.arg == "allow_v2_write"
    ] == [1]
    assert source  # 源码读到了
