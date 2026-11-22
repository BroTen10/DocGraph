# -*- coding: utf-8 -*-
"""Task E3.2：版本化图谱投影与可重建性（C1–C7 的验收用例，32+ 条）。

**目标**：图谱由 ``RuleSetVersion`` 唯一确定，禁止构图时决定规则状态。

六步与证据的对应（实施计划 §6 的 32 条用例）：

1. ``graph_id`` 含版本 + 内容哈希 + 投影器版本（3 条）；
2. 同版本重复构建**幂等**（3 条，含"两侧 MERGE 键同口径"的机械对账）；
3. **不删历史图**（1 条：连建 3 版 ⇒ ``clear_graph`` 零调用 + 台账 3 行 + graph_id 互异）；
4. 失败保留上一 active（2 条）；
5. 节点/边三元组（3 条）+ 共享节点不随版本增长（1 条）；
6. V2 编辑 403 / 规则禁用不改图 / legacy 仍可编辑（3 条）+ 守卫机械性（2 条）；
另有：reconcile（4 条）、可重建（2 条）、历史可查与跨租户 404（2 条）、读侧四态（4 条）、
E3.3 固定 ``graph_id``（1 条）、plan-census（1 条）、``MUST_STAMP`` 现状钉住（1 条）、
C5 止血有牙齿（2 条）。

**分层**：L1 = 纯函数（零 DB）；L2 = 真 Postgres（``doc_review_test``）+ 假 Neo4j
（``tests/neo4j_fakes.FakeNeo4jClient``）；L3 = 真 Neo4j（``@pytest.mark.neo4j``，
默认跳过，需 ``--neo4j`` 且必须过 ``require_neo4j_test_namespace``）。

运行：``backend/.venv/bin/python -m pytest tests/test_versioned_graph_projection.py -q``
独立脚本入口（缺 ``_test`` DSN 时**退出码 2**）：
``backend/.venv/bin/python tests/test_versioned_graph_projection.py``
"""

from __future__ import annotations

import ast
import inspect
import sys
import uuid
from dataclasses import dataclass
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
from sqlalchemy import select  # noqa: E402

from app.database import SessionLocal, engine  # noqa: E402
from app.models import (  # noqa: E402
    OntologyCandidate,
    RuleGraphProjection,
    RuleSetVersion,
)
from app.neo4j_client import (  # noqa: E402
    V2_GRAPH_ID_PREFIX,
    GraphReadOnlyError,
    assert_graph_writable,
)
from app.services import rule_publish_service as pub  # noqa: E402
from app.services import rule_graph_projector as projector  # noqa: E402
from app.services import versioned_graph_service as vgs  # noqa: E402
from neo4j_fakes import (  # noqa: E402
    FakeNeo4jClient,
    require_neo4j_test_namespace,
)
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

PROJECTION_MODE_KEY = "graph.projection_v2_mode"
PUBLISH_MODE_KEY = "rules.publish_v2_mode"
PARSER_MODE_KEY = "rules.parser_v2_mode"
KILL_SWITCH_KEY = "pipeline.kill_switch"
CANARY_PERCENT_KEY = "pipeline.canary_percent"

_APP_DIR = _BACKEND_DIR / "app"

#: 允许显式 ``allow_v2_write=True``（= 可写 V2 图）的模块白名单（Q8 裁决）。
ALLOW_V2_WRITE_MODULES = frozenset(
    {"services/rule_graph_projector.py", "services/versioned_graph_service.py"}
)
#: ``Neo4jClient`` 的图写方法名前缀（守卫扫描范围）。
GRAPH_WRITE_METHOD_PREFIXES = (
    "write_",
    "update_",
    "delete_",
    "remove_",
    "clear_",
    "backfill_",
)
#: 唯一豁免：``clear_all_rule_graphs`` 按定义跨全部 graph_id（DB 重置专用，另有 _test 闸门）。
GRAPH_WRITE_METHOD_EXEMPT = frozenset({"clear_all_rule_graphs"})


# ============================================================================
# 夹具：一个规则集 + 3 个连续发布版本 + 1 个语义（不可兼容）版本
# ============================================================================


@dataclass(frozen=True)
class VersionedWorld:
    tenant_id: uuid.UUID
    rule_set_id: uuid.UUID
    versions: tuple[uuid.UUID, ...]
    semantic_rule_set_id: uuid.UUID
    semantic_version_id: uuid.UUID

    @property
    def v1(self) -> uuid.UUID:
        return self.versions[0]

    @property
    def v2(self) -> uuid.UUID:
        return self.versions[1]

    @property
    def v3(self) -> uuid.UUID:
        return self.versions[2]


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


def _publish(world_obj: World, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID, label: str, spec=None) -> uuid.UUID:
    """跑一次真实编译 + 发布，返回新版本的 id。"""

    body = dict(spec or {**RULE_SPEC, "statement": f"alpha {label} must not exceed beta"})
    text = f"clause {label}"
    compiled = compile_for(
        world_obj,
        responses=passing_script(body, texts=(text,)),
        texts=(text,),
        rule_set_id=rule_set_id,
        tenant_id=tenant_id,
        content_hash=f"hash-{label}-{uuid.uuid4().hex}",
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
            actor="e32-tests",
        )
        db.commit()
        return outcome.version_id


@pytest.fixture(scope="module")
def versioned(world: World) -> VersionedWorld:
    """1 个规则集 × 3 个连续发布版本（内容互异 ⇒ graph_id 互异）+ 1 个语义版本。"""

    require_test_database(engine)
    tenant_id = world.tenant_a
    set_settings(
        tenant_id,
        {
            PARSER_MODE_KEY: "on",
            PUBLISH_MODE_KEY: "on",
            PROJECTION_MODE_KEY: "off",
            CANARY_PERCENT_KEY: 0,
        },
    )
    with session_for(tenant_id) as db:
        rule_set = new_rule_set(db, tenant_id, prefix="e32-versioned")
        semantic_set = new_rule_set(db, tenant_id, prefix="e32-semantic")
        db.commit()
        rule_set_id, semantic_rule_set_id = rule_set.id, semantic_set.id
    versions = tuple(
        _publish(world, tenant_id=tenant_id, rule_set_id=rule_set_id, label=f"v{index}")
        for index in (1, 2, 3)
    )
    semantic_version = _publish(
        world,
        tenant_id=tenant_id,
        rule_set_id=semantic_rule_set_id,
        label="semantic",
        spec={**RULE_SPEC, "statement": "semantic alpha needs judgement", "execution_hint": "semantic"},
    )
    return VersionedWorld(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        versions=versions,
        semantic_rule_set_id=semantic_rule_set_id,
        semantic_version_id=semantic_version,
    )


@pytest.fixture
def fake_neo4j() -> FakeNeo4jClient:
    return FakeNeo4jClient()


def _project(versioned: VersionedWorld, version_id: uuid.UUID, client: FakeNeo4jClient, **kwargs):
    """经**服务入口**投影（生产路径：先锁后建 + 落台账）。"""

    with session_for(versioned.tenant_id) as db:
        return vgs.project_version_post_commit(
            db,
            tenant_id=versioned.tenant_id,
            version_id=version_id,
            client=client,
            **kwargs,
        )


def _projection_rows(versioned: VersionedWorld, rule_set_id: uuid.UUID | None = None):
    target_set = rule_set_id if rule_set_id is not None else versioned.rule_set_id
    with session_for(versioned.tenant_id) as db:
        stmt = select(RuleGraphProjection).where(
            RuleGraphProjection.tenant_id == versioned.tenant_id,
            RuleGraphProjection.rule_set_id == target_set,
        )
        return list(db.execute(stmt.order_by(RuleGraphProjection.created_at)).scalars().all())


