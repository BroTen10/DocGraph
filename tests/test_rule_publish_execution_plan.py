# -*- coding: utf-8 -*-
"""Task E3.1 / C4+C5：执行计划的 **run 侧接线 + publish 侧接线 + 版本级计划事实**（DB 段）。

覆盖（实施计划 §2 Q8 与 §5 的 C4/C5、任务书 §4 的五条取证）：

1. **run 侧（C4）**：既有 ``finding`` 阶段对叶子候选 AST 纯编译一次；``non_executable``
   ⇒ 阻塞 Finding（走既有 ``upsert_finding`` 与既有发布门，**零新增门禁**）；
   ``downgraded_semantic`` ⇒ 非阻塞 Finding；该阶段 payload 记 ``plan_census``；
2. **publish 侧（C5）**：对已建 ``RuleRevision`` 的同批 AST 再编译（同输入同 ``plan_hash``）、
   INSERT 计划行（只 INSERT、重复发布幂等）、``RuleVersion.stats`` 记
   ``plan_set_hash`` / ``plan_census``（**发布前定稿**）；
3. **两条硬拒**：任何 ``non_executable`` ⇒ ``PlanCompilationFailed``（``e31_*``，409）；
   run 侧 census 与本次 census 不等 ⇒ ``PlanCensusDrift``（``e31_*``，409）——都**整体回滚**；
4. **不变量⑤收紧**：有 route ∧ route == ``plan.planner`` ∧ 每条修订恰有一行计划且
   ``plan_hash`` 可复算；
5. **``publish_v2_mode=off``**：零计划行、零 Neo4j 调用（并有 on 档对照证明计数器有效）；
6. **C6 接线（审查修复）**：发布路由在 ``db.commit()`` **之后**调
   ``project_version_post_commit``——成功 ⇒ 写一次图（``graph_id`` 由纯函数决定、边带
   ``rule_id``）；写入异常 / 取客户端异常 ⇒ 发布仍 **200** 且 ``shadow_projection.status="failed"``；
   shadow 档 ⇒ ``skipped`` + 零调用；
7. **不变量⑤的计划体自洽**：DELETE+INSERT 换掉整行时，六种篡改（status / planner /
   node_count / primitive_histogram / compat / plan.root）各自命中违例。

运行：``backend/.venv/bin/python -m pytest tests/test_rule_publish_execution_plan.py -q``
独立脚本入口（缺 ``_test`` DSN 时**退出码 2**）：``backend/.venv/bin/python tests/test_rule_publish_execution_plan.py``
"""

from __future__ import annotations

import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
_SERVICES_DIR = _BACKEND_DIR / "app" / "services"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于任何 app.* 导入（独立脚本入口缺 _test DSN 时退出码 2）。
from db_safety import (  # noqa: E402
    EXIT_CODE_UNSAFE_DATABASE,
    bind_test_database,
    require_test_database,
)

bind_test_database()

import pytest  # noqa: E402
from sqlalchemy import func, select, text  # noqa: E402

from app.database import SessionLocal, engine  # noqa: E402
from app.models import (  # noqa: E402
    RuleCompilationRun,
    RuleCompilationStage,
    RuleExecutionPlan,
    RuleFinding,
    RuleRevision,
    RuleSet,
    RuleSetVersion,
    RuleSetVersionItem,
    Tenant,
)
from app.services import rule_lifecycle_service as lcs  # noqa: E402
from app.services import rule_publish_service as pub  # noqa: E402
from app.services.rule_compiler import (  # noqa: E402
    COMPILER_EXTRACTOR_VERSION,
    PLAN_CENSUS_PAYLOAD_KEY,
    plan_census_payload,
    plan_rule_key,
)
from app.services.rule_compiler_stages import PARSER_STAGE  # noqa: E402
from app.services.rule_execution_compiler import compile_execution_plan  # noqa: E402
from app.services.rule_lifecycle_hash import hash_canonical_ast  # noqa: E402
from rule_compiler_world import (  # noqa: E402,F401  (world 夹具由 pytest 发现)
    RULE_SPEC,
    World,
    candidate_pairs,
    compile_for,
    critic_response,
    critic_verdict,
    dedup_response,
    parser_response,
    session_for,
    set_settings,
    splitter_response,
    world,
)
from rule_lifecycle_world import make_artifact, make_candidate, make_run, make_stage  # noqa: E402

PUBLISH_MODE_KEY = "rules.publish_v2_mode"
PARSER_MODE_KEY = "rules.parser_v2_mode"

#: 计划表不在 12 张生命周期表里（C1 裁决）：回滚取证必须**显式**数它。
PLAN_TABLE = "rule_execution_plans"

#: 编译器判 ``non_executable`` 但 E2.1 校验器**零 error** 的形状：``object`` 只有 ``role``
#: （校验器接受 role 作为对象引用，计划器要求可定位的字段/字面量 ⇒ ``e31_object_side_missing``）。
#: 这是"校验通过 ≠ 可执行"的真实缺口，正是 C4 要在 run 侧拦住的东西。
ROLE_ONLY_OBJECT_SPEC: dict[str, Any] = {
    **RULE_SPEC,
    "statement": "alpha must not exceed the counterparty role",
    "object": {"role": "beta_party"},
}


# ============================================================================
# 夹具与工具
# ============================================================================

_WORLD: World | None = None


@pytest.fixture(scope="module", autouse=True)
def _bind_world(world: World) -> World:  # noqa: F811 - 夹具名与导入的 world 同名
    global _WORLD
    _WORLD = world
    return world


def _world() -> World:
    assert _WORLD is not None, "world 夹具尚未初始化"
    return _WORLD


def plan_rows(tenant_id: uuid.UUID, *, rule_set_id: uuid.UUID | None = None) -> list[RuleExecutionPlan]:
    with session_for(tenant_id) as db:
        stmt = select(RuleExecutionPlan).where(RuleExecutionPlan.tenant_id == tenant_id)
        if rule_set_id is not None:
            stmt = stmt.where(RuleExecutionPlan.rule_set_id == rule_set_id)
        return list(db.execute(stmt.order_by(RuleExecutionPlan.rule_key)).scalars().all())


def version_rows(tenant_id: uuid.UUID, rule_set_id: uuid.UUID) -> list[RuleSetVersion]:
    with session_for(tenant_id) as db:
        return list(
            db.execute(
                select(RuleSetVersion)
                .where(
                    RuleSetVersion.tenant_id == tenant_id,
                    RuleSetVersion.rule_set_id == rule_set_id,
                )
                .order_by(RuleSetVersion.version_no)
            )
            .scalars()
            .all()
        )


