# -*- coding: utf-8 -*-
"""Task E1.3 / C2：影子写入事务编排与失败隔离测试（真库 + 独立会话）。

夹具复用 ``tests/rule_lifecycle_world.py``（module 级 DROP SCHEMA + ``init_db()``）；
用例直接驱动 ``rule_shadow_adapter``，验证计划 §8 的事务/失败隔离与 §10 的 C2 清单：

4  run 可查询（artifact/run/候选/读侧映射，三快照无思维链键）
5  ``stats`` 只由 ``recompute_run_stats`` 写（键 ⊆ ``RUN_STATS_KEYS``）
6  同文件重复导入幂等（不新增任何行）
7  不同内容 → 新 artifact + 新 run
8  批次写入失败只标 run failed（无半批次）
9  失败后重试走子 run（``parent_run_id`` + ``idempotency_key=None``）
10 旧解析失败 → 影子 run failed
11 旧缺陷 → 15 值词表 + 指纹可复算
12 批次级缺陷目标 run（同描述同指纹）
13 源行缺口 → 阻塞 Finding
14 合并去重 → duplicate Finding
15 ontology 声明 → uncertainty Finding
16 影子写入零 live 副作用（逐表比对 + Neo4j 未被调用）
17 状态只能经服务层改（ORM 裸改被守卫拦截）
18 Kill Switch → 全关
19 开关读取失败 fail-closed
20 canary 未命中 / on 矩阵

运行：backend/.venv/bin/python -m pytest tests/test_rule_lifecycle_shadow_write.py -q
"""

from __future__ import annotations

import copy
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.database import Base, SessionLocal, bind_tenant
from app.models import (
    CandidateRuleRevision,
    Rule,
    RuleImportRun,
    RefactorMetricEvent,
    RuleCompilationRun,
    RuleFinding,
    RuleSourceArtifact,
    SystemSetting,
)
from app.models.rule_lifecycle import CANDIDATE_STATUSES, FINDING_TYPES
from app.models.rule_lifecycle_guards import find_chain_of_thought_key
from app.services import rule_lifecycle_service as lc
from app.services import rule_shadow_adapter as adapter
from app.services.rule_lifecycle_hash import (
    canonical_json,
    compute_finding_fingerprint,
    hash_artifact_bytes,
    hash_canonical_ast,
    hash_text_block,
)
from app.services.rule_lifecycle_service import RUN_STATS_KEYS
from app.services.settings_service import KILL_SWITCH_KEY, get_pipeline_flags
from rule_lifecycle_world import (  # noqa: F401  (world / _guards_registered 由 pytest 发现)
    World,
    _guards_registered,
    digest,
    new_rule_set,
    session_for,
    world,
)

#: 影子链路的 4 张表（其余表必须零变化）。
SHADOW_TABLES = (
    "rule_source_artifacts",
    "rule_compilation_runs",
    "candidate_rule_revisions",
    "rule_findings",
)
#: 影子写入**绝不允许**触碰的 live 表（逐表逐行字节比对）。
LIVE_TABLES = (
    "rules",
    "rule_sets",
    "document_types",
    "rule_parse_skills",
    "system_settings",
    "rule_import_runs",
)
MODE_KEY = adapter.LIFECYCLE_MODE_KEY


# ============================================================================
# 夹具 / 工具
# ============================================================================


@pytest.fixture
def env(world: World) -> SimpleNamespace:
    """每个用例一个独立规则集，并把**租户级**开关恢复默认（避免用例间串味）。"""

    with session_for(world.tenant_a) as db:
        for key in (
            MODE_KEY,
            KILL_SWITCH_KEY,
            "pipeline.canary_percent",
            "pipeline.allow_full_on",
        ):
            _clear_setting(db, world.tenant_a, key)
        rule_set = new_rule_set(db, world.tenant_a, prefix="shadow")
        db.commit()
        return SimpleNamespace(tenant_id=world.tenant_a, rule_set_id=rule_set.id)


def _flags(mode: str = "shadow", **extra) -> dict:
    return {
        "schema": 1,
        "source": "provider",
        "captured_at": "2026-11-21T00:00:00+00:00",
        "flags": {MODE_KEY: mode},
        **extra,
    }


def _request(env: SimpleNamespace, *, content: bytes = b"excel-bytes", mode: str = "shadow", **overrides):
    params = dict(
        tenant_id=env.tenant_id,
        rule_set_id=env.rule_set_id,
        source_type="upload_file",
        file_name="规则清单.xlsx",
        content_hash=hash_artifact_bytes(content),
        storage_ref=None,
        source_metadata={
            "shadow": {"task": adapter.SHADOW_TASK_ID, "mode": "shadow"},
            "file_type": "excel",
            "text_chars": 12,
        },
        flags_snapshot=_flags(mode),
        correlation_id="corr-e13",
        pipeline_version="legacy-v1",
    )
    params.update(overrides)
    return adapter.ShadowImportRequest(**params)


def _prompt_snapshot() -> dict:
    return adapter.build_prompt_snapshot(system_template="系统模板", user_template="用户模板")


def _begin(env: SimpleNamespace, *, content: bytes = b"excel-bytes", mode: str = "shadow", **overrides):
    capture = adapter.begin_shadow_import(
        None,  # db 刻意传 None：影子写入必须自建会话
        _request(env, content=content, mode=mode, **overrides),
        parser_snapshot=adapter.SHADOW_PARSER_SNAPSHOT,
        model_snapshot={"client": "StubLLM", "model": "stub-1", "chunk_calls": 0},
        prompt_snapshot=_prompt_snapshot(),
        skill_snapshot=[{"id": "s1", "name": "通用解析契约", "priority": 0,
                         "is_builtin": True, "scenario": None, "content_sha256": "a" * 64}],
    )
    assert capture is not None, "影子模式下 begin 必须返回捕获器"
    return capture


def _view(rule_index: int = 1, **overrides):
    base = dict(
        rule_index=rule_index,
        rule_text=f"发票价税合计不得大于合同金额（第 {rule_index} 条）",
        doc_type="增值税发票",
        check_category="金额一致性",
        intents=["金额一致性"],
        structure={
            "assertion": {
                "source": {"doc_type": "增值税发票", "field": "价税合计"},
                "target": {"doc_type": "合同", "field": "合同金额"},
                "operator": "不大于",
            }
        },
        tolerance={"amount_percent": 5},
        priority=100,
        confidence=0.9,
        source_ref=f"规则!{rule_index}",
        chunk_index=1,
        chunk_text="[SOURCE_ROW=规则!1] 发票价税合计不得大于合同金额",
    )
    base.update(overrides)
    return adapter.legacy_rule_view(**base)


def _count(db, model, **filters) -> int:
    stmt = select(func.count()).select_from(model)
    for key, value in filters.items():
        stmt = stmt.where(getattr(model, key) == value)
    return int(db.execute(stmt).scalar_one())


def _table_dump(db, table: str) -> list[tuple]:
    target = Base.metadata.tables[table]
    return sorted(tuple(row) for row in db.execute(select(target)).all())


def _fetch_run(db, capture) -> RuleCompilationRun:
    return db.execute(
        select(RuleCompilationRun).where(RuleCompilationRun.id == capture.run_id)
    ).scalars().one()


# ============================================================================
# 4) run 可查询 + 三快照无思维链键
# ============================================================================