def _write_ops(client: FakeNeo4jClient) -> list[dict]:
    """写类调用（编辑入口"零写入"的判据）。"""

    return [
        call
        for call in client.calls
        if call["op"].startswith(("write_", "update_", "delete_", "remove_", "clear_"))
    ]


# ============================================================================
# ① graph_id（3 条）
# ============================================================================


def test_graph_id_contains_version_and_content_hash() -> None:
    version_id = "11111111-2222-3333-4444-555555555555"
    first = projector.graph_id_for_version(version_id)
    assert projector.graph_id_for_version(version_id) == first
    assert version_id in first
    hashed = projector.graph_id_for_version(version_id, content_hash="ab" * 32)
    assert hashed != first and hashed.endswith("ab" * 8)


def test_graph_id_projector_suffix_is_backward_compatible() -> None:
    """Q2b：``projector_version=None``（默认）逐字节等于旧口径；给了才追加 ``:p…``。"""

    version_id = "11111111-2222-3333-4444-555555555555"
    legacy = projector.graph_id_for_version(version_id, content_hash="ab" * 32)
    stamped = projector.graph_id_for_version(
        version_id,
        content_hash="ab" * 32,
        projector_version=projector.PROJECTOR_VERSION,
    )
    assert legacy == f"rule_set_version:{version_id}:{'ab' * 8}"
    assert stamped == (
        f"{legacy}"
        + projector.GRAPH_ID_PROJECTOR_SUFFIX_TEMPLATE.format(
            projector_token=projector.projector_token(projector.PROJECTOR_VERSION)
        )
    )
    # graph_id 是**路径参数**（GET /api/rules/graph/{graph_id}）⇒ 不许出现路径分隔符
    assert "/" not in stamped and "%" not in stamped
    assert all(char.isalnum() or char in ":._-" for char in stamped)
    # 投影器升级 ⇒ 新图（旧图按步骤③保留，MERGE 只在增不删的坑被绕开）
    other = projector.graph_id_for_version(
        version_id, content_hash="ab" * 32, projector_version="rule_graph_projector/2"
    )
    assert other != stamped and other.startswith(legacy)


def test_projector_token_is_injective() -> None:
    """审查修复：字符替换不是单射 ⇒ 归一化后必须再拼**原始串哈希**。

    否则 ``rule_graph_projector/1`` 与 ``rule_graph_projector-1``（甚至带空格）会撞进
    同一张图，退化成 Q2b 要避免的"MERGE 只增不删留陈旧节点"。
    """

    raw_versions = (
        projector.PROJECTOR_VERSION,
        "rule_graph_projector-1",
        "rule_graph_projector 1",
    )
    tokens = {projector.projector_token(raw) for raw in raw_versions}
    assert len(tokens) == 3, tokens
    graph_ids = {
        projector.graph_id_for_version("v", projector_version=raw)
        for raw in raw_versions
    }
    assert len(graph_ids) == 3, graph_ids
    # 令牌仍然路径安全（graph_id 是路径参数）
    assert all("/" not in token and " " not in token for token in tokens)


def test_production_projection_graph_id_carries_projector_version(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient
) -> None:
    """生产路径（服务入口）写的图必须带投影器版本后缀（机械钉住，防漏传）。"""

    version_id = versioned.v1
    with session_for(versioned.tenant_id) as db:
        version = db.get(RuleSetVersion, version_id)
        expected = projector.graph_id_for_version(
            version.id,
            content_hash=version.content_hash,
            projector_version=projector.PROJECTOR_VERSION,
        )
    payload = _project(versioned, version_id, fake_neo4j)
    assert payload["graph_id"] == expected
    assert payload["graph_id"].endswith(
        ":p" + projector.projector_token(projector.PROJECTOR_VERSION)
    )
    assert "/" not in payload["graph_id"]


# ============================================================================
# ② 幂等（3 条）
# ============================================================================


def test_repeated_projection_is_idempotent(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient
) -> None:
    """同版本重复构建：同 graph_id、同 digest、台账仍是一行（attempt 递增）。"""

    first = _project(versioned, versioned.v1, fake_neo4j)
    digest_before = vgs.graph_digest_from_neo4j(
        fake_neo4j, graph_id=first["graph_id"], tenant_id=versioned.tenant_id
    )
    second = _project(versioned, versioned.v1, fake_neo4j)
    digest_after = vgs.graph_digest_from_neo4j(
        fake_neo4j, graph_id=second["graph_id"], tenant_id=versioned.tenant_id
    )
    assert first["graph_id"] == second["graph_id"]
    assert digest_before == digest_after
    assert second["attempt"] == first["attempt"] + 1
    rows = [
        row
        for row in _projection_rows(versioned)
        if row.rule_set_version_id == versioned.v1
    ]
    # 台账恒为**一行**（唯一键 + ON CONFLICT DO UPDATE），attempt 如实累加
    assert len(rows) == 1 and rows[0].attempt == second["attempt"]


def test_projection_digest_is_input_order_independent() -> None:
    """投影是纯函数：计划顺序无关 ⇒ 同一 digest（幂等的前提）。"""

    from rule_ir_world import golden_atomic_asts  # type: ignore
    from app.services.rule_execution_compiler import compile_execution_plan

    entries = [
        projector.plan_ref_from_plan(str(item["atomic_id"]), compile_execution_plan(item))
        for item in golden_atomic_asts()
    ]
    graph_id = projector.graph_id_for_version("order-test")
    forward = projector.project_plan_set(
        graph_id=graph_id, tenant_id="t", entries=entries, version_id="order-test"
    )
    backward = projector.project_plan_set(
        graph_id=graph_id,
        tenant_id="t",
        entries=list(reversed(entries)),
        version_id="order-test",
    )
    assert projector.projection_digest(forward) == projector.projection_digest(backward)
    assert projector.projection_hash(forward) == projector.projection_hash(backward)


def test_merge_keys_match_between_projection_and_write_payload(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient
) -> None:
    """机械对账：假客户端里的节点/边键 == 投影侧 ``_merge_nodes`` / ``_merge_edges`` 的键。

    写入侧是 MERGE（幂等键决定图谱终态），投影侧先做同名/同键合并——两侧口径必须一致，
    否则"重复构建幂等"是假的。
    """

    from app.neo4j_client import edge_merge_key, edge_write_payload, node_write_payload

    payload = _project(versioned, versioned.v2, fake_neo4j)
    facts = _facts(versioned, versioned.v2)
    assert facts.projection is not None
    expected_nodes = {node.name: node for node in facts.projection.nodes}
    expected_edges = {
        (
            edge.source,
            edge.type,
            edge.target,
            str(edge.attributes.get("rule_id") or ""),
        )
        for edge in facts.projection.edges
    }
    entities, relationships = facts.projection.as_write_payload()
    written_nodes = {
        node_write_payload(ent, graph_id=payload["graph_id"], tenant_id=versioned.tenant_id)[
            "name"
        ]
        for ent in entities
    }
    written_edges = {
        edge_merge_key(
            edge_write_payload(rel, graph_id=payload["graph_id"], tenant_id=versioned.tenant_id)
        )
        for rel in relationships
    }
    assert written_nodes == set(expected_nodes)
    assert written_edges == expected_edges
    # 再对一次"真写进假客户端之后"的终态（MERGE 幂等键的实际效果）
    data = fake_neo4j.get_graph_data(payload["graph_id"], versioned.tenant_id)
    assert {node["name"] for node in data["nodes"]} == set(expected_nodes)
    assert {
        (
            edge["source"],
            edge["type"],
            edge["target"],
            str(edge["properties"].get("rule_id") or ""),
        )
        for edge in data["edges"]
    } == expected_edges


