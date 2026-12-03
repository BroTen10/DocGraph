# -*- coding: utf-8 -*-
"""E0.1 任务链路贯通测试（任务链路层）：一个 correlation_id 串起导入 → 图谱 → OCR → 审查 → 人工修正。

背景（docs/DocGraph智能规则与证据架构重构-开发任务拆解.md Task E0.1）：
重构前必须能回答"新链路是否减少人工、提高覆盖、减少错误"。为此需要：
1. 一个领域中立的指标事件表，只存**计数 / ID / 原因码**，绝不存规则或 OCR 正文；
2. 导入 / 图谱 / OCR / 审查 / 人工修正五段链路可被同一个 correlation_id 串起来；
3. 指标写入可一键关闭（Kill Switch），关闭或写失败都不影响主流程；
4. 旧任务行（raw SQL 省略新列）仍能读出，新列必须有 server_default。

本文件只保留**任务链路层**的用例：依赖三张任务表（rule_import_runs / ocr_tasks /
review_tasks）的新列与导入 / OCR / 审查 / 图谱服务的贯通改动，对应提交 2。
数据底座层（相关 ID 原语、指标事件写入边界、租户隔离、迁移结构、环境开关）在
``tests/test_refactor_metrics.py``。

共享夹具与 helper 在 ``tests/refactor_metrics_world.py``（该文件名不会被 pytest 收集）；
两个文件都通过 ``from refactor_metrics_world import ...`` 复用同一套建 schema 逻辑，
因此本文件可以单独运行。

运行（需 Postgres，TEST_DATABASE_URL 指向 *_test 库）：
    pytest tests/test_pipeline_correlation.py -q
"""

from __future__ import annotations

import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from app.database import SessionLocal, engine
from app.models import (
    OcrTask,
    RefactorMetricEvent,
    ReviewResult,
    ReviewTask,
    RuleImportRun,
    Tenant,
)
from app.observability import (
    PIPELINE_VERSION_LEGACY,
    correlation_context,
    current_correlation_id,
)
from app.services import graph_build_progress, ocr_task_service, review_service  # noqa: E402
from app.services import refactor_metrics as metrics  # noqa: E402
from app.services import rule_import_run_service as run_svc  # noqa: E402
from app.services import rule_import_task  # noqa: E402
from refactor_metrics_world import (  # noqa: F401  (world / autouse fixture 由 pytest 发现)
    ALL_STAGES,
    World,
    _cid,
    _metrics_enabled_by_default,
    _session,
    _task,
    _wait_for,
    world,
)

# ---------------------------------------------------------------- 1) 事件与聚合（trail 需读三张任务表新列）


def test_record_event_persists_and_aggregates(world: World) -> None:
    cid = _cid("agg")
    other = _cid("other")
    with _session(world.tenant_a) as db:
        for stage, event_type in (
            ("import", "import_summary"),
            ("graph", "graph_summary"),
            ("ocr", "ocr_summary"),
            ("review", "review_summary"),
            ("human", "human_decision"),
        ):
            metrics.record_event(
                db,
                tenant_id=world.tenant_a,
                stage=stage,
                event_type=event_type,
                counts={"event_n": 2},
                refs={"run_id": "run-1"},
                reason_code="ok",
                correlation_id=cid,
            )
        metrics.record_event(
            db,
            tenant_id=world.tenant_a,
            stage="ocr",
            event_type="ocr_failure",
            counts={"event_n": 1},
            correlation_id=other,
        )
        db.commit()

    with _session(world.tenant_a) as db:
        agg = metrics.aggregate_events(db, world.tenant_a, correlation_id=cid)
        assert agg["event_count"] == 5
        assert agg["counts"]["event_n"] == 10
        assert set(agg["stages"]) == set(ALL_STAGES)
        assert agg["reason_codes"] == {"ok": 5}

        by_corr = metrics.aggregate_by_correlation(db, world.tenant_a, cid)
        assert by_corr["event_count"] == 5
        assert by_corr["counts"]["event_n"] == 10
        assert set(by_corr["stages"]) == set(ALL_STAGES)

        trail = metrics.correlation_trail(db, world.tenant_a, cid)
        assert len(trail["events"]) == 5
        assert trail["counts"]["event_n"] == 10
        assert trail["refs"]["run_id"] == "run-1"
        assert trail["import_runs"] == []
        assert trail["ocr_tasks"] == []
        assert trail["review_tasks"] == []

        filtered = metrics.aggregate_events(
            db, world.tenant_a, stage="ocr", correlation_id=cid
        )
        assert filtered["event_count"] == 1
        # 另一条 correlation 不计入
        assert metrics.aggregate_events(db, world.tenant_a, correlation_id=other)["event_count"] == 1


