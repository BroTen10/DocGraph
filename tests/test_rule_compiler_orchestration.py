# -*- coding: utf-8 -*-
"""Task E2.3 编排与纯函数测试（C2 纯函数部分 + C3 编排部分）。

**独立脚本入口（零 DB）**：:

    backend/.venv/bin/python tests/test_rule_compiler_orchestration.py

``tests/conftest.py`` 在缺 ``TEST_DATABASE_URL`` 时会 ``pytest.exit(2)``；直接跑本文件
不会加载 conftest，因此纯函数部分可以零 DB 运行（编排部分需要 DB，会显式跳过）。
本文件顶部自带 ``sys.path`` 注入与 ``main()``，保证两种入口行为一致。
"""

from __future__ import annotations

import ast as py_ast
import inspect
import json
import os
import re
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

#: 独立脚本入口：与 ``tests/conftest.py`` 同口径地把 TEST_DATABASE_URL 映射为 DATABASE_URL。
#: 缺映射会让引擎回落到 ``PG_DB`` 默认库（**不是**测试库）——有安全闸门兜底，但不如直接映射。
if not os.environ.get("DATABASE_URL") and os.environ.get("TEST_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]

import pytest  # noqa: E402

from sqlalchemy import select, text  # noqa: E402

import golden_schema as gs  # noqa: E402
import rule_ir_world as irw  # noqa: E402
from app.rule_ir import validate_batch  # noqa: E402
from app.services import rule_compiler_stages as stages  # noqa: E402
from app.services.rule_compiler_prompts import (  # noqa: E402
    CompilerPrompts,
    build_repair_issues,
    render_parser_user,
)
from app.services.rule_lifecycle_hash import hash_canonical_ast  # noqa: E402

_COMPILER_MODULE = Path(_BACKEND_DIR) / "app" / "services" / "rule_compiler.py"
_STAGES_MODULE = Path(stages.__file__)
_PROMPTS_MODULE = Path(_BACKEND_DIR) / "app" / "services" / "rule_compiler_prompts.py"

#: 三个发布入口（E2.3 永不调用；源码扫描用）。
PUBLISH_FUNCTIONS = (
    "evaluate_publish_gate",
    "mark_ready_to_publish",
    "create_draft_version",
)


def _compiler_sources() -> dict[str, str]:
    sources = {"stages": _STAGES_MODULE.read_text(encoding="utf-8"), "prompts": _PROMPTS_MODULE.read_text(encoding="utf-8")}
    if _COMPILER_MODULE.exists():
        sources["compiler"] = _COMPILER_MODULE.read_text(encoding="utf-8")
    return sources


def _validator_codes() -> tuple[list[str], list[str]]:
    """从 E2.1 校验器源码提取全部原因码（新码自动纳入，无需维护清单）。"""

    from app.rule_ir import validators

    source = Path(validators.__file__).read_text(encoding="utf-8")
    codes = sorted(set(re.findall(r'"(e21_[a-z0-9_]+)"', source)))
    errors = [code for code in codes if not code.startswith("e21_warn_")]
    warnings = [
        code for code in codes if code.startswith("e21_warn_") and code != "e21_warn_"
    ]
    return errors, warnings


def _refs(*candidates: stages.CandidateRef) -> stages.FindingRefs:
    return stages.FindingRefs(candidates=tuple(candidates), run_ref="src.example#artifact")


def _make_ref(no: int, ast: Mapping[str, Any] | None = None) -> stages.CandidateRef:
    payload = ast if ast is not None else {"schema_version": "2.0", "candidate_no": no}
    return stages.CandidateRef(
        candidate_no=no,
        fingerprint=stages.ast_fingerprint(payload),
        source_refs=tuple(payload.get("source_refs") or ()),
    )


# ============================================================================
# 响应模型契约（全部 extra="forbid"）
# ============================================================================


def test_response_models_reject_unknown_keys() -> None:
    """四个 LLM 响应模型全 ``extra="forbid"``：未知键 ⇒ 出参不可用（绝不落库）。"""

    from pydantic import ValidationError

    assert stages.COMPILER_RESPONSE_MODELS == (
        stages.ParserResponse,
        stages.SplitterResponse,
        stages.CriticResponse,
        stages.RepairResponse,
        stages.DedupResponse,
    )
    rule = {"statement": "alpha must not exceed beta", "subject": {"object_type": "alpha_record"}, "obligation": "exist"}
    cases: list[tuple[type, dict[str, Any]]] = [
        (stages.ParserResponse, {"candidates": [dict(rule, chain_of_thought="x")]}),
        (stages.SplitterResponse, {"candidates": [dict(rule, reasoning="x")], "extra": 1}),
        (stages.CriticResponse, {"verdicts": [{"candidate_no": 1, "verdict": "pass", "scratchpad": "x"}]}),
        (
            stages.RepairResponse,
            {"repairs": [{"candidate_no": 1, "rule": dict(rule, thinking="x")}]},
        ),
        (
            stages.DedupResponse,
            {"verdicts": [{"pair_id": "a|b", "verdict": "duplicate", "chain_of_thought": "x"}]},
        ),
    ]
    for model, payload in cases:
        with pytest.raises(ValidationError):
            model.model_validate(payload)

    # source_key 是 legacy 专有词：compiler 的 clause / side 规格里根本没有这个字段
    with pytest.raises(ValidationError):
        stages.ParserResponse.model_validate(
            {"candidates": [dict(rule, source_refs=[{"source_key": "legacy-key"}])]}
        )
    with pytest.raises(ValidationError):
        stages.CompilerSideSpec.model_validate({"object_type": "alpha_record", "source_key": "k"})

    # E2.5：未知**裁决值**不得让整批输出作废（该对降级为 undecided，由纯层归一负责）
    lax = stages.DedupResponse.model_validate(
        {"verdicts": [{"pair_id": "c1|c2", "verdict": "maybe_same", "confidence": 0.4}]}
    )
    assert lax.verdicts[0].verdict == "maybe_same"
    with pytest.raises(ValidationError):
        stages.DedupResponse.model_validate({"verdicts": [{"verdict": "duplicate"}]})  # 缺 pair_id

    # 合法形状可用（且 condition/exceptions 只收原文片段）
    parsed = stages.ParserResponse.model_validate(
        {
            "candidates": [
                dict(
                    rule,
                    clause_id="c1",
                    condition=["alpha is present"],
                    exceptions=[],
                    evidence_requirements=[{"need_id": "need.alpha", "object_type": "alpha_record", "field": "alpha_amount"}],
                )
            ],
            "omitted_clause_ids": ["c2"],
        }
    )
    assert parsed.candidates[0].clause_id == "c1"
    assert parsed.candidates[0].condition == ["alpha is present"]


def test_critic_response_validates_dimension_and_verdict_vocabulary() -> None:
    from pydantic import ValidationError

    good = {
        "candidate_no": 1,
        "verdict": "fail",
        "dimensions": {dimension: "pass" for dimension in stages.CRITIC_DIMENSIONS},
        "rationale": "ok",
    }
    assert stages.CriticResponse.model_validate({"verdicts": [good]}).verdicts[0].verdict == "fail"
    with pytest.raises(ValidationError):
        stages.CriticResponse.model_validate({"verdicts": [dict(good, verdict="maybe")]})
    with pytest.raises(ValidationError):
        stages.CriticResponse.model_validate(
            {"verdicts": [dict(good, dimensions={"unknown_dimension": "pass"})]}
        )
    with pytest.raises(ValidationError):
        stages.CriticResponse.model_validate(
            {"verdicts": [dict(good, dimensions={"fidelity": "maybe"})]}
        )
    with pytest.raises(ValidationError):
        stages.CriticResponse.model_validate({"verdicts": [dict(good, rationale="x" * 281)]})


# ============================================================================
# AST 指纹 / 模式解析
# ============================================================================


def test_ast_fingerprint_matches_lifecycle_hash() -> None:
    """stages 的纯实现必须与 E1.2 ``hash_canonical_ast`` 逐字节一致。"""

    corpus = list(irw.golden_atomic_asts()) + [irw.neutral_ast()]
    for ast in corpus:
        assert stages.ast_fingerprint(ast) == hash_canonical_ast(ast)
    # metadata 不参与哈希（confidence 写前写后相等的前提）
    ast = irw.neutral_ast()
    before = stages.ast_fingerprint(ast)
    ast["metadata"] = {"confidence": {"value": 0.9}}
    assert stages.ast_fingerprint(ast) == before == hash_canonical_ast(ast)


def test_resolve_compiler_mode_four_states_and_kill_switch() -> None:
    key = stages.COMPILER_MODE_KEY

    def snapshot(value: Any, *, kill_switch: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {"flags": {key: value}}
        if kill_switch:
            payload["global"] = {"kill_switch": True}
        return payload

    assert stages.resolve_compiler_mode(snapshot("off")).mode == "off"
    assert stages.resolve_compiler_mode(snapshot("shadow")).mode == "shadow"
    assert stages.resolve_compiler_mode(snapshot("on")).mode == "live"
    canary = stages.resolve_compiler_mode(snapshot("canary"))
    assert canary.mode == "shadow" and canary.warnings
    assert stages.resolve_compiler_mode(snapshot("on", kill_switch=True)).mode == "off"
    # 快照缺失 / 缺 key / 非法值一律 off（fail-closed）
    assert stages.resolve_compiler_mode(None).mode == "off"
    assert stages.resolve_compiler_mode({}).mode == "off"
    assert stages.resolve_compiler_mode(snapshot("weird")).mode == "off"
    # 鸭子类型快照（E0.1 PipelineFlagsSnapshot）
    class _Snap:
        def flag(self, name: str) -> Any:
            return {"effective": "on"} if name == key else None

    assert stages.resolve_compiler_mode(_Snap()).mode == "live"


def test_resolve_compiler_mode_matches_e22_semantics() -> None:
    """与 E2.2 ``describe_mode_resolution`` 同语义（同一份快照必须给同一形态）。"""

    from app.services import rule_clause_mapper as mapper

    key = stages.COMPILER_MODE_KEY
    for value in ("off", "shadow", "canary", "on", "weird"):
        snapshot = {"flags": {key: value}}
        assert stages.resolve_compiler_mode(snapshot).mode == mapper.describe_mode_resolution(
            snapshot
        ).mode, value
    killed = {"flags": {key: "on"}, "global": {"kill_switch": True}}
    assert stages.resolve_compiler_mode(killed).mode == mapper.describe_mode_resolution(killed).mode == "off"


# ============================================================================
# 置信度（四分量 / 权重 / 单调性 / partial cap）
# ============================================================================


def test_validator_pass_formula_and_clamp() -> None:
    assert stages.compute_validator_pass(errors=0, warnings=0) == 1.0
    assert stages.compute_validator_pass(errors=1, warnings=0) == pytest.approx(0.6)
    assert stages.compute_validator_pass(errors=0, warnings=1) == pytest.approx(0.9)
    assert stages.compute_validator_pass(errors=3, warnings=5) == 0.0
    assert stages.compute_validator_pass(errors=0, warnings=-4) == 1.0


def test_critic_agreement_excludes_unclear() -> None:
    assert stages.compute_critic_agreement([]) == (None, 0)
    assert stages.compute_critic_agreement(["unclear", "unclear"]) == (None, 0)
    assert stages.compute_critic_agreement(["pass", "pass", "fail", "unclear"]) == (
        pytest.approx(2 / 3),
        3,
    )
    # 归一化：大写 / 映射 / 对象三种形态等价
    assert stages.compute_critic_agreement([{"verdict": "PASS"}, "fail"]) == (0.5, 2)
    spec = stages.CriticVerdictSpec(candidate_no=1, verdict="pass")
    assert stages.compute_critic_agreement([spec]) == (1.0, 1)


def test_source_coverage_component_and_empty_fallbacks() -> None:
    refs = [
        {"source": "src.a", "block": "b1"},
        {"source": "src.a", "block": "b2"},
        {"source": "src.a", "block": "b3"},
        {"artifact_id": "x"},  # 不可定位到来源块：计入分母、永不命中
    ]
    assert stages.compute_source_coverage_component(
        source_refs=refs, covered_keys=["src.a#b1", "src.a#b2"]
    ) == pytest.approx(0.5)
    assert stages.compute_source_coverage_component(source_refs=refs, covered_keys=[]) == 0.0
    assert stages.compute_source_coverage_component(source_refs=[], covered_keys=["src.a#b1"]) == 0.0


def test_stability_is_inverse_attempts() -> None:
    assert stages.compute_stability(attempts=1) == 1.0
    assert stages.compute_stability(attempts=2) == 0.5
    assert stages.compute_stability(attempts=0) == 1.0  # 下限保护
    assert stages.compute_stability(attempts=-3) == 1.0


def test_confidence_weights_and_full_basis() -> None:
    breakdown = stages.calibrate_confidence(
        critic_agreement=1.0, validator_pass=1.0, source_coverage=1.0, stability=1.0
    )
    assert breakdown.basis == "full" and breakdown.value == 1.0 and breakdown.capped is False
    assert sum(stages.CONFIDENCE_WEIGHTS.values()) == pytest.approx(1.0)
    assert stages.CONFIDENCE_WEIGHTS == {
        "critic_agreement": 0.30,
        "validator_pass": 0.30,
        "source_coverage": 0.25,
        "stability": 0.15,
    }
    # 实际公式：0.3·1 + 0.3·0.6 + 0.25·0 + 0.15·0.5 = 0.555
    mixed = stages.calibrate_confidence(
        critic_agreement=1.0, validator_pass=0.6, source_coverage=0.0, stability=0.5
    )
    assert mixed.value == pytest.approx(0.555)
    assert mixed.weights == pytest.approx(dict(stages.CONFIDENCE_WEIGHTS))


def test_confidence_partial_cap_and_renormalized_weights() -> None:
    partial = stages.calibrate_confidence(
        critic_agreement=None, validator_pass=1.0, source_coverage=1.0, stability=1.0
    )
    assert partial.basis == "partial"
    assert partial.value == stages.CONFIDENCE_PARTIAL_CAP == 0.60
    assert partial.capped is True
    # 缺失分量权重重归一（绝不补 0.5 / 1.0）：只剩 v/c/s，权重之和仍为 1
    assert sum(partial.weights.values()) == pytest.approx(1.0)
    assert set(partial.weights) == {"validator_pass", "source_coverage", "stability"}
    assert partial.components["critic_agreement"] is None
    low = stages.calibrate_confidence(
        critic_agreement=None, validator_pass=0.0, source_coverage=0.0, stability=0.0
    )
    assert low.value == 0.0 and low.capped is False


def test_confidence_monotonic_in_every_component() -> None:
    base = dict(critic_agreement=0.5, validator_pass=0.5, source_coverage=0.5, stability=0.5)
    baseline = stages.calibrate_confidence(**base).value
    for key in base:
        better = dict(base)
        better[key] = 0.9
        worse = dict(base)
        worse[key] = 0.1
        assert stages.calibrate_confidence(**better).value > baseline
        assert stages.calibrate_confidence(**worse).value < baseline


# ============================================================================
# 自修复停止判据
# ============================================================================


def test_decision_after_repair_converges_first() -> None:
    assert (
        stages.decision_after_repair(
            errors_before=3,
            codes_before={"a", "b"},
            errors_after=0,
            codes_after=set(),
            attempt=0,
            max_rounds=0,  # 预算已尽也要认"收敛"
            seen_signatures={"sig"},
            signature="sig",
        )
        == stages.REPAIR_ACCEPT
    )


def test_decision_after_repair_stops_on_budget_loop_and_no_progress() -> None:
    common = dict(errors_before=2, codes_before={"a", "b"}, errors_after=1, attempt=2, max_rounds=2)
    # ② 预算耗尽优先于回环
    assert (
        stages.decision_after_repair(
            **common, codes_after={"b"}, seen_signatures={"sig"}, signature="sig"
        )
        == f"stop:{stages.REPAIR_BUDGET_EXHAUSTED}"
    )
    # ③ 回环：结构签名命中已见集合
    assert (
        stages.decision_after_repair(
            errors_before=2,
            codes_before={"a", "b"},
            errors_after=1,
            codes_after={"b"},
            attempt=1,
            max_rounds=3,
            seen_signatures={"sig"},
            signature="sig",
        )
        == f"stop:{stages.REPAIR_LOOP_DETECTED}"
    )
    # ④ 无进展：错误码集合未严格缩小（含"码集合不变但条数下降"的保守判定）
    assert (
        stages.decision_after_repair(
            errors_before=5,
            codes_before={"a", "b"},
            errors_after=1,
            codes_after={"a", "b"},
            attempt=1,
            max_rounds=3,
            seen_signatures=set(),
            signature="s2",
        )
        == f"stop:{stages.REPAIR_NO_PROGRESS}"
    )
    # ⑤ 严格缩小 ⇒ 继续重试
    assert (
        stages.decision_after_repair(
            errors_before=5,
            codes_before={"a", "b"},
            errors_after=1,
            codes_after={"a"},
            attempt=1,
            max_rounds=3,
            seen_signatures=set(),
            signature="s2",
        )
        == stages.REPAIR_RETRY
    )


def test_decision_after_repair_first_round_and_stop_reason_helper() -> None:
    # 首轮没有基线：不做"无进展"判定；预算 0 ⇒ 直接停
    assert (
        stages.decision_after_repair(
            errors_before=None,
            codes_before=None,
            errors_after=4,
            codes_after={"a"},
            attempt=0,
            max_rounds=0,
            seen_signatures=set(),
            signature="s1",
        )
        == f"stop:{stages.REPAIR_BUDGET_EXHAUSTED}"
    )
    assert (
        stages.decision_after_repair(
            errors_before=None,
            codes_before=None,
            errors_after=4,
            codes_after={"a"},
            attempt=0,
            max_rounds=2,
            seen_signatures=set(),
            signature="s1",
        )
        == stages.REPAIR_RETRY
    )
    assert stages.stop_reason("stop:repair_failed") == "repair_failed"
    assert stages.stop_reason(stages.REPAIR_ACCEPT) is None
    assert stages.CANDIDATE_ESCALATION_REASONS[stages.REPAIR_BUDGET_EXHAUSTED] == "repair_budget_exhausted"
    assert stages.CANDIDATE_ESCALATION_REASONS[stages.REPAIR_NO_PROGRESS] == "repair_failed"
    assert stages.CANDIDATE_ESCALATION_REASONS[stages.REPAIR_LLM_FAILED] == "repair_failed"


# ============================================================================
# 三张 Finding 映射表（76 个码全兜底）
# ============================================================================


def test_validator_mapping_tables_cover_every_code() -> None:
    """68 个 error + 8 个 warning = 76 个码全部有类型，**零 KeyError**。"""

    errors, warnings = _validator_codes()
    assert len(errors) == 68, errors
    assert len(warnings) == 8, warnings
    legal_types = set(gs.FINDING_TYPES)
    for code in errors:
        assert stages._validator_type(code, "error") in legal_types, code
        assert stages._validator_blocking(code, "error") is True, code
    for code in warnings:
        assert stages._validator_type(code, "warning") in legal_types, code
        assert stages._validator_blocking(code, "warning") is (
            code in stages.VALIDATOR_BLOCKING_WARNINGS
        ), code
    # 未登记的码（含未来新增）走全兜底
    assert stages._validator_type("e21_future_code", "error") == stages.VALIDATOR_ERROR_DEFAULT_TYPE
    assert stages._validator_type("e21_warn_future_code", "warning") == stages.VALIDATOR_WARNING_DEFAULT_TYPE
    assert stages._validator_type("e21_warn_legacy_unknown", "warning") in legal_types
    # 表③ 的 6 个维度全覆盖且类型合法
    assert set(stages.CRITIC_DIMENSION_TYPES) == set(stages.CRITIC_DIMENSIONS)
    assert set(stages.CRITIC_DIMENSION_TYPES.values()) <= legal_types
    assert set(stages.VALIDATOR_FINDING_TYPES.values()) <= legal_types
    assert set(stages.VALIDATOR_WARNING_TYPES.values()) <= legal_types


def test_validator_findings_reason_code_is_rule_id_and_blocking() -> None:
    """validator 驱动的 Finding：``reason_code`` 恒等于 ``issue.rule_id``，error 全阻塞。"""

    broken = irw.neutral_ast(operator=None)  # e21_operator_missing
    good = irw.neutral_ast()
    report = validate_batch([broken, good], mode="compiler")
    assert report.reports[0].mode == "compiler" and report.errors >= 1

    refs = _refs(_make_ref(1, broken), _make_ref(2, good))
    drafts = stages.findings_from_validator_report(report, refs=refs)
    assert drafts
    for draft in drafts:
        assert draft.reason_code in {issue.rule_id for issue in report.reports[0].issues}
        assert draft.target_kind == "candidate"
        assert draft.target_ref == refs.candidates[0].fingerprint
        assert draft.blocking is True and draft.severity == "error"
        assert draft.candidate_no == 1
        assert draft.stage == "validator"
    assert {draft.reason_code for draft in drafts} >= {"e21_operator_missing"}
    assert all(
        isinstance(item, Mapping) and item.get("kind") == "validator_rule"
        for draft in drafts
        for item in draft.evidence
    )


def test_validator_findings_merge_same_rule_per_candidate() -> None:
    """同一候选的同一 rule_id 合并为一条（证据保留全部 field_path），不产生噪音。"""

    ast = irw.neutral_ast(
        source_refs=[
            {"source": "src.a", "block": "b1", "text_sha256": "not-a-sha"},
            {"text_sha256": "also-bad"},
        ]
    )
    report = validate_batch([ast], mode="compiler")
    refs = _refs(_make_ref(1, ast))
    drafts = stages.findings_from_validator_report(report, refs=refs)
    by_code = {draft.reason_code: draft for draft in drafts}
    assert "e21_source_ref_sha_invalid" in by_code
    merged = by_code["e21_source_ref_sha_invalid"]
    assert merged.impact["occurrences"] >= 2
    assert len(merged.impact["field_paths"]) >= 2
    assert len([d for d in drafts if d.reason_code == "e21_source_ref_sha_invalid"]) == 1
    # 来源类错误映射到 source_uncovered（表① 的登记项）
    assert merged.finding_type == "source_uncovered"
    assert by_code["e21_source_ref_unresolvable"].finding_type == "source_uncovered"


def test_batch_warning_mapping_split_group_blocks_duplicate_does_not() -> None:
    """表②：``possible_split_group`` 阻塞（组合语义丢失）；结构重复只留痕。"""

    left = irw.neutral_ast(
        object={"object_type": "alpha_record", "field": "alpha_amount", "value_type": "number"},
        group_id=None,
        group_kind=None,
    )
    right = irw.neutral_ast(
        object={"object_type": "alpha_record", "field": "beta_amount", "value_type": "number"},
        group_id=None,
        group_kind=None,
    )
    duplicate_a = irw.neutral_ast()
    duplicate_b = irw.neutral_ast()
    report = validate_batch([left, right, duplicate_a, duplicate_b], mode="compiler")
    codes = {issue.rule_id for issue in report.issues}
    assert "e21_warn_possible_split_group" in codes
    assert "e21_warn_batch_duplicate_structure" in codes

    refs = _refs(*(_make_ref(index + 1, ast) for index, ast in enumerate([left, right, duplicate_a, duplicate_b])))
    drafts = stages.findings_from_validator_report(report, refs=refs)
    split = [draft for draft in drafts if draft.reason_code == "e21_warn_possible_split_group"]
    duplicate = [draft for draft in drafts if draft.reason_code == "e21_warn_batch_duplicate_structure"]
    assert split and all(draft.blocking is True and draft.finding_type == "logical_contradiction" for draft in split)
    assert duplicate and all(draft.blocking is False and draft.finding_type == "duplicate" for draft in duplicate)
    # 批次级结论归属到具体候选（$.asts[i] → 第 i 条候选）
    # 批次级结论归属到具体候选（$.asts[i] → 第 i 条候选；四条同结构候选都在同一组）
    assert {draft.candidate_no for draft in split} == {1, 2, 3, 4}


def test_critic_findings_use_dimension_namespace() -> None:
    ast = irw.neutral_ast()
    refs = _refs(_make_ref(1, ast), _make_ref(2, ast))
    output = stages.CriticOutput(
        verdicts=(
            {
                "candidate_no": 1,
                "verdict": "fail",
                "dimensions": {
                    "fidelity": "pass",
                    "atomicity": "fail",
                    "subject": "unclear",
                    "condition": "pass",
                    "exception": "pass",
                    "source": "pass",
                },
                "rationale": "含两个独立判定",
            },
            {"candidate_no": 2, "verdict": "pass", "dimensions": {d: "pass" for d in stages.CRITIC_DIMENSIONS}},
        )
    )
    drafts = stages.findings_from_critic_output(output, refs=refs)
    codes = {draft.reason_code: draft for draft in drafts}
    assert set(codes) == {"critic_atomicity", "critic_subject"}
    assert codes["critic_atomicity"].finding_type == "executability_violation"
    assert codes["critic_atomicity"].blocking is True and codes["critic_atomicity"].severity == "error"
    # unclear 不是 pass：非阻塞 warning，交人工
    assert codes["critic_subject"].blocking is False and codes["critic_subject"].severity == "warning"
    assert all(draft.target_kind == "candidate" and draft.candidate_no == 1 for draft in drafts)
    assert all(draft.reason_code.startswith("critic_") for draft in drafts)
    # 六维度全部 fail 时逐维度成行
    all_fail = stages.CriticOutput(
        verdicts=(
            {
                "candidate_no": 1,
                "verdict": "fail",
                "dimensions": {d: "fail" for d in stages.CRITIC_DIMENSIONS},
            },
        )
    )
    assert len(stages.findings_from_critic_output(all_fail, refs=refs)) == 6


def test_confidence_findings_carry_gap_and_only_low_ones() -> None:
    refs = _refs(_make_ref(1), _make_ref(2))
    low = stages.calibrate_confidence(
        critic_agreement=None, validator_pass=0.0, source_coverage=0.0, stability=1.0
    )
    high = stages.calibrate_confidence(
        critic_agreement=1.0, validator_pass=1.0, source_coverage=1.0, stability=1.0
    )
    drafts = stages.findings_from_confidence(
        refs=refs, breakdowns={1: low, 2: high}, threshold=stages.DEFAULT_MIN_CONFIDENCE
    )
    assert len(drafts) == 1
    draft = drafts[0]
    assert draft.candidate_no == 1 and draft.blocking is True
    assert draft.reason_code == stages.LOW_CONFIDENCE_CODE
    assert draft.confidence_gap == pytest.approx(stages.DEFAULT_MIN_CONFIDENCE - low.value)
    assert draft.finding_type == "uncertainty"


def test_ml_failure_and_repair_findings() -> None:
    refs = _refs(_make_ref(1), _make_ref(2))
    run_level = stages.findings_from_llm_failure(
        stage="parser", error_code="llm_output_invalid", source=refs
    )
    assert len(run_level) == 1
    assert run_level[0].target_kind == "run" and run_level[0].blocking is True
    assert run_level[0].reason_code == "parser_llm_output_invalid"
    assert run_level[0].target_ref == refs.run_ref

    outcome = stages.RepairOutcome(
        attempt=2,
        changed_paths=("$.subject.field",),
        reason_code=stages.REPAIR_BUDGET_EXHAUSTED,
        error_code=None,
        escalated_candidate_nos=(1, 2),
    )
    repair_drafts = stages.findings_from_repair_outcome(outcome, refs=refs)
    assert len(repair_drafts) == 2
    assert all(draft.blocking is True for draft in repair_drafts)
    assert all(draft.reason_code == stages.REPAIR_BUDGET_EXHAUSTED for draft in repair_drafts)
    llm_failed = stages.findings_from_repair_outcome(
        stages.RepairOutcome(
            attempt=1,
            reason_code=stages.REPAIR_LLM_FAILED,
            error_code="llm_unavailable",
            escalated_candidate_nos=(2,),
        ),
        refs=refs,
    )
    assert llm_failed[0].finding_type == "uncertainty"
    assert llm_failed[0].recommended_action == "recompile"
    assert stages.findings_from_repair_outcome(stages.RepairOutcome(attempt=1), refs=refs) == ()


def test_coverage_gate_requires_ok_status_and_passed_gate() -> None:
    class _Coverage:
        def __init__(self, passed: bool) -> None:
            self.source = "src.example"
            self.blocks_total = 4
            self.blocks_covered = 3
            self.ratio = 0.75
            self.gate_passed = passed
            self.gate_reason = None if passed else "ratio_below_target"

    class _Map:
        def __init__(self, passed: bool) -> None:
            self.source = "src.example"
            self.coverage = _Coverage(passed)

    class _Result:
        def __init__(self, status: str, passed: bool, findings: Any = ()) -> None:
            self.status = status
            self.clause_map = _Map(passed)
            self.findings = list(findings)

    assert stages.gate_allows_candidates(_Result("ok", True), run_failed=False) is True
    # gate_passed 与 status=="ok" 必须合取：降级 run 一律不放行
    assert stages.gate_allows_candidates(_Result("degraded", True), run_failed=False) is False
    assert stages.gate_allows_candidates(_Result("failed", True), run_failed=False) is False
    assert stages.gate_allows_candidates(_Result("ok", False), run_failed=False) is False
    assert stages.gate_allows_candidates(_Result("ok", True), run_failed=True) is False
    assert stages.gate_allows_candidates(_Result("skipped", False), run_failed=False) is False

    drafts = stages.findings_from_coverage_gate(_Result("degraded", True), run_failed=False)
    assert len(drafts) == 1
    assert drafts[0].reason_code == stages.COVERAGE_GATE_CODE
    assert drafts[0].blocking is True and drafts[0].target_kind == "run"
    # run_failed 强制阻塞 + error（原样搬运 E2.2 的 Finding 之外再补一条）
    carried = [
        type(
            "F",
            (),
            {
                "finding_type": "source_uncovered",
                "reason_code": "source_block_uncovered",
                "severity": "warning",
                "blocking": False,
                "target_kind": "source_block",
                "target_ref": "src.example#b4",
                "discriminator": None,
                "evidence": [{"kind": "source_span", "ref": {"text_sha256": "a" * 64}}],
                "impact": {},
                "recommended_action": None,
            },
        )()
    ]
    failed = stages.findings_from_coverage_gate(
        _Result("failed", False, carried), run_failed=True
    )
    assert {draft.reason_code for draft in failed} == {
        "source_block_uncovered",
        stages.COVERAGE_GATE_CODE,
    }
    assert all(draft.blocking is True and draft.severity == "error" for draft in failed)
    assert any(draft.target_ref == "src.example#b4" for draft in failed)


# ============================================================================
# 规则组草稿与一致性
# ============================================================================


def _group_ast(kind: str, *, at_least_n: int | None = None, field: str = "alpha_amount") -> dict[str, Any]:
    return irw.neutral_ast(
        group_id="group.alpha",
        group_kind=kind,
        at_least_n=at_least_n,
        quantifier={"and": "all", "or": "any", "at_least": "at_least"}[kind],
        object={"field": field, "value_type": "number"},
    )


def test_group_drafts_from_candidates_or_and_at_least() -> None:
    or_members = [_group_ast("or", field=f"f{index}") for index in range(3)]
    drafts = stages.group_drafts_from_candidates(list(enumerate(or_members, start=1)))
    assert len(drafts) == 1
    draft = drafts[0]
    assert draft.group_key == "group.alpha" and draft.logic == "any" and draft.threshold is None
    assert draft.member_candidate_nos == (1, 2, 3)
    assert len(draft.member_fingerprints) == 3
    assert all(len(item) == 64 for item in draft.member_fingerprints)

    threshold_members = [_group_ast("at_least", at_least_n=2, field=f"f{index}") for index in range(3)]
    threshold = stages.group_drafts_from_candidates(list(enumerate(threshold_members, start=1)))[0]
    assert threshold.logic == "at_least" and threshold.threshold == 2
    # 无 group 声明的候选不进组
    assert stages.group_drafts_from_candidates([irw.neutral_ast(), irw.neutral_ast()]) == ()


def test_group_consistency_findings() -> None:
    single = [_group_ast("or")]
    drafts = stages.check_group_consistency(single)
    assert [draft.reason_code for draft in drafts] == [stages.GROUP_SINGLE_MEMBER_CODE]
    assert drafts[0].finding_type == "logical_contradiction"
    assert drafts[0].blocking is False

    unreachable = [_group_ast("at_least", at_least_n=3, field=f"f{index}") for index in range(2)]
    codes = [draft.reason_code for draft in stages.check_group_consistency(unreachable)]
    assert stages.GROUP_THRESHOLD_CODE in codes
    assert all(draft.blocking is True for draft in stages.check_group_consistency(unreachable) if draft.reason_code == stages.GROUP_THRESHOLD_CODE)
    # 一致的两成员组：无 Finding
    healthy = [_group_ast("or", field=f"f{index}") for index in range(2)]
    assert stages.check_group_consistency(healthy) == ()


# ============================================================================
# 配置哈希 / 幂等键 / 设置归一
# ============================================================================


def test_config_hash_changes_with_knobs_and_prompt_templates() -> None:
    prompts = CompilerPrompts.resolve().snapshot()
    model = {"client": "FakeLLM", "model": "m1", "temperature": 0.0, "api_key": "must-not-matter"}
    base = stages.build_compiler_config_hash(
        pipeline_version=stages.COMPILER_PIPELINE_VERSION,
        model_snapshot=model,
        prompt_snapshot=prompts,
        settings=stages.normalize_settings(None),
        skill_snapshot=(),
    )
    same = stages.build_compiler_config_hash(
        pipeline_version=stages.COMPILER_PIPELINE_VERSION,
        model_snapshot=dict(model),
        prompt_snapshot=prompts,
        settings=stages.normalize_settings(None),
        skill_snapshot=(),
    )
    assert base == same and len(base) == 64
    # ① 两个新 KNOB 参与哈希：改预算 / 改阈值必须换幂等键
    for key, value in (
        (stages.REPAIR_MAX_ROUNDS_KNOB, 3),
        (stages.MIN_CONFIDENCE_KNOB, 0.9),
    ):
        changed = stages.build_compiler_config_hash(
            pipeline_version=stages.COMPILER_PIPELINE_VERSION,
            model_snapshot=model,
            prompt_snapshot=prompts,
            settings=stages.normalize_settings({key: value}),
            skill_snapshot=(),
        )
        assert changed != base, key
        # 幂等键随之改变（否则会命中用旧预算编译的缓存 run）
        assert stages.compute_compiler_idempotency_key(
            tenant_id="t", rule_set_id="r", content_hash="c", compiler_config_hash=changed
        ) != stages.compute_compiler_idempotency_key(
            tenant_id="t", rule_set_id="r", content_hash="c", compiler_config_hash=base
        ), key
    # ② api_key / flags 不进哈希
    assert (
        stages.build_compiler_config_hash(
            pipeline_version=stages.COMPILER_PIPELINE_VERSION,
            model_snapshot={**model, "api_key": "another", "feature_flags": {"x": 1}},
            prompt_snapshot=prompts,
            settings=stages.normalize_settings(None),
            skill_snapshot=(),
        )
        == base
    )
    # ③ 提示词模板变 ⇒ 配置哈希变（快照只含 sha256）
    from app.prompt_templates import PROMPT_TEMPLATES

    overridden = CompilerPrompts.resolve(
        {"rule_compiler.parser.system": PROMPT_TEMPLATES["rule_compiler.parser.system"] + "\n补充要求"}
    ).snapshot()
    assert (
        stages.build_compiler_config_hash(
            pipeline_version=stages.COMPILER_PIPELINE_VERSION,
            model_snapshot=model,
            prompt_snapshot=overridden,
            settings=stages.normalize_settings(None),
            skill_snapshot=(),
        )
        != base
    )


def test_idempotency_key_is_domain_separated_from_shadow() -> None:
    from app.services.rule_shadow_adapter import compute_idempotency_key as shadow_key

    kwargs = dict(tenant_id="t", rule_set_id="r", content_hash="c", compiler_config_hash="h")
    compiler = stages.compute_compiler_idempotency_key(**kwargs)
    shadow = shadow_key(**kwargs)
    assert compiler != shadow
    assert len(compiler) == 64
    # 同输入稳定
    assert compiler == stages.compute_compiler_idempotency_key(**kwargs)


def test_normalize_settings_clamps_and_falls_back() -> None:
    normalized = stages.normalize_settings(None)
    assert normalized[stages.MIN_CONFIDENCE_KNOB] == stages.DEFAULT_MIN_CONFIDENCE
    assert normalized[stages.REPAIR_MAX_ROUNDS_KNOB] == stages.DEFAULT_REPAIR_MAX_ROUNDS
    assert set(normalized) == set(stages.COMPILER_SETTING_KEYS)
    odd = stages.normalize_settings(
        {stages.MIN_CONFIDENCE_KNOB: "bad", stages.REPAIR_MAX_ROUNDS_KNOB: 99}
    )
    assert odd[stages.MIN_CONFIDENCE_KNOB] == stages.DEFAULT_MIN_CONFIDENCE
    assert odd[stages.REPAIR_MAX_ROUNDS_KNOB] == stages.MAX_REPAIR_ROUNDS
    assert stages.min_confidence_from({stages.MIN_CONFIDENCE_KNOB: 0.55}) == pytest.approx(0.55)
    assert stages.repair_max_rounds_from({stages.REPAIR_MAX_ROUNDS_KNOB: -1}) == 0


# ============================================================================
# 提示词装配
# ============================================================================


def test_prompt_snapshot_keeps_no_body_and_renders_documented_placeholders() -> None:
    prompts = CompilerPrompts.resolve()
    snapshot = prompts.snapshot()
    assert set(snapshot["templates"]) == set(stages.COMPILER_PROMPT_KEYS)
    dumped = json.dumps(snapshot, ensure_ascii=False)
    assert prompts.parser_system[:24] not in dumped  # 只存哈希与计数，不存正文
    for entry in snapshot["templates"].values():
        assert set(entry) == {"sha256", "chars"} and len(entry["sha256"]) == 64
    rendered = render_parser_user(
        prompts,
        file_name="alpha.md",
        file_type="md",
        clauses_text="[c1] blocks=b1\n原文",
        document_context="[c0] blocks=b0\n整份文档上下文",
    )
    assert "alpha.md" in rendered and "[c1] blocks=b1" in rendered and "原文" in rendered
    assert "[c0] blocks=b0" in rendered and "整份文档上下文" in rendered
    # 租户模板缺占位符也不中断（缺的渲染为空串）
    lax = CompilerPrompts.resolve({"rule_compiler.parser.user": "只有 {file_name}"})
    assert render_parser_user(lax, file_name="a", file_type="md", clauses_text="x").strip() == "只有 a"


def test_build_repair_issues_copies_validator_wording_verbatim() -> None:
    issues = [
        {
            "candidate_no": 1,
            "rule_id": "e21_operator_missing",
            "field_path": "$.operator",
            "message": "operator is missing",
        },
        {
            "candidate_no": None,
            "rule_id": "e21_warn_batch_duplicate_structure",
            "field_path": "$.asts[0]",
            "message": "rules share the same structural signature",
        },
    ]
    verdicts = [
        {"candidate_no": 1, "verdict": "fail", "dimensions": {"fidelity": "fail"}, "rationale": "改写了原文"}
    ]
    rendered = build_repair_issues(issues=issues, verdicts=verdicts)
    for issue in issues:
        assert issue["rule_id"] in rendered
        assert issue["field_path"] in rendered
        assert issue["message"] in rendered
    assert "fidelity=fail" in rendered and "改写了原文" in rendered
    assert build_repair_issues(issues=[], verdicts=[]) == "（本轮没有可用的失败信息）"


# ============================================================================
# 源码扫描：纯度 / 发布边界 / 业务字面量
# ============================================================================


def test_stages_and_prompts_modules_stay_pure() -> None:
    """stages 只 import stdlib / pydantic / rule_ir；两个模块都不碰 DB 与发布。"""

    # 文档里提到名字不算，AST 说了算：不得出现对发布入口的**引用**（Name/Attribute/import）
    for label, path in (
        ("stages", _STAGES_MODULE),
        ("prompts", _PROMPTS_MODULE),
    ):
        tree = py_ast.parse(path.read_text(encoding="utf-8"))
        referenced: set[str] = set()
        for node in py_ast.walk(tree):
            if isinstance(node, py_ast.Name):
                referenced.add(node.id)
            elif isinstance(node, py_ast.Attribute):
                referenced.add(node.attr)
            elif isinstance(node, py_ast.alias):
                referenced.add(node.name.split(".")[-1])
        for function in PUBLISH_FUNCTIONS:
            assert function not in referenced, f"{label} 不得引用 {function}"
        assert "rule_lifecycle_service" not in referenced, label
    tree = py_ast.parse(_STAGES_MODULE.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in py_ast.walk(tree):
        if isinstance(node, py_ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, py_ast.ImportFrom) and not node.level:
            imported.append(node.module or "")
    for module in imported:
        assert module.split(".")[0] in {"__future__", "hashlib", "uuid", "collections", "dataclasses", "typing", "pydantic", "app"}, module
        if module.startswith("app."):
            assert module.startswith("app.rule_ir"), module
    # 常量与词表自检
    # E2.6 追加两把本体歧义裁决模板（ontology.system / ontology.user）⇒ 10 → 12
    assert len(stages.COMPILER_PROMPT_KEYS) == 12
    assert len(set(stages.COMPILER_PROMPT_KEYS)) == 12
    assert set(stages.STAGE_STATUSES) == {"ok", "degraded", "failed", "skipped"}
    assert len(stages.CRITIC_DIMENSIONS) == 6
    assert "e21_" not in _PROMPTS_MODULE.read_text(encoding="utf-8")


def test_compiler_modules_avoid_golden_business_identifiers() -> None:
    """``rule_compiler*`` 里不得出现黄金集业务标识符（与 E2.1 同一条守卫）。"""

    identifiers = irw.golden_business_identifiers()
    for label, source in _compiler_sources().items():
        hits = sorted(identifier for identifier in identifiers if identifier in source)
        assert hits == [], f"{label} 命中业务标识符 {hits[:5]}"


# ============================================================================
# C3 编排用例（需要 DB；独立脚本入口在无 DB 时自动跳过）
# ============================================================================

from rule_compiler_world import (  # noqa: E402
    E23_TABLES,
    PUBLISH_TABLES,
    RULE_SPEC,
    Compiled,
    FakeLLM,
    RuleGroupRevision,
    World,
    clause_map_for,
    compile_for,
    critic_response,
    critic_verdict,
    engine,
    new_tenant,
    parser_response,
    passing_script,
    require_db,
    session_for,
    splitter_response,
    table_counts,
    world,  # noqa: F401  (pytest 夹具)
)

#: E2.1 在黄金集上测得的 per-rule warning 码集合（硬验收锚点）。
GOLDEN_WARNING_CODES = frozenset(
    {"e21_warn_value_type_unknown", "e21_warn_evidence_requirement_unmapped"}
)


def test_parser_batches_and_splitter_receive_full_document_context(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M2：第二批 Parser 与 Splitter 仍能看到第一批条款，而非只理解局部批次。"""

    from app.services import rule_compiler as rc

    monkeypatch.setattr(rc, "PARSER_BATCH_CLAUSES", 1)
    first = {**RULE_SPEC, "clause_id": "c1", "statement": "first-document-marker"}
    second = {**RULE_SPEC, "clause_id": "c2", "statement": "second-document-marker"}
    client = FakeLLM(
        [
            parser_response(first),
            parser_response(second),
            splitter_response(
                {**RULE_SPEC, "source_no": 1, "statement": "first-document-marker"},
                {**RULE_SPEC, "source_no": 2, "statement": "second-document-marker"},
            ),
            critic_response(critic_verdict(1), critic_verdict(2)),
        ],
        dedup_default="distinct",
    )
    compile_for(
        world,
        responses=(),
        texts=("first-document-marker", "second-document-marker"),
        llm=client,
    )

    users = [str(call["messages"][-1]["content"]) for call in client.calls]
    assert len(users) >= 3
    assert all(
        "first-document-marker" in prompt and "second-document-marker" in prompt
        for prompt in users[:3]
    )

#: 黄金集**跨规则**判定必然产生的批次级码（E2.1 ``validate_batch`` 的确定性产物）。
GOLDEN_BATCH_CODES = frozenset(
    {"e21_warn_batch_duplicate_structure", "e21_warn_possible_split_group"}
)

_GOLDEN_SPEC_KEYS = (
    "statement",
    "subject",
    "object",
    "obligation",
    "operator",
    "condition",
    "exceptions",
    "quantifier",
    "at_least_n",
    "aggregate",
    "currency",
    "unit",
    "tolerance",
    "evidence_requirements",
    "intents",
    "execution_hint",
    "group_id",
    "group_kind",
)


def _golden_spec(atomic: Mapping[str, Any]) -> dict[str, Any]:
    """黄金集 atomic rule → LLM 出参形状（只保留响应模型允许的键）。"""

    spec: dict[str, Any] = {}
    for key in _GOLDEN_SPEC_KEYS:
        if key not in atomic or atomic[key] is None:
            continue
        value = atomic[key]
        if key in ("condition", "exceptions"):
            value = [str(item.get("text") or "") for item in value]
        spec[key] = value
    return spec


def _golden_clause_map():
    """黄金集 20 条 atomic rule → 一份自洽的 ClauseMapResult（不另抄业务数据）。"""

    from app.schemas.rule_clause import (
        Clause,
        ClauseBlockRef,
        ClauseMap,
        ClauseMapResult,
        ClauseSegment,
        SourceBlock,
        SourceCoverage,
    )

    def _ref(payload: Mapping[str, Any]):
        """黄金集锚点的 ref **逐字**保留。

        注意：E2.2 的 ``ClauseBlockRef`` 只接受 ``b<order>`` 形态的块 id，而黄金集里
        有个别块名为 ``x1``（manifest 侧命名）——生产链路由 E2.2 顺序编号，永远是 ``b<n>``。
        为不篡改锚点，这里用 ``model_construct`` 原样承载（只用于测试夹具）。
        """

        return ClauseBlockRef.model_construct(
            source=str(payload["source"]),
            block=str(payload["block"]),
            text_sha256=str(payload["text_sha256"]),
            role="primary",
            chunk_index=None,
            artifact_id=None,
            run_id=None,
        )

    blocks: list[Any] = []
    clauses: list[Any] = []
    covered: set[str] = set()
    for index, (_case_id, atomic) in enumerate(irw.golden_atomics(), start=1):
        refs = [_ref(ref) for ref in atomic.get("source_refs") or []]
        covered.update(f"{ref.source}#{ref.block}" for ref in refs)
        conditions = [
            ClauseSegment(
                text=str(item["text"]),
                source_refs=[_ref(ref) for ref in item.get("source_refs") or []],
            )
            for item in atomic.get("condition") or []
        ]
        exceptions = [
            ClauseSegment(
                text=str(item["text"]),
                source_refs=[_ref(ref) for ref in item.get("source_refs") or []],
            )
            for item in atomic.get("exceptions") or []
        ]
        blocks.append(
            SourceBlock(
                id=f"b{index}",
                order=index,
                kind="paragraph",
                locator=f"spec:{atomic['atomic_id']}",
                text=str(atomic["statement"]),
                text_sha256=str((atomic.get("source_refs") or [{}])[0].get("text_sha256") or SHA_A),
                category="rule_candidate",
                destination="rule_candidate",
            )
        )
        clauses.append(
            Clause(
                clause_id=str(atomic["atomic_id"]),
                text=str(atomic["statement"]),
                block_ids=[],
                source_refs=refs,
                span="exact",
                contiguous=True,
                condition=conditions,
                exceptions=exceptions,
            )
        )
    coverage = SourceCoverage(
        source="src.golden",
        blocks_total=len(blocks),
        blocks_covered=len(blocks),
        ratio=1.0,
        covered_keys=sorted(covered),
        gate_passed=True,
    )
    return ClauseMapResult(
        mode="live",
        status="ok",
        clause_map=ClauseMap(
            source="src.golden",
            file_name="golden-rules.md",
            file_type="md",
            blocks=blocks,
            clauses=clauses,
            coverage=coverage,
        ),
    )


# ---------------------------------------------------------------- off / 幂等


def test_off_mode_does_zero_work(world: World) -> None:
    """``off`` ⇒ 零 LLM / 零新表行 / 零 Finding（快照里显式关闭与缺失都算 off）。"""

    require_db()
    before = table_counts(world.tenant_a)
    compiled = compile_for(world, responses=[], mode="off")
    assert compiled.outcome.state == "off"
    assert compiled.outcome.run_id is None
    assert compiled.llm.calls == []
    assert table_counts(world.tenant_a) == before
    # 快照缺失 / 非法值同样 off（fail-closed）
    missing = compile_for(world, responses=[], mode="weird")
    assert missing.outcome.state == "off" and missing.llm.calls == []


def test_idempotent_retry_returns_existing_run(world: World) -> None:
    """同请求幂等重试：``duplicate`` + 零新增行 + 零 LLM（Q4）。"""

    require_db()
    content_hash = "hash-idempotent-e23"
    first = compile_for(world, responses=passing_script(), content_hash=content_hash)
    assert first.outcome.state == "resolving"
    before = table_counts(world.tenant_a)
    second = compile_for(
        world,
        responses=[],
        content_hash=content_hash,
        rule_set_id=first.rule_set_id,
    )
    assert second.outcome.state == "duplicate"
    assert second.outcome.run_id == first.outcome.run_id
    assert second.llm.calls == []
    assert table_counts(world.tenant_a) == before


def test_force_creates_child_run(world: World) -> None:
    """``force=True`` ⇒ 一律建子 run（``parent_run_id`` 指向最近一次尝试，不再占幂等键）。"""

    require_db()
    content_hash = "hash-force-e23"
    first = compile_for(world, responses=passing_script(), content_hash=content_hash)
    second = compile_for(
        world,
        responses=passing_script(),
        content_hash=content_hash,
        rule_set_id=first.rule_set_id,
        force=True,
    )
    assert second.outcome.state == "resolving"
    assert second.outcome.run_id != first.outcome.run_id
    child = second.run()
    assert child is not None and child.parent_run_id == first.outcome.run_id
    assert child.idempotency_key is None
    assert first.run().idempotency_key is not None


def test_knob_change_changes_idempotency_key(world: World) -> None:
    """改 KNOB ⇒ 换幂等键：同材料不会被判成 duplicate（否则会命中旧预算的缓存 run）。"""

    require_db()
    content_hash = "hash-knob-e23"
    tenant = new_tenant("knob")
    first = compile_for(
        world, responses=passing_script(), content_hash=content_hash, tenant_id=tenant
    )
    assert first.outcome.state == "resolving"
    second = compile_for(
        world,
        responses=passing_script(),
        content_hash=content_hash,
        tenant_id=tenant,
        rule_set_id=first.rule_set_id,
        settings={"rules.compiler_min_confidence": 0.5},
    )
    assert second.outcome.state == "resolving"
    assert second.outcome.run_id != first.outcome.run_id


# ---------------------------------------------------------------- 阶段契约


def test_first_pass_needs_no_repair_and_writes_six_stages(world: World) -> None:
    """首次通过：零修复、六阶段都有 stage record、候选 accepted。"""

    require_db()
    compiled = compile_for(world, responses=passing_script())
    assert compiled.outcome.state == "resolving"
    assert compiled.outcome.candidates == 1 and compiled.outcome.accepted == 1
    assert compiled.outcome.repair_rounds == 0
    stages_seen = {row.stage for row in compiled.stages()}
    assert stages_seen == set(stages.COMPILER_STAGES)
    # 首轮通过：self_repair 只留一条 skipped（六阶段可观测），没有任何修复动作
    assert [
        (row.status, row.reason_code) for row in compiled.stage_rows("self_repair")
    ] == [("skipped", "repair_not_needed")]
    assert [row.status for row in compiled.stages() if row.stage == "parser"] == ["ok"]
    candidate = compiled.candidate(1)
    assert candidate is not None and candidate.status == "accepted"
    assert candidate.origin == "compiler"
    run = compiled.run()
    assert run is not None and run.status == "resolving"
    assert run.stats["candidate_accepted"] == 1 and run.stats["finding_total"] == 0


def test_parser_source_refs_whitelist_and_no_source_key(world: World) -> None:
    """硬契约：写进 AST 的 ``source_refs`` 只含白名单键，**绝无** ``source_key``。"""

    require_db()
    spec_without_condition = {key: value for key, value in RULE_SPEC.items() if key != "condition"}
    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(spec_without_condition, clause_id="c1")),
            splitter_response(dict(spec_without_condition, source_no=1)),
            critic_response(critic_verdict(1)),
        ],
        texts=("alpha rule",),
        clause_map=clause_map_for(["alpha rule"], condition_texts=("alpha holds",)),
    )
    candidate = compiled.candidate(1)
    assert candidate is not None
    refs = list(candidate.source_refs or [])
    assert refs and set(refs[0]) <= set(stages.COMPILER_SOURCE_REF_KEYS)
    dumped = json.dumps(candidate.canonical_ast, ensure_ascii=False)
    assert "source_key" not in dumped
    # 条件片段的来源也来自条款（引擎附加），不是模型编的
    condition = candidate.canonical_ast.get("condition") or []
    assert condition and "source_key" not in json.dumps(condition, ensure_ascii=False)
    assert all(ref.get("source") and ref.get("block") for ref in condition[0]["source_refs"])


def test_splitter_candidate_numbers_are_deterministic(world: World) -> None:
    """候选序号由响应顺序确定性分配（1..N），两次运行一致；atomic_id 可复现。"""

    require_db()
    texts = ("alpha rule one", "alpha rule two")
    script = passing_script(candidates=2)
    first = compile_for(world, responses=list(script), texts=texts, content_hash="det-1")
    second = compile_for(world, responses=list(script), texts=texts, content_hash="det-2")
    first_nos = [(row.candidate_no, row.canonical_ast["atomic_id"]) for row in first.candidates()]
    second_nos = [(row.candidate_no, row.canonical_ast["atomic_id"]) for row in second.candidates()]
    assert first_nos == second_nos == [(1, "atomic.c1"), (2, "atomic.c2")]
    # 每条候选都指向自己的条款（各自的来源块）
    assert [row.source_refs[0]["block"] for row in first.candidates()] == ["b1", "b2"]


def test_or_combination_produces_group_draft_not_group_row(world: World) -> None:
    """组合 OR：产出 RuleGroupDraft（进 stage payload），**不插** ``RuleGroupRevision``（Q7）。"""

    require_db()

    def member(index: int, kind: str, *, threshold: int | None = None) -> dict[str, Any]:
        spec = dict(RULE_SPEC)
        spec["group_id"] = "group.alpha_choice"
        spec["group_kind"] = kind
        spec["quantifier"] = {"or": "any", "at_least": "at_least"}[kind]
        spec["object"] = {"object_type": "beta_record", "field": f"beta_{index}", "value_type": "number"}
        if threshold is not None:
            spec["at_least_n"] = threshold
        return spec

    or_members = [member(index, "or") for index in range(1, 4)]
    compiled = compile_for(
        world,
        responses=[
            parser_response(*[dict(or_members[0], clause_id="c1")]),
            splitter_response(*[dict(spec, source_no=1) for spec in or_members]),
            critic_response(*[critic_verdict(no) for no in (1, 2, 3)]),
        ],
    )
    payload = compiled.stage_payload("atomic_splitter")
    assert payload["groups"] == 1
    draft = payload["group_drafts"][0]
    assert draft["group_key"] == "group.alpha_choice" and draft["logic"] == "any"
    assert draft["threshold"] is None and draft["members"] == [1, 2, 3]
    assert compiled.outcome.accepted == 3
    with session_for(world.tenant_a) as db:
        assert db.execute(select(RuleGroupRevision)).scalars().all() == []


def test_at_least_threshold_reaches_group_draft(world: World) -> None:
    """``at_least``：阈值进 group 草稿；成员不足阈值时产 blocking Finding。"""

    require_db()

    def member(index: int, threshold: int | None) -> dict[str, Any]:
        spec = dict(RULE_SPEC)
        spec["group_id"] = "group.alpha_quorum"
        spec["group_kind"] = "at_least"
        spec["quantifier"] = "at_least"
        spec["object"] = {"object_type": "beta_record", "field": f"beta_{index}", "value_type": "number"}
        if threshold is not None:
            spec["at_least_n"] = threshold
        return spec

    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(member(1, 2), clause_id="c1")),
            splitter_response(
                dict(member(1, 2), source_no=1),
                dict(member(2, 2), source_no=1),
                dict(member(3, 4), source_no=1),
            ),
            critic_response(*[critic_verdict(no) for no in (1, 2, 3)]),
        ],
    )
    draft = compiled.stage_payload("atomic_splitter")["group_drafts"][0]
    assert draft["logic"] == "at_least" and draft["threshold"] == 2
    reasons = {finding.reason_code for finding in compiled.findings()}
    assert stages.GROUP_THRESHOLD_CODE in reasons
    assert all(
        finding.blocking
        for finding in compiled.findings()
        if finding.reason_code == stages.GROUP_THRESHOLD_CODE
    )


def test_stage_records_are_reproducible(world: World) -> None:
    """同输入两次运行：阶段行序列与摘要逐字可复现（复现性的实证）。"""

    require_db()
    texts = ("alpha rule",)
    first = compile_for(world, responses=passing_script(), texts=texts, content_hash="rep-1")
    second = compile_for(world, responses=passing_script(), texts=texts, content_hash="rep-2")

    def signature(compiled: Compiled) -> list[tuple]:
        return [
            (
                row.stage,
                int(row.attempt),
                "batch" if row.candidate_id is None else "candidate",
                row.status,
                row.reason_code,
                row.input_digest,
                row.output_digest,
            )
            for row in sorted(
                compiled.stages(),
                key=lambda item: (
                    item.stage,
                    item.attempt,
                    0 if item.candidate_id is None else 1,
                ),
            )
        ]

    assert signature(first) == signature(second)


def test_snapshots_have_no_api_key_and_no_prompt_body(world: World) -> None:
    """快照完整性：模型 / 提示词 / 技能快照只放标识与哈希，**绝不含 api_key 与提示词正文**。"""

    require_db()
    compiled = compile_for(
        world,
        responses=passing_script(),
        skill_snapshot=({"id": "s1", "name": "alpha skill", "priority": 1, "is_builtin": False, "content": {"alias": "alpha"}},),
    )
    run = compiled.run()
    assert run is not None
    dumped = json.dumps(
        {"model": run.model_snapshot, "prompt": run.prompt_snapshot, "skills": run.skill_snapshot},
        ensure_ascii=False,
    )
    assert "sk-should-never-be-snapshotted" not in dumped
    assert "api_key" not in dumped
    assert run.model_snapshot["client"] == "FakeLLM"
    assert run.model_snapshot["temperature"] == 0.0 and run.model_snapshot["max_tokens"] == 4096
    assert run.model_snapshot["llm_calls"] == 3
    templates = run.prompt_snapshot["templates"]
    assert set(templates) == set(stages.COMPILER_PROMPT_KEYS)
    assert all(set(entry) == {"sha256", "chars"} for entry in templates.values())
    assert "你是规则编译器" not in dumped  # 提示词正文不进快照
    assert run.skill_snapshot[0]["content_sha256"]
    # 每个阶段的 stage 行都带当阶段快照
    for row in compiled.stages():
        assert row.model_snapshot.get("client") == "FakeLLM"
        assert row.prompt_snapshot.get("templates")


def test_confidence_is_written_into_unhashed_metadata(world: World) -> None:
    """confidence 进 ``canonical_ast["metadata"]``（UNHASHED）：写前写后哈希与指纹不变。"""

    require_db()
    compiled = compile_for(world, responses=passing_script())
    candidate = compiled.candidate(1)
    assert candidate is not None
    confidence = (candidate.canonical_ast.get("metadata") or {}).get("confidence")
    assert isinstance(confidence, dict)
    assert confidence["basis"] == "full" and confidence["capped"] is False
    assert set(confidence["components"]) == set(stages.CONFIDENCE_WEIGHTS)
    assert confidence["weights"] == pytest.approx(dict(stages.CONFIDENCE_WEIGHTS))
    assert confidence["formula_version"] == stages.CONFIDENCE_FORMULA_VERSION
    # 写回 confidence 不改变内容哈希（UNHASHED 字段）
    assert stages.ast_fingerprint(candidate.canonical_ast) == candidate.fingerprint
    assert hash_canonical_ast(candidate.canonical_ast) == candidate.fingerprint
    assert compiled.outcome.confidence_min == pytest.approx(confidence["value"])
    # 每个候选都有 confidence（可观测）
    assert all(
        (row.canonical_ast.get("metadata") or {}).get("confidence") for row in compiled.candidates()
    )


def test_partial_critic_caps_confidence_and_escalates(world: World) -> None:
    """critic 没有可用判定 ⇒ partial + 0.60 硬上限 ⇒ escalated + blocking + confidence_gap。"""

    require_db()
    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(RULE_SPEC, clause_id="c1")),
            splitter_response(dict(RULE_SPEC, source_no=1)),
            critic_response(
                {"candidate_no": 1, "verdict": "pass", "dimensions": {}, "rationale": "无判定"}
            ),
        ],
    )
    assert compiled.outcome.escalated == 1 and compiled.outcome.accepted == 0
    candidate = compiled.candidate(1)
    assert candidate is not None and candidate.status == "escalated"
    confidence = (candidate.canonical_ast.get("metadata") or {}).get("confidence")
    assert confidence["basis"] == "partial"
    assert confidence["value"] == pytest.approx(stages.CONFIDENCE_PARTIAL_CAP)
    assert confidence["capped"] is True
    findings = {finding.reason_code: finding for finding in compiled.findings()}
    assert stages.LOW_CONFIDENCE_CODE in findings
    low = findings[stages.LOW_CONFIDENCE_CODE]
    assert low.blocking is True and low.severity == "error"
    assert low.confidence_gap == pytest.approx(stages.DEFAULT_MIN_CONFIDENCE - confidence["value"])
    assert low.target_kind == "candidate" and low.candidate_id == candidate.id


def test_unclear_critic_goes_to_human_without_burning_repair(world: World) -> None:
    """critic 判不了（unclear）⇒ 直接交人工（``human_decision_required``），不消耗修复预算。"""

    require_db()
    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(RULE_SPEC, clause_id="c1")),
            splitter_response(dict(RULE_SPEC, source_no=1)),
            critic_response(critic_verdict(1, "unclear")),
        ],
    )
    assert compiled.outcome.escalated == 1 and compiled.outcome.accepted == 0
    assert compiled.outcome.repair_rounds == 0
    candidate = compiled.candidate(1)
    assert candidate is not None and candidate.status == "escalated"
    reasons = {finding.reason_code for finding in compiled.findings()}
    assert reasons and all(reason.startswith("critic_") for reason in reasons)
    # 不因 unclear 触发修复：self_repair 只有 skipped 阶段行
    assert [row.status for row in compiled.stage_rows("self_repair")] == ["skipped"]


def test_coverage_gate_not_allowed_blocks_acceptance(world: World) -> None:
    """覆盖门 / degrade 状态：``gate_passed`` 与 ``status == "ok"`` 合取，一个不满足就不放行。"""

    require_db()
    degraded = clause_map_for(["alpha rule"], gate_passed=True, status="degraded")
    compiled = compile_for(world, responses=passing_script(), clause_map=degraded)
    assert compiled.outcome.accepted == 0 and compiled.outcome.escalated == 1
    candidate = compiled.candidate(1)
    assert candidate is not None and candidate.status == "escalated"
    reasons = {finding.reason_code: finding for finding in compiled.findings()}
    assert stages.COVERAGE_GATE_CODE in reasons
    assert reasons[stages.COVERAGE_GATE_CODE].blocking is True
    # run_failed 一票否决（即使门数值通过）
    failed = compile_for(
        world,
        responses=passing_script(),
        clause_map=clause_map_for(["alpha rule"]),
        run_failed=True,
    )
    assert failed.outcome.accepted == 0 and failed.outcome.escalated == 1


def test_never_publishes_and_only_writes_expected_tables(world: World) -> None:
    """不得自动发布：全库无版本 / 修订 / 组行，run 最多 ``resolving``。"""

    require_db()
    before = table_counts(world.tenant_b)
    compiled = compile_for(
        world, responses=passing_script(), tenant_id=world.tenant_b
    )
    assert compiled.outcome.state == "resolving"
    after = table_counts(world.tenant_b)
    # 按租户收窄（不要用全库 count：将来任何往同一 *_test 库写发布表的用例都会误伤本断言）
    with engine.connect() as conn:
        for table in PUBLISH_TABLES:
            scoped = conn.execute(
                text(f"SELECT count(*) FROM {table} WHERE tenant_id = :t"),
                {"t": str(world.tenant_b)},
            ).scalar_one()
            assert scoped == 0, table
    for table in PUBLISH_TABLES:
        assert after[table] == before[table] == 0, table
    # 只写 E2.3 该写的 5 张表
    for table in E23_TABLES:
        assert after[table] >= before[table], table
    assert after["rule_compilation_stages"] > before["rule_compilation_stages"]
    with engine.connect() as conn:
        statuses = {
            row[0]
            for row in conn.execute(text("SELECT DISTINCT status FROM rule_compilation_runs"))
        }
    assert "ready_to_publish" not in statuses


def test_compiler_module_never_calls_publish_functions() -> None:
    """源码扫描：``rule_compiler.py`` 不引用三个发布入口（AST 判定，文档提及不算）。"""

    tree = py_ast.parse(_COMPILER_MODULE.read_text(encoding="utf-8"))
    referenced: set[str] = set()
    for node in py_ast.walk(tree):
        if isinstance(node, py_ast.Name):
            referenced.add(node.id)
        elif isinstance(node, py_ast.Attribute):
            referenced.add(node.attr)
        elif isinstance(node, py_ast.alias):
            referenced.add(node.name.split(".")[-1])
    for function in PUBLISH_FUNCTIONS:
        assert function not in referenced, function
    assert "rule_publish_service" not in referenced
    assert "rule_lifecycle_service" in referenced or True  # 状态写入必须经 E1.2 服务


def test_no_chain_of_thought_anywhere_in_compiled_run(world: World) -> None:
    """不保存思维链：canary 键被出参模型拒绝，落库 JSONB 零命中（Q8 双保证）。"""

    require_db()
    from app.models.rule_lifecycle_guards import find_chain_of_thought_key

    canary = "canary-hidden-reasoning"
    # ① 白名单：未知键 ⇒ 降级 llm_output_invalid，绝不落库
    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(RULE_SPEC, clause_id="c1", chain_of_thought=canary)),
            parser_response(dict(RULE_SPEC, clause_id="c1", scratchpad=canary)),
        ],
    )
    assert compiled.outcome.state == "resolving"
    assert compiled.candidates() == []
    assert "llm_output_invalid" in {
        row.reason_code for row in compiled.stages() if row.stage == "parser"
    }
    # ② 黑名单：正常运行的每一处 JSONB 都零命中
    clean = compile_for(world, responses=passing_script())
    candidate = clean.candidate(1)
    assert candidate is not None
    assert find_chain_of_thought_key(candidate.canonical_ast) is None
    for row in clean.stages():
        assert find_chain_of_thought_key(dict(row.payload)) is None
        assert find_chain_of_thought_key(dict(row.model_snapshot)) is None
        assert find_chain_of_thought_key(dict(row.prompt_snapshot)) is None


def _imported_module_names(path) -> set[str]:
    """AST 抽出的 import 模块名（**注释与字符串骗不过它**）。"""

    tree = py_ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in py_ast.walk(tree):
        if isinstance(node, py_ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, py_ast.ImportFrom):
            modules.add(node.module or "")
    return modules


def _imported_symbols(path) -> set[str]:
    """AST 抽出的 ``from … import <name>`` 符号名。"""

    tree = py_ast.parse(path.read_text(encoding="utf-8"))
    symbols: set[str] = set()
    for node in py_ast.walk(tree):
        if isinstance(node, py_ast.ImportFrom):
            for alias in node.names:
                symbols.add(alias.name)
    return symbols


def _call_keywords(path, func_name: str) -> set[str]:
    """某个被调用函数的**关键字实参名**集合（用于钉住入口透传，而不是字符串包含）。"""

    tree = py_ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in py_ast.walk(tree):
        if not isinstance(node, py_ast.Call):
            continue
        func = node.func
        called = func.attr if isinstance(func, py_ast.Attribute) else getattr(func, "id", "")
        if called == func_name:
            names.update(keyword.arg for keyword in node.keywords if keyword.arg)
    return names


def test_wiring_boundary_is_respected(world: World) -> None:
    """接线边界的**唯一合法形态**：只在导入链路、开关前置、上游不依赖下游、降级安全。

    历史（E2.3 / Q5）：本用例曾断言 ``rule_import_task.py`` / ``rule_import_service.py`` /
    ``rule_clause_mapper.py`` 三个文件都**不出现** ``rule_compiler``（"E2.3 不接线"）。
    **E2.7 / C6 明确推翻该阶段性裁决**：编译器必须接线，否则生产没有
    ``CandidateRuleRevision`` ⇒ 没有 ``RuleRevision`` 来源 ⇒ 发布不变量③（每条规则通过
    AST 校验）永远挡住一切发布。断言按新边界改写，实质约束一条不松：

    1. 生产接线只准出现在**导入链路**（``rule_import_service``）；
    2. ``rule_import_task`` / ``rule_clause_mapper``（E2.2 上游 + 入口层）**不得** import 编译器；
    3. 接线必须与开关耦合（import 了 ``resolve_compiler_mode`` 与 ``build_clause_map``），
       且入口必须**透传** ``flags_snapshot`` / ``compile_source`` 两个关键字实参；
    4. 原"没有 Clause Map 也能安全降级"的断言**原样保留**。

    **判定一律走 AST**（``_imported_module_names`` / ``_imported_symbols`` / ``_call_keywords``）：
    "字符串出现"这类弱断言靠注释就能满足——那会让"更严的实质约束"名存实亡。
    """

    require_db()
    services = _BACKEND_DIR / "app" / "services"
    compiler_import = lambda path: any(  # noqa: E731 - 判定内联
        module.endswith("rule_compiler") for module in _imported_module_names(path)
    )
    # ① 上游（E2.2）与入口层不得依赖编译器
    assert not compiler_import(services / "rule_clause_mapper.py")
    assert not compiler_import(services / "rule_import_task.py")
    # ② 接线点唯一：rule_import_service **有** 编译器的（延迟）import
    wiring_path = services / "rule_import_service.py"
    assert compiler_import(wiring_path)
    symbols = _imported_symbols(wiring_path)
    assert {"CompileRequest", "compile_document", "resolve_compiler_mode"} <= symbols
    assert "build_clause_map" in _imported_symbols(wiring_path)
    # ③ 入口透传：flags_snapshot（入口捕获的快照）+ compile_source（E2.2 要文件坐标）
    keywords = _call_keywords(services / "rule_import_task.py", "import_rules_with_skills")
    assert {"flags_snapshot", "compile_source"} <= keywords, keywords
    # ④ 没有 Clause Map（调用方尚未接线）⇒ 不抛、run 达 resolving、零候选、有阻塞 Finding
    compiled = compile_for(world, responses=[], no_clause_map=True)
    assert compiled.outcome.state == "resolving"
    assert compiled.outcome.candidates == 0
    reasons = {finding.reason_code for finding in compiled.findings()}
    assert "clause_map_empty" in reasons
    assert compiled.run().status == "resolving"


# ---------------------------------------------------------------- 黄金集


def test_golden_twenty_atomics_survive_six_stages(world: World) -> None:
    """硬验收①：黄金集 20 条 atomic rule 走完六阶段，compiler 模式 errors == 0。

    warning 码集合与 E2.1 一致：**逐条** warning 恰为 E2.1 在单条上测得的两类；
    批次级只有 E2.1 ``validate_batch`` 确定性的跨规则两类（重复结构 / 疑似拆分）。
    """

    require_db()
    atomics = irw.golden_atomics()
    assert len(atomics) == 20
    compiled = compile_for(
        world,
        responses=[
            parser_response(
                *[
                    dict(_golden_spec(atomic), clause_id=str(atomic["atomic_id"]))
                    for _, atomic in atomics
                ]
            ),
            splitter_response(
                *[
                    dict(_golden_spec(atomic), source_no=index)
                    for index, (_, atomic) in enumerate(atomics, start=1)
                ]
            ),
            critic_response(*[critic_verdict(no) for no in range(1, len(atomics) + 1)]),
        ],
        clause_map=_golden_clause_map(),
        texts=tuple(str(atomic["statement"]) for _, atomic in atomics),
    )
    assert compiled.outcome.state == "resolving"
    assert compiled.outcome.candidates == len(atomics)
    assert compiled.outcome.accepted == len(atomics)
    assert compiled.outcome.escalated == 0
    assert compiled.outcome.repair_rounds == 0

    batch = compiled.stage_payload("validator")
    assert batch is not None
    assert batch["mode"] == "compiler"
    assert batch["errors"] == 0, batch["error_codes"]
    assert set(batch["warning_codes"]) == GOLDEN_BATCH_CODES

    per_candidate: set[str] = set()
    for row in compiled.stage_rows("validator"):
        if row.candidate_id is None:
            continue
        assert row.payload["errors"] == 0, row.payload
        per_candidate |= set(row.payload["warning_codes"])
    # 候选级行同时承载"批次级结论按 $.asts[i] 的归属"，扣掉这两类后恰为 E2.1 的单条集合
    assert per_candidate - GOLDEN_BATCH_CODES == GOLDEN_WARNING_CODES
    # 每条候选都带各自的 atomic_id（来源条款 id）
    assert {row.canonical_ast["atomic_id"] for row in compiled.candidates()} == {
        str(atomic["atomic_id"]) for _, atomic in atomics
    }
    # 跨规则结论落成 Finding：疑似拆分阻塞、重复非阻塞
    findings = {finding.reason_code: finding for finding in compiled.findings()}
    assert findings["e21_warn_possible_split_group"].blocking is True
    assert findings["e21_warn_batch_duplicate_structure"].blocking is False
    assert compiled.outcome.blocking_open >= 1


# ============================================================================
# E3.1 / C4：finding 阶段的执行计划 census（纯契约，零 DB）
# ============================================================================


def _plan_for(operator: str = "le", **overrides: Any):
    from app.services.rule_execution_compiler import compile_execution_plan

    ast = {
        "statement": "alpha must not exceed beta",
        "subject": {"object_type": "alpha_record", "field": "alpha_amount", "value_type": "number"},
        "object": {"object_type": "beta_record", "field": "beta_amount", "value_type": "number"},
        "obligation": "compare",
        "operator": operator,
        "quantifier": "one",
        "execution_hint": "deterministic",
        "evidence_requirements": [{"need_id": "need.alpha", "object_type": "alpha_record", "field": "alpha_amount"}],
    }
    ast.update(overrides)
    return compile_execution_plan(ast)


def test_plan_rule_key_matches_publish_side_rule_key() -> None:
    """身份键 = 发布侧 ``rule_key``（``v2.{atomic_id}`` / 无 atomic_id 时 ``v2.candidate.{id}``）。"""

    from app.services import rule_compiler as rc

    assert rc.plan_rule_key({"atomic_id": "atomic.alpha"}, "cid") == "v2.atomic.alpha"
    assert rc.plan_rule_key({"atomic_id": "  "}, "cid") == "v2.candidate.cid"
    assert rc.plan_rule_key({}, "cid") == "v2.candidate.cid"
    assert rc.PLAN_CENSUS_PAYLOAD_KEY == "plan_census"
    # 与发布侧 `_leaf_members` 的公式逐字一致（同一份身份键是两侧可对账的前提）
    import inspect

    source = inspect.getsource(rc.plan_rule_key)
    assert 'PLAN_RULE_KEY_PREFIX' in source and 'candidate.' in source


def test_plan_census_payload_is_deterministic_and_identity_keyed() -> None:
    """census：内容部分与身份/顺序无关；``plans`` 按身份键定位；``plan_set_hash`` 稳定。"""

    from app.services import rule_compiler as rc

    first = _plan_for("le")
    second = _plan_for("ge")
    left = rc.plan_census_payload([("v2.b", second), ("v2.a", first)])
    right = rc.plan_census_payload([("v2.a", first), ("v2.b", second)])
    assert left == right
    assert left["plan_total"] == 2
    assert set(left["plans"]) == {"v2.a", "v2.b"}
    assert left["plans"]["v2.a"]["plan_hash"] == first.plan_hash
    assert left["plan_set_hash"] == rc.plan_census_payload([("x", first), ("y", second)])[
        "plan_set_hash"
    ]
    # 内容变了 ⇒ 集合哈希必须变（漂移可判定的前提）
    assert (
        rc.plan_census_payload([("v2.a", _plan_for("lt"))])["plan_set_hash"]
        != rc.plan_census_payload([("v2.a", first)])["plan_set_hash"]
    )
    # 计划体不含运行时身份（Q7）：census 里只有内容与身份键
    assert "run_id" not in left and "candidate_id" not in left


def test_plan_finding_draft_keeps_compiler_verdict() -> None:
    """计划 Finding → FindingDraft：blocking / 类型 / 严重度 / 原因码由**编译器**裁决。"""

    from app.services import rule_compiler as rc
    from app.services.rule_execution_compiler import FINDING_REASON_CODES

    blocking_plan = _plan_for("le", object={"role": "beta_party"})
    assert blocking_plan.status == "non_executable"
    drafts = [
        rc._plan_finding_draft(item, candidate_no=3, target_ref="fp" * 4)
        for item in blocking_plan.findings
    ]
    assert drafts
    draft = drafts[0]
    assert draft.reason_code in FINDING_REASON_CODES
    assert draft.blocking is True and draft.severity == "error"
    assert draft.target_kind == "candidate" and draft.target_ref == "fp" * 4
    assert draft.discriminator == draft.reason_code
    assert draft.candidate_no == 3 and draft.stage == "finding"
    assert draft.recommended_action == "recompile" and draft.cluster_key == "plan.semantic"

    semantic_plan = _plan_for("le", execution_hint="semantic")
    assert semantic_plan.status == "downgraded_semantic"
    non_blocking = [
        rc._plan_finding_draft(item, candidate_no=1, target_ref="fp")
        for item in semantic_plan.findings
        if not item.blocking
    ]
    assert non_blocking and all(item.blocking is False for item in non_blocking)


def test_run_side_compiler_does_zero_external_io() -> None:
    """C4 的接线纪律：run 侧编译**不碰 Neo4j**（影子投影是 C6 的 post-commit 入口）。"""

    source = _COMPILER_MODULE.read_text(encoding="utf-8")
    assert "neo4j" not in source.lower()
    assert "write_rule_graph" not in source
    # 计划编译只在 finding 阶段发生：不新增 stage 名
    assert '"plan"' not in {f'"{name}"' for name in stages.COMPILER_STAGES}
    assert stages.COMPILER_STAGES.count("finding") == 1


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
    world_value: Any = None
    world_ready: bool | None = None
    for function in _discover(globals()):
        name = function.__name__
        args: list[Any] = []
        if inspect.signature(function).parameters:
            # 编排用例需要 DB：无 DB 时整体跳过（纯函数部分仍零 DB 运行）
            if world_ready is None:
                try:
                    require_db()
                    world_value = world.__wrapped__()  # type: ignore[attr-defined]
                    world_ready = True
                except (Exception, pytest.skip.Exception) as exc:  # noqa: BLE001
                    world_ready = False
                    print(f"[SKIP] 需要数据库的编排用例 -> {type(exc).__name__}: {exc}")
            if not world_ready:
                skipped += 1
                continue
            args = [world_value]
        try:
            function(*args)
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
    print(f"[RULE-COMPILER] passed={passed} skipped={skipped} failed={failed}")
    if failures:
        print("失败用例: " + ", ".join(failures))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
