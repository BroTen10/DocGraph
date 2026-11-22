# -*- coding: utf-8 -*-
"""测试用 Neo4j 替身与"真库闸门"（Task E3.2 / C5，R5 裁决）。

**为什么必须有这个模块**：E3.1 的端点测试用真 ``TestClient(app)`` 打真发布路由，
``conftest.py`` 又没有 Neo4j 桩，于是每次跑测试都往**开发 Neo4j** 写一个版本图——
两次跑测留下 **39 个 ``rule_set_version:…`` 孤儿图 / 734 个 ``:RuleEntity``**
（与"独立脚本误连开发库 ``doc_review`` 执行 DROP SCHEMA"是同一类事故，只是没毁数据）。

本模块提供三件事：

1. :func:`forbid_real_neo4j` —— autouse 级别的止血：把 ``app.*`` 里所有
   ``get_neo4j_client`` 绑定换成"抛错"的桩，并把 ``Neo4jClient.__init__`` 也堵上，
   默认**不可能**建立真连接（除非用例显式打 ``@pytest.mark.neo4j``）。
2. :class:`FakeNeo4jClient` —— 有状态的内存假客户端：镜像真客户端的 **MERGE 幂等键**
   （节点 ``(name, graph_id, tenant_id)``；关系 ``(起点, 类型, 终点, rule_id)``），
   载荷构造**直接复用** ``app.neo4j_client`` 的 ``node_write_payload`` /
   ``edge_write_payload`` / ``edge_merge_key``，防止假客户端与真客户端语义漂移。
   它还记录全部调用（``calls``），供"零调用"这类断言使用。
3. :func:`require_neo4j_test_namespace` —— L3（真 Neo4j）用例写库前的命名空间闸门：
   ``graph_id`` 必须带测试前缀，否则拒绝执行（防止再往开发图里掺数据）。

本文件不匹配 ``pytest.ini`` 的 ``python_files``，不会被收集为测试。
"""

from __future__ import annotations

import json
import sys
import uuid
from typing import Any, Final

__all__ = [
    "FakeNeo4jClient",
    "NEO4J_TEST_GRAPH_PREFIXES",
    "RealNeo4jForbidden",
    "forbid_real_neo4j",
    "require_neo4j_test_namespace",
]

#: L3 用例允许写入的 graph_id 前缀（"测试命名空间"）。
NEO4J_TEST_GRAPH_PREFIXES: Final[tuple[str, ...]] = (
    "graph_test_",
    "rule_set_version_test:",
)


class RealNeo4jForbidden(RuntimeError):
    """默认档下试图连接真实 Neo4j（R5：测试污染开发库的事故防线）。"""

    def __init__(self, detail: str = "") -> None:
        super().__init__(
            "测试默认禁止连接真实 Neo4j（R5 止血）：请用 tests/neo4j_fakes.FakeNeo4jClient，"
            "或给用例加 @pytest.mark.neo4j 并用 --neo4j 显式开启。"
            + (f" [{detail}]" if detail else "")
        )


def forbid_real_neo4j(monkeypatch) -> None:
    """把真 Neo4j 的所有入口换成抛错桩（``app.*`` 模块级绑定 + 构造函数）。"""

    import app.neo4j_client as neo4j_mod

    def _forbidden(*args: Any, **kwargs: Any):
        raise RealNeo4jForbidden()

    monkeypatch.setattr(neo4j_mod.Neo4jClient, "__init__", _forbidden)
    # 直接 import 了 ``get_neo4j_client`` 的模块（module-level 绑定）也必须被替换：
    # 只补 ``app.neo4j_client`` 会漏掉 ``graph_builder_service`` / ``routers.graph`` 这类。
    for name, module in list(sys.modules.items()):
        if name != "app" and not name.startswith("app."):
            continue
        if getattr(module, "get_neo4j_client", None) is not None:
            monkeypatch.setattr(module, "get_neo4j_client", _forbidden, raising=False)


