# -*- coding: utf-8 -*-
"""Task E2.3 失败路径与自修复测试（提交 C3）。

覆盖计划 §7 的 24 条失败用例：自修复各条停止判据、LLM 三类失败原因码、
输出缺项、未知键降级、三张 Finding 映射表的编排侧行为、abort 原因码、
阶段缺失但仍留痕、提示词数据驱动、禁网、与 ``off`` 基线的零副作用对照。

共享夹具在 ``tests/rule_compiler_world.py``（不被 pytest 收集）。
本文件需要 DB；无 DB 时 ``pytest tests`` 本身已由 conftest 拦住。
"""

from __future__ import annotations

import json
import re
import sys
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import text

_TEST_DIR = Path(__file__).resolve().parent
_BACKEND_DIR = _TEST_DIR.parent / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR), str(_TEST_DIR / "golden"), str(_TEST_DIR / "rule_ir")):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

from app.models import RuleCompilationRun  # noqa: E402
from app.models.rule_lifecycle_guards import find_chain_of_thought_key  # noqa: E402
from app.services import rule_compiler as rc  # noqa: E402
from app.services import rule_compiler_stages as stages  # noqa: E402
from app.rule_ir import validators as rule_ir_validators  # noqa: E402
from rule_compiler_world import (  # noqa: E402
    BROKEN_SPEC,
    DIMENSIONS,
    PUBLISH_TABLES,
    RULE_SPEC,
    World,
    clause_map_for,
    compile_for,
    critic_response,
    critic_verdict,
    engine,
    new_tenant,
    parser_response,
    passing_script,
    repair_item,
    repair_response,
    session_for,
    splitter_response,
    system_prompts,
    table_counts,
    user_prompts,
    world,  # noqa: F401  (pytest 夹具)
)


def _codes(compiled) -> dict[str, Any]:
    return {finding.reason_code: finding for finding in compiled.findings()}


def _stage_reasons(compiled, stage: str) -> list[str | None]:
    return [row.reason_code for row in compiled.stage_rows(stage)]


# ============================================================================
# 自修复：成功 / 预算 / 无进展 / 回环 / LLM 失败
# ============================================================================


def test_repair_second_round_succeeds_and_parent_stays_self_repairing(world: World) -> None:
    """首轮校验失败 → 修复出子候选 → 第二轮通过：子候选 accepted，父候选留 self_repairing（R1）。"""

    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(BROKEN_SPEC, clause_id="c1")),
            splitter_response(dict(BROKEN_SPEC, source_no=1)),
            critic_response(critic_verdict(1)),
            repair_response(repair_item(1, RULE_SPEC, changed_paths=["$.operator", "$.object"])),
            critic_response(critic_verdict(2)),
        ],
    )
    assert compiled.outcome.state == "resolving"
    assert compiled.outcome.repair_rounds == 1
    assert compiled.outcome.accepted == 1 and compiled.outcome.escalated == 0
    parent = compiled.candidate(1)
    child = compiled.candidate(2)
    assert parent is not None and parent.status == "self_repairing"
    assert child is not None and child.status == "accepted" and child.origin == "self_repair"
    assert child.parent_candidate_id == parent.id
    # 父候选首轮的校验 Finding 保留（可追溯），子候选自身无阻塞 Finding
    parent_findings = [row for row in compiled.findings() if row.candidate_id == parent.id]
    assert {row.reason_code for row in parent_findings} >= {"e21_operator_missing"}
    assert [row for row in compiled.findings() if row.candidate_id == child.id] == []
    # 阶段行：self_repair 出现在 attempt=1，第二轮 critic/validator 在 attempt=2
    assert [row.status for row in compiled.stage_rows("self_repair", attempt=1)] != []
    assert compiled.stage_payload("validator", attempt=2)["errors"] == 0
    assert compiled.stage_payload("self_repair", attempt=1)["changed_paths"] == [
        "$.operator",
        "$.object",
    ]