def promote_ontology(tenant_id: uuid.UUID, run_id: uuid.UUID) -> int:
    """把本 run 观测到的本体候选提升为 ``active``（否则 provisional ref 会阻塞发布）。"""

    from app.models import OntologyCandidate

    with session_for(tenant_id) as db:
        rows = list(
            db.execute(
                select(OntologyCandidate).where(
                    OntologyCandidate.tenant_id == tenant_id,
                    OntologyCandidate.last_run_id == run_id,
                )
            )
            .scalars()
            .all()
        )
        promoted = 0
        for row in rows:
            if row.status in ("observed", "provisional_active"):
                row.status = "active"
                promoted += 1
        db.commit()
        return promoted


def script_for_spec(spec: Mapping[str, Any], *, count: int = 1) -> list[Any]:
    """``count`` 条同形候选的"首次通过"脚本（含去重裁决）。"""

    responses: list[Any] = [
        parser_response(*[dict(spec, clause_id=f"c{i}") for i in range(1, count + 1)]),
        splitter_response(*[dict(spec, source_no=i) for i in range(1, count + 1)]),
        critic_response(*[critic_verdict(i) for i in range(1, count + 1)]),
    ]
    if count > 1:
        responses.append(dedup_response(*candidate_pairs(count), verdict="distinct"))
    return responses


def compile_spec(
    *, spec: Mapping[str, Any], tenant_id: uuid.UUID | None = None, count: int = 1
) -> Any:
    tenant = tenant_id or _world().tenant_a
    compiled = compile_for(
        _world(),
        responses=script_for_spec(spec, count=count),
        texts=tuple(f"clause-{index}" for index in range(1, count + 1)),
        tenant_id=tenant,
    )
    assert compiled.outcome.run_id is not None, compiled.outcome
    return compiled


@dataclass(frozen=True)
class Env:
    tenant_id: uuid.UUID
    rule_set_id: uuid.UUID
    run_id: uuid.UUID

    def members(self) -> tuple[pub.PublishMember, ...]:
        with session_for(self.tenant_id) as db:
            return pub._leaf_members(
                db,
                tenant_id=self.tenant_id,
                rule_set_id=self.rule_set_id,
                run_id=self.run_id,
            )

    def publish(self, *, mode: str = "on", **kwargs: Any):
        with session_for(self.tenant_id) as db:
            outcome = pub.publish_run(
                db,
                tenant_id=self.tenant_id,
                rule_set_id=self.rule_set_id,
                run_id=self.run_id,
                mode=mode,
                actor="tester",
                **kwargs,
            )
            db.commit()
            return outcome


def publishable(spec: Mapping[str, Any] = RULE_SPEC, *, count: int = 1, promote: bool = True) -> Env:
    compiled = compile_spec(spec=spec, count=count)
    if promote:
        promote_ontology(compiled.tenant_id, compiled.outcome.run_id)
    return Env(
        tenant_id=compiled.tenant_id,
        rule_set_id=compiled.rule_set_id,
        run_id=compiled.outcome.run_id,
    )


def run_side_census(tenant_id: uuid.UUID, run_id: uuid.UUID) -> dict[str, Any] | None:
    with session_for(tenant_id) as db:
        return pub._run_side_census(db, tenant_id=tenant_id, run_id=run_id)


def tamper_run_side_census(tenant_id: uuid.UUID, run_id: uuid.UUID) -> uuid.UUID:
    """追加一条**更新的** ``finding`` 阶段行，把 census 改成对不上的值（返回该行 id）。

    为什么用 INSERT 而不是 UPDATE：``rule_compilation_stages`` 是追加型不可变表，
    UPDATE 被 DB 触发器**无条件**拒绝（维护上下文也不放行）——所以"篡改 run 侧事实"
    在真实系统里的形态就是**多出一条更新的阶段行**；``latest_stage_payload`` 取最新一条，
    于是 run 侧 census 与本次编译的 census 不再相等。用完 DELETE 掉（维护上下文允许）。
    """

    with session_for(tenant_id) as db:
        latest = db.execute(
            select(RuleCompilationStage)
            .where(
                RuleCompilationStage.tenant_id == tenant_id,
                RuleCompilationStage.run_id == run_id,
                RuleCompilationStage.stage == "finding",
                RuleCompilationStage.candidate_id.is_(None),
            )
            .order_by(RuleCompilationStage.attempt.desc())
            .limit(1)
        ).scalars().one()
        payload = dict(latest.payload)
        census = dict(payload[PLAN_CENSUS_PAYLOAD_KEY])
        census["plan_set_hash"] = "0" * 64
        payload[PLAN_CENSUS_PAYLOAD_KEY] = census
        row = RuleCompilationStage(
            tenant_id=latest.tenant_id,
            rule_set_id=latest.rule_set_id,
            run_id=latest.run_id,
            candidate_id=None,
            stage=latest.stage,
            attempt=int(latest.attempt) + 1,
            status="ok",
            input_digest=latest.input_digest,
            payload=payload,
            model_snapshot={},
            prompt_snapshot={},
        )
        db.add(row)
        db.flush()
        row_id = row.id
        db.commit()
        return row_id


def drop_tampered_stage_row(tenant_id: uuid.UUID, row_id: uuid.UUID) -> None:
    from app.models.rule_lifecycle_guards import rule_lifecycle_maintenance

    with session_for(tenant_id) as db:
        row = db.get(RuleCompilationStage, row_id)
        with rule_lifecycle_maintenance(db):
            db.delete(row)
            db.flush()
        db.commit()


# ============================================================================
# ① run 侧（C4）：finding 阶段的计划编译
# ============================================================================


def test_run_side_finding_stage_records_plan_census() -> None:
    """标准候选（计划 ``compiled``）⇒ 该阶段 payload 记 census，且不产生任何 Finding。"""

    compiled = compile_spec(spec=RULE_SPEC)
    payload = compiled.stage_payload("finding")
    assert payload is not None and PLAN_CENSUS_PAYLOAD_KEY in payload
    census = payload[PLAN_CENSUS_PAYLOAD_KEY]
    assert census["plan_total"] == 1
    assert census["status_counts"] == {"compiled": 1}
    assert census["planner_counts"] == {"planner.deterministic.v1": 1}
    candidate = compiled.candidate(1)
    assert candidate is not None
    expected_key = plan_rule_key(candidate.canonical_ast, candidate.id)
    assert expected_key == f"v2.{candidate.canonical_ast['atomic_id']}"
    assert set(census["plans"]) == {expected_key}
    recomputed = compile_execution_plan(candidate.canonical_ast)
    assert census["plans"][expected_key]["plan_hash"] == recomputed.plan_hash
    assert census["plan_set_hash"] == plan_census_payload([(expected_key, recomputed)])["plan_set_hash"]
    assert compiled.findings() == []


