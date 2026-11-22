# -*- coding: utf-8 -*-
"""Task E3.1 / C3：执行计划投影器测试（零 DB / 零真实 Neo4j / 零 LLM）。

覆盖（实施计划 §6）：

1. **通用层形状**：边类型只用 7 个通用名、``:RuleEntity`` 单标签 + ``type`` 属性、
   原语作为**数据属性**、每条边带非空 ``rule_id``；
2. **白名单回归**（Q6b 的隐藏炸弹）：7 个通用类型必须在
   ``neo4j_client._ALLOWED_REL_TYPES`` 内，且用**假驱动**跑真 ``write_rule_graph`` 证明
   通用类型不会被静默降级成 ``COMPARE_TO``；
3. **兼容层**：``layer="compat"``、身份注入（编译器留 ``None`` 占位）、
   ``tolerance_params`` 是 JSON 字符串、属性已与 ``_sanitize_props`` 同口径；
4. **确定性 / 幂等**：同输入同 ``projection_hash``、计划顺序无关、假客户端重复写入后
   图谱终态逐字段相同；
5. ``graph_id_for_version`` 确定性且含版本；语义 / 不可执行计划不产兼容边。

运行：``backend/.venv/bin/python -m pytest tests/test_rule_graph_projector.py -q``
（纯用例，无 DB 依赖；不提供独立脚本入口，理由同 ``tests/test_rule_projection.py``。）
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

TEST_DIR = Path(__file__).resolve().parent
REPO_ROOT = TEST_DIR.parent
BACKEND_DIR = REPO_ROOT / "backend"
RULE_IR_DIR = TEST_DIR / "rule_ir"
GOLDEN_DIR = TEST_DIR / "golden"
for _candidate in (str(RULE_IR_DIR), str(GOLDEN_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

import rule_ir_world as irw  # noqa: E402

from app.neo4j_client import _ALLOWED_REL_TYPES, Neo4jClient  # noqa: E402
from app.services import rule_execution_compiler as comp  # noqa: E402
from app.services import rule_graph_projector as proj  # noqa: E402

#: legacy 兼容层的节点类型（旧写入侧产出；``_convert_*`` 逐字一致）。
LEGACY_NODE_TYPES = frozenset({"Field", "CheckRoot", "RequiredDoc", "StampRequirement"})

GRAPH_ID = proj.graph_id_for_version("11111111-2222-3333-4444-555555555555")
TENANT = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


# ============================================================================
# 夹具：假 Neo4j 驱动（记录 Cypher 与参数，模拟 MERGE 幂等）
# ============================================================================


class _FakeResult:
    """可迭代的结果替身（真驱动返回可迭代 Result，``[r.data() for r in result]``）。"""

    def __init__(self) -> None:
        self._records: list[dict] = []

    def __iter__(self):
        return iter(self._records)

    def data(self) -> list[dict]:
        return self._records


class _FakeTx:
    def __init__(self, sink: list[tuple[str, dict]]) -> None:
        self.sink = sink

    def run(self, query: str, **params) -> _FakeResult:
        self.sink.append((query, params))
        return _FakeResult()


class _FakeSession:
    def __init__(self, sink: list[tuple[str, dict]]) -> None:
        self.sink = sink

    def __enter__(self) -> "_FakeSession":
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def execute_write(self, fn):
        return fn(_FakeTx(self.sink))

    def run(self, query: str, **params) -> _FakeResult:
        self.sink.append((query, params))
        return _FakeResult()


class FakeDriver:
    """最小 Neo4j 驱动替身：只记录 (query, params)，不联网。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def session(self) -> _FakeSession:
        return _FakeSession(self.calls)

    # ---- 断言辅助 ----

    def rel_types(self) -> list[str]:
        out: list[str] = []
        for query, _params in self.calls:
            if "MERGE (a)-[r:" in query:
                out.append(query.split("MERGE (a)-[r:", 1)[1].split()[0])
        return out

    def edge_attributes(self) -> list[dict]:
        return [
            params["attrs"]
            for query, params in self.calls
            if "MERGE (a)-[r:" in query
        ]


def fake_client() -> tuple[Neo4jClient, FakeDriver]:
    client = Neo4jClient.__new__(Neo4jClient)
    driver = FakeDriver()
    client._driver = driver  # noqa: SLF001 - 假驱动注入（不建连接）
    return client, driver