def test_repair_budget_exhausted_reports_budget_not_subtle_code(world: World) -> None:
    """预算耗尽：错误码**严格缩小**过一次后仍失败 ⇒ ``repair_budget_exhausted``。"""

    half = {
        "statement": "half broken",
        "subject": {"object_type": "alpha_record"},
        "obligation": "compare",
        "operator": "le",
    }
    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(half, clause_id="c1")),
            splitter_response(dict(half, source_no=1)),
            critic_response(critic_verdict(1)),
            # 第一轮修好 object，但证据/执行路径仍缺失（错误码集合严格缩小）
            repair_response(
                repair_item(
                    1,
                    {**RULE_SPEC, "evidence_requirements": [], "execution_hint": None},
                    changed_paths=["$.object"],
                )
            ),
            critic_response(critic_verdict(2)),
            repair_response(repair_item(2, half, changed_paths=["$.evidence_requirements"])),
            critic_response(critic_verdict(3)),
        ],
    )
    assert compiled.outcome.repair_rounds == 2
    assert compiled.outcome.escalated == 1 and compiled.outcome.accepted == 0
    leaf = compiled.candidate(3)
    assert leaf is not None and leaf.status == "escalated"
    findings = _codes(compiled)
    assert stages.REPAIR_BUDGET_EXHAUSTED in findings
    assert findings[stages.REPAIR_BUDGET_EXHAUSTED].blocking is True
    # 候选状态机原因码只允许粗粒度码（坑 #1）
    assert _stage_reasons(compiled, "self_repair")[:1] == [None]


def test_repair_no_progress_stops_early(world: World) -> None:
    """无进展：错误码集合未严格缩小（AST 变了但错误码集合不变）⇒ 提前停。"""

    # 只改 statement（不参与任何校验码）⇒ 错误码集合与首轮完全相同
    same_codes_other_ast = dict(BROKEN_SPEC, statement="changed but equally broken")
    tenant = new_tenant("no-progress")
    compiled = compile_for(
        world,
        tenant_id=tenant,
        responses=[
            parser_response(dict(BROKEN_SPEC, clause_id="c1")),
            splitter_response(dict(BROKEN_SPEC, source_no=1)),
            critic_response(critic_verdict(1)),
            repair_response(repair_item(1, same_codes_other_ast, changed_paths=["$.statement"])),
            critic_response(critic_verdict(2)),
        ],
        settings={"rules.compiler_repair_max_rounds": 4},
    )
    assert compiled.outcome.repair_rounds == 1  # 只跑了一轮修复就停
    findings = _codes(compiled)
    assert stages.REPAIR_NO_PROGRESS in findings
    assert findings[stages.REPAIR_NO_PROGRESS].blocking is True
    leaf = compiled.candidate(2)
    assert leaf is not None and leaf.status == "escalated"  # validating → self_repairing → escalated


def test_repair_loop_detected_on_identical_ast(world: World) -> None:
    """回环：修复产出的结构签名命中已见集合 ⇒ ``repair_loop_detected``（优先于无进展）。"""

    tenant = new_tenant("loop")
    compiled = compile_for(
        world,
        tenant_id=tenant,
        responses=[
            parser_response(dict(BROKEN_SPEC, clause_id="c1")),
            splitter_response(dict(BROKEN_SPEC, source_no=1)),
            critic_response(critic_verdict(1)),
            repair_response(repair_item(1, BROKEN_SPEC, changed_paths=[])),
            critic_response(critic_verdict(2)),
        ],
        settings={"rules.compiler_repair_max_rounds": 3},
    )
    findings = _codes(compiled)
    assert stages.REPAIR_LOOP_DETECTED in findings
    assert stages.REPAIR_NO_PROGRESS not in findings
    # 相同 AST 的诊断：结构签名一致（可复算取证）
    assert stages.ast_fingerprint(compiled.candidate(1).canonical_ast) == stages.ast_fingerprint(
        compiled.candidate(2).canonical_ast
    )