def test_shadow_run_is_queryable(env: SimpleNamespace) -> None:
    live_rule_id = uuid.uuid4()
    capture = _begin(env)
    capture.note_llm_call(
        system_template="系统模板",
        user_template="用户模板",
        system_content="系统模板 + 表格行约束",
        model=SimpleNamespace(base_url="https://api.example.com/v1", model="stub-1"),
        params={"temperature": 0.1, "max_tokens": 8192, "disable_thinking": True},
        chunk_total=3,
    )
    capture.note_created(
        view=_view(1),
        defects=[{"type": "uncertainty", "severity": "warning", "description": "术语可能有歧义"}],
        live_rule_id=live_rule_id,
        live_rule_code="R0001",
        live_status="confirmed",
        live_enabled=True,
    )
    capture.finish(ontology={"check_intents": [{"name": "新检查项"}]}, source_coverage=None, source_rows=[])
    outcome = adapter.finalize_shadow_import(capture)

    assert (outcome.state, outcome.candidates, outcome.findings) == ("resolving", 1, 2)

    with session_for(env.tenant_id) as db:
        artifact = db.execute(
            select(RuleSourceArtifact).where(RuleSourceArtifact.id == outcome.artifact_id)
        ).scalars().one()
        assert artifact.extractor_version == adapter.SHADOW_EXTRACTOR_VERSION
        assert artifact.storage_ref is None  # 临时文件会被 unlink：绝不写假引用
        assert artifact.source_metadata["shadow"]["task"] == adapter.SHADOW_TASK_ID
        assert len(artifact.source_metadata["shadow"]["idempotency_key"]) == 64
        assert artifact.content_hash == hash_artifact_bytes(b"excel-bytes")

        run = _fetch_run(db, capture)
        assert run.status == "resolving"  # R2：停在 resolving，不进 ready_to_publish
        assert run.parent_run_id is None and len(run.idempotency_key or "") == 64
        assert run.pipeline_version == "legacy-v1"
        assert run.model_snapshot["chunk_calls"] == 3
        assert run.model_snapshot["model"] == "stub-1"
        assert run.prompt_snapshot["templates"]["rule_import.system"]["sha256"]
        assert run.prompt_snapshot["rendered_system_sha256"]
        assert run.skill_snapshot[0]["name"] == "通用解析契约"
        assert run.feature_flags_snapshot["flags"][MODE_KEY] == "shadow"
        # 快照只存标识与哈希：不得出现思维链键 / 提示词正文 / 原始响应
        for snapshot in (run.model_snapshot, run.prompt_snapshot, run.skill_snapshot,
                         run.feature_flags_snapshot):
            assert find_chain_of_thought_key(snapshot) is None
        dumped = canonical_json(
            {
                "model": run.model_snapshot,
                "prompt": run.prompt_snapshot,
                "skill": run.skill_snapshot,
                "flags": run.feature_flags_snapshot,
            }
        )
        for forbidden in ("reasoning", "raw_response", "system_content", "用户模板"):
            assert forbidden not in dumped

        candidate = db.execute(
            select(CandidateRuleRevision).where(CandidateRuleRevision.run_id == run.id)
        ).scalars().one()
        assert candidate.candidate_no == 1
        assert candidate.status == "accepted"
        assert candidate.origin == "compiler"
        assert candidate.fingerprint == hash_canonical_ast(candidate.canonical_ast)
        assert candidate.source_refs
        assert candidate.canonical_ast["provenance"]["legacy"]["live_rule_code"] == "R0001"

        mappings = adapter.list_run_legacy_mappings(db, tenant_id=env.tenant_id, run_id=run.id)
        assert [(m.candidate_no, m.legacy_outcome, m.live_rule_code) for m in mappings] == [
            (1, "created", "R0001")
        ]
        found = adapter.find_candidates_for_live_rule(
            db, tenant_id=env.tenant_id, rule_set_id=env.rule_set_id, live_rule_id=live_rule_id
        )
        assert [m.candidate_id for m in found] == [candidate.id]
        assert candidate.id not in {
            m.candidate_id
            for m in adapter.find_candidates_for_live_rule(
                db,
                tenant_id=env.tenant_id,
                rule_set_id=env.rule_set_id,
                live_rule_id=uuid.uuid4(),
            )
        }


# ============================================================================
# 5) stats 只由 recompute_run_stats 写
# ============================================================================


def test_run_stats_are_service_recomputed(env: SimpleNamespace) -> None:
    capture = _begin(env)
    capture.note_created(
        view=_view(1), defects=[], live_rule_id=uuid.uuid4(), live_rule_code="R0001",
        live_status="confirmed", live_enabled=True,
    )
    capture.note_created(
        view=_view(2, rule_text="待确认规则"), defects=[],
        live_rule_id=uuid.uuid4(), live_rule_code="R0002",
        live_status="pending", live_enabled=False,
    )
    capture.note_skipped(rule_index=3, item={"rule_text": ""}, error="文本与断言均为空")
    capture.finish(
        ontology=None,
        source_coverage={"expected_rows": 2, "covered_rows": 1, "missing_rows": ["规则!9"],
                         "unexpected_rows": []},
        source_rows=[{"source_ref": "规则!9", "sheet": "规则", "row": 9, "values": {"规则描述": "丙"}}],
    )
    adapter.finalize_shadow_import(capture)

    with session_for(env.tenant_id) as db:
        run = _fetch_run(db, capture)
        assert set(run.stats) <= set(RUN_STATS_KEYS)
        assert run.stats["candidate_total"] == 3
        assert run.stats["candidate_accepted"] == 1
        assert run.stats["candidate_escalated"] == 1
        assert run.stats["candidate_rejected"] == 1
        assert run.stats["finding_total"] == 1
        assert run.stats["finding_blocking_open"] == 1
        assert run.stats["candidate_without_source_ref"] == 0
        # coverage / ontology 计数绝不塞进 run.stats（会被 recompute 整字典抹掉）
        assert not any("coverage" in key or "ontology" in key for key in run.stats)


# ============================================================================
# 6/7) 幂等与新材料
# ============================================================================


def test_reimport_same_file_is_idempotent(env: SimpleNamespace) -> None:
    first = _begin(env)
    first.note_created(
        view=_view(1), defects=[], live_rule_id=uuid.uuid4(), live_rule_code="R0001",
        live_status="confirmed", live_enabled=True,
    )
    first.finish(ontology=None, source_coverage=None, source_rows=[])
    assert adapter.finalize_shadow_import(first).state == "resolving"

    second = _begin(env)  # 同文件 + 同编译配置 = 同幂等键
    outcome = adapter.finalize_shadow_import(second)

    assert second.duplicate is True
    assert outcome.state == "duplicate" and outcome.run_id == first.run_id
    with session_for(env.tenant_id) as db:
        assert _count(db, RuleSourceArtifact, rule_set_id=env.rule_set_id) == 1
        assert _count(db, RuleCompilationRun, rule_set_id=env.rule_set_id) == 1
        assert _count(db, CandidateRuleRevision, run_id=first.run_id) == 1