def _facts(versioned: VersionedWorld, version_id) -> vgs.VersionProjectionFacts:
    """从 DB 事实重放"应有投影"（**会话必须关**，否则 idle-in-transaction 会锁住 DDL）。"""

    with session_for(versioned.tenant_id) as db:
        return vgs.expected_projection_for_version(
            db, tenant_id=versioned.tenant_id, version_id=version_id
        )


# ============================================================================
# ③ 不删历史图（1 条）+ 历史/published 解析（1 条）
# ============================================================================


def test_three_versions_never_clear_history(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient
) -> None:
    """证据①：连建 3 个版本 ⇒ ``clear_graph`` 零调用、台账 3 行、graph_id 互异。"""

    payloads = [_project(versioned, version_id, fake_neo4j) for version_id in versioned.versions]
    graph_ids = [payload["graph_id"] for payload in payloads]
    assert len(set(graph_ids)) == 3
    assert all(status == "projected" for status in (p["status"] for p in payloads))
    assert [call for call in fake_neo4j.calls if call["op"] == "clear_graph"] == []
    rows = _projection_rows(versioned)
    assert len(rows) == 3
    assert {row.graph_id for row in rows} == set(graph_ids)
    # 源码级钉住：全仓 `clear_graph(` 的**调用点**只剩"所有权范围内的清理"
    call_sites = _clear_graph_call_sites()
    assert set(call_sites) <= {"services/versioned_graph_service.py"}, call_sites


def test_every_version_graph_is_resolvable_and_published_is_active(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient
) -> None:
    graph_ids = {
        version_id: _project(versioned, version_id, fake_neo4j)["graph_id"]
        for version_id in versioned.versions
    }
    with session_for(versioned.tenant_id) as db:
        for version_id, graph_id in graph_ids.items():
            resolution = vgs.resolve_version_graph(
                db, tenant_id=versioned.tenant_id, version_id=version_id
            )
            assert resolution.graph_id == graph_id
            assert resolution.status == "projected" and resolution.fallback is False
        flags = _flags_with(versioned, mode="on")
        active = vgs.resolve_active_graph(
            db, versioned.tenant_id, versioned.rule_set_id, flags=flags
        )
    assert active.version_id == str(versioned.v3)
    assert active.graph_id == graph_ids[versioned.v3]
    assert active.projection_id and active.compat_edge_count > 0


def _flags_with(versioned: VersionedWorld, *, mode: str, extra: dict | None = None):
    """按需设置开关后再读一次快照（读侧解析只吃 ``flags.effective``）。"""

    values = {PROJECTION_MODE_KEY: mode, PUBLISH_MODE_KEY: "on", CANARY_PERCENT_KEY: 0}
    values.update(extra or {})
    set_settings(versioned.tenant_id, values)
    with session_for(versioned.tenant_id) as db:
        from app.services.settings_service import get_pipeline_flags

        return get_pipeline_flags(
            db, versioned.tenant_id, rule_set_id=versioned.rule_set_id
        )


# ============================================================================
# ④ 失败保留上一 active（2 条）
# ============================================================================


def test_failed_projection_keeps_previous_active_graph(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient
) -> None:
    """证据②：v3 投影抛错 ⇒ 台账 ``failed`` + 解析回退到 v2 且 ``fallback=True``。"""

    v1_graph = _project(versioned, versioned.v1, fake_neo4j)["graph_id"]
    v2_graph = _project(versioned, versioned.v2, fake_neo4j)["graph_id"]
    broken = FakeNeo4jClient(fail_writes=True)
    failed = _project(versioned, versioned.v3, broken)
    assert failed["status"] == "failed"
    assert failed["reason_code"] == "RuntimeError"
    assert "neo4j 不可达" in (failed["error"] or "")

    with session_for(versioned.tenant_id) as db:
        resolution = vgs.resolve_active_graph(
            db,
            versioned.tenant_id,
            versioned.rule_set_id,
            flags=_flags_with(versioned, mode="on"),
        )
        row = vgs.get_projection_row(
            db, tenant_id=versioned.tenant_id, version_id=versioned.v3
        )
    assert row is not None and row.status == "failed"
    assert resolution.status == "failed"
    assert resolution.fallback is True
    assert resolution.version_id == str(versioned.v3)
    assert resolution.graph_id == v2_graph
    assert resolution.served_version_id == str(versioned.v2)
    assert v1_graph  # v1 的图仍在（历史保留）


def test_entry_failure_still_records_failed_ledger_and_serves_previous_version(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient, monkeypatch
) -> None:
    """审查修复①：「取不到客户端」这类**入口前**失败也必须落 ``failed`` 台账。

    否则读侧把"投影失败"误判成"从未投影"（``projection_missing``），步骤④
    （失败保留上一 active）在这条路径上不成立。同时覆盖 router 侧
    ``_shadow_projection_after_commit`` 的兜底分支（best-effort 补行）。
    """

    v1_graph = _project(versioned, versioned.v1, fake_neo4j)["graph_id"]

    def _boom():
        raise RuntimeError("neo4j 未配置（入口前失败）")

    monkeypatch.setattr("app.neo4j_client.get_neo4j_client", _boom)
    # ① 服务入口：不传 client ⇒ 服务自己取 ⇒ 取客户端失败也必须落行
    with session_for(versioned.tenant_id) as db:
        payload = vgs.project_version_post_commit(
            db, tenant_id=versioned.tenant_id, version_id=versioned.v3
        )
    assert payload["status"] == "failed"
    assert payload["reason_code"] == "RuntimeError"
    with session_for(versioned.tenant_id) as db:
        row = vgs.get_projection_row(
            db, tenant_id=versioned.tenant_id, version_id=versioned.v3
        )
        assert row is not None and row.status == "failed"
        resolution = vgs.resolve_active_graph(
            db,
            versioned.tenant_id,
            versioned.rule_set_id,
            flags=_flags_with(versioned, mode="on"),
        )
    assert resolution.status == "failed" and resolution.fallback is True
    assert resolution.graph_id == v1_graph  # 真的服务上一版 V2 图

    # ② router 兜底：直接调 _shadow_projection_after_commit（取客户端在服务内，仍失败）
    from app.routers import rule_versions as rv
    from app.services import rule_publish_service as publish_service

    outcome = publish_service.PublishOutcome(
        mode="on",
        run_id=uuid.uuid4(),
        rule_set_id=versioned.rule_set_id,
        version_id=versioned.v3,
        version_no=3,
        status="published",
        content_hash="deadbeef",
        item_total=1,
        label=None,
        superseded_version_ids=(),
        projection=None,  # type: ignore[arg-type]
        preflight=None,  # type: ignore[arg-type]
        snapshot=None,  # type: ignore[arg-type]
        candidates=1,
        groups=0,
        revisions_created=1,
        groups_created=0,
    )
    with session_for(versioned.tenant_id) as db:
        body = rv._shadow_projection_after_commit(
            db, tenant_id=versioned.tenant_id, outcome=outcome
        )
        assert body["status"] == "failed"
        assert body["reason_code"] == "RuntimeError"
        assert body.get("projection_id")  # best-effort 补的台账行 id
        row = vgs.get_projection_row(
            db, tenant_id=versioned.tenant_id, version_id=versioned.v3
        )
    assert row is not None and int(row.attempt) >= 2