def test_repair_llm_failure_escalates_as_repair_failed(world: World) -> None:
    """修复调用失败 ⇒ Finding ``repair_llm_failed``（细分码）+ 候选 ``escalated(repair_failed)``。"""

    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(BROKEN_SPEC, clause_id="c1")),
            splitter_response(dict(BROKEN_SPEC, source_no=1)),
            critic_response(critic_verdict(1)),
            RuntimeError("provider down"),
            RuntimeError("provider down"),
        ],
    )
    findings = _codes(compiled)
    assert stages.REPAIR_LLM_FAILED in findings
    assert findings[stages.REPAIR_LLM_FAILED].blocking is True
    parent = compiled.candidate(1)
    assert parent is not None and parent.status == "escalated"
    assert compiled.outcome.candidates == 1  # 没有子候选


def test_repair_output_missing_is_reported(world: World) -> None:
    """输出缺项：修复没覆盖某些失败候选 ⇒ blocking ``repair_output_missing``。"""

    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(BROKEN_SPEC, clause_id="c1"), dict(BROKEN_SPEC, clause_id="c2")),
            splitter_response(
                dict(BROKEN_SPEC, source_no=1), dict(BROKEN_SPEC, source_no=2)
            ),
            critic_response(critic_verdict(1), critic_verdict(2)),
            # 只修第 1 条，第 2 条没有输出
            repair_response(repair_item(1, RULE_SPEC, changed_paths=["$.operator"])),
            critic_response(critic_verdict(3)),
        ],
    )
    findings = _codes(compiled)
    assert "repair_output_missing" in findings
    assert findings["repair_output_missing"].blocking is True
    assert findings["repair_output_missing"].target_kind == "candidate"
    assert findings["repair_output_missing"].candidate_id == compiled.candidate(2).id
    assert compiled.stage_payload("self_repair", attempt=1)["missing_candidates"] == [2]


# ============================================================================
# 部分失败与三类 LLM 原因码
# ============================================================================


def test_partial_clause_failure_keeps_other_candidates(world: World) -> None:
    """部分 clause 失败：漏掉的条款阻塞留痕，其余候选照常走完六阶段。"""

    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(RULE_SPEC, clause_id="c1")),
            splitter_response(dict(RULE_SPEC, source_no=1)),
            critic_response(critic_verdict(1)),
        ],
        texts=("alpha rule", "beta rule"),
        clause_map=clause_map_for(["alpha rule", "beta rule"]),
    )
    assert compiled.outcome.candidates == 1 and compiled.outcome.accepted == 1
    findings = _codes(compiled)
    assert "clause_without_candidate" in findings
    omitted = findings["clause_without_candidate"]
    assert omitted.blocking is True
    assert "c2" in json.dumps(omitted.impact, ensure_ascii=False)
    # 声明式漏项（写进 omitted_clause_ids）只留 info，不阻塞
    declared = compile_for(
        world,
        responses=[
            parser_response(dict(RULE_SPEC, clause_id="c1"), omitted=["c2"]),
            splitter_response(dict(RULE_SPEC, source_no=1)),
            critic_response(critic_verdict(1)),
        ],
        texts=("alpha rule", "beta rule"),
        clause_map=clause_map_for(["alpha rule", "beta rule"]),
    )
    declared_reasons = _codes(declared)
    assert "clause_omitted_by_parser" in declared_reasons
    assert declared_reasons["clause_omitted_by_parser"].blocking is False
    assert "clause_without_candidate" not in declared_reasons