# ---------------------------------------------------------------- 2) 导入汇总对账


def test_import_summary_reconciles_and_dedups(world: World) -> None:
    cid = _cid("import")
    task = _task(
        world.tenant_a,
        world.rule_set_a,
        status="done",
        total_chunks=5,
        parsed_chunks=5,
        total_rules=6,
        imported_rules=4,
        import_errors=1,
        conflict_found=3,
        correlation_id=cid,
        pipeline_version=PIPELINE_VERSION_LEGACY,
        feature_flags_snapshot={
            "schema": 1,
            "source": "defaults",
            "captured_at": "2026-11-21T00:00:00+00:00",
            "flags": dict(metrics.DEFAULT_PIPELINE_FLAGS),
        },
    )
    task.result = {
        "errors": ["第 2 条：跳过", "第 5 条：跳过"],
        "source_coverage": {
            "expected_rows": 8,
            "covered_rows": 7,
            "missing_rows": ["规则!9"],
            "unexpected_rows": [],
        },
        "conflict_report": {
            "total_defects": 3,
            "by_severity": {"error": 1, "warning": 2, "info": 0},
        },
    }
    run_svc.persist_task(task)

    with _session(world.tenant_a) as db:
        run = db.execute(
            select(RuleImportRun).where(RuleImportRun.task_id == task.task_id)
        ).scalars().one()
        assert run.correlation_id == cid
        assert run.pipeline_version == PIPELINE_VERSION_LEGACY
        assert run.feature_flags_snapshot["source"] == "defaults"
        assert set(run.feature_flags_snapshot["flags"]) == set(metrics.DEFAULT_PIPELINE_FLAGS)

        agg = metrics.aggregate_events(
            db,
            world.tenant_a,
            stage="import",
            event_type="import_summary",
            correlation_id=cid,
        )
        counts = agg["counts"]
        coverage = task.result["source_coverage"]
        report = task.result["conflict_report"]
        assert counts["rule_total"] == 6
        assert counts["rule_imported"] == 4
        assert counts["parse_error"] == 2  # errors 条数优先于 task.import_errors
        assert counts["source_row_expected"] == coverage["expected_rows"]
        assert counts["source_row_covered"] == coverage["covered_rows"]
        assert counts["source_row_missing"] == len(coverage["missing_rows"])
        assert counts["defect_total"] == report["total_defects"] == 3
        assert counts["defect_error"] == 1 and counts["defect_warning"] == 2

        trail = metrics.correlation_trail(db, world.tenant_a, cid)
        assert [row["id"] for row in trail["import_runs"]] == [str(run.id)]
        assert trail["refs"]["rule_set_id"] == str(world.rule_set_a)

    # 终态重复 persist：只有 1 条 import_summary
    task.status = "done"
    run_svc.persist_task(task)
    run_svc.persist_task(task)
    with _session(world.tenant_a) as db:
        assert (
            metrics.aggregate_events(
                db,
                world.tenant_a,
                stage="import",
                event_type="import_summary",
                correlation_id=cid,
            )["event_count"]
            == 1
        )


# ---------------------------------------------------------------- 3) 任务入口


def test_create_task_captures_context_correlation(world: World) -> None:
    with correlation_context("http-cid-import"):
        task = rule_import_task.create_task(
            str(world.rule_set_a), world.tenant_a, uuid4(), "规则清单.xlsx"
        )
    assert task.correlation_id == "http-cid-import"
    assert task.pipeline_version == PIPELINE_VERSION_LEGACY
    assert isinstance(task.feature_flags_snapshot, dict)
    # 兼容约束：新字段不进 to_dict()（对外 API 输出键不能变）
    assert "correlation_id" not in task.to_dict()
    assert "pipeline_version" not in task.to_dict()
    assert "feature_flags_snapshot" not in task.to_dict()


# ---------------------------------------------------------------- 4) 线程贯通