def test_missing_ledger_row_reports_missing_status_with_version_id(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient
) -> None:
    """审查修复⑥：被问版本**没有台账行**时口径必须与"版本行不存在"一致：

    ``status="missing"`` + 带上被问的 ``version.id``（否则 E3.3 分不清问的是哪一版）。
    """

    _project(versioned, versioned.v2, fake_neo4j)
    with session_for(versioned.tenant_id) as db:
        row = vgs.get_projection_row(
            db, tenant_id=versioned.tenant_id, version_id=versioned.v2
        )
        assert row is not None
        db.delete(row)  # 台账是可变行（Q6/R9）：允许被运维/回收路径删除
        db.commit()
        resolution = vgs.resolve_version_graph(
            db, tenant_id=versioned.tenant_id, version_id=versioned.v2
        )
    assert resolution.status == "missing"
    assert resolution.version_id == str(versioned.v2)
    assert resolution.fallback is True
    assert resolution.reason_code == vgs.REASON_PROJECTION_MISSING


def test_failed_projection_falls_back_to_legacy_when_no_history(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient
) -> None:
    """没有任何历史成功投影时，失败的 active **回退 legacy**（而不是返回失败图）。"""

    broken = FakeNeo4jClient(fail_writes=True)
    failed = _project(versioned, versioned.semantic_version_id, broken)
    assert failed["status"] == "failed"
    with session_for(versioned.tenant_id) as db:
        resolution = vgs.resolve_active_graph(
            db,
            versioned.tenant_id,
            versioned.semantic_rule_set_id,
            flags=_flags_with(versioned, mode="on"),
        )
    assert resolution.status == "failed" and resolution.fallback is True
    assert resolution.graph_id is None  # 该规则集没有 legacy 快照
    assert resolution.reason_code == "RuntimeError"


# ============================================================================
# ⑤ reconcile（4 条）与可重建（2 条）
# ============================================================================


def _reconcile(versioned: VersionedWorld, version_id, client, *, dry_run: bool):
    with session_for(versioned.tenant_id) as db:
        return vgs.reconcile_version_graph(
            db,
            tenant_id=versioned.tenant_id,
            version_id=version_id,
            client=client,
            dry_run=dry_run,
        )


def test_reconcile_dry_run_reports_consistency_without_writing(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient
) -> None:
    payload = _project(versioned, versioned.v1, fake_neo4j)
    before = len(_write_ops(fake_neo4j))
    report = _reconcile(versioned, versioned.v1, fake_neo4j, dry_run=True)
    assert report["graph_consistent"] is True
    assert report["ledger_projected"] is True
    assert report["checks"]["digest_equal"] is True
    assert report["checks"]["counts_equal"] is True
    assert report["checks"]["plan_set_hash_equal"] is True
    assert report["missing_nodes"] == [] and report["extra_nodes"] == []
    assert report["actual"]["digest"] == report["expected_digest"]
    assert len(_write_ops(fake_neo4j)) == before  # dry-run 零写入（读是允许的）
    assert payload["status"] == "projected"


def test_reconcile_rebuilds_graph_after_total_loss(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient
) -> None:
    """证据③：清空假 Neo4j ⇒ dry_run=False reconcile ⇒ digest 与节点/边多重集相等。"""

    payload = _project(versioned, versioned.v2, fake_neo4j)
    graph_id = payload["graph_id"]
    fake_neo4j.clear_graph(
        graph_id, versioned.tenant_id, allow_v2_write=True
    )  # 模拟图丢失（清库必须显式声明 V2 写权）
    dry = _reconcile(versioned, versioned.v2, fake_neo4j, dry_run=True)
    assert dry["graph_consistent"] is False
    assert dry["missing_nodes"] and dry["missing_edges"]
    assert fake_neo4j.get_graph_data(graph_id, versioned.tenant_id)["node_count"] == 0

    fixed = _reconcile(versioned, versioned.v2, fake_neo4j, dry_run=False)
    assert fixed["repaired"] is True and fixed["graph_consistent"] is True
    assert fixed["checks"]["ledger_projected"] is True
    facts = _facts(versioned, versioned.v2)
    assert vgs.graph_digest_from_neo4j(
        fake_neo4j, graph_id=graph_id, tenant_id=versioned.tenant_id
    ) == projector.projection_digest(facts.projection)
    data = fake_neo4j.get_graph_data(graph_id, versioned.tenant_id)
    assert {node["name"] for node in data["nodes"]} == {
        node.name for node in facts.projection.nodes
    }
    assert {
        (edge["source"], edge["type"], edge["target"]) for edge in data["edges"]
    } == {(edge.source, edge.type, edge.target) for edge in facts.projection.edges}


def test_reconcile_removes_extra_nodes_and_edges(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient
) -> None:
    payload = _project(versioned, versioned.v3, fake_neo4j)
    graph_id = payload["graph_id"]
    facts = _facts(versioned, versioned.v3)
    # 篡改：多一个节点 + 一条挂在两个真节点上的多余边
    names = sorted(node.name for node in facts.projection.nodes)
    fake_neo4j.write_rule_graph(
        graph_id,
        versioned.tenant_id,
        [{"name": "extra.stale.node", "type": "Field", "attributes": {"layer": "plan"}}],
        [
            {
                "source": names[0],
                "target": names[1],
                "type": "COMPARE_TO",
                "attributes": {"rule_id": "R9999", "layer": "compat"},
            }
        ],
        allow_v2_write=True,
    )
    dry = _reconcile(versioned, versioned.v3, fake_neo4j, dry_run=True)
    assert dry["graph_consistent"] is False
    assert "extra.stale.node" in dry["extra_nodes"]
    assert any(edge[3] == "R9999" for edge in dry["extra_edges"])
    fixed = _reconcile(versioned, versioned.v3, fake_neo4j, dry_run=False)
    assert fixed["graph_consistent"] is True and fixed["repaired"] is True
    data = fake_neo4j.get_graph_data(graph_id, versioned.tenant_id)
    assert "extra.stale.node" not in {node["name"] for node in data["nodes"]}
    assert "R9999" not in {str(edge["properties"].get("rule_id")) for edge in data["edges"]}


def test_reconcile_refuses_to_repair_when_plan_set_hash_mismatch(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient
) -> None:
    """版本 stats 与计划行对不上 ⇒ 期望侧不可信，**拒绝修图**（只报告）。"""

    from app.models.rule_lifecycle_guards import rule_lifecycle_maintenance

    _project(versioned, versioned.v1, fake_neo4j)
    with session_for(versioned.tenant_id) as db:
        version = db.get(RuleSetVersion, versioned.v1)
        stats = dict(version.stats or {})
        stats["plan_set_hash"] = "0" * 64
        with rule_lifecycle_maintenance(db):
            version.stats = stats
            db.flush()
        db.commit()
    try:
        report = _reconcile(versioned, versioned.v1, fake_neo4j, dry_run=False)
        assert report["plan_set_hash_matches"] is False
        assert report["reason_code"] == "plan_set_hash_mismatch"
        assert report["repaired"] is False
    finally:
        with session_for(versioned.tenant_id) as db:
            version = db.get(RuleSetVersion, versioned.v1)
            stats = dict(version.stats or {})
            stats["plan_set_hash"] = (
                vgs.expected_projection_for_version(
                    db, tenant_id=versioned.tenant_id, version_id=versioned.v1
                ).recomputed_plan_set_hash
            )
            with rule_lifecycle_maintenance(db):
                version.stats = stats
                db.flush()
            db.commit()


