# -*- coding: utf-8 -*-
"""Task E5.4：证据缺口闭环，晚于重读再判 unverifiable（C1–C3）。

**分层**：A 组纯核（零 DB / 零 LLM）；B 组落库（真 Postgres ``doc_review_test`` + 假 LLM 桩）；
C 组接线与三条要求（judge 用内存桩，零 DB / 零出网）。**零真实 Neo4j**。

**安全闸门（必须早于任何 ``app.*`` 导入）**：独立脚本入口若只导出了 ``PG_PASSWORD``
而没有 ``TEST_DATABASE_URL``，Settings 会回落到 ``backend/.env`` 的 PG_DB（开发库
``doc_review``），随后 ``DROP SCHEMA`` 会直接抹掉开发数据（本仓库已发生过的事故）。

覆盖（对照计划 §5 的测试清单）：

- 三态真值表七行 + 优先级 + **没有第四态**；两张映射表对闭集 total（全兜底）；
- ``material_missing`` 用规则 ``object.literal`` + ``at_least_n``；容器对象 ⇒ ``None``；
- ``absent`` 九条逐条翻假 ⇒ 全部降级（**绝不写 absent**）；``MAX_GAP_ATTEMPTS`` 是结构常量；
- 零业务词表 + 零新别名表（**植入探针反证守卫有牙齿**）；六个冻结断言未改；
- ``present`` ⇒ satisfied + canonical present（slot_key 形 / 指向候选 / active 1 行）；
- conflict 走 ``upsert_conflicting_canonical_fact``（patch 计数=1 / 两段式 / normalized_value 为 None）；
- provider 故障 ⇒ canonical ``not_found``（**绝不冒充 absent**）；legacy 投影绝不 absent；
- 重放幂等（``attempt_count`` 不叠加 / 终态不复位 / active 恒 1）；同保存点双回滚；
- ``shadow`` 零写 / ``off`` 不触证据表（SQL 监听）；接线恰一次且在检索与判定之间（AST）；
- 要求①绿（awaiting ⇒ 零 LLM 调用 + unverifiable + manual_review_required + 无 judge 键）；
- 要求②绿 + **反例守卫**（同一桩在无缺口报告时返回 pass，有缺口报告时必须 unverifiable）；
- 要求③绿（graph fail 保留 + judge_challenged + evidence_gap.challenged + overrides==0）。
"""

from __future__ import annotations

import ast
import json
import re
import sys
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

_TEST_DIR = Path(__file__).resolve().parent
_BACKEND_DIR = _TEST_DIR.parent / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于任何 app.* 导入（缺 _test DSN 时独立脚本退出码 2）。
from db_safety import bind_test_database  # noqa: E402

bind_test_database()

import pytest  # noqa: E402
from sqlalchemy import event, func, select  # noqa: E402

from app.models import (  # noqa: E402
    CanonicalFact,
    Document,
    FactCandidate,
    OcrRun,
    ReviewResult,
    Rule,
)
from app.models import evidence as ev  # noqa: E402
from app.services import evidence_gap_resolver as resolver  # noqa: E402
from app.services import evidence_ingest_service as ingest  # noqa: E402
from app.services import evidence_planner as planner  # noqa: E402
from app.services import evidence_quality_gate as gate  # noqa: E402
from app.services import evidence_retriever as retriever  # noqa: E402
from app.services import review_evidence as review_evidence  # noqa: E402
from app.services import review_judge as judge  # noqa: E402
from app.services import review_service  # noqa: E402
from app.services.rule_compiler_stages import COMPILER_PROMPT_KEYS  # noqa: E402
from app.services.settings_service import MODE_KEYS  # noqa: E402

from evidence_world import (  # noqa: E402
    World,
    make_candidate,
    make_document,
    make_need,
    make_page,
    make_plan,
    make_revision,
    make_rule_set,
    make_run,
    make_span,
    make_version,
    session_for,
    world,  # noqa: F401  (module 级夹具由 pytest 发现)
)
from rule_lifecycle_world import (  # noqa: E402
    make_identity,
    make_revision as make_rule_revision,
    make_run as make_compilation_run,
    make_version as make_rule_version,
    new_rule_set,
)

# ============================================================================
# 守卫辅助（AST）
# ============================================================================

CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x3000, 0x303F),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
    (0xFF00, 0xFFEF),
)


def _has_cjk(value: str) -> bool:
    return any(any(low <= ord(char) <= high for low, high in CJK_RANGES) for char in value)


def _docstrings(tree: ast.AST) -> set[str]:
    values: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc:
                values.add(doc)
    return values


def _diagnostic_literals(node: ast.AST) -> set[int]:
    skip: set[int] = set()
    for inner in ast.walk(node):
        if (
            isinstance(inner, ast.Call)
            and isinstance(inner.func, ast.Attribute)
            and isinstance(inner.func.value, ast.Name)
            and inner.func.value.id == "logger"
        ):
            for argument in inner.args:
                if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                    skip.add(id(argument))
        if isinstance(inner, ast.Raise):
            for argument in ast.walk(inner):
                if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                    skip.add(id(argument))
    return skip