def apply_projection(client: Neo4jClient, projection: proj.GraphProjection) -> None:
    entities, relationships = projection.as_write_payload()
    # E3.2 / Q8：V2 图写入必须**显式**声明（`assert_graph_writable` 的白名单只放
    # `graph_` 前缀的 legacy 图）。投影是 V2 的合法写者 ⇒ 这里传 True，语义与
    # `project_version_post_commit(allow_v2_write=True)` 一致。
    client.write_rule_graph(
        GRAPH_ID, TENANT, entities, relationships, allow_v2_write=True
    )


def graph_state(projection: proj.GraphProjection) -> tuple[dict, dict]:
    """投影的"图谱终态"（与写入侧 MERGE 键同口径）。"""

    nodes: dict[str, dict] = {}
    for node in projection.nodes:
        bucket = nodes.setdefault(node.name, {"type": node.type, "attributes": {}})
        bucket["attributes"].update(node.attributes)
    edges: dict[tuple[str, str, str, str], dict] = {}
    for edge in projection.edges:
        key = (edge.source, edge.type, edge.target, str(edge.attributes.get("rule_id") or ""))
        edges.setdefault(key, {}).update(edge.attributes)
    return nodes, edges


def golden_entries() -> list[proj.PlanRef]:
    return [
        proj.plan_ref_from_plan(str(atomic["atomic_id"]), comp.compile_execution_plan(atomic))
        for atomic in irw.golden_atomic_asts()
    ]


@pytest.fixture
def golden_projection() -> proj.GraphProjection:
    return proj.project_plan_set(
        graph_id=GRAPH_ID, tenant_id=TENANT, entries=golden_entries()
    )


# ============================================================================
# ① graph_id 与通用层形状
# ============================================================================


def test_graph_id_is_deterministic_and_contains_version() -> None:
    version_id = "11111111-2222-3333-4444-555555555555"
    first = proj.graph_id_for_version(version_id)
    second = proj.graph_id_for_version(version_id)
    assert first == second
    assert version_id in first
    assert proj.graph_id_for_version(version_id, content_hash="ab" * 32) != first
    assert proj.graph_id_for_version(version_id, content_hash="ab" * 32).endswith("ab" * 8)
    # 不同版本必然不同图（E3.2：图谱由版本唯一确定）
    assert proj.graph_id_for_version("other-version") != first


def test_generic_layer_uses_only_the_seven_generic_types(golden_projection) -> None:
    generic = [
        edge for edge in golden_projection.edges if edge.attributes.get("layer") == proj.LAYER_PLAN
    ]
    assert generic
    assert {edge.type for edge in generic} <= set(proj.GENERIC_REL_TYPES)
    assert len(proj.GENERIC_REL_TYPES) == 7
    assert golden_projection.plan_count == 20
    assert golden_projection.rule_count == 20
    for edge in golden_projection.edges:
        assert edge.attributes.get("rule_id"), (edge.source, edge.type)


def test_primitives_are_data_attributes_not_relation_types(golden_projection) -> None:
    plan_nodes = [node for node in golden_projection.nodes if node.type == "PlanNode"]
    assert plan_nodes
    for node in plan_nodes:
        assert node.attributes.get("primitive") in comp.EXECUTION_PRIMITIVES
    assert not (set(proj.GENERIC_REL_TYPES) & set(comp.EXECUTION_PRIMITIVES))


def test_single_label_and_type_attribute(golden_projection) -> None:
    """Q6：单一 ``:RuleEntity`` 标签 + ``type`` 属性（节点载荷里只有 type，没有 label）。"""

    entities, _relationships = golden_projection.as_write_payload()
    for entity in entities:
        assert set(entity) == {"name", "type", "attributes"}
        assert entity["type"] in set(proj.PROJECTION_NODE_TYPES) | LEGACY_NODE_TYPES
        assert "label" not in entity["attributes"]


def test_field_nodes_are_shared_with_the_compat_layer(golden_projection) -> None:
    """字段节点名与旧链路一致 ⇒ 两层共用同一节点（E3.4 的节点覆盖才可比）。"""

    names = [node.name for node in golden_projection.nodes]
    assert len(names) == len(set(names))  # 合并后无重名
    field_names = {node.name for node in golden_projection.nodes if node.type == "Field"}
    compat_targets = {
        edge.target
        for edge in golden_projection.edges
        if edge.attributes.get("layer") == proj.LAYER_COMPAT
    }
    assert compat_targets & field_names