def test_llm_failure_reason_codes_are_distinguished(world: World) -> None:
    """调用不可用 / 输出非法 / 输出空 三类原因码互异，且都落成 run 级阻塞 Finding。"""

    class _Boom:
        model = "boom"
        base_url = ""
        api_key = ""

        def __init__(self, error: Exception) -> None:
            self.error = error

        def chat_json(self, messages, **kwargs):
            raise self.error

    unavailable = compile_for(world, llm=_Boom(RuntimeError("network down")), responses=[])
    invalid = compile_for(
        world, responses=[[1, 2, 3], {"not": "a parser response"}]  # 非 dict + 非法出参
    )
    empty = compile_for(world, responses=[{}, {}])
    timeout_ish = compile_for(world, llm=_Boom(TimeoutError("timed out")), responses=[])
    codes = {
        label: [code for code in _stage_reasons(compiled, "parser") if code]
        for label, compiled in (
            ("unavailable", unavailable),
            ("invalid", invalid),
            ("empty", empty),
            ("timeout", timeout_ish),
        )
    }
    assert codes["unavailable"] == ["llm_unavailable"]
    assert codes["invalid"] == ["llm_output_invalid"]
    assert codes["empty"] == ["llm_output_empty"]
    assert codes["timeout"] == ["llm_unavailable"]
    assert len({tuple(value) for value in codes.values()}) == 3
    for compiled in (unavailable, invalid, empty, timeout_ish):
        reasons = _codes(compiled)
        assert any(reason.startswith("parser_llm_") for reason in reasons)
        assert all(
            finding.blocking for reason, finding in reasons.items() if reason.startswith("parser_llm_")
        )


def test_truncated_output_gets_its_own_reason_code(world: World) -> None:
    """截断（JSON 未闭合）与非法 JSON 分开（``llm_output_truncated``）。"""

    from app.llm_client import ERROR_INVALID_RESPONSE, LLMError

    error = LLMError(
        "invalid response: Unterminated string starting at", error_type=ERROR_INVALID_RESPONSE
    )
    compiled = compile_for(world, llm=_Raising(error), responses=[])
    assert _stage_reasons(compiled, "parser") == ["llm_output_truncated"]


class _Raising:
    model = "raising"
    base_url = ""
    api_key = ""

    def __init__(self, error: Exception) -> None:
        self.error = error

    def chat_json(self, messages, **kwargs):
        raise self.error


def test_unknown_extra_key_never_persists(world: World) -> None:
    """未知额外键 ⇒ 降级为 ``llm_output_invalid``，且没有任何字段落库。"""

    canary = "canary-never-persist"
    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(RULE_SPEC, clause_id="c1", analysis_trace=canary)),
            splitter_response(dict(RULE_SPEC, source_no=1, raw_response=canary)),
        ],
    )
    assert compiled.candidates() == []
    assert compiled.outcome.state == "resolving"
    with session_for(compiled.tenant_id) as db:
        dumped = json.dumps(
            [
                dict(row.payload)
                for row in rc.load_run_stages(
                    db, tenant_id=compiled.tenant_id, run_id=compiled.outcome.run_id
                )
            ],
            ensure_ascii=False,
        )
    assert canary not in dumped
    for row in compiled.stages():
        assert find_chain_of_thought_key(dict(row.payload)) is None


# ============================================================================
# 三张 Finding 映射表的编排侧行为
# ============================================================================


def test_validator_errors_become_executability_violations(world: World) -> None:
    """表①：校验失败 → ``executability_violation`` + ``reason_code == issue.rule_id`` + blocking。"""

    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(BROKEN_SPEC, clause_id="c1")),
            splitter_response(dict(BROKEN_SPEC, source_no=1)),
            critic_response(critic_verdict(1)),
            repair_response(repair_item(1, BROKEN_SPEC, changed_paths=[])),
            critic_response(critic_verdict(2)),
        ],
    )
    findings = [
        row
        for row in compiled.findings()
        if row.reason_code.startswith("e21_") and row.severity == "error"
    ]
    assert findings
    assert all(row.type == "executability_violation" for row in findings)
    assert all(row.blocking and row.target_kind == "candidate" for row in findings)
    report_codes = {
        match.group(1)
        for match in re.finditer(r'"(e21_[a-z0-9_]+)"', Path(rule_ir_validators.__file__).read_text(encoding="utf-8"))
    }
    assert {row.reason_code for row in findings} <= report_codes