def test_different_content_creates_new_artifact_and_run(env: SimpleNamespace) -> None:
    first = _begin(env, content=b"file-one")
    first.finish(ontology=None, source_coverage=None, source_rows=[])
    adapter.finalize_shadow_import(first)

    second = _begin(env, content=b"file-two")
    second.note_created(
        view=_view(1), defects=[], live_rule_id=uuid.uuid4(), live_rule_code="R0002",
        live_status="confirmed", live_enabled=True,
    )
    second.finish(ontology=None, source_coverage=None, source_rows=[])
    assert adapter.finalize_shadow_import(second).state == "resolving"

    assert second.duplicate is False and second.run_id != first.run_id
    with session_for(env.tenant_id) as db:
        assert _count(db, RuleSourceArtifact, rule_set_id=env.rule_set_id) == 2
        assert _count(db, RuleCompilationRun, rule_set_id=env.rule_set_id) == 2


def test_same_content_different_compiler_config_is_new_run(env: SimpleNamespace) -> None:
    """换模型 = 换编译器配置：同文件必须重新编译（幂等键含 compiler_config_hash）。"""

    first = _begin(env)
    first.finish(ontology=None, source_coverage=None, source_rows=[])
    adapter.finalize_shadow_import(first)

    second = adapter.begin_shadow_import(
        None,
        _request(env),
        model_snapshot={"client": "StubLLM", "model": "stub-2", "chunk_calls": 0},
        prompt_snapshot=_prompt_snapshot(),
        skill_snapshot=[],
    )
    assert second is not None and second.duplicate is False
    assert second.artifact_id == first.artifact_id  # 同一份材料复用，不重复建 artifact
    assert second.run_id != first.run_id


# ============================================================================
# 8/9/10) 失败隔离：无半批次、可重试、旧解析失败可见
# ============================================================================


def test_batch_failure_marks_run_failed_only(env: SimpleNamespace, monkeypatch) -> None:
    capture = _begin(env)
    capture.note_created(
        view=_view(1), defects=[], live_rule_id=uuid.uuid4(), live_rule_code="R0001",
        live_status="confirmed", live_enabled=True,
    )

    def _boom(db, active_capture):  # 写完半批次再炸：验证整批回滚
        db.add(
            CandidateRuleRevision(
                tenant_id=active_capture.tenant_id,
                rule_set_id=active_capture.rule_set_id,
                run_id=active_capture.run_id,
                candidate_no=1,
                canonical_ast={"schema_version": "2.0"},
                source_refs=[],
                fingerprint=digest("half-batch"),
                status="parsed",
            )
        )
        db.flush()
        raise RuntimeError("模拟影子批次写入失败")

    monkeypatch.setattr(adapter, "_write_batch", _boom)
    outcome = adapter.finalize_shadow_import(capture)

    assert outcome.state == "failed" and "模拟影子批次写入失败" in (outcome.error or "")
    with session_for(env.tenant_id) as db:
        run = _fetch_run(db, capture)
        assert run.status == "failed"
        assert run.error and run.error.startswith("RuntimeError")
        assert run.finished_at is not None
        assert run.stats["candidate_total"] == 0 and run.stats["finding_total"] == 0
        # 半批次被整批回滚：地上没有候选 / Finding
        assert _count(db, CandidateRuleRevision, run_id=capture.run_id) == 0
        assert _count(db, RuleFinding, run_id=capture.run_id) == 0
        # 失败指标可见（Q4：复用 import_failure）
        events = db.execute(
            select(RefactorMetricEvent).where(RefactorMetricEvent.stage == "import")
        ).scalars().all()
        assert any(event.event_type == "import_failure" for event in events)


def test_retry_after_failure_uses_child_run(env: SimpleNamespace) -> None:
    first = _begin(env)
    adapter.abort_shadow_import(first, error=ValueError("旧导入异常"))
    with session_for(env.tenant_id) as db:
        assert _fetch_run(db, first).status == "failed"

    second = _begin(env)  # 同幂等键，但旧 run 已终态 → 子 run
    second.note_created(
        view=_view(1), defects=[], live_rule_id=uuid.uuid4(), live_rule_code="R0001",
        live_status="confirmed", live_enabled=True,
    )
    second.finish(ontology=None, source_coverage=None, source_rows=[])
    assert adapter.finalize_shadow_import(second).state == "resolving"

    assert second.run_id != first.run_id
    with session_for(env.tenant_id) as db:
        child = _fetch_run(db, second)
        assert child.parent_run_id == first.run_id
        assert child.idempotency_key is None  # Q3：链式重试不再占用幂等键
        assert _count(db, RuleSourceArtifact, rule_set_id=env.rule_set_id) == 1


def test_legacy_parse_failure_aborts_shadow_run(env: SimpleNamespace) -> None:
    capture = _begin(env)
    outcome = adapter.abort_shadow_import(
        capture, error=ValueError("LLM 未解析出任何规则（共 2 段，1 段失败）")
    )

    assert outcome.state == "failed"
    with session_for(env.tenant_id) as db:
        run = _fetch_run(db, capture)
        assert run.status == "failed"
        assert "未解析出任何规则" in (run.error or "")
        assert set(run.stats) <= set(RUN_STATS_KEYS)
        assert run.stats["candidate_total"] == 0


def test_abort_is_idempotent_and_never_raises(env: SimpleNamespace) -> None:
    capture = _begin(env)
    assert adapter.abort_shadow_import(capture, error=None).state == "failed"
    # 再次 abort：已终态，不重复转换、不抛
    assert adapter.abort_shadow_import(capture, error="again").state == "failed"
    assert adapter.finalize_shadow_import(None).state == "off"
    assert adapter.abort_shadow_import(None).state == "off"


# ============================================================================
# 11/12/13/14/15) Finding 投影入库
# ============================================================================


def _findings_of(db, run_id) -> list[RuleFinding]:
    return list(
        db.execute(
            select(RuleFinding).where(RuleFinding.run_id == run_id).order_by(RuleFinding.type)
        ).scalars().all()
    )


def test_legacy_defects_map_to_vocabulary(env: SimpleNamespace) -> None:
    capture = _begin(env)
    capture.note_created(
        view=_view(1, raw_structure={"requirement": {"items": [{"field": "签字"}]}}),
        defects=[
            {"type": "ambiguous_reference", "severity": "warning", "description": "存在模糊引用"},
            {"type": "unknown_field", "severity": "info", "description": "引用了未登记字段"},
            {"type": "modeling_risk", "severity": "warning", "description": "条件与断言混用"},
            {"type": "未来类型", "severity": "info", "description": "未知缺陷"},
        ],
        live_rule_id=uuid.uuid4(),
        live_rule_code="R0001",
        live_status="confirmed",
        live_enabled=True,
    )
    capture.finish(ontology=None, source_coverage=None, source_rows=[])
    adapter.finalize_shadow_import(capture)

    with session_for(env.tenant_id) as db:
        candidate = db.execute(
            select(CandidateRuleRevision).where(CandidateRuleRevision.run_id == capture.run_id)
        ).scalars().one()
        rows = _findings_of(db, capture.run_id)
        by_reason = {row.reason_code: row for row in rows}
        assert {
            "legacy_ambiguous_reference",
            "field_not_registered_in_template",
            "legacy_modeling_risk",
            "legacy_defect_unmapped",
            "legacy_multi_obligation_item",
        } <= set(by_reason)
        assert {row.type for row in rows} <= set(FINDING_TYPES)
        assert by_reason["field_not_registered_in_template"].blocking is False
        assert by_reason["legacy_modeling_risk"].blocking is True
        assert by_reason["legacy_defect_unmapped"].impact["degraded_mapping"] is True
        # 指纹可复算（服务端从不接受客户端自造身份）
        for row in rows:
            if row.target_kind == "candidate":
                expected = compute_finding_fingerprint(
                    finding_type=row.type,
                    reason_code=row.reason_code,
                    target_kind=row.target_kind,
                    target_ref=candidate.fingerprint,
                    discriminator=None,
                )
                assert row.fingerprint == expected, row.reason_code


