# -*- coding: utf-8 -*-
"""Task E2.7 / C4+C5：原子发布服务与版本 API 测试。

覆盖七组（计划 §F 的 1–43 + §Q1–§Q9 的机械判定）：

- **八条不变量逐条红/绿**：① 来源覆盖 ② 未决 blocking Finding / 语义去重 ③ AST 校验
  ④ 本体 ref ⑤ execution route ⑥ 事务快照与哈希 ⑦ 整体回滚 ⑧ 兼容投影；
- **回滚与不可变触发器**：注入投影失败 ⇒ 13 张表 + ``rules`` 行数逐一不变，且证明
  ``ROLLBACK`` 不被 ``trg_rule_revisions_immutable`` 挡（触发器另有"有牙齿"的反证）；
- **并发与原子性**：同一 run 并发发布只成一（后者 409 ``another_publish_in_progress``）；
- **投影映射**：逐列、``rule_no`` 复用、上一版行停用、不回撞回填流水号；
- **端点契约**：9 个端点的状态码 / 权限 / 跨租户 404 / 409 逐条违例；
- **开关四态**：off 503 零写入 / shadow 不写版本 / canary 稳定分桶；
- **其余守卫**：服务层零 ``db.commit``、影子材料拒绝、叶子候选、组一致性、覆盖统计。

夹具：``tests/rule_compiler_world.py`` 的 module 级 ``world``（一次 DROP SCHEMA + ``init_db()``）
+ 真实编译（``compile_for`` + ``FakeLLM``）。**零网络、零真实 LLM**；跨租户与端点用例自带
认证夹具（**不用** conftest 的 ``two_tenants``/``migrated_db``：它们会 ``DROP SCHEMA``，
与 module 级 ``world`` 冲突）。

运行：``backend/.venv/bin/python -m pytest tests/test_rule_publish.py -q``
"""

from __future__ import annotations

import ast as py_ast
import json
import os
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

_TEST_DIR = Path(__file__).resolve().parent
_BACKEND_DIR = _TEST_DIR.parent / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于任何 app.* 导入（独立脚本入口若只导出 PG_PASSWORD 会连到开发库）。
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
    CandidateRuleRevision,
    FindingResolution,
    OntologyCandidate,
    RuleCompilationStage,
    Rule,
    RuleCompilationRun,
    RuleFinding,
    RuleGroupRevision,
    RuleGroupRevisionItem,
    RuleIdentity,
    RuleRevision,
    RuleSetVersion,
    RuleSetVersionItem,
    RuleSourceArtifact,
    SystemSetting,
    Tenant,
    TenantMembership,
    UserAccount,
)
from app.models.rule_lifecycle import RULE_LIFECYCLE_TABLES  # noqa: E402
from app.services import rule_lifecycle_service as lcs  # noqa: E402
from app.services import rule_projection as proj  # noqa: E402
from app.services import rule_publish_service as pub  # noqa: E402
from app.services import rule_service  # noqa: E402
from app.services import versioned_graph_service as vgs  # noqa: E402
from app.models.execution_plan import RuleExecutionPlan  # noqa: E402
from app.services.rule_compiler import COMPILER_EXTRACTOR_VERSION  # noqa: E402
from app.services.rule_compiler_stages import PARSER_STAGE  # noqa: E402
from app.services.rule_lifecycle_hash import hash_canonical_ast  # noqa: E402
from rule_compiler_world import (  # noqa: E402,F401  (world 夹具由 pytest 发现)
    RULE_SPEC,
    World,
    candidate_pairs,
    clause_map_for,
    compile_for,
    critic_response,
    critic_verdict,
    dedup_response,
    parser_response,
    passing_script,
    session_for,
    set_settings,
    splitter_response,
    world,
)
from rule_lifecycle_world import (  # noqa: E402
    make_artifact,
    make_candidate,
    make_finding,
    make_run,
    make_stage,
)
from neo4j_fakes import FakeNeo4jClient  # noqa: E402

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"
SERVICES_DIR = BACKEND_DIR / "app" / "services"

#: 回滚取证口径：12 张生命周期表 + ``audit_logs``（共 13），另单列 ``rules``。
ROLLBACK_TABLES: tuple[str, ...] = RULE_LIFECYCLE_TABLES + ("audit_logs",)


# ============================================================================
# 工具：行数 / 编译 / 可发布世界
# ============================================================================


#: 模块级 ``world`` 夹具的句柄（helper 不是测试函数，拿不到夹具注入）。
_WORLD: World | None = None


@pytest.fixture(scope="module", autouse=True)
def _bind_world(world: World) -> World:  # noqa: F811 - 夹具名与导入的 world 同名
    """把 module 级 ``world`` 暴露给普通 helper 函数。"""

    global _WORLD
    _WORLD = world
    return world


def _world() -> World:
    assert _WORLD is not None, "world 夹具尚未初始化"
    return _WORLD


def table_counts(tenant_id: uuid.UUID) -> dict[str, int]:
    """13 张表 + ``rules`` 的行数（回滚/零副作用取证）。"""

    counts: dict[str, int] = {}
    with engine.connect() as conn:
        for table in (*ROLLBACK_TABLES, "rules"):
            counts[table] = int(
                conn.execute(
                    text(f"SELECT count(*) FROM {table} WHERE tenant_id = :tenant_id"),
                    {"tenant_id": tenant_id},
                ).scalar_one()
            )
    return counts


def diff_counts(before: Mapping[str, int], after: Mapping[str, int]) -> dict[str, tuple[int, int]]:
    return {
        key: (int(before.get(key, 0)), int(after.get(key, 0)))
        for key in sorted(set(before) | set(after))
        if int(before.get(key, 0)) != int(after.get(key, 0))
    }


def multi_spec(index: int) -> dict[str, Any]:
    """第 ``index`` 条**完全合法**的中性候选（与 ``RULE_SPEC`` 同形、身份不同）。"""

    return {
        **RULE_SPEC,
        "statement": f"alpha_level_{index} must not exceed beta_level_{index}",
        "subject": {
            "object_type": "alpha_record",
            "field": f"alpha_amount_{index}",
            "value_type": "number",
        },
        "object": {
            "object_type": "beta_record",
            "field": f"beta_amount_{index}",
            "value_type": "number",
        },
        "evidence_requirements": [
            {
                "need_id": f"need.alpha.{index}",
                "object_type": "alpha_record",
                "field": f"alpha_amount_{index}",
            },
            {
                "need_id": f"need.beta.{index}",
                "object_type": "beta_record",
                "field": f"beta_amount_{index}",
            },
        ],
    }


def script_for(count: int) -> list[Any]:
    """``count`` 条候选的"首次通过"脚本（含去重裁决，绝不依赖替身默认值）。"""

    specs = [multi_spec(index) for index in range(1, count + 1)]
    responses: list[Any] = [
        parser_response(*[dict(spec, clause_id=f"c{i}") for i, spec in enumerate(specs, 1)]),
        splitter_response(*[dict(spec, source_no=i) for i, spec in enumerate(specs, 1)]),
        critic_response(*[critic_verdict(i) for i in range(1, count + 1)]),
    ]
    if count > 1:
        responses.append(dedup_response(*candidate_pairs(count), verdict="distinct"))
    return responses


def promote_ontology(tenant_id: uuid.UUID, run_id: uuid.UUID) -> int:
    """把本 run 观测到的本体候选从 ``observed/provisional_active`` 提升为 ``active``。

    这是"人已裁决 / 已晋升"的等价物。未晋升的本体引用只禁用对应候选；当全部
    候选都因此禁用时，发布门以 ``no_publishable_candidates`` 拒绝空子集。
    """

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


@dataclass(frozen=True)
class Env:
    """一个可发布的编译世界。"""

    tenant_id: uuid.UUID
    rule_set_id: uuid.UUID
    run_id: uuid.UUID
    compiled: Any

    def members(self) -> tuple[pub.PublishMember, ...]:
        with session_for(self.tenant_id) as db:
            return pub._leaf_members(
                db,
                tenant_id=self.tenant_id,
                rule_set_id=self.rule_set_id,
                run_id=self.run_id,
            )

    def preflight(self, *, persist: bool = False):
        with session_for(self.tenant_id) as db:
            report = pub.evaluate_publish_invariants(
                db, tenant_id=self.tenant_id, run_id=self.run_id
            )
            if persist:
                db.rollback()
            return report

    def publish(self, *, mode: str = "on", label: str | None = None, **kwargs):
        """在独立会话里发布并 **commit**（模拟路由的事务边界）。"""

        with session_for(self.tenant_id) as db:
            outcome = pub.publish_run(
                db,
                tenant_id=self.tenant_id,
                rule_set_id=self.rule_set_id,
                run_id=self.run_id,
                mode=mode,
                label=label,
                actor="tester",
                **kwargs,
            )
            db.commit()
            return outcome

    def versions(self) -> list[RuleSetVersion]:
        with session_for(self.tenant_id) as db:
            return list(
                db.execute(
                    select(RuleSetVersion)
                    .where(RuleSetVersion.rule_set_id == self.rule_set_id)
                    .order_by(RuleSetVersion.version_no)
                )
                .scalars()
                .all()
            )

    def live_rules(self) -> list[Rule]:
        with session_for(self.tenant_id) as db:
            return list(
                db.execute(
                    select(Rule)
                    .where(Rule.rule_set_id == self.rule_set_id)
                    .order_by(Rule.rule_no)
                )
                .scalars()
                .all()
            )


def publishable(
    *,
    count: int = 1,
    tenant_id: uuid.UUID | None = None,
    promote: bool = True,
    settings: Mapping[str, Any] | None = None,
) -> Env:
    """真实编译一次（FakeLLM）→ （可选）晋升本体 ref → 返回可发布世界。"""

    tenant = tenant_id or _world().tenant_a
    texts = tuple(f"clause-{index}" for index in range(1, count + 1))
    compiled = compile_for(
        world,
        responses=script_for(count),
        texts=texts,
        tenant_id=tenant,
        settings=settings,
    )
    assert compiled.outcome.run_id is not None, compiled.outcome
    if promote:
        promote_ontology(tenant, compiled.outcome.run_id)
    return Env(
        tenant_id=tenant,
        rule_set_id=compiled.rule_set_id,
        run_id=compiled.outcome.run_id,
        compiled=compiled,
    )


#: 真实编译产物 AST 的缓存（手搓用例必须以**编译期合法**的 AST 为基座）。
_LEGAL_AST: dict[str, Any] | None = None


def legal_ast(**overrides: Any) -> dict[str, Any]:
    """一份**真实编译产物**的 canonical AST（compiler 模式零 error），按需覆写顶层字段。

    ``legal_ast()``（E1.1 的合成样例）缺 ``evidence_requirements`` / 出处与来源引用不合规，
    在 E2.1 的 compiler 模式下属"非法 AST"——它只适合生命周期模型用例，不适合发布用例。
    """

    global _LEGAL_AST
    if _LEGAL_AST is None:
        env = publishable()
        with session_for(env.tenant_id) as db:
            row = db.execute(
                select(CandidateRuleRevision).where(
                    CandidateRuleRevision.run_id == env.run_id
                )
            ).scalars().one()
            _LEGAL_AST = dict(row.canonical_ast)
    ast = dict(_LEGAL_AST)
    ast.update(overrides)
    return ast


def manual_env(
    *,
    tenant_id: uuid.UUID | None = None,
    asts: Sequence[Mapping[str, Any]] = (),
    parser_payload: Mapping[str, Any] | None = None,
    validator_payload: Mapping[str, Any] | None = None,
    status: str = "resolving",
    extractor_version: str = COMPILER_EXTRACTOR_VERSION,
    candidate_status: str = "accepted",
    parser_stage: bool = True,
) -> SimpleNamespace:
    """手搓一个 run（不走 LLM）：用于精确控制 AST / 阶段行 / 候选树。"""

    tenant = tenant_id or _world().tenant_a
    with session_for(tenant) as db:
        from app.models import RuleSet

        rule_set = RuleSet(tenant_id=tenant, name=f"publish-manual-{uuid.uuid4().hex[:8]}")
        db.add(rule_set)
        db.flush()
        artifact = make_artifact(db, rule_set, extractor_version=extractor_version)
        run = make_run(db, rule_set, artifact, status=status)
        candidates = []
        for index, ast in enumerate(asts, start=1):
            candidates.append(
                make_candidate(
                    db,
                    rule_set,
                    run,
                    candidate_no=index,
                    ast=dict(ast),
                    status=candidate_status,
                )
            )
        if parser_stage:
            make_stage(
                db,
                rule_set,
                run,
                stage=PARSER_STAGE,
                status="ok",
                payload=dict(
                    parser_payload
                    if parser_payload is not None
                    else {
                        "coverage_gate_passed": True,
                        "run_failed": False,
                        "source_blocks": 4,
                        "source_blocks_covered": 4,
                        "source_coverage_ratio": 1.0,
                    }
                ),
            )
        if validator_payload is not None:
            make_stage(
                db, rule_set, run, stage="validator", status="ok", payload=dict(validator_payload)
            )
        db.commit()
        return SimpleNamespace(
            tenant_id=tenant,
            rule_set_id=rule_set.id,
            run_id=run.id,
            candidate_ids=tuple(item.id for item in candidates),
            artifact_id=artifact.id,
        )


