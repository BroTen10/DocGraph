# -*- coding: utf-8 -*-
"""Task E1.2 生命周期仓储与状态机测试（计划 §11 的 22 条用例）。

分三批对应提交切分：

- C1（状态机内核 + 门禁查询 + 入参契约）：用例 1–6、8–10、22（纯函数 + 只读门禁）；
- C2（写路径）：用例 5、11–13、15–17、21；
- C3（发布事务 + 统计重算）：用例 7、14、18–20。

夹具复用 ``tests/rule_lifecycle_world.py``（``world`` / ``session_for`` / ``make_*``）；
并发用例用 ``threading.Barrier`` + 每线程独立 session，主用例用两个显式 session 顺序 CAS
（确定性），线程版只作为补充断言（带 ``join(timeout)`` 与清晰的失败信息）。
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import event, func, select, text, update

from app.database import engine
from app.models import (
    AuditLog,
    CandidateRuleRevision,
    FindingResolution,
    RefactorMetricEvent,
    RuleCompilationRun,
    RuleFinding,
    RuleSet,
    RuleSetVersion,
    UserAccount,
)
from app.models.rule_lifecycle import (
    CANDIDATE_STATUSES,
    COMPILATION_RUN_STATUSES,
    FINDING_STATUSES,
    FINDING_TARGET_KINDS,
    FINDING_TYPES,
    VERSION_STATUSES,
)
from app.schemas.rule_lifecycle import (
    APPLICABILITY_SCOPES,
    RESOLUTION_DECISION_ACTIONS,
    ApplicabilitySpec,
    FindingUpsertInput,
    RationaleSpec,
    ResolutionRequest,
    RunStatsClaim,
    UndoResolutionRequest,
    WaiverRequest,
)
from app.services import rule_lifecycle_service as lc
from app.services.rule_lifecycle_hash import (
    FindingSnapshot,
    compute_finding_fingerprint,
)
from rule_lifecycle_world import (  # noqa: F401  (world / autouse 夹具由 pytest 发现)
    World,
    _guards_registered,
    digest,
    make_candidate,
    make_group_item,
    make_group_revision,
    make_identity,
    make_revision,
    make_run,
    make_stage,
    make_version,
    new_rule_set,
    sample_ast,
    session_for,
    utcnow,
    world,
)

TABLES = {
    "run": lc.RUN_TRANSITIONS,
    "candidate": lc.CANDIDATE_TRANSITIONS,
    "finding": lc.FINDING_TRANSITIONS,
    "version": lc.VERSION_TRANSITIONS,
}
TERMINALS = {
    "run": lc.RUN_TERMINAL_STATUSES,
    "candidate": lc.CANDIDATE_TERMINAL_STATUSES,
    "finding": lc.FINDING_CLOSED_STATUSES,
    "version": lc.VERSION_TERMINAL_STATUSES,
}


# ============================================================================
# 夹具 / 工具
# ============================================================================


@pytest.fixture(scope="module")
def actor_user(world: World) -> uuid.UUID:
    """一个真实用户（``audit_logs.actor_user_id`` 有外键，不能随便造 UUID）。"""

    with session_for(world.tenant_a) as db:
        user = UserAccount(
            name="生命周期操作者",
            email_normalized=f"lifecycle-{uuid.uuid4().hex[:10]}@example.com",
            phone_e164=f"+86138{uuid.uuid4().int % 10**8:08d}",
            password_hash="x" * 40,
        )
        db.add(user)
        db.commit()
        return user.id


def _run_to(db, tenant_id, run_id, *, target: str = "resolving") -> None:
    """把 run 沿合法链推到 ``target``（``ready_to_publish`` 交给 ``_new_run``）。"""

    chain = (
        ("parsing", "run_started"),
        ("validating", "parse_stage_completed"),
        ("resolving", "validation_stage_completed"),
    )
    for status, reason in chain:
        lc.transition_run(
            db, tenant_id=tenant_id, run_id=run_id, target_status=status, reason_code=reason
        )
        if status == target:
            return


def _new_run(db, rule_set: RuleSet, *, target: str = "resolving"):
    """建 run 并沿合法链推进；``ready_to_publish`` 由调用方显式过门禁。"""

    run = make_run(db, rule_set)
    _run_to(db, rule_set.tenant_id, run.id, target=target)
    return run


def _upsert(
    db,
    rule_set: RuleSet,
    run,
    *,
    finding_type: str = "conflict",
    reason_code: str = "boundary_overlap",
    target_kind: str = "candidate",
    target_ref: str | None = None,
    severity: str = "error",
    blocking: bool = True,
    candidate_id: uuid.UUID | None = None,
    evidence: list | None = None,
    discriminator: str | None = None,
    fingerprint: str | None = None,
):
    payload = FindingUpsertInput(
        rule_set_id=rule_set.id,
        run_id=run.id,
        finding_type=finding_type,
        reason_code=reason_code,
        target_kind=target_kind,
        target_ref=target_ref or digest("target", uuid.uuid4().hex)[:32],
        severity=severity,
        blocking=blocking,
        candidate_id=candidate_id,
        discriminator=discriminator,
        fingerprint=fingerprint,
        evidence=list(evidence or []),
    )
    return lc.upsert_finding(db, tenant_id=rule_set.tenant_id, incoming=payload)


def _finding_row(db, finding_id: uuid.UUID) -> RuleFinding:
    row = db.get(RuleFinding, finding_id)
    assert row is not None
    return row


# ============================================================================
# 1. 转换表与词表一致（C1）
# ============================================================================


def test_transition_tables_match_vocabulary() -> None:
    import re

    pattern = re.compile(lc.REASON_CODE_PATTERN_TEXT)
    for kind, table in TABLES.items():
        vocabulary = lc.ENTITY_VOCABULARIES[kind]
        assert set(table) == set(vocabulary), kind
        for source, targets in table.items():
            assert source in vocabulary
            for target, reasons in targets.items():
                assert target in vocabulary, (kind, source, target)
                assert target != source, (kind, source, "自环")
                assert reasons, (kind, source, target)
                assert len(set(reasons)) == len(reasons), (kind, source, target)
                for reason in reasons:
                    assert pattern.fullmatch(reason), reason

    # 终态显式声明且真的没有出边
    assert lc.RUN_TERMINAL_STATUSES == frozenset({"failed", "cancelled"})
    assert lc.CANDIDATE_TERMINAL_STATUSES == frozenset({"rejected"})
    assert lc.VERSION_TERMINAL_STATUSES == frozenset({"failed", "superseded"})
    assert lc.FINDING_CLOSED_STATUSES == frozenset(
        {"verified_resolved", "human_resolved", "waived", "rejected"}
    )
    for kind, terminals in TERMINALS.items():
        for status in terminals:
            assert status in lc.ENTITY_VOCABULARIES[kind]
            if kind == "finding":
                # Finding 的"稳定终态"只能经 reopen 回 open（唯一的出边）
                assert set(TABLES[kind][status]) == {"open"}
                assert set(TABLES[kind][status]["open"]) == set(lc.FINDING_REOPEN_REASONS)
            else:
                assert TABLES[kind][status] == {}, (kind, status)

    # 非终态都有出边（没有"走不通"的状态）
    for kind, table in TABLES.items():
        for status in lc.ENTITY_VOCABULARIES[kind]:
            if status in TERMINALS[kind]:
                continue
            assert table[status], (kind, status)

    # 内部专用边必须是转换表里真实存在的边
    for kind, source, target, reason in lc.INTERNAL_TRANSITIONS:
        assert reason in TABLES[kind][source][target], (kind, source, target, reason)

    # 词表真源没有被复制：转换表键集 == 模型词表
    assert set(lc.RUN_TRANSITIONS) == set(COMPILATION_RUN_STATUSES)
    assert set(lc.CANDIDATE_TRANSITIONS) == set(CANDIDATE_STATUSES)
    assert set(lc.FINDING_TRANSITIONS) == set(FINDING_STATUSES)
    assert set(lc.VERSION_TRANSITIONS) == set(VERSION_STATUSES)
    assert lc.FINDING_DECISION_SOURCES == ("auto_repairing", "escalated", "open")


# ============================================================================
# 2. run 合法链路与原因码（C1）
# ============================================================================


def test_run_legal_chain_and_reason_codes(world: World) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="run-chain")
        run = make_run(db, rule_set)

        assert (
            lc.transition_run(
                db,
                tenant_id=tenant_id,
                run_id=run.id,
                target_status="parsing",
                reason_code="run_started",
            )
            == "run_started"
        )
        # 唯一合法原因码可以省略
        assert (
            lc.transition_run(db, tenant_id=tenant_id, run_id=run.id, target_status="validating")
            == "parse_stage_completed"
        )
        lc.transition_run(
            db,
            tenant_id=tenant_id,
            run_id=run.id,
            target_status="resolving",
            reason_code="validation_stage_completed",
        )
        assert (
            lc.mark_ready_to_publish(db, tenant_id=tenant_id, run_id=run.id, rule_set_id=rule_set.id)
            == "ready_to_publish"
        )
        db.commit()
        assert db.get(RuleCompilationRun, run.id).status == "ready_to_publish"

        actions = set(
            db.execute(
                select(AuditLog.action).where(
                    AuditLog.tenant_id == tenant_id,
                    AuditLog.target_id == run.id,
                    AuditLog.action.like("rule_lifecycle.%"),
                )
            )
            .scalars()
            .all()
        )
        assert lc.AUDIT_RUN_READY in actions
        # 中间跳不必审计（D13 防噪音）
        assert "rule_lifecycle.run.parsing" not in actions

        # 已就绪再就绪 → 非法
        with pytest.raises(lc.IllegalStateTransition) as err:
            lc.mark_ready_to_publish(db, tenant_id=tenant_id, run_id=run.id, rule_set_id=rule_set.id)
        assert err.value.code == "illegal_state_transition"
        assert err.value.current_status == "ready_to_publish"


# ============================================================================
# 3. run 非法 / 终态（C1）
# ============================================================================


def test_run_illegal_and_terminal_transitions(world: World) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="run-illegal")
        run = make_run(db, rule_set)

        with pytest.raises(lc.IllegalStateTransition) as err:
            lc.transition_run(
                db,
                tenant_id=tenant_id,
                run_id=run.id,
                target_status="validating",
                reason_code="parse_stage_completed",
            )
        assert err.value.code == "illegal_state_transition"
        assert err.value.entity == "run" and err.value.entity_id == run.id
        assert err.value.current_status == "pending" and err.value.target_status == "validating"
        assert err.value.allowed == ("cancelled", "failed", "parsing")
        assert isinstance(err.value, lc.LifecycleError)
        assert "不允许转换到" in str(err.value)

        with pytest.raises(lc.IllegalStateTransition) as err2:
            lc.transition_run(
                db,
                tenant_id=tenant_id,
                run_id=run.id,
                target_status="parsing",
                reason_code="parse_stage_completed",
            )
        assert err2.value.code == "reason_code_not_allowed"

        # 门禁专用边不能被外部调用（唯一入口是 mark_ready_to_publish）
        near_ready = _new_run(db, rule_set)
        with pytest.raises(lc.IllegalStateTransition) as err3:
            lc.transition_run(
                db,
                tenant_id=tenant_id,
                run_id=near_ready.id,
                target_status="ready_to_publish",
                reason_code="publish_gate_passed",
            )
        assert err3.value.code == "internal_transition_denied"

        # 终态：failed / cancelled 之后寸步难行
        failed_run = _new_run(db, rule_set)
        lc.transition_run(
            db,
            tenant_id=tenant_id,
            run_id=failed_run.id,
            target_status="failed",
            reason_code="resolution_error",
            error="provider exploded",
        )
        db.commit()
        failed_row = db.get(RuleCompilationRun, failed_run.id)
        assert failed_row.status == "failed"
        assert failed_row.finished_at is not None
        assert failed_row.error == "provider exploded"
        with pytest.raises(lc.IllegalStateTransition) as err4:
            lc.transition_run(db, tenant_id=tenant_id, run_id=failed_run.id, target_status="parsing")
        assert err4.value.allowed == ()

        cancelled_run = make_run(db, rule_set)
        lc.transition_run(
            db,
            tenant_id=tenant_id,
            run_id=cancelled_run.id,
            target_status="cancelled",
            reason_code="superseded_by_new_run",
        )
        assert db.get(RuleCompilationRun, cancelled_run.id).status == "cancelled"
        with pytest.raises(lc.IllegalStateTransition):
            lc.transition_run(
                db,
                tenant_id=tenant_id,
                run_id=cancelled_run.id,
                target_status="failed",
                reason_code="parse_error",
            )

        other = make_run(db, rule_set)
        lc.transition_run(
            db,
            tenant_id=tenant_id,
            run_id=other.id,
            target_status="failed",
            reason_code="source_artifact_unavailable",
        )
        assert db.get(RuleCompilationRun, other.id).status == "failed"


# ============================================================================
# 4. candidate 状态机（C1）
# ============================================================================


def test_candidate_machine_legal_and_terminal(world: World) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="candidate")
        run = _new_run(db, rule_set)
        candidate = make_candidate(db, rule_set, run, candidate_no=1)
        assert candidate.status == "parsed"

        def step(target: str, reason: str | None = None) -> str:
            return lc.transition_candidate(
                db,
                tenant_id=tenant_id,
                candidate_id=candidate.id,
                target_status=target,
                reason_code=reason,
            )

        assert step("validating") == "candidate_validation_started"
        assert step("self_repairing", "self_repair_requested") == "self_repair_requested"
        assert step("validating", "self_repair_completed") == "self_repair_completed"
        assert step("accepted", "candidate_validated") == "candidate_validated"
        # D3：accepted 不是终态
        assert step("self_repairing", "recompile_requested") == "recompile_requested"
        assert step("escalated", "repair_budget_exhausted") == "repair_budget_exhausted"
        assert step("accepted", "escalation_resolved_accept") == "escalation_resolved_accept"

        # accepted → escalated 只能由 undo_resolution 触发
        with pytest.raises(lc.IllegalStateTransition) as err:
            step("escalated", "resolution_undone")
        assert err.value.code == "internal_transition_denied"

        # 跳级非法
        other = make_candidate(db, rule_set, run, candidate_no=2)
        with pytest.raises(lc.IllegalStateTransition) as err2:
            lc.transition_candidate(
                db,
                tenant_id=tenant_id,
                candidate_id=other.id,
                target_status="accepted",
                reason_code="candidate_validated",
            )
        assert err2.value.current_status == "parsed" and err2.value.target_status == "accepted"

        rejected = make_candidate(db, rule_set, run, candidate_no=3)
        lc.transition_candidate(
            db, tenant_id=tenant_id, candidate_id=rejected.id, target_status="validating"
        )
        lc.transition_candidate(
            db,
            tenant_id=tenant_id,
            candidate_id=rejected.id,
            target_status="rejected",
            reason_code="candidate_invalid",
        )
        db.commit()
        assert db.get(CandidateRuleRevision, rejected.id).status == "rejected"
        with pytest.raises(lc.IllegalStateTransition) as err3:
            lc.transition_candidate(
                db, tenant_id=tenant_id, candidate_id=rejected.id, target_status="validating"
            )
        assert err3.value.allowed == ()
        assert lc.CANDIDATE_TERMINAL_STATUSES == frozenset({"rejected"})


# ============================================================================
# 5. Finding 状态机与处置动作映射（C1 + C2）
# ============================================================================


def test_finding_machine_and_resolution_action_mapping(world: World, actor_user: uuid.UUID) -> None:
    assert lc.RESOLUTION_ACTION_TARGETS["accept_auto_fix"] == ("human_resolved", "human_accepted_fix")
    assert lc.RESOLUTION_ACTION_TARGETS["manual_ast_patch"] == ("human_resolved", "human_manual_patch")
    assert lc.RESOLUTION_ACTION_TARGETS["edit_source"] == ("human_resolved", "human_edited_source")
    assert lc.RESOLUTION_ACTION_TARGETS["provide_term"] == ("human_resolved", "human_provided_term")
    assert lc.RESOLUTION_ACTION_TARGETS["waive"] == ("waived", "waiver_granted")
    assert lc.RESOLUTION_ACTION_TARGETS["reject"] == ("rejected", "human_rejected")
    assert lc.RESOLUTION_ACTION_TARGETS["undo"] == ("open", "resolution_undone")
    assert set(RESOLUTION_DECISION_ACTIONS) == {
        "accept_auto_fix",
        "manual_ast_patch",
        "edit_source",
        "provide_term",
        "reject",
    }

    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="finding-machine")
        run = _new_run(db, rule_set)
        created = _upsert(db, rule_set, run)
        finding_id = created.finding_id

        result = lc.resolve_finding(
            db,
            tenant_id=tenant_id,
            finding_id=finding_id,
            action="manual_ast_patch",
            rationale=RationaleSpec(summary="人工核对后确认补丁覆盖了全部边界分支"),
            resolver_type="human",
            resolver_id="ops-1",
            actor_user_id=actor_user,
            patch={"operator": "le"},
        )
        assert result.status == "human_resolved"
        assert result.escalated is True  # 仍 open → 内部先走一步 escalation_requested
        db.commit()
        row = _finding_row(db, finding_id)
        assert row.status == "human_resolved" and row.resolved_at is not None

        resolution = (
            db.execute(
                select(FindingResolution).where(
                    FindingResolution.finding_id == finding_id,
                    FindingResolution.action == "manual_ast_patch",
                )
            )
            .scalars()
            .one()
        )
        assert resolution.validation_status == "pending"
        assert resolution.patch == {"operator": "le"}
        assert (
            lc.mark_resolution_validated(
                db, tenant_id=tenant_id, resolution_id=resolution.id, status="passed"
            )
            == "passed"
        )
        with pytest.raises(lc.IllegalStateTransition) as err:
            lc.mark_resolution_validated(
                db, tenant_id=tenant_id, resolution_id=resolution.id, status="passed"
            )
        assert err.value.code == "resolution_not_pending"

        # 稳定终态不可再被处置（不做静默幂等）
        with pytest.raises(lc.IllegalStateTransition) as err2:
            lc.resolve_finding(
                db,
                tenant_id=tenant_id,
                finding_id=finding_id,
                action="reject",
                rationale=RationaleSpec(summary="重复提交的处置请求应当被拒绝"),
                resolver_type="human",
                resolver_id="ops-1",
                actor_user_id=actor_user,
            )
        assert err2.value.code == "finding_not_open_for_resolution"

        # 非法边
        with pytest.raises(lc.IllegalStateTransition):
            lc.transition_finding(
                db, tenant_id=tenant_id, finding_id=finding_id, target_status="verified_resolved"
            )

        # 合法 reopen
        lc.transition_finding(
            db,
            tenant_id=tenant_id,
            finding_id=finding_id,
            target_status="open",
            reason_code="finding_reopened_by_refind",
        )
        db.commit()
        reopened = _finding_row(db, finding_id)
        assert reopened.status == "open" and reopened.resolved_at is None

        # reject 走另一条边
        rejected = _upsert(db, rule_set, run, finding_type="duplicate", reason_code="redundant")
        rejected_result = lc.resolve_finding(
            db,
            tenant_id=tenant_id,
            finding_id=rejected.finding_id,
            action="reject",
            rationale=RationaleSpec(summary="复核确认是误报，规则本身没有冲突"),
            resolver_type="llm",
            resolver_id="llm:critic-v2",
            reason_code="false_positive_confirmed",
        )
        assert rejected_result.status == "rejected"
        assert rejected_result.reason_code == "false_positive_confirmed"


# ============================================================================
# 6. 版本状态机（C1）
# ============================================================================


def test_version_machine_rejects_illegal_and_failed_is_terminal(world: World) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="version-machine")
        identity = make_identity(db, rule_set)
        revision = make_revision(db, rule_set, identity)
        run = _new_run(db, rule_set)

        version = lc.create_draft_version(
            db,
            tenant_id=tenant_id,
            rule_set_id=rule_set.id,
            publish_run_id=run.id,
            created_by="llm:compiler",
        )
        assert version.status == "draft"
        lc.add_version_item(db, tenant_id=tenant_id, version_id=version.id, rule_revision_id=revision.id)

        with pytest.raises(lc.IllegalStateTransition) as err:
            lc.transition_version(
                db,
                tenant_id=tenant_id,
                version_id=version.id,
                target_status="published",
                reason_code="publish_completed",
            )
        assert err.value.current_status == "draft" and err.value.target_status == "published"

        lc.mark_version_failed(
            db,
            tenant_id=tenant_id,
            version_id=version.id,
            reason_code="publish_precheck_failed",
            error="预检失败",
        )
        db.commit()
        failed = db.get(RuleSetVersion, version.id)
        assert failed.status == "failed" and failed.error == "预检失败"
        with pytest.raises(lc.IllegalStateTransition) as err2:
            lc.transition_version(
                db,
                tenant_id=tenant_id,
                version_id=version.id,
                target_status="superseded",
                reason_code="superseded_by_new_version",
            )
        assert err2.value.allowed == ()
        assert "failed" in lc.VERSION_TERMINAL_STATUSES and "superseded" in lc.VERSION_TERMINAL_STATUSES

        # 已发布后只允许 status → superseded（且由 publish_version 内部完成）
        published = lc.create_draft_version(db, tenant_id=tenant_id, rule_set_id=rule_set.id)
        lc.add_version_item(
            db, tenant_id=tenant_id, version_id=published.id, rule_revision_id=revision.id
        )
        lc.refresh_version_content_hash(db, tenant_id=tenant_id, version_id=published.id)
        lc.publish_version(db, tenant_id=tenant_id, version_id=published.id)
        db.commit()
        with pytest.raises(lc.IllegalStateTransition) as err3:
            lc.transition_version(
                db,
                tenant_id=tenant_id,
                version_id=published.id,
                target_status="superseded",
                reason_code="superseded_by_new_version",
            )
        assert err3.value.code == "internal_transition_denied"

        # 版本只能以 draft 插入（DB 触发器兜底）
        with pytest.raises(Exception):
            db.add(
                RuleSetVersion(
                    tenant_id=tenant_id,
                    rule_set_id=rule_set.id,
                    version_no=999,
                    content_hash="a" * 64,
                    status="published",
                    published_at=utcnow(),
                )
            )
            db.flush()
        db.rollback()


# ============================================================================
# 7. 发布两步法 + supersede（C3）
# ============================================================================


def test_publish_two_step_and_supersede(world: World) -> None:
    tenant_id = world.tenant_a
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="publish")
        identity = make_identity(db, rule_set)
        revision1 = make_revision(db, rule_set, identity, revision_no=1)
        revision2 = make_revision(db, rule_set, identity, revision_no=2, ast=sample_ast(operator="lt"))
        run = _new_run(db, rule_set)
        lc.mark_ready_to_publish(db, tenant_id=tenant_id, run_id=run.id, rule_set_id=rule_set.id)
        rule_set_id = rule_set.id
        v1 = lc.create_draft_version(
            db, tenant_id=tenant_id, rule_set_id=rule_set_id, publish_run_id=run.id, created_by="llm:compiler"
        )
        lc.add_version_item(db, tenant_id=tenant_id, version_id=v1.id, rule_revision_id=revision1.id)
        expected_hash = lc.refresh_version_content_hash(db, tenant_id=tenant_id, version_id=v1.id)
        v1_id = v1.id
        db.commit()

    # publish_version **不 commit**（D7）：另一个会话看它仍是 draft
    with session_for(world.tenant_a) as db:
        result = lc.publish_version(db, tenant_id=tenant_id, version_id=v1_id)
        assert result.status == "published" and result.version_no == 1
        assert result.content_hash == expected_hash
        with session_for(world.tenant_a) as observer:
            assert observer.get(RuleSetVersion, v1_id).status == "draft"
        db.commit()

    with session_for(world.tenant_a) as db:
        v1_row = db.get(RuleSetVersion, v1_id)
        assert v1_row.status == "published"
        assert v1_row.published_at is not None
        assert v1_row.stats == {}  # 统计只由 recompute_version_stats 写

        # 第二个版本发布 → 两步法：旧版本先 superseded，新版本再 published
        v2 = lc.create_draft_version(
            db,
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            publish_run_id=run.id,
            parent_version_id=v1_id,
            created_by="llm:compiler",
        )
        lc.add_version_item(db, tenant_id=tenant_id, version_id=v2.id, rule_revision_id=revision2.id)
        lc.refresh_version_content_hash(db, tenant_id=tenant_id, version_id=v2.id)
        result2 = lc.publish_version(db, tenant_id=tenant_id, version_id=v2.id)
        assert result2.superseded_version_ids == (v1_id,)
        db.commit()

        v1_row = db.get(RuleSetVersion, v1_id)
        v2_row = db.get(RuleSetVersion, v2.id)
        assert v2_row.status == "published"
        assert v1_row.status == "superseded"
        assert v1_row.superseded_at is not None
        assert v1_row.superseded_by_version_id == v2.id
        published_count = db.execute(
            select(func.count()).where(
                RuleSetVersion.rule_set_id == rule_set_id,
                RuleSetVersion.status == "published",
            )
        ).scalar_one()
        assert published_count == 1  # uq_rule_set_versions_published 的实质证据

        # 异常路径：版本停在 draft，绝不进 published（空版本 / 已发布后重算）
        v3 = lc.create_draft_version(db, tenant_id=tenant_id, rule_set_id=rule_set_id)
        with pytest.raises(lc.LifecycleValidationError):
            lc.publish_version(db, tenant_id=tenant_id, version_id=v3.id)
        assert db.get(RuleSetVersion, v3.id).status == "draft"

        with pytest.raises(lc.LifecycleValidationError) as err:
            lc.refresh_version_content_hash(db, tenant_id=tenant_id, version_id=v2.id)
        assert err.value.code == "version_content_frozen"
        assert db.get(RuleSetVersion, v2.id).status == "published"
        assert db.get(RuleSetVersion, v3.id).status == "draft"


# ============================================================================
# 8. 门禁阻断未决 blocking Finding（C1/C2）
# ============================================================================


def test_publish_gate_blocks_open_blocking_finding(world: World, actor_user: uuid.UUID) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="gate")
        run = _new_run(db, rule_set)
        created = _upsert(db, rule_set, run, severity="error", blocking=True)

        hits = lc.open_blocking_findings(db, tenant_id=tenant_id, run_id=run.id)
        assert [hit.id for hit in hits] == [created.finding_id]

        with pytest.raises(lc.PublishGateBlocked) as err:
            lc.mark_ready_to_publish(db, tenant_id=tenant_id, run_id=run.id, rule_set_id=rule_set.id)
        details = err.value.details
        assert details["run_id"] == run.id
        assert details["scope"] == "run_and_rule_set"
        assert details["reasons"] == ["open_blocking_finding"]
        assert str(created.finding_id) in details["blocking_finding_ids"]
        # 范围计数不能把同一 run 的 Finding 数成两倍（run_and_rule_set 取最宽范围一次）
        assert details["counts_by_type"] == {"conflict": 1}
        db.commit()
        assert db.get(RuleCompilationRun, run.id).status == "resolving"  # 状态不变

        denied = (
            db.execute(
                select(AuditLog).where(
                    AuditLog.action == lc.AUDIT_PUBLISH_DENIED, AuditLog.target_id == run.id
                )
            )
            .scalars()
            .all()
        )
        assert len(denied) == 1 and denied[0].result == "denied"
        metric = (
            db.execute(
                select(RefactorMetricEvent).where(
                    RefactorMetricEvent.tenant_id == tenant_id,
                    RefactorMetricEvent.event_type == "import_failure",
                    RefactorMetricEvent.reason_code == "blocking_finding",
                )
            )
            .scalars()
            .all()
        )
        assert metric, "门禁拒绝必须发一条指标事件"

        # 门禁阻断时 publish_version 同样失败：版本停在 draft，规则集没有 published 版本
        identity = make_identity(db, rule_set)
        revision = make_revision(db, rule_set, identity)
        blocked_version = lc.create_draft_version(
            db, tenant_id=tenant_id, rule_set_id=rule_set.id, publish_run_id=run.id
        )
        lc.add_version_item(
            db, tenant_id=tenant_id, version_id=blocked_version.id, rule_revision_id=revision.id
        )
        lc.refresh_version_content_hash(db, tenant_id=tenant_id, version_id=blocked_version.id)
        with pytest.raises(lc.PublishGateBlocked):
            lc.publish_version(db, tenant_id=tenant_id, version_id=blocked_version.id)
        assert db.get(RuleSetVersion, blocked_version.id).status == "draft"
        assert (
            db.execute(
                select(func.count()).where(
                    RuleSetVersion.rule_set_id == rule_set.id,
                    RuleSetVersion.status == "published",
                )
            ).scalar_one()
            == 0
        )

        # 处置掉阻塞项后门禁放行
        lc.resolve_finding(
            db,
            tenant_id=tenant_id,
            finding_id=created.finding_id,
            action="manual_ast_patch",
            rationale=RationaleSpec(summary="已修正规则边界，重新校验通过"),
            resolver_type="human",
            resolver_id="ops-2",
            actor_user_id=actor_user,
        )
        assert (
            lc.mark_ready_to_publish(db, tenant_id=tenant_id, run_id=run.id, rule_set_id=rule_set.id)
            == "ready_to_publish"
        )
        db.commit()


# ============================================================================
# 9. waiver 豁免必须真的有处置行（C1/C2）
# ============================================================================


def test_publish_gate_waiver_exemption_requires_resolution(
    world: World, actor_user: uuid.UUID
) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a

        # ① raw SQL 直改状态 → 门禁必须识破（没有豁免处置行）
        set_raw = new_rule_set(db, world.tenant_a, prefix="gate-raw")
        run1 = _new_run(db, set_raw)
        raw_waived = _upsert(db, set_raw, run1)
        db.execute(
            update(RuleFinding)
            .where(RuleFinding.id == raw_waived.finding_id)
            .values(status="waived", resolved_at=utcnow())
        )
        db.flush()
        gate = lc.evaluate_publish_gate(
            db, tenant_id=tenant_id, run_id=run1.id, rule_set_id=set_raw.id
        )
        assert gate.passed is False
        assert "waiver_missing_resolution" in gate.violations
        assert raw_waived.finding_id in gate.waiver_missing_resolution_ids
        with pytest.raises(lc.PublishGateBlocked):
            lc.mark_ready_to_publish(db, tenant_id=tenant_id, run_id=run1.id, rule_set_id=set_raw.id)
        db.commit()

        # ② 正规豁免 → 门禁放行
        set_ok = new_rule_set(db, world.tenant_a, prefix="gate-ok")
        run2 = _new_run(db, set_ok)
        created = _upsert(db, set_ok, run2)
        target_ref = _finding_row(db, created.finding_id).target_ref
        lc.waive_finding(
            db,
            tenant_id=tenant_id,
            finding_id=created.finding_id,
            rationale=RationaleSpec(summary="该冲突属于历史遗留编号规则，本期确认不影响执行"),
            applicability=ApplicabilitySpec(
                scope="finding",
                rule_set_id=set_ok.id,
                target_kind="candidate",
                target_refs=[target_ref],
                expires_at=utcnow() + timedelta(days=30),
            ),
            resolver_type="llm",
            resolver_id="llm:critic-v2",
        )
        gate2 = lc.evaluate_publish_gate(
            db, tenant_id=tenant_id, run_id=run2.id, rule_set_id=set_ok.id
        )
        assert gate2.passed is True, gate2.violations
        db.commit()

        # ③ 已过期的豁免 → waiver_expired
        set_expired = new_rule_set(db, world.tenant_a, prefix="gate-expired")
        run3 = _new_run(db, set_expired)
        expired = _upsert(db, set_expired, run3)
        lc.waive_finding(
            db,
            tenant_id=tenant_id,
            finding_id=expired.finding_id,
            rationale=RationaleSpec(summary="临时豁免，仅覆盖上一个发布窗口的过渡期"),
            applicability=ApplicabilitySpec(
                scope="rule_set",
                rule_set_id=set_expired.id,
                expires_at=utcnow() - timedelta(minutes=1),
            ),
            resolver_type="human",
            resolver_id="ops-3",
            actor_user_id=actor_user,
        )
        gate3 = lc.evaluate_publish_gate(
            db, tenant_id=tenant_id, run_id=run3.id, rule_set_id=set_expired.id
        )
        assert gate3.passed is False
        assert "waiver_expired" in gate3.violations
        db.rollback()


# ============================================================================
# 10. waiver 四要素（C1/C2）
# ============================================================================


def test_waiver_requires_four_elements(world: World, actor_user: uuid.UUID) -> None:
    assert issubclass(lc.WaiverIncomplete, lc.LifecycleValidationError)
    assert issubclass(lc.LifecycleValidationError, ValueError)
    assert issubclass(lc.LifecycleValidationError, lc.LifecycleError)

    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="waiver-four")
        run = _new_run(db, rule_set)
        created = _upsert(db, rule_set, run)
        base = dict(
            tenant_id=tenant_id,
            finding_id=created.finding_id,
            rationale=RationaleSpec(summary="这是一段足够长的结构化豁免理由说明"),
            resolver_type="llm",
            resolver_id="llm:critic-v2",
        )

        # ① 适用范围必须给出 rule_set_id / scope（pydantic 校验 → LifecycleValidationError）
        with pytest.raises(ValueError) as err:
            lc.waive_finding(db, **{**base, "applicability": {"scope": "finding"}})
        assert isinstance(err.value, lc.LifecycleValidationError)

        # scope=rule_set 必须带 expires_at（D14）
        with pytest.raises(lc.LifecycleValidationError) as err2:
            lc.waive_finding(
                db, **{**base, "applicability": {"scope": "rule_set", "rule_set_id": str(rule_set.id)}}
            )
        assert "expires_at" in str(err2.value)

        # ② 内容空洞 → WaiverIncomplete
        with pytest.raises(lc.WaiverIncomplete) as err3:
            lc.waive_finding(
                db,
                **{
                    **base,
                    "rationale": RationaleSpec(summary="ok"),
                    "applicability": {
                        "scope": "rule_set",
                        "rule_set_id": str(rule_set.id),
                        "expires_at": (utcnow() + timedelta(days=1)).isoformat(),
                    },
                },
            )
        assert err3.value.code == "waiver_incomplete"

        # ③ human 必须带真实 actor_user_id
        with pytest.raises(lc.LifecycleValidationError) as err4:
            lc.waive_finding(
                db,
                **{
                    **base,
                    "resolver_type": "human",
                    "resolver_id": "ops-9",
                    "applicability": {
                        "scope": "rule_set",
                        "rule_set_id": str(rule_set.id),
                        "expires_at": (utcnow() + timedelta(days=1)).isoformat(),
                    },
                },
            )
        assert "actor_user_id" in str(err4.value)

        # llm/system 的 resolver_id 必须带前缀
        with pytest.raises(lc.LifecycleValidationError):
            lc.waive_finding(
                db,
                **{
                    **base,
                    "resolver_id": "critic-v2",
                    "applicability": {
                        "scope": "rule_set",
                        "rule_set_id": str(rule_set.id),
                        "expires_at": (utcnow() + timedelta(days=1)).isoformat(),
                    },
                },
            )

        # 跨规则集的 applicability 必须拒绝
        other_set = new_rule_set(db, world.tenant_a, prefix="waiver-other")
        with pytest.raises(lc.WaiverIncomplete):
            lc.waive_finding(
                db,
                **{
                    **base,
                    "applicability": {
                        "scope": "rule_set",
                        "rule_set_id": str(other_set.id),
                        "expires_at": (utcnow() + timedelta(days=1)).isoformat(),
                    },
                },
            )

        # ④ DB CHECK 兜底：raw SQL 写一条缺 applicability 的 waive 行必须被拒
        with pytest.raises(Exception):
            with db.begin_nested():
                db.add(
                    FindingResolution(
                        tenant_id=tenant_id,
                        rule_set_id=rule_set.id,
                        finding_id=created.finding_id,
                        action="waive",
                        applicability={},
                        rationale={},
                        resolver_type="human",
                        resolver_id="ops-9",
                    )
                )
                db.flush()

        # 正例：四要素齐备
        waiver = lc.waive_finding(
            db,
            tenant_id=tenant_id,
            finding_id=created.finding_id,
            rationale=RationaleSpec(summary="已与业务确认该冲突不影响本期执行范围"),
            applicability=ApplicabilitySpec(
                scope="finding_type",
                rule_set_id=rule_set.id,
                finding_type="conflict",
                expires_at=utcnow() + timedelta(days=7),
            ),
            resolver_type="human",
            resolver_id="ops-9",
            actor_user_id=actor_user,
        )
        assert waiver.status == "waived"
        db.rollback()


# ============================================================================
# 11. waiver 写入顺序与影响快照（C2）
# ============================================================================


def test_waiver_writes_resolution_then_status_and_impact_snapshot(
    world: World, actor_user: uuid.UUID
) -> None:
    sentinel = "不该出现在审计里的豁免理由正文"
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="waiver-write")
        run = _new_run(db, rule_set)
        created = _upsert(db, rule_set, run, severity="error", blocking=True)
        before = db.execute(
            select(func.count()).where(FindingResolution.finding_id == created.finding_id)
        ).scalar_one()
        assert before == 0

        target_ref = _finding_row(db, created.finding_id).target_ref
        result = lc.waive_finding(
            db,
            tenant_id=tenant_id,
            finding_id=created.finding_id,
            rationale=RationaleSpec(summary=sentinel + "（已确认只影响历史编号）"),
            applicability=ApplicabilitySpec(
                scope="finding",
                rule_set_id=rule_set.id,
                target_kind="candidate",
                target_refs=[target_ref],
                expires_at=utcnow() + timedelta(days=1),
            ),
            resolver_type="human",
            resolver_id="ops-4",
            actor_user_id=actor_user,
        )
        db.commit()

        row = _finding_row(db, created.finding_id)
        assert row.status == "waived" and row.resolved_at is not None
        resolution = db.get(FindingResolution, result.resolution_id)
        assert resolution.action == "waive"
        assert resolution.applicability["scope"] == "finding"
        assert resolution.resolver_id == "ops-4"
        snapshot = resolution.impact_snapshot
        for key in (
            "generated_at",
            "generated_by",
            "scope",
            "rule_set_id",
            "finding",
            "affected",
            "execution",
            "risk_level",
            "truncated",
        ):
            assert key in snapshot, key
        assert snapshot["finding"]["id"] == str(created.finding_id)
        assert snapshot["risk_level"] in ("low", "medium", "high")
        assert set(snapshot["affected"]) >= {
            "candidate_ids",
            "rule_keys",
            "open_blocking_findings_total",
            "open_blocking_findings_after_waiver",
        }
        assert set(snapshot["execution"]) >= {
            "published_version_id",
            "publish_blocked_before",
            "publish_blocked_after",
            "affected_rule_count",
        }

        # 审计只放 sha256 / 键名，不放正文
        audits = (
            db.execute(
                select(AuditLog).where(
                    AuditLog.action == lc.AUDIT_FINDING_WAIVED,
                    AuditLog.target_id == created.finding_id,
                )
            )
            .scalars()
            .all()
        )
        assert len(audits) == 1
        blob = json.dumps(audits[0].metadata_json, ensure_ascii=False)
        assert sentinel not in blob
        assert "generated_at" not in blob
        assert len(audits[0].metadata_json["rationale_sha256"]) == 64
        assert audits[0].metadata_json["rationale_keys"] == ["summary"]

        # 先写处置行、再 CAS：CAS 失败整体回滚，不留孤儿豁免行。
        # 这里先钉住"已 rejected 的 Finding 连处置行都不该写"；
        # 真正触发 CAS 落空的 savepoint 语义见
        # test_waive_finding_savepoint_rolls_back_when_cas_lost。
        rejected = _upsert(db, rule_set, run, target_ref=digest("other-target"))
        lc.resolve_finding(
            db,
            tenant_id=tenant_id,
            finding_id=rejected.finding_id,
            action="reject",
            rationale=RationaleSpec(summary="确认误报，直接拒绝该问题"),
            resolver_type="llm",
            resolver_id="llm:critic-v2",
        )
        db.commit()
        rejected_ref = _finding_row(db, rejected.finding_id).target_ref
        count_before = db.execute(
            select(func.count()).where(FindingResolution.finding_id == rejected.finding_id)
        ).scalar_one()
        with pytest.raises(lc.IllegalStateTransition):
            lc.waive_finding(
                db,
                tenant_id=tenant_id,
                finding_id=rejected.finding_id,
                rationale=RationaleSpec(summary="对已拒绝的问题再豁免应当整体失败"),
                applicability=ApplicabilitySpec(
                    scope="finding",
                    rule_set_id=rule_set.id,
                    target_kind="candidate",
                    target_refs=[rejected_ref],
                ),
                resolver_type="human",
                resolver_id="ops-4",
                actor_user_id=actor_user,
            )
        assert (
            db.execute(
                select(func.count()).where(FindingResolution.finding_id == rejected.finding_id)
            ).scalar_one()
            == count_before
        )
        assert _finding_row(db, rejected.finding_id).status == "rejected"


# ============================================================================
# 12. 撤销豁免后门禁恢复（C2）
# ============================================================================


def test_revoke_waiver_reopens_and_restores_gate(world: World, actor_user: uuid.UUID) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="waiver-revoke")
        run = _new_run(db, rule_set)
        created = _upsert(db, rule_set, run)
        lc.waive_finding(
            db,
            tenant_id=tenant_id,
            finding_id=created.finding_id,
            rationale=RationaleSpec(summary="先临时豁免，稍后由业务复核确认"),
            applicability=ApplicabilitySpec(
                scope="finding",
                rule_set_id=rule_set.id,
                target_kind="candidate",
                target_refs=[_finding_row(db, created.finding_id).target_ref],
                expires_at=utcnow() + timedelta(days=2),
            ),
            resolver_type="human",
            resolver_id="ops-5",
            actor_user_id=actor_user,
        )
        assert lc.evaluate_publish_gate(
            db, tenant_id=tenant_id, run_id=run.id, rule_set_id=rule_set.id
        ).passed

        result = lc.revoke_waiver(
            db,
            tenant_id=tenant_id,
            finding_id=created.finding_id,
            resolver_type="human",
            resolver_id="ops-5",
            actor_user_id=actor_user,
        )
        db.commit()
        assert result.status == "open"
        row = _finding_row(db, created.finding_id)
        assert row.status == "open" and row.resolved_at is None
        undo = db.get(FindingResolution, result.resolution_id)
        assert undo.action == "undo" and undo.reverts_resolution_id is not None
        assert lc.effective_waiver(db, tenant_id=tenant_id, finding_id=created.finding_id) is None
        gate = lc.evaluate_publish_gate(db, tenant_id=tenant_id, run_id=run.id, rule_set_id=rule_set.id)
        assert gate.passed is False and "open_blocking_finding" in gate.violations
        with pytest.raises(lc.PublishGateBlocked):
            lc.mark_ready_to_publish(db, tenant_id=tenant_id, run_id=run.id, rule_set_id=rule_set.id)
        db.rollback()


# ============================================================================
# 13. 并发处置：只有一个赢家（C2）
# ============================================================================


def test_resolve_concurrency_single_winner(world: World) -> None:
    tenant_id = world.tenant_a
    with session_for(tenant_id) as db:
        rule_set = new_rule_set(db, tenant_id, prefix="resolve-conc")
        rule_set_id = rule_set.id
        run = _new_run(db, rule_set)
        created = _upsert(db, rule_set, run)
        finding_id = created.finding_id
        # 先升级到 escalated，让 CAS 的期望集合是单值
        lc.transition_finding(
            db,
            tenant_id=tenant_id,
            finding_id=finding_id,
            target_status="escalated",
            reason_code="escalation_requested",
        )
        db.commit()

    # ① 顺序两显式 session：两个调用方都"看到" escalated，第二个必然输（确定性）
    session_a = session_for(tenant_id)
    session_b = session_for(tenant_id)
    try:
        assert (
            lc.transition_finding(
                session_a,
                tenant_id=tenant_id,
                finding_id=finding_id,
                target_status="waived",
                reason_code="waiver_granted",
                expected_statuses=("escalated",),
            )
            == "waiver_granted"
        )
        session_a.commit()
        with pytest.raises(lc.ConcurrentStateChange) as err:
            lc.transition_finding(
                session_b,
                tenant_id=tenant_id,
                finding_id=finding_id,
                target_status="waived",
                reason_code="waiver_granted",
                expected_statuses=("escalated",),
            )
        assert err.value.code == "already_transitioned"
        assert err.value.current_status == "waived"
        session_b.rollback()
    finally:
        session_a.close()
        session_b.close()

    # ② 线程版补充（两个线程同时处置同一 open finding）
    with session_for(tenant_id) as db:
        rule_set = db.get(RuleSet, rule_set_id)
        run2 = _new_run(db, rule_set)
        target = _upsert(db, rule_set, run2)
        target_id = target.finding_id
        db.commit()
    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        session = session_for(tenant_id)
        try:
            barrier.wait(timeout=10)
            lc.resolve_finding(
                session,
                tenant_id=tenant_id,
                finding_id=target_id,
                action="manual_ast_patch",
                rationale=RationaleSpec(summary="并发处置：谁先到谁生效，另一个必须失败"),
                resolver_type="llm",
                resolver_id="llm:critic-v2",
            )
            session.commit()
            with lock:
                outcomes.append("ok")
        except BaseException as exc:  # noqa: BLE001 - 并发用例需要记录任何异常
            session.rollback()
            with lock:
                errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads), "并发用例线程未在 30s 内结束"
    assert outcomes == ["ok"], f"必须恰好一个赢家，实际成功 {outcomes}，失败 {errors}"
    assert len(errors) == 1 and isinstance(errors[0], lc.LifecycleError), errors

    with session_for(tenant_id) as db:
        resolutions = db.execute(
            select(func.count()).where(
                FindingResolution.finding_id == target_id,
                FindingResolution.action == "manual_ast_patch",
            )
        ).scalar_one()
        assert resolutions == 1
        assert _finding_row(db, target_id).status == "human_resolved"


# ============================================================================
# 14. 并发发布：只有一个赢家（C3）
# ============================================================================


def test_publish_concurrency_single_winner(world: World) -> None:
    tenant_id = world.tenant_a
    with session_for(tenant_id) as db:
        rule_set = new_rule_set(db, tenant_id, prefix="publish-conc")
        identity = make_identity(db, rule_set)
        revision = make_revision(db, rule_set, identity)
        run = _new_run(db, rule_set, target="ready_to_publish")
        lc.mark_ready_to_publish(db, tenant_id=tenant_id, run_id=run.id, rule_set_id=rule_set.id)
        version = lc.create_draft_version(
            db, tenant_id=tenant_id, rule_set_id=rule_set.id, publish_run_id=run.id
        )
        lc.add_version_item(db, tenant_id=tenant_id, version_id=version.id, rule_revision_id=revision.id)
        lc.refresh_version_content_hash(db, tenant_id=tenant_id, version_id=version.id)
        version_id = version.id
        rule_set_id = rule_set.id
        db.commit()

    # ① 顺序两显式 session：第二个必然输（确定性）
    session_a = session_for(tenant_id)
    session_b = session_for(tenant_id)
    try:
        lc.publish_version(session_a, tenant_id=tenant_id, version_id=version_id)
        session_a.commit()
        with pytest.raises(lc.LifecycleError) as err:
            lc.publish_version(session_b, tenant_id=tenant_id, version_id=version_id)
        assert isinstance(err.value, lc.IllegalStateTransition)
        assert err.value.code == "version_not_draft"
        session_b.rollback()
    finally:
        session_a.close()
        session_b.close()

    with session_for(tenant_id) as db:
        assert db.get(RuleSetVersion, version_id).status == "published"
        assert (
            db.execute(
                select(func.count()).where(
                    RuleSetVersion.rule_set_id == rule_set_id, RuleSetVersion.status == "published"
                )
            ).scalar_one()
            == 1
        )
        # 已有"新鲜"的 publishing 版本 → 拒绝并发发布
        other_set = new_rule_set(db, tenant_id, prefix="publish-conc-2")
        other_identity = make_identity(db, other_set)
        other_revision = make_revision(db, other_set, other_identity)
        inflight = lc.create_draft_version(db, tenant_id=tenant_id, rule_set_id=other_set.id)
        lc.add_version_item(
            db, tenant_id=tenant_id, version_id=inflight.id, rule_revision_id=other_revision.id
        )
        lc.refresh_version_content_hash(db, tenant_id=tenant_id, version_id=inflight.id)
        lc.transition_version(
            db,
            tenant_id=tenant_id,
            version_id=inflight.id,
            target_status="publishing",
            reason_code="publish_started",
        )
        blocked = lc.create_draft_version(db, tenant_id=tenant_id, rule_set_id=other_set.id)
        lc.add_version_item(
            db, tenant_id=tenant_id, version_id=blocked.id, rule_revision_id=other_revision.id
        )
        lc.refresh_version_content_hash(db, tenant_id=tenant_id, version_id=blocked.id)
        with pytest.raises(lc.ConcurrentStateChange) as err2:
            lc.publish_version(db, tenant_id=tenant_id, version_id=blocked.id)
        assert err2.value.code == "another_publish_in_progress"

        # 卡死回收：把 inflight 的 updated_at 改老 → 新发布不再被它拦住
        db.execute(
            update(RuleSetVersion)
            .where(RuleSetVersion.id == inflight.id)
            .values(updated_at=utcnow() - timedelta(hours=2))
        )
        db.flush()
        recovered = lc.reconcile_stale_publishing_versions(db, tenant_id=tenant_id, stale_minutes=30)
        assert recovered == 1
        assert db.get(RuleSetVersion, inflight.id).status == "failed"
        db.commit()

    # ② 线程版补充：同一 draft 版本并发发布
    with session_for(tenant_id) as db:
        rule_set2 = new_rule_set(db, tenant_id, prefix="publish-conc-3")
        identity2 = make_identity(db, rule_set2)
        revision2 = make_revision(db, rule_set2, identity2)
        draft = lc.create_draft_version(db, tenant_id=tenant_id, rule_set_id=rule_set2.id)
        lc.add_version_item(db, tenant_id=tenant_id, version_id=draft.id, rule_revision_id=revision2.id)
        lc.refresh_version_content_hash(db, tenant_id=tenant_id, version_id=draft.id)
        draft_id = draft.id
        rule_set2_id = rule_set2.id
        db.commit()

    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def publisher() -> None:
        session = session_for(tenant_id)
        try:
            barrier.wait(timeout=10)
            lc.publish_version(session, tenant_id=tenant_id, version_id=draft_id)
            session.commit()
            with lock:
                outcomes.append("ok")
        except BaseException as exc:  # noqa: BLE001
            session.rollback()
            with lock:
                errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=publisher, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads), "并发发布线程未在 30s 内结束"
    assert len(outcomes) == 1, f"必须恰好一个发布成功，成功 {outcomes}，失败 {errors}"
    assert len(errors) == 1 and isinstance(errors[0], lc.LifecycleError), errors

    with session_for(tenant_id) as db:
        published = db.execute(
            select(func.count()).where(
                RuleSetVersion.rule_set_id == rule_set2_id, RuleSetVersion.status == "published"
            )
        ).scalar_one()
        assert published == 1
        assert db.get(RuleSetVersion, draft_id).status == "published"


# ============================================================================
# 15. upsert_finding 四个动作（C2）
# ============================================================================


def test_upsert_finding_four_actions_and_evidence(world: World, actor_user: uuid.UUID) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="upsert")
        run1 = _new_run(db, rule_set)
        fingerprint = compute_finding_fingerprint(
            finding_type="conflict",
            reason_code="boundary_overlap",
            target_kind="candidate",
            target_ref=digest("target-x"),
        )
        evidence = [{"kind": "conflict_pair", "ref": {"text_sha256": digest("pair-1")}}]
        created = _upsert(
            db, rule_set, run1, target_ref=digest("target-x"), fingerprint=fingerprint, evidence=evidence
        )
        assert created.action == "create" and created.status == "open" and created.reopened is False

        # 再检出（仍 open）→ touch，证据继续累积
        run2 = _new_run(db, rule_set)
        touched = _upsert(
            db,
            rule_set,
            run2,
            target_ref=digest("target-x"),
            fingerprint=fingerprint,
            evidence=evidence + [{"kind": "source_span", "ref": {"text_sha256": digest("span-2")}}],
        )
        assert touched.action == "touch" and touched.finding_id == created.finding_id
        assert touched.reopen_count == 0
        row = _finding_row(db, created.finding_id)
        assert row.run_id == run2.id and row.first_seen_run_id == run1.id
        assert len(row.evidence) == 2
        db.commit()

        # 处置掉 → 再检出 → reopen
        lc.resolve_finding(
            db,
            tenant_id=tenant_id,
            finding_id=created.finding_id,
            action="accept_auto_fix",
            rationale=RationaleSpec(summary="自动修复已覆盖该冲突的全部边界"),
            resolver_type="llm",
            resolver_id="llm:critic-v2",
        )
        db.commit()
        run3 = _new_run(db, rule_set)
        reopened = _upsert(
            db, rule_set, run3, target_ref=digest("target-x"), fingerprint=fingerprint, evidence=evidence
        )
        assert reopened.action == "reopen" and reopened.reopened is True
        assert reopened.reopen_count == 1
        row = _finding_row(db, created.finding_id)
        assert row.status == "open" and row.resolved_at is None
        assert row.first_seen_run_id == run1.id
        db.commit()

        # 豁免后仍有效 → waiver_applies（只更 run_id/last_seen_at）
        lc.waive_finding(
            db,
            tenant_id=tenant_id,
            finding_id=created.finding_id,
            rationale=RationaleSpec(summary="业务确认该问题可在过渡期豁免"),
            applicability=ApplicabilitySpec(
                scope="finding_type",
                rule_set_id=rule_set.id,
                finding_type="conflict",
                expires_at=utcnow() + timedelta(days=3),
            ),
            resolver_type="human",
            resolver_id="ops-6",
            actor_user_id=actor_user,
        )
        db.commit()
        run4 = _new_run(db, rule_set)
        applies = _upsert(db, rule_set, run4, target_ref=digest("target-x"), fingerprint=fingerprint)
        assert applies.action == "waiver_applies"
        assert applies.waiver_resolution_id is not None
        assert _finding_row(db, created.finding_id).status == "waived"

        # 豁免失效（把 expires_at 改成过去）→ 视为 reopen，原因码 waiver_expired
        db.execute(
            update(FindingResolution)
            .where(FindingResolution.id == applies.waiver_resolution_id)
            .values(
                applicability={
                    "scope": "finding_type",
                    "rule_set_id": str(rule_set.id),
                    "finding_type": "conflict",
                    "expires_at": (utcnow() - timedelta(days=1)).isoformat(),
                }
            )
        )
        db.flush()
        run5 = _new_run(db, rule_set)
        expired = _upsert(db, rule_set, run5, target_ref=digest("target-x"), fingerprint=fingerprint)
        assert expired.action == "reopen" and expired.reopened is True
        assert _finding_row(db, created.finding_id).status == "open"
        # 会话是 autoflush=False（backend/app/database.py）：审计行还在事务里，需显式 flush
        db.flush()
        audit = (
            db.execute(
                select(AuditLog).where(
                    AuditLog.action == lc.AUDIT_FINDING_REOPENED,
                    AuditLog.target_id == created.finding_id,
                )
            )
            .scalars()
            .all()
        )
        assert any(
            row.metadata_json.get("reason_code") == "waiver_expired" for row in audit
        ), [
            (row.metadata_json.get("status_from"), row.metadata_json.get("reason_code"))
            for row in audit
        ]
        db.rollback()


# ============================================================================
# 16. 同指纹并发上报（C2）
# ============================================================================


def test_upsert_finding_concurrent_same_fingerprint(world: World) -> None:
    tenant_id = world.tenant_a
    with session_for(tenant_id) as db:
        rule_set = new_rule_set(db, tenant_id, prefix="upsert-conc")
        run = _new_run(db, rule_set)
        rule_set_id = rule_set.id
        run_id = run.id
        db.commit()

    fingerprint = compute_finding_fingerprint(
        finding_type="duplicate", reason_code="redundant", target_kind="rule", target_ref="rule.dup-1"
    )
    incoming = FindingSnapshot(
        fingerprint=fingerprint,
        finding_type="duplicate",
        reason_code="redundant",
        target_kind="rule",
        target_ref="rule.dup-1",
        run_id=run_id,
        rule_set_id=rule_set_id,
        severity="warning",
        blocking=False,
    )

    # ① 顺序两 session：第二个命中 ON CONFLICT DO NOTHING → touch
    first = session_for(tenant_id)
    second = session_for(tenant_id)
    try:
        result_a = lc.upsert_finding(first, tenant_id=tenant_id, incoming=incoming)
        first.commit()
        result_b = lc.upsert_finding(second, tenant_id=tenant_id, incoming=incoming)
        second.commit()
    finally:
        first.close()
        second.close()
    assert result_a.action == "create"
    assert result_b.action == "touch" and result_b.finding_id == result_a.finding_id

    # ② 线程版补充：两个线程同时插同一指纹，结果集合必然是 {create, touch} 且只有一行
    incoming2 = FindingSnapshot(
        fingerprint=compute_finding_fingerprint(
            finding_type="duplicate", reason_code="redundant", target_kind="rule", target_ref="rule.dup-2"
        ),
        finding_type="duplicate",
        reason_code="redundant",
        target_kind="rule",
        target_ref="rule.dup-2",
        run_id=run_id,
        rule_set_id=rule_set_id,
    )
    barrier = threading.Barrier(2)
    actions: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def upsert_worker() -> None:
        session = session_for(tenant_id)
        try:
            barrier.wait(timeout=10)
            result = lc.upsert_finding(session, tenant_id=tenant_id, incoming=incoming2)
            session.commit()
            with lock:
                actions.append(result.action)
        except BaseException as exc:  # noqa: BLE001
            session.rollback()
            with lock:
                errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=upsert_worker, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not any(thread.is_alive() for thread in threads), "并发 upsert 线程未在 30s 内结束"
    assert not errors, errors
    assert sorted(actions) == ["create", "touch"], actions

    with session_for(tenant_id) as db:
        assert (
            db.execute(
                select(func.count()).where(
                    RuleFinding.rule_set_id == rule_set_id,
                    RuleFinding.fingerprint == incoming2.fingerprint,
                )
            ).scalar_one()
            == 1
        )


# ============================================================================
# 17. reopen 把 ready_to_publish 的 run 退回 resolving（D2，C2）
# ============================================================================


def test_upsert_reopen_demotes_ready_run(world: World) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="demote")
        run = _new_run(db, rule_set)
        created = _upsert(db, rule_set, run, blocking=True, severity="error")
        target_ref = _finding_row(db, created.finding_id).target_ref
        fingerprint = _finding_row(db, created.finding_id).fingerprint
        # 先解决掉阻塞项，让 run 真的能进 ready_to_publish
        lc.resolve_finding(
            db,
            tenant_id=tenant_id,
            finding_id=created.finding_id,
            action="manual_ast_patch",
            rationale=RationaleSpec(summary="修复后重新校验，暂时没有阻塞项"),
            resolver_type="llm",
            resolver_id="llm:critic-v2",
        )
        lc.mark_ready_to_publish(db, tenant_id=tenant_id, run_id=run.id, rule_set_id=rule_set.id)
        db.commit()
        assert db.get(RuleCompilationRun, run.id).status == "ready_to_publish"

        # 同一 blocking 问题在新运行里再次出现 → reopen + run 退回 resolving
        run2 = _new_run(db, rule_set)
        reopened = _upsert(db, rule_set, run2, target_ref=target_ref, fingerprint=fingerprint)
        assert reopened.action == "reopen"
        assert reopened.run_demoted is True
        db.commit()
        assert db.get(RuleCompilationRun, run.id).status == "resolving"
        demoted = (
            db.execute(
                select(AuditLog).where(
                    AuditLog.action == lc.AUDIT_RUN_DEMOTED, AuditLog.target_id == run.id
                )
            )
            .scalars()
            .all()
        )
        assert len(demoted) == 1
        assert demoted[0].metadata_json["reason_code"] == "ready_invalidated_by_open_blocking_finding"

        # 非 blocking 的 reopen 不降级（换一个规则集，避免上面那条 blocking 干扰门禁）
        soft_set = new_rule_set(db, world.tenant_a, prefix="demote-soft")
        run3 = _new_run(db, soft_set)
        soft = _upsert(db, soft_set, run3, blocking=False, severity="warning", target_ref=digest("soft"))
        lc.resolve_finding(
            db,
            tenant_id=tenant_id,
            finding_id=soft.finding_id,
            action="edit_source",
            rationale=RationaleSpec(summary="来源材料已修正，问题关闭"),
            resolver_type="llm",
            resolver_id="llm:critic-v2",
        )
        lc.mark_ready_to_publish(db, tenant_id=tenant_id, run_id=run3.id, rule_set_id=soft_set.id)
        db.commit()
        run4 = _new_run(db, soft_set)
        soft_reopen = _upsert(
            db,
            soft_set,
            run4,
            blocking=False,
            severity="warning",
            target_ref=digest("soft"),
            fingerprint=_finding_row(db, soft.finding_id).fingerprint,
        )
        assert soft_reopen.action == "reopen" and soft_reopen.run_demoted is False
        assert db.get(RuleCompilationRun, run3.id).status == "ready_to_publish"
        db.rollback()


# ============================================================================
# 18. 审计：必须写的动作 + 无正文泄漏（C3）
# ============================================================================


def test_audit_written_and_no_payload_leak(world: World, actor_user: uuid.UUID) -> None:
    secret = "绝密正文：这条规则把发票金额和合同金额做了错误的边界比较"
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="audit")
        identity = make_identity(db, rule_set)
        revision = make_revision(db, rule_set, identity, ast=sample_ast(statement=secret))
        run = _new_run(db, rule_set)

        resolved = _upsert(db, rule_set, run, target_ref=digest("audit-resolve"))
        lc.resolve_finding(
            db,
            tenant_id=tenant_id,
            finding_id=resolved.finding_id,
            action="provide_term",
            rationale=RationaleSpec(summary=secret),
            resolver_type="human",
            resolver_id="ops-7",
            actor_user_id=actor_user,
            patch={"term": "价税合计"},
        )
        lc.undo_resolution(
            db,
            tenant_id=tenant_id,
            finding_id=resolved.finding_id,
            resolution_id=None,
            resolver_type="human",
            resolver_id="ops-7",
            actor_user_id=actor_user,
        )

        waived = _upsert(db, rule_set, run, target_ref=digest("audit-waive"))
        lc.waive_finding(
            db,
            tenant_id=tenant_id,
            finding_id=waived.finding_id,
            rationale=RationaleSpec(summary=secret),
            applicability=ApplicabilitySpec(
                scope="finding",
                rule_set_id=rule_set.id,
                target_kind="candidate",
                target_refs=[_finding_row(db, waived.finding_id).target_ref],
                expires_at=utcnow() + timedelta(days=1),
            ),
            resolver_type="human",
            resolver_id="ops-7",
            actor_user_id=actor_user,
        )
        lc.revoke_waiver(
            db,
            tenant_id=tenant_id,
            finding_id=waived.finding_id,
            resolver_type="human",
            resolver_id="ops-7",
            actor_user_id=actor_user,
        )

        # 版本：draft → failed 与 stats mismatch
        version = lc.create_draft_version(db, tenant_id=tenant_id, rule_set_id=rule_set.id)
        lc.add_version_item(db, tenant_id=tenant_id, version_id=version.id, rule_revision_id=revision.id)
        lc.refresh_version_content_hash(db, tenant_id=tenant_id, version_id=version.id)
        lc.recompute_version_stats(db, version.id, tenant_id=tenant_id, claimed={"item_total": 99})
        lc.mark_version_failed(
            db,
            tenant_id=tenant_id,
            version_id=version.id,
            reason_code="publish_precheck_failed",
            error="预检失败",
        )
        db.commit()

        rows = (
            db.execute(
                select(AuditLog).where(
                    AuditLog.tenant_id == tenant_id, AuditLog.action.like("rule_lifecycle.%")
                )
            )
            .scalars()
            .all()
        )
        actions = {row.action for row in rows}
        assert {
            lc.AUDIT_FINDING_RESOLVED,
            lc.AUDIT_FINDING_WAIVED,
            lc.AUDIT_FINDING_WAIVER_REVOKED,
            lc.AUDIT_RESOLUTION_UNDONE,
            lc.AUDIT_VERSION_FAILED,
            lc.AUDIT_STATS_MISMATCH,
        } <= actions, sorted(actions)

        for row in rows:
            metadata = row.metadata_json or {}
            assert set(metadata) <= lc.AUDIT_METADATA_KEYS, (row.action, sorted(metadata))
            blob = json.dumps(metadata, ensure_ascii=False)
            assert secret not in blob, row.action
            assert "generated_at" not in blob, row.action  # impact_snapshot 全文绝不入审计
            for key, value in metadata.items():
                if isinstance(value, str):
                    assert len(value) <= 64, (row.action, key)
        waived_audit = [row for row in rows if row.action == lc.AUDIT_FINDING_WAIVED][0]
        assert len(waived_audit.metadata_json["rationale_sha256"]) == 64
        assert len(waived_audit.metadata_json["impact_snapshot_sha256"]) == 64


# ============================================================================
# 19. run 统计重算：不信任客户端计数（C3）
# ============================================================================


def test_recompute_run_stats_ignores_client_counts(world: World) -> None:
    secret = "客户端塞进来的正文不该落库"
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="stats")
        run = _new_run(db, rule_set)
        candidate1 = make_candidate(db, rule_set, run, candidate_no=1)
        lc.transition_candidate(
            db, tenant_id=tenant_id, candidate_id=candidate1.id, target_status="validating"
        )
        lc.transition_candidate(
            db,
            tenant_id=tenant_id,
            candidate_id=candidate1.id,
            target_status="accepted",
            reason_code="candidate_validated",
        )
        make_candidate(db, rule_set, run, candidate_no=2)
        first = _upsert(db, rule_set, run, blocking=True)
        _upsert(db, rule_set, run, target_ref=digest("stats-2"), blocking=False)
        lc.resolve_finding(
            db,
            tenant_id=tenant_id,
            finding_id=first.finding_id,
            action="reject",
            rationale=RationaleSpec(summary="确认误报，无需处理"),
            resolver_type="llm",
            resolver_id="llm:critic-v2",
        )

        result = lc.recompute_run_stats(
            db,
            run.id,
            tenant_id=tenant_id,
            claimed={
                "candidate_total": 999,
                "finding_total": 0,
                "Not A Valid Key": 1,  # 非法键 → clean_counts 丢弃
                "note": secret,  # 文本值 → 丢弃（原始 claimed 绝不落库）
            },
        )
        assert result.persisted is True
        assert set(result.counts) == set(lc.RUN_STATS_KEYS)
        assert result.counts["candidate_total"] == 2
        assert result.counts["candidate_accepted"] == 1
        assert result.counts["candidate_parsed"] == 1
        assert result.counts["finding_total"] == 2
        assert result.counts["finding_open"] == 1
        assert result.counts["finding_rejected"] == 1
        assert result.counts["finding_blocking_total"] == 1
        assert result.counts["finding_blocking_open"] == 0  # 唯一 blocking 的已被 reject
        assert result.counts["resolution_total"] == 1
        assert result.counts["resolution_llm"] == 1
        assert set(result.mismatches) == {"candidate_total", "finding_total"}
        assert result.counts["client_count_mismatch"] == 2
        db.commit()

        stored = db.execute(
            select(RuleCompilationRun.stats).where(RuleCompilationRun.id == run.id)
        ).scalar_one()
        assert stored["candidate_total"] == 2  # 整字典覆盖，客户端 999 不落库
        blob = json.dumps(stored, ensure_ascii=False)
        assert secret not in blob and "999" not in blob
        assert stored["client_count_mismatch"] == 2

        mismatch_audits = (
            db.execute(
                select(AuditLog).where(
                    AuditLog.action == lc.AUDIT_STATS_MISMATCH, AuditLog.target_id == run.id
                )
            )
            .scalars()
            .all()
        )
        assert len(mismatch_audits) == 1
        metadata = mismatch_audits[0].metadata_json
        assert metadata["client_count_mismatch_keys"] == ["candidate_total", "finding_total"]
        assert metadata["counts"]["computed_candidate_total"] == 2
        assert metadata["counts"]["claimed_candidate_total"] == 999

        # persist=False：只算不写
        result2 = lc.recompute_run_stats(db, run.id, tenant_id=tenant_id, persist=False)
        assert result2.persisted is False and result2.counts["candidate_total"] == 2

        # 合法形态但不在词表里的键：按 0 比对暴露出来（客户端用了我们没有的口径）
        unmapped = lc.recompute_run_stats(
            db, run.id, tenant_id=tenant_id, persist=False, claimed={"unmapped_metric": 1}
        )
        assert unmapped.mismatches == {"unmapped_metric": (0, 1)}


# ============================================================================
# 20. 版本统计：published 拒绝持久化（C3）
# ============================================================================


def test_recompute_version_stats_refuses_published_persist(world: World) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="vstats")
        identity = make_identity(db, rule_set)
        revision = make_revision(db, rule_set, identity)
        group = make_group_revision(db, rule_set, logic="all")
        make_group_item(db, rule_set, group, revision)
        run = _new_run(db, rule_set, target="ready_to_publish")
        lc.mark_ready_to_publish(db, tenant_id=tenant_id, run_id=run.id, rule_set_id=rule_set.id)
        version = lc.create_draft_version(
            db, tenant_id=tenant_id, rule_set_id=rule_set.id, publish_run_id=run.id
        )
        lc.add_version_item(db, tenant_id=tenant_id, version_id=version.id, rule_revision_id=revision.id)
        lc.add_version_item(
            db, tenant_id=tenant_id, version_id=version.id, rule_group_revision_id=group.id, enabled=False
        )
        expected_hash = lc.refresh_version_content_hash(db, tenant_id=tenant_id, version_id=version.id)

        draft_result = lc.recompute_version_stats(
            db, version.id, tenant_id=tenant_id, claimed={"item_total": 5}
        )
        assert draft_result.persisted is True
        assert draft_result.counts["item_total"] == 2
        assert draft_result.counts["item_rule"] == 1
        assert draft_result.counts["item_group"] == 1
        assert draft_result.counts["item_enabled"] == 1
        assert draft_result.counts["item_disabled"] == 1
        assert draft_result.counts["client_count_mismatch"] == 1
        assert draft_result.matches_stored is True
        assert draft_result.content_hash_computed == expected_hash

        lc.publish_version(db, tenant_id=tenant_id, version_id=version.id)
        db.commit()

        stats_before = db.execute(
            select(RuleSetVersion.stats).where(RuleSetVersion.id == version.id)
        ).scalar_one()
        published_result = lc.recompute_version_stats(db, version.id, tenant_id=tenant_id)
        assert published_result.persisted is False
        assert published_result.counts["item_total"] == 2
        assert published_result.matches_stored is True
        db.commit()
        assert (
            db.execute(select(RuleSetVersion.stats).where(RuleSetVersion.id == version.id)).scalar_one()
            == stats_before
        ), "published 版本的 stats 不得被重算改写"

        # 哈希不符也能被发现（draft）
        draft2 = lc.create_draft_version(
            db, tenant_id=tenant_id, rule_set_id=rule_set.id, content_hash="b" * 64
        )
        lc.add_version_item(db, tenant_id=tenant_id, version_id=draft2.id, rule_revision_id=revision.id)
        mismatch = lc.recompute_version_stats(db, draft2.id, tenant_id=tenant_id, persist=False)
        assert mismatch.matches_stored is False
        assert mismatch.content_hash_computed != "b" * 64
        db.rollback()


# ============================================================================
# 21. 跨租户一律 not found（C1/C2/C3）
# ============================================================================


def test_cross_tenant_entity_not_found(world: World) -> None:
    with session_for(world.tenant_b) as db_b:
        assert lc.effective_waiver(db_b, tenant_id=world.tenant_b, finding_id=uuid.uuid4()) is None

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="tenant-a")
        identity = make_identity(db, rule_set)
        revision = make_revision(db, rule_set, identity)
        run = _new_run(db, rule_set)
        created = _upsert(db, rule_set, run)
        version = lc.create_draft_version(db, tenant_id=world.tenant_a, rule_set_id=rule_set.id)
        lc.add_version_item(
            db, tenant_id=world.tenant_a, version_id=version.id, rule_revision_id=revision.id
        )
        lc.refresh_version_content_hash(db, tenant_id=world.tenant_a, version_id=version.id)
        db.commit()
        ids = {
            "rule_set": rule_set.id,
            "run": run.id,
            "finding": created.finding_id,
            "version": version.id,
        }

    with session_for(world.tenant_b) as db_b:
        with pytest.raises(lc.LifecycleEntityNotFound) as err:
            lc.transition_run(
                db_b,
                tenant_id=world.tenant_b,
                run_id=ids["run"],
                target_status="parsing",
                reason_code="run_started",
            )
        assert "不存在" in str(err.value)
        with pytest.raises(lc.LifecycleEntityNotFound):
            lc.transition_finding(
                db_b, tenant_id=world.tenant_b, finding_id=ids["finding"], target_status="escalated"
            )
        with pytest.raises(lc.LifecycleEntityNotFound):
            lc.resolve_finding(
                db_b,
                tenant_id=world.tenant_b,
                finding_id=ids["finding"],
                action="reject",
                rationale=RationaleSpec(summary="跨租户访问必须失败"),
                resolver_type="llm",
                resolver_id="llm:critic-v2",
            )
        with pytest.raises(lc.LifecycleEntityNotFound):
            lc.waive_finding(
                db_b,
                tenant_id=world.tenant_b,
                finding_id=ids["finding"],
                rationale=RationaleSpec(summary="跨租户访问必须一律报实体不存在，不能泄露存在性"),
                applicability=ApplicabilitySpec(
                    scope="finding_type",
                    rule_set_id=ids["rule_set"],
                    finding_type="conflict",
                    expires_at=utcnow() + timedelta(days=1),
                ),
                resolver_type="llm",
                resolver_id="llm:critic-v2",
            )
        with pytest.raises(lc.LifecycleEntityNotFound):
            lc.publish_version(db_b, tenant_id=world.tenant_b, version_id=ids["version"])
        with pytest.raises(lc.LifecycleEntityNotFound):
            lc.refresh_version_content_hash(db_b, tenant_id=world.tenant_b, version_id=ids["version"])
        with pytest.raises(lc.LifecycleEntityNotFound):
            lc.create_draft_version(db_b, tenant_id=world.tenant_b, rule_set_id=ids["rule_set"])
        with pytest.raises(lc.LifecycleEntityNotFound):
            lc.recompute_run_stats(db_b, ids["run"], tenant_id=world.tenant_b, persist=False)
        with pytest.raises(lc.LifecycleEntityNotFound):
            lc.recompute_version_stats(db_b, ids["version"], tenant_id=world.tenant_b, persist=False)
        with pytest.raises(lc.LifecycleEntityNotFound):
            lc.upsert_finding(
                db_b,
                tenant_id=world.tenant_b,
                incoming=FindingUpsertInput(
                    rule_set_id=ids["rule_set"],
                    run_id=ids["run"],
                    finding_type="conflict",
                    reason_code="boundary_overlap",
                    target_kind="candidate",
                    target_ref="x",
                ),
            )
        assert (
            lc.evaluate_publish_gate(
                db_b, tenant_id=world.tenant_b, rule_set_id=ids["rule_set"], scope="rule_set_only"
            ).counts_by_status
            == {}
        )


# ============================================================================
# 22. 入参契约用词表校验（C1）
# ============================================================================


def test_schema_validators_use_vocabulary() -> None:
    from pydantic import ValidationError

    assert set(APPLICABILITY_SCOPES) == {"finding", "finding_type", "target", "rule_set"}

    for finding_type in FINDING_TYPES:
        FindingUpsertInput(
            rule_set_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            finding_type=finding_type,
            reason_code="boundary_overlap",
            target_kind="candidate",
            target_ref="x",
        )
    for target_kind in FINDING_TARGET_KINDS:
        FindingUpsertInput(
            rule_set_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            finding_type="conflict",
            reason_code="boundary_overlap",
            target_kind=target_kind,
            target_ref="x",
        )
    with pytest.raises(ValueError):
        FindingUpsertInput(
            rule_set_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            finding_type="not_a_type",
            reason_code="boundary_overlap",
            target_kind="candidate",
            target_ref="x",
        )
    with pytest.raises(ValueError):
        FindingUpsertInput(
            rule_set_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            finding_type="conflict",
            reason_code="boundary_overlap",
            target_kind="unknown_kind",
            target_ref="x",
        )
    # 额外字段直接失败（extra=forbid）：正文没有"顺路"进来的口子
    with pytest.raises(ValidationError):
        FindingUpsertInput(
            rule_set_id=uuid.uuid4(),
            run_id=uuid.uuid4(),
            finding_type="conflict",
            reason_code="boundary_overlap",
            target_kind="candidate",
            target_ref="x",
            canonical_ast={"statement": "正文不该走这条路"},
        )
    with pytest.raises(ValueError):
        ApplicabilitySpec(scope="everything", rule_set_id=uuid.uuid4())
    with pytest.raises(ValueError):
        ApplicabilitySpec(scope="rule_set", rule_set_id=uuid.uuid4())  # 缺 expires_at
    with pytest.raises(ValueError):
        WaiverRequest(
            finding_id=uuid.uuid4(),
            rationale={"summary": "足够长的理由说明文本"},
            applicability={
                "scope": "rule_set",
                "rule_set_id": uuid.uuid4(),
                "expires_at": utcnow().isoformat(),
            },
            resolver_type="robot",
            resolver_id="x",
        )
    with pytest.raises(ValueError):
        ResolutionRequest(
            finding_id=uuid.uuid4(),
            action="waive",  # waive 走 waive_finding，不在处置动作里
            rationale={"summary": "足够长的理由说明文本"},
            resolver_type="llm",
            resolver_id="llm:critic-v2",
        )
    with pytest.raises(ValueError):
        UndoResolutionRequest(finding_id=uuid.uuid4(), resolver_type="human", resolver_id="ops-1")
    with pytest.raises(ValueError):
        RunStatsClaim(run_id=uuid.uuid4(), claimed={"notes": "正文"})
    assert len(lc.RUN_STATS_KEYS) == len(set(lc.RUN_STATS_KEYS))


# ============================================================================
# 23. 门禁不可被关闭（审查阻塞项 1）
# ============================================================================


def test_publish_gate_cannot_be_skipped(world: World) -> None:
    from app.models.rule_lifecycle_guards import rule_lifecycle_maintenance

    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="gate-noskip")
        run = _new_run(db, rule_set)
        _upsert(db, rule_set, run)  # 一条 open blocking Finding
        identity = make_identity(db, rule_set)
        revision = make_revision(db, rule_set, identity)
        version = lc.create_draft_version(
            db, tenant_id=tenant_id, rule_set_id=rule_set.id, publish_run_id=run.id
        )
        lc.add_version_item(
            db, tenant_id=tenant_id, version_id=version.id, rule_revision_id=revision.id
        )
        lc.refresh_version_content_hash(db, tenant_id=tenant_id, version_id=version.id)

        # ① 没有 "skip" 这种 scope（即使同时申请免门禁也不放行非法 scope）
        with pytest.raises(lc.LifecycleValidationError) as err:
            lc.publish_version(db, tenant_id=tenant_id, version_id=version.id, gate_scope="skip")
        assert err.value.code == "gate_scope_invalid"
        with pytest.raises(lc.LifecycleValidationError) as err_skip:
            lc.publish_version(
                db,
                tenant_id=tenant_id,
                version_id=version.id,
                gate_scope="skip",
                allow_ungated_publish=True,
            )
        assert err_skip.value.code == "gate_scope_invalid"

        # ② 免门禁通道必须在维护上下文内
        with pytest.raises(lc.LifecycleValidationError) as err2:
            lc.publish_version(db, tenant_id=tenant_id, version_id=version.id, allow_ungated_publish=True)
        assert err2.value.code == "ungated_publish_requires_maintenance"

        # ③ 默认路径仍被门禁挡住，版本停在 draft
        with pytest.raises(lc.PublishGateBlocked):
            lc.publish_version(db, tenant_id=tenant_id, version_id=version.id)
        assert db.get(RuleSetVersion, version.id).status == "draft"

        # ④ 维护上下文内显式免门禁：放行 + 留痕
        with rule_lifecycle_maintenance(db):
            result = lc.publish_version(
                db, tenant_id=tenant_id, version_id=version.id, allow_ungated_publish=True
            )
        assert result.status == "published"
        db.commit()
        assert db.get(RuleSetVersion, version.id).status == "published"
        ungated = (
            db.execute(
                select(AuditLog).where(
                    AuditLog.action == lc.AUDIT_PUBLISH_UNGATED, AuditLog.target_id == version.id
                )
            )
            .scalars()
            .all()
        )
        assert len(ungated) == 1 and ungated[0].result == "ungated"


# ============================================================================
# 24. 影响快照由服务生成（审查阻塞项 2）
# ============================================================================


def test_waiver_impact_snapshot_is_service_owned(world: World, actor_user: uuid.UUID) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="waiver-snapshot")
        run = _new_run(db, rule_set)
        created = _upsert(db, rule_set, run, severity="error", blocking=True)
        target_ref = _finding_row(db, created.finding_id).target_ref
        kwargs = dict(
            tenant_id=tenant_id,
            finding_id=created.finding_id,
            rationale=RationaleSpec(summary="该冲突属于历史遗留编号规则，本期确认不影响执行"),
            applicability=ApplicabilitySpec(
                scope="finding",
                rule_set_id=rule_set.id,
                target_kind="candidate",
                target_refs=[target_ref],
                expires_at=utcnow() + timedelta(days=1),
            ),
            resolver_type="human",
            resolver_id="ops-11",
            actor_user_id=actor_user,
        )

        # 公开入参里没有 impact_snapshot：客户端传不进来
        with pytest.raises(TypeError):
            lc.waive_finding(db, impact_snapshot={"risk_level": "low"}, **kwargs)

        result = lc.waive_finding(db, _impact_snapshot_override={"risk_level": "low", "x": 1}, **kwargs)
        db.commit()
        snapshot = db.get(FindingResolution, result.resolution_id).impact_snapshot
        # 服务派生键一律不被客户端值改写
        assert snapshot["risk_level"] != "low"
        assert snapshot["risk_level"] in ("low", "medium", "high")
        assert "x" not in snapshot
        assert snapshot["finding"]["id"] == str(created.finding_id)
        assert snapshot["execution"]["publish_blocked_before"] is True
        # 私有测试钩子只登记摘要
        assert len(snapshot["_test_override_sha256"]) == 64


# ============================================================================
# 25. 部分索引回归（审查项 3）
# ============================================================================


def test_blocking_open_query_uses_partial_index(world: World) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="gate-index")
        run = _new_run(db, rule_set)
        _upsert(db, rule_set, run, blocking=True)
        _upsert(db, rule_set, run, target_ref=digest("idx-2"), blocking=False)
        db.commit()

        stmt = lc._blocking_open_statement(tenant_id=tenant_id, run_id=run.id)
        sql = str(stmt.compile(engine, compile_kwargs={"literal_binds": True}))
        assert "blocking = true" in sql.lower(), sql

        db.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(
            db.execute(text(f"EXPLAIN {sql}")).scalars().all()
        )
        assert "ix_rule_findings_open_blocking" in plan, plan
        db.rollback()


# ============================================================================
# 26. reason_code / correlation_id 是有界入口（审查项 4、5）
# ============================================================================


def test_reason_code_and_correlation_id_are_bounded(world: World) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="bounded")
        run = _new_run(db, rule_set)
        created = _upsert(db, rule_set, run)

        # 自由文本原因码：拒绝（不会进审计 / 不会进撤回理由）
        with pytest.raises(lc.LifecycleValidationError) as err:
            lc.resolve_finding(
                db,
                tenant_id=tenant_id,
                finding_id=created.finding_id,
                action="manual_ast_patch",
                rationale=RationaleSpec(summary="足够长的处置理由说明文本"),
                resolver_type="llm",
                resolver_id="llm:critic-v2",
                reason_code="人工确认：这条规则有问题！",
            )
        assert err.value.code in ("contract_invalid", "reason_code_invalid")
        # 拒绝发生在写库之前：Finding 仍是 open
        assert _finding_row(db, created.finding_id).status == "open"
        assert (
            db.execute(
                select(func.count()).where(FindingResolution.finding_id == created.finding_id)
            ).scalar_one()
            == 0
        )
        with pytest.raises(lc.LifecycleValidationError):
            lc.waive_finding(
                db,
                tenant_id=tenant_id,
                finding_id=created.finding_id,
                rationale=RationaleSpec(summary="足够长的豁免理由说明文本"),
                applicability=ApplicabilitySpec(
                    scope="finding_type",
                    rule_set_id=rule_set.id,
                    finding_type="conflict",
                    expires_at=utcnow() + timedelta(days=1),
                ),
                resolver_type="llm",
                resolver_id="llm:critic-v2",
                reason_code="x" * 60,
            )

        # Finding 上报的 reason_code 也会进审计（finding_reason_code）：形态受校验
        with pytest.raises(ValueError):
            FindingUpsertInput(
                rule_set_id=rule_set.id,
                run_id=run.id,
                finding_type="conflict",
                reason_code="人工确认：这条规则有问题！",
                target_kind="candidate",
                target_ref=digest("bad-reason"),
            )
        # upsert_finding 的重开原因码（写审计）同样受校验
        with pytest.raises(lc.LifecycleValidationError) as err_upsert:
            lc.upsert_finding(
                db,
                tenant_id=tenant_id,
                incoming=FindingUpsertInput(
                    rule_set_id=rule_set.id,
                    run_id=run.id,
                    finding_type="conflict",
                    reason_code="boundary_overlap",
                    target_kind="candidate",
                    target_ref=digest("bad-reason-2"),
                ),
                reason_code="人工确认：这条规则有问题！",
            )
        assert err_upsert.value.code == "reason_code_invalid"

        # correlation_id 超长：入口截断，CAS 之后不再因审计长度抛错
        long_correlation = "c" * 200
        assert (
            lc.transition_run(
                db,
                tenant_id=tenant_id,
                run_id=run.id,
                target_status="cancelled",
                reason_code="cancelled_by_request",
                correlation_id=long_correlation,
            )
            == "cancelled_by_request"
        )
        db.flush()
        audit = (
            db.execute(
                select(AuditLog).where(
                    AuditLog.action == lc.AUDIT_RUN_CANCELLED, AuditLog.target_id == run.id
                )
            )
            .scalars()
            .one()
        )
        assert len(audit.metadata_json["correlation_id"]) == 64
        assert db.get(RuleCompilationRun, run.id).status == "cancelled"
        db.rollback()


# ============================================================================
# 27. 审计键白名单与调用点一致（审查项 5 的守护测试）
# ============================================================================


def test_audit_metadata_keys_match_call_sites() -> None:
    """``AUDIT_METADATA_KEYS`` 必须与调用点写入的键**完全一致**。

    新增审计键时必须同步白名单——否则生产会在 CAS 之后抛 ``audit_key_not_allowed``，
    而这条测试会让问题在 CI 里就暴露。
    """

    import ast
    from pathlib import Path as _Path

    source = _Path(lc.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    used: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "id", None)
        if name == "_audit":
            field = "metadata"
        elif name == "_transition_entity":
            field = "audit_metadata"
        else:
            continue
        for keyword in node.keywords:
            if keyword.arg != field or not isinstance(keyword.value, ast.Dict):
                continue
            for key in keyword.value.keys:
                if isinstance(key, ast.Constant):
                    used.add(str(key.value))
    assert used, "没有解析到任何审计调用点（AST 解析失效？）"
    assert used == set(lc.AUDIT_METADATA_KEYS), {
        "used_not_allowed": sorted(used - set(lc.AUDIT_METADATA_KEYS)),
        "allowed_not_used": sorted(set(lc.AUDIT_METADATA_KEYS) - used),
    }


# ============================================================================
# 28. 候选降级优先用 candidate_id（审查项 6）
# ============================================================================


def test_undo_resolution_demotes_candidate_by_id(world: World) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="demote-candidate")
        run = _new_run(db, rule_set)
        candidate = make_candidate(db, rule_set, run, candidate_no=1)
        lc.transition_candidate(
            db, tenant_id=tenant_id, candidate_id=candidate.id, target_status="validating"
        )
        lc.transition_candidate(
            db,
            tenant_id=tenant_id,
            candidate_id=candidate.id,
            target_status="accepted",
            reason_code="candidate_validated",
        )
        # target_ref 故意不是指纹（旧实现靠指纹猜 → 会静默落空）
        created = _upsert(
            db,
            rule_set,
            run,
            candidate_id=candidate.id,
            target_ref=f"candidate:{candidate.id}",
        )
        assert _finding_row(db, created.finding_id).candidate_id == candidate.id

        lc.resolve_finding(
            db,
            tenant_id=tenant_id,
            finding_id=created.finding_id,
            action="manual_ast_patch",
            rationale=RationaleSpec(summary="人工打了补丁，但随后被判定需要重编译"),
            resolver_type="llm",
            resolver_id="llm:critic-v2",
        )
        result = lc.undo_resolution(
            db,
            tenant_id=tenant_id,
            finding_id=created.finding_id,
            resolver_type="llm",
            resolver_id="llm:critic-v2",
        )
        assert result.candidate_demoted is True
        db.commit()
        assert db.get(CandidateRuleRevision, candidate.id).status == "escalated"
        audits = (
            db.execute(
                select(AuditLog).where(
                    AuditLog.action == lc.AUDIT_CANDIDATE_DEMOTED,
                    AuditLog.target_id == candidate.id,
                )
            )
            .scalars()
            .all()
        )
        assert len(audits) == 1
        assert audits[0].metadata_json["reason_code"] == "resolution_undone"


def test_upsert_finding_validates_candidate_id(world: World) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="upsert-candidate")
        run = _new_run(db, rule_set)
        bogus = uuid.uuid4()

        with pytest.raises(lc.LifecycleEntityNotFound):
            _upsert(db, rule_set, run, candidate_id=bogus, target_ref=digest("bogus"))

        # 会话仍可用：没有延迟外键在 commit 时才炸（不毒化调用方事务）
        ok = _upsert(db, rule_set, run, target_ref=digest("ok-after-bogus"))
        assert ok.action == "create"
        db.commit()

        # 跨规则集的 candidate_id 也被拒绝
        other_set = new_rule_set(db, world.tenant_a, prefix="upsert-candidate-2")
        other_run = _new_run(db, other_set)
        other_candidate = make_candidate(db, other_set, other_run, candidate_no=1)
        with pytest.raises(lc.LifecycleValidationError) as err:
            _upsert(db, rule_set, run, candidate_id=other_candidate.id, target_ref=digest("cross"))
        assert err.value.code == "candidate_rule_set_mismatch"
        db.rollback()


# ============================================================================
# 29. expected_statuses 的审计必须写真实源状态（审查项 8）
# ============================================================================


def test_expected_statuses_audit_uses_observed_state(world: World) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="expected-statuses")
        run = _new_run(db, rule_set)
        created = _upsert(db, rule_set, run)
        finding_id = created.finding_id

        # 真实是 open、声明 ("open","auto_repairing")：放行且审计记 open（不是声明值）
        lc.transition_finding(
            db,
            tenant_id=tenant_id,
            finding_id=finding_id,
            target_status="verified_resolved",
            reason_code="verification_passed",
            expected_statuses=("open", "auto_repairing"),
        )
        db.flush()
        audit = (
            db.execute(
                select(AuditLog).where(
                    AuditLog.action == lc.AUDIT_FINDING_RESOLVED,
                    AuditLog.target_id == finding_id,
                )
            )
            .scalars()
            .one()
        )
        assert audit.metadata_json["status_from"] == "open"

        # 声明与实际不符 → 立刻并发冲突（不再写审计）
        with pytest.raises(lc.ConcurrentStateChange) as err:
            lc.transition_finding(
                db,
                tenant_id=tenant_id,
                finding_id=finding_id,
                target_status="waived",
                reason_code="waiver_granted",
                expected_statuses=("open", "auto_repairing"),
            )
        assert err.value.code == "cas_lost"
        assert err.value.current_status == "verified_resolved"
        db.flush()
        assert (
            db.execute(
                select(func.count()).where(
                    AuditLog.action == lc.AUDIT_FINDING_WAIVED,
                    AuditLog.target_id == finding_id,
                )
            ).scalar_one()
            == 0
        )
        db.rollback()


# ============================================================================
# 30. 内部 CAS 也必须落在转换表上（审查项 9）
# ============================================================================


def test_cas_or_raise_validates_edges(world: World) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="cas-edge")
        run = _new_run(db, rule_set)
        created = _upsert(db, rule_set, run)
        finding_id = created.finding_id

        # open → human_resolved 不是合法边（必须先 escalated）
        with pytest.raises(lc.IllegalStateTransition) as err:
            lc._cas_or_raise(
                db,
                kind="finding",
                model=RuleFinding,
                tenant_id=tenant_id,
                entity_id=finding_id,
                expected_statuses=("open",),
                target_status="human_resolved",
            )
        assert err.value.code == "illegal_state_transition"
        assert err.value.target_status == "human_resolved"
        assert db.get(RuleFinding, finding_id).status == "open"

        # 合法边照常放行
        lc._cas_or_raise(
            db,
            kind="finding",
            model=RuleFinding,
            tenant_id=tenant_id,
            entity_id=finding_id,
            expected_statuses=("open",),
            target_status="escalated",
        )
        assert db.get(RuleFinding, finding_id).status == "escalated"
        db.rollback()


# ============================================================================
# 31. savepoint：CAS 落空真的回滚掉处置行（审查项 11）
# ============================================================================


def test_waive_finding_savepoint_rolls_back_when_cas_lost(
    world: World, actor_user: uuid.UUID
) -> None:
    """在写 waive 处置行的那一刻，另一个已提交事务把 Finding 推到终态。

    旧写法在"写之前"就失败，断言空转；这里用 ``before_cursor_execute`` 钩子精确插在
    INSERT 语句执行前制造 CAS 落空，验证 savepoint 把处置行一起回滚掉。
    """

    tenant_id = world.tenant_a
    with session_for(tenant_id) as db:
        rule_set = new_rule_set(db, tenant_id, prefix="waiver-savepoint")
        run = _new_run(db, rule_set)
        created = _upsert(db, rule_set, run)
        finding_id = created.finding_id
        target_ref = _finding_row(db, finding_id).target_ref
        db.commit()

    interference: dict[str, bool] = {"done": False}

    def _interfere(conn, cursor, statement, parameters, context, executemany):
        if interference["done"] or "INSERT INTO finding_resolutions" not in statement:
            return
        interference["done"] = True
        other = session_for(tenant_id)
        try:
            lc.transition_finding(
                other,
                tenant_id=tenant_id,
                finding_id=finding_id,
                target_status="verified_resolved",
                reason_code="verification_passed",
            )
            other.commit()
        finally:
            other.close()

    event.listen(engine, "before_cursor_execute", _interfere)
    try:
        with session_for(tenant_id) as db:
            with pytest.raises(lc.LifecycleError) as err:
                lc.waive_finding(
                    db,
                    tenant_id=tenant_id,
                    finding_id=finding_id,
                    rationale=RationaleSpec(summary="这条豁免本该被并发处置挡下来"),
                    applicability=ApplicabilitySpec(
                        scope="finding",
                        rule_set_id=rule_set.id,
                        target_kind="candidate",
                        target_refs=[target_ref],
                        expires_at=utcnow() + timedelta(days=1),
                    ),
                    resolver_type="human",
                    resolver_id="ops-12",
                    actor_user_id=actor_user,
                )
            assert isinstance(err.value, (lc.IllegalStateTransition, lc.ConcurrentStateChange))
            db.rollback()
    finally:
        event.remove(engine, "before_cursor_execute", _interfere)

    assert interference["done"] is True, "干扰事务没有触发（钩子没命中 INSERT）"
    with session_for(tenant_id) as db:
        assert _finding_row(db, finding_id).status == "verified_resolved"
        assert (
            db.execute(
                select(func.count()).where(
                    FindingResolution.finding_id == finding_id,
                    FindingResolution.action == "waive",
                )
            ).scalar_one()
            == 0
        ), "CAS 落空后不得留下孤儿豁免行"


# ============================================================================
# 32. 状态只能经服务层改（审查专项：ORM before_flush 守卫）
# ============================================================================


def test_status_change_requires_service(world: World) -> None:
    from app.models.rule_lifecycle_guards import rule_lifecycle_maintenance

    assert lc.status_guard_registered()
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="status-guard")
        run = make_run(db, rule_set)
        created = _upsert(db, rule_set, run)
        candidate = make_candidate(db, rule_set, run, candidate_no=1)
        db.commit()
        finding_id = created.finding_id
        run_id = run.id
        candidate_id = candidate.id

        # ① 裸 ORM 改 status（三张表都拦）
        for obj, new_status in (
            (db.get(RuleFinding, finding_id), "escalated"),
            (db.get(CandidateRuleRevision, candidate_id), "validating"),
            (db.get(RuleCompilationRun, run_id), "parsing"),
        ):
            obj.status = new_status
            with pytest.raises(lc.IllegalStateTransition) as err:
                db.flush()
            assert err.value.code == "status_change_requires_service"
            assert err.value.target_status == new_status
            db.rollback()

        # ② 经服务层正常
        lc.transition_finding(
            db,
            tenant_id=tenant_id,
            finding_id=finding_id,
            target_status="escalated",
            reason_code="escalation_requested",
        )
        lc.transition_candidate(
            db, tenant_id=tenant_id, candidate_id=candidate_id, target_status="validating"
        )
        lc.transition_run(
            db, tenant_id=tenant_id, run_id=run_id, target_status="parsing", reason_code="run_started"
        )
        db.commit()
        assert _finding_row(db, finding_id).status == "escalated"
        assert db.get(CandidateRuleRevision, candidate_id).status == "validating"
        assert db.get(RuleCompilationRun, run_id).status == "parsing"

        # ③ 维护上下文内放行（存量回填 / 人工修数据通道）
        with rule_lifecycle_maintenance(db):
            row = db.get(RuleFinding, finding_id)
            row.status = "human_resolved"
            db.flush()
        db.commit()
        assert _finding_row(db, finding_id).status == "human_resolved"


# ============================================================================
# 33. RunStatsClaim.run_id 必须与重算目标一致（审查项 12）
# ============================================================================


def test_run_stats_claim_run_id_must_match(world: World) -> None:
    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="stats-claim")
        run = _new_run(db, rule_set)
        make_candidate(db, rule_set, run, candidate_no=1)

        with pytest.raises(lc.LifecycleValidationError) as err:
            lc.recompute_run_stats(
                db,
                run.id,
                tenant_id=tenant_id,
                persist=False,
                claimed=RunStatsClaim(run_id=uuid.uuid4(), claimed={"candidate_total": 1}),
            )
        assert err.value.code == "claimed_run_mismatch"

        ok = lc.recompute_run_stats(
            db,
            run.id,
            tenant_id=tenant_id,
            persist=False,
            claimed=RunStatsClaim(run_id=run.id, claimed={"candidate_total": 9}),
        )
        assert ok.mismatches == {"candidate_total": (1, 9)}
        db.rollback()


# ============================================================================
# 16. 独立缺陷回归：`publishing` 新鲜度必须与 `updated_at` 同口径（时区）
# ============================================================================


def test_stale_publishing_age_uses_same_clock_as_updated_at(world: World) -> None:
    """``updated_at`` 是 PG ``now()`` 写进 ``timestamp`` 的**本地墙钟**。

    修复前 ``_recover_stale_publishing`` 用 naive-UTC 的 ``_utcnow()`` 相减 ⇒
    Asia/Shanghai 下 age 偏 -8h，``stale_minutes=30`` 实际要等约 8h30m；
    本用例把 ``updated_at`` 拨回 31 分钟前，必须**立刻**被判定为 stale 并回收。
    """

    tenant_id = world.tenant_a
    with session_for(tenant_id) as db:
        rule_set = new_rule_set(db, tenant_id, prefix="stale-clock")
        identity = make_identity(db, rule_set)
        revision = make_revision(db, rule_set, identity)
        inflight = make_version(db, rule_set, version_no=1, status="publishing")
        draft = lc.create_draft_version(db, tenant_id=tenant_id, rule_set_id=rule_set.id)
        lc.add_version_item(
            db, tenant_id=tenant_id, version_id=draft.id, rule_revision_id=revision.id
        )
        lc.refresh_version_content_hash(db, tenant_id=tenant_id, version_id=draft.id)
        # 用 DB 自己的 now() 拨老 31 分钟（与写入 updated_at 的时钟同源）
        db.execute(
            text(
                "UPDATE rule_set_versions SET updated_at = now() - interval '31 minutes' "
                "WHERE id = :vid"
            ),
            {"vid": inflight.id},
        )
        db.commit()
        inflight_id, draft_id = inflight.id, draft.id

    with session_for(tenant_id) as db:
        result = lc.publish_version(db, tenant_id=tenant_id, version_id=draft_id)
        db.commit()

    assert result.status == "published"
    assert result.recovered_stale_version_ids == (inflight_id,)
    with session_for(tenant_id) as db:
        recovered = db.get(RuleSetVersion, inflight_id)
        assert recovered.status == "failed"
        assert "publish_stale_recovered" in (recovered.error or "")
        # 审计留痕（status publishing → failed，按目标版本过滤，避免串到其它用例的审计）
        actions = list(
            db.execute(
                select(AuditLog.action).where(
                    AuditLog.tenant_id == tenant_id,
                    AuditLog.target_id == inflight_id,
                    AuditLog.action == lc.AUDIT_VERSION_STALE_RECOVERED,
                )
            ).scalars().all()
        )
        assert actions == [lc.AUDIT_VERSION_STALE_RECOVERED]


# ============================================================================
# 24. E2.7 / Q11-③：来源覆盖计数只从 parser 阶段 payload 读回
# ============================================================================


def test_run_stats_reads_source_coverage_from_parser_stage_payload(world: World) -> None:
    """``RUN_STATS_KEYS`` 新增 2 键后，``recompute_run_stats`` 必须**真的读到值**。

    ``recompute_run_stats`` 是整字典覆盖写入者：不显式读回，``source_blocks`` /
    ``source_blocks_covered`` 在落库后恒为 0（"没观察到"冒充"覆盖 0"）。本用例钉住：

    - 有 parser 阶段行 ⇒ 两个键等于 payload 值（并被持久化）；
    - 取**最新 attempt**（新 run 结果自然 supersede 旧行）；
    - 缺键 / 非整数（含 bool）/ 缺行 ⇒ 保持 0，且**绝不**用别的 stage 顶上。
    """

    from app.models import RuleCompilationRun
    from app.services import rule_compiler_stages as stages

    assert "source_blocks" in lc.RUN_STATS_KEYS
    assert "source_blocks_covered" in lc.RUN_STATS_KEYS
    assert stages.PARSER_STAGE in stages.COMPILER_STAGES

    with session_for(world.tenant_a) as db:
        tenant_id = world.tenant_a
        rule_set = new_rule_set(db, world.tenant_a, prefix="stats-coverage")
        run = _new_run(db, rule_set)
        # 空 run：没有 parser 行 ⇒ 两键为 0（不是"覆盖 0 条"，是"没观察到"）
        empty = lc.recompute_run_stats(db, run.id, tenant_id=tenant_id, persist=False)
        assert empty.counts["source_blocks"] == 0
        assert empty.counts["source_blocks_covered"] == 0

        make_stage(
            db,
            rule_set,
            run,
            stage=stages.PARSER_STAGE,
            attempt=1,
            status="ok",
            payload={
                "source_blocks": 12,
                "source_blocks_covered": 9,
                "coverage_gate_passed": False,
                "run_failed": False,
            },
        )
        first = lc.recompute_run_stats(db, run.id, tenant_id=tenant_id)
        assert first.persisted is True
        assert first.counts["source_blocks"] == 12
        assert first.counts["source_blocks_covered"] == 9
        assert set(first.counts) == set(lc.RUN_STATS_KEYS)
        db.commit()

        stored = db.execute(
            select(RuleCompilationRun.stats).where(RuleCompilationRun.id == run.id)
        ).scalar_one()
        assert stored["source_blocks"] == 12
        assert stored["source_blocks_covered"] == 9

        # 新 attempt 覆盖旧行（口径与发布门的 semantic_dedup 独立查询一致）
        make_stage(
            db,
            rule_set,
            run,
            stage=stages.PARSER_STAGE,
            attempt=2,
            status="ok",
            payload={"source_blocks": 20, "source_blocks_covered": 20},
        )
        second = lc.recompute_run_stats(db, run.id, tenant_id=tenant_id, persist=False)
        assert second.counts["source_blocks"] == 20
        assert second.counts["source_blocks_covered"] == 20

        # 其它阶段带同名键**不算数**（事实源只有 parser 行）
        make_stage(
            db,
            rule_set,
            run,
            stage=stages.ONTOLOGY_STAGE,
            attempt=3,
            status="ok",
            payload={"source_blocks": 777, "source_blocks_covered": 777},
        )
        third = lc.recompute_run_stats(db, run.id, tenant_id=tenant_id, persist=False)
        assert third.counts["source_blocks"] == 20

        # 非整数 / bool / 负数一律不采信（fail-closed：不编造覆盖数）
        run2 = _new_run(db, rule_set)
        make_stage(
            db,
            rule_set,
            run2,
            stage=stages.PARSER_STAGE,
            attempt=1,
            status="ok",
            payload={"source_blocks": True, "source_blocks_covered": "9"},
        )
        fourth = lc.recompute_run_stats(db, run2.id, tenant_id=tenant_id, persist=False)
        assert fourth.counts["source_blocks"] == 0
        assert fourth.counts["source_blocks_covered"] == 0
        db.rollback()