def test_digest_implementation_is_shared_by_both_sides() -> None:
    """Q3 机械可证：投影侧与 Neo4j 读取侧**共用同一个** ``digest_graph``。"""

    assert vgs.projector.digest_graph is projector.digest_graph
    assert projector.projection_digest.__module__ == projector.digest_graph.__module__
    source = inspect.getsource(vgs.graph_digest_from_neo4j)
    assert "projector.digest_graph" in source


def test_projection_is_reproducible_from_database_facts(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient
) -> None:
    """可重建：重放 DB 事实得到的投影与当时写进 Neo4j 的产物 digest 相同。"""

    payload = _project(versioned, versioned.v2, fake_neo4j)
    facts = _facts(versioned, versioned.v2)
    assert facts.graph_id == payload["graph_id"]
    assert facts.plan_set_hash_matches is True
    assert projector.projection_hash(facts.projection) == payload["projection_hash"]
    assert projector.projection_digest(facts.projection) == payload["projection_digest"]


# ============================================================================
# ⑥ 三元组（3 条）+ 共享节点（1 条）
# ============================================================================


def test_every_edge_carries_the_version_triple(versioned: VersionedWorld) -> None:
    facts = _facts(versioned, versioned.v1)
    with session_for(versioned.tenant_id) as db:
        members = {
            str(item.rule_revision_id)
            for item in pub.plan_rows_for_version(
                db, tenant_id=versioned.tenant_id, version_id=versioned.v1
            )
        }
    assert facts.projection is not None and facts.projection.edges
    for edge in facts.projection.edges:
        assert edge.attributes["version_id"] == str(versioned.v1)
        assert edge.attributes["version_schema_version"]
        assert str(edge.attributes["rule_revision_id"]) in members


def test_private_nodes_carry_full_triple_shared_nodes_only_version(
    versioned: VersionedWorld,
) -> None:
    facts = _facts(versioned, versioned.v1)
    assert facts.projection is not None
    private = [
        node
        for node in facts.projection.nodes
        if projector.is_rule_private_node(node.name)
    ]
    shared = [
        node
        for node in facts.projection.nodes
        if not projector.is_rule_private_node(node.name)
    ]
    assert private and shared
    for node in private:
        assert node.attributes["rule_revision_id"]
        assert node.attributes["version_id"] == str(versioned.v1)
        assert node.attributes["version_schema_version"]
    for node in shared:
        assert "rule_revision_id" not in node.attributes
        assert node.attributes["version_id"] == str(versioned.v1)
        assert node.attributes["version_schema_version"]


def test_node_names_never_embed_version_id(versioned: VersionedWorld) -> None:
    """禁止把 version 编进节点名（节点爆炸 + E3.4 对比失效）。"""

    names: set[str] = set()
    for version_id in versioned.versions:
        facts = _facts(versioned, version_id)
        for node in facts.projection.nodes:
            assert str(versioned.tenant_id) not in node.name
            names.add(node.name.replace(str(version_id), "\0"))
    assert "\0" not in "".join(names)


def test_shared_node_count_does_not_grow_with_versions(versioned: VersionedWorld) -> None:
    field_sets = []
    for version_id in versioned.versions:
        facts = _facts(versioned, version_id)
        field_sets.append(
            {node.name for node in facts.projection.nodes if node.type == "Field"}
        )
    assert field_sets[0] == field_sets[1] == field_sets[2]
    assert field_sets[0]  # 非空才有意义


# ============================================================================
# ⑦ 读侧四态（4 条，证据⑤）
# ============================================================================


def _resolve_active(versioned: VersionedWorld, *, mode: str, extra: dict | None = None):
    flags = _flags_with(versioned, mode=mode, extra=extra)
    with session_for(versioned.tenant_id) as db:
        return vgs.resolve_active_graph(
            db, versioned.tenant_id, versioned.rule_set_id, flags=flags
        )


def test_read_mode_off_and_shadow_stay_on_legacy(versioned: VersionedWorld) -> None:
    """off/shadow ⇒ legacy 读路径（**不假设该规则集有没有 legacy 快照**：别的用例会加）。"""

    from app.models import RuleSnapshot

    with session_for(versioned.tenant_id) as db:
        legacy_graph_ids = {
            str(gid)
            for gid in db.execute(
                select(RuleSnapshot.graph_id).where(
                    RuleSnapshot.tenant_id == versioned.tenant_id,
                    RuleSnapshot.rule_set_id == versioned.rule_set_id,
                    RuleSnapshot.graph_id.isnot(None),
                )
            ).scalars().all()
        }
    for mode in ("off", "shadow"):
        resolution = _resolve_active(versioned, mode=mode)
        assert resolution.read_mode == "legacy"
        assert resolution.status == "legacy"
        assert resolution.projection_id is None  # 绝不读版本图
        assert resolution.graph_id is None or resolution.graph_id in legacy_graph_ids
        assert resolution.reason_code == f"projection_v2_mode_{mode}"


def test_read_mode_canary_uses_stable_bucket(versioned: VersionedWorld) -> None:
    """canary 稳定分桶 ⇒ 命中读版本图、未命中读 legacy。

    **自足**：先在本用例内把 active（v3）投影成 ``projected``——"单独跑任何一个用例
    都必须成立"（``test_rule_publish.py`` 已立的纪律），不能依赖前序用例留下的台账状态。
    """

    from app.services.settings_service import canary_bucket

    active_projection = _project(versioned, versioned.v3, FakeNeo4jClient())
    assert active_projection["status"] == "projected"  # 前置态由本用例建立
    bucket = canary_bucket(versioned.tenant_id)
    hit = _resolve_active(versioned, mode="canary", extra={CANARY_PERCENT_KEY: 100})
    miss = _resolve_active(versioned, mode="canary", extra={CANARY_PERCENT_KEY: 0})
    assert hit.status == "projected" and hit.read_mode == "version"
    assert hit.graph_id == active_projection["graph_id"]
    assert miss.status == "legacy" and miss.read_mode == "legacy"
    # 稳定分桶：同一租户重复解析结果一致（不随调用漂移）
    again = _resolve_active(versioned, mode="canary", extra={CANARY_PERCENT_KEY: 100})
    assert again.graph_id == hit.graph_id
    assert 0 <= bucket < 100


def test_kill_switch_forces_legacy(versioned: VersionedWorld) -> None:
    resolution = _resolve_active(
        versioned, mode="on", extra={KILL_SWITCH_KEY: True}
    )
    assert resolution.read_mode == "legacy" and resolution.status == "legacy"
    assert resolution.reason_code == vgs.REASON_KILL_SWITCH


def test_read_failure_falls_back_without_raising(
    versioned: VersionedWorld, monkeypatch
) -> None:
    """读侧失败绝不抛：回退 legacy + 记 ``reason_code``（端点因此不会 500）。"""

    def _boom(*args, **kwargs):
        raise RuntimeError("闸门读取炸了")

    monkeypatch.setattr(vgs, "get_pipeline_flags", _boom)
    with session_for(versioned.tenant_id) as db:
        resolution = vgs.resolve_active_graph(
            db, versioned.tenant_id, versioned.rule_set_id
        )
    assert resolution.status == "legacy"
    assert resolution.fallback is True
    assert resolution.reason_code == vgs.REASON_RESOLUTION_FAILED


# ============================================================================
# ⑧ E3.3 固定 graph_id（1 条）
# ============================================================================