def add_run(
    env: SimpleNamespace,
    *,
    asts: Sequence[Mapping[str, Any]],
    parser_payload: Mapping[str, Any] | None = None,
    status: str = "resolving",
) -> SimpleNamespace:
    """在**同一个规则集**里追加一个 run（用于"版本演进 / 投影停用"用例）。"""

    with session_for(env.tenant_id) as db:
        from app.models import RuleSet

        rule_set = db.get(RuleSet, env.rule_set_id)
        artifact = make_artifact(db, rule_set, extractor_version=COMPILER_EXTRACTOR_VERSION)
        run = make_run(db, rule_set, artifact, status=status)
        candidates = []
        for index, ast in enumerate(asts, start=1):
            candidates.append(
                make_candidate(
                    db,
                    rule_set,
                    run,
                    candidate_no=index,
                    ast=dict(ast),
                    status="accepted",
                )
            )
        make_stage(
            db,
            rule_set,
            run,
            stage=PARSER_STAGE,
            status="ok",
            payload=dict(
                parser_payload
                if parser_payload is not None
                else {
                    "coverage_gate_passed": True,
                    "run_failed": False,
                    "source_blocks": 2,
                    "source_blocks_covered": 2,
                }
            ),
        )
        db.commit()
        return SimpleNamespace(
            tenant_id=env.tenant_id,
            rule_set_id=env.rule_set_id,
            run_id=run.id,
            candidate_ids=tuple(item.id for item in candidates),
            artifact_id=artifact.id,
        )


def live_rules(tenant_id: uuid.UUID, rule_set_id: uuid.UUID) -> list[Rule]:
    with session_for(tenant_id) as db:
        return list(
            db.execute(
                select(Rule).where(Rule.rule_set_id == rule_set_id).order_by(Rule.rule_no)
            )
            .scalars()
            .all()
        )


def versions_of(tenant_id: uuid.UUID, rule_set_id: uuid.UUID) -> list[RuleSetVersion]:
    with session_for(tenant_id) as db:
        return list(
            db.execute(
                select(RuleSetVersion)
                .where(RuleSetVersion.rule_set_id == rule_set_id)
                .order_by(RuleSetVersion.version_no)
            )
            .scalars()
            .all()
        )


def manual_publish(env: SimpleNamespace, **kwargs):
    with session_for(env.tenant_id) as db:
        outcome = pub.publish_run(
            db,
            tenant_id=env.tenant_id,
            rule_set_id=env.rule_set_id,
            run_id=env.run_id,
            mode=kwargs.pop("mode", "on"),
            actor=kwargs.pop("actor", "tester"),
            **kwargs,
        )
        db.commit()
        return outcome


def preflight(env: SimpleNamespace, **kwargs):
    with session_for(env.tenant_id) as db:
        return pub.evaluate_publish_invariants(
            db, tenant_id=env.tenant_id, run_id=env.run_id, **kwargs
        )


def expect_preflight_failure(env: SimpleNamespace, code: str) -> pub.InvariantReport:
    with pytest.raises(pub.PublishPreflightFailed) as excinfo:
        manual_publish(env)
    report = excinfo.value.report
    assert code in report.codes, (code, report.codes)
    return report


# ============================================================================
# ① source coverage
# ============================================================================


def test_invariant_source_coverage_green_when_gate_passed_and_no_uncovered() -> None:
    env = publishable()
    report = env.preflight()
    assert report.passed, report.as_json()
    assert "source_coverage" in report.checked
    assert "source_coverage_gate_failed" not in report.codes


def test_invariant_source_coverage_red_on_uncovered_finding() -> None:
    env = publishable()
    with session_for(env.tenant_id) as db:
        run = db.get(RuleCompilationRun, env.run_id)
        rule_set = db.get(__import__("app.models", fromlist=["RuleSet"]).RuleSet, env.rule_set_id)
        make_finding(
            db,
            rule_set,
            run,
            finding_type="source_uncovered",
            reason_code="source_block_unmatched",
            blocking=True,
            status="open",
            target_kind="source_block",
            target_ref="src.alpha#b9",
        )
        db.commit()
    report = expect_preflight_failure(env, "source_uncovered_finding_open")
    detail = [item for item in report.violations if item.code == "source_uncovered_finding_open"][0]
    assert detail.invariant == "source_coverage"
    assert detail.details["count"] == 1


def test_invariant_source_coverage_red_on_run_failed_flag() -> None:
    env = publishable()
    with session_for(env.tenant_id) as db:
        from app.models import RuleSet

        rule_set = db.get(RuleSet, env.rule_set_id)
        run = db.get(RuleCompilationRun, env.run_id)
        make_stage(
            db,
            rule_set,
            run,
            stage=PARSER_STAGE,
            attempt=2,
            status="failed",
            payload={"coverage_gate_passed": True, "run_failed": True},
        )
        db.commit()
    report = expect_preflight_failure(env, "source_coverage_gate_failed")
    assert report.violations[0].details["reason"] == "run_failed"


def test_invariant_source_coverage_red_on_missing_gate_flag() -> None:
    """阶段行在、但 payload 里没有 ``coverage_gate_passed`` ⇒ fail-closed（不冒充通过）。"""

    env = manual_env(asts=[legal_ast()], parser_payload={"run_failed": False})
    report = expect_preflight_failure(env, "source_coverage_gate_failed")
    assert report.violations[0].details["reason"] == "coverage_gate_not_passed"


def test_invariant_source_coverage_red_on_missing_parser_stage() -> None:
    env = manual_env(asts=[legal_ast()], parser_stage=False)
    report = expect_preflight_failure(env, "source_coverage_gate_failed")
    assert report.violations[0].details["reason"] == "parser_stage_missing"


# ============================================================================
# ② blocking findings / 语义去重
# ============================================================================


def test_invariant_blocking_findings_red_and_gate_ids_returned() -> None:
    env = manual_env(asts=[legal_ast()])
    with session_for(env.tenant_id) as db:
        from app.models import RuleSet

        rule_set = db.get(RuleSet, env.rule_set_id)
        run = db.get(RuleCompilationRun, env.run_id)
        finding = make_finding(db, rule_set, run, blocking=True, status="open")
        db.commit()
        finding_id = finding.id
    report = expect_preflight_failure(env, "open_blocking_finding")
    detail = [item for item in report.violations if item.code == "open_blocking_finding"][0]
    assert detail.invariant == "blocking_findings"
    assert str(finding_id) in detail.details["blocking_finding_ids"]
    assert report.gate is not None and report.gate.passed is False


def test_m4_version_keeps_all_candidates_but_consumers_use_enabled_subset() -> None:
    """65 enabled + 1 disabled：版本完整记账，计划、live 投影与 Neo4j 只消费可用子集。"""

    asts = [
        legal_ast(
            atomic_id=f"atomic.coverage.{index}",
            statement=f"coverage rule {index}",
        )
        for index in range(1, 67)
    ]
    env = manual_env(asts=asts)
    with session_for(env.tenant_id) as db:
        from app.models import RuleSet

        rule_set = db.get(RuleSet, env.rule_set_id)
        run = db.get(RuleCompilationRun, env.run_id)
        make_finding(
            db,
            rule_set,
            run,
            candidate_id=env.candidate_ids[-1],
            blocking=True,
            status="open",
            reason_code="model_uncertain",
        )
        db.commit()

    outcome = manual_publish(env)
    assert outcome.candidates == 66
    assert outcome.enabled_count == 65
    assert outcome.disabled_count == 1
    assert outcome.projection.created == 65

    with session_for(env.tenant_id) as db:
        version = db.get(RuleSetVersion, outcome.version_id)
        items = list(
            db.execute(
                select(RuleSetVersionItem).where(
                    RuleSetVersionItem.rule_set_version_id == outcome.version_id
                )
            ).scalars()
        )
        plans = list(
            db.execute(
                select(RuleExecutionPlan).where(
                    RuleExecutionPlan.rule_set_id == env.rule_set_id
                )
            ).scalars()
        )
        assert len(items) == 66
        assert sum(bool(item.enabled) for item in items) == 65
        assert len(plans) == 65
        assert version.stats["candidate_total"] == 66
        assert version.stats["candidate_enabled"] == 65
        assert version.stats["candidate_disabled"] == 1
        assert version.stats["coverage_ratio"] == pytest.approx(65 / 66)
        assert version.stats["disabled_by_reason"]["model_uncertain"] == 1

    assert len(live_rules(env.tenant_id, env.rule_set_id)) == 65
    client = FakeNeo4jClient()
    with session_for(env.tenant_id) as db:
        graph = vgs.project_version_post_commit(
            db,
            tenant_id=env.tenant_id,
            version_id=outcome.version_id,
            client=client,
        )
    assert graph["status"] == "projected"
    assert graph["plan_count"] == 65


def test_invariant_semantic_dedup_incomplete_blocks_even_after_finding_resolved() -> None:
    """阶段行 ``payload.incomplete=true`` 是**独立事实源**：关掉 Finding 也不能洗白。"""

    env = manual_env(asts=[legal_ast()])
    with session_for(env.tenant_id) as db:
        from app.models import RuleSet

        rule_set = db.get(RuleSet, env.rule_set_id)
        run = db.get(RuleCompilationRun, env.run_id)
        finding = make_finding(
            db,
            rule_set,
            run,
            finding_type="duplicate",
            reason_code="semantic_dedup_incomplete",
            blocking=True,
            status="open",
        )
        make_stage(
            db,
            rule_set,
            run,
            stage="semantic_dedup",
            status="degraded",
            payload={"incomplete": True},
        )
        db.commit()
        finding_id = finding.id
    with session_for(env.tenant_id) as db:
        lcs.transition_finding(
            db,
            tenant_id=env.tenant_id,
            finding_id=finding_id,
            target_status="verified_resolved",
            reason_code="verification_passed",
            expected_statuses=("open",),
        )
        db.commit()
    report = expect_preflight_failure(env, "semantic_dedup_incomplete")
    assert "open_blocking_finding" not in report.codes


def test_invariant_field_validation_degraded_blocks_publish() -> None:
    env = manual_env(
        asts=[legal_ast()],
        validator_payload={"field_validation": {"status": "degraded", "plan_digest": "x" * 8}},
    )
    report = expect_preflight_failure(env, "field_validation_degraded")
    detail = [item for item in report.violations if item.code == "field_validation_degraded"][0]
    assert detail.invariant == "ast_validation"


def test_invariant_field_validation_ok_does_not_block() -> None:
    env = manual_env(
        asts=[legal_ast()],
        validator_payload={"field_validation": {"status": "ok", "plan_digest": "x" * 8}},
    )
    report = preflight(env)
    assert "field_validation_degraded" not in report.codes


def test_invariant_empty_field_validation_plan_skipped_does_not_block() -> None:
    env = manual_env(
        asts=[legal_ast()],
        validator_payload={
            "field_validation": {
                "status": "skipped",
                "plan_digest": "x" * 8,
                "plan_nodes": 0,
                "checks": 0,
                "unsupported": 0,
                "unmigrated": 0,
            }
        },
    )
    report = preflight(env)
    assert "field_validation_degraded" not in report.codes


# ============================================================================
# ③ AST validation
# ============================================================================


def test_invariant_ast_validation_red_on_invalid_ast() -> None:
    broken = legal_ast()
    broken.pop("subject")
    env = manual_env(asts=[broken])
    report = expect_preflight_failure(env, "no_publishable_candidates")
    assert "validation_failed" in report.violations[0].details["disabled_reason_codes"]


def test_invariant_ast_validation_red_on_legacy_mode_or_uncompiled() -> None:
    legacy = legal_ast(legacy_uncompiled=True)
    env = manual_env(asts=[legacy])
    with pytest.raises(pub.PublishPreflightFailed) as excinfo:
        manual_publish(env)
    codes = excinfo.value.report.codes
    assert codes == ("no_publishable_candidates",)
    assert "validation_failed" in excinfo.value.report.violations[0].details[
        "disabled_reason_codes"
    ]


def test_invariant_ast_validation_green_for_compiler_ast() -> None:
    report = preflight(publishable())
    assert "ast_validation_failed" not in report.codes
    assert "requires_recompile" not in report.codes


# ============================================================================
# ④ ontology refs
# ============================================================================


def test_invariant_ontology_refs_red_then_green() -> None:
    env = publishable(promote=False)
    with session_for(env.tenant_id) as db:
        rows = list(
            db.execute(
                select(OntologyCandidate).where(
                    OntologyCandidate.tenant_id == env.tenant_id,
                    OntologyCandidate.last_run_id == env.run_id,
                )
            ).scalars()
        )
        assert rows
        for row in rows:
            row.status = "provisional_active"
        db.commit()

    report = expect_preflight_failure(env, "no_publishable_candidates")
    detail = report.violations[0]
    assert detail.invariant == "version_snapshot"
    assert "ontology_ref_provisional_deterministic" in detail.details[
        "disabled_reason_codes"
    ]

    assert promote_ontology(env.tenant_id, env.run_id) > 0
    green = env.preflight()
    assert green.passed, green.as_json()

    outcome = env.publish()
    assert outcome.status == "published"