def _cjk_literals(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = _docstrings(tree)
    skipped = _diagnostic_literals(tree)
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in docstrings or id(node) in skipped:
                continue
            if _has_cjk(node.value):
                out.append(node.value)
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        values = node.value
        elements: list[ast.expr] = []
        if isinstance(values, (ast.Tuple, ast.List, ast.Set)):
            elements = list(values.elts)
        elif isinstance(values, ast.Dict):
            elements = [*values.keys, *values.values]
        for element in elements:
            if isinstance(element, ast.Constant) and isinstance(element.value, str):
                if _has_cjk(element.value):
                    out.append(element.value)
    return out


def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    return names


def _names_used(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.keyword) and node.arg:
            names.add(node.arg)
    return names


# ============================================================================
# 夹具与替身（与 E5.1/E5.2 同源口径）
# ============================================================================


def _flags(*, mode: str = "on", kill_switch: bool = False) -> dict:
    return {
        "snapshot_hash": None,
        "kill_switch": kill_switch,
        "effective": {planner.PLANNER_MODE_KEY: mode},
    }


def _scope(
    *,
    fields=(),
    currency=None,
    unit=None,
    value_type=None,
    query_source="llm",
    canonical=(),
    aliases=(),
    aggregate=None,
) -> dict:
    return {
        "fields": list(fields),
        "doc_types": [],
        "query_source": query_source,
        "currency": currency,
        "unit": unit,
        "aggregate": aggregate,
        "value_type": value_type,
        "roles": ["assertion"],
        "ontology": {
            "digest": "x",
            "canonical": list(canonical),
            "aliases": list(aliases),
            "provisional": [],
            "unresolved": not (canonical or aliases),
        },
    }


class StubLLM:
    """假 LLM：按调用序号脚本化出参（零网络）。"""

    model = "stub-gap-model"

    def __init__(self, replies: list | None = None):
        self.replies = list(replies or [])
        self.calls: list[dict] = []

    def chat_json(self, messages=None, **kwargs):
        index = len(self.calls)
        self.calls.append({"messages": messages, "kwargs": dict(kwargs)})
        if index < len(self.replies):
            return self.replies[index]
        return {"hits": []}


def _case(
    db,
    tenant_id: uuid.UUID,
    contract_id: uuid.UUID,
    *,
    tag: str,
    page_count: int = 1,
    lines: dict | None = None,
    with_quality: bool = True,
    asts: list[dict] | None = None,
):
    """建一份"干净"的文档夹具（页 done + run done + 真门 stats），可选带 AST 的已发布版本。"""

    document = make_document(
        db,
        tenant_id,
        contract_id,
        file_type="pdf",
        file_path=f"/tmp/{uuid.uuid4().hex[:8]}.pdf",
        doc_type="委托出口确认单",
    )
    revision = make_revision(db, document, page_count=page_count)
    pages = [
        make_page(db, revision, page_no=index + 1, render_kind="text_layer", ingest_status="done")
        for index in range(page_count)
    ]
    run = make_run(db, document, revision, run_kind="native_text", status="done")
    spans = []
    for page_no in sorted((lines or {}).keys()):
        page = pages[int(page_no) - 1]
        for ordinal, body in enumerate((lines or {})[page_no]):
            spans.append(
                make_span(
                    db,
                    revision,
                    page,
                    run=run,
                    ordinal=ordinal,
                    body=body,
                    bbox=(10.0, 20.0 + 10 * ordinal, 180.0, 30.0 + 10 * ordinal),
                )
            )
    if with_quality:
        texts = {
            int(page_no): "\n".join((lines or {})[page_no])
            for page_no in sorted((lines or {}).keys())
        }
        result = gate.evaluate_document(
            revision=revision,
            run=run,
            pages=pages,
            spans=spans,
            candidates=[],
            page_texts=texts,
        )
        run.stats = {gate.QUALITY_STATS_KEY: result.as_stats()}
        db.flush()
    if asts:
        rule_set = new_rule_set(db, tenant_id, prefix=f"e54-{tag}")
        compilation = make_compilation_run(db, rule_set)
        items = []
        for index, ast in enumerate(asts, start=1):
            identity = make_identity(db, rule_set, rule_key=f"rule.{tag}.{index}")
            rule_revision = make_rule_revision(db, rule_set, identity, ast=ast, revision_no=1)
            items.append((index, rule_revision, None, True))
        version = make_rule_version(
            db, rule_set, status="published", items=items, version_no=1,
            publish_run_id=compilation.id,
        )
    else:
        version = make_version(db, make_rule_set(db, tenant_id, prefix=f"e54-{tag}"), version_no=1)
    plan = make_plan(db, version)
    return SimpleNamespace(
        tag=tag,
        document=document,
        revision=revision,
        pages=pages,
        run=run,
        spans=spans,
        version=version,
        plan=plan,
    )


def _need_for(
    db,
    case,
    *,
    need_key="need.t.money",
    scope=None,
    risk_level="medium",
    ref_rule_ids=None,
    **kwargs,
):
    resolved_scope = scope if scope is not None else _scope(fields=["remarks_amount"])
    fact_type = kwargs.pop("fact_type", None)
    if fact_type is None:
        fact_type = planner.fact_type_for(resolved_scope.get("value_type")) or "money"
    return make_need(
        db,
        case.plan,
        need_key=need_key,
        semantic_query=kwargs.pop("semantic_query", "找出该单据备注栏里的金额与币种"),
        object_scope=resolved_scope,
        risk_level=risk_level,
        fact_type=fact_type,
        ref_rule_ids=list(ref_rule_ids or []),
        **kwargs,
    )


def _run_need(
    db,
    *,
    document,
    revision,
    need,
    llm=None,
    mode: str = retriever.MODE_LIVE,
    knobs=None,
    dry_run=None,
):
    budget = retriever.budget_for(
        retriever.view_of(need), dict(knobs or retriever.BUDGET_DEFAULTS)
    )
    return retriever.retrieve_for_need(
        db,
        document=document,
        revision=revision,
        need=need,
        budget=budget,
        mode=mode,
        llm=llm,
        dry_run=dry_run,
    )


def _proof(*, searched_rows: int = 3, **overrides) -> retriever.ExhaustiveProof:
    payload = {
        "quality_stats_present": True,
        "page_rows_complete": True,
        "local_cover_complete": True,
        "page_read_complete": True,
        "no_runtime_faults": True,
        "no_residual_flags": True,
        "searched_rows": searched_rows,
    }
    payload.update(overrides)
    return retriever.ExhaustiveProof(**payload)


def _outcome(
    *,
    need,
    document,
    revision,
    status,
    reason,
    escalations=(),
    accepted=(),
    proof=None,
    cost_escalations=(),
    legacy_field_hits: int = 0,
    mode: str = retriever.MODE_LIVE,
    dry_run: bool = False,
    searched_rows: int = 0,
) -> retriever.NeedOutcome:
    """按 E5.2 的 ``NeedOutcome`` 契约手工构造一条账（纯数据；**不用真检索**）。"""

    cost = retriever.CostLedger()
    for reason_code in cost_escalations:
        cost.escalate(reason_code)
    cost.rows_scanned = int(searched_rows)
    return retriever.NeedOutcome(
        need_key=need.need_key,
        need_id=need.id,
        document_id=document.id,
        revision_id=revision.id,
        status=status,
        reason=reason,
        layer=None,
        accepted=tuple(accepted),
        items=tuple(accepted),
        coverage=retriever.RetrievalCoverage(
            searched_rows=int(searched_rows), local_complete=True, read_complete=True
        ),
        proof=proof,
        cost=cost,
        escalations=tuple(escalations),
        legacy_field_hits=int(legacy_field_hits),
        mode=mode,
        dry_run=dry_run,
    )


def _retrieval(plan, outcomes, *, mode: str = retriever.MODE_LIVE) -> retriever.TaskOutcome:
    return retriever.TaskOutcome(
        mode=mode,
        plan_id=None if plan is None else plan.id,
        needs=tuple(outcomes),
        shadow=(mode == retriever.MODE_SHADOW),
    )


def _task(case) -> SimpleNamespace:
    return SimpleNamespace(id=case.plan.review_task_id or uuid.uuid4())


def _count(db, model) -> int:
    return int(db.execute(select(func.count(model.id))).scalar_one())


def _resolve(db, case, *, outcomes, mode="live", documents=None, tenant_id=None, plan_result=None):
    return resolver.resolve_gaps(
        db,
        tenant_id=tenant_id or case.document.tenant_id,
        task=_task(case),
        plan_result=plan_result or SimpleNamespace(plan_id=case.plan.id),
        retrieval=_retrieval(case.plan, outcomes, mode=mode),
        documents=[case.document] if documents is None else documents,
        mode=mode,
    )


# ============================================================================
# A 纯核：真值表 / 映射表 / material_gap / absent 九条
# ============================================================================


def test_a1_truth_table_seven_rows_in_priority_order() -> None:
    """三态真值表七行（先命中先定）；**没有第四态**。"""

    rows = [
        (
            "① 任一升级 ⇒ escalated",
            resolver.NeedFacts(
                escalations=("provider_failure",),
                statuses=("escalated",),
                has_outcome=True,
                query_source="llm",
                terms=("x",),
                gate_ran=True,
            ),
            resolver.GAP_ESCALATED,
            "provider_failure",
        ),
        (
            "② 任一 present ⇒ ready",
            resolver.NeedFacts(
                has_present=True,
                statuses=("present",),
                has_outcome=True,
                query_source="llm",
                terms=("x",),
                gate_ran=True,
            ),
            resolver.GAP_READY,
            "evidence_present",
        ),
        (
            "③ material_missing ⇒ awaiting",
            resolver.NeedFacts(material_missing=True, has_outcome=False),
            resolver.GAP_AWAITING,
            "material_missing",
        ),
        (
            "④ 任一 not_found ⇒ awaiting",
            resolver.NeedFacts(
                statuses=("not_found",),
                reasons=("no_proof",),
                has_outcome=True,
                query_source="llm",
                terms=("x",),
                gate_ran=True,
            ),
            resolver.GAP_AWAITING,
            "evidence_not_searched",
        ),
        (
            "⑤ in_scope 全 absent 且九条成立 ⇒ ready",
            resolver.NeedFacts(
                statuses=("absent",),
                reasons=("exhausted",),
                has_outcome=True,
                in_scope_absent_all=True,
                absent_ok=True,
                query_source="llm",
                terms=("x",),
                gate_ran=True,
            ),
            resolver.GAP_READY,
            "exhaustive_absence",
        ),
        (
            "⑥ 没查过（无账）⇒ awaiting",
            resolver.NeedFacts(has_outcome=False),
            resolver.GAP_AWAITING,
            "evidence_not_searched",
        ),
        (
            "⑦ 查不全（穷尽布尔为假）⇒ awaiting",
            resolver.NeedFacts(
                statuses=("not_found",),
                reasons=("page_read_complete",),
                has_outcome=True,
                query_source="llm",
                terms=("x",),
                gate_ran=True,
            ),
            resolver.GAP_AWAITING,
            "evidence_incomplete",
        ),
    ]
    for title, facts, state, reason in rows:
        got_state, got_reason = resolver.classify_need_state(facts)
        assert (got_state, got_reason) == (state, reason), (title, got_state, got_reason)
        assert got_state in resolver.GAP_STATES
    # 越界/未知输入**不产生第四态**（全兜底）
    for facts in (
        resolver.NeedFacts(statuses=("whatever",), reasons=("unknown_code",), has_outcome=True),
        resolver.NeedFacts(terminated="weird-status"),
        resolver.NeedFacts(escalations=("not_a_real_reason",), has_outcome=True),
    ):
        state, reason = resolver.classify_need_state(facts)
        assert state in resolver.GAP_STATES, state
        assert reason in resolver.RESOLUTION_REASON_CODES, reason
    assert resolver.gap_code_for_escalation("not_a_real_reason") == resolver.GAP_CODE_FALLBACK
    assert resolver.gap_code_for_not_found("not_a_real_reason") == resolver.GAP_CODE_FALLBACK


def test_a2_priority_and_need_status() -> None:
    """升级优先于 present；present 优先于 not_found；need 终态词表只有三值。"""

    escalated = resolver.NeedFacts(
        escalations=("conflict_unresolved",),
        has_present=True,
        statuses=("present", "escalated"),
        has_outcome=True,
    )
    assert resolver.classify_need_state(escalated) == (
        resolver.GAP_ESCALATED,
        "value_conflict",
    )
    present = resolver.NeedFacts(
        has_present=True,
        statuses=("present", "not_found"),
        reasons=("accepted", "no_proof"),
        has_outcome=True,
    )
    assert resolver.classify_need_state(present) == (resolver.GAP_READY, "evidence_present")
    assert resolver.need_status_for(resolver.GAP_ESCALATED, has_present=False) == "escalated"
    assert resolver.need_status_for(resolver.GAP_READY, has_present=True) == "satisfied"
    assert resolver.need_status_for(resolver.GAP_READY, has_present=False) == "unsatisfied"
    assert resolver.need_status_for(resolver.GAP_AWAITING, has_present=False) == "unsatisfied"
    # intent 级合成：升级 > 等证据 > ready；无 need 恒 ready
    assert resolver.combine_states(()) == resolver.GAP_READY
    assert resolver.combine_states(("ready", "ready")) == resolver.GAP_READY
    assert resolver.combine_states(("ready", "awaiting_evidence")) == resolver.GAP_AWAITING
    assert (
        resolver.combine_states(("ready", "awaiting_evidence", "escalated"))
        == resolver.GAP_ESCALATED
    )


def test_a3_mapping_tables_are_total_over_closed_sets() -> None:
    """两张映射表对闭集 **total**（无遗漏 / 无越界）。"""

    assert set(resolver.ESCALATION_TO_GAP_CODE) == set(retriever.ESCALATION_REASONS)
    assert set(resolver.NOT_FOUND_TO_GAP_CODE) >= {
        "no_proof",
        "query_source_not_llm",
        "searched_nothing",
        "exhausted",
        "dry_run",
        "client_unavailable",
        "no_declared_scope",
        "legacy_projection_only",
        "not_exhaustive",
    } | set(retriever.EXHAUSTIVE_KEYS) | set(retriever.ESCALATION_REASONS)
    for code in (
        list(resolver.ESCALATION_TO_GAP_CODE.values())
        + list(resolver.NOT_FOUND_TO_GAP_CODE.values())
    ):
        assert code in resolver.GAP_REASON_CODES, code
    assert len(set(resolver.GAP_REASON_CODES)) == len(resolver.GAP_REASON_CODES) == 7
    assert set(resolver.READY_REASON_CODES).isdisjoint(resolver.GAP_REASON_CODES)
    assert len(set(resolver.RESOLUTION_REASON_CODES)) == len(resolver.RESOLUTION_REASON_CODES)


def test_a4_material_gap_is_data_driven_and_never_guesses() -> None:
    """``material_missing``：``object.literal`` 列表 + ``at_least_n``；容器对象 ⇒ ``None``。"""

    ast_all = {
        "object": {"literal": ["代理协议", "报关单"]},
        "quantifier": "all",
        "at_least_n": None,
    }
    assert resolver.declared_doc_types(ast_all) == (("代理协议", "报关单"), 2)
    known = ["代理协议", "报关单", "委托出口确认单"]
    assert resolver.material_gap(ast_all, ["代理协议"], known_doc_types=known) is True
    assert resolver.material_gap(ast_all, ["代理协议", "报关单"], known_doc_types=known) is False
    at_least = {
        "object": {"literal": ["代理协议", "报关单"]},
        "quantifier": "at_least",
        "at_least_n": 1,
    }
    assert resolver.declared_doc_types(at_least)[1] == 1
    assert resolver.material_gap(at_least, ["报关单"], known_doc_types=known) is False
    assert resolver.material_gap(at_least, [], known_doc_types=known) is True
    # 标量 literal 是语义容器（"相关单证"），不是文档类型清单 ⇒ 判不了
    assert resolver.material_gap({"object": {"literal": "相关单证"}}, []) is None
    assert resolver.material_gap({"object": {"literal": []}}, []) is None
    assert resolver.material_gap(None, ["报关单"]) is None
    # 声明项**全是本体未解析的容器对象** ⇒ 判不了（不得据它报缺材料）
    assert resolver.material_gap(ast_all, ["报关单"], known_doc_types=["委托出口确认单"]) is None
    # 声明里**有一个已解析**（其余是未知容器）⇒ 仍按声明计数（缺一个就报缺材料）
    assert resolver.material_gap(ast_all, ["报关单"], known_doc_types=["报关单"]) is True
    # 多规则：任一报缺 ⇒ True（保守）
    assert (
        resolver.material_gap([{"object": {"literal": ["甲"]}}, ast_all], ["甲"], known_doc_types=known)
        is True
    )


def test_a5_absent_requires_all_nine_conditions_and_degrades_to_not_found() -> None:
    """``absent`` 九条**逐条翻假** ⇒ 全部降级（``canonical_ruling`` 绝不写 ``absent``）。"""

    base = dict(
        status=retriever.STATUS_ABSENT,
        reason="exhausted",
        mode=retriever.MODE_LIVE,
        dry_run=False,
        proof=_proof(),
        accepted=(),
        escalations=(),
        legacy_field_hits=0,
        query_source="llm",
        terms=("remarksamount",),
        gate_ran=True,
        blocking_codes=(),
    )
    assert resolver.absent_blockers(**base) == ()
    assert resolver.absent_writable(**base) is True
    assert len(resolver.ABSENT_CONDITIONS) == 9
    flips = {
        "status_exhausted": {"status": retriever.STATUS_NOT_FOUND},
        "mode_live": {"mode": retriever.MODE_SHADOW},
        "proof_all_true": {"proof": replace(_proof(), no_residual_flags=False)},
        "searched_rows": {"proof": _proof(searched_rows=0)},
        "no_accepted": {"accepted": (object(),)},
        "no_escalations": {"escalations": ("provider_failure",)},
        "no_legacy_hits": {"legacy_field_hits": 1},
        "llm_query": {"query_source": planner.QUERY_SOURCE_RULE_TEXT},
        "gate_clean": {"blocking_codes": ("low_legibility",)},
    }
    assert set(flips) == set(resolver.ABSENT_CONDITIONS)
    for name, override in flips.items():
        kwargs = {**base, **override}
        assert name in resolver.absent_blockers(**kwargs), name
        assert resolver.absent_writable(**kwargs) is False, name
        ruling = resolver.canonical_ruling(
            has_present=False,
            escalations=kwargs["escalations"],
            statuses=[kwargs["status"]],
            absent_ok=False,
        )
        assert ruling != resolver.CANONICAL_ABSENT, name
        assert ruling in (None, resolver.CANONICAL_NOT_FOUND), name
    # 缺一块 proof（None）同样拒
    assert "proof_all_true" in resolver.absent_blockers(**{**base, "proof": None})
    # 升级项（含冲突）⇒ 如实 not_found / conflicting，**绝不 absent**
    assert (
        resolver.canonical_ruling(
            has_present=False, escalations=("provider_failure",), statuses=["escalated"]
        )
        == resolver.CANONICAL_NOT_FOUND
    )
    assert (
        resolver.canonical_ruling(
            has_present=False, escalations=("conflict_unresolved",), statuses=["escalated"]
        )
        == resolver.CANONICAL_CONFLICTING
    )
    # "没查过"（not_found）**不写 canonical**（避免把不知道当结论）
    assert (
        resolver.canonical_ruling(has_present=False, statuses=[retriever.STATUS_NOT_FOUND])
        is None
    )


def test_a6_max_gap_attempts_is_structural_and_mode_is_reused() -> None:
    """``MAX_GAP_ATTEMPTS`` 是**结构常量**（不是 KNOB）；开关复用既有 mode 键。"""

    source = Path(resolver.__file__).read_text(encoding="utf-8")
    assert resolver.MAX_GAP_ATTEMPTS == 1 and isinstance(resolver.MAX_GAP_ATTEMPTS, int)
    assert "settings_service" not in _imported_modules(Path(resolver.__file__))
    tree = ast.parse(source)
    assert not any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in ("get_setting", "_clamp")
        for node in ast.walk(tree)
    )
    assert resolver.MODE_KEY == planner.PLANNER_MODE_KEY
    for mode, expected in (
        ("off", resolver.MODE_OFF),
        ("shadow", resolver.MODE_SHADOW),
        ("on", resolver.MODE_LIVE),
        ("canary", resolver.MODE_LIVE),
        ("", resolver.MODE_OFF),
        (None, resolver.MODE_OFF),
    ):
        snapshot = None if mode is None else _flags(mode=mode)
        assert resolver.resolve_mode(snapshot) == expected, mode
    assert resolver.resolve_mode(_flags(mode="on", kill_switch=True)) == resolver.MODE_OFF