def test_run_graph_review_accepts_explicit_graph_id(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient
) -> None:
    """E3.3 只消费：给定 ``graph_id`` 时**跳过**解析，直接读那张图。"""

    payload = _project(versioned, versioned.v1, fake_neo4j)
    with session_for(versioned.tenant_id) as db:
        from app.services import graph_review_service

        contract = _fake_contract(versioned)
        graph_review_service.run_graph_review(
            db,
            versioned.tenant_id,
            contract,
            [],
            neo4j=fake_neo4j,
            graph_id=payload["graph_id"],
        )
    reads = [
        call["graph_id"]
        for call in fake_neo4j.calls
        if call["op"] == "get_required_docs"
    ]
    assert reads == [payload["graph_id"]]


def _fake_contract(versioned: VersionedWorld):
    from types import SimpleNamespace

    return SimpleNamespace(
        tenant_id=versioned.tenant_id,
        rule_set_id=versioned.rule_set_id,
        contract_no="E32-CONTRACT",
        id=uuid.uuid4(),
    )


# ============================================================================
# ⑨ plan-census（1 条）与 MUST_STAMP 现状（1 条）
# ============================================================================


def test_plan_census_matches_version_stats(versioned: VersionedWorld) -> None:
    with session_for(versioned.tenant_id) as db:
        payload = vgs.plan_census_for_version(
            db, tenant_id=versioned.tenant_id, version_id=versioned.v1
        )
        version = db.get(RuleSetVersion, versioned.v1)
    assert payload["plan_total"] == len(version.stats["plan_census"]["plans"])
    assert payload["plan_set_hash_matches"] is True
    assert payload["plan_set_hash_recomputed"] == version.stats["plan_set_hash"]
    assert payload["census"]["plan_set_hash"] == version.stats["plan_set_hash"]
    assert payload["compat_edge_total"] >= 1
    assert payload["legacy_incompatible"] == []


def test_plan_census_lists_legacy_incompatible_plans(versioned: VersionedWorld) -> None:
    """R10 数据契约：旧引擎不可表达的计划必须**显式列出**（E3.4 在门禁分母里扣除）。"""

    with session_for(versioned.tenant_id) as db:
        payload = vgs.plan_census_for_version(
            db, tenant_id=versioned.tenant_id, version_id=versioned.semantic_version_id
        )
    assert payload["plan_total"] == 1
    assert payload["legacy_incompatible_total"] == 1
    entry = payload["legacy_incompatible"][0]
    assert entry["rule_key"].startswith("v2.")
    assert entry["reason"]
    assert payload["compat_edge_total"] == 0


def test_must_stamp_edges_are_still_absent_today(versioned: VersionedWorld) -> None:
    """**现状钉住**（E3.1 的如实登记）：``signature`` 值域无生产者 ⇒ 投影里没有
    ``MUST_STAMP`` 边。E8.2 的数据迁移落地后，本断言必须改成"非零"并升级为覆盖门禁。
    """

    facts = _facts(versioned, versioned.v1)
    assert facts.projection is not None
    assert [edge for edge in facts.projection.edges if edge.type == "MUST_STAMP"] == []


# ============================================================================
# ⑩ 守卫机械性（2 条）+ 端点行为（3 条）
# ============================================================================


def _app_python_files() -> list[Path]:
    return sorted(_APP_DIR.rglob("*.py"))


def _clear_graph_call_sites() -> list[str]:
    """全仓 ``clear_graph(...)`` 的**调用点**（"不再重建即删历史"的机械判据）。"""

    out: list[str] = []
    for path in _app_python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "clear_graph":
                    out.append(str(path.relative_to(_APP_DIR)))
    return out


def _is_assert_writable_call(node: ast.AST) -> bool:
    """``assert_graph_writable(...)`` 的**真实调用**（不是 docstring / 变量名里出现）。"""

    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "assert_graph_writable"
    if isinstance(func, ast.Attribute):
        return func.attr == "assert_graph_writable"
    return False


def _assert_writable_violations(source: str, filename: str = "<inline>") -> list[str]:
    """``Neo4jClient`` 的每个图写方法体内必须**真的调用** ``assert_graph_writable``。

    审查修复：原来用 ``ast.dump(func)`` 做**字符串包含**判定，于是"只在 docstring 里写
    ``assert_graph_writable``"就能骗过守卫（实测注入了 ``delete_node_evil``）。改为查
    精确的 ``ast.Call``。豁免只有 ``clear_all_rule_graphs``（跨全部 graph_id，
    按定义无法做单图闸门；DB 重置专用且有库名 ``_test`` 闸门）。
    """

    tree = ast.parse(source, filename=filename)
    cls = next(
        (
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == "Neo4jClient"
        ),
        None,
    )
    if cls is None:
        return [f"{filename}: 找不到 Neo4jClient 类（守卫失效）"]
    violations: list[str] = []
    for func in cls.body:
        if not isinstance(func, ast.FunctionDef):
            continue
        if not func.name.startswith(GRAPH_WRITE_METHOD_PREFIXES):
            continue
        if func.name in GRAPH_WRITE_METHOD_EXEMPT:
            continue
        if not any(_is_assert_writable_call(node) for node in ast.walk(func)):
            violations.append(
                f"{filename}:{func.lineno} {func.name} 未真正调用 assert_graph_writable"
            )
    return violations


def _allow_v2_write_violations(source: str, filename: str = "<inline>") -> list[str]:
    """V2 写权只能由白名单模块**字面量**声明；``**`` 展开一律判违规（不可审计）。

    审查修复点：``client.write_rule_graph(..., **{"allow_v2_write": True})`` 能绕过
    原守卫（只查 ``keyword.arg == "allow_v2_write"`` 且有字面量）。
    """

    tree = ast.parse(source, filename=filename)
    rel = filename if filename in ALLOW_V2_WRITE_MODULES else filename
    whitelisted = rel in ALLOW_V2_WRITE_MODULES
    violations: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = (
            func.attr
            if isinstance(func, ast.Attribute)
            else func.id
            if isinstance(func, ast.Name)
            else None
        )
        if name is None or not name.startswith(GRAPH_WRITE_METHOD_PREFIXES):
            continue
        for keyword in node.keywords:
            if keyword.arg is None:
                violations.append(
                    f"{filename}:{node.lineno} {name}(**…) 展开参数不可审计（可能夹带 allow_v2_write）"
                )
            elif keyword.arg == "allow_v2_write":
                literal_true = (
                    isinstance(keyword.value, ast.Constant)
                    and keyword.value.value is True
                )
                if literal_true and not whitelisted:
                    violations.append(
                        f"{filename}:{node.lineno} 非白名单模块声明 allow_v2_write=True"
                    )
                elif not isinstance(keyword.value, ast.Constant) and not whitelisted:
                    violations.append(
                        f"{filename}:{node.lineno} allow_v2_write 值不是字面量，无法审计"
                    )
    return violations


def test_every_graph_write_method_asserts_writability() -> None:
    """写方法统一过 ``assert_graph_writable``（Q8 第一道机械保证，**查真实调用**）。"""

    source = (_APP_DIR / "neo4j_client.py").read_text(encoding="utf-8")
    assert _assert_writable_violations(source, "services/neo4j_client.py") == []
    # 反向验证：守卫不是恒真
    assert _assert_writable_violations(
        "class Neo4jClient:\n"
        "    def delete_node_evil(self, graph_id):\n"
        '        """assert_graph_writable 只是个说明（docstring 不算调用）。"""\n'
        "        return self.execute_write('MATCH (n) DELETE n')\n"
    ), "docstring 里的 assert_graph_writable 必须被判违规"


