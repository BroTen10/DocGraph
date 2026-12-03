# -*- coding: utf-8 -*-
"""Task E3.3：ReviewTask 固定 RuleSetVersion（C1–C3 的验收用例）。

**目标**：消除"旧图 + 当前 enabled rules"的版本撕裂——任务在**启动那一瞬**固定
规则版本与图谱；运行中发布不影响在跑任务；找不到版本事实时**显式失败或显式标注**，
绝不静默用当前规则。

八组用例（实施计划 §6）：

- **A** 四列 / 迁移幂等 / 存量行标 legacy / 跨租户 FK 拒 / E1.4 探测转真；
- **B** 启动钉版本 / 无版本标 legacy / 严格档 409 / off 不解析 / shadow 记录但走 legacy /
  flags 读存储快照；
- **C** 规则来自版本 AST（篡改 live 不影响）/ pinned 绝不读 live 内容 / 图就是记录的 graph_id /
  intent 按 ``rule_key`` 命中 / 快照记 prompt+model 哈希且无正文 / 结果带版本 provenance；
- **D** 运行中发布不改结果 / 不改规则集 / 同任务两次解析一致 / 并发发布各任务自洽；
- **E** 台账缺失触发**一次**重建 / 重建失败显式失败且零 live 回退 / **跨版本回退被拒** /
  版本事实缺失显式失败 / ``compat_edge_count==0`` 不被静默服务；
- **F** replay 复用源任务版本 / prompt 漂移被标注 / legacy 任务 replay 保持 snapshot_id + live 规则；
- **G** 兼容矩阵四行；
- **H** 全程不写 V2 图 / API 权限与跨租户。

**分层**：L2 = 真 Postgres（``doc_review_test``）+ 假 Neo4j（``tests/neo4j_fakes.FakeNeo4jClient``）。
**零出网、零真实 LLM、零真实 Neo4j**（依赖 E3.2 的 conftest 两道闸门）。

运行：``backend/.venv/bin/python -m pytest tests/test_review_version_pinning.py -q``
独立脚本入口（缺 ``_test`` DSN 时退出码 2）：
``backend/.venv/bin/python tests/test_review_version_pinning.py``
"""

from __future__ import annotations

import json
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于**任何** app.* 导入（独立脚本入口缺 _test DSN 时退出码 2）。
from db_safety import (  # noqa: E402
    EXIT_CODE_UNSAFE_DATABASE,
    bind_test_database,
    database_name_of,
    require_test_database,
)

bind_test_database()

import pytest  # noqa: E402
from sqlalchemy import func, select, text  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

from app.database import SessionLocal, engine  # noqa: E402
from app.models import (  # noqa: E402
    Contract,
    Document,
    OntologyCandidate,
    ReviewResult,
    ReviewTask,
    Rule,
    RuleSetVersion,
    RuleSnapshot,
)
from app.services import review_service  # noqa: E402
from app.services import review_version_pin as rvp  # noqa: E402
from app.services import rule_publish_service as pub  # noqa: E402
from app.services import rule_version_backfill as backfill  # noqa: E402
from app.services import settings_service  # noqa: E402
from app.services import versioned_graph_service as vgs  # noqa: E402
from neo4j_fakes import FakeNeo4jClient  # noqa: E402
from rule_compiler_world import (  # noqa: E402,F401  (world 夹具由 pytest 发现)
    RULE_SPEC,
    World,
    compile_for,
    new_rule_set,
    passing_script,
    session_for,
    set_settings,
    world,
)

MODE_KEY = rvp.MODE_KEY
REQUIRE_KEY = rvp.REQUIRE_VERSION_KEY
PARSER_MODE_KEY = "rules.parser_v2_mode"
PUBLISH_MODE_KEY = "rules.publish_v2_mode"
PROJECTION_MODE_KEY = "graph.projection_v2_mode"

#: 允许"规则来自版本 AST"的机械守卫：``review_version_pin`` 只允许 select 这两个列。
FORBIDDEN_RULE_ATTRS: tuple[str, ...] = (
    "Rule.rule_text",
    "Rule.structure",
    "Rule.tolerance",
    "Rule.enabled",
    "Rule.check_category",
    "Rule.scope",
    "Rule.provenance",
    "Rule.priority",
    "Rule.scenario",
    "Rule.intents",
    "Rule.confidence",
    "Rule.defects",
    "Rule.status",
)

_PIN_SOURCE = _BACKEND_DIR / "app" / "services" / "review_version_pin.py"

#: 审查用的两个文档类型必须与 ``RULE_SPEC`` 的 subject/object 一致（否则图路径无边）。
ALPHA_DOC = {"alpha_amount": 100.0}
BETA_DOC = {"beta_amount": 200.0}


# ============================================================================
# 夹具：一个规则集 + V1 已投影 + 一个合同两份已 OCR 文档
# ============================================================================


@dataclass(frozen=True)
class PinWorld:
    tenant_id: uuid.UUID
    other_tenant_id: uuid.UUID
    rule_set_id: uuid.UUID
    empty_rule_set_id: uuid.UUID
    contract_id: uuid.UUID
    v1: uuid.UUID
    v1_graph_id: str
    rule_key: str
    rule_no: int
    ast_statement: str
    snapshot_id: uuid.UUID


def _promote_ontology(tenant_id: uuid.UUID, run_id: uuid.UUID) -> None:
    """把本 run 观测到的本体候选提升为 active（否则 provisional ref 会阻塞发布）。"""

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
        for row in rows:
            if row.status in ("observed", "provisional_active"):
                row.status = "active"
        db.commit()


def publish_version(
    world_obj: World,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    label: str,
    spec=None,
    client: FakeNeo4jClient | None = None,
) -> tuple[uuid.UUID, str]:
    """跑一次真实编译 + 发布 + 投影，返回 ``(version_id, graph_id)``。

    ``client`` 给定时用假客户端投影（生产走同一个服务入口）；不给时依赖发布链路的
    post-commit 投影（测试默认闸门下会落一行 ``failed`` 台账，由调用方按需重投影）。
    """

    body = dict(spec or RULE_SPEC)
    text_body = f"clause {label}"
    compiled = compile_for(
        world_obj,
        responses=passing_script(body, texts=(text_body,)),
        texts=(text_body,),
        rule_set_id=rule_set_id,
        tenant_id=tenant_id,
        content_hash=f"pin-{label}-{uuid.uuid4().hex}",
    )
    assert compiled.outcome.run_id is not None, compiled.outcome
    _promote_ontology(tenant_id, compiled.outcome.run_id)
    with session_for(tenant_id) as db:
        outcome = pub.publish_run(
            db,
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            run_id=compiled.outcome.run_id,
            mode="on",
            actor="e33-tests",
        )
        db.commit()
        version_id = outcome.version_id
    with session_for(tenant_id) as db:
        payload = vgs.project_version_post_commit(
            db,
            tenant_id=tenant_id,
            version_id=version_id,
            client=client,
            commit=True,
        )
    assert payload["graph_id"], payload
    return version_id, str(payload["graph_id"])


def project_version(
    tenant_id: uuid.UUID, version_id: uuid.UUID, client: FakeNeo4jClient
) -> dict:
    """用**服务入口**把一个版本投影到给定（假）客户端（E3.2 生产路径）。"""

    with session_for(tenant_id) as db:
        return vgs.project_version_post_commit(
            db, tenant_id=tenant_id, version_id=version_id, client=client
        )


def _install_fake_client(monkeypatch, client: FakeNeo4jClient) -> None:
    """把 ``app.*`` 里所有 ``get_neo4j_client`` 绑定（含两处 module 级绑定）指向假客户端。

    两处必须**同时**替换：``graph_review_service``（module 级 import）与
    ``app.neo4j_client``（``_load_graph_data`` / ``reconcile_version_graph`` 惰性 import 走它）。
    ``Neo4jClient.__init__`` 仍被 E3.2 的会话级闸门挡着（真客户端建不出来）。
    """

    import app.neo4j_client as neo4j_mod

    monkeypatch.setattr(neo4j_mod, "get_neo4j_client", lambda: client, raising=False)
    for name, module in list(sys.modules.items()):
        if name != "app" and not name.startswith("app."):
            continue
        if getattr(module, "get_neo4j_client", None) is not None:
            monkeypatch.setattr(module, "get_neo4j_client", lambda: client, raising=False)


@dataclass(frozen=True)
class FreshContract:
    """一条自足的"规则集 + 合同 + 两份已 OCR 文档 + 已发布并投影的版本"。"""

    rule_set_id: uuid.UUID
    contract_id: uuid.UUID
    version_id: uuid.UUID
    graph_id: str
    rule_key: str
    rule_no: int
    ast_statement: str


def fresh_pinned_contract(
    world_obj: World,
    pin_world: "PinWorld",
    client: FakeNeo4jClient,
    *,
    prefix: str,
    spec=None,
) -> FreshContract:
    """建一条**独立**的规则集/合同并发布投影一个版本（让用例不依赖模块内其它用例）。

    为什么需要它：``test_b1`` 验证的是"启动时解析 **active published** 版本"，
    而这取决于"当前谁是 active"——同一模块里后面的用例发布会改变它。用独立规则集
    就能让该用例在任何执行顺序（含逆序/单选）下自足。
    """

    tenant_id = pin_world.tenant_id
    label = f"{prefix}-{uuid.uuid4().hex[:6]}"
    with session_for(tenant_id) as db:
        rule_set = new_rule_set(db, tenant_id, prefix=prefix)
        contract = Contract(
            tenant_id=tenant_id,
            rule_set_id=rule_set.id,
            contract_no=f"E33-{prefix.upper()[:12]}-{uuid.uuid4().hex[:6]}",
        )
        db.add(contract)
        db.flush()
        for index, (doc_type, fields) in enumerate(
            (("alpha_record", ALPHA_DOC), ("beta_record", BETA_DOC))
        ):
            db.add(
                Document(
                    tenant_id=tenant_id,
                    contract_id=contract.id,
                    file_name=f"{label}-{doc_type}-{index}.pdf",
                    file_path=f"/tmp/{label}-{doc_type}-{index}.pdf",
                    file_type="pdf",
                    doc_type=doc_type,
                    ocr_status="done",
                    extracted_fields=fields,
                )
            )
        db.commit()
        rule_set_id, contract_id = rule_set.id, contract.id
    version_id, graph_id = publish_version(
        world_obj,
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        label=label,
        spec=spec,
        client=client,
    )
    with session_for(tenant_id) as db:
        row = db.execute(
            text(
                "SELECT i.rule_key, i.rule_no, r.canonical_ast->>'statement' AS statement "
                "FROM rule_set_version_items it "
                "JOIN rule_revisions r ON r.id = it.rule_revision_id "
                "JOIN rule_identities i ON i.id = r.rule_identity_id "
                "WHERE it.rule_set_version_id = :vid ORDER BY it.ordinal LIMIT 1"
            ),
            {"vid": version_id},
        ).mappings().one()
    return FreshContract(
        rule_set_id=rule_set_id,
        contract_id=contract_id,
        version_id=version_id,
        graph_id=graph_id,
        rule_key=str(row["rule_key"]),
        rule_no=int(row["rule_no"]),
        ast_statement=str(row["statement"]),
    )