def test_a7_zero_business_vocabulary_and_zero_new_alias_tables() -> None:
    """⑦ 零业务词表 + 零新别名表 + 零 ``CanonicalFact`` 构造（**植入探针反证**）。"""

    path = Path(resolver.__file__)
    assert _cjk_literals(path) == []
    assert "CanonicalFact" not in _names_used(path)
    assert "upsert_canonical_fact" in _names_used(path)
    assert any("doc_normalizer" in name for name in _imported_modules(path))
    # 零手写别名表：模块级字符串映射表的键必须全在闭集/结构常量里
    assert set(resolver.ESCALATION_TO_GAP_CODE) == set(retriever.ESCALATION_REASONS)
    probe = _TEST_DIR / "_e54_guard_probe.py"
    probe.write_text(
        "# -*- coding: utf-8 -*-\n"
        "import logging\n"
        "from ..models.evidence import CanonicalFact\n"
        "logger = logging.getLogger(__name__)\n"
        "DOC_ALIASES = {'代理协议': 'agency_agreement'}\n"
        "def resolve(state):\n"
        "    if state == '缺材料':\n"
        "        logger.warning('缺口判定失败')\n"
        "        raise ValueError('非法状态：缺材料')\n"
        "    row = CanonicalFact(field_key='x')\n"
        "    return row\n",
        encoding="utf-8",
    )
    try:
        flagged = _cjk_literals(probe)
        assert "代理协议" in flagged and "缺材料" in flagged, flagged
        assert "缺口判定失败" not in flagged and "非法状态：缺材料" not in flagged
        assert "CanonicalFact" in _names_used(probe)
        assert _cjk_literals(path) == []
    finally:
        probe.unlink(missing_ok=True)


def test_a8_six_frozen_assertions_unchanged() -> None:
    """六个冻结断言**全部不得改**；citation 契约仍是 V1。"""

    from app.migrations import evidence_v2 as mig

    assert len(MODE_KEYS) == 10
    assert resolver.MODE_KEY in MODE_KEYS
    assert len(ev.EVIDENCE_TABLES) == 10
    assert len(mig.TRIGGER_SPECS) == 5
    assert len(mig.ALL_TRIGGER_SPECS) == 6
    assert len(COMPILER_PROMPT_KEYS) == 12
    assert judge.JudgeReport().citation_contract_version == 1
    assert len(review_evidence.CITATION_REQUIRED_KEYS) == 7