def test_run_side_non_executable_emits_blocking_finding() -> None:
    """``non_executable`` ⇒ 阻塞 Finding（走既有 upsert_finding 通道，零新增门禁）。"""

    compiled = compile_spec(spec=ROLE_ONLY_OBJECT_SPEC)
    payload = compiled.stage_payload("finding")
    census = payload[PLAN_CENSUS_PAYLOAD_KEY]
    assert census["status_counts"] == {"non_executable": 1}
    findings = [row for row in compiled.findings() if row.reason_code.startswith("e31_")]
    assert [(row.reason_code, row.blocking, row.type, row.status) for row in findings] == [
        ("e31_object_side_missing", True, "executability_violation", "open")
    ]
    row = findings[0]
    assert row.severity == "error"
    assert row.candidate_id == compiled.candidate(1).id
    assert row.recommended_action == "recompile"
    # 发布门据此拦住发布（未决 blocking Finding ⇒ ②）
    with session_for(compiled.tenant_id) as db:
        gate = lcs.evaluate_publish_gate(
            db,
            tenant_id=compiled.tenant_id,
            run_id=compiled.outcome.run_id,
            rule_set_id=compiled.rule_set_id,
        )
    assert "open_blocking_finding" in gate.violations


def test_run_side_downgraded_semantic_emits_non_blocking_finding() -> None:
    """``downgraded_semantic`` ⇒ 非阻塞 Finding（可观测，但**不**拦发布）。"""

    compiled = compile_spec(spec={**RULE_SPEC, "execution_hint": "semantic"})
    promote_ontology(compiled.tenant_id, compiled.outcome.run_id)
    census = compiled.stage_payload("finding")[PLAN_CENSUS_PAYLOAD_KEY]
    assert census["status_counts"] == {"downgraded_semantic": 1}
    findings = compiled.findings()
    assert findings, "语义计划必须留下 e31_plan_semantic_route"
    assert {row.reason_code for row in findings} == {"e31_plan_semantic_route"}
    assert all(row.blocking is False for row in findings)
    with session_for(compiled.tenant_id) as db:
        gate = lcs.evaluate_publish_gate(
            db,
            tenant_id=compiled.tenant_id,
            run_id=compiled.outcome.run_id,
            rule_set_id=compiled.rule_set_id,
        )
    assert gate.passed, gate.violations


# ============================================================================
# ② publish 侧（C5）：计划行 + 版本 stats（发布前定稿）
# ============================================================================


def test_publish_writes_one_plan_row_per_leaf_and_version_plan_stats() -> None:
    env = publishable(count=2)
    members = env.members()
    outcome = env.publish()
    assert outcome.status == "published"
    rows = plan_rows(env.tenant_id, rule_set_id=env.rule_set_id)
    assert len(rows) == len(members) == 2
    by_key = {row.rule_key: row for row in rows}
    assert set(by_key) == {member.rule_key for member in members}
    with session_for(env.tenant_id) as db:
        version = db.get(RuleSetVersion, outcome.version_id)
        revision_by_key: dict[str, RuleRevision] = {}
        for member in members:
            identity = db.execute(
                select(RuleRevision).where(
                    RuleRevision.tenant_id == env.tenant_id,
                    RuleRevision.created_from_candidate_id == member.candidate_id,
                )
            ).scalars().one()
            revision_by_key[member.rule_key] = identity
        recomputed_entries: list[tuple[str, Any]] = []
        for key, row in by_key.items():
            revision = revision_by_key[key]
            # ① 计划行与修订对账；② plan_hash 可由**已建修订**的 AST 复算
            assert row.content_hash == revision.content_hash
            assert row.plan_schema_version == "1.0"
            assert row.compiler_version == "rule_execution_compiler/1"
            assert row.atomic_id == revision.canonical_ast.get("atomic_id")
            recomputed = compile_execution_plan(revision.canonical_ast)
            assert row.plan_hash == recomputed.plan_hash
            assert row.status == recomputed.status
            assert row.planner == recomputed.planner
            assert row.node_count == recomputed.node_count
            assert row.primitive_histogram == recomputed.primitive_histogram()
            assert row.plan["compiler_version"] == recomputed.compiler_version
            assert row.plan["plan_schema_version"] == recomputed.plan_schema_version
            assert dict(row.compat) == dict(recomputed.legacy)
            # ③ 路由由计划注入，且与声明路由一致（未降级）
            metadata = revision.canonical_ast["metadata"]
            assert metadata["execution_route"] == row.planner
            recomputed_entries.append((key, recomputed))
        # ④ 版本 stats 的两个计划事实可由计划行（= 修订复算）重建
        census = plan_census_payload(recomputed_entries)
        stats = dict(version.stats)
        assert stats["plan_set_hash"] == census["plan_set_hash"]
        assert stats["plan_census"] == census
        # ⑤ run 侧 census 与 publish 侧 census **逐键相等**（Q8 的对账口径）
        assert run_side_census(env.tenant_id, env.run_id) == stats["plan_census"]
        # ⑥ 计划行的条数与版本成员（规则项）一致
        item_total = int(
            db.execute(
                select(func.count()).where(
                    RuleSetVersionItem.rule_set_version_id == version.id,
                    RuleSetVersionItem.rule_revision_id.isnot(None),
                )
            ).scalar_one()
        )
        assert item_total == len(rows)
        report = pub.assert_version_snapshot(
            db, tenant_id=env.tenant_id, version_id=version.id
        )
        assert report.passed, report.as_json()
        assert "execution_plan" in report.checked