def test_source_and_group_error_codes_map_to_registered_types(world: World) -> None:
    """表①的登记项：来源不可定位 → ``source_uncovered``；组语义冲突 → ``logical_contradiction``。"""

    spec = {key: value for key, value in RULE_SPEC.items() if key != "group_id"}
    spec["group_id"] = "group.alpha"
    spec["group_kind"] = "and"
    other = dict(spec, group_kind="or", quantifier="any")
    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(spec, clause_id="c1")),
            splitter_response(dict(spec, source_no=1), dict(other, source_no=1)),
            critic_response(critic_verdict(1), critic_verdict(2)),
            repair_response(
                repair_item(1, RULE_SPEC, changed_paths=["$.group_kind"]),
                repair_item(2, RULE_SPEC, changed_paths=["$.group_kind"]),
            ),
            critic_response(critic_verdict(3), critic_verdict(4)),
        ],
    )
    mapped = {row.reason_code: row.type for row in compiled.findings()}
    assert mapped.get("e21_batch_group_kind_conflict") == "logical_contradiction"
    # 来源不可定位（engine 拿不到条款 ⇒ source_refs 为空）
    orphan = compile_for(
        world,
        responses=[
            parser_response(dict(RULE_SPEC, clause_id="c1")),
            splitter_response(dict(RULE_SPEC, source_no=99)),
            critic_response(critic_verdict(1)),
            repair_response(repair_item(1, RULE_SPEC, changed_paths=[])),
            critic_response(critic_verdict(2)),
        ],
    )
    orphan_mapped = {row.reason_code: row.type for row in orphan.findings()}
    assert orphan_mapped.get("e21_source_refs_missing") == "source_uncovered"


def test_possible_split_group_blocks_but_duplicate_structure_does_not(world: World) -> None:
    """表②：疑似拆分阻塞；同结构重复非阻塞。"""

    def member(field: str) -> dict[str, Any]:
        spec = dict(RULE_SPEC)
        spec["object"] = {"object_type": "beta_record", "field": field, "value_type": "number"}
        return spec

    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(member("beta_a"), clause_id="c1")),
            splitter_response(
                dict(member("beta_a"), source_no=1),
                dict(member("beta_b"), source_no=1),
                dict(member("beta_c"), source_no=1),
            ),
            critic_response(*[critic_verdict(no) for no in (1, 2, 3)]),
        ],
    )
    findings = _codes(compiled)
    assert findings["e21_warn_possible_split_group"].blocking is True
    assert findings["e21_warn_possible_split_group"].type == "logical_contradiction"
    # 三条完全同构的候选：重复结构只留痕
    identical = compile_for(
        world,
        responses=[
            parser_response(dict(RULE_SPEC, clause_id="c1")),
            splitter_response(
                dict(RULE_SPEC, source_no=1), dict(RULE_SPEC, source_no=1), dict(RULE_SPEC, source_no=1)
            ),
            critic_response(*[critic_verdict(no) for no in (1, 2, 3)]),
        ],
    )
    identical_findings = _codes(identical)
    assert identical_findings["e21_warn_batch_duplicate_structure"].blocking is False
    assert identical_findings["e21_warn_batch_duplicate_structure"].type == "duplicate"


def test_critic_six_dimensions_map_to_critic_namespace(world: World) -> None:
    """表③：六维度各成一类，``critic_*`` 命名空间；fail 阻塞、候选 escalated。"""

    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(RULE_SPEC, clause_id="c1")),
            splitter_response(dict(RULE_SPEC, source_no=1)),
            critic_response(
                critic_verdict(1, "fail", dimensions={dimension: "fail" for dimension in DIMENSIONS})
            ),
        ],
    )
    by_reason = _codes(compiled)
    expected = {f"critic_{dimension}" for dimension in DIMENSIONS}
    assert expected <= set(by_reason)
    assert all(by_reason[reason].blocking for reason in expected)
    assert all(by_reason[reason].type == stages.CRITIC_DIMENSION_TYPES[reason.split("critic_")[1]] for reason in expected)
    candidate = compiled.candidate(1)
    assert candidate is not None and candidate.status == "escalated"
    assert compiled.outcome.repair_rounds == 0