def test_a9_intent_carries_need_keys_and_payload_keys_are_unchanged() -> None:
    """intent 带 ``need_keys``；``intent_payload`` 的键集**逐字节不变**。"""

    from app.services.review_intent import compile_intents, intent_payload

    rule = Rule(
        rule_set_id=None,
        rule_no=16,
        rule_text="报销金额应经部门负责人签字审批。",
        doc_type="报销单",
        check_category="信息准确性",
        enabled=True,
        priority=30,
        status="confirmed",
        structure=None,
        scope={"doc_types": ["报销单"]},
        intents=["信息准确性"],
    )
    graph = {
        "nodes": [
            {"name": "报销单.报销金额", "type": "Field", "properties": {}},
            {"name": "报销单.部门负责人签字", "type": "Field", "properties": {}},
        ],
        "edges": [
            {
                "source": "报销单.报销金额",
                "target": "报销单.部门负责人签字",
                "type": "COMPARE_TO",
                "properties": {"rule_id": "R0016", "operator": "不小于"},
            }
        ],
    }
    plain = compile_intents([rule], graph, [])
    assert "need_keys" not in plain[0]
    keys_before = set(intent_payload(plain[0]))
    keyed = compile_intents([rule], graph, [], need_keys_by_rule={"R0016": ("need.a", "need.b")})
    assert keyed[0]["need_keys"] == ["need.a", "need.b"]
    assert set(intent_payload(keyed[0])) == keys_before
    assert "need_keys" not in intent_payload(keyed[0])


def test_a10_gap_report_lookup_and_stats_shape() -> None:
    """``GapReport`` 的查表（无 need ⇒ ready）与记账形状；shadow 标记只进 stats。"""

    resolution = resolver.NeedResolution(
        need_key="need.a",
        state=resolver.GAP_AWAITING,
        reason_code=resolver.REASON_MATERIAL_MISSING,
        need_status=resolver.NEED_UNSATISFIED,
        attempts=1,
        field_key="remarks_amount",
        statuses=("not_found",),
    )
    report = resolver.GapReport(
        mode=resolver.MODE_LIVE,
        resolutions=(resolution,),
        need_keys_by_rule={"R0016": ("need.a",)},
    )
    assert report.resolution_for("need.a") is resolution
    assert report.state_for_intent({"need_keys": ["need.a"]}) == resolver.GAP_AWAITING
    assert report.state_for_intent({"need_keys": ["need.unknown"]}) == resolver.GAP_READY
    assert report.state_for_intent({}) == resolver.GAP_READY
    assert report.reason_for_intent({"need_keys": ["need.a"]}) == "material_missing"
    rulings = report.rulings_for_intent({"need_keys": ["need.a"]})
    assert rulings and set(rulings[0]) == {
        "need_key",
        "state",
        "reason_code",
        "field_key",
        "statuses",
        "escalations",
        "canonical_statuses",
        "attempts",
    }
    stats = report.as_stats()
    assert stats["states"] == {"ready": 0, "awaiting_evidence": 1, "escalated": 0}
    assert stats["max_gap_attempts"] == 1
    assert stats["needs"][0]["reason_code"] == "material_missing"


# ============================================================================
# B 落库：present / absent / conflict / 幂等 / 双回滚 / shadow / off
# ============================================================================


def test_b1_present_writes_satisfied_and_canonical_present(world: World) -> None:
    """``present`` ⇒ need ``satisfied`` + canonical ``present``（指向候选 / active 1 行）。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="b1", lines={1: ["无关文本"]})
        candidate = make_candidate(
            db,
            case.document,
            case.revision,
            case.run,
            field_key="remarks_amount",
            body="USD 1.00",
            normalized_value={"amount": 1.0, "currency": "USD"},
            page_no=1,
        )
        need = _need_for(
            db, case, scope=_scope(fields=["remarks_amount"], value_type="money"),
            ref_rule_ids=["rule.b1.1"],
        )
        db.flush()
        outcome = _run_need(db, document=case.document, revision=case.revision, need=need)
        db.flush()
        assert outcome.status == retriever.STATUS_PRESENT
        report = _resolve(db, case, outcomes=[outcome])
        assert report is not None
        resolution = report.resolution_for(need.need_key)
        assert resolution.state == resolver.GAP_READY
        assert resolution.reason_code == "evidence_present"
        assert resolution.need_status == "satisfied"
        assert resolution.attempts == 1
        assert resolution.canonical_statuses == ("present",)
        assert need.status == "satisfied" and need.attempt_count == 1
        rows = list(
            db.execute(
                select(CanonicalFact).where(CanonicalFact.document_id == case.document.id)
            ).scalars()
        )
        assert len(rows) == 1
        fact = rows[0]
        assert fact.status == "present"
        assert fact.slot_key == "remarks_amount@document"
        assert fact.selected_candidate_id == candidate.id
        assert fact.normalized_value == {"amount": 1.0, "currency": "USD"}
        assert fact.need_id == need.id and fact.plan_id == case.plan.id
        assert fact.decided_by == "system"
        assert report.need_keys_by_rule == {"rule.b1.1": (need.need_key,)}
        assert case.plan.stats["gap"]["states"]["ready"] == 1
        # 接线顺序的机械证明：判定侧 load_case_evidence **能**看到本轮写入的 canonical
        evidence = review_evidence.load_case_evidence(
            db, tenant_id=world.tenant_a, contract_id=world.contract_a, documents=[case.document]
        )
        assert f"{case.document.id}@remarks_amount@document" in evidence.canonicals
    finally:
        db.close()


def test_b2_absent_requires_all_nine_and_degrades_to_not_found(world: World) -> None:
    """``absent`` 只在九条全真时写入；翻假（legacy 命中 / 升级）⇒ 降级 ``not_found``。"""

    db = session_for(world.tenant_a)
    try:
        # ① 全真：真检索的穷尽态 ⇒ 写 absent（need 终态 unsatisfied，state ready）
        case = _case(db, world.tenant_a, world.contract_a, tag="b2", lines={1: ["无关文本"]})
        need = _need_for(db, case, scope=_scope(fields=["remarks_amount"], value_type="money"))
        db.flush()
        outcome = _run_need(
            db, document=case.document, revision=case.revision, need=need, llm=StubLLM()
        )
        db.flush()
        assert outcome.status == retriever.STATUS_ABSENT and outcome.reason == "exhausted"
        report = _resolve(db, case, outcomes=[outcome])
        resolution = report.resolution_for(need.need_key)
        assert resolution.state == resolver.GAP_READY
        assert resolution.reason_code == "exhaustive_absence"
        assert resolution.need_status == "unsatisfied"
        assert resolution.canonical_statuses == ("absent",)
        fact = db.execute(
            select(CanonicalFact).where(CanonicalFact.document_id == case.document.id)
        ).scalars().one()
        assert fact.status == "absent"
        assert fact.normalized_value is None and fact.selected_candidate_id is None
        # E5.5 接口：``absent`` 以**裁决**呈现，``docs[].facts`` 里不出现伪造行
        evidence = review_evidence.load_case_evidence(
            db, tenant_id=world.tenant_a, contract_id=world.contract_a, documents=[case.document]
        )
        assert f"{case.document.id}@remarks_amount@document" in evidence.canonicals
        assert evidence.canonicals[f"{case.document.id}@remarks_amount@document"].status == "absent"
        bundle_facts = [
            item for doc in evidence.bundle["docs"] for item in (doc.get("facts") or [])
        ]
        assert [item for item in bundle_facts if item.get("field_key") == "remarks_amount"] == []

        # ② legacy 投影（字段级命中）⇒ E5.2 给 not_found ⇒ **绝不 absent**、也不写 canonical
        legacy = _case(db, world.tenant_a, world.contract_a, tag="b2-legacy", lines={1: ["无关文本"]})
        make_candidate(
            db,
            legacy.document,
            legacy.revision,
            legacy.run,
            field_key="remarks_amount",
            body="legacy 本字段",
            normalized_value={"amount": 1.0},
            page_no=1,
            origin="legacy_projection",
        )
        need2 = _need_for(
            db, legacy, need_key="need.legacy", scope=_scope(fields=["remarks_amount"], value_type="money")
        )
        db.flush()
        outcome2 = _run_need(
            db,
            document=legacy.document,
            revision=legacy.revision,
            need=need2,
            llm=StubLLM(replies=[{"hits": []}, {"hits": []}]),
        )
        db.flush()
        assert outcome2.status == retriever.STATUS_NOT_FOUND
        assert outcome2.reason == "legacy_projection_only"
        before = _count(db, CanonicalFact)
        report2 = _resolve(db, legacy, outcomes=[outcome2])
        resolution2 = report2.resolution_for(need2.need_key)
        assert resolution2.state == resolver.GAP_AWAITING
        assert resolution2.reason_code == "evidence_not_searched"
        assert resolution2.canonical_statuses == ()
        assert _count(db, CanonicalFact) == before

        # ③ 升级（provider_failure）⇒ canonical not_found（**绝不冒充 absent**）
        esc = _case(db, world.tenant_a, world.contract_a, tag="b2-esc", lines={1: ["无关文本"]})
        need3 = _need_for(
            db, esc, need_key="need.esc", scope=_scope(fields=["remarks_amount"], value_type="money")
        )
        db.flush()
        outcome3 = _outcome(
            need=need3,
            document=esc.document,
            revision=esc.revision,
            status=retriever.STATUS_ESCALATED,
            reason="provider_failure",
            escalations=("provider_failure",),
            cost_escalations=("provider_failure",),
        )
        report3 = _resolve(db, esc, outcomes=[outcome3])
        resolution3 = report3.resolution_for(need3.need_key)
        assert resolution3.state == resolver.GAP_ESCALATED
        assert resolution3.reason_code == "provider_failure"
        assert resolution3.need_status == "escalated"
        assert resolution3.canonical_statuses == ("not_found",)
        fact3 = db.execute(
            select(CanonicalFact).where(CanonicalFact.document_id == esc.document.id)
        ).scalars().one()
        assert fact3.status == "not_found"
        assert fact3.status != "absent"
    finally:
        db.close()


def test_b3_conflict_goes_through_existing_entry_and_supersedes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """conflict 走既有入口（patch 计数=1）；两段式取代；``normalized_value`` 如实为 None。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(
            db, world.tenant_a, world.contract_a, tag="b3", page_count=2, lines={1: ["甲"], 2: ["乙"]}
        )
        make_candidate(
            db, case.document, case.revision, case.run,
            field_key="remarks_amount", body="USD 1.00",
            normalized_value={"amount": 1.0, "currency": "USD"}, page_no=1,
        )
        make_candidate(
            db, case.document, case.revision, case.run,
            field_key="remarks_amount", body="USD 2.00",
            normalized_value={"amount": 2.0, "currency": "USD"}, page_no=2,
        )
        db.flush()
        result = gate.evaluate_document(
            revision=case.revision, run=case.run, pages=case.pages, spans=case.spans,
            candidates=list(
                db.execute(select(FactCandidate).where(FactCandidate.ocr_run_id == case.run.id)).scalars()
            ),
            page_texts={1: "甲", 2: "乙"},
        )
        case.run.stats = {gate.QUALITY_STATS_KEY: result.as_stats()}
        db.flush()
        # 先放一条旧的 active 裁决（验两段式取代）
        old = ingest.upsert_canonical_fact(
            db, case.document, field_key="remarks_amount", status="not_found"
        )
        assert old == 0
        previous = db.execute(
            select(CanonicalFact).where(CanonicalFact.document_id == case.document.id)
        ).scalars().one()
        need = _need_for(
            db, case, need_key="need.conflict", scope=_scope(fields=["remarks_amount"], value_type="money")
        )
        db.flush()
        outcome = _run_need(
            db, document=case.document, revision=case.revision, need=need,
            llm=StubLLM(replies=[{"hits": []}, {"hits": []}]),
        )
        db.flush()
        assert outcome.status == retriever.STATUS_ESCALATED
        assert outcome.reason == "conflict_unresolved"
        calls: list[dict] = []
        original = ingest.upsert_conflicting_canonical_fact

        def counting(*args, **kwargs):
            calls.append(kwargs)
            return original(*args, **kwargs)

        monkeypatch.setattr(ingest, "upsert_conflicting_canonical_fact", counting)
        report = _resolve(db, case, outcomes=[outcome])
        assert len(calls) == 1, calls
        assert calls[0]["field_key"] == "remarks_amount"
        resolution = report.resolution_for(need.need_key)
        assert resolution.state == resolver.GAP_ESCALATED
        assert resolution.reason_code == "value_conflict"
        assert resolution.canonical_statuses == ("conflicting",)
        rows = list(
            db.execute(
                select(CanonicalFact)
                .where(CanonicalFact.document_id == case.document.id)
                .order_by(CanonicalFact.created_at.asc())
            ).scalars()
        )
        assert len(rows) == 2  # 历史链留痕
        active = [row for row in rows if row.superseded_by_fact_id is None]
        assert len(active) == 1
        assert active[0].status == "conflicting"
        assert active[0].normalized_value is None
        assert active[0].selected_candidate_id is None
        assert active[0].raw_text == "USD 1.00 / USD 2.00"
        db.refresh(previous)
        assert previous.superseded_by_fact_id == active[0].id
        assert previous.superseded_at is not None
    finally:
        db.close()