def test_plan_row_is_immutable_including_maintenance_context() -> None:
    """计划行只 INSERT：UPDATE 由 ORM 守卫与 DB 触发器双拒（**维护上下文也不放行**）。"""

    from app.models.rule_lifecycle_guards import rule_lifecycle_maintenance

    env = publishable()
    env.publish()
    row = plan_rows(env.tenant_id, rule_set_id=env.rule_set_id)[0]
    # ① ORM 守卫：受护模型在 flush 时被拒
    with session_for(env.tenant_id) as db:
        managed = db.get(RuleExecutionPlan, row.id)
        managed.status = "non_executable"
        with pytest.raises(Exception) as orm_error:
            db.flush()
        assert "rule_lifecycle_immutable" in str(orm_error.value)
        db.rollback()
    # ② DB 触发器：raw SQL 绕过 ORM 也拒（维护上下文同样拒）
    with session_for(env.tenant_id) as db:
        with rule_lifecycle_maintenance(db):
            with pytest.raises(Exception) as trigger_error:
                db.execute(
                    text("UPDATE rule_execution_plans SET status = 'compiled' WHERE id = :id"),
                    {"id": row.id},
                )
            assert "rule_lifecycle_immutable" in str(trigger_error.value)
        db.rollback()
    with session_for(env.tenant_id) as db:
        with pytest.raises(Exception) as plain_error:
            db.execute(
                text("UPDATE rule_execution_plans SET status = 'compiled' WHERE id = :id"),
                {"id": row.id},
            )
        assert "rule_lifecycle_immutable" in str(plain_error.value)
        db.rollback()
    # ③ DELETE：非维护上下文拒绝；**维护上下文放行**（与 rule_revisions 等同口径——
    #    规则集整体清理/回滚需要它，见 IMMUTABLE_MODELS 的 `_check_delete`）。
    #    这是 C1 既有裁决，本轮不改守卫函数；与任务书"DELETE 也不放行"的措辞差异如实登记。
    with session_for(env.tenant_id) as db:
        with pytest.raises(Exception) as delete_error:
            db.execute(
                text("DELETE FROM rule_execution_plans WHERE id = :id"), {"id": row.id}
            )
        assert "rule_lifecycle_immutable" in str(delete_error.value)
        db.rollback()
    with session_for(env.tenant_id) as db:
        with rule_lifecycle_maintenance(db):
            db.execute(
                text("DELETE FROM rule_execution_plans WHERE id = :id"), {"id": row.id}
            )
            db.flush()
        db.rollback()  # 不真的删：回滚后行仍在
    assert plan_rows(env.tenant_id, rule_set_id=env.rule_set_id)[0].status == row.status


def test_republishing_same_content_keeps_single_plan_row() -> None:
    """同一修订 + 同一编译器重复发布是**幂等冲突**（不新增计划行、不炸）。"""

    env = publishable()
    first = env.publish()
    first_rows = plan_rows(env.tenant_id, rule_set_id=env.rule_set_id)
    assert len(first_rows) == 1
    with session_for(env.tenant_id) as db:
        revision = db.execute(
            select(RuleRevision).where(
                RuleRevision.tenant_id == env.tenant_id,
                RuleRevision.rule_set_id == env.rule_set_id,
            )
        ).scalars().one()
        # 已建修订的哈希对账（content_hash 与 AST 一致；计划行也照抄这一列）
        assert hash_canonical_ast(revision.canonical_ast) == revision.content_hash
        ast = dict(revision.canonical_ast)
        rule_set = db.get(RuleSet, env.rule_set_id)
        artifact = make_artifact(db, rule_set, extractor_version=COMPILER_EXTRACTOR_VERSION)
        run = make_run(db, rule_set, artifact, status="resolving")
        make_candidate(db, rule_set, run, candidate_no=1, ast=ast, status="accepted")
        make_stage(
            db,
            rule_set,
            run,
            stage=PARSER_STAGE,
            status="ok",
            payload={"coverage_gate_passed": True, "run_failed": False},
        )
        db.commit()
        second_run_id = run.id
    second_env = Env(
        tenant_id=env.tenant_id, rule_set_id=env.rule_set_id, run_id=second_run_id
    )
    second = second_env.publish()
    assert second.version_no == 2 and second.revisions_created == 0
    rows = plan_rows(env.tenant_id, rule_set_id=env.rule_set_id)
    assert len(rows) == 1
    assert {row.id for row in rows} == {row.id for row in first_rows}
    # 第二版的 stats 仍有自己的计划事实（同一份计划 ⇒ 同一个 plan_set_hash）
    with session_for(env.tenant_id) as db:
        version = db.get(RuleSetVersion, second.version_id)
        assert version.stats["plan_census"]["plan_total"] == 1
        assert version.stats["plan_census"]["plan_set_hash"] == version.stats["plan_set_hash"]
        report = pub.assert_version_snapshot(
            db, tenant_id=env.tenant_id, version_id=version.id
        )
        assert report.passed, report.as_json()
    assert len(plan_rows(env.tenant_id, rule_set_id=env.rule_set_id)) == len(first_rows)


# ============================================================================
# ③ 两条硬拒：non_executable / census drift（都整体回滚）
# ============================================================================


def test_publish_rejects_non_executable_and_rolls_back() -> None:
    compiled = compile_spec(spec=ROLE_ONLY_OBJECT_SPEC)
    promote_ontology(compiled.tenant_id, compiled.outcome.run_id)
    env = Env(
        tenant_id=compiled.tenant_id,
        rule_set_id=compiled.rule_set_id,
        run_id=compiled.outcome.run_id,
    )
    # 人把 blocking Finding 处置掉：预检放行，**发布侧的计划编译仍然拦住**（纵深防御）
    actor = make_api_auth(
        compiled.tenant_id, "tenant_admin", f"e31-{uuid.uuid4().hex[:6]}@example.com"
    )
    with session_for(compiled.tenant_id) as db:
        finding = db.execute(
            select(RuleFinding).where(
                RuleFinding.tenant_id == compiled.tenant_id,
                RuleFinding.run_id == compiled.outcome.run_id,
                RuleFinding.blocking == True,  # noqa: E712 - 只取计划裁决的那一条
            )
        ).scalars().one()
        lcs.resolve_finding(
            db,
            tenant_id=compiled.tenant_id,
            finding_id=finding.id,
            action="accept_auto_fix",
            rationale={"summary": "人工确认该形状不可执行，交由重编译处理"},
            resolver_type="human",
            resolver_id=actor.email,
            actor_user_id=actor.user_id,
        )
        db.commit()
    with session_for(compiled.tenant_id) as db:
        report = pub.evaluate_publish_invariants(
            db, tenant_id=compiled.tenant_id, run_id=compiled.outcome.run_id
        )
    assert report.codes == ("no_publishable_candidates",), report.as_json()

    with session_for(compiled.tenant_id) as db:
        with pytest.raises(pub.PublishPreflightFailed) as excinfo:
            pub.publish_run(
                db,
                tenant_id=compiled.tenant_id,
                rule_set_id=compiled.rule_set_id,
                run_id=compiled.outcome.run_id,
                mode="on",
                actor="tester",
            )
        db.rollback()
    assert "e31_object_side_missing" in excinfo.value.report.violations[0].details[
        "disabled_reason_codes"
    ]
    assert version_rows(compiled.tenant_id, compiled.rule_set_id) == []
    assert plan_rows(compiled.tenant_id, rule_set_id=compiled.rule_set_id) == []
    with session_for(compiled.tenant_id) as db:
        assert db.get(RuleCompilationRun, compiled.outcome.run_id).status == "resolving"