def test_invariant_ontology_refs_red_on_escalated_collision() -> None:
    env = publishable(promote=False)
    with session_for(env.tenant_id) as db:
        row = db.execute(
            select(OntologyCandidate).where(
                OntologyCandidate.tenant_id == env.tenant_id,
                OntologyCandidate.last_run_id == env.run_id,
            )
        ).scalars().first()
        row.status = "escalated_collision"
        db.commit()
    report = expect_preflight_failure(env, "no_publishable_candidates")
    assert "ontology_ref_escalated" in report.violations[0].details[
        "disabled_reason_codes"
    ]
    assert pub.PLAN_ALIAS_CODES["ontology_collision_escalated"] == "ontology_ref_escalated"


# ============================================================================
# ⑤ execution route
# ============================================================================


@pytest.mark.parametrize(
    ("hint", "route"),
    [
        ("deterministic", "planner.deterministic.v1"),
        ("semantic", "planner.semantic.v1"),
        ("hybrid", "planner.hybrid.v1"),
    ],
)
def test_invariant_execution_route_green_for_every_hint(hint: str, route: str) -> None:
    ast = legal_ast(execution_hint=hint)
    ast["metadata"] = {"execution_route": route}
    env = manual_env(asts=[ast])
    report = preflight(env)
    assert "execution_route_missing" not in report.codes
    outcome = manual_publish(env)
    with session_for(env.tenant_id) as db:
        revision = db.execute(
            select(RuleRevision).where(RuleRevision.rule_set_id == env.rule_set_id)
        ).scalars().one()
        assert revision.canonical_ast["metadata"]["execution_route"] == route
        assert revision.canonical_ast["metadata"]["published_from"]["run_id"] == str(env.run_id)
        assert hash_canonical_ast(revision.canonical_ast) == revision.content_hash
    assert outcome.status == "published"


def test_invariant_execution_route_red_on_invalid_hint() -> None:
    env = manual_env(asts=[legal_ast(execution_hint="telepathy")])
    report = expect_preflight_failure(env, "no_publishable_candidates")
    assert "execution_plan_not_executable" in report.violations[0].details[
        "disabled_reason_codes"
    ]


def test_invariant_execution_route_red_on_metadata_route_mismatch() -> None:
    ast = legal_ast(execution_hint="deterministic")
    ast["metadata"] = {"execution_route": "planner.semantic.v1"}
    env = manual_env(asts=[ast])
    report = expect_preflight_failure(env, "execution_route_missing")
    detail = [item for item in report.violations if item.code == "execution_route_missing"][0]
    assert detail.details["reason"] == "route_mismatch"


def test_publish_injects_route_into_metadata_without_changing_content_hash() -> None:
    """``metadata`` 在 UNHASHED ⇒ 注入路由后内容哈希与候选 AST 的哈希**一致**。"""

    ast = legal_ast()
    env = manual_env(asts=[ast])
    manual_publish(env)
    with session_for(env.tenant_id) as db:
        revision = db.execute(
            select(RuleRevision).where(RuleRevision.rule_set_id == env.rule_set_id)
        ).scalars().one()
        assert revision.content_hash == hash_canonical_ast(ast)
        assert revision.canonical_ast["metadata"]["execution_route"] == "planner.deterministic.v1"


# ============================================================================
# ⑥ 版本快照与哈希（发布成功后）
# ============================================================================


def test_invariant_version_snapshot_created_and_hash_matches() -> None:
    env = publishable(count=2)
    outcome = env.publish()
    assert outcome.status == "published"
    with session_for(env.tenant_id) as db:
        report = pub.assert_version_snapshot(
            db, tenant_id=env.tenant_id, version_id=outcome.version_id
        )
        assert report.passed, report.as_json()
        assert report.checked == (
            "version_snapshot",
            "compat_projection",
            "execution_route",
            "execution_plan",
        )
        version = db.get(RuleSetVersion, outcome.version_id)
        recomputed = lcs.recompute_version_stats(
            db, version.id, tenant_id=env.tenant_id, persist=False
        )
        assert recomputed.content_hash_computed == version.content_hash == outcome.content_hash
        # stats = 成员行计数（E1.2 口径，逐键相等）+ E3.1 的版本级计划事实（发布前定稿）
        stored_stats = dict(version.stats)
        assert {key: stored_stats[key] for key in pub.PLAN_STATS_KEYS} != {
            key: None for key in pub.PLAN_STATS_KEYS
        }
        assert {
            key: value
            for key, value in stored_stats.items()
            if key not in (*pub.PLAN_STATS_KEYS, *pub.CANDIDATE_DISPOSITION_STATS_KEYS)
        } == dict(recomputed.counts)
        assert stored_stats["plan_census"]["plan_set_hash"] == stored_stats["plan_set_hash"]
        items = list(
            db.execute(
                select(RuleSetVersionItem).where(
                    RuleSetVersionItem.rule_set_version_id == version.id
                )
            )
            .scalars()
            .all()
        )
        assert len(items) == 2
        assert version.version_no == 1
        assert version.publish_run_id == env.run_id


def test_assert_version_snapshot_reports_content_hash_mismatch() -> None:
    """版本冻结后只能经维护上下文改哈希 ⇒ 断言必须能报出 ``content_hash_mismatch``。"""

    from app.models.rule_lifecycle_guards import rule_lifecycle_maintenance

    env = publishable()
    outcome = env.publish()
    with session_for(env.tenant_id) as db:
        with rule_lifecycle_maintenance(db):
            db.execute(
                text("UPDATE rule_set_versions SET content_hash = :hash WHERE id = :id"),
                {"hash": "f" * 64, "id": outcome.version_id},
            )
            db.flush()
            report = pub.assert_version_snapshot(
                db, tenant_id=env.tenant_id, version_id=outcome.version_id
            )
        assert "content_hash_mismatch" in report.codes
        db.rollback()

    # 反证：冻结触发器在任何写入路径之外一律拒绝改哈希（否则上面的"改得动"是假的）
    with engine.connect() as conn:
        with pytest.raises(Exception) as frozen:
            conn.execute(
                text("UPDATE rule_set_versions SET content_hash = :hash WHERE id = :id"),
                {"hash": "a" * 64, "id": outcome.version_id},
            )
        assert "frozen" in str(frozen.value).lower() or "immutable" in str(frozen.value).lower()
        conn.rollback()


def test_publish_refuses_publish_without_parser_or_candidates() -> None:
    """没有叶子候选 ⇒ ``no_publishable_candidates``（不是"空版本发布成功"）。"""

    env = manual_env(asts=[], parser_payload={"coverage_gate_passed": True, "run_failed": False})
    report = expect_preflight_failure(env, "no_publishable_candidates")
    assert report.violations[0].invariant == "version_snapshot"


# ============================================================================
# ⑦ 整体回滚（投影失败 ⇒ 零新行；ROLLBACK 不被不可变触发器挡）
# ============================================================================


def _boom(*args, **kwargs):
    raise RuntimeError("injected projection failure")


def test_invariant_rollback_leaves_zero_new_rows(monkeypatch) -> None:
    env = publishable()
    before = table_counts(env.tenant_id)
    monkeypatch.setattr(pub.projection, "project_version", _boom)
    with session_for(env.tenant_id) as db:
        with pytest.raises(pub.ProjectionFailed):
            pub.publish_run(
                db,
                tenant_id=env.tenant_id,
                rule_set_id=env.rule_set_id,
                run_id=env.run_id,
                mode="on",
                actor="tester",
            )
        db.rollback()
    after = table_counts(env.tenant_id)
    assert diff_counts(before, after) == {}
    # run 仍是 resolving（没有被"半发布"改成 ready_to_publish / published）
    with session_for(env.tenant_id) as db:
        assert db.get(RuleCompilationRun, env.run_id).status == "resolving"


def test_retry_after_projection_failure_publishes_exactly_once(monkeypatch) -> None:
    """投影失败后重试（投影恢复）⇒ 恰好发布一次，事务边界没有被撕裂。"""

    env = publishable()
    monkeypatch.setattr(pub.projection, "project_version", _boom)
    with session_for(env.tenant_id) as db:
        with pytest.raises(pub.ProjectionFailed):
            pub.publish_run(
                db,
                tenant_id=env.tenant_id,
                rule_set_id=env.rule_set_id,
                run_id=env.run_id,
                mode="on",
            )
        db.rollback()
    monkeypatch.undo()
    outcome = env.publish()
    assert outcome.status == "published"
    assert len(env.versions()) == 1
    assert len(env.live_rules()) == 1


def test_publish_rollback_not_blocked_by_immutable_triggers(monkeypatch) -> None:
    """取证：整批 INSERT 后 ROLLBACK 不触发不可变触发器；触发器本身"有牙齿"。"""

    env = publishable()
    before = table_counts(env.tenant_id)
    monkeypatch.setattr(pub.projection, "project_version", _boom)
    with session_for(env.tenant_id) as db:
        with pytest.raises(pub.ProjectionFailed) as excinfo:
            pub.publish_run(
                db,
                tenant_id=env.tenant_id,
                rule_set_id=env.rule_set_id,
                run_id=env.run_id,
                mode="on",
            )
        assert "immutable" not in str(excinfo.value).lower()
        db.rollback()
    assert diff_counts(before, table_counts(env.tenant_id)) == {}

    # 反证：不可变触发器在该库上**是活的**（否则上面的"没被挡"毫无意义）
    with engine.connect() as conn:
        with pytest.raises(Exception) as trigger_error:
            conn.execute(
                text("UPDATE rule_revisions SET revision_no = revision_no WHERE tenant_id = :t"),
                {"t": env.tenant_id},
            )
        assert "immutable" in str(trigger_error.value).lower()
        conn.rollback()


def test_publish_rollback_restores_previous_published_version(monkeypatch) -> None:
    """同规则集里的第二版发布失败 ⇒ 第一版仍是唯一 published，且没有留下 draft 残骸。"""

    env = publishable()
    first = env.publish()
    assert first.status == "published"
    second = add_run(
        env,
        asts=[legal_ast(atomic_id="atomic.second_publish", statement="second version rule")],
    )

    monkeypatch.setattr(pub.projection, "project_version", _boom)
    with session_for(env.tenant_id) as db:
        with pytest.raises(pub.ProjectionFailed):
            pub.publish_run(
                db,
                tenant_id=env.tenant_id,
                rule_set_id=env.rule_set_id,
                run_id=second.run_id,
                mode="on",
            )
        db.rollback()

    with session_for(env.tenant_id) as db:
        versions = list(
            db.execute(
                select(RuleSetVersion).where(RuleSetVersion.rule_set_id == env.rule_set_id)
            )
            .scalars()
            .all()
        )
        assert [item.version_no for item in versions] == [1]
        assert versions[0].status == "published"
        assert versions[0].id == first.version_id
        assert len(live_rules(env.tenant_id, env.rule_set_id)) == 1


# ============================================================================
# 并发
# ============================================================================


def test_concurrent_publish_only_one_succeeds(monkeypatch) -> None:
    env = publishable()
    started = threading.Event()
    release = threading.Event()
    attempting = threading.Event()
    real_project = proj.project_version

    def slow_project(*args, **kwargs):
        started.set()
        release.wait(20)
        return real_project(*args, **kwargs)

    monkeypatch.setattr(pub.projection, "project_version", slow_project)
    results: dict[str, Any] = {}

    def first_worker() -> None:
        with session_for(env.tenant_id) as db:
            try:
                results["first"] = pub.publish_run(
                    db,
                    tenant_id=env.tenant_id,
                    rule_set_id=env.rule_set_id,
                    run_id=env.run_id,
                    mode="on",
                    actor="first",
                )
                db.commit()
            except Exception as exc:  # pragma: no cover - 首个必须成功
                db.rollback()
                results["first_error"] = exc

    def second_worker() -> None:
        with session_for(env.tenant_id) as db:
            attempting.set()
            try:
                results["second"] = pub.publish_run(
                    db,
                    tenant_id=env.tenant_id,
                    rule_set_id=env.rule_set_id,
                    run_id=env.run_id,
                    mode="on",
                    actor="second",
                )
                db.commit()
            except lcs.LifecycleError as exc:
                db.rollback()
                results["second_error"] = exc

    first = threading.Thread(target=first_worker, name="publish-first")
    second = threading.Thread(target=second_worker, name="publish-second")
    first.start()
    assert started.wait(20), "第一个发布没有进入投影阶段"
    second.start()
    assert attempting.wait(20)
    time.sleep(0.4)  # 让第二个事务阻塞在规则集行锁上
    release.set()
    first.join(30)
    second.join(30)
    assert not first.is_alive() and not second.is_alive()
    assert "first_error" not in results, results.get("first_error")
    assert results["first"].status == "published"
    error = results.get("second_error")
    assert error is not None, "并发第二个发布必须被拒"
    assert getattr(error, "code", "") in ("another_publish_in_progress", "version_not_draft")
    with session_for(env.tenant_id) as db:
        versions = list(
            db.execute(
                select(RuleSetVersion).where(RuleSetVersion.rule_set_id == env.rule_set_id)
            )
            .scalars()
            .all()
        )
        assert len(versions) == 1


