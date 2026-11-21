# -*- coding: utf-8 -*-
"""E0.1 指标测试的共享底座：schema 夹具、World 数据类与通用 helper。

Task E0.1 的测试按两个提交拆分，本模块是两份测试共用的"数据底座"：

- 提交 1（数据底座层）：``tests/test_refactor_metrics.py``
  —— 指标事件表 / 相关 ID 原语 / HTTP 中间件 / 迁移结构；
- 提交 2（任务链路层）：``tests/test_pipeline_correlation.py``
  —— 导入 / 图谱 / OCR / 审查 / 人工修正如何被同一个 correlation_id 串起来。

本文件名不符合 ``pytest.ini`` 的 ``python_files = test_*.py *_test.py acceptance_*.py``，
因此不会被 pytest 收集（只作为被导入的辅助模块）。pytest 会把 ``tests/`` 目录放进
sys.path（仓库先例：``tests/run_graph_rule_tests.py`` 里的 ``from minimal_test_set import ...``），
所以两个测试文件直接 ``from refactor_metrics_world import ...`` 即可；下面另加一段最小的
sys.path 兜底，保证以别的方式（例如单独用 python 导入）运行时也能找到 ``tests/`` 与 ``backend/``。

共享方式：两个测试文件各自 ``from refactor_metrics_world import ...``，pytest 会把
导入到测试模块命名空间里的 fixture（含 autouse 的 ``_metrics_enabled_by_default``）
当作该模块自己的 fixture 注册，因此每个文件单独运行都会自行触发一次建 schema。
"""

from __future__ import annotations

import os
import sys
import time
import uuid
from dataclasses import dataclass
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.normpath(os.path.join(_TEST_DIR, "..", "backend"))
for _candidate in (_TEST_DIR, _BACKEND_DIR):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须在任何 app.* 导入之前与本模块的 DROP SCHEMA 之前（详见 db_safety 说明）。
from db_safety import bind_test_database, require_test_database  # noqa: E402

bind_test_database()

from app.database import SessionLocal, bind_tenant, engine, init_db  # noqa: E402
from app.models import Contract, Document, RuleSet, Tenant  # noqa: E402
from app.observability import PIPELINE_VERSION_LEGACY  # noqa: E402
from app.services import refactor_metrics as metrics  # noqa: E402

ALL_STAGES = ("import", "graph", "ocr", "review", "human")


@dataclass(frozen=True)
class World:
    tenant_a: uuid.UUID
    tenant_b: uuid.UUID
    rule_set_a: uuid.UUID
    contract_a: uuid.UUID
    document_a: uuid.UUID


@pytest.fixture(scope="module")
def world() -> World:
    """本模块独占 *_test 库：重建 schema 一次并准备两租户基础数据。

    只跑一次初始化是为了把几十秒的迁移开销摊薄；用例之间用独立 correlation_id /
    独立行隔离，不做全表断言。
    """
    require_test_database(engine)  # 库名不以 _test 结尾一律拒绝重建（数据事故防护）
    engine.dispose()
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()
    init_db()

    with SessionLocal() as db:
        tenant_a = Tenant(name="指标租户 A", status="active")
        tenant_b = Tenant(name="指标租户 B", status="active")
        db.add_all([tenant_a, tenant_b])
        db.flush()

        rule_set = RuleSet(tenant_id=tenant_a.id, name=f"metrics-{uuid4().hex[:8]}")
        db.add(rule_set)
        db.flush()

        contract = Contract(
            tenant_id=tenant_a.id, rule_set_id=rule_set.id, contract_no="METRICS-1"
        )
        db.add(contract)
        db.flush()

        document = Document(
            tenant_id=tenant_a.id,
            contract_id=contract.id,
            file_name="指标单证.pdf",
            file_path="/tmp/指标单证.pdf",
            file_type="pdf",
            doc_type="其他",
        )
        db.add(document)
        db.commit()
        return World(
            tenant_a=tenant_a.id,
            tenant_b=tenant_b.id,
            rule_set_a=rule_set.id,
            contract_a=contract.id,
            document_a=document.id,
        )


@pytest.fixture(autouse=True)
def _metrics_enabled_by_default(monkeypatch):
    """每个用例都从"指标写入默认开启 + 无环境变量覆盖"开始。"""
    saved = os.environ.pop("REFACTOR_METRICS_ENABLED", None)
    metrics.set_metrics_write_enabled(None)
    yield
    metrics.set_metrics_write_enabled(None)
    if saved is not None:
        os.environ["REFACTOR_METRICS_ENABLED"] = saved


def _cid(tag: str) -> str:
    return f"test-{tag}-{uuid4().hex[:16]}"


def _session(tenant_id: uuid.UUID):
    db = SessionLocal()
    bind_tenant(db, tenant_id)
    return db


def _task(tenant_id, rule_set_id, **kwargs) -> SimpleNamespace:
    base = dict(
        task_id=uuid4().hex,
        tenant_id=str(tenant_id),
        rule_set_id=str(rule_set_id),
        user_id=None,
        file_name="规则清单.xlsx",
        status="pending",
        message="",
        total_chunks=0,
        parsed_chunks=0,
        total_rules=0,
        imported_rules=0,
        import_errors=0,
        conflict_found=0,
        result=None,
        error=None,
        correlation_id=None,
        pipeline_version=PIPELINE_VERSION_LEGACY,
        feature_flags_snapshot={},
    )
    base.update(kwargs)
    return SimpleNamespace(**base)


def _wait_for(predicate, timeout: float = 5.0):
    deadline = time.time() + timeout
    result = None
    while time.time() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.05)
    return result
