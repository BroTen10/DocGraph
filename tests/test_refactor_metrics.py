# -*- coding: utf-8 -*-
"""E0.1 重构指标基座测试（数据底座层）：相关 ID、追加型指标事件与租户隔离。

背景（docs/DocGraph智能规则与证据架构重构-开发任务拆解.md Task E0.1）：
重构前必须能回答"新链路是否减少人工、提高覆盖、减少错误"。为此需要：
1. 一个领域中立的指标事件表，只存**计数 / ID / 原因码**，绝不存规则或 OCR 正文；
2. 导入 / 图谱 / OCR / 审查 / 人工修正五段链路可被同一个 correlation_id 串起来；
3. 指标写入可一键关闭（Kill Switch），关闭或写失败都不影响主流程；
4. 旧任务行（raw SQL 省略新列）仍能读出，新列必须有 server_default。

本文件只保留**数据底座层**（观测基座 A）的用例：不依赖三张任务表的新列，
也不依赖导入 / OCR / 审查 / 图谱服务，对应提交 1。
任务链路贯通（含第 2、4 点的落库与 trail 断言）在 ``tests/test_pipeline_correlation.py``。

共享夹具与 helper 在 ``tests/refactor_metrics_world.py``（该文件名不会被 pytest 收集）；
两个文件都通过 ``from refactor_metrics_world import ...`` 复用同一套建 schema 逻辑，
因此本文件可以单独运行。

运行（需 Postgres，TEST_DATABASE_URL 指向 *_test 库）：
    pytest tests/test_refactor_metrics.py -q
"""

from __future__ import annotations

import json
import threading
from uuid import uuid4

import pytest
from sqlalchemy import Text, text

from app.database import engine, init_db
from app.models import RefactorMetricEvent
from app.observability import (
    CORRELATION_ID_PATTERN,
    PIPELINE_VERSION_LEGACY,
    bind_correlation,
    bind_request,
    clear_context,
    correlation_context,
    current_correlation_id,
    new_correlation_id,
    normalize_correlation_id,
)
from app.services import refactor_metrics as metrics
from refactor_metrics_world import (  # noqa: F401  (world / autouse fixture 由 pytest 发现)
    World,
    _cid,
    _metrics_enabled_by_default,
    _session,
    world,
)

# ---------------------------------------------------------------- 1) 原语


def test_correlation_primitives_and_bind_request() -> None:
    assert normalize_correlation_id("abc.DEF-123_") == "abc.DEF-123_"
    assert normalize_correlation_id("  空白被拒绝  ") is None
    assert normalize_correlation_id("bad id!") is None
    assert normalize_correlation_id("") is None
    assert normalize_correlation_id(None) is None
    assert normalize_correlation_id("a" * 65) is None
    assert CORRELATION_ID_PATTERN is not None

    generated = new_correlation_id()
    assert len(generated) == 32 and CORRELATION_ID_PATTERN.fullmatch(generated)

    clear_context()
    assert current_correlation_id() is None
    assert bind_correlation("cid-x") == "cid-x"
    assert current_correlation_id() == "cid-x"
    bound = bind_correlation(None)
    assert bound == current_correlation_id()
    assert CORRELATION_ID_PATTERN.fullmatch(bound)

    with correlation_context("http-cid") as effective:
        assert effective == "http-cid"
        assert current_correlation_id() == "http-cid"
    assert current_correlation_id() == bound  # 退出后恢复原值

    clear_context()
    # 未显式给 correlation 时回落到 request_id（HTTP 中间件语义）
    bind_request("rid-1", "1.2.3.4")
    assert current_correlation_id() == "rid-1"
    assert bind_request("rid-2", None, correlation_id="cid-from-header") == "cid-from-header"
    assert current_correlation_id() == "cid-from-header"
    clear_context()
    assert current_correlation_id() is None


def test_bare_thread_does_not_inherit_correlation() -> None:
    seen: dict[str, str | None] = {}
    with correlation_context("parent-cid"):
        worker = threading.Thread(target=lambda: seen.setdefault("cid", current_correlation_id()))
        worker.start()
        worker.join(5)
    assert seen["cid"] is None  # 裸线程不继承 contextvar：必须显式传入


# ---------------------------------------------------------------- 2) 事件写入边界