def test_ocr_thread_binds_correlation_and_emits_summary(world: World, monkeypatch) -> None:
    cid = _cid("ocr")
    seen: dict[str, str | None] = {}
    done = threading.Event()

    def fake_process_document(doc, key_fields=None, db=None, extra_instructions=None, tenant_id=None):
        seen["cid"] = current_correlation_id()
        done.set()
        return {
            "success": True,
            "text": "正文不进指标",
            "fields": {"doc_no": "X1"},
            "has_stamp": None,
            "confidence": 0.9,
            "layout": {},
        }

    monkeypatch.setattr(ocr_task_service, "process_document", fake_process_document)

    with _session(world.tenant_a) as db:
        task = ocr_task_service.start_ocr_for_doc(
            db, world.tenant_a, world.rule_set_a, world.document_a, correlation_id=cid
        )
    assert task.correlation_id == cid
    assert done.wait(5)
    assert seen["cid"] == cid

    def _summary_ready():
        with _session(world.tenant_a) as db:
            agg = metrics.aggregate_events(db, world.tenant_a, stage="ocr", correlation_id=cid)
            return agg if agg["event_count"] else None

    agg = _wait_for(_summary_ready)
    assert agg is not None, "OCR 终态未写出 ocr_summary 事件"
    assert agg["counts"]["ocr_success"] == 1


def test_review_thread_binds_correlation(world: World, monkeypatch) -> None:
    cid = _cid("review")
    seen: dict[str, str | None] = {}
    done = threading.Event()

    def fake_pipeline(db, tenant_id, task, contract, docs, snapshot_id=None):
        seen["cid"] = current_correlation_id()
        done.set()

    monkeypatch.setattr(review_service, "_run_review_pipeline", fake_pipeline)
    with _session(world.tenant_a) as db:
        task = review_service.start_review(
            db,
            world.tenant_a,
            uuid4(),
            world.contract_a,
            correlation_id=cid,
            # 本用例只验证线程上下文，不构造发布版本；显式走历史兼容读径。
            force_legacy=True,
        )
    assert task.correlation_id == cid
    assert done.wait(5)
    assert seen["cid"] == cid


def test_graph_build_emits_summary_event_with_snapshot_ref(world: World, monkeypatch) -> None:
    cid = _cid("graph")
    snapshot_id = uuid4()
    seen: dict[str, str | None] = {}

    def fake_build_graph(
        *, db, tenant_id, rule_set_id, auto_confirm_all, operator, progress_callback=None
    ):
        seen["cid"] = current_correlation_id()
        if progress_callback:
            progress_callback("构图", 50, "构建中")
        return SimpleNamespace(
            snapshot_id=snapshot_id,
            graph_id="graph-1",
            node_count=3,
            edge_count=2,
            rule_count=1,
            auto_confirmed_count=1,
            manual_pending_count=0,
        )

    monkeypatch.setattr(graph_build_progress.graph_builder_service, "build_graph", fake_build_graph)

    task_id = graph_build_progress.start_async_build(
        tenant_id=world.tenant_a,
        user_id=uuid4(),
        rule_set_id=str(world.rule_set_a),
        correlation_id=cid,
    )
    state = graph_build_progress.get_build_task(task_id, world.tenant_a)
    assert state is not None
    assert state.correlation_id == cid
    # 兼容约束：新字段不进 to_dict()
    assert "correlation_id" not in state.to_dict()
    assert "pipeline_version" not in state.to_dict()
    assert "feature_flags_snapshot" not in state.to_dict()

    def _summary_ready():
        with _session(world.tenant_a) as db:
            agg = metrics.aggregate_events(db, world.tenant_a, stage="graph", correlation_id=cid)
            return agg if agg["event_count"] else None

    agg = _wait_for(_summary_ready)
    assert agg is not None, "图谱构建终态未写出 graph_summary 事件"
    assert agg["counts"]["node_count"] == 3 and agg["counts"]["edge_count"] == 2
    assert seen["cid"] == cid
    with _session(world.tenant_a) as db:
        trail = metrics.correlation_trail(db, world.tenant_a, cid)
        assert trail["refs"]["snapshot_id"] == str(snapshot_id)


# ---------------------------------------------------------------- 5) 人工修正


def _make_review_result(db, world: World, *, correlation_id: str) -> tuple[ReviewTask, ReviewResult]:
    review_task = ReviewTask(
        tenant_id=world.tenant_a,
        contract_id=world.contract_a,
        status="completed",
        progress=100,
        correlation_id=correlation_id,
    )
    db.add(review_task)
    db.flush()
    result = ReviewResult(
        tenant_id=world.tenant_a,
        task_id=review_task.id,
        rule_id=uuid4(),
        rule_text="规则正文不进指标",
        doc_type="其他",
        check_category="completeness",
        result="pass",
        status="closed",
        detail={},
    )
    db.add(result)
    db.commit()
    return review_task, result