def require_neo4j_test_namespace(*graph_ids: str) -> None:
    """L3 用例写库前的闸门：graph_id 必须带测试前缀（否则直接失败，不"尽力而为"）。"""

    bad = [str(gid) for gid in graph_ids if not str(gid).startswith(NEO4J_TEST_GRAPH_PREFIXES)]
    if bad:
        raise AssertionError(
            "L3（真 Neo4j）用例只能写测试命名空间（前缀 "
            f"{NEO4J_TEST_GRAPH_PREFIXES}）；被拒绝的 graph_id: {bad}"
        )


def _json_prop(value: Any) -> Any:
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False)
    return value


class FakeNeo4jClient:
    """内存假 Neo4j 客户端（有状态、可断言调用、可按租户隔离）。

    - 不联网、不依赖 neo4j 驱动；``calls`` 记录每次公开方法调用；
    - MERGE 语义与真客户端**同键**（见模块 docstring），因此"重复写入幂等""同
      graph_id 跨租户隔离""删多余项"这些行为可以在纯内存里被真实验证；
    - ``fail_writes=True`` 时写方法抛错（模拟 Neo4j 不可达 / 投影失败路径）。
    """

    def __init__(self, *, fail_writes: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        #: ``{graph_id: {"nodes": {(tenant, name): row}, "edges": {(tenant, key): row}}}``
        self.graphs: dict[str, dict[str, dict[Any, dict[str, Any]]]] = {}
        self.fail_writes = bool(fail_writes)

    # ---------------------------------------------------------------- 内部
    def _bucket(self, graph_id: str) -> dict[str, dict[Any, dict[str, Any]]]:
        return self.graphs.setdefault(graph_id, {"nodes": {}, "edges": {}})

    def _record(self, op: str, **payload: Any) -> None:
        self.calls.append({"op": op, **payload})

    def _guard_write(self) -> None:
        if self.fail_writes:
            raise RuntimeError("neo4j 不可达（假客户端注入的失败）")

    @staticmethod
    def _short(graph_id: str) -> str:
        return graph_id if len(graph_id) <= 48 else f"{graph_id[:45]}…"

    # ---------------------------------------------------------------- 写
    def write_rule_graph(
        self,
        graph_id: str,
        tenant_id: Any = None,
        entities: list[dict] | None = None,
        relationships: list[dict] | None = None,
        *,
        allow_v2_write: bool = False,
    ) -> dict:
        from app.neo4j_client import (
            _ALLOWED_REL_TYPES,
            assert_graph_writable,
            edge_merge_key,
            edge_write_payload,
            node_write_payload,
        )

        assert_graph_writable(graph_id, allow_v2_write=allow_v2_write)
        self._guard_write()
        tenant = str(tenant_id)
        self._record(
            "write_rule_graph",
            graph_id=graph_id,
            tenant_id=tenant,
            entities=len(entities or []),
            relationships=len(relationships or []),
        )
        bucket = self._bucket(graph_id)
        for ent in entities or []:
            payload = node_write_payload(ent, graph_id=graph_id, tenant_id=tenant)
            row = bucket["nodes"].setdefault(
                (tenant, payload["name"]),
                {"name": payload["name"], "type": payload["type"], "properties": {}},
            )
            row["type"] = payload["type"]
            # 真客户端是 ``SET n += $attrs``（null 值在 Neo4j 里等于"不设置/删除属性"）
            for key, value in payload["attrs"].items():
                if value is None:
                    row["properties"].pop(key, None)
                else:
                    row["properties"][key] = _json_prop(value)
            row["properties"]["graph_id"] = graph_id
            row["properties"]["tenant_id"] = tenant
            row["properties"]["name"] = payload["name"]
        for rel in relationships or []:
            payload = edge_write_payload(rel, graph_id=graph_id, tenant_id=tenant)
            rel_type = payload["type"]
            if rel_type not in _ALLOWED_REL_TYPES:
                rel_type = "COMPARE_TO"
            payload = {**payload, "type": rel_type}
            key = (tenant, *edge_merge_key(payload))
            row = bucket["edges"].setdefault(
                key,
                {
                    "source": payload["source"],
                    "target": payload["target"],
                    "type": rel_type,
                    "properties": {},
                },
            )
            for name, value in payload["attrs"].items():
                if value is None:
                    row["properties"].pop(name, None)
                else:
                    row["properties"][name] = _json_prop(value)
            row["properties"]["graph_id"] = graph_id
            row["properties"]["tenant_id"] = tenant
        return {"nodes": len(entities or []), "relationships": len(relationships or [])}

    def clear_graph(
        self, graph_id: str, tenant_id: Any, *, allow_v2_write: bool = False
    ) -> int:
        from app.neo4j_client import assert_graph_writable

        assert_graph_writable(graph_id, allow_v2_write=allow_v2_write)
        self._guard_write()
        tenant = str(tenant_id)
        self._record("clear_graph", graph_id=graph_id, tenant_id=tenant)
        bucket = self._bucket(graph_id)
        bucket["nodes"] = {
            key: row for key, row in bucket["nodes"].items() if key[0] != tenant
        }
        bucket["edges"] = {
            key: row for key, row in bucket["edges"].items() if key[0] != tenant
        }
        return len(
            [1 for key in bucket["nodes"] if key[0] == tenant]
        )

    def clear_all_rule_graphs(self) -> int:
        self._guard_write()
        self._record("clear_all_rule_graphs")
        self.graphs.clear()
        return 0

    def update_node_properties(
        self,
        graph_id: str,
        tenant_id: Any,
        node_name: str,
        properties: dict,
        *,
        allow_v2_write: bool = False,
    ) -> None:
        from app.neo4j_client import assert_graph_writable

        assert_graph_writable(graph_id, allow_v2_write=allow_v2_write)
        self._guard_write()
        tenant = str(tenant_id)
        self._record(
            "update_node_properties",
            graph_id=graph_id,
            tenant_id=tenant,
            node_name=node_name,
            properties=dict(properties),
        )
        row = self._bucket(graph_id)["nodes"].get((tenant, node_name))
        if row is None:
            return
        for key, value in properties.items():
            if key in ("name", "graph_id", "tenant_id", "source", "target", "type", "id"):
                continue
            if value is None:
                row["properties"].pop(key, None)
            else:
                row["properties"][key] = _json_prop(value)

    def update_edge_properties(
        self,
        graph_id: str,
        tenant_id: Any,
        source: str,
        target: str,
        properties: dict,
        *,
        allow_v2_write: bool = False,
    ) -> None:
        from app.neo4j_client import assert_graph_writable

        assert_graph_writable(graph_id, allow_v2_write=allow_v2_write)
        self._guard_write()
        tenant = str(tenant_id)
        self._record(
            "update_edge_properties",
            graph_id=graph_id,
            tenant_id=tenant,
            source=source,
            target=target,
            properties=dict(properties),
        )
        for key, row in self._bucket(graph_id)["edges"].items():
            if key[0] != tenant or row["source"] != source or row["target"] != target:
                continue
            for name, value in properties.items():
                if name in ("name", "graph_id", "tenant_id", "source", "target", "type", "id"):
                    continue
                if value is None:
                    row["properties"].pop(name, None)
                else:
                    row["properties"][name] = _json_prop(value)

    def delete_node(
        self,
        graph_id: str,
        tenant_id: Any,
        node_name: str,
        *,
        allow_v2_write: bool = False,
    ) -> None:
        from app.neo4j_client import assert_graph_writable

        assert_graph_writable(graph_id, allow_v2_write=allow_v2_write)
        self._guard_write()
        tenant = str(tenant_id)
        self._record(
            "delete_node", graph_id=graph_id, tenant_id=tenant, node_name=node_name
        )
        bucket = self._bucket(graph_id)
        bucket["nodes"].pop((tenant, node_name), None)
        bucket["edges"] = {
            key: row
            for key, row in bucket["edges"].items()
            if not (
                key[0] == tenant
                and (row["source"] == node_name or row["target"] == node_name)
            )
        }

    def delete_edge(
        self,
        graph_id: str,
        tenant_id: Any,
        source: str,
        target: str,
        *,
        allow_v2_write: bool = False,
    ) -> None:
        from app.neo4j_client import assert_graph_writable

        assert_graph_writable(graph_id, allow_v2_write=allow_v2_write)
        self._guard_write()
        tenant = str(tenant_id)
        self._record(
            "delete_edge", graph_id=graph_id, tenant_id=tenant, source=source, target=target
        )
        bucket = self._bucket(graph_id)
        bucket["edges"] = {
            key: row
            for key, row in bucket["edges"].items()
            if not (
                key[0] == tenant
                and row["source"] == source
                and row["target"] == target
            )
        }

    def delete_relationship(
        self,
        graph_id: str,
        tenant_id: Any,
        source: str,
        target: str,
        *,
        rel_type: str | None = None,
        rule_id: str | None = None,
        allow_v2_write: bool = False,
    ) -> int:
        from app.neo4j_client import assert_graph_writable

        assert_graph_writable(graph_id, allow_v2_write=allow_v2_write)
        self._guard_write()
        tenant = str(tenant_id)
        self._record(
            "delete_relationship",
            graph_id=graph_id,
            tenant_id=tenant,
            source=source,
            target=target,
            rel_type=rel_type,
            rule_id=rule_id,
        )
        bucket = self._bucket(graph_id)
        removed = 0
        keep: dict[Any, dict[str, Any]] = {}
        for key, row in bucket["edges"].items():
            matched = (
                key[0] == tenant
                and row["source"] == source
                and row["target"] == target
                and (rel_type is None or row["type"] == rel_type)
                and (rule_id is None or str(row["properties"].get("rule_id") or "") == str(rule_id))
            )
            if matched:
                removed += 1
            else:
                keep[key] = row
        bucket["edges"] = keep
        return removed

    def remove_nodes_by_rule_id(
        self,
        graph_id: str,
        tenant_id: Any,
        rule_id: str,
        *,
        allow_v2_write: bool = False,
    ) -> int:
        from app.neo4j_client import assert_graph_writable

        assert_graph_writable(graph_id, allow_v2_write=allow_v2_write)
        self._guard_write()
        tenant = str(tenant_id)
        self._record(
            "remove_nodes_by_rule_id",
            graph_id=graph_id,
            tenant_id=tenant,
            rule_id=rule_id,
        )
        bucket = self._bucket(graph_id)
        victims = {
            name
            for (ten, name), row in bucket["nodes"].items()
            if ten == tenant and str(row["properties"].get("rule_id") or "") == str(rule_id)
        }
        for name in victims:
            bucket["nodes"].pop((tenant, name), None)
        bucket["edges"] = {
            key: row
            for key, row in bucket["edges"].items()
            if not (
                key[0] == tenant
                and str(row["properties"].get("rule_id") or "") == str(rule_id)
            )
        }
        return len(victims)

    def create_legacy_node(
        self, graph_id: str, name: str, *, node_type: str = "Field", tenant_id: Any = None
    ) -> None:
        """模拟"历史遗留、尚无 tenant_id"的节点（真客户端里由裸 Cypher ``CREATE`` 产生）。"""

        self._guard_write()
        self._record(
            "create_legacy_node", graph_id=graph_id, node_name=name, tenant_id=str(tenant_id)
        )
        row = {"name": name, "type": node_type, "properties": {"graph_id": graph_id}}
        self._bucket(graph_id)["nodes"][(str(tenant_id) if tenant_id else "", name)] = row

    def backfill_graph_tenant(self, graph_id: str, tenant_id: Any) -> dict[str, int]:
        from app.neo4j_client import assert_graph_writable

        assert_graph_writable(graph_id)
        self._guard_write()
        tenant = str(tenant_id)
        self._record("backfill_graph_tenant", graph_id=graph_id, tenant_id=tenant)
        bucket = self._bucket(graph_id)
        moved_nodes = 0
        for (owner, name), row in list(bucket["nodes"].items()):
            if owner == "":
                bucket["nodes"].pop((owner, name))
                row["properties"]["tenant_id"] = tenant
                bucket["nodes"][(tenant, name)] = row
                moved_nodes += 1
        return {"nodes": moved_nodes, "relationships": 0}

    def list_unowned_graph_ids(self) -> list[str]:
        self._record("list_unowned_graph_ids")
        out: set[str] = set()
        for graph_id, bucket in self.graphs.items():
            if any(key[0] == "" for key in bucket["nodes"]):
                out.add(graph_id)
        return sorted(out)

    # ---------------------------------------------------------------- 读
    def get_graph_data(self, graph_id: str, tenant_id: Any) -> dict:
        tenant = str(tenant_id)
        self._record("get_graph_data", graph_id=graph_id, tenant_id=tenant)
        bucket = self._bucket(graph_id)
        nodes = [
            {
                "id": f"n{index}",
                "name": row["name"],
                "type": row["type"],
                "properties": dict(row["properties"]),
            }
            for index, (key, row) in enumerate(sorted(bucket["nodes"].items()))
            if key[0] == tenant
        ]
        edges = [
            {
                "id": f"r{index}",
                "source": row["source"],
                "target": row["target"],
                "type": row["type"],
                "properties": dict(row["properties"]),
            }
            for index, (key, row) in enumerate(sorted(bucket["edges"].items(), key=str))
            if key[0] == tenant
        ]
        return {
            "graph_id": graph_id,
            "nodes": nodes,
            "edges": edges,
            "node_count": len(nodes),
            "edge_count": len(edges),
        }

    def _relationships_of_type(self, graph_id: str, tenant_id: Any, rel_type: str) -> list[dict]:
        tenant = str(tenant_id)
        bucket = self._bucket(graph_id)
        out: list[dict] = []
        for key, row in sorted(bucket["edges"].items(), key=str):
            if key[0] != tenant or row["type"] != rel_type:
                continue
            source_row = bucket["nodes"].get((tenant, row["source"]), {})
            target_row = bucket["nodes"].get((tenant, row["target"]), {})
            out.append(
                {
                    "source": row["source"],
                    "target": row["target"],
                    "source_type": source_row.get("type"),
                    "target_type": target_row.get("type"),
                    "rel_props": dict(row["properties"]),
                    "source_props": dict(source_row.get("properties") or {}),
                    "target_props": dict(target_row.get("properties") or {}),
                }
            )
        return out

    def get_required_docs(self, graph_id: str, tenant_id: Any) -> list[dict]:
        self._record("get_required_docs", graph_id=graph_id, tenant_id=str(tenant_id))
        return self._relationships_of_type(graph_id, tenant_id, "REQUIRED")

    def get_stamp_requirements(self, graph_id: str, tenant_id: Any) -> list[dict]:
        self._record("get_stamp_requirements", graph_id=graph_id, tenant_id=str(tenant_id))
        return self._relationships_of_type(graph_id, tenant_id, "MUST_STAMP")

    def get_exist_requirements(self, graph_id: str, tenant_id: Any) -> list[dict]:
        self._record("get_exist_requirements", graph_id=graph_id, tenant_id=str(tenant_id))
        return self._relationships_of_type(graph_id, tenant_id, "MUST_EXIST")

    def get_compare_relationships(self, graph_id: str, tenant_id: Any) -> list[dict]:
        self._record("get_compare_relationships", graph_id=graph_id, tenant_id=str(tenant_id))
        return self._relationships_of_type(graph_id, tenant_id, "COMPARE_TO")

    def get_ontology(self, graph_id: str, tenant_id: Any) -> dict:
        data = self.get_graph_data(graph_id, tenant_id)
        doc_types = [
            {"name": node["name"], "props": node["properties"], "fields": []}
            for node in data["nodes"]
            if node["type"] == "DocumentType"
        ]
        rules = [
            {"name": node["name"], "props": node["properties"]}
            for node in data["nodes"]
            if node["type"] == "Rule"
        ]
        return {
            "graph_id": graph_id,
            "doc_types": doc_types,
            "check_intents": [],
            "rules": rules,
        }

    def close(self) -> None:  # pragma: no cover - 与真客户端同形
        return None


def make_fake_client() -> FakeNeo4jClient:  # pragma: no cover - 便捷入口
    return FakeNeo4jClient()


def fake_uuid() -> str:  # pragma: no cover - 便捷入口
    return str(uuid.uuid4())