def test_allow_v2_write_true_only_in_whitelisted_modules() -> None:
    """只有投影 / reconcile 能写 V2 图（Q8 第二道机械保证，含 ``**`` 展开）。"""

    offenders: list[str] = []
    for path in _app_python_files():
        rel = str(path.relative_to(_APP_DIR))
        offenders.extend(
            _allow_v2_write_violations(path.read_text(encoding="utf-8"), rel)
        )
    assert offenders == []
    # 反向验证：两个绕过面都必须被抓
    assert _allow_v2_write_violations(
        'client.write_rule_graph(g, t, e, r, **{"allow_v2_write": True})',
        "routers/evil.py",
    ), "** 展开必须判违规"
    assert _allow_v2_write_violations(
        "client.write_rule_graph(g, t, e, r, allow_v2_write=True)",
        "routers/evil.py",
    ), "非白名单模块的字面量 True 必须判违规"
    assert _allow_v2_write_violations(
        "client.delete_node(g, t, n, allow_v2_write=flag)",
        "routers/evil.py",
    ), "非字面量值不可审计，必须判违规"
    # 合法写法不能被误报（白名单模块里的字面量 / 参数转发）
    assert _allow_v2_write_violations(
        "client.write_rule_graph(g, t, e, r, allow_v2_write=True)",
        "services/rule_graph_projector.py",
    ) == []
    assert _allow_v2_write_violations(
        "client.write_rule_graph(g, t, e, r, allow_v2_write=allow_v2_write)",
        "services/rule_graph_projector.py",
    ) == []


def test_v2_graph_edit_returns_403_with_zero_writes(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient, api_client, api_admin
) -> None:
    """证据④：V2 图 ``PUT /api/rules/graph/confirm`` ⇒ 403 且**零写调用**。"""

    payload = _project(versioned, versioned.v1, fake_neo4j)
    _install_client_for_tenant(fake_neo4j, versioned.tenant_id)
    writes_before = len(_write_ops(fake_neo4j))
    headers = _auth_headers(api_client, api_admin)
    response = api_client.put(
        "/api/rules/graph/confirm",
        json={
            "graph_id": payload["graph_id"],
            "edits": [
                {
                    "op": "update_node",
                    "node_name": "alpha_record.alpha_amount",
                    "properties": {"description": "人工想改版本图"},
                }
            ],
        },
        headers=headers,
    )
    assert response.status_code == 403, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "v2_graph_readonly"
    assert detail["version_id"] == str(versioned.v1)
    assert "reconcile" in detail["hint"]
    assert len(_write_ops(fake_neo4j)) == writes_before  # 403 路径零写入
    # 读端点必须仍然允许（今天 V2 图对所有读端点 404 的缺口已修）
    read = api_client.get(f"/api/rules/graph/{payload['graph_id']}", headers=headers)
    assert read.status_code == 200, read.text


def test_rule_disable_no_longer_touches_graph(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient, api_client, api_admin
) -> None:
    """E2：``PUT /api/rules/{id}`` 且 ``enabled=false`` 不再改图（禁止构图时决定规则状态）。"""

    _install_client_for_tenant(fake_neo4j, versioned.tenant_id)
    with session_for(versioned.tenant_id) as db:
        from app.models import Rule

        rule = db.execute(
            select(Rule).where(
                Rule.tenant_id == versioned.tenant_id,
                Rule.rule_set_id == versioned.rule_set_id,
            )
        ).scalars().first()
        rule_id = rule.id
    writes_before = len(_write_ops(fake_neo4j))
    headers = _auth_headers(api_client, api_admin)
    response = api_client.put(
        f"/api/rules/{rule_id}", json={"enabled": False}, headers=headers
    )
    assert response.status_code == 200, response.text
    assert len(_write_ops(fake_neo4j)) == writes_before  # 规则禁用不再改图


def test_legacy_graph_is_still_editable(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient, api_client, api_admin
) -> None:
    """不回归：legacy 图（``graph_`` 前缀，有快照行）同端点仍 200 并可编辑。"""

    from app.models import RuleSnapshot

    graph_id = f"graph_test_{uuid.uuid4().hex}"
    with session_for(versioned.tenant_id) as db:
        snapshot = RuleSnapshot(
            tenant_id=versioned.tenant_id,
            rule_set_id=versioned.rule_set_id,
            rule_count=0,
            rules_json=[],
            graph_id=graph_id,
            node_count=1,
            edge_count=0,
            operator="e32",
        )
        db.add(snapshot)
        db.commit()
    fake_neo4j.write_rule_graph(
        graph_id,
        versioned.tenant_id,
        [{"name": "legacy.node", "type": "Field", "attributes": {"layer": "ontology"}}],
        [],
    )
    _install_client_for_tenant(fake_neo4j, versioned.tenant_id)
    headers = _auth_headers(api_client, api_admin)
    response = api_client.put(
        "/api/rules/graph/confirm",
        json={
            "graph_id": graph_id,
            "edits": [
                {
                    "op": "update_node",
                    "node_name": "legacy.node",
                    "properties": {"description": "legacy 仍可编辑"},
                }
            ],
        },
        headers=headers,
    )
    assert response.status_code == 200, response.text
    node = next(
        item for item in response.json()["nodes"] if item["name"] == "legacy.node"
    )
    assert node["properties"]["description"] == "legacy 仍可编辑"


# ============================================================================
# ⑪ 跨租户与归属（1 条）
# ============================================================================


def test_cross_tenant_graph_read_is_404(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient, api_client, api_admin, world: World
) -> None:
    payload = _project(versioned, versioned.v1, fake_neo4j)
    _install_client_for_tenant(fake_neo4j, versioned.tenant_id)
    other = world.tenant_b
    headers = _auth_headers(api_client, _auth_for_tenant(other, api_client))
    response = api_client.get(f"/api/rules/graph/{payload['graph_id']}", headers=headers)
    assert response.status_code == 404


# ============================================================================
# ⑫ C5 止血有牙齿（2 条）
# ============================================================================


def test_real_neo4j_is_forbidden_by_default() -> None:
    """证据⑥：默认档下"真写 Neo4j 的测试"会被 ``_forbidden`` 拦住。"""

    from app.neo4j_client import get_neo4j_client
    from neo4j_fakes import RealNeo4jForbidden

    with pytest.raises(RealNeo4jForbidden):
        get_neo4j_client()
    with pytest.raises(RealNeo4jForbidden):
        FakeDriverAttempt()


def FakeDriverAttempt():  # noqa: N802 - 故意用类调用形式模拟"新建真客户端"
    from app.neo4j_client import Neo4jClient

    return Neo4jClient()


@pytest.mark.neo4j
def test_l3_real_neo4j_roundtrip_is_namespaced() -> None:
    """L3：真 Neo4j 上的写-读-删闭环（默认跳过；``--neo4j`` 才跑）。

    写库前必须过命名空间闸门：只允许 ``graph_test_`` / ``rule_set_version_test:`` 前缀，
    否则拒绝执行——防止再往开发图里掺数据（R5 的第二次事故防线）。
    """

    graph_id = f"graph_test_{uuid.uuid4().hex}"
    tenant_id = uuid.uuid4()
    require_neo4j_test_namespace(graph_id)
    from app.neo4j_client import Neo4jClient

    client = Neo4jClient()
    try:
        client.write_rule_graph(
            graph_id,
            tenant_id,
            [{"name": "l3.node", "type": "Field", "attributes": {}}],
            [],
        )
        data = client.get_graph_data(graph_id, tenant_id)
        assert [node["name"] for node in data["nodes"]] == ["l3.node"]
    finally:
        client.clear_graph(graph_id, tenant_id)