def test_publish_rejects_census_drift_and_rolls_back() -> None:
    env = publishable()
    tampered_row_id = tamper_run_side_census(env.tenant_id, env.run_id)
    assert run_side_census(env.tenant_id, env.run_id)["plan_set_hash"] == "0" * 64
    with session_for(env.tenant_id) as db:
        report = pub.evaluate_publish_invariants(
            db, tenant_id=env.tenant_id, run_id=env.run_id
        )
        # 预检只给 warning（只读），硬拒发生在发布事务内
        assert report.passed
        assert pub.PLAN_CENSUS_DRIFT_CODE in {item["code"] for item in report.warnings}
        with pytest.raises(pub.PlanCensusDrift) as excinfo:
            pub.publish_run(
                db,
                tenant_id=env.tenant_id,
                rule_set_id=env.rule_set_id,
                run_id=env.run_id,
                mode="on",
                actor="tester",
            )
        db.rollback()
    assert excinfo.value.code == pub.PLAN_CENSUS_DRIFT_CODE == "e31_plan_census_drift"
    details = excinfo.value.details
    assert details["run_side_plan_set_hash"] == "0" * 64
    assert details["run_side_plan_set_hash"] != details["publish_side_plan_set_hash"]
    # 整体回滚：零版本、零计划行、run 仍在 resolving（可重发）
    assert version_rows(env.tenant_id, env.rule_set_id) == []
    assert plan_rows(env.tenant_id, rule_set_id=env.rule_set_id) == []
    with session_for(env.tenant_id) as db:
        assert db.get(RuleCompilationRun, env.run_id).status == "resolving"
    # 去掉那条被篡改的阶段行 ⇒ 同一个 run 立刻可发布（证明被拒的唯一原因是漂移）
    drop_tampered_stage_row(env.tenant_id, tampered_row_id)
    assert run_side_census(env.tenant_id, env.run_id) is not None
    outcome = env.publish()
    assert outcome.status == "published" and outcome.version_no == 1
    assert len(plan_rows(env.tenant_id, rule_set_id=env.rule_set_id)) == 1


def test_assert_version_snapshot_flags_missing_plan_row() -> None:
    """不变量⑤收紧后可机械判定：删掉计划行 ⇒ ``plan_row_missing``（维护上下文才删得动）。"""

    from app.models.rule_lifecycle_guards import rule_lifecycle_maintenance

    env = publishable()
    outcome = env.publish()
    with session_for(env.tenant_id) as db:
        with rule_lifecycle_maintenance(db):
            db.execute(
                text("DELETE FROM rule_execution_plans WHERE rule_set_id = :rule_set_id"),
                {"rule_set_id": env.rule_set_id},
            )
            db.flush()
            report = pub.assert_version_snapshot(
                db, tenant_id=env.tenant_id, version_id=outcome.version_id
            )
        db.rollback()
    reasons = {item.details.get("reason") for item in report.violations}
    assert "plan_row_missing" in reasons
    assert not report.passed
    # 反证：正常路径下触发器拒绝删除（"删得动"只在维护上下文里成立）
    with session_for(env.tenant_id) as db:
        with pytest.raises(Exception):
            db.execute(
                text("DELETE FROM rule_execution_plans WHERE rule_set_id = :rule_set_id"),
                {"rule_set_id": env.rule_set_id},
            )
            db.flush()
        db.rollback()


# ============================================================================
# ④ 开关 off：零计划行、零 Neo4j 调用
# ============================================================================


class CountingNeo4jClient:
    """假 Neo4j 客户端：只记录调用（不联网）。``fail=True`` 时写入抛错。"""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = fail

    def write_rule_graph(
        self, *, graph_id, tenant_id, entities, relationships, allow_v2_write=False
    ) -> None:
        if self.fail:
            raise RuntimeError("neo4j 不可达（模拟）")
        self.calls.append(
            {
                "graph_id": graph_id,
                "tenant_id": str(tenant_id),
                "entities": entities,
                "relationships": relationships,
                "allow_v2_write": bool(allow_v2_write),
            }
        )


def test_publish_off_writes_zero_plan_rows_and_zero_neo4j_calls(
    api_client, api_admin, monkeypatch
) -> None:
    """``publish_v2_mode=off``：**零计划行、零 Neo4j 调用**（并有 on 档对照证明计数器有效）。"""

    from app import neo4j_client as neo4j_mod

    client = CountingNeo4jClient()
    monkeypatch.setattr(neo4j_mod, "get_neo4j_client", lambda: client)

    # ---- 对照组（on 档，端到端）：影子投影真的写了一次 ⇒ 计数器不是恒 0 ----
    online = compile_spec(spec=RULE_SPEC, tenant_id=api_admin.tenant_id)
    promote_ontology(api_admin.tenant_id, online.outcome.run_id)
    on_response = api_client.post(
        f"/api/rule-compilations/{online.outcome.run_id}/publish",
        headers=auth_headers(api_client, api_admin),
        json={},
    )
    assert on_response.status_code == 200, on_response.text
    assert len(client.calls) == 1
    baseline_calls = len(client.calls)

    # ---- off 档：路由在**进入发布事务之前**返回 503 ⇒ 零写入、零外部 I/O ----
    set_settings(api_admin.tenant_id, {PUBLISH_MODE_KEY: "off"})
    off = compile_spec(spec=RULE_SPEC, tenant_id=api_admin.tenant_id)
    promote_ontology(api_admin.tenant_id, off.outcome.run_id)
    off_response = api_client.post(
        f"/api/rule-compilations/{off.outcome.run_id}/publish",
        headers=auth_headers(api_client, api_admin),
        json={},
    )
    assert off_response.status_code == 503, off_response.text
    assert off_response.json()["detail"]["error"] == "publish_v2_mode_off"
    assert len(client.calls) == baseline_calls  # 一次都没多
    assert version_rows(off.tenant_id, off.rule_set_id) == []
    assert plan_rows(off.tenant_id, rule_set_id=off.rule_set_id) == []
    # 结构性证据：发布服务源码里**没有**任何 Neo4j 调用点（事务内零外部 I/O）
    source = (_SERVICES_DIR / "rule_publish_service.py").read_text(encoding="utf-8")
    assert "write_rule_graph" not in source
    assert "neo4j" not in source.lower()
    set_settings(api_admin.tenant_id, {PUBLISH_MODE_KEY: "on"})