def test_second_publish_of_same_run_is_rejected() -> None:
    env = publishable()
    env.publish()
    before = table_counts(env.tenant_id)
    with session_for(env.tenant_id) as db:
        with pytest.raises(lcs.ConcurrentStateChange) as excinfo:
            pub.publish_run(
                db,
                tenant_id=env.tenant_id,
                rule_set_id=env.rule_set_id,
                run_id=env.run_id,
                mode="on",
            )
        assert excinfo.value.code == "another_publish_in_progress"
        db.rollback()
    assert diff_counts(before, table_counts(env.tenant_id)) == {}


# ============================================================================
# 投影映射（不变量⑧）与叶子候选
# ============================================================================


def test_projection_marks_source_version_and_hash() -> None:
    env = publishable()
    outcome = env.publish()
    rows = env.live_rules()
    assert len(rows) == 1
    provenance = rows[0].provenance
    assert provenance["source_type"] == proj.PROJECTION_SOURCE_TYPE
    assert provenance["source_version_id"] == str(outcome.version_id)
    assert provenance["content_hash"] == outcome.content_hash
    assert provenance[proj.PROJECTION_KEY]["execution_route"] == "planner.deterministic.v1"
    with session_for(env.tenant_id) as db:
        drift = proj.detect_projection_drift(
            db, tenant_id=env.tenant_id, version_id=outcome.version_id
        )
        assert drift.ok, drift.entries
    assert outcome.projection.created == 1


def test_projection_second_version_disables_absent_rules() -> None:
    """版本＝事实源：本版没有、上一版投影出来的行 ⇒ ``enabled=False``（行保留）。"""

    env = manual_env(
        asts=[legal_ast(atomic_id="atomic.keep"), legal_ast(atomic_id="atomic.drop")]
    )
    first = manual_publish(env)
    assert len(live_rules(env.tenant_id, env.rule_set_id)) == 2

    second_env = add_run(env, asts=[legal_ast(atomic_id="atomic.keep")])
    outcome = manual_publish(second_env)
    assert outcome.version_no == 2
    assert outcome.projection.disabled == 1
    rows = {row.rule_no: row for row in live_rules(env.tenant_id, env.rule_set_id)}
    assert len(rows) == 2  # 行不删除（审计事实）
    disabled = [row for row in rows.values() if not row.enabled]
    assert len(disabled) == 1
    assert disabled[0].provenance[proj.PROJECTION_KEY]["disabled_by_version_id"] == str(
        outcome.version_id
    )
    assert first.status == "published"
    with session_for(env.tenant_id) as db:
        superseded = db.get(RuleSetVersion, first.version_id)
        assert superseded.status == "superseded"


def test_leaf_candidates_only_are_published() -> None:
    env = manual_env(asts=[legal_ast()])
    with session_for(env.tenant_id) as db:
        from app.models import RuleSet

        rule_set = db.get(RuleSet, env.rule_set_id)
        run = db.get(RuleCompilationRun, env.run_id)
        parent = db.get(CandidateRuleRevision, env.candidate_ids[0])
        child = make_candidate(
            db,
            rule_set,
            run,
            candidate_no=2,
            ast=legal_ast(atomic_id="atomic.child", statement="child rule"),
            status="accepted",
            parent_candidate_id=parent.id,
        )
        db.commit()
        child_id = child.id
    with session_for(env.tenant_id) as db:
        leaves = pub._leaf_members(
            db,
            tenant_id=env.tenant_id,
            rule_set_id=env.rule_set_id,
            run_id=env.run_id,
        )
    assert [item.candidate_id for item in leaves] == [child_id]
    outcome = manual_publish(env)
    assert outcome.candidates == 1
    with session_for(env.tenant_id) as db:
        identities = list(
            db.execute(
                select(RuleIdentity).where(RuleIdentity.rule_set_id == env.rule_set_id)
            )
            .scalars()
            .all()
        )
        assert [item.rule_key for item in identities] == ["v2.atomic.child"]


def test_group_membership_validation_rejects_bad_threshold() -> None:
    asts = [
        legal_ast(
            atomic_id="atomic.g1",
            statement="one",
            group_id="group.alpha",
            group_kind="at_least",
            quantifier="at_least",
            at_least_n=5,
        ),
        legal_ast(
            atomic_id="atomic.g2",
            statement="two",
            group_id="group.alpha",
            group_kind="at_least",
            quantifier="at_least",
            at_least_n=5,
        ),
    ]
    env = manual_env(asts=asts)
    report = expect_preflight_failure(env, "no_publishable_candidates")
    assert "group_structure_invalid" in report.violations[0].details[
        "disabled_reason_codes"
    ]


def test_group_revision_and_items_created_on_publish() -> None:
    asts = [
        legal_ast(
            atomic_id="atomic.g1",
            statement="one",
            group_id="group.alpha",
            group_kind="and",
            quantifier="all",
        ),
        legal_ast(
            atomic_id="atomic.g2",
            statement="two",
            group_id="group.alpha",
            group_kind="and",
            quantifier="all",
        ),
    ]
    env = manual_env(asts=asts)
    outcome = manual_publish(env)
    assert outcome.groups == 1
    assert outcome.item_total == 3  # 2 条规则 + 1 个组
    with session_for(env.tenant_id) as db:
        group = db.execute(
            select(RuleGroupRevision).where(RuleGroupRevision.rule_set_id == env.rule_set_id)
        ).scalars().one()
        assert group.logic == "all" and group.threshold is None
        items = list(
            db.execute(
                select(RuleGroupRevisionItem)
                .where(RuleGroupRevisionItem.group_revision_id == group.id)
                .order_by(RuleGroupRevisionItem.ordinal)
            )
            .scalars()
            .all()
        )
        assert len(items) == 2
        version_items = list(
            db.execute(
                select(RuleSetVersionItem).where(
                    RuleSetVersionItem.rule_set_version_id == outcome.version_id
                )
            )
            .scalars()
            .all()
        )
        assert len(version_items) == 3
        assert sum(1 for item in version_items if item.rule_group_revision_id) == 1
        snapshot = pub.assert_version_snapshot(
            db, tenant_id=env.tenant_id, version_id=outcome.version_id
        )
        assert snapshot.passed, snapshot.as_json()


def test_group_execution_hint_inconsistency_is_rejected() -> None:
    asts = [
        legal_ast(
            atomic_id="atomic.g1",
            statement="one",
            group_id="group.beta",
            group_kind="and",
            quantifier="all",
        ),
        legal_ast(
            atomic_id="atomic.g2",
            statement="two",
            group_id="group.beta",
            group_kind="and",
            quantifier="all",
            execution_hint="semantic",
        ),
    ]
    env = manual_env(asts=asts)
    report = expect_preflight_failure(env, "no_publishable_candidates")
    assert "group_structure_invalid" in report.violations[0].details[
        "disabled_reason_codes"
    ]


def test_duplicate_identity_in_batch_keeps_one_stable_candidate() -> None:
    asts = [legal_ast(atomic_id="atomic.same"), legal_ast(atomic_id="atomic.same", statement="dup")]
    env = manual_env(asts=asts)
    outcome = manual_publish(env)
    assert outcome.candidates == 2
    assert outcome.enabled_count == 1
    assert outcome.disabled_count == 1
    with session_for(env.tenant_id) as db:
        items = list(
            db.execute(
                select(RuleSetVersionItem)
                .where(RuleSetVersionItem.rule_set_version_id == outcome.version_id)
                .order_by(RuleSetVersionItem.ordinal)
            ).scalars()
        )
        version = db.get(RuleSetVersion, outcome.version_id)
    assert [item.enabled for item in items] == [True, False]
    assert version.stats["disabled_by_reason"]["duplicate_identity_in_batch"] == 1


# ============================================================================
# 影子材料 / 开关档 / rule_no 复用
# ============================================================================


def test_shadow_artifact_run_is_rejected() -> None:
    env = manual_env(asts=[legal_ast()], extractor_version="legacy-v1")
    with session_for(env.tenant_id) as db:
        with pytest.raises(pub.ShadowArtifactNotPublishable):
            pub.publish_run(
                db,
                tenant_id=env.tenant_id,
                rule_set_id=env.rule_set_id,
                run_id=env.run_id,
                mode="on",
            )
        db.rollback()


def test_shadow_metadata_task_marks_artifact_as_shadow() -> None:
    env = manual_env(asts=[legal_ast()])
    with session_for(env.tenant_id) as db:
        artifact = db.get(RuleSourceArtifact, env.artifact_id)
        artifact.source_metadata = {"shadow": {"task": "E1.3"}}
        db.commit()
    with session_for(env.tenant_id) as db:
        with pytest.raises(pub.ShadowArtifactNotPublishable):
            pub.publish_run(
                db,
                tenant_id=env.tenant_id,
                rule_set_id=env.rule_set_id,
                run_id=env.run_id,
                mode="on",
            )
        db.rollback()


def test_publish_off_raises_and_writes_nothing() -> None:
    env = publishable()
    before = table_counts(env.tenant_id)
    with session_for(env.tenant_id) as db:
        with pytest.raises(pub.PublishDisabled) as excinfo:
            pub.publish_run(
                db,
                tenant_id=env.tenant_id,
                rule_set_id=env.rule_set_id,
                run_id=env.run_id,
                mode="off",
            )
        assert excinfo.value.code == "publish_v2_mode_off"
        db.rollback()
    assert diff_counts(before, table_counts(env.tenant_id)) == {}


def test_publish_shadow_writes_no_version_and_returns_would_publish() -> None:
    env = publishable(promote=False)
    with session_for(env.tenant_id) as db:
        rows = list(
            db.execute(
                select(OntologyCandidate).where(
                    OntologyCandidate.tenant_id == env.tenant_id,
                    OntologyCandidate.last_run_id == env.run_id,
                )
            ).scalars()
        )
        assert rows
        for row in rows:
            row.status = "provisional_active"
        db.commit()
    before = table_counts(env.tenant_id)
    with session_for(env.tenant_id) as db:
        outcome = pub.publish_run(
            db,
            tenant_id=env.tenant_id,
            rule_set_id=env.rule_set_id,
            run_id=env.run_id,
            mode="shadow",
        )
        db.rollback()
    assert isinstance(outcome, pub.ShadowPublishOutcome)
    assert outcome.would_publish is False
    assert "no_publishable_candidates" in outcome.report.codes
    assert "ontology_ref_provisional_deterministic" in outcome.report.violations[0].details[
        "disabled_reason_codes"
    ]
    assert diff_counts(before, table_counts(env.tenant_id)) == {}

    green = publishable()
    with session_for(green.tenant_id) as db:
        preview = pub.publish_run(
            db,
            tenant_id=green.tenant_id,
            rule_set_id=green.rule_set_id,
            run_id=green.run_id,
            mode="shadow",
        )
        db.rollback()
    assert preview.would_publish is True
    assert preview.as_payload()["shadow"] is True


def test_publish_reuses_rule_no_from_allocate_path() -> None:
    env = publishable()
    outcome = env.publish()
    with session_for(env.tenant_id) as db:
        identity = db.execute(
            select(RuleIdentity).where(RuleIdentity.rule_set_id == env.rule_set_id)
        ).scalars().one()
        row = db.execute(
            select(Rule).where(Rule.rule_set_id == env.rule_set_id)
        ).scalars().one()
        assert row.rule_no == identity.rule_no
        assert row.status == "confirmed" and row.enabled is True
        rule_set = rule_service.get_rule_set(db, env.tenant_id, env.rule_set_id)
        assert rule_set.next_rule_no == identity.rule_no + 1
    assert outcome.revisions_created == 1


def test_revision_reused_when_identity_and_content_unchanged() -> None:
    """同规则集 + 同身份 + 同内容 ⇒ 复用修订（不制造不可变行的重复追加）。"""

    env = publishable()
    first = env.publish()
    with session_for(env.tenant_id) as db:
        identity = db.execute(
            select(RuleIdentity).where(RuleIdentity.rule_set_id == env.rule_set_id)
        ).scalars().one()
        revision = db.execute(
            select(RuleRevision).where(RuleRevision.rule_identity_id == identity.id)
        ).scalars().one()
        # 手工造第二个 run（同规则集、同叶子候选内容）来模拟"重发同一内容"
        from app.models import RuleSet

        rule_set = db.get(RuleSet, env.rule_set_id)
        artifact = make_artifact(db, rule_set, extractor_version=COMPILER_EXTRACTOR_VERSION)
        run = make_run(db, rule_set, artifact, status="resolving")
        make_candidate(
            db,
            rule_set,
            run,
            candidate_no=1,
            ast=dict(revision.canonical_ast),
            status="accepted",
        )
        make_stage(
            db,
            rule_set,
            run,
            stage=PARSER_STAGE,
            status="ok",
            payload={"coverage_gate_passed": True, "run_failed": False},
        )
        db.commit()
        run_id = run.id
    with session_for(env.tenant_id) as db:
        outcome = pub.publish_run(
            db,
            tenant_id=env.tenant_id,
            rule_set_id=env.rule_set_id,
            run_id=run_id,
            mode="on",
            actor="tester",
        )
        db.commit()
    assert outcome.revisions_created == 0
    assert outcome.version_no == 2
    assert outcome.superseded_version_ids == (first.version_id,)
    with session_for(env.tenant_id) as db:
        revisions = list(
            db.execute(
                select(RuleRevision).where(RuleRevision.rule_set_id == env.rule_set_id)
            )
            .scalars()
            .all()
        )
        assert len(revisions) == 1