def test_human_override_records_event_with_correlation_and_ref(world: World) -> None:
    cid = _cid("human")
    with _session(world.tenant_a) as db:
        review_task, result = _make_review_result(db, world, correlation_id=cid)
        result_id, review_task_id = result.id, review_task.id

    with _session(world.tenant_a) as db:
        review_service.update_result_status(
            db, world.tenant_a, result_id, verdict="fail", note="票面确实不符", by_user_id=uuid4()
        )

    with _session(world.tenant_a) as db:
        agg = metrics.aggregate_events(db, world.tenant_a, stage="human", correlation_id=cid)
        assert agg["event_count"] == 1
        assert agg["reason_codes"] == {"verdict_override": 1}
        assert agg["counts"]["human_decision"] == 1
        trail = metrics.correlation_trail(db, world.tenant_a, cid)
        assert trail["refs"]["review_result_id"] == str(result_id)
        assert [row["id"] for row in trail["review_tasks"]] == [str(review_task_id)]


def test_human_aggregate_metrics_reads_correction_ledger(world: World) -> None:
    from app.models import LlmCorrection

    # 专用租户：本用例对修正账本做全量断言，不受同模块其它用例写入的账本影响
    with SessionLocal() as db:
        tenant = Tenant(name=f"人工指标-{uuid4().hex[:8]}", status="active")
        db.add(tenant)
        db.commit()
        tenant_id = tenant.id

    with _session(tenant_id) as db:
        db.add_all(
            [
                LlmCorrection(
                    tenant_id=tenant_id,
                    scope="review_judge",
                    signature=uuid4().hex,
                    field="result",
                    before="pass",
                    after="fail",
                    hit_count=3,
                ),
                LlmCorrection(
                    tenant_id=tenant_id,
                    scope="rule_edit",
                    signature=uuid4().hex,
                    field="doc_type",
                    before="a",
                    after="b",
                    hit_count=1,
                ),
            ]
        )
        db.commit()

    with _session(tenant_id) as db:
        agg = metrics.aggregate_human_metrics(db, tenant_id)
        assert agg["human_correction_count"] == 4
        assert agg["human_cluster_count"] == 2
        assert agg["human_repeat_correction_count"] == 1
        assert agg["human_touch_per_100_rules"] is None  # 缺省不计算比值
        with_total = metrics.aggregate_human_metrics(db, tenant_id, rule_total=100)
        assert with_total["human_touch_per_100_rules"] == 4.0


# ---------------------------------------------------------------- 6) 租户隔离（事件与 trail）


def test_tenant_isolation_of_events_and_trail(world: World) -> None:
    cid_a = _cid("iso-a")
    cid_b = _cid("iso-b")
    with _session(world.tenant_a) as db:
        metrics.record_event(
            db,
            tenant_id=world.tenant_a,
            stage="import",
            event_type="import_summary",
            counts={"event_n": 1},
            correlation_id=cid_a,
        )
        db.commit()
    with _session(world.tenant_b) as db:
        metrics.record_event(
            db,
            tenant_id=world.tenant_b,
            stage="import",
            event_type="import_summary",
            counts={"event_n": 100},
            correlation_id=cid_b,
        )
        db.commit()

    with _session(world.tenant_a) as db:
        rows = db.execute(select(RefactorMetricEvent)).scalars().all()
        assert rows and {row.tenant_id for row in rows} == {world.tenant_a}
        agg = metrics.aggregate_events(db, world.tenant_a, correlation_id=cid_b)
        assert agg["event_count"] == 0
        assert metrics.correlation_trail(db, world.tenant_a, cid_b)["events"] == []
        own = metrics.aggregate_events(db, world.tenant_a, correlation_id=cid_a)
        assert own["counts"] == {"event_n": 1}

    with _session(world.tenant_b) as db:
        trail = metrics.correlation_trail(db, world.tenant_b, cid_a)
        assert trail == {
            "import_runs": [],
            "ocr_tasks": [],
            "review_tasks": [],
            "events": [],
            "counts": {},
            "refs": {},
        }


# ---------------------------------------------------------------- 7) 旧行为不变