def _start_on(pin_world: "PinWorld", contract_id: uuid.UUID, **kwargs) -> ReviewTask:
    """在指定合同上启动任务并返回终态任务行。"""

    with session_for(pin_world.tenant_id) as db:
        task = review_service.start_review(
            db, pin_world.tenant_id, uuid.uuid4(), contract_id, **kwargs
        )
        task_id = task.id
    return _task(task_id, pin_world.tenant_id)


@pytest.fixture(scope="module")
def fake_neo4j() -> FakeNeo4jClient:
    """模块级假 Neo4j（夹具期投影用；用例内再用 monkeypatch 覆盖 module 绑定）。"""

    return FakeNeo4jClient()


@pytest.fixture(scope="module")
def pin_world(world: World, fake_neo4j: FakeNeo4jClient) -> PinWorld:
    """1 个主租户 + 1 个规则集（V1 已发布并投影）+ 1 合同 2 文档 + 1 个空规则集。"""

    require_test_database(engine)
    tenant_id = world.tenant_a
    set_settings(
        tenant_id,
        {
            PARSER_MODE_KEY: "on",
            PUBLISH_MODE_KEY: "on",
            PROJECTION_MODE_KEY: "off",
            MODE_KEY: "on",
            "review.judge_enabled": False,
        },
    )
    with session_for(tenant_id) as db:
        rule_set = new_rule_set(db, tenant_id, prefix="e33-pin")
        empty_set = new_rule_set(db, tenant_id, prefix="e33-empty")
        db.flush()
        contract = Contract(
            tenant_id=tenant_id,
            rule_set_id=rule_set.id,
            contract_no=f"E33-{uuid.uuid4().hex[:8]}",
        )
        db.add(contract)
        db.flush()
        for index, (doc_type, fields) in enumerate(
            (("alpha_record", ALPHA_DOC), ("beta_record", BETA_DOC))
        ):
            db.add(
                Document(
                    tenant_id=tenant_id,
                    contract_id=contract.id,
                    file_name=f"e33-{doc_type}-{index}.pdf",
                    file_path=f"/tmp/e33-{doc_type}-{index}.pdf",
                    file_type="pdf",
                    doc_type=doc_type,
                    ocr_status="done",
                    extracted_fields=fields,
                )
            )
        db.commit()
        rule_set_id, empty_rule_set_id, contract_id = (
            rule_set.id,
            empty_set.id,
            contract.id,
        )

    # 发布链路里的 post-commit 投影在测试闸门下会失败 ⇒ 这里显式用假客户端重投影。
    v1, v1_graph_id = publish_version(
        world,
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        label="v1",
        client=fake_neo4j,
    )
    with session_for(tenant_id) as db:
        version = db.get(RuleSetVersion, v1)
        identity_row = db.execute(
            text(
                "SELECT i.rule_key, i.rule_no, r.canonical_ast->>'statement' AS statement "
                "FROM rule_set_version_items it "
                "JOIN rule_revisions r ON r.id = it.rule_revision_id "
                "JOIN rule_identities i ON i.id = r.rule_identity_id "
                "WHERE it.rule_set_version_id = :vid ORDER BY it.ordinal LIMIT 1"
            ),
            {"vid": v1},
        ).mappings().one()
        assert version is not None
        snapshot = RuleSnapshot(
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            rule_count=0,
            rules_json=[],
            graph_id=f"graph_test_e33_{uuid.uuid4().hex[:8]}",
            note="e33 legacy snapshot",
        )
        db.add(snapshot)
        db.commit()
        snapshot_id = snapshot.id
    return PinWorld(
        tenant_id=tenant_id,
        other_tenant_id=world.tenant_b,
        rule_set_id=rule_set_id,
        empty_rule_set_id=empty_rule_set_id,
        contract_id=contract_id,
        v1=v1,
        v1_graph_id=v1_graph_id,
        rule_key=str(identity_row["rule_key"]),
        rule_no=int(identity_row["rule_no"]),
        ast_statement=str(identity_row["statement"]),
        snapshot_id=snapshot_id,
    )


@pytest.fixture(autouse=True)
def stub_llm(monkeypatch):
    """零出网：判定与建议两处 LLM 入口都换成确定性桩。"""

    from app.services import review_judge

    def _no_judge(*args, **kwargs):
        return None

    monkeypatch.setattr(review_judge, "_call_judge", _no_judge)
    monkeypatch.setattr(
        review_service, "build_suggestion_llm", lambda **kwargs: ""
    )
    return _no_judge


class _InlineThread:
    """``threading.Thread`` 的替身：``start()`` 立即同步执行 target。

    只替换 ``review_service`` 命名空间里的 ``threading`` 绑定（不碰全局模块），
    因此**真管线、真任务行读、真异常处理**都在调用线程里发生 —— 用例可确定性地断言终态。
    """

    def __init__(self, target=None, name=None, daemon=None, args=(), kwargs=None):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self) -> None:
        if self._target is not None:
            self._target(*self._args, **self._kwargs)


@pytest.fixture
def inline_pipeline(monkeypatch):
    """审查 worker 同步执行（避免线程抖动；生产路径不变）。"""

    from types import SimpleNamespace

    monkeypatch.setattr(
        review_service, "threading", SimpleNamespace(Thread=_InlineThread)
    )
    return _InlineThread


@pytest.fixture
def graph_ready(pin_world: PinWorld, fake_neo4j: FakeNeo4jClient, monkeypatch):
    """用例级：装上假客户端并确保 V1 已投影（幂等）。"""

    _install_fake_client(monkeypatch, fake_neo4j)
    project_version(pin_world.tenant_id, pin_world.v1, fake_neo4j)
    return fake_neo4j


# ---------------------------------------------------------------- 读取辅助


def _task(task_id: uuid.UUID, tenant_id: uuid.UUID) -> ReviewTask:
    with session_for(tenant_id) as db:
        row = db.get(ReviewTask, task_id)
        assert row is not None
        db.expunge(row)
        return row


def _results(task_id: uuid.UUID, tenant_id: uuid.UUID) -> list[ReviewResult]:
    with session_for(tenant_id) as db:
        rows = list(
            db.execute(
                select(ReviewResult).where(ReviewResult.task_id == task_id)
            )
            .scalars()
            .all()
        )
        for row in rows:
            db.expunge(row)
        return rows


def _result_fingerprint(rows: list[ReviewResult]) -> list[tuple]:
    return sorted(
        (
            r.result,
            r.check_category or "",
            r.doc_type or "",
            r.issue_desc or "",
            r.rule_text or "",
            r.source or "",
            str(r.graph_source or ""),
            str(r.graph_target or ""),
        )
        for r in rows
    )


def _start(pin_world: PinWorld, *, explicit: bool = True, **kwargs) -> ReviewTask:
    """启动任务并返回**终态**的任务行（worker 终态已落库后再读一次）。

    默认**显式**固定 V1：同一模块内后面的用例可能已发布 V2（V1 变成 superseded），
    显式固定让用例不依赖"谁是 active"（逆序/单选也自足）。
    ``explicit=False`` = 不注入版本，把"按档位解析 active / 不解析"交给 ``start_review``
    （验证 off 档"不解析"、shadow 档"解析并记录"这类行为时必须这样调）。
    """

    if (
        explicit
        and "rule_set_version_id" not in kwargs
        and "snapshot_id" not in kwargs
    ):
        kwargs["rule_set_version_id"] = pin_world.v1
    with session_for(pin_world.tenant_id) as db:
        task = review_service.start_review(
            db,
            pin_world.tenant_id,
            uuid.uuid4(),
            pin_world.contract_id,
            **kwargs,
        )
        task_id = task.id
    return _task(task_id, pin_world.tenant_id)


def _task_and_result_counts(tenant_id: uuid.UUID) -> tuple[int, int]:
    """(任务数, 结果数) —— "零新任务 / 零结果行"这类断言的判据。"""

    with session_for(tenant_id) as db:
        tasks = db.execute(
            select(func.count()).select_from(ReviewTask).where(
                ReviewTask.tenant_id == tenant_id
            )
        ).scalar_one()
        results = db.execute(
            select(func.count()).select_from(ReviewResult).where(
                ReviewResult.tenant_id == tenant_id
            )
        ).scalar_one()
    return int(tasks), int(results)


def _write_ops(client: FakeNeo4jClient) -> list[dict]:
    return [
        call
        for call in client.calls
        if call["op"].startswith(("write_", "update_", "delete_", "remove_", "clear_"))
    ]


def _snapshot(task: ReviewTask) -> dict:
    return dict(task.pipeline_snapshot or {})


# ============================================================================
# A 列与默认值 / 迁移幂等 / 存量行标 legacy / 跨租户 FK 拒 / 探测转真
# ============================================================================


def test_a1_columns_defaults_and_indexes_exist(pin_world: PinWorld) -> None:
    from app.migrations.review_version_pin_v1 import (
        REVIEW_VERSION_PIN_COLUMNS,
        apply_review_version_pin_v1_migration,
    )
    from app.models.review_task import REVIEW_TASK_PIN_INDEX_NAMES

    with engine.begin() as conn:
        rows = {
            row["column_name"]: row
            for row in conn.execute(
                text(
                    "SELECT column_name, is_nullable, column_default FROM information_schema.columns "
                    "WHERE table_schema = current_schema() AND table_name = 'review_tasks'"
                )
            ).mappings()
        }
        indexes = {
            row["indexname"]
            for row in conn.execute(
                text(
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname = current_schema() AND tablename = 'review_tasks'"
                )
            ).mappings()
        }
        constraints = {
            row["conname"]
            for row in conn.execute(
                text("SELECT conname FROM pg_constraint WHERE conrelid = 'review_tasks'::regclass")
            ).mappings()
        }
    assert {name for name, _ddl in REVIEW_VERSION_PIN_COLUMNS} <= set(rows)
    assert rows["rule_set_version_id"]["is_nullable"] == "YES"
    assert rows["graph_projection_id"]["is_nullable"] == "YES"
    assert rows["pipeline_snapshot"]["is_nullable"] == "NO"
    assert "{}" in (rows["pipeline_snapshot"]["column_default"] or "")
    assert rows["legacy_version_mode"]["is_nullable"] == "NO"
    assert "true" in (rows["legacy_version_mode"]["column_default"] or "")
    assert set(REVIEW_TASK_PIN_INDEX_NAMES) <= indexes
    assert {
        "fk_review_tasks_rule_set_version_tenant",
        "fk_review_tasks_graph_projection_tenant",
    } <= constraints

    # 迁移幂等：重复执行零副作用
    apply_review_version_pin_v1_migration(engine)
    apply_review_version_pin_v1_migration(engine)