def test_b4_replay_is_idempotent_and_terminal_not_reset(world: World) -> None:
    """重放：``attempt_count`` 不叠加、终态不复位、active 恒 1。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="b4", lines={1: ["无关文本"]})
        candidate = make_candidate(
            db, case.document, case.revision, case.run,
            field_key="remarks_amount", body="USD 9.00",
            normalized_value={"amount": 9.0, "currency": "USD"}, page_no=1,
        )
        need = _need_for(db, case, scope=_scope(fields=["remarks_amount"], value_type="money"))
        db.flush()
        outcome = _run_need(db, document=case.document, revision=case.revision, need=need)
        db.flush()
        assert outcome.status == retriever.STATUS_PRESENT
        first = _resolve(db, case, outcomes=[outcome])
        assert need.status == "satisfied" and need.attempt_count == 1
        second = _resolve(db, case, outcomes=[outcome, outcome])
        # 终态不复位：第二次不再写（attempt_count 保持 1，状态不回到 open）
        assert need.status == "satisfied" and need.attempt_count == 1
        assert second.resolution_for(need.need_key).terminal is True
        rows = list(
            db.execute(
                select(CanonicalFact).where(CanonicalFact.document_id == case.document.id)
            ).scalars()
        )
        assert len(rows) == 1 and rows[0].selected_candidate_id == candidate.id
        assert first.writes["needs"] == 1 and second.writes["needs"] == 0
        assert second.writes["canonical"] == 0 and second.writes["skipped"] >= 1
    finally:
        db.close()


def test_b5_same_savepoint_rolls_back_canonical_and_need_together(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一保存点：canonical 取代与 need 终态**双回滚**；报告照常返回（只降级）。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="b5", lines={1: ["无关文本"]})
        make_candidate(
            db, case.document, case.revision, case.run,
            field_key="remarks_amount", body="USD 5.00",
            normalized_value={"amount": 5.0, "currency": "USD"}, page_no=1,
        )
        need = _need_for(db, case, scope=_scope(fields=["remarks_amount"], value_type="money"))
        db.flush()
        outcome = _run_need(db, document=case.document, revision=case.revision, need=need)
        db.flush()
        assert outcome.status == retriever.STATUS_PRESENT
        db.commit()
        before_canonical = _count(db, CanonicalFact)

        def boom(*args, **kwargs):
            raise RuntimeError("need write exploded")

        monkeypatch.setattr(resolver, "_write_canonical", boom)
        report = _resolve(db, case, outcomes=[outcome])
        assert report is not None
        assert report.writes.get("failed") == 1
        assert _count(db, CanonicalFact) == before_canonical
        db.refresh(need)
        assert need.status == "open" and need.attempt_count == 0
        # 判定面照常拿到三态（gate 不因落库失败而失效）
        assert report.resolution_for(need.need_key).state == resolver.GAP_READY
    finally:
        db.close()


def test_b6_shadow_computes_but_writes_nothing(world: World) -> None:
    """``shadow``：只算三态写 ``plan.stats``，**零 canonical / 零 need 写**。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="b6", lines={1: ["无关文本"]})
        need = _need_for(db, case, scope=_scope(fields=["remarks_amount"], value_type="money"))
        db.flush()
        outcome = _run_need(
            db, document=case.document, revision=case.revision, need=need, llm=StubLLM()
        )
        db.flush()
        before = _count(db, CanonicalFact)
        report = _resolve(db, case, outcomes=[outcome], mode="shadow")
        assert report is not None and report.shadow is True
        assert _count(db, CanonicalFact) == before
        db.refresh(need)
        assert need.status == "open" and need.attempt_count == 0
        assert case.plan.stats["gap"]["shadow"] is True
        assert case.plan.stats["gap"]["writes"] == {}
    finally:
        db.close()