def test_republishing_old_content_reuses_revision_without_snapshot_violation() -> None:
    """E8.3 的"以旧内容重发"路径：复用旧修订**不得**触发快照违例（合法语义）。"""

    env = manual_env(asts=[legal_ast(atomic_id="atomic.roll", statement="v1 内容")])
    first = manual_publish(env)
    assert first.status == "published"
    second_run = add_run(
        env, asts=[legal_ast(atomic_id="atomic.roll", statement="v2 内容")]
    )
    second = manual_publish(second_run)
    assert second.version_no == 2 and second.revisions_created == 1
    # 第三版回到 v1 的内容 ⇒ 复用 revision#1（不可变追加语义下不新建行）
    third_run = add_run(
        env, asts=[legal_ast(atomic_id="atomic.roll", statement="v1 内容")]
    )
    third = manual_publish(third_run)
    assert third.status == "published" and third.revisions_created == 0
    with session_for(env.tenant_id) as db:
        revisions = list(
            db.execute(
                select(RuleRevision).where(RuleRevision.rule_set_id == env.rule_set_id)
            )
            .scalars()
            .all()
        )
        assert len(revisions) == 2  # 两个内容各一行，不重复追加
        report = pub.assert_version_snapshot(
            db, tenant_id=env.tenant_id, version_id=third.version_id
        )
        assert report.passed, report.as_json()
        assert "revision_reused" in {item["code"] for item in report.warnings}


def test_coverage_stats_persist_across_recompute() -> None:
    env = publishable()
    env.publish()
    with session_for(env.tenant_id) as db:
        parser = db.execute(
            text(
                "SELECT payload FROM rule_compilation_stages "
                "WHERE run_id = :run_id AND stage = 'parser' AND candidate_id IS NULL "
                "ORDER BY attempt DESC LIMIT 1"
            ),
            {"run_id": env.run_id},
        ).scalar_one()
        result = lcs.recompute_run_stats(db, env.run_id, tenant_id=env.tenant_id, persist=True)
        assert result.counts["source_blocks"] == int(parser["source_blocks"])
        assert result.counts["source_blocks_covered"] == int(parser["source_blocks_covered"])
        db.flush()
        run = db.get(RuleCompilationRun, env.run_id)
        assert run.stats["source_blocks"] == int(parser["source_blocks"])


# ============================================================================
# 依赖方向 / 零 commit 守卫（不变量⑦⑧的源码级牙齿）
# ============================================================================


def service_source_scan(path: Path) -> dict[str, int]:
    """扫描服务文件：``.commit`` 调用数 / ``update_rule``/``delete_rule`` 引用数。"""

    tree = py_ast.parse(Path(path).read_text(encoding="utf-8"))
    counts = {"commit": 0, "reverse_write": 0, "rule_service_import": 0}
    for node in py_ast.walk(tree):
        if isinstance(node, py_ast.Attribute):
            if node.attr == "commit":
                counts["commit"] += 1
            if node.attr in ("update_rule", "delete_rule"):
                counts["reverse_write"] += 1
        elif isinstance(node, py_ast.Import):
            for alias in node.names:
                if alias.name.endswith("rule_service"):
                    counts["rule_service_import"] += 1
        elif isinstance(node, py_ast.ImportFrom):
            module = node.module or ""
            if module.endswith("rule_service"):
                counts["rule_service_import"] += 1
            for alias in node.names:
                if alias.name in ("update_rule", "delete_rule"):
                    counts["reverse_write"] += 1
    return counts


def test_publish_service_never_commits(tmp_path: Path) -> None:
    scan = service_source_scan(SERVICES_DIR / "rule_publish_service.py")
    assert scan["commit"] == 0, scan
    # 有牙齿：注入一行 db.commit() 的副本必须被扫出来
    dirty = tmp_path / "rule_publish_service_dirty.py"
    dirty.write_text(
        (SERVICES_DIR / "rule_publish_service.py").read_text(encoding="utf-8")
        + "\n\ndef _leak(db):\n    db.commit()\n",
        encoding="utf-8",
    )
    assert service_source_scan(dirty)["commit"] == 1


def test_publish_service_has_no_reverse_write_path() -> None:
    for name in ("rule_publish_service.py", "rule_projection.py"):
        scan = service_source_scan(SERVICES_DIR / name)
        assert scan["reverse_write"] == 0, (name, scan)


# ============================================================================
# C5：9 个端点的契约（权限 / 状态码 / 跨租户 404 / 409 逐条违例）
# ============================================================================