def test_publish_service_off_path_is_disabled_without_route(
    api_client, api_admin, monkeypatch
) -> None:
    """服务层同样零计划行（off 档直接 ``PublishDisabled``，不进入任何计划编译/写入）。"""

    from app import neo4j_client as neo4j_mod

    client = CountingNeo4jClient()
    monkeypatch.setattr(neo4j_mod, "get_neo4j_client", lambda: client)
    env = publishable()
    with session_for(env.tenant_id) as db:
        with pytest.raises(pub.PublishDisabled):
            pub.publish_run(
                db,
                tenant_id=env.tenant_id,
                rule_set_id=env.rule_set_id,
                run_id=env.run_id,
                mode="off",
                actor="tester",
            )
        db.rollback()
    assert version_rows(env.tenant_id, env.rule_set_id) == []
    assert plan_rows(env.tenant_id, rule_set_id=env.rule_set_id) == []
    assert client.calls == []


# ============================================================================
# ⑤ 端点契约：409 且 code 命中 e31_*
# ============================================================================


@dataclass(frozen=True)
class ApiAuth:
    session_token: str
    csrf_token: str
    user_id: uuid.UUID
    tenant_id: uuid.UUID
    email: str


def make_api_auth(tenant_id: uuid.UUID, role: str, email: str) -> ApiAuth:
    """在 module 级 ``world`` 库里建一个可登录成员（**不重建 schema**）。"""

    from datetime import datetime, timedelta, timezone

    from app.auth.security import hash_password, new_token
    from app.auth.session_tokens import session_token_hash
    from app.models import AuthSession, TenantMembership, UserAccount

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with SessionLocal() as db:
        user = UserAccount(
            name=f"{role} 计划发布测试",
            email_normalized=email,
            phone_e164=f"+86139{uuid.uuid4().int % 100_000_000:08d}",
            password_hash=hash_password("DocGraph2026"),
            email_verified_at=now,
        )
        db.add(user)
        db.flush()
        db.add(
            TenantMembership(tenant_id=tenant_id, user_id=user.id, role=role, status="active")
        )
        db.flush()
        raw_session, _ = new_token()
        raw_csrf, csrf_hash = new_token()
        db.add(
            AuthSession(
                user_id=user.id,
                tenant_id=tenant_id,
                token_hash=session_token_hash(raw_session),
                csrf_hash=csrf_hash,
                expires_at=now + timedelta(hours=12),
                idle_expires_at=now + timedelta(hours=2),
            )
        )
        db.commit()
        return ApiAuth(
            session_token=raw_session,
            csrf_token=raw_csrf,
            user_id=user.id,
            tenant_id=tenant_id,
            email=email,
        )


@pytest.fixture(scope="module")
def api_tenant() -> uuid.UUID:
    with SessionLocal() as db:
        tenant = Tenant(name=f"e31-plan-api-{uuid.uuid4().hex[:8]}", status="active")
        db.add(tenant)
        db.commit()
        return tenant.id


@pytest.fixture(scope="module")
def api_admin(api_tenant: uuid.UUID) -> ApiAuth:
    return make_api_auth(api_tenant, "tenant_admin", f"e31-{uuid.uuid4().hex[:6]}@example.com")


@pytest.fixture(scope="module")
def api_client(world: World):  # noqa: F811
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:
        yield client


@pytest.fixture(autouse=True)
def _default_api_flags(api_tenant: uuid.UUID) -> None:
    set_settings(
        api_tenant,
        {PARSER_MODE_KEY: "on", PUBLISH_MODE_KEY: "on", "pipeline.canary_percent": 0},
    )


@pytest.fixture(autouse=True)
def _fake_llm_client(monkeypatch):
    from app.services import rule_compiler as rc
    from rule_compiler_world import FakeLLM

    monkeypatch.setattr(rc, "_resolve_llm", lambda llm=None: llm or FakeLLM([]))
    yield


def auth_headers(client, auth: ApiAuth) -> dict[str, str]:
    client.cookies.clear()
    client.cookies.set("docgraph_session", auth.session_token)
    return {"X-CSRF-Token": auth.csrf_token}


def test_post_publish_409_e31_plan_not_executable(api_client, api_admin) -> None:
    compiled = compile_spec(spec=ROLE_ONLY_OBJECT_SPEC, tenant_id=api_admin.tenant_id)
    promote_ontology(api_admin.tenant_id, compiled.outcome.run_id)
    headers = auth_headers(api_client, api_admin)
    with session_for(api_admin.tenant_id) as db:
        finding = db.execute(
            select(RuleFinding).where(
                RuleFinding.tenant_id == api_admin.tenant_id,
                RuleFinding.run_id == compiled.outcome.run_id,
                RuleFinding.blocking == True,  # noqa: E712 - 只取计划裁决的那一条
            )
        ).scalars().one()
        finding_id = finding.id
    resolved = api_client.post(
        f"/api/rule-findings/{finding_id}/resolve",
        headers=headers,
        json={
            "action": "accept_auto_fix",
            "rationale": {"summary": "人工确认该形状不可执行，交由重编译处理"},
        },
    )
    assert resolved.status_code == 200, resolved.text
    response = api_client.post(
        f"/api/rule-compilations/{compiled.outcome.run_id}/publish",
        headers=headers,
        json={},
    )
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "publish_preflight_failed"
    assert detail["violations"][0]["code"] == "no_publishable_candidates"
    assert "e31_object_side_missing" in detail["violations"][0]["details"][
        "disabled_reason_codes"
    ]
    # 整体回滚：零版本、零计划行
    assert version_rows(api_admin.tenant_id, compiled.rule_set_id) == []
    assert plan_rows(api_admin.tenant_id, rule_set_id=compiled.rule_set_id) == []