def test_b7_off_touches_nothing_world(world: World) -> None:
    """``off``：``resolve_gaps`` 返回 ``None``，**一次证据表都不碰**（SQL 监听）。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="b7", lines={1: ["无关文本"]})
        need = _need_for(db, case, scope=_scope(fields=["remarks_amount"], value_type="money"))
        db.flush()
        db.commit()
        statements: list[str] = []

        def _capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(str(statement))

        event.listen(db.bind, "before_cursor_execute", _capture)
        try:
            report = _resolve(db, case, outcomes=[], mode="off")
        finally:
            event.remove(db.bind, "before_cursor_execute", _capture)
        assert report is None
        pattern = re.compile(r"\b(" + "|".join(ev.EVIDENCE_TABLES) + r")\b")
        offenders = sorted(
            {match.group(1) for statement in statements for match in pattern.finditer(statement)}
        )
        assert offenders == [], offenders
        # 反向自查：同样调用在 live 档**必须**出现证据表（监听器有牙）
        case2 = _case(db, world.tenant_a, world.contract_a, tag="b7b", lines={1: ["无关文本"]})
        need2 = _need_for(db, case2, scope=_scope(fields=["remarks_amount"], value_type="money"))
        db.flush()
        outcome = _run_need(
            db, document=case2.document, revision=case2.revision, need=need2, llm=StubLLM()
        )
        db.flush()
        live_statements: list[str] = []

        def _capture_live(conn, cursor, statement, parameters, context, executemany):
            live_statements.append(str(statement))

        event.listen(db.bind, "before_cursor_execute", _capture_live)
        try:
            assert _resolve(db, case2, outcomes=[outcome]) is not None
        finally:
            event.remove(db.bind, "before_cursor_execute", _capture_live)
        assert any(
            pattern.search(statement) for statement in live_statements
        ), "live 档必须碰证据表（否则监听器没牙）"
    finally:
        db.close()


def _constructs(path: Path, name: str) -> int:
    """AST：真正**调用** ``name(...)`` 的次数（docstring 里的提法不算）。"""

    tree = ast.parse(path.read_text(encoding="utf-8"))
    return sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == name
    )


def test_b8_canonical_construction_only_in_ingest_service() -> None:
    """``CanonicalFact(`` 构造**只许在 ingest service**（AST）；resolver 零构造。"""

    paths = {
        "resolver": Path(resolver.__file__),
        "planner": Path(planner.__file__),
        "retriever": Path(retriever.__file__),
        "judge": Path(judge.__file__),
        "review_service": Path(review_service.__file__),
    }
    for name, path in paths.items():
        assert _constructs(path, "CanonicalFact") == 0, name
    assert _constructs(Path(ingest.__file__), "CanonicalFact") >= 1


def test_b10_present_without_candidate_writes_no_canonical(world: World) -> None:
    """``present`` 解不出候选行 ⇒ **不写该 canonical**（不留"说 present 却不可引用"的裁决）。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="b10", lines={1: ["无关文本"]})
        need = _need_for(db, case, scope=_scope(fields=["remarks_amount"], value_type="money"))
        db.flush()
        before = _count(db, CanonicalFact)
        # 证据项**没有对应候选行**（真实检索不会这样；这里直接构造该形态）
        item = retriever.EvidenceItem(
            field_key="remarks_amount",
            raw_text="USD 7.00",
            normalized_value={"amount": 7.0, "currency": "USD"},
            page_no=1,
            layer=retriever.LAYER_KEYWORD,
        )
        outcome = _outcome(
            need=need,
            document=case.document,
            revision=case.revision,
            status=retriever.STATUS_PRESENT,
            reason="accepted",
            accepted=(item,),
            searched_rows=1,
        )
        report = _resolve(db, case, outcomes=[outcome])
        resolution = report.resolution_for(need.need_key)
        assert resolution.state == resolver.GAP_READY
        assert resolution.canonical_statuses == ("present",)  # 计划里是 present
        assert report.writes["canonical"] == 0
        assert report.writes["no_candidate"] == [need.need_key]
        assert _count(db, CanonicalFact) == before, "解不出候选 ⇒ 一行都不许写"
        assert [
            row
            for row in db.execute(
                select(CanonicalFact).where(CanonicalFact.document_id == case.document.id)
            ).scalars()
            if row.status == "present" and row.selected_candidate_id is None
        ] == []
        # 证据面已满足 ⇒ need 仍是 satisfied（只是裁决登记不了）
        assert need.status == "satisfied"
    finally:
        db.close()