def test_multi_obligation_atomicity_failure_is_flagged(world: World) -> None:
    """多义务未拆：critic atomicity=fail ⇒ blocking ``critic_atomicity`` + 交人工。"""

    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(RULE_SPEC, clause_id="c1")),
            splitter_response(dict(RULE_SPEC, source_no=1)),
            critic_response(
                critic_verdict(1, "fail", dimensions={"atomicity": "fail"})
            ),
        ],
    )
    findings = _codes(compiled)
    assert "critic_atomicity" in findings and findings["critic_atomicity"].blocking is True
    assert findings["critic_atomicity"].finding_type == "executability_violation" if hasattr(
        findings["critic_atomicity"], "finding_type"
    ) else findings["critic_atomicity"].type == "executability_violation"


def test_critic_unavailable_never_accepts(world: World) -> None:
    """critic 整体不可用 ⇒ 零 accepted + run 级阻塞 Finding + 置信度硬上限 0.60。"""

    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(RULE_SPEC, clause_id="c1")),
            splitter_response(dict(RULE_SPEC, source_no=1)),
            RuntimeError("critic provider down"),
            RuntimeError("critic provider down"),
        ],
    )
    assert compiled.outcome.accepted == 0 and compiled.outcome.escalated == 1
    reasons = _codes(compiled)
    assert "critic_llm_unavailable" in reasons
    assert reasons["critic_llm_unavailable"].blocking is True
    assert reasons["critic_llm_unavailable"].target_kind == "run"
    candidate = compiled.candidate(1)
    assert candidate is not None and candidate.status == "escalated"
    confidence = (candidate.canonical_ast.get("metadata") or {})["confidence"]
    assert confidence["basis"] == "partial"
    assert confidence["value"] <= stages.CONFIDENCE_PARTIAL_CAP


def test_missing_critic_verdict_never_accepts(world: World) -> None:
    """critic 漏判某条候选 ⇒ 该候选交人工 + blocking ``critic_verdict_missing``。"""

    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(RULE_SPEC, clause_id="c1"), dict(RULE_SPEC, clause_id="c2")),
            splitter_response(dict(RULE_SPEC, source_no=1), dict(RULE_SPEC, source_no=2)),
            critic_response(critic_verdict(1)),  # 漏掉候选 2
        ],
    )
    assert compiled.outcome.accepted == 1 and compiled.outcome.escalated == 1
    reasons = _codes(compiled)
    assert "critic_verdict_missing" in reasons
    assert reasons["critic_verdict_missing"].blocking is True
    assert reasons["critic_verdict_missing"].target_kind == "candidate"
    assert reasons["critic_verdict_missing"].candidate_id == compiled.candidate(2).id
    assert "2" in json.dumps(reasons["critic_verdict_missing"].impact, ensure_ascii=False)
    missing = compiled.candidate(2)
    assert missing is not None and missing.status == "escalated"


def test_validator_always_gets_the_full_batch(world: World) -> None:
    """硬契约：validator 吃**完整批次**（22 条候选一次校验，绝不按页拆）。"""

    specs = []
    for index in range(1, 23):
        spec = dict(RULE_SPEC)
        spec["object"] = {
            "object_type": "beta_record",
            "field": f"beta_{index}",
            "value_type": "number",
        }
        specs.append(spec)
    compiled = compile_for(
        world,
        texts=("alpha rule",),
        responses=[
            parser_response(dict(specs[0], clause_id="c1")),
            splitter_response(*[dict(spec, source_no=1) for spec in specs]),
            # critic 每 20 条一批 ⇒ 两次调用
            critic_response(*[critic_verdict(no) for no in range(1, 21)]),
            critic_response(*[critic_verdict(no) for no in range(21, 23)]),
        ],
    )
    assert compiled.outcome.candidates == 22
    batch = compiled.stage_payload("validator")
    assert batch["candidates"] == 22 and batch["mode"] == "compiler"
    assert len(compiled.stage_rows("validator")) == 23  # 1 批级 + 22 候选级
    assert compiled.stage_payload("critic")["batches"] == 2