PUBLISH_MODE_KEY = "rules.publish_v2_mode"
PARSER_MODE_KEY = "rules.parser_v2_mode"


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
    from app.models import AuthSession

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with session_for(tenant_id) as db:
        user = UserAccount(
            name=f"{role} 发布测试",
            email_normalized=email,
            phone_e164=f"+86139{uuid.uuid4().int % 100_000_000:08d}",
            password_hash=hash_password("DocGraph2026"),
            email_verified_at=now,
        )
        db.add(user)
        db.flush()
        db.add(
            TenantMembership(
                tenant_id=tenant_id, user_id=user.id, role=role, status="active"
            )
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
        tenant = Tenant(name=f"publish-api-{uuid.uuid4().hex[:8]}", status="active")
        db.add(tenant)
        db.commit()
        return tenant.id


@pytest.fixture(scope="module")
def api_admin(api_tenant: uuid.UUID) -> ApiAuth:
    return make_api_auth(api_tenant, "tenant_admin", f"pub-admin-{uuid.uuid4().hex[:6]}@example.com")


@pytest.fixture(scope="module")
def api_viewer(api_tenant: uuid.UUID) -> ApiAuth:
    return make_api_auth(api_tenant, "viewer", f"pub-viewer-{uuid.uuid4().hex[:6]}@example.com")


@pytest.fixture(scope="module")
def api_client(world: World):  # noqa: F811
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:
        yield client


@pytest.fixture(autouse=True)
def _default_api_flags(api_tenant: uuid.UUID) -> None:
    """端点用例的**默认开关档**（`parser_v2_mode=on` + `publish_v2_mode=on`）。

    目的：**禁止用例之间靠"上一个用例写了什么"存活**（残留依赖）。需要其它档位
    （off / shadow / canary）的用例在用例体内显式覆盖并在 ``finally`` 里恢复；
    单独跑任何一个用例都必须成立。
    """

    set_settings(
        api_tenant, {PARSER_MODE_KEY: "on", PUBLISH_MODE_KEY: "on", "pipeline.canary_percent": 0}
    )


@pytest.fixture(autouse=True)
def _fake_llm_client(monkeypatch):
    """端点用例不依赖 ``.env`` 里的 LLM 凭据：TX1 的 model_snapshot 用假客户端。

    ``begin_compilation`` 会用 ``get_llm_client()`` 造模型快照（**不发网络请求**）；
    假客户端让"零网络、零真实模型"这条纪律不依赖运行环境（否则在没有
    ``backend/.env``/``LLM_API_KEY`` 的机器上会退化成 500）。
    """

    from app.services import rule_compiler as rc
    from rule_compiler_world import FakeLLM

    monkeypatch.setattr(rc, "_resolve_llm", lambda llm=None: llm or FakeLLM([]))
    yield


def auth_headers(client, auth: ApiAuth) -> dict[str, str]:
    client.cookies.clear()
    client.cookies.set("docgraph_session", auth.session_token)
    return {"X-CSRF-Token": auth.csrf_token}


def api_run(*, tenant_id: uuid.UUID, promote: bool = True, count: int = 1) -> Env:
    """端点的可发布世界：真实编译 + （可选）本体晋升。"""

    env = publishable(count=count, tenant_id=tenant_id, promote=promote)
    return env


# ---------------------------------------------------------------- ① compilations


def test_post_compilations_creates_run_and_is_idempotent(api_client, api_admin, monkeypatch) -> None:
    from app.routers import rule_versions

    monkeypatch.setattr(rule_versions, "COMPILATION_RUNNER", lambda capture: None)
    set_settings(api_admin.tenant_id, {PARSER_MODE_KEY: "on"})
    env = api_run(tenant_id=api_admin.tenant_id)
    headers = auth_headers(api_client, api_admin)

    forced = api_client.post(
        f"/api/rule-sets/{env.rule_set_id}/compilations",
        headers=headers,
        json={"force": True},
    )
    assert forced.status_code == 202, forced.text
    body = forced.json()
    assert body["duplicate"] is False
    # 如实回报响应时点的 run 状态：TX1 后是 parsing（后台再推进），不是 resolving
    assert body["state"] == "parsing"
    new_run_id = uuid.UUID(body["run_id"])
    assert new_run_id != env.run_id
    with session_for(api_admin.tenant_id) as db:
        assert db.get(RuleCompilationRun, new_run_id).status == "parsing"

    again = api_client.post(
        f"/api/rule-sets/{env.rule_set_id}/compilations",
        headers=headers,
        json={},
    )
    assert again.status_code == 202, again.text
    assert again.json()["duplicate"] is True
    assert uuid.UUID(again.json()["run_id"]) == new_run_id  # 命中同一幂等键的未终结 run


def test_post_compilations_ignores_retired_mode_knob(api_client, api_admin, monkeypatch) -> None:
    from app.routers import rule_versions

    monkeypatch.setattr(rule_versions, "COMPILATION_RUNNER", lambda capture: None)
    env = api_run(tenant_id=api_admin.tenant_id)
    set_settings(api_admin.tenant_id, {PARSER_MODE_KEY: "off"})
    try:
        response = api_client.post(
            f"/api/rule-sets/{env.rule_set_id}/compilations",
            headers=auth_headers(api_client, api_admin),
            json={"force": True},
        )
        assert response.status_code == 202, response.text
        run_id = uuid.UUID(response.json()["run_id"])
        with session_for(api_admin.tenant_id) as db:
            snapshot = db.get(RuleCompilationRun, run_id).feature_flags_snapshot
            assert snapshot["finalized_product_path"] is True
            assert snapshot["flags"][PARSER_MODE_KEY]["effective"] == "on"
    finally:
        set_settings(api_admin.tenant_id, {PARSER_MODE_KEY: "on"})


def test_post_compilations_unknown_skill_returns_400(api_client, api_admin, monkeypatch) -> None:
    from app.routers import rule_versions

    monkeypatch.setattr(rule_versions, "COMPILATION_RUNNER", lambda capture: None)
    env = api_run(tenant_id=api_admin.tenant_id)
    response = api_client.post(
        f"/api/rule-sets/{env.rule_set_id}/compilations",
        headers=auth_headers(api_client, api_admin),
        json={"skill_ids": [str(uuid.uuid4())]},
    )
    assert response.status_code == 400
    assert response.json()["detail"]["error"] == "unknown_skill_id"


def test_post_compilations_internal_failure_is_500_not_503(
    api_client, api_admin, monkeypatch
) -> None:
    """TX1 内部失败（``begin_compilation`` 返回 None）不得冒充"开关关着"（503）。"""

    from app.routers import rule_versions

    monkeypatch.setattr(rule_versions, "COMPILATION_RUNNER", lambda capture: None)
    set_settings(api_admin.tenant_id, {PARSER_MODE_KEY: "on"})
    env = api_run(tenant_id=api_admin.tenant_id)  # 先建世界（别把编译器本身打桩）
    monkeypatch.setattr(rule_versions.rc, "begin_compilation", lambda *a, **k: None)
    response = api_client.post(
        f"/api/rule-sets/{env.rule_set_id}/compilations",
        headers=auth_headers(api_client, api_admin),
        json={},
    )
    assert response.status_code == 500
    detail = response.json()["detail"]
    assert detail["error"] == "compilation_start_failed"
    assert detail["parser_v2_mode"] == "on"


# ---------------------------------------------------------------- ② 运行详情


def test_get_compilation_returns_stages_and_coverage(api_client, api_admin) -> None:
    env = api_run(tenant_id=api_admin.tenant_id)
    response = api_client.get(
        f"/api/rule-compilations/{env.run_id}",
        headers=auth_headers(api_client, api_admin),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["run"]["status"] == "resolving"
    assert body["run"]["pipeline_version"]
    assert any(stage["stage"] == PARSER_STAGE for stage in body["stages"])
    assert body["coverage"]["gate_passed"] is True
    assert body["coverage"]["blocks_total"] >= 1
    assert body["candidates"]["accepted"] == 1
    assert body["candidates"]["total"] == 1
    assert body["flags_snapshot"]


# ---------------------------------------------------------------- ③ findings


def test_get_compilation_findings_filters_and_pagination(api_client, api_admin) -> None:
    env = api_run(tenant_id=api_admin.tenant_id)
    with session_for(api_admin.tenant_id) as db:
        from app.models import RuleSet

        rule_set = db.get(RuleSet, env.rule_set_id)
        run = db.get(RuleCompilationRun, env.run_id)
        for index in range(3):
            make_finding(
                db,
                rule_set,
                run,
                finding_type="conflict",
                reason_code="boundary_overlap",
                blocking=True,
                status="open",
                target_ref=f"target-{index}",
            )
        make_finding(
            db,
            rule_set,
            run,
            finding_type="duplicate",
            reason_code="same_structure",
            blocking=False,
            status="open",
            target_ref="target-dup",
        )
        db.commit()
    headers = auth_headers(api_client, api_admin)
    page = api_client.get(
        f"/api/rule-compilations/{env.run_id}/findings",
        headers=headers,
        params={"blocking": True, "type": "conflict", "limit": 2},
    )
    assert page.status_code == 200, page.text
    body = page.json()
    assert len(body["items"]) == 2
    assert body["truncated"] is True and body["next_cursor"]
    assert all(item["blocking"] and item["type"] == "conflict" for item in body["items"])

    page2 = api_client.get(
        f"/api/rule-compilations/{env.run_id}/findings",
        headers=headers,
        params={"blocking": True, "type": "conflict", "limit": 2, "cursor": body["next_cursor"]},
    )
    assert page2.status_code == 200
    assert len(page2.json()["items"]) == 1

    bad = api_client.get(
        f"/api/rule-compilations/{env.run_id}/findings",
        headers=headers,
        params={"cursor": "not-a-cursor"},
    )
    assert bad.status_code == 422


def test_rule_set_finding_filters_and_bulk_resolution_are_strictly_isolated(
    api_client, api_admin
) -> None:
    env = api_run(tenant_id=api_admin.tenant_id)
    foreign = api_run(tenant_id=api_admin.tenant_id)
    with session_for(api_admin.tenant_id) as db:
        from app.models import RuleSet

        rule_set = db.get(RuleSet, env.rule_set_id)
        run = db.get(RuleCompilationRun, env.run_id)
        local = [
            make_finding(
                db,
                rule_set,
                run,
                finding_type="uncertainty",
                reason_code="same_semantic_gap",
                blocking=True,
                status="open",
                target_ref=f"local-{index}",
            )
            for index in range(2)
        ]
        other_local = make_finding(
            db,
            rule_set,
            run,
            finding_type="uncertainty",
            reason_code="ambiguous_scope",
            blocking=True,
            status="open",
            target_ref="local-other-reason",
        )
        foreign_set = db.get(RuleSet, foreign.rule_set_id)
        foreign_run = db.get(RuleCompilationRun, foreign.run_id)
        foreign_finding = make_finding(
            db,
            foreign_set,
            foreign_run,
            finding_type="uncertainty",
            reason_code="same_semantic_gap",
            blocking=True,
            status="open",
            target_ref="foreign",
        )
        db.commit()
        local_ids = [str(item.id) for item in local]
        other_local_id = str(other_local.id)
        foreign_id = str(foreign_finding.id)

    headers = auth_headers(api_client, api_admin)
    listed = api_client.get(
        f"/api/rule-sets/{env.rule_set_id}/findings",
        headers=headers,
        params={"status": "open", "type": "uncertainty", "reason_code": "same_semantic_gap"},
    )
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["rule_set_id"] == str(env.rule_set_id)
    assert body["run_id"] == str(env.run_id)
    assert set(local_ids).issubset({item["id"] for item in body["items"]})
    assert foreign_id not in {item["id"] for item in body["items"]}
    assert body["facets"]["reason_code"]["same_semantic_gap"] == 2

    limited = api_client.get(
        f"/api/rule-sets/{env.rule_set_id}/findings",
        headers=headers,
        params={
            "status": "open",
            "type": "uncertainty",
            "reason_code": "same_semantic_gap",
            "limit": 1,
        },
    )
    assert limited.status_code == 200, limited.text
    assert len(limited.json()["items"]) == 1
    assert limited.json()["total"] == 2
    assert limited.json()["truncated"] is True

    cross = api_client.post(
        f"/api/rule-sets/{env.rule_set_id}/findings/bulk-resolve",
        headers=headers,
        json={
            "finding_ids": [local_ids[0], foreign_id],
            "action": "reject",
            "filters": {"status": "open", "reason_code": "same_semantic_gap"},
        },
    )
    assert cross.status_code == 409
    with session_for(api_admin.tenant_id) as db:
        assert db.get(RuleFinding, uuid.UUID(local_ids[0])).status == "open"

    mixed = api_client.post(
        f"/api/rule-sets/{env.rule_set_id}/findings/bulk-resolve",
        headers=headers,
        json={
            "finding_ids": [local_ids[0], other_local_id],
            "action": "reject",
            "filters": {"status": "open", "type": "uncertainty"},
        },
    )
    assert mixed.status_code == 409
    assert mixed.json()["detail"]["mixed_reasons"] == [
        "ambiguous_scope",
        "same_semantic_gap",
    ]

    resolved = api_client.post(
        f"/api/rule-sets/{env.rule_set_id}/findings/bulk-resolve",
        headers=headers,
        json={
            "finding_ids": local_ids,
            "action": "reject",
            "filters": {
                "status": "open",
                "type": "uncertainty",
                "reason_code": "same_semantic_gap",
            },
        },
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["resolved"] == 2
    with session_for(api_admin.tenant_id) as db:
        assert {
            db.get(RuleFinding, uuid.UUID(item)).status for item in local_ids
        } == {"rejected"}
        assert db.get(RuleFinding, uuid.UUID(foreign_id)).status == "open"


# ---------------------------------------------------------------- ④ resolve


def test_post_finding_resolve_writes_resolution_and_transitions(api_client, api_admin) -> None:
    env = api_run(tenant_id=api_admin.tenant_id)
    with session_for(api_admin.tenant_id) as db:
        from app.models import RuleSet

        rule_set = db.get(RuleSet, env.rule_set_id)
        run = db.get(RuleCompilationRun, env.run_id)
        finding = make_finding(
            db,
            rule_set,
            run,
            finding_type="uncertainty",
            reason_code="low_confidence_match",
            blocking=True,
            status="open",
        )
        db.commit()
        finding_id = finding.id
    headers = auth_headers(api_client, api_admin)
    ok = api_client.post(
        f"/api/rule-findings/{finding_id}/resolve",
        headers=headers,
        json={
            "action": "manual_ast_patch",
            "rationale": {"summary": "人工比对原文后修正了字段引用"},
            "patch": {"subject.field": "alpha_total"},
        },
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["status"] == "human_resolved" and body["action"] == "manual_ast_patch"
    with session_for(api_admin.tenant_id) as db:
        row = db.get(RuleFinding, finding_id)
        assert row.status == "human_resolved"
        resolutions = list(
            db.execute(
                select(FindingResolutionRow).where(FindingResolutionRow.finding_id == finding_id)
            )
            .scalars()
            .all()
        )
        assert len(resolutions) == 1 and resolutions[0].action == "manual_ast_patch"
        assert resolutions[0].rationale["summary"]

    unknown = api_client.post(
        f"/api/rule-findings/{finding_id}/resolve",
        headers=headers,
        json={"action": "merge_now", "rationale": {"summary": "非法动作必须 422"}},
    )
    assert unknown.status_code == 422
    empty = api_client.post(
        f"/api/rule-findings/{finding_id}/resolve",
        headers=headers,
        json={"action": "manual_ast_patch", "rationale": {"summary": "太短"}},
    )
    assert empty.status_code == 422


# ---------------------------------------------------------------- ⑤ revalidate


def test_post_revalidate_bumps_attempt_without_new_run(api_client, api_admin) -> None:
    env = api_run(tenant_id=api_admin.tenant_id)
    with session_for(api_admin.tenant_id) as db:
        max_attempt = int(
            db.execute(
                select(func.max(RuleCompilationStage.attempt)).where(
                    RuleCompilationStage.run_id == env.run_id
                )
            ).scalar_one()
        )
        runs_before = len(
            db.execute(
                select(RuleCompilationRun).where(
                    RuleCompilationRun.rule_set_id == env.rule_set_id
                )
            )
            .scalars()
            .all()
        )
    response = api_client.post(
        f"/api/rule-compilations/{env.run_id}/revalidate",
        headers=auth_headers(api_client, api_admin),
        json={},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["attempt"] == max_attempt + 1
    assert body["run_id"] == str(env.run_id)
    assert body["checked_candidates"] == 1
    assert body["status"] == "ok"
    assert set(body["not_rerun"]) == set(pub.REVALIDATE_NOT_RERUN)
    assert body["stages"] and all(
        item["stage"] == "validator" and item["attempt"] == body["attempt"]
        for item in body["stages"]
    )
    with session_for(api_admin.tenant_id) as db:
        runs_after = len(
            db.execute(
                select(RuleCompilationRun).where(
                    RuleCompilationRun.rule_set_id == env.rule_set_id
                )
            )
            .scalars()
            .all()
        )
        assert runs_after == runs_before  # 不新建 run


def test_revalidate_ready_run_requires_force(api_client, api_admin) -> None:
    env = api_run(tenant_id=api_admin.tenant_id)
    with session_for(api_admin.tenant_id) as db:
        lcs.transition_run(
            db,
            tenant_id=api_admin.tenant_id,
            run_id=env.run_id,
            target_status="ready_to_publish",
            reason_code="publish_gate_passed",
            expected_statuses=("resolving",),
            allow_internal=True,
        )
        db.commit()
    headers = auth_headers(api_client, api_admin)
    blocked = api_client.post(
        f"/api/rule-compilations/{env.run_id}/revalidate", headers=headers, json={}
    )
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["error"] == "run_already_ready"
    forced = api_client.post(
        f"/api/rule-compilations/{env.run_id}/revalidate", headers=headers, json={"force": True}
    )
    assert forced.status_code == 200, forced.text
    with session_for(api_admin.tenant_id) as db:
        assert db.get(RuleCompilationRun, env.run_id).status == "resolving"


# ---------------------------------------------------------------- ⑥ publish


def test_post_publish_returns_version_and_projection_counts(api_client, api_admin) -> None:
    set_settings(api_admin.tenant_id, {PUBLISH_MODE_KEY: "on"})
    env = api_run(tenant_id=api_admin.tenant_id)
    response = api_client.post(
        f"/api/rule-compilations/{env.run_id}/publish",
        headers=auth_headers(api_client, api_admin),
        json={"label": "api-publish"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "published" and body["version_no"] == 1
    assert body["version_id"] and body["content_hash"]
    assert body["item_total"] == 1
    assert body["projection"]["created"] == 1
    assert body["invariants"]["passed"] is True
    assert body["superseded_version_ids"] == []
    with session_for(api_admin.tenant_id) as db:
        version = db.get(RuleSetVersion, uuid.UUID(body["version_id"]))
        assert version.label == "api-publish" and version.status == "published"
        assert version.publish_run_id == env.run_id


def test_post_publish_isolates_ontology_collision_and_publishes_subset(
    api_client, api_admin
) -> None:
    set_settings(api_admin.tenant_id, {PUBLISH_MODE_KEY: "on"})
    env = api_run(tenant_id=api_admin.tenant_id, count=2)
    with session_for(api_admin.tenant_id) as db:
        row = db.execute(
            select(OntologyCandidate).where(
                OntologyCandidate.tenant_id == api_admin.tenant_id,
                OntologyCandidate.last_run_id == env.run_id,
                OntologyCandidate.kind == "field",
                OntologyCandidate.observed_name == "alpha_amount_2",
            )
        ).scalars().one()
        row.status = "escalated_collision"
        db.commit()
    response = api_client.post(
        f"/api/rule-compilations/{env.run_id}/publish",
        headers=auth_headers(api_client, api_admin),
        json={},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "published"
    assert body["counts"]["candidates"] == 2
    assert body["counts"]["enabled"] == 1
    assert body["counts"]["disabled"] == 1
    assert body["counts"]["coverage_ratio"] == pytest.approx(0.5)
    with session_for(api_admin.tenant_id) as db:
        version = db.get(RuleSetVersion, uuid.UUID(body["version_id"]))
        assert version.stats["disabled_by_reason"]["ontology_ref_escalated"] == 1


def test_post_publish_ignores_retired_off_mode(api_client, api_admin) -> None:
    env = api_run(tenant_id=api_admin.tenant_id)
    set_settings(api_admin.tenant_id, {PUBLISH_MODE_KEY: "off"})
    try:
        response = api_client.post(
            f"/api/rule-compilations/{env.run_id}/publish",
            headers=auth_headers(api_client, api_admin),
            json={},
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "published"
    finally:
        set_settings(api_admin.tenant_id, {PUBLISH_MODE_KEY: "on"})


def test_post_publish_ignores_retired_shadow_mode(
    api_client, api_admin
) -> None:
    env = api_run(tenant_id=api_admin.tenant_id)
    set_settings(api_admin.tenant_id, {PUBLISH_MODE_KEY: "shadow"})
    try:
        response = api_client.post(
            f"/api/rule-compilations/{env.run_id}/publish",
            headers=auth_headers(api_client, api_admin),
            json={},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "published"
        assert "shadow" not in body
        with session_for(api_admin.tenant_id) as db:
            assert len(
                db.execute(
                    select(RuleSetVersion).where(RuleSetVersion.rule_set_id == env.rule_set_id)
                ).scalars().all()
            ) == 1
    finally:
        set_settings(api_admin.tenant_id, {PUBLISH_MODE_KEY: "on"})


def test_post_publish_ignores_retired_canary_bucket(api_client, api_admin) -> None:
    env = api_run(tenant_id=api_admin.tenant_id)
    set_settings(api_admin.tenant_id, {PUBLISH_MODE_KEY: "canary", "pipeline.canary_percent": 0})
    try:
        response = api_client.post(
            f"/api/rule-compilations/{env.run_id}/publish",
            headers=auth_headers(api_client, api_admin),
            json={},
        )
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "published"
        with session_for(api_admin.tenant_id) as db:
            assert len(
                db.execute(
                    select(RuleSetVersion).where(RuleSetVersion.rule_set_id == env.rule_set_id)
                ).scalars().all()
            ) == 1
    finally:
        set_settings(api_admin.tenant_id, {PUBLISH_MODE_KEY: "on", "pipeline.canary_percent": 0})


# ---------------------------------------------------------------- ⑦⑧⑨ 版本读侧


def test_version_list_detail_and_diff(api_client, api_admin) -> None:
    set_settings(api_admin.tenant_id, {PUBLISH_MODE_KEY: "on"})
    env = api_run(tenant_id=api_admin.tenant_id, count=2)
    headers = auth_headers(api_client, api_admin)
    published = api_client.post(
        f"/api/rule-compilations/{env.run_id}/publish", headers=headers, json={}
    )
    assert published.status_code == 200, published.text
    version_id = published.json()["version_id"]

    listed = api_client.get(f"/api/rule-sets/{env.rule_set_id}/versions", headers=headers)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == version_id
    assert body["items"][0]["status"] == "published"
    assert body["items"][0]["stats"]["item_total"] == 2
    assert body["items"][0]["stats"]["candidate_enabled"] == 1
    assert body["items"][0]["stats"]["candidate_disabled"] == 1

    filtered = api_client.get(
        f"/api/rule-sets/{env.rule_set_id}/versions",
        headers=headers,
        params={"status": "draft"},
    )
    assert filtered.json()["items"] == []

    detail = api_client.get(
        f"/api/rule-set-versions/{version_id}", headers=headers, params={"include": "items"}
    )
    assert detail.status_code == 200, detail.text
    items = detail.json()["items"]
    assert len(items) == 2
    assert all(item["kind"] == "rule" for item in items)
    assert [item["enabled"] for item in items] == [True, False]
    assert all(item["ast_summary"]["statement"] for item in items)
    assert {item["ast_summary"]["execution_hint"] for item in items} == {"deterministic"}

    same = api_client.get(
        f"/api/rule-set-versions/{version_id}/diff/{version_id}", headers=headers
    )
    assert same.status_code == 200, same.text
    same_body = same.json()
    assert same_body["content_hash_equal"] is True
    assert same_body["items"] == {
        "added": [],
        "removed": [],
        "reordered": [],
        "toggled": [],
    }
    assert same_body["revisions"]["changed"] == []

    # 第二版去掉一条规则 ⇒ removed + 排序/内容变化都可读
    second = add_run(env, asts=[legal_ast(atomic_id="atomic.c1")])
    second_publish = api_client.post(
        f"/api/rule-compilations/{second.run_id}/publish", headers=headers, json={}
    )
    assert second_publish.status_code == 200, second_publish.text
    second_id = second_publish.json()["version_id"]
    diff = api_client.get(
        f"/api/rule-set-versions/{version_id}/diff/{second_id}", headers=headers
    )
    assert diff.status_code == 200, diff.text
    diff_body = diff.json()
    assert diff_body["content_hash_equal"] is False
    assert len(diff_body["items"]["removed"]) == 1
    assert diff_body["truncated"] is False


def test_versions_list_rejects_bad_cursor_and_unknown_rule_set(api_client, api_admin) -> None:
    headers = auth_headers(api_client, api_admin)
    missing = api_client.get(f"/api/rule-sets/{uuid.uuid4()}/versions", headers=headers)
    assert missing.status_code == 404
    env = api_run(tenant_id=api_admin.tenant_id)
    bad = api_client.get(
        f"/api/rule-sets/{env.rule_set_id}/versions", headers=headers, params={"cursor": "abc"}
    )
    assert bad.status_code == 422


# ---------------------------------------------------------------- 权限与守卫


def test_write_endpoints_require_manage_permission(api_client, api_admin, api_viewer) -> None:
    env = api_run(tenant_id=api_admin.tenant_id)
    with session_for(api_admin.tenant_id) as db:
        from app.models import RuleSet

        rule_set = db.get(RuleSet, env.rule_set_id)
        run = db.get(RuleCompilationRun, env.run_id)
        finding = make_finding(db, rule_set, run, blocking=False, status="open")
        db.commit()
        finding_id = finding.id
    viewer = auth_headers(api_client, api_viewer)
    assert (
        api_client.post(
            f"/api/rule-sets/{env.rule_set_id}/compilations", headers=viewer, json={}
        ).status_code
        == 403
    )
    assert (
        api_client.post(
            f"/api/rule-compilations/{env.run_id}/revalidate", headers=viewer, json={}
        ).status_code
        == 403
    )
    assert (
        api_client.post(
            f"/api/rule-compilations/{env.run_id}/publish", headers=viewer, json={}
        ).status_code
        == 403
    )
    assert (
        api_client.post(
            f"/api/rule-findings/{finding_id}/resolve",
            headers=viewer,
            json={"action": "manual_ast_patch", "rationale": {"summary": "viewer 不得处置"}},
        ).status_code
        == 403
    )
    # 读端点对 viewer 开放
    assert (
        api_client.get(
            f"/api/rule-compilations/{env.run_id}", headers=viewer
        ).status_code
        == 200
    )
    assert (
        api_client.get(
            f"/api/rule-sets/{env.rule_set_id}/versions", headers=viewer
        ).status_code
        == 200
    )


def test_publish_route_commits_exactly_once() -> None:
    """不变量⑦：发布**路由**恰好一次 ``db.commit()``（服务层 0 次，见下一条）。"""

    tree = py_ast.parse((BACKEND_DIR / "app" / "routers" / "rule_versions.py").read_text("utf-8"))
    target = None
    for node in tree.body:
        if isinstance(node, (py_ast.FunctionDef, py_ast.AsyncFunctionDef)) and node.name == "publish_compilation":
            target = node
    assert target is not None, "找不到发布路由函数"
    calls = [
        node
        for node in py_ast.walk(target)
        if isinstance(node, py_ast.Call)
        and isinstance(node.func, py_ast.Attribute)
        and node.func.attr == "commit"
    ]
    assert len(calls) == 1, "发布路由必须恰好一次 commit（事务边界唯一）"


# ============================================================================
# C6：编译器生产接线（flag-off 逐字节不变 / flag-on 产出候选）
# ============================================================================


class _LegacyStubLLM:
    """旧导入链路的固定解析桩（测试不得依赖真实模型）。"""

    base_url = "https://api.example.com/v1"
    model = "stub-model"

    def __init__(self, payload: Mapping[str, Any]) -> None:
        self.payload = dict(payload)
        self.calls: list[dict] = []

    def chat_json(self, messages, **kwargs):  # noqa: ANN001
        self.calls.append({"messages": messages, **kwargs})
        return json.loads(json.dumps(self.payload))


_STUB_LEGACY_PAYLOAD: dict[str, Any] = {
    "rules": [
        {
            "rule_text": "alpha 单据的收货方应与 beta 单据的客户一致。",
            "doc_type": "alpha_doc",
            "check_category": "信息准确性",
            "scope": {"doc_types": ["alpha_doc"]},
            "intents": ["信息准确性"],
            "structure": {
                "assertion": {
                    "source": {"doc_type": "alpha_doc", "field": "收货方"},
                    "target": {"doc_type": "beta_doc", "field": "客户"},
                    "operator": "等于",
                }
            },
            "confidence": 0.9,
        }
    ],
    "defects": [],
    "ontology": {},
}


def _fresh_import_world(tenant_id: uuid.UUID) -> tuple[uuid.UUID, str]:
    """新建规则集 + 一份真实临时文件（E2.2 的来源块层要读文件字节）。"""

    from app.models import RuleSet

    with session_for(tenant_id) as db:
        rule_set = RuleSet(tenant_id=tenant_id, name=f"c6-{uuid.uuid4().hex[:8]}")
        db.add(rule_set)
        db.commit()
        rule_set_id = rule_set.id
    path = Path(tempfile.mkdtemp(prefix="c6-import-")) / "rules.md"
    path.write_text(
        "# 规则清单\n\nalpha 单据的收货方应与 beta 单据的客户一致。\n", encoding="utf-8"
    )
    return rule_set_id, str(path)


def _prepare_import_tenant(tenant_id: uuid.UUID) -> None:
    """预登记文件类型与检查项：两次导入必须看到**同一份**租户字典状态。

    否则"先跑的那次"会顺手登记 ``alpha_doc``，让"后跑的那次"多出一条
    ``unknown_field`` 缺陷——那是**测试顺序**造成的差异，不是接线造成的。
    """

    from app.models import DocumentType
    from app.services.check_intent_service import resolve_or_register

    with session_for(tenant_id) as db:
        resolve_or_register(db, tenant_id, "信息准确性", auto_confirm=True)
        for name, field in (("alpha_doc", "收货方"), ("beta_doc", "客户")):
            existing = db.execute(
                select(DocumentType).where(
                    DocumentType.tenant_id == tenant_id, DocumentType.name == name
                )
            ).scalars().first()
            if existing is None:
                db.add(
                    DocumentType(
                        tenant_id=tenant_id,
                        name=name,
                        source="rule_import",
                        status="active",
                        key_fields=[field],
                        aliases=[],
                        field_aliases={},
                    )
                )
        db.commit()


def _normalized_import_result(result: Mapping[str, Any]) -> dict[str, Any]:
    """可比对形态：剔除 id / 时间戳 / 规则集内流水号（与影子写入用例同一口径）。"""

    normalized = {key: value for key, value in result.items() if key != "rules"}
    normalized["rules"] = [
        {
            key: value
            for key, value in dict(item).items()
            if key
            not in (
                "id",
                "rule_set_id",
                "rule_no",
                "rule_code",
                "created_at",
                "updated_at",
                "confirmed_at",
                "confirmed_by",
            )
        }
        for item in result.get("rules", [])
    ]
    return normalized


def _import_once(
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    *,
    flags_snapshot: Any,
    compile_source: Mapping[str, Any] | None,
    stub: _LegacyStubLLM,
    monkeypatch,
) -> dict[str, Any]:
    """一次导入（旧链路 + C6 接线），返回结果字典。影子请求显式传 ``None``（不回读开关）。"""

    from app.services import rule_import_service

    monkeypatch.setattr(rule_import_service, "get_llm_client", lambda: stub)
    with session_for(tenant_id) as db:
        result = rule_import_service.import_rules_with_skills(
            db,
            tenant_id,
            rule_set_id,
            "alpha 单据的收货方应与 beta 单据的客户一致。",
            flags_snapshot=flags_snapshot,
            compile_source=compile_source,
            shadow_request=None,
        )
        db.commit()
    return result


def _lifecycle_counts(tenant_id: uuid.UUID, table: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text(f"SELECT count(*) FROM {table} WHERE tenant_id = :t"), {"t": tenant_id}
            ).scalar_one()
        )


def _rules_snapshot(tenant_id: uuid.UUID, rule_set_id: uuid.UUID) -> list[dict[str, Any]]:
    with session_for(tenant_id) as db:
        rows = list(
            db.execute(
                select(Rule).where(Rule.rule_set_id == rule_set_id).order_by(Rule.rule_no)
            )
            .scalars()
            .all()
        )
    return [
        {
            "rule_no": row.rule_no,
            "rule_text": row.rule_text,
            "doc_type": row.doc_type,
            "check_category": row.check_category,
            "scenario": row.scenario,
            "enabled": row.enabled,
            "priority": row.priority,
            "confidence": row.confidence,
            "status": row.status,
            "tolerance": row.tolerance,
            "structure": row.structure,
            "scope": row.scope,
            "intents": row.intents,
            "provenance": row.provenance,
        }
        for row in rows
    ]


def test_c6_flag_off_import_is_byte_identical(monkeypatch) -> None:
    """**取证⑥**：``parser_v2_mode=off`` 时接线零副作用，返回字典与"未接线"逐字节一致。"""

    from rule_compiler_world import new_tenant

    tenant = new_tenant("c6-off")
    _prepare_import_tenant(tenant)
    rule_set_a, path = _fresh_import_world(tenant)
    rule_set_b, _path_b = _fresh_import_world(tenant)
    stub_a, stub_b = _LegacyStubLLM(_STUB_LEGACY_PAYLOAD), _LegacyStubLLM(_STUB_LEGACY_PAYLOAD)

    off_flags = {
        "flags": {"rules.parser_v2_mode": "off", "rules.publish_v2_mode": "off"}
    }
    wired = _import_once(
        tenant,
        rule_set_a,
        flags_snapshot=off_flags,
        compile_source={"file_path": path, "filename": "rules.md"},
        stub=stub_a,
        monkeypatch=monkeypatch,
    )
    baseline = _import_once(
        tenant,
        rule_set_b,
        flags_snapshot=None,
        compile_source=None,
        stub=stub_b,
        monkeypatch=monkeypatch,
    )
    assert "v2_compilation" not in wired
    assert json.dumps(
        _normalized_import_result(wired), sort_keys=True, ensure_ascii=False, default=str
    ) == json.dumps(
        _normalized_import_result(baseline), sort_keys=True, ensure_ascii=False, default=str
    )
    # 旧链路 LLM 调用次数一致（V2 没有偷跑一次解析）
    assert len(stub_a.calls) == len(stub_b.calls) == 1
    # 零生命周期写入
    for table in (
        "rule_source_artifacts",
        "rule_compilation_runs",
        "rule_compilation_stages",
        "candidate_rule_revisions",
        "rule_set_versions",
    ):
        assert _lifecycle_counts(tenant, table) == 0, table
    # live rules 行逐字段一致（rule_no 因规则集不同而各自从 1 起，剔除后比较）
    snap_a = _rules_snapshot(tenant, rule_set_a)
    snap_b = _rules_snapshot(tenant, rule_set_b)
    assert len(snap_a) == len(snap_b) == 1
    strip = lambda items: [  # noqa: E731 - 测试内联比较器
        {key: value for key, value in item.items() if key != "rule_no"} for item in items
    ]
    assert strip(snap_a) == strip(snap_b)


def test_c6_flag_off_never_touches_v2_modules(monkeypatch) -> None:
    """**取证⑥（有牙齿）**：off 档把 V2 的两个入口打成炸弹，导入仍必须成功。"""

    from app.services import rule_clause_mapper, rule_compiler

    def _boom(*args, **kwargs):
        raise AssertionError("flag=off 时不得触碰 V2 编译链路")

    monkeypatch.setattr(rule_clause_mapper, "build_clause_map", _boom)
    monkeypatch.setattr(rule_compiler, "compile_document", _boom)
    from rule_compiler_world import new_tenant

    tenant = new_tenant("c6-off-teeth")
    _prepare_import_tenant(tenant)
    rule_set_id, path = _fresh_import_world(tenant)
    result = _import_once(
        tenant,
        rule_set_id,
        flags_snapshot={"flags": {"rules.parser_v2_mode": "off"}},
        compile_source={"file_path": path, "filename": "rules.md"},
        stub=_LegacyStubLLM(_STUB_LEGACY_PAYLOAD),
        monkeypatch=monkeypatch,
    )
    assert result.get("imported") == 1
    assert "v2_compilation" not in result


def test_c6_flag_on_without_file_is_fail_closed(monkeypatch) -> None:
    """on 档但没有原始文件 ⇒ 不出候选（宁可不出，也不伪造来源块与覆盖证据）。"""

    from rule_compiler_world import new_tenant

    tenant = new_tenant("c6-on-nofile")
    _prepare_import_tenant(tenant)
    rule_set_id, _path = _fresh_import_world(tenant)
    result = _import_once(
        tenant,
        rule_set_id,
        flags_snapshot={"flags": {"rules.parser_v2_mode": "on"}},
        compile_source=None,
        stub=_LegacyStubLLM(_STUB_LEGACY_PAYLOAD),
        monkeypatch=monkeypatch,
    )
    assert "v2_compilation" not in result
    assert _lifecycle_counts(tenant, "rule_compilation_runs") == 0


def test_c6_flag_on_runs_compiler_and_leaves_legacy_result_intact(monkeypatch) -> None:
    """on 档：V2 编译真的跑起来（生产有候选来源），旧导入结果只多 ``v2_compilation`` 键。"""

    from app.services import rule_clause_mapper, rule_compiler
    from rule_compiler_world import new_tenant

    tenant = new_tenant("c6-on")
    _prepare_import_tenant(tenant)
    rule_set_id, path = _fresh_import_world(tenant)

    fake_clause_map = clause_map_for(["alpha 单据的收货方应与 beta 单据的客户一致。"])

    def _clause_map(**kwargs):
        return fake_clause_map

    monkeypatch.setattr(rule_clause_mapper, "build_clause_map", _clause_map)
    # 编译器用"首次通过"脚本的假客户端（生产接线真的跑，模型是替身、零网络）
    from rule_compiler_world import FakeLLM

    monkeypatch.setattr(
        rule_compiler, "_resolve_llm", lambda llm=None: FakeLLM(passing_script())
    )
    compile_calls: list[Any] = []
    real_compile = rule_compiler.compile_document

    def _compile(db, request, **kwargs):
        compile_calls.append(request)
        return real_compile(db, request, **kwargs)

    monkeypatch.setattr(rule_compiler, "compile_document", _compile)
    result = _import_once(
        tenant,
        rule_set_id,
        flags_snapshot={"flags": {"rules.parser_v2_mode": "on"}},
        compile_source={"file_path": path, "filename": "rules.md"},
        stub=_LegacyStubLLM(_STUB_LEGACY_PAYLOAD),
        monkeypatch=monkeypatch,
    )
    assert compile_calls, "on 档必须真的调用编译器"
    assert compile_calls[0].clause_map_result is not None  # Clause Map 透传
    summary = result.get("v2_compilation")
    assert summary is not None and summary["run_id"]
    assert summary["clause_map_status"] == "ok"
    assert summary["coverage_gate_passed"] is True
    assert summary["state"] == "resolving"
    assert summary["accepted"] >= 1  # **生产从此有候选来源**（不变量③不再被"没有修订"挡住）
    # 生产从此有候选来源（不变量③不再被"没有修订"永久挡住）
    assert _lifecycle_counts(tenant, "rule_compilation_runs") >= 1
    assert _lifecycle_counts(tenant, "rule_source_artifacts") >= 1
    assert _lifecycle_counts(tenant, "candidate_rule_revisions") >= 1
    assert result.get("imported") == 1  # 旧链路结果不受影响
    # 编译产物是候选（不是 live 规则）：live rules 仍由旧链路写


# ---------------------------------------------------------------- 闭集 / 结转 / stats 定稿


def test_invariant_code_registry_is_exhaustive_and_split() -> None:
    """闭集（**可发出**）与别名 / 只登记码分离：客户端可以穷举，别名不混进来。"""

    assert set(pub.INVARIANT_CODES) == set(pub.CODE_INVARIANT)
    # ⑦ 事务回滚由行为取证（失败后零新行），没有可发出的违例码
    assert set(pub.CODE_INVARIANT.values()) == set(pub.INVARIANT_NAMES) - {
        "transaction_rollback"
    }
    assert "ontology_collision_escalated" not in pub.INVARIANT_CODES  # 计划侧同义写法
    assert "rollback_incomplete" not in pub.INVARIANT_CODES  # 只登记不发出
    assert set(pub.REGISTRY_ONLY_CODES).isdisjoint(pub.INVARIANT_CODES)
    for alias, target in pub.PLAN_ALIAS_CODES.items():
        assert alias not in pub.INVARIANT_CODES, alias
        assert target in pub.INVARIANT_CODES, target
    for code in (*pub.INVARIANT_CODES, *pub.REGISTRY_ONLY_CODES, *pub.PLAN_ALIAS_CODES):
        assert len(code) <= 48 and code.isascii()
        assert code.replace("_", "").isalnum(), code


def test_publish_refuses_when_version_stats_cannot_be_finalized(monkeypatch) -> None:
    """stats 必须在 ``draft→publishing`` **之前**定稿：顺序被调换 ⇒ 发布前显式拒绝。"""

    from app.services.rule_lifecycle_service import VersionStatsResult

    env = publishable()
    real = pub.recompute_version_stats

    def fake(db, version_id, *, tenant_id, persist=True, claimed=None, actor_user_id=None):
        result = real(
            db,
            version_id,
            tenant_id=tenant_id,
            persist=persist,
            claimed=claimed,
            actor_user_id=actor_user_id,
        )
        if persist:
            # 模拟"发布后才重算"：真实实现此时只返回 persisted=False（**不抛**）
            return VersionStatsResult(
                counts=result.counts,
                content_hash_computed=result.content_hash_computed,
                content_hash_stored=result.content_hash_stored,
                matches_stored=result.matches_stored,
                mismatches=result.mismatches,
                persisted=False,
            )
        return result

    monkeypatch.setattr(pub, "recompute_version_stats", fake)
    before = table_counts(env.tenant_id)
    with session_for(env.tenant_id) as db:
        with pytest.raises(lcs.LifecycleValidationError) as excinfo:
            pub.publish_run(
                db,
                tenant_id=env.tenant_id,
                rule_set_id=env.rule_set_id,
                run_id=env.run_id,
                mode="on",
            )
        assert excinfo.value.code == "version_stats_not_finalized"
        db.rollback()
    assert diff_counts(before, table_counts(env.tenant_id)) == {}


def test_revalidate_reports_carried_field_validation_status(api_client, api_admin) -> None:
    """结转必须**随响应可见**（前端要能区分"本次重算"与"上一 attempt 结转"）。"""

    set_settings(api_admin.tenant_id, {PUBLISH_MODE_KEY: "on"})
    env = manual_env(
        tenant_id=api_admin.tenant_id,
        asts=[legal_ast()],
        validator_payload={
            "attempt": 1,
            "field_validation": {"status": "ok", "plan_digest": "plan-1"},
        },
    )
    response = api_client.post(
        f"/api/rule-compilations/{env.run_id}/revalidate",
        headers=auth_headers(api_client, api_admin),
        json={},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["field_validation_status"] == "ok"
    assert body["field_validation_carried_from"] == 1
    assert any("结转" in note and "发布门" in note for note in body["notes"]), body["notes"]
    with session_for(api_admin.tenant_id) as db:
        report = pub.evaluate_publish_invariants(
            db, tenant_id=api_admin.tenant_id, run_id=env.run_id
        )
    assert "field_validation_degraded" not in report.codes


def test_revalidate_marks_carried_field_validation_stale_after_ast_change(
    api_client, api_admin
) -> None:
    """候选 AST 变了 ⇒ 结转结论降级为 ``degraded``（只可能更阻塞，绝不静默放行）。"""

    set_settings(api_admin.tenant_id, {PUBLISH_MODE_KEY: "on"})
    env = manual_env(
        tenant_id=api_admin.tenant_id,
        asts=[legal_ast()],
        validator_payload={"attempt": 1, "field_validation": {"status": "ok"}},
    )
    headers = auth_headers(api_client, api_admin)
    first = api_client.post(
        f"/api/rule-compilations/{env.run_id}/revalidate", headers=headers, json={}
    )
    assert first.status_code == 200, first.text
    assert first.json()["field_validation_status"] == "ok"
    assert first.json()["field_validation_carried_from"] == 1

    with session_for(api_admin.tenant_id) as db:
        row = db.get(CandidateRuleRevision, env.candidate_ids[0])
        ast = dict(row.canonical_ast)
        ast["statement"] = "被人手补丁改过的陈述"
        row.canonical_ast = ast
        db.commit()

    second = api_client.post(
        f"/api/rule-compilations/{env.run_id}/revalidate", headers=headers, json={}
    )
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["field_validation_status"] == "degraded"
    assert body["field_validation_carried_from"] == 2
    with session_for(api_admin.tenant_id) as db:
        report = pub.evaluate_publish_invariants(
            db, tenant_id=api_admin.tenant_id, run_id=env.run_id
        )
    assert "field_validation_degraded" in report.codes


FindingResolutionRow = FindingResolution


def _standalone() -> int:
    """独立脚本入口：DSN 不以 ``_test`` 结尾 ⇒ **退出码 2**（绝不冒险重建 schema）。"""

    from urllib.parse import urlparse

    dsn = bind_test_database()
    database = urlparse(dsn).path.lstrip("/")
    if not database.endswith("_test"):
        sys.stderr.write(
            f"拒绝在非 _test 库上运行（当前 {database or '<空>'}）："
            "请先导出以 _test 结尾的 TEST_DATABASE_URL\n"
        )
        return EXIT_CODE_UNSAFE_DATABASE
    require_test_database(engine)  # module 级 world 夹具会 DROP SCHEMA：重建前再校验一次
    # 与 tests/conftest.py 同口径：Settings 的 env_file=".env" 是**相对路径**，
    # 独立入口必须在 backend/ 下运行，否则与 pytest 行为不一致（少读 .env）。
    os.chdir(_BACKEND_DIR)
    return int(pytest.main([__file__, "-q", *sys.argv[1:]]))


if __name__ == "__main__":  # pragma: no cover - 独立脚本入口
    raise SystemExit(_standalone())