def test_batch_level_defect_targets_run(env: SimpleNamespace) -> None:
    capture = _begin(env)
    capture.note_created(
        view=_view(1), defects=[], live_rule_id=uuid.uuid4(), live_rule_code="R0001",
        live_status="confirmed", live_enabled=True,
    )
    description = "同批次两条规则互相矛盾"
    capture.finish(
        ontology=None,
        source_coverage=None,
        source_rows=[],
        batch_defects=[{"type": "contradiction", "severity": "error", "description": description}],
    )
    adapter.finalize_shadow_import(capture)

    with session_for(env.tenant_id) as db:
        artifact = db.execute(
            select(RuleSourceArtifact).where(RuleSourceArtifact.id == capture.artifact_id)
        ).scalars().one()
        row = db.execute(
            select(RuleFinding).where(
                RuleFinding.run_id == capture.run_id,
                RuleFinding.reason_code == "legacy_contradiction",
            )
        ).scalars().one()
        assert row.target_kind == "run" and row.target_ref == artifact.content_hash
        assert row.candidate_id is None and row.blocking is True
        expected = compute_finding_fingerprint(
            finding_type=row.type,
            reason_code=row.reason_code,
            target_kind="run",
            target_ref=artifact.content_hash,
            discriminator=adapter._sha256_text(description),
        )
        assert row.fingerprint == expected


def test_source_coverage_gap_is_blocking_finding(env: SimpleNamespace) -> None:
    capture = _begin(env)
    capture.finish(
        ontology=None,
        source_coverage={
            "expected_rows": 2,
            "covered_rows": 1,
            "missing_rows": ["规则!3"],
            "unexpected_rows": ["规则!77"],
        },
        source_rows=[
            {"source_ref": "规则!3", "sheet": "规则", "row": 3, "values": {"规则描述": "乙"}},
        ],
    )
    adapter.finalize_shadow_import(capture)

    with session_for(env.tenant_id) as db:
        rows = _findings_of(db, capture.run_id)
        kinds = {row.type: row for row in rows}
        assert kinds["source_uncovered"].blocking is True
        assert kinds["source_uncovered"].recommended_action == "recompile"
        assert kinds["source_uncovered"].target_kind == "source_block"
        # E2.7（E2.2 §登记 ④）：委托 E2.2 后 target_ref = ``{locator}:{text_sha256}``（2 段）
        assert kinds["source_uncovered"].target_ref.startswith("xlsx:规则!r3:")
        assert kinds["format_violation"].blocking is False
        run = _fetch_run(db, capture)
        assert run.stats["finding_blocking_open"] == 1


def test_merged_duplicate_gets_duplicate_finding(env: SimpleNamespace) -> None:
    target_rule_id = uuid.uuid4()
    capture = _begin(env)
    capture.note_merged(
        view=_view(1),
        defects=[],
        target_rule_id=target_rule_id,
        target_rule_code="R0007",
    )
    capture.finish(ontology=None, source_coverage=None, source_rows=[])
    adapter.finalize_shadow_import(capture)

    with session_for(env.tenant_id) as db:
        candidate = db.execute(
            select(CandidateRuleRevision).where(CandidateRuleRevision.run_id == capture.run_id)
        ).scalars().one()
        assert candidate.status == "rejected"
        assert candidate.canonical_ast["provenance"]["legacy"]["outcome"] == "merged"
        assert candidate.canonical_ast["provenance"]["legacy"]["merged_into_rule_id"] == str(target_rule_id)
        row = _findings_of(db, capture.run_id)[0]
        assert row.type == "duplicate" and row.reason_code == "duplicate_of_existing_rule"
        assert row.target_kind == "rule" and row.target_ref == str(target_rule_id)
        assert row.blocking is False and row.candidate_id == candidate.id


def test_ontology_declarations_are_uncertainty_findings(env: SimpleNamespace) -> None:
    capture = _begin(env)
    capture.note_created(
        view=_view(1), defects=[], live_rule_id=uuid.uuid4(), live_rule_code="R0001",
        live_status="confirmed", live_enabled=True,
    )
    capture.finish(
        ontology={"doc_types": [{"name": "原产地证"}], "fields": [{"doc_type": "原产地证", "name": "签发机关"}]},
        source_coverage=None,
        source_rows=[],
    )
    adapter.finalize_shadow_import(capture)

    with session_for(env.tenant_id) as db:
        rows = [
            row
            for row in _findings_of(db, capture.run_id)
            if row.reason_code == "ontology_new_concept"
        ]
        assert {row.target_ref for row in rows} == {"doc_type.原产地证", "field.原产地证.签发机关"}
        for row in rows:
            assert row.type == "uncertainty"
            assert row.target_kind == "ontology"
            assert row.blocking is False and row.candidate_id is None


# ============================================================================
# 16/17) 零 live 副作用 / 状态只能经服务层
# ============================================================================