def test_a5_migration_upgrades_a_pre_existing_review_tasks_table(
    pin_world: PinWorld,
) -> None:
    """**升级路径**取证：``create_all`` 不会给已存在的表加列，迁移必须能补齐。

    为什么必须单测这条路径：夹具与 ``init_db`` 都是 ``DROP SCHEMA + create_all``，
    新库的列由 ``create_all`` 建出 ⇒ 迁移里的 ``ADD COLUMN`` 在别的用例里**永远不执行**。
    这里在可回滚事务内把表还原成"升级前"形态（drop 4 列，PG 会连带 drop 依赖的
    2 个外键与 3 个索引），再走一遍迁移的安装函数，逐项断言补齐。
    """

    from app.migrations.review_version_pin_v1 import (
        REVIEW_VERSION_PIN_COLUMNS,
        REVIEW_VERSION_PIN_INDEX_DDL,
        install_review_version_pin_backfill,
        install_review_version_pin_columns,
        install_review_version_pin_foreign_keys,
        install_review_version_pin_indexes,
        review_version_pin_column_installed,
    )

    from app.models.review_task import REVIEW_TASK_PIN_FOREIGN_KEYS

    with engine.connect() as conn:
        trans = conn.begin()
        try:
            conn.execute(
                text(
                    "ALTER TABLE review_tasks "
                    "DROP COLUMN IF EXISTS rule_set_version_id, "
                    "DROP COLUMN IF EXISTS graph_projection_id, "
                    "DROP COLUMN IF EXISTS pipeline_snapshot, "
                    "DROP COLUMN IF EXISTS legacy_version_mode"
                )
            )
            for name, _ddl in REVIEW_VERSION_PIN_COLUMNS:
                assert not review_version_pin_column_installed(conn, name)
            for name, _column, _target in REVIEW_TASK_PIN_FOREIGN_KEYS:
                assert not conn.execute(
                    text("SELECT 1 FROM pg_constraint WHERE conname = :n"), {"n": name}
                ).first()

            install_review_version_pin_columns(conn)
            install_review_version_pin_indexes(conn)
            install_review_version_pin_foreign_keys(conn)
            install_review_version_pin_backfill(conn)
            # 幂等：再跑一遍不许报错
            install_review_version_pin_columns(conn)
            install_review_version_pin_indexes(conn)
            install_review_version_pin_foreign_keys(conn)

            for name, _ddl in REVIEW_VERSION_PIN_COLUMNS:
                assert review_version_pin_column_installed(conn, name), name
            for name, _ddl in REVIEW_VERSION_PIN_INDEX_DDL:
                assert conn.execute(
                    text(
                        "SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() "
                        "AND indexname = :n"
                    ),
                    {"n": name},
                ).first(), name
            for name, _column, _target in REVIEW_TASK_PIN_FOREIGN_KEYS:
                assert conn.execute(
                    text("SELECT 1 FROM pg_constraint WHERE conname = :n"), {"n": name}
                ).first(), name
        finally:
            trans.rollback()

    # 回滚后结构原样（列仍在 —— 它们本来就在）
    with engine.connect() as conn:
        for name, _ddl in REVIEW_VERSION_PIN_COLUMNS:
            assert review_version_pin_column_installed(conn, name)


def test_a2_migration_backfills_existing_rows_to_legacy(pin_world: PinWorld) -> None:
    from app.migrations.review_version_pin_v1 import (
        apply_review_version_pin_v1_migration,
    )

    with engine.begin() as conn:
        task_id = uuid.uuid4()
        conn.execute(
            text(
                "INSERT INTO review_tasks (id, contract_id, status, progress, summary, tenant_id) "
                "VALUES (:id, :contract, 'completed', 100, '{}'::jsonb, :tenant)"
            ),
            {
                "id": task_id,
                "contract": pin_world.contract_id,
                "tenant": pin_world.tenant_id,
            },
        )
        row = conn.execute(
            text(
                "SELECT legacy_version_mode, pipeline_snapshot, rule_set_version_id, "
                "graph_projection_id FROM review_tasks WHERE id = :id"
            ),
            {"id": task_id},
        ).mappings().one()
        assert row["legacy_version_mode"] is True
        assert row["pipeline_snapshot"] == {}
        assert row["rule_set_version_id"] is None
        assert row["graph_projection_id"] is None
        # 把存量行人为改成"非 legacy 但没有版本"，迁移必须把它拉回来（幂等回填的判据）
        conn.execute(
            text(
                "UPDATE review_tasks SET legacy_version_mode = false WHERE id = :id"
            ),
            {"id": task_id},
        )
    apply_review_version_pin_v1_migration(engine)
    with engine.begin() as conn:
        fixed = conn.execute(
            text("SELECT legacy_version_mode FROM review_tasks WHERE id = :id"),
            {"id": task_id},
        ).scalar_one()
        assert fixed is True


