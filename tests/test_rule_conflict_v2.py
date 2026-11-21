# -*- coding: utf-8 -*-
"""Task E2.5 / C2+C3：编译器新阶段 ``semantic_dedup`` 与旧链路替换的 DB 用例。

**独立脚本入口**（无 DB 时只跑纯函数段）：:

    backend/.venv/bin/python tests/test_rule_conflict_v2.py

语义去重的**纯库**契约在 ``tests/test_rule_semantic_dedup.py``；本文件只测"落库之后
世界是什么样"：阶段行、Finding、proposal/impact、发布门、旧链路两条路径与导入期合并。

覆盖（计划 §10）：阶段在自修复之后只跑一次 / 批级行每 attempt 一行 / 候选级行按命中候选 /
LLM 失败与非法 JSON 降级且**旧 Finding 仍 open** / 缺对 ⇒ undecided 非 distinct /
预算耗尽与桶溢出产 blocking ``dedup_incomplete`` / incomplete Finding 重跑 touch 非新增 /
被 ``verified_resolved`` 后再检出 reopen / 已裁决对产预期 Finding / distinct 不产 Finding /
配对指纹与顺序无关 / duplicate 不合并不改候选 / duplicate Finding 带 proposal+impact /
跨 scope 冲突端到端 / 旧检测器超预算报 incomplete 而非静默截断 / 旧检测器失败保留 defects /
旧检测器成功写后才清 / 导入不合并 30/45 天规则 / 导入同句式异字段不合并 /
flag off 行为逐字节不变 / E2.7 门因 ``semantic_dedup`` incomplete 拒绝发布 /
prompt 键注册齐全 / 幂等版本与 KNOB 进 config hash / 配对 Finding 租户隔离 /
去重模块内无 delete 或 status 写（源码扫描）。
"""

from __future__ import annotations

import ast as py_ast
import inspect
import os
import sys
import traceback
import uuid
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