def test_b11_candidate_resolvable_is_written_and_citable(world: World) -> None:
    """有候选行时 present 正常写入且 ``selected_candidate_id`` **非空**（反向自查）。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="b11", lines={1: ["无关文本"]})
        candidate = make_candidate(
            db, case.document, case.revision, case.run,
            field_key="remarks_amount", body="USD 7.00",
            normalized_value={"amount": 7.0, "currency": "USD"}, page_no=1,
        )
        need = _need_for(db, case, scope=_scope(fields=["remarks_amount"], value_type="money"))
        db.flush()
        outcome = _run_need(db, document=case.document, revision=case.revision, need=need)
        db.flush()
        report = _resolve(db, case, outcomes=[outcome])
        assert report.writes["canonical"] == 1 and report.writes["no_candidate"] == []
        fact = db.execute(
            select(CanonicalFact).where(CanonicalFact.document_id == case.document.id)
        ).scalars().one()
        assert fact.status == "present" and fact.selected_candidate_id == candidate.id
    finally:
        db.close()


def test_b9_material_missing_needs_no_document_writes_awaiting(world: World) -> None:
    """缺材料（规则声明两个单据、本案只有一个）⇒ ``awaiting_evidence(material_missing)``。"""

    db = session_for(world.tenant_a)
    try:
        ast_all = {
            "schema_version": "2.0",
            "statement": "报关单与代理协议应同时具备。",
            "subject": {"object_type": "委托出口确认单"},
            "object": {"literal": ["委托出口确认单", "代理协议"]},
            "obligation": "require",
            "operator": "exists",
            "condition": [],
            "exceptions": [],
            "quantifier": "all",
            "at_least_n": None,
            "currency": None,
            "unit": None,
            "tolerance": None,
            "evidence_requirements": [
                {"need_id": "need.docs.complete", "object_type": "委托出口确认单", "field": "agent_agreement_no"}
            ],
        }
        case = _case(
            db, world.tenant_a, world.contract_a, tag="b9", lines={1: ["无关文本"]}, asts=[ast_all]
        )
        need = _need_for(
            db,
            case,
            need_key="need.docs.complete",
            scope=_scope(fields=["agent_agreement_no"]),
            ref_rule_ids=["rule.b9.1"],
        )
        db.flush()
        # 版本 AST 代理只读可证（material_gap 的数据来源）
        asts = resolver.version_asts(db, tenant_id=world.tenant_a, version_id=case.version.id)
        assert list(asts) == ["rule.b9.1"]
        outcome = _outcome(
            need=need,
            document=case.document,
            revision=case.revision,
            status=retriever.STATUS_NOT_FOUND,
            reason="no_declared_scope",
            searched_rows=1,
        )
        report = _resolve(db, case, outcomes=[outcome])
        resolution = report.resolution_for(need.need_key)
        assert resolution.material_missing is True
        assert resolution.state == resolver.GAP_AWAITING
        assert resolution.reason_code == "material_missing"
        assert resolution.need_status == "unsatisfied"
        assert resolution.canonical_statuses == ()
        assert need.status == "unsatisfied"
    finally:
        db.close()


# ============================================================================
# C 接线：恰一次 / 位置正确 / 三要求
# ============================================================================


def test_c1_wiring_is_single_hook_between_retrieval_and_judge() -> None:
    """接线**恰一次**且在检索之后、判定之前（AST）；judge 只从报告取三态。"""

    source = Path(review_service.__file__).read_text(encoding="utf-8")
    assert source.count("_retrieve_evidence_for_task(db, tenant_id, task, docs, plan_result)") == 1
    assert source.count("\n    gap_report = _resolve_evidence_gaps_for_task(\n") == 1
    assert source.count("gap_report=gap_report") == 1
    tree = ast.parse(source)
    pipeline = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_run_review_pipeline"
    )
    calls: dict[str, int] = {}
    for node in ast.walk(pipeline):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in (
                "_retrieve_evidence_for_task",
                "_resolve_evidence_gaps_for_task",
                "run_unified_judgement",
            ):
                calls[node.func.id] = node.lineno
    assert set(calls) == {
        "_retrieve_evidence_for_task",
        "_resolve_evidence_gaps_for_task",
        "run_unified_judgement",
    }, calls
    assert (
        calls["_retrieve_evidence_for_task"]
        < calls["_resolve_evidence_gaps_for_task"]
        < calls["run_unified_judgement"]
    ), calls
    # 失败只降级：hook 自己吞异常（审查任务不被打挂）
    hook = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_resolve_evidence_gaps_for_task"
    )
    assert any(isinstance(node, ast.Try) for node in ast.walk(hook))


# ---- judge 侧的内存夹具（与 tests/test_review_judge.py 同源） ----

BAOXIAO_FILE = "BX-2026-0312_费用报销单.docx"
BAOXIAO_TEXT = "\n".join(
    [
        "费用报销单",
        "报销单号：BX-2026-0312",
        "申请人：张伟",
        "报销金额：4,860.00",
        "审批签字：部门负责人 李强",
    ]
)
INTENT_0016 = "R0016#报销单.报销金额->报销单.部门负责人签字"


def _baoxiao_doc() -> Document:
    return Document(
        doc_type="报销单",
        file_name=BAOXIAO_FILE,
        extracted_fields={"报销金额": 4860.0, "审批签字": "部门负责人 李强", "申请人": "张伟"},
        ocr_text=BAOXIAO_TEXT,
        ocr_confidence=0.98,
        has_stamp=False,
    )


def _rule_0016() -> Rule:
    return Rule(
        rule_set_id=None,
        rule_no=16,
        rule_text="报销金额达到5000元及以上的报销单，应同时具备部门负责人与财务负责人签字审批。",
        doc_type="报销单",
        check_category="信息准确性",
        enabled=True,
        priority=30,
        status="confirmed",
        structure=None,
        scope={"intents": ["信息准确性"], "doc_types": ["报销单"]},
        intents=["信息准确性"],
        tolerance={"time_days": 0, "weight_kg": 0, "amount_percent": 0},
    )


GRAPH_0016 = {
    "nodes": [
        {"name": "报销单.报销金额", "type": "Field", "properties": {}},
        {"name": "报销单.部门负责人签字", "type": "Field", "properties": {}},
    ],
    "edges": [
        {
            "source": "报销单.报销金额",
            "target": "报销单.部门负责人签字",
            "type": "COMPARE_TO",
            "properties": {"rule_id": "R0016", "operator": "不小于"},
        }
    ],
}


def _prelim_unverifiable() -> ReviewResult:
    return ReviewResult(
        rule_text="报销金额达到5000元及以上的报销单，应同时具备部门负责人与财务负责人签字审批。",
        check_category="信息准确性",
        doc_type="报销单",
        result="unverifiable",
        status="open",
        status_history=[],
        source="graph",
        graph_source="报销单.报销金额",
        graph_target="报销单.部门负责人签字",
        issue_desc="字段数据缺失",
        detail={"rule_id": "R0016", "reason": "field_data_missing"},
    )


def _verdict_pass() -> dict:
    return {
        "results": [
            {
                "intent_id": INTENT_0016,
                "rule_id": "R0016",
                "verdict": "pass",
                "condition_met": False,
                "reason": "报销金额 4860.0 元 < 5000 元，触发条件不成立，规则不适用。",
                "confidence": 0.95,
                "checks": [{"op": "lt", "left": {"cite": "报销金额"}, "right": 5000, "ok": True}],
                "citations": [{"doc": BAOXIAO_FILE, "key": "报销金额", "value": 4860.0}],
                "bindings": [],
            }
        ]
    }


class _FakeLLM:
    def __init__(self, payloads):
        if isinstance(payloads, (dict, Exception)):
            payloads = [payloads]
        self.payloads = list(payloads)
        self.calls: list[dict] = []

    def chat_json(self, **kwargs):
        self.calls.append(kwargs)
        index = min(len(self.calls) - 1, len(self.payloads) - 1)
        payload = self.payloads[index]
        if isinstance(payload, Exception):
            raise payload
        return payload


def _patch_llm(fake: _FakeLLM):
    original = judge.get_llm_client
    judge.get_llm_client = lambda: fake  # type: ignore[assignment]
    return original


def _gap_report(
    *,
    need_keys=("need.x",),
    rule_key="R0016",
    state=resolver.GAP_AWAITING,
    reason=resolver.REASON_MATERIAL_MISSING,
    need_status=resolver.NEED_UNSATISFIED,
    shadow=False,
) -> resolver.GapReport:
    resolution = resolver.NeedResolution(
        need_key=need_keys[0],
        state=state,
        reason_code=reason,
        need_status=need_status,
        attempts=1,
        field_key="部门负责人签字",
        statuses=("not_found",),
        blocking_codes=("low_legibility",),
        quality_decision="awaiting_evidence",
        gate_ran=True,
    )
    return resolver.GapReport(
        mode=resolver.MODE_LIVE,
        plan_id=uuid.uuid4(),
        resolutions=(resolution,),
        need_keys_by_rule={rule_key: tuple(need_keys)},
        shadow=shadow,
    )


def test_c2_requirement_one_missing_material_awaits_without_llm() -> None:
    """要求①绿：缺材料 ⇒ awaiting_evidence + 假 LLM **零调用** + unverifiable + 需人工。"""

    fake = _FakeLLM(_verdict_pass())
    original = _patch_llm(fake)
    try:
        results: list[ReviewResult] = []
        report = judge.run_unified_judgement(
            None,
            None,
            [_baoxiao_doc()],
            [_rule_0016()],
            results,
            graph_data=GRAPH_0016,
            gap_report=_gap_report(),
        )
    finally:
        judge.get_llm_client = original  # type: ignore[assignment]
    assert fake.calls == [], "awaiting_evidence 的意图**不得**送审"
    assert report.items_sent == 0 and report.items_skipped == 1
    assert report.gap["skipped_awaiting"] == 1 and report.gap["sent"] == 0
    assert len(results) == 1
    result = results[0]
    assert result.result == "unverifiable"
    assert (result.detail or {}).get("manual_review_required") is True
    assert (result.detail or {}).get("judge") is None
    gap = (result.detail or {}).get("evidence_gap") or {}
    assert gap["state"] == "awaiting_evidence"
    assert gap["reason_code"] == "material_missing"
    assert gap["need_keys"] == ["need.x"]
    assert gap["challenged"] is False
    assert "不要求人工替模型" in (result.detail or {}).get("manual_review_reason", "")
    assert report.created == 1

    # 同一路径 + **legacy 确定性 fail**：等证据把 fail 降级成 unverifiable ⇒ overrides 不得少报
    prelim_legacy = _prelim_unverifiable()
    prelim_legacy.result = "fail"
    prelim_legacy.source = "legacy"
    fake2 = _FakeLLM(_verdict_pass())
    original2 = _patch_llm(fake2)
    try:
        report2 = judge.run_unified_judgement(
            None,
            None,
            [_baoxiao_doc()],
            [_rule_0016()],
            [prelim_legacy],
            graph_data=GRAPH_0016,
            gap_report=_gap_report(),
        )
    finally:
        judge.get_llm_client = original2  # type: ignore[assignment]
    assert fake2.calls == [] and prelim_legacy.result == "unverifiable"
    assert report2.overrides == 1 and report2.created == 0, report2.as_dict()

    # graph 的确定性 fail 走白名单（要求③）⇒ 结论保留、**不计** overrides
    prelim_graph = _prelim_unverifiable()
    prelim_graph.result = "fail"
    prelim_graph.source = "graph"
    fake3 = _FakeLLM(_verdict_pass())
    original3 = _patch_llm(fake3)
    try:
        report3 = judge.run_unified_judgement(
            None,
            None,
            [_baoxiao_doc()],
            [_rule_0016()],
            [prelim_graph],
            graph_data=GRAPH_0016,
            gap_report=_gap_report(),
        )
    finally:
        judge.get_llm_client = original3  # type: ignore[assignment]
    assert fake3.calls == [] and prelim_graph.result == "fail"
    assert report3.overrides == 0, report3.as_dict()
    assert (prelim_graph.detail or {}).get("judge_challenged") is None


def test_c3_requirement_two_counterexample_guard() -> None:
    """要求② + **反例守卫**：同一桩在无缺口报告时返回 pass，有缺口报告时必须 unverifiable。"""

    # (a) 反例：没有缺口报告 ⇒ 模型的 pass 直接落库（证明"桩真的能返回 pass"）
    fake_a = _FakeLLM(_verdict_pass())
    original = _patch_llm(fake_a)
    try:
        results_a = [_prelim_unverifiable()]
        report_a = judge.run_unified_judgement(
            None, None, [_baoxiao_doc()], [_rule_0016()], results_a, graph_data=GRAPH_0016
        )
    finally:
        judge.get_llm_client = original  # type: ignore[assignment]
    assert len(fake_a.calls) == 1
    assert results_a[0].result == "pass", results_a[0].result
    assert report_a.overrides == 1
    assert (results_a[0].detail or {}).get("evidence_gap") is None

    # (b) 同一桩 + awaiting_evidence ⇒ 不送审（零调用）且结果 unverifiable
    fake_b = _FakeLLM(_verdict_pass())
    original = _patch_llm(fake_b)
    try:
        results_b = [_prelim_unverifiable()]
        judge.run_unified_judgement(
            None,
            None,
            [_baoxiao_doc()],
            [_rule_0016()],
            results_b,
            graph_data=GRAPH_0016,
            gap_report=_gap_report(),
        )
    finally:
        judge.get_llm_client = original  # type: ignore[assignment]
    assert fake_b.calls == []
    assert results_b[0].result == "unverifiable"

    # (c) 同一桩 + escalated ⇒ **仍送审**，但 pass 被拒 ⇒ unverifiable（反例守卫的牙齿）
    fake_c = _FakeLLM(_verdict_pass())
    original = _patch_llm(fake_c)
    try:
        results_c = [_prelim_unverifiable()]
        report_c = judge.run_unified_judgement(
            None,
            None,
            [_baoxiao_doc()],
            [_rule_0016()],
            results_c,
            graph_data=GRAPH_0016,
            gap_report=_gap_report(
                state=resolver.GAP_ESCALATED,
                reason="provider_failure",
                need_status=resolver.NEED_ESCALATED,
            ),
        )
    finally:
        judge.get_llm_client = original  # type: ignore[assignment]
    assert len(fake_c.calls) == 1, "escalated 项仍送审（红线 4）"
    result_c = results_c[0]
    assert result_c.result == "unverifiable", result_c.result
    rejected = (result_c.detail or {}).get("judge_rejected") or {}
    assert rejected.get("verdict") == "pass"
    assert rejected.get("citations"), "escalated 项必须带 citation（不是裸判）"
    assert (result_c.detail or {}).get("manual_review_required") is True
    gap_c = (result_c.detail or {}).get("evidence_gap") or {}
    assert gap_c["state"] == "escalated"
    assert gap_c["challenged"] is True
    assert report_c.gap["challenged"] == 1 and report_c.gap["skipped_escalated"] == 1
    assert report_c.overrides == 0
    # escalated 项确实带上了证据裁决（E5.5 接口）
    prompt = fake_c.calls[0]["messages"][1]["content"]
    assert "evidence_rulings" in prompt


def test_c4_requirement_three_keeps_graph_conclusion_and_marks_review() -> None:
    """要求③绿：graph 的确定性 ``fail`` 在模型判定被拒时**保留**并标复核。"""

    doc_a = Document(
        doc_type="委托出口确认单",
        file_name="委托单.docx",
        extracted_fields={"委托方": "上海远航物流有限公司"},
        ocr_text="委托方：上海远航物流有限公司",
        ocr_confidence=0.95,
    )
    doc_b = Document(
        doc_type="运单",
        file_name="运单.docx",
        extracted_fields={"发货方": "上海远航物流"},
        ocr_text="发货方：上海远航物流",
        ocr_confidence=0.95,
    )
    rule = Rule(
        rule_set_id=None,
        rule_no=3,
        rule_text="委托出口确认单的委托方应与运单的发货方一致。",
        doc_type="委托出口确认单",
        check_category="信息准确性",
        enabled=True,
        priority=20,
        status="confirmed",
        structure=None,
        scope={"doc_types": ["委托出口确认单", "运单"]},
        intents=["信息准确性"],
    )
    graph = {
        "nodes": [
            {"name": "委托出口确认单.委托方", "type": "Field", "properties": {}},
            {"name": "运单.发货方", "type": "Field", "properties": {}},
        ],
        "edges": [
            {
                "source": "委托出口确认单.委托方",
                "target": "运单.发货方",
                "type": "COMPARE_TO",
                "properties": {"rule_id": "R0003", "operator": "等于"},
            }
        ],
    }
    prelim = ReviewResult(
        rule_text=rule.rule_text,
        check_category="信息准确性",
        doc_type="委托出口确认单",
        result="fail",
        status="open",
        status_history=[],
        source="graph",
        graph_source="委托出口确认单.委托方",
        graph_target="运单.发货方",
        issue_desc="字符串不一致",
        detail={"rule_id": "R0003", "operator": "等于"},
    )
    verdict = {
        "results": [
            {
                "intent_id": "R0003#委托出口确认单.委托方->运单.发货方",
                "rule_id": "R0003",
                "verdict": "pass",
                "condition_met": None,
                "reason": "同一主体的详略写法，按语义等价处理。",
                "confidence": 0.9,
                "citations": [
                    {"doc": "委托单.docx", "key": "委托方", "value": "上海远航物流有限公司"},
                    {"doc": "运单.docx", "key": "发货方", "value": "上海远航物流"},
                ],
                "checks": [],
            }
        ]
    }
    fake = _FakeLLM(verdict)
    original = _patch_llm(fake)
    try:
        result = prelim
        report = judge.run_unified_judgement(
            None,
            None,
            [doc_a, doc_b],
            [rule],
            [result],
            graph_data=graph,
            gap_report=_gap_report(
                need_keys=("need.amount",),
                rule_key="R0003",
                state=resolver.GAP_ESCALATED,
                reason="value_conflict",
                need_status=resolver.NEED_ESCALATED,
            ),
        )
    finally:
        judge.get_llm_client = original  # type: ignore[assignment]
    assert len(fake.calls) == 1, "escalated 项仍送审"
    assert result.result == "fail", "graph 的确定性结论必须保留"
    assert result.source == "graph"
    detail = result.detail or {}
    assert detail.get("judge_challenged") is True
    assert detail.get("manual_review_required") is True
    assert (detail.get("evidence_gap") or {}).get("challenged") is True
    assert (detail.get("judge_rejected") or {}).get("verdict") == "pass"
    assert report.overrides == 0 and report.verified == 0 and report.escalated == 1
    # 报告侧不变量：sent = 1（送审）、challenged = 1（未采信）
    assert report.gap["sent"] == 1 and report.gap["challenged"] == 1


def test_c5_shadow_report_does_not_change_judgement() -> None:
    """``shadow`` 的缺口报告只进 summary（**不 gate**，判定与无报告时逐字节相同）。"""

    fake = _FakeLLM(_verdict_pass())
    original = _patch_llm(fake)
    try:
        results = [_prelim_unverifiable()]
        report = judge.run_unified_judgement(
            None,
            None,
            [_baoxiao_doc()],
            [_rule_0016()],
            results,
            graph_data=GRAPH_0016,
            gap_report=_gap_report(shadow=True),
        )
    finally:
        judge.get_llm_client = original  # type: ignore[assignment]
    assert len(fake.calls) == 1
    assert results[0].result == "pass" and report.overrides == 1
    assert report.gap["shadow"] is True and report.gap["gated"] is False
    assert report.gap["skipped_awaiting"] == 0 and report.gap["sent"] == 1
    assert (results[0].detail or {}).get("evidence_gap") is None


def test_c6_off_report_has_no_gap_keys_and_summary_absent() -> None:
    """``off``（无缺口报告）⇒ ``report.gap == {}``；结果 ``detail`` 无新键。"""

    fake = _FakeLLM(_verdict_pass())
    original = _patch_llm(fake)
    try:
        results = [_prelim_unverifiable()]
        report = judge.run_unified_judgement(
            None, None, [_baoxiao_doc()], [_rule_0016()], results, graph_data=GRAPH_0016
        )
    finally:
        judge.get_llm_client = original  # type: ignore[assignment]
    assert report.gap == {}
    assert "gap" not in report.as_dict(), "空值不入 dict ⇒ off 档与引入前逐键相同"
    # 与 E5.3 的冻结 off 参考对齐：参考里零个 "gap"，此处也不许多出来
    reference = json.loads(
        (_TEST_DIR / "fixtures" / "evidence_bundle_v2_off_reference.json").read_text(
            encoding="utf-8"
        )
    )
    assert "gap" not in reference["summary"]
    assert set(reference["summary"]) <= set(report.as_dict())
    assert set(results[0].detail or {}) == {
        "rule_id",
        "reason",
        "judge",
        "adjudicated_from",
        "original_issue",
        "judge_decision",
    }


def _verdict_fail_low_confidence() -> dict:
    """验证门必败的判定（fail + 置信度 0.5）⇒ 三次尝试后走 ``_materialize_and_escalate``。"""

    return {
        "results": [
            {
                "intent_id": INTENT_0016,
                "rule_id": "R0016",
                "verdict": "fail",
                "condition_met": True,
                "reason": "低置信不通过",
                "confidence": 0.5,
                "citations": [{"doc": BAOXIAO_FILE, "key": "报销金额", "value": 4860.0}],
            }
        ]
    }


def test_c8_shadow_never_touches_result_detail_same_path_as_off() -> None:
    """阻塞项回归：**同一条验证失败路径**上 ``shadow`` 与 ``off`` 的 ``detail`` 逐键相同。"""

    def run_once(gap_report):
        fake = _FakeLLM(_verdict_fail_low_confidence())
        original = _patch_llm(fake)
        try:
            result = _prelim_unverifiable()
            report = judge.run_unified_judgement(
                None,
                None,
                [_baoxiao_doc()],
                [_rule_0016()],
                [result],
                graph_data=GRAPH_0016,
                gap_report=gap_report,
            )
        finally:
            judge.get_llm_client = original  # type: ignore[assignment]
        return result, report, len(fake.calls)

    result_off, report_off, calls_off = run_once(None)
    result_shadow, report_shadow, calls_shadow = run_once(_gap_report(shadow=True))
    detail_off = dict(result_off.detail or {})
    detail_shadow = dict(result_shadow.detail or {})
    # 键集与取值都相同（影子档多一个 detail 键就是回归）
    assert set(detail_off) == set(detail_shadow), (sorted(detail_off), sorted(detail_shadow))
    assert detail_off == detail_shadow, (detail_off, detail_shadow)
    assert "evidence_gap" not in detail_shadow
    assert set(detail_shadow) == {
        "rule_id",
        "reason",
        "judge",
        "judge_errors",
        "judge_rejected",
        "manual_review_required",
        "manual_review_reason",
    }
    assert result_shadow.result == result_off.result == "unverifiable"
    assert calls_off == calls_shadow == judge.JUDGE_MAX_RETRIES + 1
    # 影子档仍然**只**在 summary 留痕（有账，但结果行一个字段都没动）
    assert report_shadow.gap["shadow"] is True and report_shadow.gap["gated"] is False
    assert report_off.gap == {} and "gap" not in report_off.as_dict()


def test_c9_gap_downgrade_of_legacy_result_counts_as_override() -> None:
    """一并修①：``source="legacy"`` + escalated 时降级为 unverifiable ⇒ ``overrides`` **不得少报**。"""

    prelim = _prelim_unverifiable()
    prelim.result = "fail"
    prelim.source = "legacy"
    prelim.issue_desc = "字符串不一致"
    fake = _FakeLLM(_verdict_pass())
    original = _patch_llm(fake)
    try:
        report = judge.run_unified_judgement(
            None,
            None,
            [_baoxiao_doc()],
            [_rule_0016()],
            [prelim],
            graph_data=GRAPH_0016,
            gap_report=_gap_report(
                state=resolver.GAP_ESCALATED,
                reason="provider_failure",
                need_status=resolver.NEED_ESCALATED,
            ),
        )
    finally:
        judge.get_llm_client = original  # type: ignore[assignment]
    assert prelim.result == "unverifiable", prelim.result  # 要求③白名单**不覆盖 legacy**
    assert report.overrides == 1, report.as_dict()
    assert report.escalated == 1 and report.verified == 0
    detail = prelim.detail or {}
    # 护栏只覆盖 ``source == "graph"``（不擅自扩面）⇒ legacy 这里**不写** judge_challenged
    assert "judge_challenged" not in detail
    assert detail.get("manual_review_required") is True
    assert (detail.get("evidence_gap") or {}).get("challenged") is True
    assert (detail.get("judge_rejected") or {}).get("verdict") == "pass"


def test_c7_summary_gap_shape_from_resolver_stats(world: World) -> None:
    """``summary["gap"]`` 的形状来自报告（``sent/skipped_awaiting/skipped_escalated``）。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="c7", lines={1: ["无关文本"]})
        need = _need_for(db, case, scope=_scope(fields=["remarks_amount"], value_type="money"))
        db.flush()
        outcome = _run_need(
            db, document=case.document, revision=case.revision, need=need, llm=StubLLM()
        )
        db.flush()
        gap_report = _resolve(db, case, outcomes=[outcome])
        stats = gap_report.as_stats()
        for key in ("version", "mode", "shadow", "plan_id", "states", "reasons", "writes", "needs"):
            assert key in stats, key
        assert stats["version"] == resolver.RESOLVER_VERSION
        assert stats["mode"] == resolver.MODE_LIVE
        assert stats["needs"][0]["need_key"] == need.need_key
        assert stats["reasons"] == {"exhaustive_absence": 1}
        # 任务摘要：有缺口报告才写 ``summary["gap"]``（``off`` 档该键缺席）
        source = Path(review_service.__file__).read_text(encoding="utf-8")
        assert 'summary["gap"] = gap_summary' in source
        assert "if gap_summary:" in source
        assert "None if gap_report is None else gap_report.as_stats()" in source
    finally:
        db.close()