def test_every_plan_has_rule_and_plan_nodes(golden_projection) -> None:
    names = {node.name for node in golden_projection.nodes}
    for atomic in irw.golden_atomic_asts():
        rule_id = str(atomic["atomic_id"])
        assert f"{proj.RULE_NODE_PREFIX}{rule_id}" in names
        assert f"{proj.PLAN_NODE_PREFIX}{rule_id}" in names


# ============================================================================
# ② 白名单回归（Q6b：不扩 = 静默降级成 COMPARE_TO）
# ============================================================================


def test_neo4j_whitelist_contains_the_seven_generic_types() -> None:
    assert set(proj.GENERIC_REL_TYPES) <= set(_ALLOWED_REL_TYPES)
    assert len(_ALLOWED_REL_TYPES) == len(set(_ALLOWED_REL_TYPES)) == 15
    for legacy_type in comp.LEGACY_REL_TYPES:
        assert legacy_type in _ALLOWED_REL_TYPES


def test_write_rule_graph_does_not_downgrade_generic_types(golden_projection) -> None:
    client, driver = fake_client()
    apply_projection(client, golden_projection)
    written = set(driver.rel_types())
    assert written <= set(_ALLOWED_REL_TYPES)
    assert written <= set(proj.GENERIC_REL_TYPES) | set(comp.LEGACY_REL_TYPES)
    # 关键回归：通用层类型**没有**被降级成 COMPARE_TO
    assert "HAS_SUBJECT" in written and "COMPILES_TO" in written
    assert driver.rel_types().count("COMPARE_TO") == sum(
        1 for edge in golden_projection.edges if edge.type == "COMPARE_TO"
    )


def test_write_rule_graph_payload_is_already_sanitized(golden_projection) -> None:
    """投影产物与 ``Neo4jClient._sanitize_props`` 同口径（属性里没有嵌套结构）。"""

    entities, relationships = golden_projection.as_write_payload()
    for entity in entities:
        assert Neo4jClient._sanitize_props(entity["attributes"]) == entity["attributes"]
    for rel in relationships:
        assert Neo4jClient._sanitize_props(rel["attributes"]) == rel["attributes"]


# ============================================================================
# ③ 兼容层
# ============================================================================


def test_compat_edges_are_marked_and_identity_is_injected(golden_projection) -> None:
    compat = [
        edge for edge in golden_projection.edges if edge.attributes.get("layer") == proj.LAYER_COMPAT
    ]
    assert compat
    for edge in compat:
        assert edge.type in comp.LEGACY_REL_TYPES
        assert edge.attributes["rule_id"] not in (None, "")
        assert edge.attributes["rule_id"] in golden_projection.rule_ids


def test_compat_node_attributes_get_rule_id_instead_of_placeholder(golden_projection) -> None:
    compat_edges = [
        edge for edge in golden_projection.edges if edge.attributes.get("layer") == proj.LAYER_COMPAT
    ]
    endpoints = {(edge.source, edge.attributes["rule_id"]) for edge in compat_edges} | {
        (edge.target, edge.attributes["rule_id"]) for edge in compat_edges
    }
    by_name = {node.name: node for node in golden_projection.nodes}
    referenced: dict[str, set[str]] = {}
    for name, rule_id in endpoints:
        referenced.setdefault(name, set()).add(rule_id)
    for name, rule_ids in referenced.items():
        node = by_name[name]
        if "rule_id" in node.attributes:
            # 字段节点被多条规则共享（MERGE by name）⇒ 最终只保留一个 rule_id，
            # 但必须是引用它的规则之一（旧写入侧同口径）。
            assert node.attributes["rule_id"] in rule_ids


def test_compat_tolerance_params_are_json_strings_and_parseable(golden_projection) -> None:
    from app.services.graph_review_service import _props_dict

    compat = [
        edge for edge in golden_projection.edges if edge.attributes.get("layer") == proj.LAYER_COMPAT
    ]
    seen = 0
    for edge in compat:
        params = edge.attributes.get("tolerance_params")
        if params is None:
            continue
        assert isinstance(params, str)
        parsed = _props_dict(params)
        assert isinstance(parsed, dict) and parsed
        seen += 1
    assert seen >= 1
    # 条件 / 例外同样以 JSON 字符串落库
    for edge in compat:
        for key in ("condition", "exceptions"):
            value = edge.attributes.get(key)
            if value is not None:
                assert isinstance(value, str), key
                json.loads(value)