def test_free_text_and_invalid_values_are_rejected(world: World) -> None:
    # 表内不得有任何 Text/正文字段：指标只存计数、ID 与原因码
    text_columns = [
        column.name
        for column in RefactorMetricEvent.__table__.columns
        if isinstance(column.type, Text)
    ]
    assert text_columns == []

    cid = _cid("reject")
    with _session(world.tenant_a) as db:
        event = metrics.record_event(
            db,
            tenant_id=world.tenant_a,
            stage="import",
            event_type="import_summary",
            counts={
                "rule_text": "这是一段规则正文，绝不该落库",
                "note": "另一段正文",
                "is_ok": True,
                "ok_count": 3,
                "bad key": 1,
                "negative": -2,
            },
            refs={
                "note": "正文不该进 refs",
                "run_id": "run-1",
                "task_id": str(uuid4()),
                "bad": "contains space",
                "too_long": "x" * 65,
            },
            correlation_id=cid,
        )
        assert event is not None
        db.commit()
        assert event.counts == {"ok_count": 3, "negative": -2}
        assert set(event.refs) == {"run_id", "task_id"}

        with pytest.raises(ValueError):
            metrics.record_event(
                db,
                tenant_id=world.tenant_a,
                stage="import",
                event_type="import_summary",
                reason_code="自由文本原因",
            )
        with pytest.raises(ValueError):
            metrics.record_event(
                db, tenant_id=world.tenant_a, stage="not-a-stage", event_type="import_summary"
            )
        with pytest.raises(ValueError):
            metrics.record_event(
                db, tenant_id=world.tenant_a, stage="import", event_type="not-a-type"
            )

        # 上限：counts ≤ 64 项；refs 受白名单约束（17 < 20，上限是防御性兜底）
        # E7.3 起 REF_KEYS 为 17（加性新增 ``knowledge_id``：⑧ 与 E7.4 要按知识行筛事件）。
        capped = metrics.record_event(
            db,
            tenant_id=world.tenant_a,
            stage="import",
            event_type="import_summary",
            counts={f"k_{i}": i for i in range(100)},
            refs={key: f"v{i}" for i, key in enumerate(metrics.REF_KEYS)},
            correlation_id=cid,
        )
        db.commit()
        assert len(capped.counts) == metrics.MAX_COUNT_KEYS == 64
        assert len(capped.refs) == len(metrics.REF_KEYS) == 17
        assert metrics.MAX_REF_KEYS == 20
        assert set(capped.refs) == set(metrics.REF_KEYS)
        # 非法 refs 名（不在白名单）全部被丢弃
        assert set(metrics.clean_refs({f"r_{i}": f"v{i}" for i in range(30)})) == set()


def test_record_event_safely_never_raises(world: World) -> None:
    cid = _cid("safe")
    event = metrics.record_event_safely(
        tenant_id=world.tenant_a,
        stage="human",
        event_type="human_summary",
        counts={"human_decision": 1},
        correlation_id=cid,
    )
    assert event is not None and event.id is not None
    with _session(world.tenant_a) as db:
        assert metrics.aggregate_events(db, world.tenant_a, correlation_id=cid)["counts"] == {
            "human_decision": 1
        }
    # 非法参数只 warning，不抛
    assert (
        metrics.record_event_safely(
            tenant_id=world.tenant_a,
            stage="human",
            event_type="human_summary",
            reason_code="自由文本原因",
        )
        is None
    )


# ---------------------------------------------------------------- 3) HTTP 中间件


def test_http_middleware_echoes_correlation(world: World) -> None:
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:
        ok = client.get("/api/health", headers={"X-Correlation-ID": "cid-Abc.123"})
        assert ok.status_code == 200
        assert ok.headers.get("X-Correlation-ID") == "cid-Abc.123"

        # 非法头被忽略并替换为安全值
        bad = client.get("/api/health", headers={"X-Correlation-ID": "bad id!"})
        assert bad.status_code == 200
        replaced = bad.headers.get("X-Correlation-ID")
        assert replaced and replaced != "bad id!"
        assert CORRELATION_ID_PATTERN.fullmatch(replaced)


# ---------------------------------------------------------------- 4) 开关与环境


def test_metrics_env_kill_switch(monkeypatch) -> None:
    for raw in ("0", "false", "no", "OFF", "False"):
        monkeypatch.setenv("REFACTOR_METRICS_ENABLED", raw)
        assert metrics.metrics_write_enabled() is False, raw
    for raw in ("1", "true", "yes", "on", ""):
        monkeypatch.setenv("REFACTOR_METRICS_ENABLED", raw)
        assert metrics.metrics_write_enabled() is True, raw
    monkeypatch.delenv("REFACTOR_METRICS_ENABLED")
    assert metrics.metrics_write_enabled() is True  # 默认开启（E0.1 建立基线）
    # 进程内 Kill Switch 优先于环境变量
    metrics.set_metrics_write_enabled(False)
    assert metrics.metrics_write_enabled() is False