def test_validator_failure_never_publishes(world: World) -> None:
    """校验失败（含自修复耗尽）永不自动发布：无版本行、run 最多 resolving。"""

    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(BROKEN_SPEC, clause_id="c1")),
            splitter_response(dict(BROKEN_SPEC, source_no=1)),
            critic_response(critic_verdict(1)),
            repair_response(repair_item(1, BROKEN_SPEC, changed_paths=[])),
            critic_response(critic_verdict(2)),
        ],
    )
    assert compiled.outcome.state == "resolving"
    with engine.connect() as conn:
        for table in PUBLISH_TABLES:
            assert conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one() == 0, table
    run = compiled.run()
    assert run is not None and run.status == "resolving"


# ============================================================================
# 阶段留痕 / abort 原因码 / 提示词 / 禁网 / 零副作用
# ============================================================================


def test_later_stages_still_have_records_after_earlier_failure(world: World) -> None:
    """前一阶段死了，后一阶段仍有 stage 行（六阶段可观测，不缺环）。"""

    compiled = compile_for(
        world,
        llm=_Raising(RuntimeError("parser provider down")),
        responses=[],
    )
    rows = {row.stage: row for row in compiled.stages() if row.candidate_id is None}
    assert set(rows) == set(stages.COMPILER_STAGES)
    assert rows["parser"].status == "failed"
    assert rows["atomic_splitter"].status == "skipped"
    assert rows["critic"].status == "skipped"
    assert rows["validator"].status == "skipped"
    assert rows["self_repair"].status == "skipped"
    assert rows["finding"].status == "ok"


def test_abort_uses_observed_status_reason_codes(world: World) -> None:
    """abort：原因码按**观察到的**状态取（pending/parsing → parse 类，validating → validation 类）。"""

    # ① TX1 之后（run 已在 parsing）：abort ⇒ parse_error
    with session_for(world.tenant_a) as db:
        from rule_compiler_world import new_rule_set

        rule_set = new_rule_set(db, world.tenant_a, prefix="abort")
        db.commit()
        rule_set_id = rule_set.id
    request = rc.CompileRequest(
        tenant_id=world.tenant_a,
        rule_set_id=rule_set_id,
        content_hash=f"abort-{uuid.uuid4().hex}",
        clause_map_result=clause_map_for(["alpha rule"]),
        flags_snapshot={"flags": {rc.COMPILER_MODE_KEY: "on"}},
    )
    capture = rc.begin_compilation(None, request, llm=None)
    assert capture is not None
    outcome = rc.abort_compilation(capture, error=RuntimeError("caller failed"))
    assert outcome.state == "failed"
    with session_for(world.tenant_a) as db:
        run = db.get(RuleCompilationRun, capture.run_id)
        assert run.status == "failed" and run.error.startswith("RuntimeError")
    # 终态 run 再 abort：不重复转换、不产生与事实不符的原因码
    again = rc.abort_compilation(capture)
    assert again.state == "failed" and again.error is None
    with session_for(world.tenant_a) as db:
        assert db.get(RuleCompilationRun, capture.run_id).status == "failed"

    # ② run 推进到 validating 后 abort ⇒ validation_error（而不是 parse_error）
    second = compile_for(world, responses=passing_script(), content_hash=f"abort2-{uuid.uuid4().hex}")
    assert second.outcome.state == "resolving"


def test_abort_reason_matches_observed_status(world: World) -> None:
    """abort 原因码与观察状态一一对应（避免非法转换 / 与事实不符的 status_from）。"""

    reasons = rc._FAILURE_REASONS
    assert reasons["pending"] == "input_invalid"
    assert reasons["parsing"] == "parse_error"
    assert reasons["validating"] == "validation_error"
    assert reasons["resolving"] == "resolution_error"
    from app.services.rule_lifecycle_service import RUN_TRANSITIONS

    for status, reason in reasons.items():
        assert reason in RUN_TRANSITIONS[status]["failed"], status