def test_shadow_writes_no_live_side_effects(env: SimpleNamespace, monkeypatch) -> None:
    def _neo4j_forbidden(*args, **kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("影子链路绝不允许触碰 Neo4j")

    monkeypatch.setattr("app.neo4j_client.get_neo4j_client", _neo4j_forbidden)

    with session_for(env.tenant_id) as db:
        before = {table: _table_dump(db, table) for table in LIVE_TABLES}

    capture = _begin(env)
    capture.note_created(
        view=_view(1), defects=[{"type": "contradiction", "severity": "error", "description": "矛盾"}],
        live_rule_id=uuid.uuid4(), live_rule_code="R0001", live_status="confirmed", live_enabled=True,
    )
    capture.finish(
        ontology={"doc_types": [{"name": "新类型"}]},
        source_coverage={"expected_rows": 1, "covered_rows": 0, "missing_rows": ["规则!2"],
                         "unexpected_rows": []},
        source_rows=[{"source_ref": "规则!2", "sheet": "规则", "row": 2, "values": {"规则描述": "甲"}}],
    )
    adapter.finalize_shadow_import(capture)

    with session_for(env.tenant_id) as db:
        after = {table: _table_dump(db, table) for table in LIVE_TABLES}
        assert after == before  # live 表逐行字节相等
        assert _count(db, RuleFinding, run_id=capture.run_id) >= 3
        metric = db.execute(
            select(RefactorMetricEvent).where(
                RefactorMetricEvent.dedup_key == f"shadow:{capture.run_id}"
            )
        ).scalars().one()
        assert metric.event_type == "import_summary" and metric.reason_code == "ok"
        assert metric.counts["shadow_candidate_total"] == 1


def test_status_changes_require_service_context(env: SimpleNamespace) -> None:
    capture = _begin(env)
    capture.note_created(
        view=_view(1), defects=[], live_rule_id=uuid.uuid4(), live_rule_code="R0001",
        live_status="pending", live_enabled=False,
    )
    capture.finish(ontology=None, source_coverage=None, source_rows=[])
    adapter.finalize_shadow_import(capture)

    with session_for(env.tenant_id) as db:
        candidate = db.execute(
            select(CandidateRuleRevision).where(CandidateRuleRevision.run_id == capture.run_id)
        ).scalars().one()
        assert candidate.status == "escalated"  # 旧链路未确认 → 升级人工
        candidate.status = "rejected"  # 裸 ORM 改状态
        with pytest.raises(lc.IllegalStateTransition):
            db.flush()
        db.rollback()

    with session_for(env.tenant_id) as db:  # 服务层入口放行（影子链路走的就是它）
        candidate = db.execute(
            select(CandidateRuleRevision).where(CandidateRuleRevision.run_id == capture.run_id)
        ).scalars().one()
        lc.transition_candidate(
            db, tenant_id=env.tenant_id, candidate_id=candidate.id,
            target_status="rejected", reason_code="escalation_resolved_reject",
        )
        db.commit()
        assert candidate.status == "rejected"
        assert candidate.status in CANDIDATE_STATUSES


# ============================================================================
# 18/19/20) 开关矩阵
# ============================================================================


def _put_setting(db, tenant_id, key: str, value) -> None:
    row = db.execute(
        select(SystemSetting).where(
            SystemSetting.tenant_id == tenant_id, SystemSetting.key == key
        )
    ).scalar_one_or_none()
    if row is None:
        db.add(SystemSetting(tenant_id=tenant_id, key=key, value=value, group="实验特性",
                             label=key, kind="text"))
    else:
        row.value = value
    db.commit()


def test_kill_switch_forces_off(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        _put_setting(db, env.tenant_id, MODE_KEY, "shadow")
        _put_setting(db, env.tenant_id, KILL_SWITCH_KEY, True)
    try:
        _assert_kill_switch_forces_off(env)
    finally:
        # Kill Switch 是**租户级**的：用例内必须还原，否则污染同租户的后续用例
        with session_for(env.tenant_id) as db:
            _clear_setting(db, env.tenant_id, KILL_SWITCH_KEY)
            _clear_setting(db, env.tenant_id, MODE_KEY)


def _assert_kill_switch_forces_off(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        snapshot = get_pipeline_flags(db, env.tenant_id, rule_set_id=env.rule_set_id)
        assert snapshot.effective(MODE_KEY) == "off"
        request = adapter.build_shadow_request_from_text(
            db=db, tenant_id=env.tenant_id, rule_set_id=env.rule_set_id, raw_text="规则一"
        )
    assert request is None
    assert adapter.begin_shadow_import(
        None,
        adapter.ShadowImportRequest(
            tenant_id=env.tenant_id, rule_set_id=env.rule_set_id, source_type="pasted_text",
            file_name="t", content_hash="a" * 64, flags_snapshot=snapshot.to_json(),
        ),
    ) is None
    with session_for(env.tenant_id) as db:
        assert _count(db, RuleCompilationRun, rule_set_id=env.rule_set_id) == 0
        assert _count(db, RuleSourceArtifact, rule_set_id=env.rule_set_id) == 0


def test_read_failure_fails_closed(env: SimpleNamespace, monkeypatch) -> None:
    def _boom(*args, **kwargs):
        raise RuntimeError("设置库不可用")

    monkeypatch.setattr("app.services.settings_service.get_pipeline_flags", _boom)
    assert adapter.build_shadow_request_from_text(
        db=object(), tenant_id=env.tenant_id, rule_set_id=env.rule_set_id, raw_text="规则一"
    ) is None

    # 无会话（db=None）时 get_pipeline_flags 全 off → 仍然不写影子
    with session_for(env.tenant_id) as db:
        assert get_pipeline_flags(None, env.tenant_id).effective(MODE_KEY) == "off"
        assert adapter.build_shadow_request_from_text(
            db=db, tenant_id=env.tenant_id, rule_set_id=env.rule_set_id, raw_text="规则一"
        ) is None


def _clear_setting(db, tenant_id, key: str) -> None:
    row = db.execute(
        select(SystemSetting).where(
            SystemSetting.tenant_id == tenant_id, SystemSetting.key == key
        )
    ).scalar_one_or_none()
    if row is not None:
        db.delete(row)
    db.commit()


def test_canary_miss_and_on_matrix(env: SimpleNamespace) -> None:
    raw_text = "发票价税合计不得大于合同金额。"
    with session_for(env.tenant_id) as db:
        _put_setting(db, env.tenant_id, KILL_SWITCH_KEY, False)
        _put_setting(db, env.tenant_id, MODE_KEY, "canary")
        _put_setting(db, env.tenant_id, "pipeline.canary_percent", 0)
        assert adapter.build_shadow_request_from_text(
            db=db, tenant_id=env.tenant_id, rule_set_id=env.rule_set_id, raw_text=raw_text
        ) is None  # canary 未命中 → fail-closed

    with session_for(env.tenant_id) as db:
        _put_setting(db, env.tenant_id, "pipeline.allow_full_on", True)
        _put_setting(db, env.tenant_id, MODE_KEY, "on")
        request = adapter.build_shadow_request_from_text(
            db=db, tenant_id=env.tenant_id, rule_set_id=env.rule_set_id, raw_text=raw_text
        )
    assert request is not None
    assert request.source_type == "pasted_text"
    assert request.content_hash == hash_text_block(raw_text)
    assert request.enabled is True
    # 文本入口写进 run 的开关快照形状与 E0.1 任务表一致（扁平 flags）
    assert request.flags_snapshot["flags"][MODE_KEY] == "on"
    assert request.flags_snapshot["schema"] == 1 and request.flags_snapshot["captured_at"]


def test_shadow_mode_from_text_uses_stable_content_hash(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        _put_setting(db, env.tenant_id, KILL_SWITCH_KEY, False)
        _put_setting(db, env.tenant_id, MODE_KEY, "shadow")
        first = adapter.build_shadow_request_from_text(
            db=db, tenant_id=env.tenant_id, rule_set_id=env.rule_set_id, raw_text="规则一\n规则二"
        )
        second = adapter.build_shadow_request_from_text(
            db=db, tenant_id=env.tenant_id, rule_set_id=env.rule_set_id, raw_text="规则一\r\n规则二\r\n"
        )
    assert first is not None and second is not None
    # hash_text_block 做块文本规范化：CRLF 与行尾空白不影响材料身份
    assert first.content_hash == second.content_hash


# ============================================================================
# C3：旧导入链路接入（P0–P6）——"零行为变化 / 旧结果一致 / 两条入口"
# ============================================================================


class _StubLLM:
    """固定解析结果的 LLM 桩（测试不得依赖真实模型）。"""

    base_url = "https://api.example.com/v1"
    model = "stub-model"

    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.calls: list[dict] = []

    def chat_json(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        return copy.deepcopy(self.payload)


#: 两条**确定性**规则：内置文件类型 + 内置检查项 + 字段都在抽取模板里（零缺陷、自动确认）。
_STUB_RULES = [
    {
        "rule_text": "运单的收货方应与委托出口确认单的客户一致。",
        "doc_type": "运单",
        "check_category": "信息准确性",
        "scope": {"doc_types": ["运单"]},
        "intents": ["信息准确性"],
        "structure": {
            "assertion": {
                "source": {"doc_type": "运单", "field": "收货方"},
                "target": {"doc_type": "委托出口确认单", "field": "客户"},
                "operator": "等于",
            }
        },
        "confidence": 0.9,
    },
    {
        "rule_text": "运单的起运日期不得晚于委托出口确认单的签订日期。",
        "doc_type": "运单",
        "check_category": "信息准确性",
        "scope": {"doc_types": ["运单"]},
        "intents": ["信息准确性"],
        "structure": {
            "assertion": {
                "source": {"doc_type": "运单", "field": "起运日期"},
                "target": {"doc_type": "委托出口确认单", "field": "签订日期"},
                "operator": "不大于",
            }
        },
        "confidence": 0.8,
    },
]

_STUB_PAYLOAD = {"rules": _STUB_RULES, "defects": [], "ontology": {}}

#: ``ImportProgress.to_dict()`` 的历史键集（对外 API 输出，**一字不改**）。
_IMPORT_PROGRESS_KEYS = frozenset(
    {
        "task_id", "rule_set_id", "status", "message", "file_name", "total_chunks",
        "parsed_chunks", "total_rules", "imported_rules", "import_errors",
        "conflict_total", "conflict_done", "conflict_found", "result", "error",
        "created_at", "updated_at",
    }
)


@pytest.fixture
def stub_llm(monkeypatch) -> _StubLLM:
    stub = _StubLLM(_STUB_PAYLOAD)
    monkeypatch.setattr("app.services.rule_import_service.get_llm_client", lambda: stub)
    return stub


@pytest.fixture
def no_conflict(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.services.rule_conflict_detector.run_conflict_detection",
        lambda *args, **kwargs: {
            "total_conflicts": 0, "affected_rules": 0, "total_groups": 0, "failed_groups": 0
        },
    )


def _prepare_tenant(tenant_id) -> None:
    """把内置检查项 / 文件类型预先登记，让两次导入的返回结构**完全确定**。"""

    from app.models import DocumentType
    from app.services.check_intent_service import resolve_or_register

    with session_for(tenant_id) as db:
        resolve_or_register(db, tenant_id, "信息准确性", auto_confirm=True)
        existing = db.execute(
            select(DocumentType).where(
                DocumentType.tenant_id == tenant_id, DocumentType.name == "运单"
            )
        ).scalars().first()
        if existing is None:
            db.add(
                DocumentType(
                    tenant_id=tenant_id, name="运单", source="rule_import",
                    status="active", key_fields=[],
                )
            )
        db.commit()


def _live_rule_rows(tenant_id, rule_set_id) -> list[dict]:
    """live ``rules`` 行的可比对快照（剔除 id / 时间戳 / 缺陷消解时间）。"""

    with session_for(tenant_id) as db:
        rows = db.execute(
            select(Rule).where(Rule.rule_set_id == rule_set_id).order_by(Rule.rule_no)
        ).scalars().all()
        out = []
        for row in rows:
            defects = [
                {key: value for key, value in dict(item).items() if key != "resolved_at"}
                for item in (row.defects or [])
            ]
            out.append(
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
                    "defects": defects,
                    "provenance": row.provenance,
                }
            )
        return out


def _normalized_result(result: dict) -> dict:
    """导入结果的可比对形态（剔除 id / 时间戳 / 规则集内流水号）。"""

    normalized = {
        key: value
        for key, value in result.items()
        if key not in ("rules", "applied_skills")
    }
    normalized["rules"] = [
        {
            key: value
            for key, value in item.items()
            if key not in ("id", "rule_set_id", "rule_no", "rule_code", "created_at",
                           "updated_at", "confirmed_at", "confirmed_by")
        }
        for item in result.get("rules", [])
    ]
    return normalized


def _import_text(env: SimpleNamespace, *, text: str = "运单规则两条") -> dict:
    from app.services.rule_import_service import import_rules_with_skills

    with session_for(env.tenant_id) as db:
        result = import_rules_with_skills(db, env.tenant_id, env.rule_set_id, text)
        db.commit()
    return result


def _counts(db, rule_set_id) -> dict:
    return {
        "artifacts": _count(db, RuleSourceArtifact, rule_set_id=rule_set_id),
        "runs": _count(db, RuleCompilationRun, rule_set_id=rule_set_id),
        "candidates": int(
            db.execute(
                select(func.count())
                .select_from(CandidateRuleRevision)
                .join(
                    RuleCompilationRun,
                    CandidateRuleRevision.run_id == RuleCompilationRun.id,
                )
                .where(RuleCompilationRun.rule_set_id == rule_set_id)
            ).scalar_one()
        ),
        "findings": int(
            db.execute(
                select(func.count())
                .select_from(RuleFinding)
                .join(RuleCompilationRun, RuleFinding.run_id == RuleCompilationRun.id)
                .where(RuleCompilationRun.rule_set_id == rule_set_id)
            ).scalar_one()
        ),
        "import_runs": _count(db, RuleImportRun, rule_set_id=rule_set_id),
        "rules": _count(db, Rule, rule_set_id=rule_set_id),
    }


def test_off_writes_no_lifecycle_rows(env: SimpleNamespace, stub_llm, no_conflict) -> None:
    result = _import_text(env)

    assert result["imported"] == 2
    with session_for(env.tenant_id) as db:
        counts = _counts(db, env.rule_set_id)
    assert counts == {
        "artifacts": 0, "runs": 0, "candidates": 0, "findings": 0,
        "import_runs": 0, "rules": 2,
    }


def test_off_live_rows_byte_identical(env: SimpleNamespace, stub_llm, no_conflict, monkeypatch) -> None:
    """"开关关闭 + 把影子入口整个炸掉"与"开关关闭"的旧结果**逐字段相等**。"""

    _prepare_tenant(env.tenant_id)
    baseline = _normalized_result(_import_text(env))
    baseline_rules = _live_rule_rows(env.tenant_id, env.rule_set_id)

    def _explode(*args, **kwargs):
        raise AssertionError("off 时绝不允许开启会话 / 写行 / 收尾影子批次")

    # 把"影子写入"的三个入口整个炸掉：off 路径必须一次都不碰它们
    monkeypatch.setattr(adapter, "begin_shadow_import", _explode)
    monkeypatch.setattr(adapter, "finalize_shadow_import", _explode)
    monkeypatch.setattr(adapter, "abort_shadow_import", _explode)

    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="shadow-off")
        db.commit()
        off_env = SimpleNamespace(tenant_id=env.tenant_id, rule_set_id=rule_set.id)

    result = _normalized_result(_import_text(off_env))

    assert result == baseline
    assert _live_rule_rows(env.tenant_id, off_env.rule_set_id) == baseline_rules
    with session_for(env.tenant_id) as db:
        counts = _counts(db, off_env.rule_set_id)
    assert counts == {
        "artifacts": 0, "runs": 0, "candidates": 0, "findings": 0,
        "import_runs": 0, "rules": 2,
    }


def test_shadow_keeps_live_rule_rows_identical(env: SimpleNamespace, stub_llm, no_conflict) -> None:
    _prepare_tenant(env.tenant_id)
    baseline_result = _normalized_result(_import_text(env))
    baseline_rules = _live_rule_rows(env.tenant_id, env.rule_set_id)

    with session_for(env.tenant_id) as db:
        _put_setting(db, env.tenant_id, MODE_KEY, "shadow")
        rule_set = new_rule_set(db, env.tenant_id, prefix="shadow-on")
        db.commit()
        shadow_env = SimpleNamespace(tenant_id=env.tenant_id, rule_set_id=rule_set.id)

    result = _normalized_result(_import_text(shadow_env))

    assert result == baseline_result
    assert _live_rule_rows(env.tenant_id, shadow_env.rule_set_id) == baseline_rules
    with session_for(env.tenant_id) as db:
        counts = _counts(db, shadow_env.rule_set_id)
        assert counts["artifacts"] == 1 and counts["runs"] == 1 and counts["rules"] == 2
        assert counts["candidates"] == 2
        run = db.execute(
            select(RuleCompilationRun).where(
                RuleCompilationRun.rule_set_id == shadow_env.rule_set_id
            )
        ).scalars().one()
        assert run.status == "resolving"
        assert run.stats["candidate_total"] == 2
        # 旧链路判定被原样沿用：无缺陷那条自动确认（accepted），
        # 带 modeling_risk 的那条待确认（escalated）；V2 不重新判
        assert run.stats["candidate_accepted"] == 1
        assert run.stats["candidate_escalated"] == 1
        # 影子 run 的候选都挂到 live rule 上（可做 V1/V2 差异比较）
        mappings = adapter.list_run_legacy_mappings(db, tenant_id=env.tenant_id, run_id=run.id)
        assert [m.legacy_outcome for m in mappings] == ["created", "created"]
        assert all(m.live_rule_id for m in mappings)
        _clear_setting(db, env.tenant_id, MODE_KEY)


def test_text_import_path_writes_pasted_text_artifact(
    env: SimpleNamespace, stub_llm, no_conflict
) -> None:
    with session_for(env.tenant_id) as db:
        _clear_setting(db, env.tenant_id, KILL_SWITCH_KEY)

    text = "运单的收货方应与委托出口确认单的客户一致。"
    _prepare_tenant(env.tenant_id)
    with session_for(env.tenant_id) as db:
        _put_setting(db, env.tenant_id, MODE_KEY, "shadow")
    try:
        result = _import_text(env, text=text)
        assert result["imported"] == 2
        with session_for(env.tenant_id) as db:
            artifact = db.execute(
                select(RuleSourceArtifact).where(
                    RuleSourceArtifact.rule_set_id == env.rule_set_id
                )
            ).scalars().one()
            assert artifact.source_type == "pasted_text"
            assert artifact.content_hash == hash_text_block(text)
            assert artifact.storage_ref is None
            assert artifact.source_metadata["text_chars"] == len(text)
            run = db.execute(
                select(RuleCompilationRun).where(
                    RuleCompilationRun.rule_set_id == env.rule_set_id
                )
            ).scalars().one()
            assert run.status == "resolving"
            assert run.feature_flags_snapshot["flags"][MODE_KEY] == "shadow"
            assert run.skill_snapshot  # 生效 Skill 的身份摘要（含 content sha256）
    finally:
        with session_for(env.tenant_id) as db:
            _clear_setting(db, env.tenant_id, MODE_KEY)


def test_import_task_path_correlation_chain(
    env: SimpleNamespace, stub_llm, no_conflict, tmp_path
) -> None:
    from app.services import rule_import_task

    path = tmp_path / "规则清单.md"
    path.write_text("运单的收货方应与委托出口确认单的客户一致。", encoding="utf-8")
    original_bytes = path.read_bytes()
    _prepare_tenant(env.tenant_id)
    with session_for(env.tenant_id) as db:
        _put_setting(db, env.tenant_id, MODE_KEY, "shadow")
    try:
        task = rule_import_task.create_task(
            str(env.rule_set_id),
            env.tenant_id,
            uuid.uuid4(),
            "规则清单.md",
            correlation_id="corr-e13-task",
        )
        assert task.feature_flags_snapshot["flags"][MODE_KEY] == "shadow"
        rule_import_task._run_import_task(task, str(path), "规则清单.md")

        assert task.status == "done"
        assert task.result["imported"] == 2
        # 临时文件已被 unlink：storage_ref 必须是 None（否则就是假引用）
        assert not path.exists()

        with session_for(env.tenant_id) as db:
            artifact = db.execute(
                select(RuleSourceArtifact).where(
                    RuleSourceArtifact.rule_set_id == env.rule_set_id
                )
            ).scalars().one()
            assert artifact.source_type == "upload_file"
            assert artifact.file_name == "规则清单.md"
            assert artifact.content_hash == hash_artifact_bytes(original_bytes)
            assert artifact.correlation_id == "corr-e13-task"
            assert artifact.source_metadata["shadow"]["task"] == adapter.SHADOW_TASK_ID
            run = db.execute(
                select(RuleCompilationRun).where(
                    RuleCompilationRun.rule_set_id == env.rule_set_id
                )
            ).scalars().one()
            assert run.status == "resolving"
            assert run.correlation_id == "corr-e13-task"
            assert run.pipeline_version == task.pipeline_version
            assert run.stats["candidate_total"] == 2
            # 相关性链：一次导入 = 一条 artifact + 一条 run + N 候选，全部同租户同规则集
            assert _count(db, CandidateRuleRevision, run_id=run.id) == 2
    finally:
        with session_for(env.tenant_id) as db:
            _clear_setting(db, env.tenant_id, MODE_KEY)


def test_import_progress_and_result_contract_unchanged() -> None:
    """``ImportProgress.to_dict()`` 的键集与导入结果键集**一字不改**。"""

    from app.services.rule_import_task import ImportProgress

    progress = ImportProgress(task_id="t", rule_set_id="rs", tenant_id="tn", user_id="u")
    assert set(progress.to_dict()) == _IMPORT_PROGRESS_KEYS

    source = (
        Path(__file__).resolve().parents[1] / "backend/app/services/rule_import_service.py"
    ).read_text(encoding="utf-8")
    for key in (
        '"total"', '"imported"', '"skipped"', '"rules"', '"errors"',
        '"conflict_report"', '"new_doc_types"', '"new_check_categories"',
        '"import_warnings"', '"source_coverage"',
    ):
        assert key in source


# ============================================================================
# 审查修复用例：哨兵语义 / 孤儿缺陷 / 重试链
# ============================================================================


def _explode_on(text_entry_calls: dict | None = None):
    """返回一个"被调用即失败"的替身（用于断言零调用）。"""

    def _explode(*args, **kwargs):
        if text_entry_calls is not None:
            text_entry_calls["n"] = text_entry_calls.get("n", 0) + 1
        raise AssertionError("该入口在本用例中不允许被调用")

    return _explode


def test_explicit_none_shadow_request_never_builds_nor_writes(
    env: SimpleNamespace, stub_llm, no_conflict, monkeypatch
) -> None:
    """显式 ``None`` = 入口已判定 off：**零自建、零查询、零影子行**。

    模式刻意设成 ``shadow``：若哨兵在调用点被塌陷成 ``None``，这里必然写出影子行。
    """

    from app.services.rule_import_service import import_rules_with_skills

    _prepare_tenant(env.tenant_id)
    with session_for(env.tenant_id) as db:
        _put_setting(db, env.tenant_id, MODE_KEY, "shadow")
    calls = {"n": 0}
    monkeypatch.setattr(adapter, "build_shadow_request_from_text", _explode_on(calls))

    with session_for(env.tenant_id) as db:
        result = import_rules_with_skills(
            db, env.tenant_id, env.rule_set_id, "运单规则两条", shadow_request=None
        )
        db.commit()

    assert result["imported"] == 2
    assert calls["n"] == 0
    with session_for(env.tenant_id) as db:
        assert _counts(db, env.rule_set_id) == {
            "artifacts": 0, "runs": 0, "candidates": 0, "findings": 0,
            "import_runs": 0, "rules": 2,
        }
        _clear_setting(db, env.tenant_id, MODE_KEY)


def test_document_entry_returning_none_never_falls_back_to_text(
    env: SimpleNamespace, stub_llm, no_conflict, monkeypatch, tmp_path
) -> None:
    """文件入口判定 off（返回 None）时不得回落文本入口。

    这正是"任务快照=off、执行期开关被翻成 shadow"的真实窗口：若回落，就会写出
    ``source_type=pasted_text``、``content_hash=hash_text_block(文本)`` 的**错身份材料**。
    """

    from app.services import rule_import_task

    path = tmp_path / "规则清单.md"
    path.write_text("运单的收货方应与委托出口确认单的客户一致。", encoding="utf-8")
    _prepare_tenant(env.tenant_id)
    with session_for(env.tenant_id) as db:
        _put_setting(db, env.tenant_id, MODE_KEY, "shadow")  # 执行期已是 shadow
    calls = {"n": 0}
    monkeypatch.setattr(adapter, "build_shadow_request_from_document", lambda **kwargs: None)
    monkeypatch.setattr(adapter, "build_shadow_request_from_text", _explode_on(calls))

    task = rule_import_task.create_task(
        str(env.rule_set_id), env.tenant_id, uuid.uuid4(), "规则清单.md",
        correlation_id="corr-none",
    )
    rule_import_task._run_import_task(task, str(path), "规则清单.md")

    assert task.status == "done" and task.result["imported"] == 2
    assert calls["n"] == 0
    with session_for(env.tenant_id) as db:
        assert _counts(db, env.rule_set_id)["artifacts"] == 0
        assert _counts(db, env.rule_set_id)["runs"] == 0
        _clear_setting(db, env.tenant_id, MODE_KEY)


def test_file_entry_off_never_builds_text_request(
    env: SimpleNamespace, stub_llm, no_conflict, monkeypatch, tmp_path
) -> None:
    """文件入口 off：不开会话、不写行，且**一次都不调用**文本入口的请求构造。"""

    from app.services import rule_import_task

    path = tmp_path / "规则清单.md"
    path.write_text("运单的收货方应与委托出口确认单的客户一致。", encoding="utf-8")
    _prepare_tenant(env.tenant_id)
    calls = {"n": 0}
    monkeypatch.setattr(adapter, "build_shadow_request_from_text", _explode_on(calls))
    for name in ("begin_shadow_import", "finalize_shadow_import", "abort_shadow_import"):
        monkeypatch.setattr(adapter, name, _explode_on())

    task = rule_import_task.create_task(
        str(env.rule_set_id), env.tenant_id, uuid.uuid4(), "规则清单.md",
    )
    assert task.feature_flags_snapshot["flags"][MODE_KEY] == "off"
    rule_import_task._run_import_task(task, str(path), "规则清单.md")

    assert task.status == "done" and task.result["imported"] == 2
    assert calls["n"] == 0
    with session_for(env.tenant_id) as db:
        counts = _counts(db, env.rule_set_id)
        # 4 张影子表必须全 0；rule_import_runs 是 E0.1 的旧留档行（本用例走任务入口）
        assert {key: counts[key] for key in ("artifacts", "runs", "candidates", "findings")} == {
            "artifacts": 0, "runs": 0, "candidates": 0, "findings": 0,
        }
        assert counts["rules"] == 2 and counts["import_runs"] == 1


def _orphan_stub(monkeypatch, defects: list[dict]) -> None:
    payload = {"rules": copy.deepcopy(_STUB_RULES), "defects": defects, "ontology": {}}
    monkeypatch.setattr(
        "app.services.rule_import_service.get_llm_client", lambda: _StubLLM(payload)
    )


def test_orphan_defects_fall_back_to_run_target(
    env: SimpleNamespace, no_conflict, monkeypatch
) -> None:
    """``rule_index`` 指向不存在规则的缺陷：挂到 run（不静默丢），且指纹稳定。"""

    orphan = {
        "type": "contradiction",
        "severity": "error",
        "description": "同批次两条规则互相矛盾（孤儿缺陷）",
        "rule_index": 9,  # 本次只有 2 条规则（0/1）
    }
    attached = {
        "type": "uncertainty",
        "severity": "warning",  # 保持未处理：已认可的缺陷按设计不投影为 Finding
        "description": "第 0 条规则的理解不确定",
        "rule_index": 0,
    }
    _prepare_tenant(env.tenant_id)
    _orphan_stub(monkeypatch, [orphan, attached])
    with session_for(env.tenant_id) as db:
        _put_setting(db, env.tenant_id, MODE_KEY, "shadow")

    result = _import_text(env)

    assert result["imported"] == 2
    with session_for(env.tenant_id) as db:
        artifact = db.execute(
            select(RuleSourceArtifact).where(
                RuleSourceArtifact.rule_set_id == env.rule_set_id
            )
        ).scalars().one()
        run = db.execute(
            select(RuleCompilationRun).where(
                RuleCompilationRun.rule_set_id == env.rule_set_id
            )
        ).scalars().one()
        rows = _findings_of(db, run.id)
        by_reason = {row.reason_code: row for row in rows}
        # 孤儿缺陷落 run 级，且保留旧下标供回溯
        orphan_row = by_reason["legacy_contradiction"]
        assert orphan_row.target_kind == "run"
        assert orphan_row.target_ref == artifact.content_hash
        assert orphan_row.candidate_id is None and orphan_row.blocking is True
        assert orphan_row.evidence[0]["ref"]["rule_index"] == 9
        expected = compute_finding_fingerprint(
            finding_type="contradiction",
            reason_code="legacy_contradiction",
            target_kind="run",
            target_ref=artifact.content_hash,
            discriminator=adapter._sha256_text("同批次两条规则互相矛盾（孤儿缺陷）"),
        )
        assert orphan_row.fingerprint == expected
        # 指向真实规则的缺陷照旧挂候选，没有被重复计成批次级
        attached_row = by_reason["legacy_uncertainty"]
        assert attached_row.target_kind == "candidate"
        assert attached_row.candidate_id is not None
        assert not any(
            row.reason_code == "legacy_uncertainty" and row.target_kind == "run"
            for row in rows
        )
        _clear_setting(db, env.tenant_id, MODE_KEY)


def test_retry_chain_is_linear_not_star(env: SimpleNamespace) -> None:
    """每次重试的 ``parent_run_id`` 指向**最近一次尝试**，而不是持有幂等键的祖先。"""

    first = _begin(env)
    adapter.abort_shadow_import(first, error=ValueError("第一次失败"))
    second = _begin(env)
    adapter.abort_shadow_import(second, error=ValueError("第二次失败"))
    third = _begin(env)

    with session_for(env.tenant_id) as db:
        child_1 = _fetch_run(db, second)
        child_2 = _fetch_run(db, third)
        assert child_1.parent_run_id == first.run_id
        assert child_2.parent_run_id == second.run_id  # 不是 first
        assert child_2.idempotency_key is None
        assert db.execute(
            select(func.count()).select_from(RuleSourceArtifact).where(
                RuleSourceArtifact.rule_set_id == env.rule_set_id
            )
        ).scalar_one() == 1