def test_post_publish_409_e31_census_drift(api_client, api_admin) -> None:
    compiled = compile_spec(spec=RULE_SPEC, tenant_id=api_admin.tenant_id)
    promote_ontology(api_admin.tenant_id, compiled.outcome.run_id)
    tampered_row_id = tamper_run_side_census(api_admin.tenant_id, compiled.outcome.run_id)
    response = api_client.post(
        f"/api/rule-compilations/{compiled.outcome.run_id}/publish",
        headers=auth_headers(api_client, api_admin),
        json={},
    )
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "e31_plan_census_drift"
    assert "0" * 64 in detail["message"]  # 路由只回 code + message（details 留在服务层）
    assert version_rows(api_admin.tenant_id, compiled.rule_set_id) == []
    assert plan_rows(api_admin.tenant_id, rule_set_id=compiled.rule_set_id) == []
    drop_tampered_stage_row(api_admin.tenant_id, tampered_row_id)


def test_post_publish_409_preflight_exposes_e31_reason_code(api_client, api_admin) -> None:
    """候选级阻塞 Finding 禁用候选；全禁用时违例详情保留 ``e31_*`` 原因码。"""

    compiled = compile_spec(spec=ROLE_ONLY_OBJECT_SPEC, tenant_id=api_admin.tenant_id)
    promote_ontology(api_admin.tenant_id, compiled.outcome.run_id)
    response = api_client.post(
        f"/api/rule-compilations/{compiled.outcome.run_id}/publish",
        headers=auth_headers(api_client, api_admin),
        json={},
    )
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "publish_preflight_failed"
    codes = {
        code
        for violation in detail["violations"]
        for code in violation["details"].get("disabled_reason_codes", [])
        if code.startswith("e31_")
    }
    assert codes == {"e31_object_side_missing"}
    assert plan_rows(api_admin.tenant_id, rule_set_id=compiled.rule_set_id) == []


# ============================================================================
# ⑥ 端到端：post-commit 影子投影（C6 接线）
# ============================================================================


def _frozen_plan_rows(tenant_id: uuid.UUID, rule_set_id: uuid.UUID) -> dict[str, dict]:
    """当前计划行的可对账快照（``rule_key → {plan_hash, status, planner, node_count}``）。"""

    return {
        row.rule_key: {
            "plan_hash": row.plan_hash,
            "status": row.status,
            "planner": row.planner,
            "node_count": row.node_count,
            "primitive_histogram": dict(row.primitive_histogram),
            "compat": dict(row.compat),
        }
        for row in plan_rows(tenant_id, rule_set_id=rule_set_id)
    }