def test_semantic_plan_produces_no_compat_edges_but_keeps_generic_layer() -> None:
    asts = {atomic["atomic_id"]: atomic for atomic in irw.golden_atomic_asts()}
    ref = proj.plan_ref_from_plan(
        "atomic.edge.ambiguous", comp.compile_execution_plan(asts["atomic.edge.ambiguous"])
    )
    projection = proj.project_plan_set(graph_id=GRAPH_ID, tenant_id=TENANT, entries=[ref])
    assert projection.compat_edge_count == 0
    assert projection.generic_edge_count >= 3  # COMPILES_TO + HAS_CHILD + HAS_SUBJECT
    assert projection.rule_count == 1


def test_non_executable_plan_still_projects_its_generic_shell() -> None:
    plan = comp.compile_execution_plan({"obligation": "compare"})
    assert plan.status == "non_executable"
    ref = proj.plan_ref_from_plan("rule.broken", plan)
    projection = proj.project_plan_set(graph_id=GRAPH_ID, tenant_id=TENANT, entries=[ref])
    assert projection.compat_edge_count == 0
    assert [node.name for node in projection.nodes if node.type == "ExecutionPlan"] == [
        f"{proj.PLAN_NODE_PREFIX}rule.broken"
    ]
    plan_node = next(node for node in projection.nodes if node.type == "ExecutionPlan")
    assert plan_node.attributes["status"] == "non_executable"


def test_plan_ref_from_row_reads_db_row_shape() -> None:
    plan = comp.compile_execution_plan(irw.golden_atomic_asts()[0])
    row = {**plan.as_row(), "rule_key": "rule.alpha", "content_hash": "0" * 64}
    ref = proj.plan_ref_from_row("rule.alpha", row)
    assert ref.rule_id == "rule.alpha"
    assert ref.plan_hash == plan.plan_hash
    assert ref.status == plan.status
    assert ref.planner == plan.planner
    assert ref.plan["plan_schema_version"] == comp.PLAN_SCHEMA_VERSION


# ============================================================================
# ④ 确定性 / 幂等
# ============================================================================


def test_projection_is_deterministic_and_order_insensitive() -> None:
    entries = golden_entries()
    first = proj.project_plan_set(graph_id=GRAPH_ID, tenant_id=TENANT, entries=entries)
    second = proj.project_plan_set(graph_id=GRAPH_ID, tenant_id=TENANT, entries=list(entries))
    shuffled = proj.project_plan_set(
        graph_id=GRAPH_ID, tenant_id=TENANT, entries=list(reversed(entries))
    )
    assert proj.projection_hash(first) == proj.projection_hash(second)
    assert proj.projection_hash(first) == proj.projection_hash(shuffled)
    assert graph_state(first) == graph_state(shuffled)
    assert first.warnings == ()


def test_repeated_write_reaches_the_same_graph_state(golden_projection) -> None:
    client, driver = fake_client()
    apply_projection(client, golden_projection)
    first_calls = len(driver.calls)
    apply_projection(client, golden_projection)
    assert len(driver.calls) == first_calls * 2  # 写入是 MERGE，重复写同一批载荷
    # 与写入侧 MERGE 幂等键同口径：(起点, 类型, 终点, rule_id) 的载荷逐字段相同
    seen: dict[tuple[str, str, str, str], dict] = {}
    for query, params in driver.calls:
        if "MERGE (a)-[r:" not in query:
            continue
        rel_type = query.split("MERGE (a)-[r:", 1)[1].split()[0]
        key = (str(params["src"]), rel_type, str(params["tgt"]), str(params["attrs"].get("rule_id")))
        seen.setdefault(key, params["attrs"])
        assert seen[key] == params["attrs"]
    assert seen
    assert driver.edge_attributes()


def test_projection_hash_changes_when_plan_changes(golden_projection) -> None:
    asts = irw.golden_atomic_asts()
    changed = comp.compile_execution_plan(
        {**asts[0], "operator": "ge", "obligation": "compare"}
    )
    assert changed.plan_hash != comp.compile_execution_plan(asts[0]).plan_hash
    entries = [proj.plan_ref_from_plan("alpha", changed)]
    projection = proj.project_plan_set(graph_id=GRAPH_ID, tenant_id=TENANT, entries=entries)
    assert proj.projection_hash(projection) != proj.projection_hash(golden_projection)