if not os.environ.get("DATABASE_URL") and os.environ.get("TEST_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]

import pytest  # noqa: E402

import rule_compiler_world as rcw  # noqa: E402
from db_safety import EXIT_CODE_UNSAFE_DATABASE  # noqa: E402
from rule_compiler_world import world  # noqa: E402,F401  (pytest 夹具)
from app.models import Rule, RuleCompilationStage, RuleFinding, RuleSet  # noqa: E402
from app.services import rule_compiler as rc  # noqa: E402
from app.services import rule_conflict_detector as detector  # noqa: E402
from app.services import rule_dedup_v2 as dedup  # noqa: E402
from app.services import rule_import_service as importer  # noqa: E402
from app.services import rule_compiler_stages as stages  # noqa: E402
from app.services import rule_lifecycle_service as lifecycle  # noqa: E402
from app.services.rule_compiler_prompts import CompilerPrompts  # noqa: E402
from app.prompt_templates import PROMPT_META, PROMPT_TEMPLATES  # noqa: E402

World = rcw.World
SEMANTIC_DEDUP = stages.SEMANTIC_DEDUP_STAGE
DEDUP_REASONS = (
    "duplicate_statement",
    "threshold_overlap",
    "threshold_conflict",
    "obligation_conflict",
    "semantic_conflict",
    "dedup_incomplete",
)


# ============================================================================
# 夹具：两条**结构相似但语义不同**的候选（同一对象同一字段、不同阈值）
# ============================================================================

ALPHA_30 = {
    "statement": "alpha interval must not exceed 30",
    "subject": {"object_type": "alpha_form", "field": "alpha_days"},
    "object": {"literal": 30, "unit": "day"},
    "obligation": "compare",
    "operator": "le",
    "condition": [],
    "exceptions": [],
    "quantifier": "one",
    "unit": "day",
    "evidence_requirements": [
        {"need_id": "need.alpha.start", "object_type": "alpha_receipt", "field": "start_date"},
    ],
    "execution_hint": "deterministic",
}
ALPHA_45 = dict(ALPHA_30, statement="alpha interval must not exceed 45", object={"literal": 45, "unit": "day"})
ALPHA_30_TWIN = dict(ALPHA_30)
ALPHA_OTHER_FIELD = {
    "statement": "alpha form requires beta signature",
    "subject": {"object_type": "alpha_form", "field": "beta_signature"},
    "object": {"object_type": "alpha_form", "field": "beta_signature"},
    "obligation": "require",
    "operator": "exists",
    "condition": [],
    "exceptions": [],
    "quantifier": "one",
    "evidence_requirements": [
        {"need_id": "need.alpha.beta", "object_type": "alpha_form", "field": "beta_signature"},
    ],
    "execution_hint": "hybrid",
}


def two_candidate_script(*specs: Mapping[str, Any]) -> list[Any]:
    """parser → splitter → critic（全 pass）：候选按输入顺序编号。"""

    body = [dict(spec) for spec in specs]
    return [
        rcw.parser_response(*[dict(item, clause_id=f"c{i}") for i, item in enumerate(body, 1)]),
        rcw.splitter_response(*[dict(item, source_no=i) for i, item in enumerate(body, 1)]),
        rcw.critic_response(*[rcw.critic_verdict(i) for i in range(1, len(body) + 1)]),
    ]


def dedup_response(*verdicts: Mapping[str, Any]) -> dict[str, Any]:
    return {"verdicts": [dict(item) for item in verdicts]}


#: 一对**必须交 LLM** 的候选（同一对象类型、字段不同、无条件）：不会命中确定性层。
LLM_PAIR = (ALPHA_30, ALPHA_OTHER_FIELD)


# ============================================================================
# 阶段行与 Finding：成功路径
# ============================================================================


def test_stage_runs_once_after_self_repair_and_writes_batch_row(world: World) -> None:
    require_db()
    compiled = rcw.compile_for(
        world,
        responses=two_candidate_script(*LLM_PAIR)
        + [dedup_response({"pair_id": "c1|c2", "verdict": "distinct", "confidence": 0.9})],
        tenant_id=rcw.new_tenant("e25-stage"),
        texts=("alpha 30", "alpha other"),
    )
    assert compiled.outcome.state == "resolving"
    batch = [
        row
        for row in compiled.stage_rows(SEMANTIC_DEDUP)
        if row.candidate_id is None
    ]
    assert len(batch) == 1, "批级行每 attempt 只能一行"
    assert int(batch[0].attempt) == 1
    assert batch[0].status == "ok"
    payload = batch[0].payload
    assert payload["pairs_total"] == 1
    assert payload["incomplete"] is False and payload["incomplete_reasons"] == []
    assert payload["verdict_counts"] == {"distinct": 1}
    assert payload["distinct_pairs"] == ["c1|c2"]
    # distinct 只进 stage payload（R2：本轮不建表）
    assert not [
        finding for finding in compiled.findings() if finding.reason_code in DEDUP_REASONS
    ]
    # 阶段顺序：semantic_dedup 必须在 finding（终局）之前；self_repair 若首轮即通过，
    # 其 skipped 行由 finalize 补写（created_at 晚于 semantic_dedup），顺序断言只看 finding。
    stages_in_order = [row.stage for row in compiled.stages() if row.candidate_id is None]
    assert stages_in_order.index(SEMANTIC_DEDUP) < stages_in_order.index("finding")


def test_stage_operates_on_repair_leaves_not_parents(world: World) -> None:
    """§8：去重作用于**叶子候选**——自修复一轮后判的是子候选，不是父候选。"""

    compiled = rcw.compile_for(
        world,
        responses=[
            rcw.parser_response(dict(rcw.BROKEN_SPEC, clause_id="c1")),
            rcw.splitter_response(dict(rcw.BROKEN_SPEC, source_no=1)),
            rcw.critic_response(rcw.critic_verdict(1)),
            rcw.repair_response(rcw.repair_item(1, rcw.RULE_SPEC, changed_paths=["$.operator"])),
            rcw.critic_response(rcw.critic_verdict(2)),
            dedup_response({"pair_id": "c2|c2", "verdict": "distinct"}),
        ],
        tenant_id=rcw.new_tenant("e25-leaves"),
    )
    assert compiled.outcome.repair_rounds == 1
    payload = compiled.stage_payload(SEMANTIC_DEDUP)
    assert payload["rules_indexed"] == 1, "只索引叶子候选（子候选），不含已废弃的父候选"
    batch = [row for row in compiled.stage_rows(SEMANTIC_DEDUP) if row.candidate_id is None]
    assert len(batch) == 1 and int(batch[0].attempt) == 1
    assert compiled.candidate(1).status == "self_repairing"


def test_deterministic_threshold_conflict_produces_expected_finding(world: World) -> None:
    """黄金集同形：同 (object_type, field) 不同阈值 ⇒ 确定性 threshold_conflict（不调 LLM）。"""

    compiled = rcw.compile_for(
        world,
        responses=two_candidate_script(ALPHA_30, ALPHA_45),
        tenant_id=rcw.new_tenant("e25-threshold"),
        texts=("alpha 30", "alpha 45"),
    )
    payload = compiled.stage_payload(SEMANTIC_DEDUP)
    assert payload is not None
    assert payload["deterministic_decided"] == 1 and payload["llm_decided"] == 0
    assert payload["incomplete"] is False
    findings = {
        finding.reason_code: finding
        for finding in compiled.findings()
        if finding.reason_code in DEDUP_REASONS
    }
    conflict = findings["threshold_conflict"]
    assert conflict.type == "logical_contradiction"
    assert conflict.severity == "error" and conflict.blocking is True
    assert conflict.target_kind == "candidate"
    assert conflict.cluster_key and len(conflict.cluster_key) == 64
    # target_ref / discriminator：与顺序无关（取指纹较小者）——用 E1.2 的指纹算法逐字复算
    from app.services.rule_lifecycle_hash import compute_finding_fingerprint

    fingerprints = sorted(row.fingerprint for row in compiled.candidates())
    assert conflict.target_ref == fingerprints[0]
    assert conflict.fingerprint == compute_finding_fingerprint(
        finding_type="logical_contradiction",
        reason_code="threshold_conflict",
        target_kind="candidate",
        target_ref=fingerprints[0],
        discriminator="|".join(fingerprints),
    )
    # 指纹逐字复算（E1.2 的 discriminator 是**升序拼接**，因此同一对无论左右顺序指纹相同）
    assert fingerprints == sorted(fingerprints)
    impact = conflict.impact
    assert impact["detection_layer"] in (
        "signature",
        "side_field",
        "cross_side_field",
        "clause",
        "object_type",
        "operator_object_type",
        "literal_set",
    )
    assert impact["decided_by"] == "deterministic"
    assert impact["affected_candidate_ids"]
    assert len(impact) >= 15


def test_duplicate_finding_carries_proposal_and_never_merges(world: World) -> None:
    """Q10：重复只出 Finding + proposal + impact，**不物理合并、不改候选**。"""

    compiled = rcw.compile_for(
        world,
        responses=two_candidate_script(ALPHA_30, ALPHA_30_TWIN),
        tenant_id=rcw.new_tenant("e25-dup"),
        texts=("alpha 30", "alpha 30 twin"),
    )
    payload = compiled.stage_payload(SEMANTIC_DEDUP)
    assert payload["deterministic_decided"] == 1
    candidates = compiled.candidates()
    assert len(candidates) == 2, "重复候选不得被物理合并"
    findings = [
        finding
        for finding in compiled.findings()
        if finding.reason_code == "duplicate_statement"
    ]
    assert len(findings) == 1
    duplicate = findings[0]
    assert (duplicate.type, duplicate.severity, duplicate.blocking) == (
        "redundant",
        "warning",
        False,
    )
    proposal = duplicate.proposals[0]
    assert proposal["kind"] == "reject"
    assert proposal["target_ref"] != proposal["survivor_ref"]
    assert set(proposal["merge_plan"]) == {
        "survivor",
        "merged",
        "scope_union",
        "evidence_requirements",
        "conflict_free",
    }
    assert duplicate.recommended_action == "reject"
    assert duplicate.impact["risk_level"] in ("low", "medium")
    assert duplicate.impact["manual_touch_saved"] == 1


def test_candidate_rows_only_for_non_distinct_hits(world: World) -> None:
    compiled = rcw.compile_for(
        world,
        responses=two_candidate_script(ALPHA_30, ALPHA_OTHERS_FIELD_SPEC())
        + [
            dedup_response(
                {"pair_id": "c1|c2", "verdict": "overlap", "confidence": 0.7}
            )
        ],
        tenant_id=rcw.new_tenant("e25-rows"),
        texts=("alpha 30", "alpha other"),
    )
    rows = [row for row in compiled.stage_rows(SEMANTIC_DEDUP) if row.candidate_id]
    assert len(rows) == 2, "命中的两个候选各一行"
    for row in rows:
        assert row.payload["pair_count"] == 1
        assert row.payload["truncated"] is False
        assert row.payload["verdicts"] == ["overlap"]
    overlap = [
        finding for finding in compiled.findings() if finding.reason_code == "threshold_overlap"
    ]
    assert len(overlap) == 1 and overlap[0].type == "boundary_overlap"


def ALPHA_OTHERS_FIELD_SPEC() -> dict[str, Any]:
    return dict(ALPHA_OTHER_FIELD)


# ============================================================================
# 失败 / 漏项 / incomplete：绝不清旧 Finding
# ============================================================================


def _open_blocking_finding(compiled: Any) -> Any:
    rows = [
        finding
        for finding in compiled.findings()
        if finding.blocking and finding.status == "open"
    ]
    assert rows, "需要一条预置的 open blocking Finding"
    return rows[0]


def test_llm_failure_keeps_old_finding_open_and_run_not_ready(world: World) -> None:
    """⑤ 取证：注入 LLMError ⇒ 旧 Finding 仍 open、``reopen_count`` 不变、run 未 ready。"""

    tenant = rcw.new_tenant("e25-llmfail")
    first = rcw.compile_for(
        world,
        responses=two_candidate_script(ALPHA_30, ALPHA_OTHERS_FIELD_SPEC()),
        tenant_id=tenant,
        texts=("alpha 30", "alpha other"),
    )
    seeded = [
        finding
        for finding in first.findings()
        if finding.reason_code in DEDUP_REASONS and finding.status == "open"
    ]
    assert seeded == [] or seeded  # 首次可能没有 dedup Finding；下面显式造一条阻塞项
    # 造一条 open blocking 的 dedup_incomplete（模拟"上一轮 incomplete 未处理"）
    from app.schemas.rule_lifecycle import FindingUpsertInput

    with rcw.session_for(tenant) as db:
        lifecycle.upsert_finding(
            db,
            tenant_id=tenant,
            incoming=FindingUpsertInput(
                rule_set_id=first.rule_set_id,
                run_id=first.outcome.run_id,
                finding_type="uncertainty",
                reason_code="dedup_incomplete",
                target_kind="run",
                target_ref="seed-run",
                severity="error",
                blocking=True,
                discriminator="dedup_incomplete:seeded",
            ),
        )
        db.commit()
        seed = (
            db.query(RuleFinding)
            .filter(
                RuleFinding.tenant_id == tenant,
                RuleFinding.reason_code == "dedup_incomplete",
                RuleFinding.target_ref == "seed-run",
            )
            .one()
        )
        seed_id, reopen_before = seed.id, int(seed.reopen_count)

    from app.llm_client import LLMError

    failed = rcw.compile_for(
        world,
        # 编译器的 LLM 调用带一次错误重试 ⇒ 注入两次失败才能拿到 llm_unavailable
        responses=two_candidate_script(*LLM_PAIR)
        + [LLMError("upstream 503"), LLMError("upstream 503")],
        tenant_id=tenant,
        texts=("alpha 30", "alpha other"),
        rule_set_id=first.rule_set_id,
        force=True,
        content_hash="e25-llm-failure",
    )
    assert failed.outcome.state == "resolving"
    payload = failed.stage_payload(SEMANTIC_DEDUP)
    assert payload["incomplete"] is True
    assert "dedup_llm_failed" in payload["incomplete_reasons"]
    batch = [row for row in failed.stage_rows(SEMANTIC_DEDUP) if row.candidate_id is None]
    assert batch[0].status == "degraded"
    # 该页每一对都是 undecided（blocking uncertainty），绝不是 distinct
    undecided = [
        finding
        for finding in failed.findings()
        if finding.reason_code == "dedup_incomplete" and finding.blocking
    ]
    assert undecided, "LLM 失败必须产出 blocking 的 dedup_incomplete"
    assert all(finding.type == "uncertainty" for finding in undecided)
    with rcw.session_for(tenant) as db:
        seed = db.get(RuleFinding, seed_id)
        assert seed is not None and seed.status == "open", "旧 Finding 不得被清或关闭"
        assert int(seed.reopen_count) == reopen_before
    run = failed.run()
    assert run is not None and run.status not in ("ready_to_publish",)


def test_invalid_json_and_missing_pairs_degrade_to_undecided(world: World) -> None:
    compiled = rcw.compile_for(
        world,
        responses=two_candidate_script(*LLM_PAIR)
        + [{"verdicts": []}],  # 合法 JSON 但漏了该对 ⇒ 漏项（绝不当 distinct）
        tenant_id=rcw.new_tenant("e25-missing"),
        texts=("alpha 30", "alpha other"),
    )
    payload = compiled.stage_payload(SEMANTIC_DEDUP)
    assert payload["incomplete"] is True
    assert "dedup_adjudication_missing_pairs" in payload["incomplete_reasons"]
    assert payload["verdict_counts"] == {"undecided": 1}
    assert "distinct" not in payload["verdict_counts"]
    reasons = {finding.reason_code for finding in compiled.findings()}
    assert "dedup_incomplete" in reasons
    assert "threshold_conflict" not in reasons, "漏项不得被确定性层顶替成冲突"


def test_pair_budget_exhaustion_is_reported_not_silently_truncated(world: World) -> None:
    """超预算 ⇒ stage 行 ``pairs_truncated`` + run 级 blocking ``dedup_incomplete``。"""

    tenant = rcw.new_tenant("e25-budget")
    rcw.set_settings(tenant, {stages.DEDUP_MAX_CANDIDATE_PAIRS_KNOB: 50})
    specs = [
        dict(ALPHA_30, statement=f"alpha limit {index}", object={"literal": index, "unit": "day"})
        for index in range(1, 13)
    ]
    compiled = rcw.compile_for(
        world,
        responses=two_candidate_script(*specs),
        tenant_id=tenant,
        texts=tuple(f"alpha {index}" for index in range(1, 13)),
    )
    payload = compiled.stage_payload(SEMANTIC_DEDUP)
    assert payload["max_candidate_pairs"] == 50
    assert payload["pairs_total"] == 50
    assert payload["pairs_truncated"] is True
    assert payload["truncated_layers"] == ["pair_budget"]
    assert "dedup_pair_budget_exhausted" in payload["incomplete_reasons"]
    blocking = [
        finding
        for finding in compiled.findings()
        if finding.reason_code == "dedup_incomplete"
        and finding.target_kind == "run"
        and finding.blocking
    ]
    assert blocking and blocking[0].recommended_action == "recompile"
    assert blocking[0].attempt_count >= 0
    assert "dedup_pair_budget_exhausted" in blocking[0].impact["incomplete_reasons"]


def test_bucket_overflow_is_reported_as_incomplete(world: World, monkeypatch) -> None:
    """桶度守卫常量不开放调参：这里把常量与收集预算临时压小，验证 stage 行的**上报链路**
    （常量本身的语义在 ``tests/test_rule_semantic_dedup.py`` 覆盖）。"""

    from app.services import rule_semantic_index as index_mod

    monkeypatch.setattr(rc, "MAX_BUCKET_RULES", 2)
    # 收集预算压到 1：桶内对数放不下 ⇒ 必走"切分失败 → 截断 + 上报"链路
    monkeypatch.setattr(index_mod, "collection_cap_for", lambda max_pairs: 1)
    compiled = rcw.compile_for(
        world,
        responses=two_candidate_script(ALPHA_30, ALPHA_30_TWIN, ALPHA_30_TWIN),
        tenant_id=rcw.new_tenant("e25-overflow"),
        texts=("alpha 30", "alpha 30 twin", "alpha 30 twin 2"),
    )
    payload = compiled.stage_payload(SEMANTIC_DEDUP)
    assert payload["incomplete"] is True
    assert "dedup_bucket_overflow" in payload["incomplete_reasons"]
    assert payload["bucket_overflow"], "桶溢出必须结构化上报（含丢失对数）"
    assert set(payload["bucket_overflow"][0]) == {
        "key",
        "degree",
        "kept",
        "dropped_layer",
        "dropped_pairs",
    }
    assert payload["bucket_overflow"][0]["dropped_pairs"] > 0
    assert payload["pairs_generated"] >= 1, "截断后仍要送出装得下的那些对"
    assert payload["pairs_generated"] - payload["pairs_total"] >= 0


def test_incomplete_finding_touches_instead_of_duplicating(world: World) -> None:
    tenant = rcw.new_tenant("e25-touch")
    rule_set = None
    fingerprints: list[str] = []
    for _ in range(2):
        compiled = rcw.compile_for(
            world,
            responses=two_candidate_script(*LLM_PAIR)
            + [dedup_response({"pair_id": "c1|c2", "verdict": "maybe"})],
            tenant_id=tenant,
            texts=("alpha 30", "alpha other"),
            rule_set_id=rule_set,
            force=True,
            content_hash="e25-touch-content",
        )
        rule_set = compiled.rule_set_id
        second_run_id = str(compiled.outcome.run_id)
        fingerprints.append(second_run_id)
    with rcw.session_for(tenant) as db:
        rows = (
            db.query(RuleFinding)
            .filter(
                RuleFinding.tenant_id == tenant,
                RuleFinding.rule_set_id == rule_set,
                RuleFinding.reason_code == "dedup_incomplete",
                RuleFinding.target_kind == "run",
            )
            .all()
        )
        assert len(rows) == 1, "同指纹必须 touch 而不是新增"
        assert int(rows[0].reopen_count) == 0, "open 状态下再检出不算 reopen"
        assert str(rows[0].run_id) == str(second_run_id), "touch 必须把 run 指到最近一次检出"


def test_verified_resolved_incomplete_reopens_on_refind(world: World) -> None:
    tenant = rcw.new_tenant("e25-reopen")
    first = rcw.compile_for(
        world,
        responses=two_candidate_script(*LLM_PAIR)
        + [dedup_response({"pair_id": "c1|c2", "verdict": "maybe"})],
        tenant_id=tenant,
        texts=("alpha 30", "alpha other"),
        content_hash="e25-reopen-content",
    )
    with rcw.session_for(tenant) as db:
        row = (
            db.query(RuleFinding)
            .filter(
                RuleFinding.tenant_id == tenant,
                RuleFinding.run_id == first.outcome.run_id,
                RuleFinding.reason_code == "dedup_incomplete",
                RuleFinding.target_kind == "run",
            )
            .one()
        )
        lifecycle.transition_finding(
            db,
            tenant_id=tenant,
            finding_id=row.id,
            target_status="verified_resolved",
            reason_code="verification_passed",
            expected_statuses=("open",),
        )
        db.commit()
        finding_id = row.id
    second = rcw.compile_for(
        world,
        responses=two_candidate_script(*LLM_PAIR)
        + [dedup_response({"pair_id": "c1|c2", "verdict": "maybe"})],
        tenant_id=tenant,
        texts=("alpha 30", "alpha other"),
        rule_set_id=first.rule_set_id,
        force=True,
        content_hash="e25-reopen-content",
    )
    assert second.outcome.state == "resolving"
    with rcw.session_for(tenant) as db:
        row = db.get(RuleFinding, finding_id)
        assert row is not None
        assert row.status == "open", "再次检出必须 reopen 同一行"
        assert int(row.reopen_count) == 1


# ============================================================================
# 发布门（E2.7 机械依赖：stage 行是独立事实源）
# ============================================================================


def test_publish_gate_denies_incomplete_semantic_dedup(world: World) -> None:
    tenant = rcw.new_tenant("e25-gate")
    compiled = rcw.compile_for(
        world,
        responses=two_candidate_script(*LLM_PAIR)
        + [dedup_response({"pair_id": "c1|c2", "verdict": "maybe"})],
        tenant_id=tenant,
        texts=("alpha 30", "alpha other"),
    )
    run_id = compiled.outcome.run_id
    assert run_id is not None
    with rcw.session_for(tenant) as db:
        gate = lifecycle.evaluate_publish_gate(
            db,
            tenant_id=tenant,
            run_id=run_id,
            rule_set_id=compiled.rule_set_id,
        )
        assert gate.passed is False
        assert "semantic_dedup_incomplete" in gate.violations
        with pytest.raises(lifecycle.PublishGateBlocked):
            lifecycle.mark_ready_to_publish(
                db,
                tenant_id=tenant,
                run_id=run_id,
                rule_set_id=compiled.rule_set_id,
            )
        db.rollback()

    # 把 run 级 blocking Finding 全部 verdict 成 resolved：门**仍然**拒绝（独立事实源）
    with rcw.session_for(tenant) as db:
        rows = (
            db.query(RuleFinding)
            .filter(
                RuleFinding.tenant_id == tenant,
                RuleFinding.run_id == run_id,
                RuleFinding.blocking.is_(True),
                RuleFinding.status == "open",
            )
            .all()
        )
        assert rows
        for row in rows:
            lifecycle.transition_finding(
                db,
                tenant_id=tenant,
                finding_id=row.id,
                target_status="verified_resolved",
                reason_code="verification_passed",
                expected_statuses=("open",),
            )
        db.commit()
    with rcw.session_for(tenant) as db:
        gate = lifecycle.evaluate_publish_gate(
            db, tenant_id=tenant, run_id=run_id, rule_set_id=compiled.rule_set_id
        )
        assert gate.passed is False
        assert "semantic_dedup_incomplete" in gate.violations
        assert "open_blocking_finding" not in gate.violations


def test_every_page_is_adjudicated_even_beyond_the_payload_cap(world: World) -> None:
    """审查阻塞 1 回归：``_MAX_PAYLOAD_ITEMS`` 只能截断**载荷明细**，绝不能中断裁决循环。

    16 条候选（默认 KNOB）⇒ 120 对必须全部裁决；再用 ``dedup_pairs_per_call=4`` 把页数
    顶到 69 页（> 50 页载荷上限），此时 ``pages`` 列表被截断但 ``pairs_adjudicated``
    仍必须等于 ``pairs_total``（修复前这里只裁决前 50 页且报 incomplete=false）。
    """

    def spec(index: int) -> dict[str, Any]:
        return {
            "statement": f"alpha rule number {index} about field {index}",
            "subject": {"object_type": "alpha_form", "field": f"field_{index}"},
            "object": {"object_type": "alpha_form", "field": f"field_{index}", "literal": index},
            "obligation": "compare",
            "operator": "le",
            "condition": [],
            "exceptions": [],
            "quantifier": "one",
            "unit": "day",
            "evidence_requirements": [
                {"need_id": f"need.alpha.{index}", "object_type": "alpha_form", "field": f"field_{index}"}
            ],
            "execution_hint": "deterministic",
        }

    def corpus(count: int) -> list[dict[str, Any]]:
        return [spec(index) for index in range(count)]

    # ① 16 条候选 / 默认 KNOB：120 对，全部裁决，载荷未截断
    tenant = rcw.new_tenant("e25-pages-default")
    specs = corpus(16)
    llm = rcw.FakeLLM(two_candidate_script(*specs), dedup_default="distinct")
    compiled = rcw.compile_for(
        world,
        responses=[],
        llm=llm,
        tenant_id=tenant,
        texts=tuple(f"alpha {index}" for index in range(16)),
    )
    payload = compiled.stage_payload(SEMANTIC_DEDUP)
    assert payload["pairs_total"] == 16 * 15 // 2 == 120
    assert payload["pairs_adjudicated"] == payload["pairs_total"] == 120
    assert payload["pairs_unadjudicated"] == 0
    assert payload["pages_truncated"] is False
    assert payload["incomplete"] is False

    # ② 24 条候选 / 单批 4 对：69 页 > 50 页载荷上限 ⇒ 载荷截断但裁决仍完整
    tenant = rcw.new_tenant("e25-pages-many")
    specs = corpus(24)
    rcw.set_settings(tenant, {stages.DEDUP_PAIRS_PER_CALL_KNOB: 4})
    llm = rcw.FakeLLM(two_candidate_script(*specs), dedup_default="distinct")
    compiled = rcw.compile_for(
        world,
        responses=[],
        llm=llm,
        tenant_id=tenant,
        texts=tuple(f"alpha {index}" for index in range(24)),
    )
    payload = compiled.stage_payload(SEMANTIC_DEDUP)
    assert payload["pairs_total"] == 24 * 23 // 2 == 276
    # ★ 头号断言：载荷截断不得吞掉裁决（修复前这里只裁决前 50 页 = 200 对）
    assert payload["pairs_adjudicated"] == payload["pairs_total"] == 276, (
        "载荷截断不得吞掉裁决"
    )
    assert payload["pairs_unadjudicated"] == 0
    assert payload["llm_pages"] == 69 and payload["pages_total"] == 69
    assert payload["pages_truncated"] is True
    assert len(payload["pages"]) == 50
    assert payload["llm_calls"] == 69
    assert payload["incomplete"] is False


def test_publish_gate_semantic_dedup_check_is_run_scoped(world: World) -> None:
    """审查阻塞 3 回归：一条历史 incomplete 行不得永久毒化整个规则集。

    run A 漏项（incomplete）→ 同规则集 run B 完整 ⇒ **run B 可发布**，run A 仍不可。
    """

    tenant = rcw.new_tenant("e25-gate-scope")
    rule_set: uuid.UUID | None = None
    run_ids: list[uuid.UUID] = []
    for verdict, content in (("maybe", "e25-gate-scope-a"), ("distinct", "e25-gate-scope-b")):
        compiled = rcw.compile_for(
            world,
            responses=two_candidate_script(*LLM_PAIR)
            + [dedup_response({"pair_id": "c1|c2", "verdict": verdict, "confidence": 0.8})],
            tenant_id=tenant,
            texts=("alpha 30", "alpha other"),
            rule_set_id=rule_set,
            force=True,
            content_hash=content,
        )
        assert compiled.outcome.run_id is not None
        run_ids.append(compiled.outcome.run_id)
        rule_set = compiled.rule_set_id
    run_a, run_b = run_ids
    with rcw.session_for(tenant) as db:
        assert (
            db.query(RuleFinding)
            .filter(
                RuleFinding.tenant_id == tenant,
                RuleFinding.run_id == run_a,
                RuleFinding.reason_code == "dedup_incomplete",
                RuleFinding.blocking.is_(True),
            )
            .count()
            >= 1
        )
        # run A 的 incomplete 行确实在库里（且 run B 完整）
        assert (
            db.query(RuleCompilationStage)
            .filter(
                RuleCompilationStage.tenant_id == tenant,
                RuleCompilationStage.run_id == run_a,
                RuleCompilationStage.stage == SEMANTIC_DEDUP,
                RuleCompilationStage.payload["incomplete"].astext == "true",
            )
            .count()
            >= 1
        )
        assert (
            db.query(RuleCompilationStage)
            .filter(
                RuleCompilationStage.tenant_id == tenant,
                RuleCompilationStage.run_id == run_b,
                RuleCompilationStage.stage == SEMANTIC_DEDUP,
                RuleCompilationStage.payload["incomplete"].astext == "true",
            )
            .count()
            == 0
        )
        # 先把 A 的 blocking Finding 关掉：把"Finding 通道"清干净，只留 stage 行这条事实源
        for row in (
            db.query(RuleFinding)
            .filter(
                RuleFinding.tenant_id == tenant,
                RuleFinding.blocking.is_(True),
                RuleFinding.status == "open",
            )
            .all()
        ):
            lifecycle.transition_finding(
                db,
                tenant_id=tenant,
                finding_id=row.id,
                target_status="verified_resolved",
                reason_code="verification_passed",
                expected_statuses=("open",),
            )
        db.commit()
    with rcw.session_for(tenant) as db:
        gate_b = lifecycle.evaluate_publish_gate(
            db, tenant_id=tenant, run_id=run_b, rule_set_id=rule_set
        )
        assert "semantic_dedup_incomplete" not in gate_b.violations, gate_b.violations
        gate_a = lifecycle.evaluate_publish_gate(
            db, tenant_id=tenant, run_id=run_a, rule_set_id=rule_set
        )
        assert "semantic_dedup_incomplete" in gate_a.violations
        # E2.7（Q11-⑬）：本体门接线后，本用例的候选把 alpha_* 引成了 provisional
        # （首次观察，未达晋升阈值）⇒ ``ontology_ref_provisional_deterministic``。
        # 那是**另一条不变量**（E2.6 设计如此：provisional 不得作高风险执行依据），
        # 与本用例要证的"stage 行按 run 作用域"无关 ⇒ 先把它清干净再断言 run B 可发布。
        from app.models import OntologyCandidate

        blockers = lifecycle.evaluate_publish_gate(
            db, tenant_id=tenant, run_id=run_b, rule_set_id=rule_set
        ).ontology_blockers
        assert blockers, "本用例的前提：本体门确实挡住了 provisional 引用"
        for item in blockers:
            row = db.get(OntologyCandidate, uuid.UUID(str(item["candidate_id"])))
            assert row is not None
            row.status = "active"  # 人为清场：只为本用例隔离出 stage 行这条事实源
        db.flush()
        assert not lifecycle.evaluate_publish_gate(
            db, tenant_id=tenant, run_id=run_b, rule_set_id=rule_set
        ).ontology_blockers
        # run B 可发布（新的完整 run supersede 旧的 incomplete 行）
        assert lifecycle.mark_ready_to_publish(
            db, tenant_id=tenant, run_id=run_b, rule_set_id=rule_set
        ) == "ready_to_publish"
        db.commit()
    with rcw.session_for(tenant) as db:
        with pytest.raises(lifecycle.PublishGateBlocked):
            lifecycle.mark_ready_to_publish(
                db, tenant_id=tenant, run_id=run_a, rule_set_id=rule_set
            )
        db.rollback()


def test_pair_findings_are_tenant_scoped(world: World) -> None:
    tenant = rcw.new_tenant("e25-tenant-a")
    compiled = rcw.compile_for(
        world,
        responses=two_candidate_script(ALPHA_30, ALPHA_45),
        tenant_id=tenant,
        texts=("alpha 30", "alpha 45"),
    )
    assert compiled.findings()
    with rcw.session_for(world.tenant_a) as db:
        rows = (
            db.query(RuleFinding)
            .filter(RuleFinding.rule_set_id == compiled.rule_set_id)
            .all()
        )
        assert rows == []


# ============================================================================
# 幂等版本 / 配置哈希 / 提示词注册
# ============================================================================


def test_idempotency_version_and_knobs_enter_config_hash() -> None:
    # E2.6：新增 ontology_resolution 阶段 + 四个本体 KNOB ⇒ v3 → v4
    assert stages.COMPILER_IDEMPOTENCY_VERSION == 4
    base = {
        "pipeline_version": stages.COMPILER_PIPELINE_VERSION,
        "model_snapshot": {"client": "FakeLLM", "model": "m"},
        "prompt_snapshot": {},
        "skill_snapshot": (),
    }
    low = stages.build_compiler_config_hash(
        **base,
        settings=stages.normalize_settings({stages.DEDUP_MAX_CANDIDATE_PAIRS_KNOB: 50}),
    )
    high = stages.build_compiler_config_hash(
        **base,
        settings=stages.normalize_settings({stages.DEDUP_MAX_CANDIDATE_PAIRS_KNOB: 51}),
    )
    per_call = stages.build_compiler_config_hash(
        **base,
        settings=stages.normalize_settings({stages.DEDUP_PAIRS_PER_CALL_KNOB: 5}),
    )
    assert len({low, high, per_call}) == 3
    normalized = stages.normalize_settings(None)
    assert set(normalized) == set(stages.COMPILER_SETTING_KEYS)
    assert normalized[stages.DEDUP_MAX_CANDIDATE_PAIRS_KNOB] == 600
    assert normalized[stages.DEDUP_PAIRS_PER_CALL_KNOB] == 12
    clamped = stages.normalize_settings(
        {stages.DEDUP_MAX_CANDIDATE_PAIRS_KNOB: 1, stages.DEDUP_PAIRS_PER_CALL_KNOB: 9999}
    )
    assert clamped[stages.DEDUP_MAX_CANDIDATE_PAIRS_KNOB] == 50
    assert clamped[stages.DEDUP_PAIRS_PER_CALL_KNOB] == 40


def test_dedup_prompt_keys_are_registered_everywhere() -> None:
    keys = ("rule_compiler.dedup.system", "rule_compiler.dedup.user")
    for key in keys:
        assert key in stages.COMPILER_PROMPT_KEYS
        assert key in PROMPT_TEMPLATES and key in PROMPT_META
    snapshot = CompilerPrompts.resolve().snapshot()
    assert set(snapshot["templates"]) == set(stages.COMPILER_PROMPT_KEYS)
    assert len(stages.COMPILER_PROMPT_KEYS) == 12
    # 提示词正文不入快照
    body = CompilerPrompts.resolve().dedup_system
    assert body[:20] not in str(snapshot)
    # 四值闭集 + 「不得用不确定冒充 distinct」写进系统提示词
    assert "distinct" in body and "不确定" in body


def test_dedup_stage_source_never_deletes_or_writes_status() -> None:
    source = inspect.getsource(rc._run_semantic_dedup_stage)
    for forbidden in ("delete(", ".status =", "clear_"):
        assert forbidden not in source, forbidden
    tree = py_ast.parse(Path(rc.__file__).read_text(encoding="utf-8"))
    called = {
        node.func.attr
        for node in py_ast.walk(tree)
        if isinstance(node, py_ast.Call) and isinstance(node.func, py_ast.Attribute)
    }
    assert "delete" not in called


# ============================================================================
# C3：旧链路（冲突检测替换 + 导入期不再物理合并）
# ============================================================================


def _load_rules(db: Any, rule_set_id: uuid.UUID) -> list[Rule]:
    return (
        db.query(Rule)
        .filter(Rule.rule_set_id == rule_set_id)
        .order_by(Rule.rule_no)
        .all()
    )


def _legacy_rules(
    db: Any,
    tenant_id: uuid.UUID,
    specs: list[tuple[str, dict[str, Any]]],
) -> tuple[uuid.UUID, list[uuid.UUID]]:
    rule_set = RuleSet(
        tenant_id=tenant_id,
        name=f"e25-legacy-{uuid.uuid4().hex[:8]}",
        next_rule_no=len(specs) + 1,
    )
    db.add(rule_set)
    db.flush()
    rules: list[Rule] = []
    for index, (text, scope) in enumerate(specs, start=1):
        structure = {
            "condition": None,
            "assertion": {
                "source": {"doc_type": "alpha_form", "field": "alpha_days"},
                "operator": "小于等于",
                "target": {"field": "limit"},
            },
            "exceptions": [],
        }
        rule = Rule(
            tenant_id=tenant_id,
            rule_set_id=rule_set.id,
            rule_no=index,
            rule_text=text,
            scope=scope,
            doc_type="alpha_form",
            status="pending",
            enabled=False,
            structure=structure,
        )
        db.add(rule)
        rules.append(rule)
    db.flush()
    rule_ids = [rule.id for rule in rules]
    rule_set_id = rule_set.id
    db.commit()
    return rule_set_id, rule_ids


def _stub_llm(verdict: str = "distinct") -> Any:
    """旧链路 live 档的 LLM 替身：按提示词里的 pair_id 逐对作答（零网络）。"""

    return rcw.FakeLLM([], dedup_default=verdict)


def test_legacy_detector_finds_cross_scope_conflict_end_to_end(
    world: World, monkeypatch
) -> None:
    monkeypatch.setattr(detector, "get_llm_client", lambda: _stub_llm("conflict"))
    """③ 取证：scope.doc_types 不相交 + 同 (对象,字段) 不同阈值 ⇒ 端到端检出 1 条冲突。"""

    tenant = rcw.new_tenant("e25-cross-scope")
    rcw.set_settings(tenant, {dedup.LIFECYCLE_MODE_KEY: "on"})
    with rcw.session_for(tenant) as db:
        rule_set_id, rule_ids = _legacy_rules(
            db,
            tenant,
            [
                ("alpha interval must not exceed 30", {"doc_types": ["alpha_doc"]}),
                ("alpha interval must not exceed 45", {"doc_types": ["omega_doc"]}),
            ],
        )
        # 旧分组把两条规则分进两个单成员组 ⇒ 0 次 LLM、0 检出（这就是漏检根因）
        groups, _warnings, _truncated = detector._group_rules(_load_rules(db, rule_set_id))
        assert all(len(group) < 2 for _key, group in groups)
        result = detector.run_conflict_detection(db, tenant, str(rule_set_id))
    assert result["mode"] == "live"
    assert result["pairs_total"] == 1, "跨 scope 的两条必须成为候选（旧分组做不到）"
    assert result["total_conflicts"] == 1
    assert result["conflicts"][0]["type"] == "logical_contradiction"
    assert result["conflicts"][0]["severity"] == "error"
    assert "semantic_conflict" in result["conflicts"][0]["description"]
    assert result["detection_incomplete"] is False
    with rcw.session_for(tenant) as db:
        for rule in _load_rules(db, rule_set_id):
            assert rule.status == "pending" and rule.enabled is False
            assert any(d.get("type") == "logical_contradiction" for d in rule.defects)


def test_legacy_detector_reports_budget_exhaustion_as_incomplete(
    world: World, monkeypatch
) -> None:
    monkeypatch.setattr(detector, "get_llm_client", lambda: _stub_llm("distinct"))
    tenant = rcw.new_tenant("e25-legacy-budget")
    rcw.set_settings(
        tenant,
        {
            dedup.LIFECYCLE_MODE_KEY: "on",
            stages.DEDUP_MAX_CANDIDATE_PAIRS_KNOB: 50,
        },
    )
    with rcw.session_for(tenant) as db:
        rule_set_id, rule_ids = _legacy_rules(
            db,
            tenant,
            [
                (f"alpha interval must not exceed {index}", {"doc_types": ["alpha_doc"]})
                for index in range(30, 42)
            ],
        )
        for rule in _load_rules(db, rule_set_id):
            rule.defects = [
                {
                    "type": "logical_contradiction",
                    "severity": "error",
                    "description": "历史冲突",
                }
            ]
        db.commit()
        result = detector.run_conflict_detection(db, tenant, str(rule_set_id))
    assert result["mode"] == "live"
    assert result["pairs_total"] == 50, "预算封顶后只留 50 对（且已结构化上报）"
    assert result["truncated_layers"] == ["pair_budget"]
    assert "dedup_pair_budget_exhausted" in result["incomplete_reasons"]
    assert result["detection_incomplete"] is True
    assert result["cleared_rules"] == 0, "未完成时绝不清旧冲突"
    with rcw.session_for(tenant) as db:
        for rule in _load_rules(db, rule_set_id):
            assert "历史冲突" in [d.get("description") for d in rule.defects]
            assert rule.status == "pending"


def test_legacy_detector_keeps_state_when_llm_fails(world: World) -> None:
    tenant = rcw.new_tenant("e25-legacy-llm")
    rcw.set_settings(tenant, {dedup.LIFECYCLE_MODE_KEY: "on"})
    with rcw.session_for(tenant) as db:
        rule_set_id, rule_ids = _legacy_rules(
            db,
            tenant,
            [
                # 同对象类型但字段不同 ⇒ 不构成确定性裁决 ⇒ 走 LLM 页
                ("alpha interval must not exceed 30", {"doc_types": ["alpha_doc"]}),
                ("alpha other requirement", {"doc_types": ["alpha_doc"]}),
            ],
        )
        second = _load_rules(db, rule_set_id)[1]
        second.structure = {
            "condition": None,
            "assertion": {
                "source": {"doc_type": "alpha_form", "field": "beta_signature"},
                "operator": "存在",
                "target": {"field": "beta_signature"},
            },
            "exceptions": [],
        }
        for rule in _load_rules(db, rule_set_id):
            rule.defects = [
                {
                    "type": "logical_contradiction",
                    "severity": "error",
                    "description": "历史冲突",
                }
            ]
        db.commit()

        class _FailingLLM:
            def chat_json(self, messages, **_kwargs):
                from app.llm_client import LLMError

                raise LLMError("upstream 503")

        original = detector.get_llm_client
        detector.get_llm_client = lambda: _FailingLLM()
        try:
            result = detector.run_conflict_detection(db, tenant, str(rule_set_id))
        finally:
            detector.get_llm_client = original
    assert result["detection_incomplete"] is True
    assert "dedup_llm_failed" in result["incomplete_reasons"]
    assert result["total_conflicts"] == 0
    assert result["cleared_rules"] == 0
    with rcw.session_for(tenant) as db:
        for rule in _load_rules(db, rule_set_id):
            assert rule.status == "pending" and rule.enabled is False
            assert "历史冲突" in [d.get("description") for d in rule.defects]


def test_legacy_detector_writes_before_clearing(world: World, monkeypatch) -> None:
    monkeypatch.setattr(detector, "get_llm_client", lambda: _stub_llm("distinct"))
    """Q8b：写入失败 ⇒ 旧冲突必须原样保留（证明 clear 没有先跑）。"""

    tenant = rcw.new_tenant("e25-write-first")
    rcw.set_settings(tenant, {dedup.LIFECYCLE_MODE_KEY: "on"})
    with rcw.session_for(tenant) as db:
        rule_set_id, rule_ids = _legacy_rules(
            db,
            tenant,
            [
                ("alpha interval must not exceed 30", {"doc_types": ["alpha_doc"]}),
                ("alpha interval must not exceed 45", {"doc_types": ["alpha_doc"]}),
            ],
        )
        for rule in _load_rules(db, rule_set_id):
            rule.defects = [
                {"type": "logical_contradiction", "severity": "error", "description": "历史冲突"}
            ]
        db.commit()

        original = detector.apply_conflicts_as_defects

        def _boom(*_args, **_kwargs):
            raise RuntimeError("write failed")

        detector.apply_conflicts_as_defects = _boom
        try:
            with pytest.raises(RuntimeError):
                detector.run_conflict_detection(db, tenant, str(rule_set_id))
        finally:
            detector.apply_conflicts_as_defects = original
    with rcw.session_for(tenant) as db:
        for rule in _load_rules(db, rule_set_id):
            assert "历史冲突" in [d.get("description") for d in rule.defects]
            assert rule.status == "pending" and rule.enabled is False


def test_legacy_detector_shadow_reports_new_candidates_without_writing(world: World) -> None:
    tenant = rcw.new_tenant("e25-shadow")
    rcw.set_settings(tenant, {dedup.LIFECYCLE_MODE_KEY: "shadow"})
    with rcw.session_for(tenant) as db:
        rule_set_id, rule_ids = _legacy_rules(
            db,
            tenant,
            [
                ("alpha interval must not exceed 30", {"doc_types": ["alpha_doc"]}),
                ("alpha interval must not exceed 45", {"doc_types": ["omega_doc"]}),
            ],
        )
        result = detector.run_conflict_detection(db, tenant, str(rule_set_id))
    assert result["mode"] == "shadow" or result["shadow_pairs"]
    assert result["shadow_pairs"], "shadow 档必须报告新候选对"
    # 旧路径仍然负责写入：跨 scope 的两条规则在旧路径里检不出冲突
    assert result["total_conflicts"] == 0
    with rcw.session_for(tenant) as db:
        for rule in _load_rules(db, rule_set_id):
            # 旧路径没有任何冲突可写 ⇒ 规则**一个字节都不动**（原样 pending / 无缺陷）
            assert rule.status == "pending" and rule.enabled is False
            assert not rule.defects


def test_import_merge_off_is_byte_identical_and_live_refuses_jaccard_merge() -> None:
    """导入期去重：off 档逐字节不变（30/45 仍被合并）；live 档只合并**结构签名相同**的规则。"""

    def rule(text: str, scope: dict | None, structure: dict | None):
        from types import SimpleNamespace

        return SimpleNamespace(
            rule_text=text, scope=scope, structure=structure, doc_type="alpha_form", rule_no=1
        )

    days_30 = "alpha interval must not exceed 30"
    days_45 = "alpha interval must not exceed 45"
    structure_30 = {
        "condition": None,
        "assertion": {
            "source": {"doc_type": "alpha_form", "field": "alpha_days"},
            "operator": "小于等于",
            "target": {"field": "limit", "value": 30},
        },
        "exceptions": [],
    }
    structure_45 = {
        "condition": None,
        "assertion": {
            "source": {"doc_type": "alpha_form", "field": "alpha_days"},
            "operator": "小于等于",
            "target": {"field": "limit", "value": 45},
        },
        "exceptions": [],
    }
    scope = {"doc_types": ["alpha_doc"]}
    existing_45 = rule(days_45, scope, structure_45)
    normed = importer._normalize_text(days_30)

    # off：历史字符 Jaccard 命中（这正是黄金集那条冲突检不出的根因）
    assert importer._find_similar_rule(
        days_30, normed, [existing_45], new_structure=structure_30, new_scope=scope
    ) is existing_45
    assert importer._find_similar_rule(
        days_30,
        normed,
        [existing_45],
        new_structure=structure_30,
        new_scope=scope,
        dedup_mode="off",
    ) is existing_45
    assert importer._find_similar_rule(
        days_30,
        normed,
        [existing_45],
        new_structure=structure_30,
        new_scope=scope,
        dedup_mode="shadow",
    ) is existing_45

    # live：阈值不同 ⇒ 不合并（交给语义去重出 Finding + proposal）
    assert (
        importer._find_similar_rule(
            days_30,
            normed,
            [existing_45],
            new_structure=structure_30,
            new_scope=scope,
            dedup_mode="live",
            new_doc_type="alpha_form",
        )
        is None
    )
    # live：同句式异字段 ⇒ 不合并（off 档也不合并，这里对账两档一致）
    other_field = {
        "condition": None,
        "assertion": {
            "source": {"doc_type": "alpha_form", "field": "beta_signature"},
            "operator": "存在",
            "target": {"field": "beta_signature"},
        },
        "exceptions": [],
    }
    assert (
        importer._find_similar_rule(
            days_30,
            normed,
            [rule(days_45, scope, other_field)],
            new_structure=structure_30,
            new_scope=scope,
            dedup_mode="live",
            new_doc_type="alpha_form",
        )
        is None
    )
    # live：结构签名完全相同 ⇒ 仍然合并（否则重复导入会无限膨胀）
    assert (
        importer._find_similar_rule(
            days_30,
            normed,
            [rule(days_30, scope, structure_30)],
            new_structure=structure_30,
            new_scope=scope,
            dedup_mode="live",
            new_doc_type="alpha_form",
        )
        is not None
    )


def test_import_dedup_mode_resolution_is_fail_closed(world: World) -> None:
    tenant = rcw.new_tenant("e25-import-mode")
    with rcw.session_for(tenant) as db:
        rule_set = rcw.new_rule_set(db, tenant, prefix="mode")
        db.commit()
        assert importer._resolve_import_dedup_mode(db, tenant, rule_set.id) == "off"
    rcw.set_settings(tenant, {dedup.LIFECYCLE_MODE_KEY: "on"})
    with rcw.session_for(tenant) as db:
        assert importer._resolve_import_dedup_mode(db, tenant, rule_set.id) == "live"
    rcw.set_settings(tenant, {dedup.LIFECYCLE_MODE_KEY: "shadow"})
    with rcw.session_for(tenant) as db:
        assert importer._resolve_import_dedup_mode(db, tenant, rule_set.id) == "shadow"


# ============================================================================
# 独立脚本入口
# ============================================================================


def require_db() -> None:
    rcw.require_db()


def _discover(namespace: Mapping[str, Any]) -> list[Callable[..., None]]:
    return [
        value
        for name, value in sorted(namespace.items())
        if name.startswith("test_") and callable(value)
    ]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    # 独立脚本入口的安全闸门（与 tests/test_rule_validation_engine.py 同口径）：
    # 缺 *_test DSN 时必须**非零退出**——否则 `python tests/xxx.py` 会静默跳过全部 DB 用例
    # 而退出码为 0，看起来"全绿"（本文件 23 个用例里 19 个需要 DB，正是这种情形）。
    if not os.environ.get("TEST_DATABASE_URL", "").endswith("_test"):
        print(
            "[db-safety] 独立脚本入口必须先导出以 _test 结尾的 TEST_DATABASE_URL"
            "（例如 postgresql+psycopg2://postgres:<PW>@localhost:5432/doc_review_test）",
            file=sys.stderr,
        )
        return EXIT_CODE_UNSAFE_DATABASE
    passed = failed = skipped = 0
    failures: list[str] = []
    world_value: Any = None
    world_ready: bool | None = None
    for function in _discover(globals()):
        name = function.__name__
        parameters = inspect.signature(function).parameters
        args: list[Any] = []
        if parameters:
            if world_ready is None:
                try:
                    require_db()
                    world_value = rcw.world.__wrapped__()  # type: ignore[attr-defined]
                    world_ready = True
                except (Exception, pytest.skip.Exception) as exc:  # noqa: BLE001
                    world_ready = False
                    print(f"[SKIP] 需要数据库的用例 -> {type(exc).__name__}: {exc}")
            if not world_ready:
                skipped += 1
                continue
            args = [world_value]
        kwargs: dict[str, Any] = {}
        # 独立脚本入口没有 pytest 的 monkeypatch 夹具：显式跳过（不静默当通过）
        skipped_by_fixture = sorted(
            name for name in parameters if name in ("monkeypatch", "tmp_path")
        )
        if skipped_by_fixture:
            skipped += 1
            print(f"[SKIP] {name} -> 需要 pytest 夹具 {skipped_by_fixture}")
            continue
        try:
            function(*args, **kwargs)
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
    print(f"[RULE-CONFLICT-V2] passed={passed} skipped={skipped} failed={failed}")
    if failures:
        print("失败用例: " + ", ".join(failures))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