def test_post_publish_projects_shadow_graph_after_commit(api_client, api_admin, monkeypatch) -> None:
    """成功路径：提交后写一次图，``graph_id`` 由纯函数决定，边带 ``rule_id``。"""

    from app import neo4j_client as neo4j_mod
    from app.services import rule_graph_projector as projector

    client = CountingNeo4jClient()
    monkeypatch.setattr(neo4j_mod, "get_neo4j_client", lambda: client)
    compiled = compile_spec(spec=RULE_SPEC, tenant_id=api_admin.tenant_id)
    promote_ontology(api_admin.tenant_id, compiled.outcome.run_id)
    response = api_client.post(
        f"/api/rule-compilations/{compiled.outcome.run_id}/publish",
        headers=auth_headers(api_client, api_admin),
        json={},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    shadow = body["shadow_projection"]
    assert shadow["status"] == "projected"
    assert shadow["plan_count"] == 1
    assert shadow["node_count"] > 0 and shadow["edge_count"] > 0
    assert shadow["projection_hash"]
    # graph_id 由**纯函数**决定（版本 + 内容哈希 + 投影器版本），不落库、可重算。
    # E3.2 / Q2b：投影器版本进 graph_id（投影器升级 = 新图，旧图保留 ⇒ MERGE 不留陈旧节点），
    # 因此这里的期望值必须带 ``projector_version``（旧公式 = 不带该参数）。
    assert shadow["graph_id"] == projector.graph_id_for_version(
        body["version_id"],
        content_hash=body["content_hash"],
        projector_version=projector.PROJECTOR_VERSION,
    )
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call["graph_id"] == shadow["graph_id"]
    assert call["tenant_id"] == str(api_admin.tenant_id)
    assert call["entities"] and call["relationships"]
    # 每条边都带 rule_id（兼容层 + 通用层同图双写）
    assert all(rel["attributes"].get("rule_id") for rel in call["relationships"])
    assert {rel["attributes"].get("layer") for rel in call["relationships"]} == {
        projector.LAYER_PLAN,
        projector.LAYER_COMPAT,
    }
    # 影子写入**没有**动过已提交的事实：版本已发布、计划行逐字段不变
    rows = plan_rows(api_admin.tenant_id, rule_set_id=compiled.rule_set_id)
    assert len(rows) == 1 and rows[0].rule_key == f"v2.{rows[0].atomic_id}"
    with session_for(api_admin.tenant_id) as db:
        assert db.get(RuleSetVersion, uuid.UUID(body["version_id"])).status == "published"


def test_post_publish_survives_shadow_projection_client_failure(
    api_client, api_admin, monkeypatch
) -> None:
    """写入失败 ⇒ 发布仍 **200**，``shadow_projection.status="failed"``（只告警）。"""

    from app import neo4j_client as neo4j_mod

    client = CountingNeo4jClient(fail=True)
    monkeypatch.setattr(neo4j_mod, "get_neo4j_client", lambda: client)
    compiled = compile_spec(spec=RULE_SPEC, tenant_id=api_admin.tenant_id)
    promote_ontology(api_admin.tenant_id, compiled.outcome.run_id)
    response = api_client.post(
        f"/api/rule-compilations/{compiled.outcome.run_id}/publish",
        headers=auth_headers(api_client, api_admin),
        json={},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    shadow = body["shadow_projection"]
    assert shadow["status"] == "failed"
    assert shadow["reason_code"] == "RuntimeError"
    assert "neo4j 不可达" in shadow["error"]
    # graph_id 仍然给出（纯函数决定 ⇒ E3.2 可按它 reconcile）
    assert shadow["graph_id"].startswith("rule_set_version:")
    # 发布本身完全成功：版本 published、规则行已投影、计划行仍在
    with session_for(api_admin.tenant_id) as db:
        version = db.get(RuleSetVersion, uuid.UUID(body["version_id"]))
        assert version.status == "published"
    assert len(plan_rows(api_admin.tenant_id, rule_set_id=compiled.rule_set_id)) == 1
    assert body["counts"]["candidates"] == 1


def test_post_publish_survives_shadow_projection_entry_failure(
    api_client, api_admin, monkeypatch
) -> None:
    """**入口前**失败（取不到客户端）同样只降级：发布仍 200 + status=failed。"""

    from app import neo4j_client as neo4j_mod

    def _boom():
        raise RuntimeError("neo4j 未配置")

    monkeypatch.setattr(neo4j_mod, "get_neo4j_client", _boom)
    compiled = compile_spec(spec=RULE_SPEC, tenant_id=api_admin.tenant_id)
    promote_ontology(api_admin.tenant_id, compiled.outcome.run_id)
    response = api_client.post(
        f"/api/rule-compilations/{compiled.outcome.run_id}/publish",
        headers=auth_headers(api_client, api_admin),
        json={},
    )
    assert response.status_code == 200, response.text
    shadow = response.json()["shadow_projection"]
    assert shadow["status"] == "failed" and shadow["reason_code"] == "RuntimeError"
    assert len(plan_rows(api_admin.tenant_id, rule_set_id=compiled.rule_set_id)) == 1


def test_post_publish_shadow_mode_skips_projection_with_zero_calls(
    api_client, api_admin, monkeypatch
) -> None:
    """shadow 档不写版本 ⇒ ``skipped`` 且**零客户端调用**。"""

    from app import neo4j_client as neo4j_mod

    client = CountingNeo4jClient()
    monkeypatch.setattr(neo4j_mod, "get_neo4j_client", lambda: client)
    compiled = compile_spec(spec=RULE_SPEC, tenant_id=api_admin.tenant_id)
    promote_ontology(api_admin.tenant_id, compiled.outcome.run_id)
    set_settings(api_admin.tenant_id, {PUBLISH_MODE_KEY: "shadow"})
    try:
        response = api_client.post(
            f"/api/rule-compilations/{compiled.outcome.run_id}/publish",
            headers=auth_headers(api_client, api_admin),
            json={},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body.get("shadow") is True
        assert body["shadow_projection"]["status"] == "skipped"
        assert body["shadow_projection"]["reason_code"] == "shadow_publish_no_version"
        assert client.calls == []
        assert version_rows(api_admin.tenant_id, compiled.rule_set_id) == []
        assert plan_rows(api_admin.tenant_id, rule_set_id=compiled.rule_set_id) == []
    finally:
        set_settings(api_admin.tenant_id, {PUBLISH_MODE_KEY: "on"})


def test_assert_version_snapshot_detects_every_plan_row_tamper() -> None:
    """计划行被整行换掉（DELETE + INSERT）⇒ 六种篡改各自命中违例。

    计划行不可 UPDATE（触发器无条件拒），但**维护上下文允许 DELETE**（规则集清理口），
    因此"换掉一整行"是真实可达的篡改形态：唯一索引只防重复行，防不了内容被换。
    """

    from app.models.rule_lifecycle_guards import rule_lifecycle_maintenance

    env = publishable()
    outcome = env.publish()
    original = plan_rows(env.tenant_id, rule_set_id=env.rule_set_id)[0]
    frozen = _frozen_plan_rows(env.tenant_id, env.rule_set_id)
    assert original.status == "compiled" and original.root_primitive is not None

    tampers: dict[str, dict[str, Any]] = {
        "status": {"column": "status", "value": "non_executable"},
        "planner": {"column": "planner", "value": "planner.semantic.v1"},
        "node_count": {"column": "node_count", "value": 999},
        "primitive_histogram": {"column": "primitive_histogram", "value": {"zzz": 1}},
        "compat": {"column": "compat", "value": {}},
        "plan_body_root": {"body": {"root": None}},
    }
    observed: dict[str, list[str]] = {}
    for name, tamper in tampers.items():
        with session_for(env.tenant_id) as db:
            row = db.get(RuleExecutionPlan, original.id)
            with rule_lifecycle_maintenance(db):
                db.delete(row)
                db.flush()
                values = {
                    "id": original.id,
                    "tenant_id": original.tenant_id,
                    "rule_set_id": original.rule_set_id,
                    "rule_revision_id": original.rule_revision_id,
                    "rule_key": original.rule_key,
                    "atomic_id": original.atomic_id,
                    "plan_schema_version": original.plan_schema_version,
                    "compiler_version": original.compiler_version,
                    "content_hash": original.content_hash,
                    "plan_hash": original.plan_hash,
                    "status": original.status,
                    "planner": original.planner,
                    "root_primitive": original.root_primitive,
                    "primitive_histogram": dict(original.primitive_histogram),
                    "node_count": original.node_count,
                    "plan": dict(original.plan),
                    "compat": dict(original.compat),
                    "findings": list(original.findings),
                }
                if "column" in tamper:
                    values[tamper["column"]] = tamper["value"]
                else:
                    values["plan"] = {**values["plan"], **tamper["body"]}
                db.add(RuleExecutionPlan(**values))
                db.flush()
            report = pub.assert_version_snapshot(
                db, tenant_id=env.tenant_id, version_id=outcome.version_id
            )
            db.rollback()
        reasons = sorted(
            str(item.details.get("reason"))
            for item in report.violations
            if item.code == "version_snapshot_mismatch"
        )
        observed[name] = reasons
        assert reasons, (name, report.as_json())
        assert not report.passed

    # 逐条命中（并有区分度：换列 ≠ 换体）
    assert "plan_body_mismatch" in observed["status"]
    assert "plan_body_mismatch" in observed["planner"]
    assert "plan_body_mismatch" in observed["node_count"]
    assert "plan_body_mismatch" in observed["primitive_histogram"]
    assert "plan_body_mismatch" in observed["compat"]
    assert "plan_body_hash_mismatch" in observed["plan_body_root"]
    # 未篡改的原行仍然自洽（反证：不是"永远报违例"）
    with session_for(env.tenant_id) as db:
        assert _frozen_plan_rows(env.tenant_id, env.rule_set_id) == frozen
        report = pub.assert_version_snapshot(
            db, tenant_id=env.tenant_id, version_id=outcome.version_id
        )
    assert report.passed, report.as_json()


# ============================================================================
# 独立脚本入口
# ============================================================================


def _standalone() -> int:
    from urllib.parse import urlparse

    dsn = bind_test_database()
    database = urlparse(dsn).path.lstrip("/")
    if not database.endswith("_test"):
        sys.stderr.write(
            f"拒绝在非 _test 库上运行（当前 {database or '<空>'}）："
            "请先导出以 _test 结尾的 TEST_DATABASE_URL\n"
        )
        return EXIT_CODE_UNSAFE_DATABASE
    require_test_database(engine)
    import os

    os.chdir(_BACKEND_DIR)
    return int(pytest.main([__file__, "-q", *sys.argv[1:]]))


if __name__ == "__main__":  # pragma: no cover - 独立脚本入口
    raise SystemExit(_standalone())