def test_legacy_rows_default_new_columns(world: World) -> None:
    """三张任务表的新列必须有 server_default；旧写入路径（raw SQL 省略新列）仍可插入。"""
    # 三张任务表新列的迁移结构（随 A/B 分层从底座用例 test_migration_idempotent_and_schema_contract 移来）
    with engine.connect() as conn:
        details = {
            (row["table_name"], row["column_name"]): row
            for row in conn.execute(
                text(
                    "SELECT table_name, column_name, is_nullable, column_default "
                    "FROM information_schema.columns "
                    "WHERE table_name IN ('ocr_tasks', 'review_tasks', 'rule_import_runs') "
                    "AND column_name IN ('correlation_id', 'pipeline_version', "
                    "'feature_flags_snapshot')"
                )
            ).mappings()
        }
        for table in ("ocr_tasks", "review_tasks", "rule_import_runs"):
            version = details[(table, "pipeline_version")]
            assert version["is_nullable"] == "NO" and "legacy-v1" in (version["column_default"] or "")
            assert details[(table, "correlation_id")]["is_nullable"] == "YES"
            snapshot = details[(table, "feature_flags_snapshot")]
            assert snapshot["is_nullable"] == "NO" and "{}" in (snapshot["column_default"] or "")

    ocr_id, review_id = uuid4(), uuid4()
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO ocr_tasks (id, rule_set_id, scope, contract_id, status, progress, "
                "total_count, done_count, success_count, failed_count, failures, "
                "applied_config, tenant_id) "
                "VALUES (:id, :rs, 'single_doc', NULL, 'completed', 100, "
                "1, 1, 1, 0, '[]'::jsonb, '{}'::jsonb, :tenant)"
            ),
            {"id": ocr_id, "rs": world.rule_set_a, "tenant": world.tenant_a},
        )
        conn.execute(
            text(
                "INSERT INTO review_tasks (id, contract_id, status, progress, summary, tenant_id) "
                "VALUES (:id, :contract, 'completed', 100, '{}'::jsonb, :tenant)"
            ),
            {"id": review_id, "contract": world.contract_a, "tenant": world.tenant_a},
        )

    with _session(world.tenant_a) as db:
        ocr_task = db.get(OcrTask, ocr_id)
        review_task = db.get(ReviewTask, review_id)
        for row in (ocr_task, review_task):
            assert row.pipeline_version == PIPELINE_VERSION_LEGACY
            assert row.correlation_id is None
            assert row.feature_flags_snapshot == {}

    # 旧任务行没有 correlation_id：按 run/task id 仍可入 trail（这里断言不报错且为空）
    with _session(world.tenant_a) as db:
        assert metrics.correlation_trail(db, world.tenant_a, _cid("missing"))["events"] == []


# ---------------------------------------------------------------- 8) 回滚与失败隔离


def test_kill_switch_and_metric_failure_do_not_break_import(world: World, monkeypatch) -> None:
    cid = _cid("kill")
    metrics.set_metrics_write_enabled(False)
    try:
        assert metrics.metrics_write_enabled() is False
        with _session(world.tenant_a) as db:
            assert (
                metrics.record_event(
                    db,
                    tenant_id=world.tenant_a,
                    stage="import",
                    event_type="import_summary",
                    counts={"event_n": 1},
                    correlation_id=cid,
                )
                is None
            )
            db.commit()
        with _session(world.tenant_a) as db:
            assert metrics.aggregate_events(db, world.tenant_a, correlation_id=cid)["event_count"] == 0

        task = _task(
            world.tenant_a, world.rule_set_a, status="done", imported_rules=1, correlation_id=cid
        )
        run_svc.persist_task(task)  # 落档仍成功
        with _session(world.tenant_a) as db:
            run = db.execute(
                select(RuleImportRun).where(RuleImportRun.task_id == task.task_id)
            ).scalars().one()
            assert run.status == "done" and run.correlation_id == cid
            assert metrics.aggregate_events(db, world.tenant_a, correlation_id=cid)["event_count"] == 0
    finally:
        metrics.set_metrics_write_enabled(None)

    # 指标事件写入抛异常：导入落档不受影响
    def boom(*args, **kwargs):
        raise RuntimeError("指标写入炸了")

    monkeypatch.setattr(metrics, "record_import_summary", boom)
    task2 = _task(world.tenant_a, world.rule_set_a, status="done", imported_rules=2)
    run_svc.persist_task(task2)
    with _session(world.tenant_a) as db:
        run2 = db.execute(
            select(RuleImportRun).where(RuleImportRun.task_id == task2.task_id)
        ).scalars().one()
        assert run2.status == "done" and run2.imported_rules == 2