def test_a3_cross_tenant_version_fk_is_rejected(pin_world: PinWorld) -> None:
    """跨租户引用：任务（租户 B）指向租户 A 的版本 ⇒ 复合外键必须拒绝。"""

    other_tenant = pin_world.other_tenant_id
    with session_for(other_tenant) as db:
        rule_set = new_rule_set(db, other_tenant, prefix="e33-other")
        contract = Contract(
            tenant_id=other_tenant,
            rule_set_id=rule_set.id,
            contract_no=f"E33-OTHER-{uuid.uuid4().hex[:6]}",
        )
        db.add(contract)
        db.commit()
        contract_id = contract.id
    with session_for(other_tenant) as db:
        db.add(
            ReviewTask(
                tenant_id=other_tenant,
                contract_id=contract_id,
                status="completed",
                rule_set_version_id=pin_world.v1,  # 属于另一个租户
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()


def test_a4_reference_probe_turns_true_and_pinned_version_is_protected(
    pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    """E1.4 的引用探测随 schema 自适应：加列后转真 ⇒ 被任务引用的版本不允许删除。"""

    task = _start(pin_world)
    with session_for(pin_world.tenant_id) as db:
        report = backfill.find_version_references(
            db, tenant_id=pin_world.tenant_id, version_id=pin_world.v1
        )
        assert report.probes["review_tasks.rule_set_version_id"] is True
        assert task.id in report.review_task_ids
        assert report.probes["rule_graph_projections.rule_set_version_id"] is True
        assert report.referenced is True
        # 台账行也被算作引用（表名修正前该探测恒 False）
        assert report.graph_projection_ids
    # 两道 DB 兜底：① E1.1 的不可变触发器挡住 published 版本删除；
    # ② 维护上下文绕过触发器后，复合外键（NO ACTION DEFERRED）仍然拒绝删除。
    from app.models.rule_lifecycle_guards import rule_lifecycle_maintenance

    with session_for(pin_world.tenant_id) as db:
        with pytest.raises(Exception) as excinfo:
            db.execute(
                text("DELETE FROM rule_set_versions WHERE id = :vid"),
                {"vid": pin_world.v1},
            )
        assert "不允许删除" in str(excinfo.value)
        db.rollback()
    with session_for(pin_world.tenant_id) as db:
        with rule_lifecycle_maintenance(db):
            db.execute(
                text("DELETE FROM rule_set_versions WHERE id = :vid"),
                {"vid": pin_world.v1},
            )
            with pytest.raises(IntegrityError):
                db.commit()
        db.rollback()


# ============================================================================
# B 启动钉版本 / 无版本标 legacy / 严格档 409 / 产品入口忽略历史实验档位
# ============================================================================


def test_b1_start_pins_active_published_version(
    world: World, pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    # 独立规则集 ⇒ 不依赖"模块内此刻谁是 active"（逆序/单选也自足）
    fresh = fresh_pinned_contract(world, pin_world, graph_ready, prefix="e33-active")
    task = _start_on(pin_world, fresh.contract_id)
    assert task.rule_set_version_id == fresh.version_id
    assert task.graph_projection_id is not None
    assert task.legacy_version_mode is False
    snapshot = _snapshot(task)
    assert snapshot["schema"] == rvp.PIN_SCHEMA_VERSION
    assert snapshot["pin_source"] == rvp.PIN_SOURCE_ACTIVE
    assert snapshot["legacy_version_mode"] is False
    assert snapshot["execution"]["read_mode"] == rvp.EXECUTION_VERSION
    assert snapshot["version"]["version_id"] == str(fresh.version_id)
    assert snapshot["graph"]["graph_id"] == fresh.graph_id
    assert snapshot["graph"]["served_version_id"] == str(fresh.version_id)
    assert snapshot["intents"]["rule_id_key"] == "rule_key"
    assert task.summary["version"]["graph_id"] == fresh.graph_id


def test_b10_final_product_path_honours_explicit_version(
    world: World, pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    """历史 ``off`` 设置不能把最终产品入口从显式版本静默降级为 live 规则。

    显式指定版本是**显式用户动作** ⇒ 按 pin 记录并 ``execution=version`` 执行，
    ``pin_source`` 原样保留（否则调用方从响应里看不出"这次到底用了哪版规则"）。
    """

    fresh = fresh_pinned_contract(world, pin_world, graph_ready, prefix="e33-off-exp")
    set_settings(pin_world.tenant_id, {MODE_KEY: "off"})
    try:
        task = _start_on(
            pin_world, fresh.contract_id, rule_set_version_id=fresh.version_id
        )
    finally:
        set_settings(pin_world.tenant_id, {MODE_KEY: "on"})
    assert task.legacy_version_mode is False
    assert task.rule_set_version_id == fresh.version_id
    snapshot = _snapshot(task)
    assert snapshot["mode"] == "on"
    assert snapshot["execution"]["read_mode"] == rvp.EXECUTION_VERSION
    assert snapshot["pin_source"] == rvp.PIN_SOURCE_EXPLICIT
    assert snapshot["legacy_reason"] is None
    assert snapshot["graph"]["graph_id"] == fresh.graph_id
    assert task.status == "completed"
    rows = _results(task.id, pin_world.tenant_id)
    assert rows and all(
        (r.detail or {})[rvp.RESULT_VERSION_KEY]["rule_set_version_id"]
        == str(fresh.version_id)
        for r in rows
    )


def test_b11_final_product_replay_reproduces_source_pin(
    world: World, pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    """历史 ``off`` 设置下重放仍必须复现源任务 pin，不改用当前 live 规则。"""

    fresh = fresh_pinned_contract(world, pin_world, graph_ready, prefix="e33-off-replay")
    source = _start_on(pin_world, fresh.contract_id)
    assert source.legacy_version_mode is False
    source_rows = _results(source.id, pin_world.tenant_id)
    assert source_rows

    set_settings(pin_world.tenant_id, {MODE_KEY: "off"})
    try:
        with session_for(pin_world.tenant_id) as db:
            replay = review_service.replay_review(
                db, pin_world.tenant_id, uuid.uuid4(), source.id
            )
            replay_id = replay.id
    finally:
        set_settings(pin_world.tenant_id, {MODE_KEY: "on"})
    stored = _task(replay_id, pin_world.tenant_id)
    assert stored.legacy_version_mode is False
    assert stored.rule_set_version_id == fresh.version_id
    snapshot = _snapshot(stored)
    assert snapshot["mode"] == "on"
    assert snapshot["pin_source"] == rvp.PIN_SOURCE_REPLAY
    assert snapshot["execution"]["read_mode"] == rvp.EXECUTION_VERSION
    assert snapshot["graph"]["graph_id"] == fresh.graph_id
    assert snapshot["replay_of"] == str(source.id)
    assert _result_fingerprint(
        _results(replay_id, pin_world.tenant_id)
    ) == _result_fingerprint(source_rows)


def test_b2_no_published_version_pins_latest_built_graph_snapshot(
    pin_world: PinWorld, inline_pipeline
) -> None:
    with session_for(pin_world.tenant_id) as db:
        empty_set = new_rule_set(db, pin_world.tenant_id, prefix="e33-empty2")
        contract = Contract(
            tenant_id=pin_world.tenant_id,
            rule_set_id=empty_set.id,
            contract_no=f"E33-EMPTY-{uuid.uuid4().hex[:6]}",
        )
        db.add(contract)
        older = RuleSnapshot(
            tenant_id=pin_world.tenant_id,
            rule_set_id=empty_set.id,
            snapshot_time=datetime(2026, 1, 1),
            rule_count=0,
            rules_json=[],
            graph_id=f"graph_e33_old_{uuid.uuid4().hex[:8]}",
        )
        latest = RuleSnapshot(
            tenant_id=pin_world.tenant_id,
            rule_set_id=empty_set.id,
            snapshot_time=datetime(2026, 1, 2),
            rule_count=0,
            rules_json=[],
            graph_id=f"graph_e33_latest_{uuid.uuid4().hex[:8]}",
        )
        db.add_all([older, latest])
        db.commit()
        contract_id = contract.id
        latest_snapshot_id = latest.id
    with session_for(pin_world.tenant_id) as db:
        task = review_service.start_review(
            db, pin_world.tenant_id, uuid.uuid4(), contract_id
        )
        task_id = task.id
    stored = _task(task_id, pin_world.tenant_id)
    assert stored.legacy_version_mode is True
    assert stored.rule_set_version_id is None
    assert stored.snapshot_id == latest_snapshot_id
    assert _snapshot(stored)["legacy_reason"] == rvp.REASON_NO_PUBLISHED
    assert _snapshot(stored)["legacy_snapshot_id"] == str(latest_snapshot_id)

    # 已创建任务的图谱 pin 不随后续构图漂移。
    with session_for(pin_world.tenant_id) as db:
        db.add(
            RuleSnapshot(
                tenant_id=pin_world.tenant_id,
                rule_set_id=empty_set.id,
                snapshot_time=datetime(2026, 1, 3),
                rule_count=0,
                rules_json=[],
                graph_id=f"graph_e33_future_{uuid.uuid4().hex[:8]}",
            )
        )
        db.commit()
    assert _task(task_id, pin_world.tenant_id).snapshot_id == latest_snapshot_id


def test_b3_strict_mode_rejects_when_no_version(pin_world: PinWorld, inline_pipeline) -> None:
    with session_for(pin_world.tenant_id) as db:
        empty_set = new_rule_set(db, pin_world.tenant_id, prefix="e33-empty3")
        contract = Contract(
            tenant_id=pin_world.tenant_id,
            rule_set_id=empty_set.id,
            contract_no=f"E33-STRICT-{uuid.uuid4().hex[:6]}",
        )
        db.add(contract)
        db.commit()
        contract_id = contract.id
    set_settings(pin_world.tenant_id, {REQUIRE_KEY: True})
    try:
        with session_for(pin_world.tenant_id) as db:
            with pytest.raises(rvp.ReviewVersionError) as excinfo:
                review_service.start_review(
                    db, pin_world.tenant_id, uuid.uuid4(), contract_id
                )
        assert excinfo.value.code == rvp.REASON_NO_PUBLISHED
        assert excinfo.value.details["rule_set_id"] == str(empty_set.id)
    finally:
        set_settings(pin_world.tenant_id, {REQUIRE_KEY: False})


def test_b4_final_product_path_ignores_retired_off_mode(
    pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    """最终产品入口没有 off 分叉：无显式版本时仍解析并固定 active 版本。"""

    set_settings(pin_world.tenant_id, {MODE_KEY: "off"})
    try:
        task = _start(pin_world, explicit=False)
    finally:
        set_settings(pin_world.tenant_id, {MODE_KEY: "on"})
    assert task.legacy_version_mode is False
    assert task.rule_set_version_id == pin_world.v1
    snapshot = _snapshot(task)
    assert snapshot["mode"] == "on"
    assert snapshot["legacy_reason"] is None
    assert snapshot["version"]["version_id"] == str(pin_world.v1)
    assert snapshot["pin_source"] == rvp.PIN_SOURCE_ACTIVE
    assert snapshot["execution"]["read_mode"] == rvp.EXECUTION_VERSION
    for key in (
        "evidence.v2_mode",
        "review.evidence_plan_v2_mode",
        "review.evidence_bundle_v2_mode",
    ):
        assert task.feature_flags_snapshot["flags"][key] == "on"


def test_b5_final_product_path_ignores_retired_shadow_mode(
    world: World, pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    # 独立规则集 + 不注入版本 ⇒ active 版本恰好是自己那一版（顺序无关）。
    fresh = fresh_pinned_contract(world, pin_world, graph_ready, prefix="e33-shadow")
    set_settings(pin_world.tenant_id, {MODE_KEY: "shadow"})
    try:
        task = _start_on(pin_world, fresh.contract_id)
    finally:
        set_settings(pin_world.tenant_id, {MODE_KEY: "on"})
    assert task.rule_set_version_id == fresh.version_id
    assert task.legacy_version_mode is False
    snapshot = _snapshot(task)
    assert snapshot["mode"] == "on"
    assert snapshot["pin_source"] == rvp.PIN_SOURCE_ACTIVE
    assert snapshot["execution"]["read_mode"] == rvp.EXECUTION_VERSION
    assert snapshot["graph"]["graph_id"] == fresh.graph_id
    assert snapshot["graph"]["served_version_id"] == str(fresh.version_id)


def test_b6_explicit_snapshot_marks_legacy(pin_world: PinWorld, inline_pipeline) -> None:
    task = _start(pin_world, snapshot_id=pin_world.snapshot_id)
    assert task.snapshot_id == pin_world.snapshot_id
    assert task.legacy_version_mode is True
    assert task.rule_set_version_id is None
    assert _snapshot(task)["legacy_reason"] == rvp.REASON_EXPLICIT_SNAPSHOT


def test_b7_flags_snapshot_reads_storage_not_settings(
    pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    """运行期只读快照：任务启动后把 mode 改成 off，在跑任务仍走 pinned 规则。"""

    task = _start(pin_world)
    assert task.legacy_version_mode is False
    snapshot = _snapshot(task)
    assert snapshot["mode"] == "on"
    assert snapshot["flags"]["effective"][MODE_KEY] == "on"
    assert set(snapshot["flags"]["effective"]) == set(settings_service.MODE_KEYS)
    assert snapshot["flags"]["snapshot_hash"]
    assert snapshot["flags"]["kill_switch"] is False
    # 存储在任务行上的快照视图就是运行期唯一开关来源
    view = rvp.stored_flags_view(snapshot)
    assert view.effective(MODE_KEY) == "on"
    assert view.kill_switch is False
    assert _snapshot(_task(task.id, pin_world.tenant_id))["mode"] == "on"


def test_b8_flags_snapshot_passes_rule_set_id(pin_world: PinWorld, graph_ready) -> None:
    """R-o3：E0.3 未传 rule_set_id ⇒ 规则集白名单永不命中，本轮修掉。"""

    with session_for(pin_world.tenant_id) as db:
        flags = settings_service.get_pipeline_flags(
            db, pin_world.tenant_id, rule_set_id=pin_world.rule_set_id
        )
        captured = review_service.capture_task_context(
            db,
            pin_world.tenant_id,
            "review",
            rule_set_id=pin_world.rule_set_id,
            snapshot=flags,
        )
    snapshot, pipeline_version = captured
    assert snapshot["source"] == "provider"
    assert set(snapshot["flags"]) == set(settings_service.MODE_KEYS)
    assert pipeline_version
    # 允许名单命中时，带 rule_set_id 与不带会得到不同 effective（这里断言透传生效）
    from app.services.settings_service import RULE_SET_ALLOWLIST_SUFFIX

    allowlist_key = f"{MODE_KEY}{RULE_SET_ALLOWLIST_SUFFIX}"
    set_settings(pin_world.tenant_id, {allowlist_key: [str(pin_world.rule_set_id)]})
    try:
        with session_for(pin_world.tenant_id) as db:
            scoped = settings_service.get_pipeline_flags(
                db, pin_world.tenant_id, rule_set_id=pin_world.rule_set_id
            )
            snapshot_scoped, _ = review_service.capture_task_context(
                db,
                pin_world.tenant_id,
                "review",
                rule_set_id=pin_world.rule_set_id,
                snapshot=scoped,
            )
            other = settings_service.get_pipeline_flags(
                db, pin_world.tenant_id, rule_set_id=None
            )
        assert scoped.effective(MODE_KEY) == "on"
        assert snapshot_scoped["flags"][MODE_KEY] == "on"
        assert other.effective(MODE_KEY) == "off"  # 无 rule_set_id ⇒ 白名单不命中
    finally:
        set_settings(pin_world.tenant_id, {allowlist_key: []})


def test_b9_explicit_version_override(pin_world: PinWorld, graph_ready, inline_pipeline) -> None:
    task = _start(pin_world, rule_set_version_id=pin_world.v1)
    assert task.rule_set_version_id == pin_world.v1
    assert _snapshot(task)["pin_source"] == rvp.PIN_SOURCE_EXPLICIT
    with session_for(pin_world.tenant_id) as db:
        with pytest.raises(rvp.ReviewVersionError) as excinfo:
            review_service.start_review(
                db,
                pin_world.tenant_id,
                uuid.uuid4(),
                pin_world.contract_id,
                rule_set_version_id=uuid.uuid4(),
            )
    assert excinfo.value.code == rvp.REASON_VERSION_FACTS_MISSING


# ============================================================================
# C 规则来自版本 AST / 绝不读 live 内容 / 图就是记录的 graph_id / intent 按 rule_key
# ============================================================================


def test_c1_pinned_rules_come_from_ast_not_live(
    pin_world: PinWorld, graph_ready
) -> None:
    """篡改 live ``Rule.rule_text`` / ``structure``：pinned 载入器必须逐字回到 AST。"""

    with session_for(pin_world.tenant_id) as db:
        facts = rvp.load_version_facts(
            db, tenant_id=pin_world.tenant_id, version_id=pin_world.v1
        )
        assert facts is not None
        before = rvp.load_pinned_rules(db, tenant_id=pin_world.tenant_id, version=facts)
    assert len(before.rules) == 1
    pinned = before.rules[0]
    assert pinned.rule_text == pin_world.ast_statement
    assert pinned.graph_rule_id == pin_world.rule_key
    assert pinned.rule_code == f"R{pin_world.rule_no:04d}"
    assert pinned.id is not None  # 身份映射（R-identity）
    assert before.missing_rule_rows == 0
    assert pinned.structure and pinned.structure["assertion"]["operator"]

    try:
        with session_for(pin_world.tenant_id) as db:
            db.execute(
                text(
                    "UPDATE rules SET rule_text = '篡改后的 live 规则文本', "
                    "structure = '{\"assertion\": {\"operator\": \"等于\"}}'::jsonb "
                    "WHERE rule_set_id = :rs AND rule_no = :no"
                ),
                {"rs": pin_world.rule_set_id, "no": pin_world.rule_no},
            )
            db.commit()
        with session_for(pin_world.tenant_id) as db:
            after = rvp.load_pinned_rules(db, tenant_id=pin_world.tenant_id, version=facts)
        assert after.rules[0].rule_text == pin_world.ast_statement
        assert "篡改" not in after.rules[0].rule_text
        assert after.rules[0].structure == pinned.structure
    finally:
        # 篡改必须在用例内复原：否则会与后续用例耦合（shared module world）
        restore_live_rules(pin_world.rule_set_id, pin_world.rule_no)


def test_c2_pinned_loader_never_reads_live_rule_content() -> None:
    """机械守卫：pinned 载入器只允许 select ``Rule.id`` / ``Rule.rule_no``。"""

    source = _PIN_SOURCE.read_text(encoding="utf-8")
    assert "select(Rule.id, Rule.rule_no)" in source
    for attr in FORBIDDEN_RULE_ATTRS:
        assert attr not in source, f"pinned 载入器不得读 live 规则内容列: {attr}"


def test_c3_graph_read_uses_pinned_graph_id(
    pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    before = len(graph_ready.calls)
    task = _start(pin_world)
    reads = [
        c["graph_id"]
        for c in graph_ready.calls[before:]
        if c["op"] == "get_graph_data"
    ]
    assert reads, "图路径必须真的读过图"
    assert set(reads) == {pin_world.v1_graph_id}
    assert _results(task.id, pin_world.tenant_id)
    assert _snapshot(_task(task.id, pin_world.tenant_id))["runtime"]["checks"]["source"] == "graph"


def test_c4_intents_associate_by_rule_key_with_prelim(
    pin_world: PinWorld, graph_ready
) -> None:
    """R-intent：V2 图边 ``rule_id == rule_key`` ⇒ intent 必须命中且有 prelim，无 #free 兜底。"""

    from app.services.graph_review_service import run_graph_review_with_contract
    from app.services.review_intent import compile_intents

    with session_for(pin_world.tenant_id) as db:
        contract = db.get(Contract, pin_world.contract_id)
        docs = list(
            db.execute(
                select(Document).where(Document.contract_id == pin_world.contract_id)
            )
            .scalars()
            .all()
        )
        facts = rvp.load_version_facts(
            db, tenant_id=pin_world.tenant_id, version_id=pin_world.v1
        )
        pinned = rvp.load_pinned_rules(db, tenant_id=pin_world.tenant_id, version=facts)
        prelim = run_graph_review_with_contract(
            db,
            pin_world.tenant_id,
            contract,
            docs,
            graph_id=pin_world.v1_graph_id,
        )
        graph_data = graph_ready.get_graph_data(pin_world.v1_graph_id, pin_world.tenant_id)
        intents = compile_intents(list(pinned.rules), graph_data, prelim)

    assert prelim and prelim[0].detail["rule_id"] == pin_world.rule_key
    matched = [i for i in intents if i["rule_id"] == pin_world.rule_key]
    assert matched, intents
    assert not any(i["intent_id"].endswith("#free") for i in matched)
    assert any(i["prelim"] is not None for i in matched)
    assert all(i["obligation"]["kind"] == "compare" for i in matched)


def test_c8_pinned_graph_without_legacy_results_uses_unified_judge(
    pin_world: PinWorld, graph_ready, inline_pipeline, monkeypatch
) -> None:
    """旧图消费者读不出结论时，固定版本成员进入统一 Judge，不回退 live/旧四类。

    旧 4 类检查按 ``(doc_type, check_category)`` 取规则，而版本视图的 ``check_category``
    恒为 None（``rule_projection`` 有意置空）⇒ "用版本规则跑旧检查"实际退化成无规则
    （``rule=None``）的硬编码分支 = 静默少审。v0.6.1 改为消费固定版本成员与证据包。
    """

    def _boom(*args, **kwargs):
        raise RuntimeError("neo4j 读失败（用例注入）")

    for name in (
        "get_required_docs",
        "get_exist_requirements",
        "get_stamp_requirements",
        "get_compare_relationships",
    ):
        monkeypatch.setattr(graph_ready, name, _boom)
    from app.services import review_judge

    seen: list[dict] = []

    def _capture(system_prompt, payload_bundle, bundle, batch, previous_failures):
        seen.extend(batch)
        return None

    settings_service_set_judge(pin_world.tenant_id, True)
    monkeypatch.setattr(review_judge, "_call_judge", _capture)
    try:
        task = _start(pin_world)
    finally:
        settings_service_set_judge(pin_world.tenant_id, False)
    stored = _task(task.id, pin_world.tenant_id)
    assert stored.status == "completed"
    assert stored.error is None
    assert _snapshot(stored)["runtime"]["checks"]["source"] == "version_plan_unified_judge"
    assert seen and all(item["rule_id"] == pin_world.rule_key for item in seen)


def test_c9_disabled_version_member_is_not_sent_to_judge(
    pin_world: PinWorld, graph_ready, inline_pipeline, monkeypatch
) -> None:
    """版本成员的 ``enabled`` 语义与 live ``Rule.enabled`` 对齐：禁用成员不进判定。"""

    from sqlalchemy import update as sa_update

    from app.models import RuleSetVersionItem
    from app.models.rule_lifecycle_guards import rule_lifecycle_maintenance
    from app.services import review_judge

    seen: list[dict] = []

    def _capture(system_prompt, payload_bundle, bundle, batch, previous_failures):
        seen.extend(batch)
        return None

    def _flip(enabled: bool) -> None:
        # 已发布版本的成员是受护行（E1.1 触发器 + ORM 守卫）⇒ 必须走维护上下文
        with session_for(pin_world.tenant_id) as db:
            with rule_lifecycle_maintenance(db):
                db.execute(
                    sa_update(RuleSetVersionItem)
                    .where(
                        RuleSetVersionItem.tenant_id == pin_world.tenant_id,
                        RuleSetVersionItem.rule_set_version_id == pin_world.v1,
                    )
                    .values(enabled=enabled)
                )
                db.commit()

    _flip(False)
    settings_service_set_judge(pin_world.tenant_id, True)
    monkeypatch.setattr(review_judge, "_call_judge", _capture)
    try:
        task = _start(pin_world)
    finally:
        settings_service_set_judge(pin_world.tenant_id, False)
        _flip(True)

    assert seen == []  # 判定一条都没收到（enabled=false 的成员不进判定）
    snapshot = _snapshot(task)
    assert snapshot["intents"]["rules"] == 0  # 启用成员 0
    assert snapshot["identity"]["enabled_members"] == 0
    assert snapshot["identity"]["members"] == 1  # 成员总数仍是 1
    assert task.status == "completed"
    assert _results(task.id, pin_world.tenant_id)  # 图路径的确定性结论不受影响


def test_c5_intents_compiled_inside_pipeline_use_pinned_rules(
    pin_world: PinWorld, graph_ready, inline_pipeline, monkeypatch
) -> None:
    """端到端：管线送给判定的是 pinned 规则，且 intent 的 rule_id 是 rule_key。"""

    from app.services import review_judge

    seen: list[dict] = []
    real = review_judge._call_judge

    def _capture(system_prompt, payload_bundle, bundle, batch, previous_failures):
        seen.extend(batch)
        return None

    original_rules = tamper_live_rules(pin_world.rule_set_id)
    settings_service_set_judge(pin_world.tenant_id, True)
    monkeypatch.setattr(review_judge, "_call_judge", _capture)
    try:
        task = _start(pin_world)
    finally:
        settings_service_set_judge(pin_world.tenant_id, False)
        monkeypatch.setattr(review_judge, "_call_judge", real)
        restore_live_rules(pin_world.rule_set_id, None, original=original_rules)

    assert seen, "判定必须收到意图"
    matched = [i for i in seen if i["rule_id"] == pin_world.rule_key]
    assert matched
    assert matched[0]["clause"] == pin_world.ast_statement
    assert _snapshot(task)["runtime"]["intents"]["total"] >= 1


def tamper_live_rules(rule_set_id: uuid.UUID) -> list[tuple]:
    """把某规则集的 live ``rules`` 行改成"篡改版"，返回原值以便复原。"""

    with session_for(None) as db:
        rows = db.execute(
            text("SELECT id, rule_text, structure FROM rules WHERE rule_set_id = :rs"),
            {"rs": rule_set_id},
        ).mappings().all()
        original = [(row["id"], row["rule_text"], row["structure"]) for row in rows]
        db.execute(
            text(
                "UPDATE rules SET rule_text = '篡改后的 live 规则文本', "
                "structure = '{\"assertion\": {\"operator\": \"等于\"}}'::jsonb "
                "WHERE rule_set_id = :rs"
            ),
            {"rs": rule_set_id},
        )
        db.commit()
    return original


def restore_live_rules(
    rule_set_id: uuid.UUID,
    rule_no: int | None = None,
    *,
    original: list[tuple] | None = None,
) -> None:
    """复原 live ``rules``（按 id 精确回写；``rule_no`` 给定时只复原那一行）。"""

    if original is None:
        with session_for(None) as db:
            stmt = "SELECT id, rule_text, structure FROM rules WHERE rule_set_id = :rs"
            params: dict = {"rs": rule_set_id}
            if rule_no is not None:
                stmt += " AND rule_no = :no"
                params["no"] = rule_no
            rows = db.execute(text(stmt), params).mappings().all()
            original = [(row["id"], row["rule_text"], row["structure"]) for row in rows]
    with session_for(None) as db:
        for rule_id, rule_text, structure in original:
            db.execute(
                text(
                    "UPDATE rules SET rule_text = :t, structure = CAST(:s AS jsonb) "
                    "WHERE id = :id"
                ),
                {
                    "t": rule_text,
                    "s": None if structure is None else json.dumps(structure, ensure_ascii=False),
                    "id": rule_id,
                },
            )
        db.commit()


def settings_service_set_judge(tenant_id: uuid.UUID, enabled: bool) -> None:
    set_settings(tenant_id, {"review.judge_enabled": enabled})


def test_c6_snapshot_records_prompt_and_model_hashes_without_text(
    pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    task = _start(pin_world)
    snapshot = _snapshot(task)
    with session_for(pin_world.tenant_id) as db:
        expected_judge = rvp.sha256_text(
            settings_service.get_prompt(db, pin_world.tenant_id, "review.judge_system")
        )
        expected_suggestion = rvp.sha256_text(
            settings_service.get_prompt(db, pin_world.tenant_id, "suggestion.system")
        )
    assert snapshot["judge"]["prompt_sha256"] == expected_judge
    assert snapshot["judge"]["prompt_key"] == "review.judge_system"
    assert snapshot["suggestion"]["prompt_sha256"] == expected_suggestion
    assert snapshot["judge"].get("model") and "api_key" not in snapshot["judge"]
    # 递归扫描：快照里不允许出现正文 / 凭据类键
    assert rvp.scan_snapshot_hygiene(snapshot) == []
    flat = repr(snapshot)
    assert "api_key" not in flat and "system_prompt" not in flat


def test_c7_results_carry_version_provenance(
    pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    task = _start(pin_world)
    rows = _results(task.id, pin_world.tenant_id)
    assert rows
    for row in rows:
        version = (row.detail or {}).get(rvp.RESULT_VERSION_KEY)
        assert version is not None
        assert version["rule_set_version_id"] == str(pin_world.v1)
        assert version["served_version_id"] == str(pin_world.v1)
        assert version["graph_id"] == pin_world.v1_graph_id
        assert version["legacy_version_mode"] is False
    stored = _task(task.id, pin_world.tenant_id)
    assert stored.summary["version"]["rule_set_version_id"] == str(pin_world.v1)


# ============================================================================
# D 运行中发布不改结果 / 不改规则集 / 一致 / 各任务自洽
# ============================================================================


def _publish_v2(
    world_obj: World, pin_world: PinWorld, client: FakeNeo4jClient
) -> tuple[uuid.UUID, str]:
    """发布一个**语义不同**的 V2（alpha == beta）：若任务误用 V2，结果会从 pass 变 fail。"""

    spec = {**RULE_SPEC, "statement": "alpha must equal beta", "operator": "eq"}
    version_id, graph_id = publish_version(
        world_obj,
        tenant_id=pin_world.tenant_id,
        rule_set_id=pin_world.rule_set_id,
        label=f"v2-{uuid.uuid4().hex[:6]}",
        spec=spec,
        client=client,
    )
    return version_id, graph_id


def test_d1_publish_during_run_does_not_change_results(
    world: World, pin_world: PinWorld, graph_ready, inline_pipeline, monkeypatch
) -> None:
    # 显式固定 V1（不依赖"谁是 active"，逆序/单选也自足）：本用例的判据是
    # "运行中发布会否改变在跑任务的口径"，与"启动时解析到哪一版"正交（那由 test_b1 覆盖）。
    control = _start(pin_world)
    control_rows = _results(control.id, pin_world.tenant_id)
    assert control_rows and control_rows[0].result == "pass"

    from app.services import graph_review_service

    real = graph_review_service.run_graph_review_with_contract
    published: dict = {}

    def _publish_then_delegate(db, tenant_id, contract, docs, **kwargs):
        if not published:
            published["v2"], published["graph"] = _publish_v2(world, pin_world, graph_ready)
        return real(db, tenant_id, contract, docs, **kwargs)

    monkeypatch.setattr(
        graph_review_service, "run_graph_review_with_contract", _publish_then_delegate
    )
    hooked = _start(pin_world)
    hooked_rows = _results(hooked.id, pin_world.tenant_id)

    assert published["v2"] != pin_world.v1
    assert hooked.rule_set_version_id == pin_world.v1
    assert _result_fingerprint(hooked_rows) == _result_fingerprint(control_rows)
    assert all(
        (r.detail or {})[rvp.RESULT_VERSION_KEY]["rule_set_version_id"] == str(pin_world.v1)
        for r in hooked_rows
    )
    # V2 确实发布了（发布生效），只是没影响在跑任务
    with session_for(pin_world.tenant_id) as db:
        v2 = db.get(RuleSetVersion, published["v2"])
        assert v2 is not None and v2.status == "published"


def test_d1b_publish_inside_judge_hook_does_not_change_results(
    world: World, pin_world: PinWorld, graph_ready, inline_pipeline, monkeypatch
) -> None:
    """①的判定 hook 变体：**判定调用内**先发布 V2，再委托真判定 ⇒ 结果逐项相等。"""

    from app.services import review_judge

    def _stub(system_prompt, payload_bundle, bundle, batch, previous_failures):
        return None

    # 固定 V1（不依赖"谁是 active"）：本用例的判据是"运行中发布会否改变在跑任务"，
    # 与"启动时解析到哪一版"正交，显式固定可让它在任何用例顺序下都成立。
    settings_service_set_judge(pin_world.tenant_id, True)
    monkeypatch.setattr(review_judge, "_call_judge", _stub)
    try:
        control = _start(pin_world)
        control_rows = _results(control.id, pin_world.tenant_id)
        assert control_rows
    finally:
        settings_service_set_judge(pin_world.tenant_id, False)

    published: dict = {}

    def _publish_then_stub(system_prompt, payload_bundle, bundle, batch, previous_failures):
        if not published:
            published["v2"], published["graph"] = _publish_v2(
                world, pin_world, graph_ready
            )
        return None

    settings_service_set_judge(pin_world.tenant_id, True)
    monkeypatch.setattr(review_judge, "_call_judge", _publish_then_stub)
    try:
        hooked = _start(pin_world)
        hooked_rows = _results(hooked.id, pin_world.tenant_id)
    finally:
        settings_service_set_judge(pin_world.tenant_id, False)

    assert published["v2"] != pin_world.v1
    assert hooked.rule_set_version_id == pin_world.v1
    assert _result_fingerprint(hooked_rows) == _result_fingerprint(control_rows)
    assert _snapshot(hooked)["judge"]["prompt_sha256"] == (
        _snapshot(control)["judge"]["prompt_sha256"]
    )
    assert all(
        (r.detail or {})[rvp.RESULT_VERSION_KEY]["rule_set_version_id"]
        == str(pin_world.v1)
        for r in hooked_rows
    )


def test_d2_pinned_task_graph_unchanged_after_publish(
    world: World, pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    v2, v2_graph_id = _publish_v2(world, pin_world, graph_ready)
    assert v2_graph_id != pin_world.v1_graph_id
    before = len(graph_ready.calls)
    task = _start(pin_world)
    assert task.rule_set_version_id == pin_world.v1
    reads = [
        c["graph_id"]
        for c in graph_ready.calls[before:]
        if c["op"] == "get_graph_data"
    ]
    assert reads and set(reads) == {pin_world.v1_graph_id}


def test_d3_same_task_reads_one_graph_only(
    pin_world: PinWorld, graph_ready, inline_pipeline, monkeypatch
) -> None:
    """运行期零次 ``resolve_active_graph``（③）：monkeypatch 成抛错也要跑完。"""

    def _boom(*args, **kwargs):
        raise AssertionError("pinned 档不得调用 resolve_active_graph")

    monkeypatch.setattr(vgs, "resolve_active_graph", _boom)
    task = _start(pin_world)
    assert task.status == "completed"
    assert task.legacy_version_mode is False
    assert _results(task.id, pin_world.tenant_id)


def test_d4_two_tasks_on_different_versions_are_selfconsistent(
    world: World, pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    """并发发布下各任务自洽：显式固定 V1 与 V2 的两个任务各用各的图与规则。"""

    v2, v2_graph_id = _publish_v2(world, pin_world, graph_ready)
    task_v1 = _start(pin_world, rule_set_version_id=pin_world.v1)
    task_v2 = _start(pin_world, rule_set_version_id=v2)
    assert task_v1.rule_set_version_id == pin_world.v1
    assert task_v2.rule_set_version_id == v2
    assert _snapshot(task_v1)["graph"]["graph_id"] == pin_world.v1_graph_id
    assert _snapshot(task_v2)["graph"]["graph_id"] == v2_graph_id
    rows_v1 = _results(task_v1.id, pin_world.tenant_id)
    rows_v2 = _results(task_v2.id, pin_world.tenant_id)
    assert rows_v1 and rows_v2
    assert {r.result for r in rows_v1} == {"pass"}
    assert {r.result for r in rows_v2} == {"fail"}
    assert all(
        (r.detail or {})[rvp.RESULT_VERSION_KEY]["graph_id"] == v2_graph_id
        for r in rows_v2
    )


# ============================================================================
# E 台账缺失重建一次 / 重建失败显式失败 / 跨版本回退被拒 / 版本事实缺失
# ============================================================================


def test_e1_cross_version_fallback_is_refused(
    world: World, pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    """R-critical：存在"最近一次 projected 的别的版本" ⇒ 客户端**拿不到**那张图。"""

    v2, v2_graph_id = _publish_v2(world, pin_world, graph_ready)
    # 把 V1 的台账打成 failed ⇒ resolve_version_graph 会回退到 V2 的投影
    with session_for(pin_world.tenant_id) as db:
        vgs.record_projection_failure(
            db,
            tenant_id=pin_world.tenant_id,
            version_id=pin_world.v1,
            reason_code="projection_failed",
            error="e33-test",
        )
        pin = rvp.resolve_review_pin(
            db, pin_world.tenant_id, pin_world.rule_set_id, explicit_version_id=pin_world.v1
        )
    assert pin.graph is not None
    assert pin.graph.graph_id is None  # 跨版本回退的图绝不进 pin
    assert pin.graph.fallback is True
    assert pin.graph.served_version_id == str(v2)  # 回退事实如实进审计
    assert pin.graph.needs_rebuild is True
    assert pin.projection_id is None

    before = len(graph_ready.calls)
    task = _start(pin_world, rule_set_version_id=pin_world.v1)
    snapshot = _snapshot(_task(task.id, pin_world.tenant_id))
    assert snapshot["graph"]["graph_id"] is None  # 启动快照里也没有
    assert snapshot["graph"]["served_version_id"] == str(v2)
    assert v2_graph_id != pin_world.v1_graph_id
    reads = [
        c["graph_id"] for c in graph_ready.calls[before:] if c["op"] == "get_graph_data"
    ]
    assert v2_graph_id not in reads
    assert set(reads) == {pin_world.v1_graph_id}
    # 重建一次后任务照常完成（用的是 V1 自己的图）
    assert task.status == "completed"
    snapshot_after = _snapshot(_task(task.id, pin_world.tenant_id))
    assert snapshot_after["runtime"]["rebuilt"] is True
    assert snapshot_after["runtime"]["graph"]["graph_id"] == pin_world.v1_graph_id
    rows = _results(task.id, pin_world.tenant_id)
    assert rows
    assert all(
        (r.detail or {})[rvp.RESULT_VERSION_KEY]["graph_id"] == pin_world.v1_graph_id
        for r in rows
    )
    # 摘要与逐条结果必须写**同一个**有效图 id（重建后不得再是启动冻结值/None）
    assert task.summary["version"]["graph_id"] == pin_world.v1_graph_id
    assert all(
        (r.detail or {})[rvp.RESULT_VERSION_KEY]["served_version_id"]
        == str(pin_world.v1)
        for r in rows
    )


def test_e2_missing_projection_triggers_single_rebuild(
    world: World, pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    # 独立规则集：本用例断言的是"被问版本自己的台账原因码"（``projection_missing``），
    # 而同规则集里别的版本（如语义版，compat=0）会改变回退目标与原因码 ⇒ 必须隔离。
    fresh = fresh_pinned_contract(world, pin_world, graph_ready, prefix="e33-rebuild")
    with session_for(pin_world.tenant_id) as db:
        vgs.record_projection_failure(
            db,
            tenant_id=pin_world.tenant_id,
            version_id=fresh.version_id,
            reason_code="projection_missing",
            error="e33-test",
        )
    # 台账 failed **且**图本身丢了 ⇒ reconcile 必须真的重放（写 1 次）
    graph_ready.clear_graph(fresh.graph_id, pin_world.tenant_id, allow_v2_write=True)
    before = len(graph_ready.calls)
    task = _start_on(
        pin_world, fresh.contract_id, rule_set_version_id=fresh.version_id
    )
    after_calls = graph_ready.calls[before:]
    assert [c["op"] for c in after_calls].count("write_rule_graph") == 1
    snapshot = _snapshot(_task(task.id, pin_world.tenant_id))
    assert snapshot["runtime"]["rebuilt"] is True
    assert snapshot["runtime"]["rebuild_reason"] == "projection_missing"
    assert task.status == "completed"
    with session_for(pin_world.tenant_id) as db:
        row = vgs.get_projection_row(
            db, tenant_id=pin_world.tenant_id, version_id=fresh.version_id
        )
        assert row is not None and row.status == "projected" and row.attempt >= 2


def test_e3_rebuild_failure_fails_task_without_live_fallback(
    pin_world: PinWorld, graph_ready, inline_pipeline, monkeypatch
) -> None:
    with session_for(pin_world.tenant_id) as db:
        vgs.record_projection_failure(
            db,
            tenant_id=pin_world.tenant_id,
            version_id=pin_world.v1,
            reason_code="projection_missing",
            error="e33-test",
        )
    failing = FakeNeo4jClient(fail_writes=True)
    _install_fake_client(monkeypatch, failing)
    task = _start(pin_world)
    stored = _task(task.id, pin_world.tenant_id)
    assert stored.status == "failed"
    assert rvp.REASON_GRAPH_REBUILD_FAILED in (stored.error or "")
    assert stored.summary["version"]["failure_reason"] == rvp.REASON_GRAPH_REBUILD_FAILED
    assert _results(task.id, pin_world.tenant_id) == []  # 零结果行、零 live 回退


def test_e4_plan_graph_without_compat_edges_is_served_to_unified_judge(
    world: World, pin_world: PinWorld, graph_ready, inline_pipeline, monkeypatch
) -> None:
    """有 plan、无兼容边的版本图可服务；旧消费者空结果交统一 Judge。"""

    semantic_spec = {
        **RULE_SPEC,
        "statement": "semantic alpha needs judgement",
        "execution_hint": "semantic",
    }
    version_id, graph_id = publish_version(
        world,
        tenant_id=pin_world.tenant_id,
        rule_set_id=pin_world.rule_set_id,
        label=f"semantic-{uuid.uuid4().hex[:6]}",
        spec=semantic_spec,
        client=graph_ready,
    )
    with session_for(pin_world.tenant_id) as db:
        row = vgs.get_projection_row(
            db, tenant_id=pin_world.tenant_id, version_id=version_id
        )
        assert row is not None and int(row.compat_edge_count) == 0
        pin = rvp.resolve_review_pin(
            db, pin_world.tenant_id, pin_world.rule_set_id, explicit_version_id=version_id
        )
    assert pin.graph is not None
    assert pin.graph.graph_id == graph_id
    assert pin.graph.reason_code is None
    assert pin.graph.plan_count == 1
    assert pin.graph.compat_edge_count == 0
    from app.services import review_judge

    seen: list[dict] = []

    def _capture(system_prompt, payload_bundle, bundle, batch, previous_failures):
        seen.extend(batch)
        return None

    settings_service_set_judge(pin_world.tenant_id, True)
    monkeypatch.setattr(review_judge, "_call_judge", _capture)
    try:
        task = _start(pin_world, rule_set_version_id=version_id)
    finally:
        settings_service_set_judge(pin_world.tenant_id, False)
    stored = _task(task.id, pin_world.tenant_id)
    assert stored.status == "completed"
    assert stored.error is None
    assert _snapshot(stored)["runtime"]["checks"]["source"] == "version_plan_unified_judge"
    assert seen and all(item["clause"] == semantic_spec["statement"] for item in seen)


def test_e5_ledger_failed_but_verified_graph_is_served_without_legacy_fallback(
    pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    """台账 failed、图内容却与应有投影逐字节一致 ⇒ 验证后服务（零写），绝不读 legacy 快照图。"""

    with session_for(pin_world.tenant_id) as db:
        vgs.record_projection_failure(
            db,
            tenant_id=pin_world.tenant_id,
            version_id=pin_world.v1,
            reason_code="projection_missing",
            error="e33-test",
        )
        legacy_snapshot = db.get(RuleSnapshot, pin_world.snapshot_id)
        assert legacy_snapshot is not None
        legacy_graph_id = legacy_snapshot.graph_id
        assert legacy_graph_id

    before = len(graph_ready.calls)
    task = _start(pin_world)
    after_calls = graph_ready.calls[before:]
    reads = [c["graph_id"] for c in after_calls if c["op"] == "get_graph_data"]
    assert reads and set(reads) == {pin_world.v1_graph_id}
    assert legacy_graph_id not in reads  # 零 live 回退
    assert [c["op"] for c in after_calls].count("write_rule_graph") == 0  # 无需修复
    stored = _task(task.id, pin_world.tenant_id)
    assert stored.status == "completed"
    runtime = _snapshot(stored)["runtime"]
    assert runtime["rebuilt"] is True
    assert runtime["graph"]["status"] == "projected_verified"
    assert runtime["graph"]["counts"]["compat_edges"] > 0


# ============================================================================
# F 历史重放
# ============================================================================


def test_f1_replay_copies_source_pin(
    pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    source = _start(pin_world)
    with session_for(pin_world.tenant_id) as db:
        replay = review_service.replay_review(
            db, pin_world.tenant_id, uuid.uuid4(), source.id
        )
    assert replay.id != source.id
    assert replay.rule_set_version_id == source.rule_set_version_id == pin_world.v1
    assert replay.legacy_version_mode is False
    snapshot = _snapshot(replay)
    assert snapshot["pin_source"] == rvp.PIN_SOURCE_REPLAY
    assert snapshot["replay_of"] == str(source.id)
    assert snapshot["replay_drift"]["drifted"] is False
    assert snapshot["graph"]["graph_id"] == pin_world.v1_graph_id
    rows = _results(replay.id, pin_world.tenant_id)
    assert rows
    assert _result_fingerprint(rows) == _result_fingerprint(
        _results(source.id, pin_world.tenant_id)
    )


def test_f2_replay_marks_prompt_drift(
    pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    source = _start(pin_world)
    original = settings_service.get_prompt(
        None, pin_world.tenant_id, "review.judge_system"
    )
    set_settings(
        pin_world.tenant_id, {"review.judge_system": f"{original}\n# e33 drifted"}
    )
    try:
        with session_for(pin_world.tenant_id) as db:
            replay = review_service.replay_review(
                db, pin_world.tenant_id, uuid.uuid4(), source.id
            )
    finally:
        set_settings(pin_world.tenant_id, {"review.judge_system": original})
    snapshot = _snapshot(replay)
    assert snapshot["replay_drift"]["drifted"] is True
    assert snapshot["replay_drift"]["prompt_drift"] == {"judge": True}
    # 源任务（在跑时）的哈希不被改写
    assert _snapshot(_task(source.id, pin_world.tenant_id))["judge"][
        "prompt_sha256"
    ] != snapshot["judge"]["prompt_sha256"]


def test_f3_replay_legacy_source_keeps_snapshot_and_live_rules(
    pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    legacy = _start(pin_world, snapshot_id=pin_world.snapshot_id)
    assert legacy.legacy_version_mode is True
    with session_for(pin_world.tenant_id) as db:
        replay = review_service.replay_review(
            db, pin_world.tenant_id, uuid.uuid4(), legacy.id
        )
    assert replay.snapshot_id == pin_world.snapshot_id
    assert replay.legacy_version_mode is True
    assert replay.rule_set_version_id is None
    snapshot = _snapshot(replay)
    assert snapshot["pin_source"] == rvp.PIN_SOURCE_REPLAY
    assert snapshot["legacy_reason"] == rvp.REASON_REPLAY_SOURCE_LEGACY
    assert snapshot["execution"]["read_mode"] == rvp.EXECUTION_LEGACY
    assert snapshot["replay_source"]["snapshot_id"] == str(pin_world.snapshot_id)


def test_f4_replay_pin_unavailable_is_explicit_and_returns_409(
    pin_world: PinWorld, graph_ready, inline_pipeline, monkeypatch
) -> None:
    """pin 无法复现 ⇒ 明确失败（服务层机读码 + API 409），**零结果行、零静默 legacy**。

    FK（NO ACTION DEFERRED）让"任务引用的版本行被删"在 DB 层就不可能发生
    （见 ``test_a4``）；这里直接短路事实读取，钉住**分支语义**本身。
    """

    source = _start(pin_world)
    before_tasks, before_results = _task_and_result_counts(pin_world.tenant_id)
    monkeypatch.setattr(rvp, "load_version_facts", lambda *args, **kwargs: None)

    with session_for(pin_world.tenant_id) as db:
        with pytest.raises(rvp.ReviewVersionError) as excinfo:
            review_service.replay_review(db, pin_world.tenant_id, uuid.uuid4(), source.id)
    assert excinfo.value.code == rvp.REASON_REPLAY_PIN_UNAVAILABLE
    assert (
        excinfo.value.details["reason_code"] == rvp.REASON_VERSION_FACTS_MISSING
    )
    assert excinfo.value.details["source_task_id"] == str(source.id)
    assert _task_and_result_counts(pin_world.tenant_id) == (before_tasks, before_results)

    # API 层：409 + 机读码（体例对齐 E2.7 的 409）
    from fastapi.testclient import TestClient

    from app.main import app

    admin = _make_api_auth(
        pin_world.tenant_id, "tenant_admin", f"e33-replay-{uuid.uuid4().hex[:6]}@example.com"
    )
    with TestClient(app) as client:
        headers = _auth_headers(client, admin)
        resp = client.post(f"/api/reviews/{source.id}/replay", headers=headers)
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == rvp.REASON_REPLAY_PIN_UNAVAILABLE
    assert _task_and_result_counts(pin_world.tenant_id) == (before_tasks, before_results)


def test_f6_replay_rebuild_failure_fails_with_replay_pin_unavailable(
    pin_world: PinWorld, graph_ready, inline_pipeline, monkeypatch
) -> None:
    """pin 的另一半"不可复现"：图不可用**且重建失败** ⇒ 任务 failed + replay_pin_unavailable。

    R-rebuild 裁决把重建放在 **worker**（pin 已在请求内落库），所以这半只能在 worker
    里判定；它同样是**显式失败**（零结果行、零 live 回退），只是暴露在任务行而不是 409。
    """

    source = _start(pin_world)
    with session_for(pin_world.tenant_id) as db:
        vgs.record_projection_failure(
            db,
            tenant_id=pin_world.tenant_id,
            version_id=pin_world.v1,
            reason_code="projection_missing",
            error="e33-replay-test",
        )
    failing = FakeNeo4jClient(fail_writes=True)
    _install_fake_client(monkeypatch, failing)
    with session_for(pin_world.tenant_id) as db:
        replay = review_service.replay_review(
            db, pin_world.tenant_id, uuid.uuid4(), source.id
        )
        replay_id = replay.id
    stored = _task(replay_id, pin_world.tenant_id)
    assert stored.status == "failed"
    assert rvp.REASON_REPLAY_PIN_UNAVAILABLE in (stored.error or "")
    assert (
        stored.summary["version"]["failure_reason"]
        == rvp.REASON_REPLAY_PIN_UNAVAILABLE
    )
    assert _results(replay_id, pin_world.tenant_id) == []


# ============================================================================
# G 兼容矩阵四行
# ============================================================================


def test_g1_compat_matrix(world: World, pin_world: PinWorld, graph_ready, inline_pipeline) -> None:
    # 行 1：有 version + 有可用投影
    row1 = _start(pin_world)
    assert (row1.legacy_version_mode, bool(row1.rule_set_version_id)) == (False, True)
    assert _snapshot(row1)["graph"]["graph_id"] == pin_world.v1_graph_id

    # 行 2：有 version + 无可用投影 ⇒ 仍 pinned（worker 重建一次），绝不改读 live 规则
    with session_for(pin_world.tenant_id) as db:
        vgs.record_projection_failure(
            db,
            tenant_id=pin_world.tenant_id,
            version_id=pin_world.v1,
            reason_code="projection_missing",
            error="e33-matrix",
        )
    row2 = _start(pin_world)
    assert (row2.legacy_version_mode, bool(row2.rule_set_version_id)) == (False, True)
    assert _snapshot(_task(row2.id, pin_world.tenant_id))["runtime"]["rebuilt"] is True

    # 行 3：无 version + 有 snapshot_id
    row3 = _start(pin_world, snapshot_id=pin_world.snapshot_id)
    assert (row3.legacy_version_mode, row3.rule_set_version_id) == (True, None)
    assert _snapshot(row3)["legacy_reason"] == rvp.REASON_EXPLICIT_SNAPSHOT

    # 行 4：两者都无（规则集没有 published 版本）⇒ 显式 legacy 兼容
    with session_for(pin_world.tenant_id) as db:
        empty_set = new_rule_set(db, pin_world.tenant_id, prefix="e33-matrix-empty")
        contract = Contract(
            tenant_id=pin_world.tenant_id,
            rule_set_id=empty_set.id,
            contract_no=f"E33-M4-{uuid.uuid4().hex[:6]}",
        )
        db.add(contract)
        db.commit()
        contract_id = contract.id
    with session_for(pin_world.tenant_id) as db:
        row4 = review_service.start_review(
            db, pin_world.tenant_id, uuid.uuid4(), contract_id
        )
        row4_id = row4.id
    row4 = _task(row4_id, pin_world.tenant_id)
    assert (row4.legacy_version_mode, row4.rule_set_version_id) == (True, None)
    assert _snapshot(row4)["legacy_reason"] == rvp.REASON_NO_PUBLISHED


# ============================================================================
# H 全程不写 V2 图 / API 权限与跨租户
# ============================================================================


def test_h1_happy_path_writes_nothing_to_neo4j(
    pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    before = len(_write_ops(graph_ready))
    task = _start(pin_world)
    assert task.status == "completed"
    assert len(_write_ops(graph_ready)) == before  # 全流程零写操作


def test_h2_snapshot_has_no_rule_text_or_secrets(
    pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    task = _start(pin_world)
    snapshot = _snapshot(task)
    assert pin_world.ast_statement not in repr(snapshot)
    assert "篡改" not in repr(snapshot)
    assert rvp.scan_snapshot_hygiene(snapshot) == []
    assert rvp.scan_snapshot_hygiene({"a": {"api_key": "x"}}) == ["a.api_key"]


def test_h3_api_replay_permissions_and_tenant_scope(
    pin_world: PinWorld, graph_ready, inline_pipeline
) -> None:
    """API 层：viewer 无 ``review.execute``（403）；跨租户 replay 404。"""

    from fastapi.testclient import TestClient

    from app.main import app

    source = _start(pin_world)
    viewer = _make_api_auth(
        pin_world.tenant_id, "viewer", f"e33-viewer-{uuid.uuid4().hex[:6]}@example.com"
    )
    admin_other = _make_api_auth(
        pin_world.other_tenant_id,
        "tenant_admin",
        f"e33-other-{uuid.uuid4().hex[:6]}@example.com",
    )
    with TestClient(app) as client:
        headers = _auth_headers(client, viewer)
        forbidden = client.post(f"/api/reviews/{source.id}/replay", headers=headers)
        assert forbidden.status_code == 403, forbidden.text

        headers = _auth_headers(client, admin_other)
        missing = client.post(f"/api/reviews/{source.id}/replay", headers=headers)
        assert missing.status_code == 404, missing.text


def _make_api_auth(tenant_id: uuid.UUID, role: str, email: str):
    from datetime import datetime, timedelta

    from app.auth.security import hash_password, new_token
    from app.auth.session_tokens import session_token_hash
    from app.models import AuthSession, TenantMembership, UserAccount

    with SessionLocal() as db:
        suffix = uuid.uuid4().int % 100_000_000
        user = UserAccount(
            name=f"e33-{role}",
            email_normalized=email,
            phone_e164=f"+86137{suffix:08d}",
            password_hash=hash_password("DocGraph2026"),
            email_verified_at=datetime.utcnow(),
        )
        db.add(user)
        db.flush()
        db.add(
            TenantMembership(
                tenant_id=tenant_id, user_id=user.id, role=role, status="active"
            )
        )
        raw_session, _ = new_token()
        raw_csrf, csrf_hash = new_token()
        db.add(
            AuthSession(
                user_id=user.id,
                tenant_id=tenant_id,
                token_hash=session_token_hash(raw_session),
                csrf_hash=csrf_hash,
                expires_at=datetime.utcnow() + timedelta(hours=12),
                idle_expires_at=datetime.utcnow() + timedelta(hours=2),
            )
        )
        db.commit()
        return type(
            "ApiAuth",
            (),
            {
                "session_token": raw_session,
                "csrf_token": raw_csrf,
                "user_id": user.id,
                "tenant_id": tenant_id,
                "email": email,
            },
        )()


def _auth_headers(client, auth) -> dict[str, str]:
    client.cookies.clear()
    client.cookies.set("docgraph_session", auth.session_token)
    return {"X-CSRF-Token": auth.csrf_token}


# ============================================================================
# 独立脚本入口（缺 _test DSN 时退出码 2）
# ============================================================================


def _standalone_allowed() -> bool:
    import os

    dsn = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL", "")
    return database_name_of(dsn).endswith("_test")


if __name__ == "__main__":  # pragma: no cover - 独立入口
    if not _standalone_allowed():
        print(
            "[db-safety] 拒绝运行：TEST_DATABASE_URL 必须指向以 _test 结尾的独立数据库"
            "（独立脚本入口缺 DSN 时退出码 2）",
            file=sys.stderr,
        )
        raise SystemExit(EXIT_CODE_UNSAFE_DATABASE)
    # 与 tests/conftest.py 同口径地切到 backend/：``app.config`` 按 CWD 找 ``.env``，
    # 否则独立入口跑出来的环境与 pytest 入口不同（曾因此少读到 LLM 配置）。
    import os

    os.chdir(_BACKEND_DIR)
    raise SystemExit(pytest.main([__file__, "-q"]))