def test_neo4j_test_namespace_gate_rejects_production_graph_ids() -> None:
    """L3 闸门本身有牙齿：非测试前缀的 graph_id 一律拒绝（防止再写开发图）。"""

    require_neo4j_test_namespace("graph_test_ok", "rule_set_version_test:ok")
    for bad in ("graph_20261121010101_abcdef", "rule_set_version:x:y:p1"):
        with pytest.raises(AssertionError):
            require_neo4j_test_namespace(bad)


def test_assignment_guard_rejects_unknown_graph_id() -> None:
    """守卫是 fail-closed：未知格式的 graph_id 也拒绝（白名单语义）。"""

    assert assert_graph_writable("graph_anything") == "graph_anything"
    with pytest.raises(GraphReadOnlyError):
        assert_graph_writable("g1")
    with pytest.raises(GraphReadOnlyError):
        assert_graph_writable(f"{V2_GRAPH_ID_PREFIX}xxx")
    assert (
        assert_graph_writable(f"{V2_GRAPH_ID_PREFIX}xxx", allow_v2_write=True)
        == f"{V2_GRAPH_ID_PREFIX}xxx"
    )


# ============================================================================
# ⑬ 清理语义：规则集删除扩到 V2（D2）与 prune 硬约束（Q6 / E8 登记）
# ============================================================================


def test_purge_rule_set_graphs_clears_legacy_and_version_graphs(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient
) -> None:
    """D2：``DELETE /api/rule-sets/{id}`` 必须同时清 legacy 快照图与 V2 版本图。

    V2 图没有快照行 ⇒ 只清 ``rule_snapshots.graph_id`` 会让它们**永久孤儿**
    （正是开发库 39 个孤儿 V2 图的成因）。
    """

    from app.models import RuleSnapshot

    legacy_graph_id = f"graph_test_{uuid.uuid4().hex}"
    with session_for(versioned.tenant_id) as db:
        db.add(
            RuleSnapshot(
                tenant_id=versioned.tenant_id,
                rule_set_id=versioned.rule_set_id,
                rule_count=0,
                rules_json=[],
                graph_id=legacy_graph_id,
                node_count=1,
                edge_count=0,
                operator="e32",
            )
        )
        db.commit()
    fake_neo4j.write_rule_graph(
        legacy_graph_id,
        versioned.tenant_id,
        [{"name": "legacy.purge", "type": "Field", "attributes": {}}],
        [],
    )
    version_graphs = [
        _project(versioned, version_id, fake_neo4j)["graph_id"]
        for version_id in versioned.versions
    ]
    with session_for(versioned.tenant_id) as db:
        cleanup = vgs.purge_rule_set_graphs(
            db,
            tenant_id=versioned.tenant_id,
            rule_set_id=versioned.rule_set_id,
            client=fake_neo4j,
        )
    assert cleanup["legacy_graphs"] >= 1
    assert cleanup["version_graphs"] == 3
    assert cleanup["graphs_cleared"] == cleanup["graphs_total"]
    for graph_id in [legacy_graph_id, *version_graphs]:
        assert fake_neo4j.get_graph_data(graph_id, versioned.tenant_id)["node_count"] == 0


def test_prune_projections_keeps_all_by_default_and_never_drops_published(
    versioned: VersionedWorld, fake_neo4j: FakeNeo4jClient
) -> None:
    """Q6：默认 ``keep_all=True`` ⇒ 零候选；显式回收也**永不动** published 与最近 N 版。"""

    for version_id in versioned.versions:
        _project(versioned, version_id, fake_neo4j)
    with session_for(versioned.tenant_id) as db:
        default_report = vgs.prune_projections(
            db, tenant_id=versioned.tenant_id, rule_set_id=versioned.rule_set_id
        )
        assert default_report["keep_all"] is True
        assert default_report["candidates"] == []
        assert default_report["total_rows"] == 3

        report = vgs.prune_projections(
            db,
            tenant_id=versioned.tenant_id,
            rule_set_id=versioned.rule_set_id,
            keep_all=False,
            keep_last=3,
            dry_run=True,
        )
        published = db.execute(
            select(RuleSetVersion).where(
                RuleSetVersion.tenant_id == versioned.tenant_id,
                RuleSetVersion.rule_set_id == versioned.rule_set_id,
                RuleSetVersion.status == "published",
            )
        ).scalars().first()
    assert report["protected_versions"] >= 3
    candidates = {item["version_id"] for item in report["candidates"]}
    assert str(published.id) not in candidates
    assert str(versioned.v3) not in candidates  # 最近 1 版（keep_last=3 ⇒ 最近 3 版全保）
    assert report["deleted"] == 0


# ============================================================================
# 端点夹具（module 级：真 TestClient + 真 Postgres；Neo4j 全部走假客户端）
# ============================================================================


@dataclass(frozen=True)
class ApiAuth:
    session_token: str
    csrf_token: str
    user_id: uuid.UUID
    tenant_id: uuid.UUID
    email: str


def _auth_for_tenant(tenant_id: uuid.UUID, api_client) -> ApiAuth:
    return _make_api_auth(tenant_id, "tenant_admin", f"e32-{uuid.uuid4().hex[:6]}@example.com")


def _install_client_for_tenant(client: FakeNeo4jClient, tenant_id: uuid.UUID) -> None:
    """把 ``app.*`` 里所有 ``get_neo4j_client`` 绑定指向假客户端。

    ``api_client`` 是 module 级夹具（早于每用例的 autouse 止血夹具建立），因此这里
    显式覆盖；``Neo4jClient.__init__`` 仍被 C5 的会话级闸门挡着（真客户端建不出来）。
    """

    import app.neo4j_client as neo4j_mod

    neo4j_mod._global_driver = None
    for name, module in list(sys.modules.items()):
        if name != "app" and not name.startswith("app."):
            continue
        if getattr(module, "get_neo4j_client", None) is not None:
            module.get_neo4j_client = lambda: client  # type: ignore[assignment]


def _auth_headers(client, auth: ApiAuth) -> dict[str, str]:
    client.cookies.clear()
    client.cookies.set("docgraph_session", auth.session_token)
    return {"X-CSRF-Token": auth.csrf_token}


def _make_api_auth(tenant_id: uuid.UUID, role: str, email: str) -> ApiAuth:
    from datetime import datetime, timedelta

    from app.auth.security import hash_password, new_token
    from app.auth.session_tokens import session_token_hash
    from app.models import AuthSession, TenantMembership, UserAccount

    with SessionLocal() as db:
        suffix = uuid.uuid4().int % 100_000_000
        user = UserAccount(
            name=f"e32-{role}",
            email_normalized=email,
            phone_e164=f"+86139{suffix:08d}",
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
        return ApiAuth(
            session_token=raw_session,
            csrf_token=raw_csrf,
            user_id=user.id,
            tenant_id=tenant_id,
            email=email,
        )


@pytest.fixture(scope="module")
def api_client(versioned: VersionedWorld):
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:
        yield client


@pytest.fixture(scope="module")
def api_admin(versioned: VersionedWorld) -> ApiAuth:
    return _make_api_auth(
        versioned.tenant_id, "tenant_admin", f"e32-admin-{uuid.uuid4().hex[:6]}@example.com"
    )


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
    raise SystemExit(pytest.main([__file__, "-q"]))