# ---------------------------------------------------------------- 5) 迁移与快照


def test_migration_idempotent_and_schema_contract(world: World) -> None:
    init_db()
    init_db()  # 连续两次：迁移必须幂等

    orm_columns = {column.name for column in RefactorMetricEvent.__table__.columns}
    with engine.connect() as conn:
        event_columns = {
            row[0]
            for row in conn.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'refactor_metric_events'"
                )
            )
        }
        assert orm_columns == event_columns

        details = {
            (row["table_name"], row["column_name"]): row
            for row in conn.execute(
                text(
                    "SELECT table_name, column_name, is_nullable, column_default "
                    "FROM information_schema.columns "
                    "WHERE table_name IN ('refactor_metric_events') "
                    "AND column_name IN ('correlation_id', 'pipeline_version', "
                    "'feature_flags_snapshot', 'stage', 'event_type', 'reason_code', "
                    "'counts', 'refs', 'dedup_key', 'created_at')"
                )
            ).mappings()
        }
        # 三张任务表新列的结构断言属于任务链路层，见 tests/test_pipeline_correlation.py

        assert details[("refactor_metric_events", "stage")]["is_nullable"] == "NO"
        assert details[("refactor_metric_events", "event_type")]["is_nullable"] == "NO"
        assert details[("refactor_metric_events", "reason_code")]["is_nullable"] == "YES"
        assert details[("refactor_metric_events", "dedup_key")]["is_nullable"] == "YES"
        assert details[("refactor_metric_events", "correlation_id")]["is_nullable"] == "YES"
        assert details[("refactor_metric_events", "counts")]["is_nullable"] == "NO"
        assert details[("refactor_metric_events", "refs")]["is_nullable"] == "NO"

        indexes = {
            row[0]
            for row in conn.execute(
                text("SELECT indexname FROM pg_indexes WHERE tablename = 'refactor_metric_events'")
            )
        }
        assert {
            "ix_refactor_metric_events_tenant_id",
            "ix_refactor_metric_events_correlation_id",
            "ix_refactor_metric_events_stage",
            "ix_refactor_metric_events_event_type",
            "ix_refactor_metric_events_created_at",
            "uq_refactor_metric_events_dedup",
        } <= indexes

    # dedup 唯一索引：同租户同 dedup_key 只允许一条
    cid = _cid("dedup")
    with _session(world.tenant_a) as db:
        for _ in range(2):
            db.add(
                RefactorMetricEvent(
                    tenant_id=world.tenant_a,
                    correlation_id=cid,
                    stage="import",
                    event_type="import_summary",
                    dedup_key="import:import_summary:same",
                    counts={},
                    refs={},
                )
            )
        with pytest.raises(Exception):
            db.commit()
        db.rollback()


def test_feature_flags_snapshot_and_pipeline_version_hooks(world: World) -> None:
    with _session(world.tenant_a) as db:
        snapshot = metrics.capture_feature_flags_snapshot(db, world.tenant_a)
    assert snapshot["schema"] == 1
    assert snapshot["source"] in {"defaults", "unavailable", "provider"}
    assert set(snapshot["flags"]) == set(metrics.DEFAULT_PIPELINE_FLAGS)
    assert all(value in {"off", "shadow", "canary", "on"} for value in snapshot["flags"].values())
    if snapshot["source"] == "defaults":
        assert set(snapshot["flags"].values()) == {"off"}
    json.dumps(snapshot)  # 必须 JSON 可序列化

    def boom(db, tenant_id):
        raise RuntimeError("provider 不可用")

    metrics.register_feature_flags_provider(boom)
    try:
        failed = metrics.capture_feature_flags_snapshot(None, None)
        assert failed["source"] == "unavailable"
        assert set(failed["flags"].values()) == {"off"}
    finally:
        metrics.register_feature_flags_provider(None)

    metrics.register_feature_flags_provider(
        lambda db, tenant_id: {"rules.parser_v2_mode": "shadow"}
    )
    try:
        provided = metrics.capture_feature_flags_snapshot(None, None)
        assert provided["source"] == "provider"
        assert provided["flags"]["rules.parser_v2_mode"] == "shadow"
    finally:
        metrics.register_feature_flags_provider(None)

    assert metrics.resolve_pipeline_version("import") == PIPELINE_VERSION_LEGACY
    metrics.register_pipeline_version_provider(lambda stage: "v2-preview")
    try:
        assert metrics.resolve_pipeline_version("import") == "v2-preview"
    finally:
        metrics.register_pipeline_version_provider(None)
    assert metrics.resolve_pipeline_version("import") == PIPELINE_VERSION_LEGACY