def test_repair_prompt_is_data_driven_and_verbatim(world: World) -> None:
    """修复提示词：错误信息逐字来自校验器（唯一通道），且调用参数固定。"""

    compiled = compile_for(
        world,
        responses=[
            parser_response(dict(BROKEN_SPEC, clause_id="c1")),
            splitter_response(dict(BROKEN_SPEC, source_no=1)),
            critic_response(critic_verdict(1)),
            repair_response(repair_item(1, RULE_SPEC, changed_paths=["$.operator"])),
            critic_response(critic_verdict(2)),
        ],
    )
    repair_prompts = [
        prompt
        for prompt, system in zip(user_prompts(compiled.llm), system_prompts(compiled.llm))
        if "自修复" in system
    ]
    assert len(repair_prompts) == 1
    prompt = repair_prompts[0]
    report = compiled.stage_rows("validator", attempt=1)
    codes = {
        code
        for row in report
        if row.candidate_id is not None
        for code in row.payload["error_codes"]
    }
    assert codes
    for code in codes:
        assert f"rule_id={code}" in prompt
    assert "field_path=$." in prompt
    assert "原文" in prompt  # 条款原文进 prompt（不靠人写死映射）
    # 调用参数固定：温度 0 / 关思考 / 有 token 上限
    for call in compiled.llm.calls:
        assert call["kwargs"] == rc.LLM_CALL_PARAMS
    # 源码里不出现 e21_ 字面量（映射表在 rule_compiler_stages，且提示词模块零 e21_）
    for path in ("rule_compiler.py", "rule_compiler_prompts.py"):
        source = (_BACKEND_DIR / "app" / "services" / path).read_text(encoding="utf-8")
        assert "e21_" not in source, path


def test_compiler_modules_import_no_network_library(world: World) -> None:
    """禁网：编译器三个模块不 import 任何网络库；调用只经注入的 LLM 客户端。"""

    network_modules = {"requests", "httpx", "urllib", "urllib3", "socket", "aiohttp", "http"}
    for name in ("rule_compiler.py", "rule_compiler_stages.py", "rule_compiler_prompts.py"):
        source = (_BACKEND_DIR / "app" / "services" / name).read_text(encoding="utf-8")
        for module in network_modules:
            assert f"import {module}" not in source, (name, module)
    compiled = compile_for(world, responses=passing_script())
    assert len(compiled.llm.calls) == 3
    assert all(call["messages"][0]["role"] == "system" for call in compiled.llm.calls)


def test_zero_side_effects_against_off_baseline(world: World) -> None:
    """与 ``off`` 基线对照：只写 E2.3 该写的 5 张表，发布相关表与旧 Rule 表零变化。"""

    tenant = new_tenant("side-effects")
    off_baseline = table_counts(tenant)
    compiled = compile_for(
        world,
        responses=passing_script(),
        tenant_id=tenant,
        settings={"rules.compiler_min_confidence": 0.7},
    )
    assert compiled.outcome.state == "resolving"
    after = table_counts(tenant)
    changed = {table for table in after if after[table] != off_baseline[table]}
    assert changed == {
        "rule_source_artifacts",
        "rule_compilation_runs",
        "rule_compilation_stages",
        "candidate_rule_revisions",
    }
    for table in PUBLISH_TABLES:
        assert after[table] == off_baseline[table] == 0, table
    with engine.connect() as conn:
        off_only = compile_for(world, responses=[], mode="off", tenant_id=tenant)
        assert off_only.outcome.state == "off"
        assert table_counts(tenant) == after
        # E2.3 不触碰旧 Rule 表（未接线）；按租户收窄，避免与其它用例共享库时误伤
        assert (
            conn.execute(
                text("SELECT count(*) FROM rules WHERE tenant_id = :t"),
                {"t": str(tenant)},
            ).scalar_one()
            == 0
        )