def test_golden_projection_has_no_stamp_or_required_edges_documented_gap(
    golden_projection: proj.GraphProjection,
) -> None:
    """E3.1 审查登记：黄金集投影里 ``MUST_STAMP`` / ``REQUIRED`` 边数为 **0**。

    "用**值域**替代 ``check_category``"在**词表**上成立（:data:`comp.SIGNATURE_VALUE_TYPE`
    是 MUST_STAMP 的唯一判据），但**没有恢复**原 ``基础判断 → MUST_STAMP`` 的语义：
    今天的 AST 语料里没有任何生产者会把对象侧判成 ``signature``，也没有 ``require``
    义务的候选人把 ``REQUIRED`` 边产出来。因此本用例**如实钉住现状**（0 条），
    而不是假装覆盖——E8.2 的数据迁移（legacy ``基础判断`` ⇒ ``value_type=signature``）
    落地后本断言应当被**改成非零**并升级为覆盖门禁。
    """

    counts: dict[str, int] = {}
    for edge in golden_projection.edges:
        counts[edge.type] = counts.get(edge.type, 0) + 1
    assert counts.get(comp.LEGACY_REL_STAMP, 0) == 0
    assert counts.get(comp.LEGACY_REL_REQUIRED, 0) == 0
    assert counts.get(comp.LEGACY_REL_COMPARE, 0) >= 1
    assert counts.get(comp.LEGACY_REL_EXIST, 0) >= 1


# ============================================================================
# ⑤ C6：post-commit 影子投影（**事务外**、失败只告警）
# ============================================================================


class RecordingClient:
    """最小写入客户端替身：只记录调用参数（不联网、不依赖 neo4j 驱动）。"""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[dict] = []
        self.fail = fail

    def write_rule_graph(
        self, *, graph_id, tenant_id, entities, relationships, allow_v2_write=False
    ) -> None:
        if self.fail:
            raise RuntimeError("neo4j 不可达（模拟）")
        self.calls.append(
            {
                "graph_id": graph_id,
                "tenant_id": tenant_id,
                "entities": entities,
                "relationships": relationships,
                "allow_v2_write": bool(allow_v2_write),
            }
        )


def test_post_commit_projection_writes_the_computed_graph_id() -> None:
    version_id = "11111111-2222-3333-4444-555555555555"
    client = RecordingClient()
    outcome = proj.project_version_post_commit(
        version_id=version_id,
        tenant_id=TENANT,
        entries=golden_entries(),
        client=client,
        content_hash="ab" * 32,
    )
    assert outcome.status == "projected" and outcome.ok
    expected_graph_id = proj.graph_id_for_version(version_id, content_hash="ab" * 32)
    assert outcome.graph_id == expected_graph_id
    assert outcome.plan_count == 20
    assert outcome.compat_edge_count >= 1
    assert len(client.calls) == 1
    call = client.calls[0]
    assert call["graph_id"] == expected_graph_id and call["tenant_id"] == TENANT
    assert call["entities"] and call["relationships"]
    # 重复调用命中同一个图（MERGE 幂等；投影器不需要落库任何图身份）
    again = proj.project_version_post_commit(
        version_id=version_id,
        tenant_id=TENANT,
        entries=list(reversed(golden_entries())),
        client=client,
        content_hash="ab" * 32,
    )
    assert again.status == "projected"
    assert again.projection_hash == outcome.projection_hash
    assert len(client.calls) == 2
    assert client.calls[0] == client.calls[1]


def test_post_commit_projection_skips_without_plans_and_never_calls_client() -> None:
    client = RecordingClient()
    outcome = proj.project_version_post_commit(
        version_id="v-empty", tenant_id=TENANT, entries=[], client=client
    )
    assert outcome.status == "skipped" and outcome.reason_code == "no_plans"
    assert outcome.ok
    assert client.calls == []
    assert proj.SHADOW_STATUSES == ("projected", "skipped", "failed")


def test_post_commit_projection_failure_only_warns() -> None:
    """外部 I/O 失败**绝不冒泡**：只返回 failed（E3.2 的 reconcile 负责收敛）。"""

    client = RecordingClient(fail=True)
    outcome = proj.project_version_post_commit(
        version_id="v-fail", tenant_id=TENANT, entries=golden_entries(), client=client
    )
    assert outcome.status == "failed" and not outcome.ok
    assert outcome.reason_code == "RuntimeError"
    assert "neo4j 不可达" in (outcome.error or "")
    assert outcome.projection_hash == ""
    assert outcome.graph_id == proj.graph_id_for_version("v-fail")
    assert client.calls == []
