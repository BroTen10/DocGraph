"""Neo4j 客户端封装。

单例驱动、参数化查询；graph_id 隔离不同规则集版本，写操作走事务，
只读查询先过 cypher_guard 校验。
"""

from __future__ import annotations

import logging
import threading
import json
import uuid
from typing import Any, Final, Optional

from neo4j import Driver, GraphDatabase, ManagedTransaction

from .config import settings
from .utils.cypher_guard import is_safe_query, validate_cypher_params

logger = logging.getLogger(__name__)

_global_driver: Optional["Neo4jClient"] = None
_global_lock = threading.Lock()

_RESERVED_GRAPH_IDENTITY_PROPERTIES = frozenset(
    {"name", "graph_id", "tenant_id", "source", "target", "type", "id"}
)

#: 版本化图谱（V2）的 graph_id 前缀：``rule_set_version:<uuid>[:<hash16>][:p<projector>]``。
V2_GRAPH_ID_PREFIX: Final[str] = "rule_set_version:"

#: 允许"匿名写入"（不显式声明意图）的 legacy graph_id 前缀白名单。
#:
#: Q8 裁决：写方法统一过 :func:`assert_graph_writable`，白名单**只**放 legacy 图
#: （``graph_{时间戳}_{hex6}`` 与测试用的 ``graph_test_*``）。V2 图只允许**投影 / reconcile**
#: 显式传 ``allow_v2_write=True`` 写入——这样"人工编辑入口偷偷改版本图"在机器层就不可能，
#: 而不用靠每个调用点自觉。
LEGACY_GRAPH_ID_PREFIXES: Final[tuple[str, ...]] = ("graph_",)


class GraphReadOnlyError(RuntimeError):
    """试图写入 V2 版本图（只有投影 / reconcile 可以写）。

    ``code`` 直接作为 API 403 的机读原因码（``v2_graph_readonly``），``hint`` 指向
    "修改必须回到 Finding / Resolution / 新版本"这条闭环路径。
    """

    code: Final[str] = "v2_graph_readonly"

    def __init__(self, graph_id: Any, *, operation: str = "") -> None:
        self.graph_id = str(graph_id or "")
        self.operation = operation
        self.hint = (
            "版本化图谱（V2）是 RuleSetVersion 的派生视图，只能由投影或 "
            "POST /api/rule-set-versions/{id}/graph/reconcile 重放；"
            "规则修改请走 Finding / Resolution / 新版本发布。"
        )
        super().__init__(
            f"版本化图谱只读（{self.code}）：{operation or 'write'} 拒绝作用于 {self.graph_id!r}"
        )

    def as_detail(self) -> dict[str, Any]:
        return {
            "error": self.code,
            "graph_id": self.graph_id,
            "hint": self.hint,
        }


def assert_graph_writable(graph_id: Any, *, allow_v2_write: bool = False) -> str:
    """写前闸门：legacy 图放行；V2 版本图只有 ``allow_v2_write=True`` 放行。

    **fail-closed**：既不是 legacy 前缀、也不是 V2 前缀的 graph_id 同样拒绝——未知格式
    的图身份不允许被"顺手写一下"，否则白名单形同虚设。
    """

    text = str(graph_id or "")
    if not text:
        raise GraphReadOnlyError(graph_id, operation="empty graph_id")
    if text.startswith(LEGACY_GRAPH_ID_PREFIXES):
        return text
    if text.startswith(V2_GRAPH_ID_PREFIX) and allow_v2_write:
        return text
    raise GraphReadOnlyError(graph_id)


# ============================================================================
# 写入载荷（真客户端与测试假客户端**共用**同一构造，防止两侧漂移）
# ============================================================================


def node_write_payload(
    entry: dict, *, graph_id: str, tenant_id: uuid.UUID | str
) -> dict[str, Any]:
    """节点实体 → MERGE 载荷（``{name, type, attrs}``；身份属性写进 ``attrs``）。"""

    tenant = str(tenant_id)
    attrs = dict(entry.get("attributes", {}) or {})
    attrs = {**attrs, "graph_id": graph_id, "tenant_id": tenant, "name": entry["name"]}
    return {
        "name": entry["name"],
        "type": entry.get("type", "Field"),
        "attrs": {
            key: value
            for key, value in attrs.items()
            if key not in ("name", "graph_id", "tenant_id")
        },
    }


def edge_write_payload(
    rel: dict, *, graph_id: str, tenant_id: uuid.UUID | str
) -> dict[str, Any]:
    """关系 → MERGE 载荷（``{source, target, type, attrs, rule_id}``）。"""

    tenant = str(tenant_id)
    attrs = dict(rel.get("attributes", {}) or {})
    attrs = {**attrs, "graph_id": graph_id, "tenant_id": tenant}
    rel_type = rel.get("type", "COMPARE_TO")
    rule_id = attrs.get("rule_id")
    return {
        "source": rel["source"],
        "target": rel["target"],
        "type": rel_type,
        "attrs": attrs,
        "rule_id": rule_id,
    }


def edge_merge_key(payload: dict[str, Any]) -> tuple[str, str, str, str]:
    """关系幂等键：``(起点, 类型, 终点, rule_id)``（与 ``write_rule_graph`` 的 MERGE 同口径）。"""

    return (
        str(payload["source"]),
        str(payload["type"]),
        str(payload["target"]),
        str(payload.get("rule_id") or ""),
    )

#: 允许写入的图谱关系类型（写入前白名单校验，防注入）。
#:
#: - 4 个 legacy 执行层类型：``COMPARE_TO`` / ``REQUIRED`` / ``MUST_STAMP`` / ``MUST_EXIST``
#:   （旧消费者按类型发查询，**逐字**不能改）；
#: - 4 个 legacy 本体层类型：``APPLIES_TO`` / ``CHECKS`` / ``INVOLVES`` / ``HAS_FIELD``；
#: - 7 个通用层类型（E3.1 / C3，Q6b）：``COMPILES_TO`` / ``HAS_SUBJECT`` / ``HAS_OBJECT`` /
#:   ``HAS_CONDITION`` / ``HAS_EXCEPTION`` / ``REQUIRES_EVIDENCE`` / ``HAS_CHILD``。
#:
#: **为什么必须一起扩**（Q6b 的隐藏炸弹）：未知类型会被下面的分支**静默降级成
#: ``COMPARE_TO``**——通用层的 ``HAS_SUBJECT`` 变字段比对会直接污染旧消费者。
_ALLOWED_REL_TYPES: tuple[str, ...] = (
    "COMPARE_TO",
    "REQUIRED",
    "MUST_STAMP",
    "MUST_EXIST",  # P3：存在性/齐备要求（签字、盖章、必备材料）
    "APPLIES_TO",
    "CHECKS",
    "INVOLVES",
    "HAS_FIELD",
    # E3.1（Q6b）：计划通用层 7 型（E3.2 的版本化图谱与 E3.4 的对比都用它们）
    "COMPILES_TO",
    "HAS_SUBJECT",
    "HAS_OBJECT",
    "HAS_CONDITION",
    "HAS_EXCEPTION",
    "REQUIRES_EVIDENCE",
    "HAS_CHILD",
)


class Neo4jClient:
    """Neo4j 连接池管理与查询执行。"""

    def __init__(
        self,
        uri: Optional[str] = None,
        auth: Optional[tuple[str, str]] = None,
    ) -> None:
        self.uri = uri or settings.neo4j_uri
        self.auth = auth or settings.neo4j_auth
        # Q9 缓解：影子投影/读侧回退都不能被"连不上时按分钟等"拖死，连接超时显式传入
        # （Neo4j 驱动默认 30s，测试与影子路径上表现为"每次发布卡 30 秒"）。
        self._driver: Driver = GraphDatabase.driver(
            self.uri,
            auth=self.auth,
            connection_timeout=float(settings.neo4j_connection_timeout),
        )
        # 启动时验证连接
        try:
            self._driver.verify_connectivity()
            logger.info("Neo4j 连接成功: %s", self.uri)
        except Exception as e:  # pragma: no cover
            logger.error("Neo4j 连接失败: %s", e)
            raise

    @property
    def driver(self) -> Driver:
        return self._driver

    def close(self) -> None:
        try:
            self._driver.close()
        except Exception:  # pragma: no cover
            logger.debug("关闭 Neo4j 驱动时出错", exc_info=True)

    # ---------- 通用查询 ----------
    def execute_read(self, query: str, params: Optional[dict] = None) -> list[dict]:
        """执行只读查询。对写操作关键字做防护。"""
        safe, reason = is_safe_query(query)
        if not safe:
            raise ValueError(f"拒绝执行非只读查询: {reason}")
        params = params or {}
        valid, err = validate_cypher_params(params)
        if not valid:
            raise ValueError(f"Cypher 参数校验失败: {err}")
        with self._driver.session() as session:
            result = session.run(query, **params)
            return [r.data() for r in result]

    def execute_write(
        self,
        query: str,
        params: Optional[dict] = None,
        check_string_values: bool = True,
    ) -> list[dict]:
        """执行写查询（CREATE/MERGE/DELETE/SET）。

        check_string_values=False 用于业务内容（规则文本/描述）写入图谱属性：
        查询全部参数化，值内容不构成注入，宽松校验避免误伤合法业务数据。

        **能力边界（E3.2 审查登记，必读）**：本方法是**公开、无 graph_id 闸门**的
        Cypher 出口——它不做 ``assert_graph_writable``，也不解析 ``graph_id``。
        因此 Q8 的"V2 图只读在机器层不可能"**只对受闸的高层方法成立**
        （``write_rule_graph`` / ``update_*`` / ``delete_*`` / ``remove_nodes_by_rule_id`` /
        ``clear_graph`` / ``backfill_graph_tenant``）。生产代码不得用本方法改图；
        它的既有用途是启动期维护与测试夹具。
        """
        params = params or {}
        valid, err = validate_cypher_params(params, check_string_values=check_string_values)
        if not valid:
            raise ValueError(f"Cypher 参数校验失败: {err}")

        def _tx_fn(tx: ManagedTransaction) -> list[dict]:
            result = tx.run(query, **params)
            return [r.data() for r in result]

        with self._driver.session() as session:
            return session.execute_write(_tx_fn)

    # ---------- 规则图谱专用 ----------
    @staticmethod
    def _sanitize_props(props: dict) -> dict:
        """Neo4j 属性仅支持标量/数组：嵌套 dict/list 序列化为 JSON 字符串。
        （批次 8 验收暴露：tolerance_params/condition/exceptions 等嵌套结构直接写入会报
        'Property values can only be of primitive types'，读取侧在 graph_review_service 反序列化。）
        """
        out: dict = {}
        for k, v in props.items():
            if isinstance(v, (dict, list)):
                out[k] = json.dumps(v, ensure_ascii=False)
            else:
                out[k] = v
        return out

    def clear_graph(
        self,
        graph_id: str,
        tenant_id: uuid.UUID | str,
        *,
        allow_v2_write: bool = False,
    ) -> int:
        """清除指定租户和 graph_id 的所有节点与关系。返回剩余节点数。

        ``allow_v2_write=True`` 只给"规则集整体删除"这类**所有权范围内的清理**
        （D2 裁决：V2 图必须一并清，否则永久孤儿）；图谱编辑入口拿不到。
        """
        assert_graph_writable(graph_id, allow_v2_write=allow_v2_write)
        tenant = str(tenant_id)
        # 先删关系再删节点
        self.execute_write(
            "MATCH (n) WHERE n.graph_id = $graph_id AND n.tenant_id = $tenant_id "
            "DETACH DELETE n",
            {"graph_id": graph_id, "tenant_id": tenant},
        )
        # 统计当前剩余（应为 0）
        records = self.execute_read(
            "MATCH (n) WHERE n.graph_id = $graph_id "
            "AND n.tenant_id = $tenant_id RETURN count(n) AS cnt",
            {"graph_id": graph_id, "tenant_id": tenant},
        )
        return records[0]["cnt"] if records else 0

    def clear_all_rule_graphs(self) -> int:
        """清除所有规则图谱节点（跨 graph_id）。用于数据库重置时与 Postgres 同步。返回剩余节点数（应为 0）。

        **豁免说明**（Q8 白名单的唯一例外）：本方法按定义跨全部 graph_id（含 V2），
        因此无法用 ``assert_graph_writable`` 做单图判定；它的调用点只有
        ``database.init_db`` 的 ``DB_RESET_ON_STARTUP=true`` 分支，而那之前已有
        "库名不以 ``_test`` 结尾一律拒绝"的硬闸门（D3 裁决：保留）。
        """
        self.execute_write("MATCH (n:RuleEntity) DETACH DELETE n")
        records = self.execute_read("MATCH (n:RuleEntity) RETURN count(n) AS cnt")
        return records[0]["cnt"] if records else 0

    def write_rule_graph(
        self,
        graph_id: str,
        tenant_id: uuid.UUID | str,
        entities: list[dict],
        relationships: list[dict],
        *,
        allow_v2_write: bool = False,
    ) -> dict:
        """幂等写入规则图谱（MERGE）。

        entities: [{"name": "代理协议.协议方", "type": "Field", "attributes": {...}}]
        relationships: [{"source": "...", "target": "...", "type": "COMPARE_TO|REQUIRED|MUST_STAMP",
                         "attributes": {"operator": "等于", "tolerance": 0, "rule_id": "R001"}}]

        ``allow_v2_write``：只有 E3.2 的投影 / reconcile 传 True（V2 图只读的机器保证）。
        """
        assert_graph_writable(graph_id, allow_v2_write=allow_v2_write)
        tenant = str(tenant_id)
        # 写节点（载荷构造与测试假客户端共用 node_write_payload，防两侧语义漂移）
        for ent in entities:
            payload = node_write_payload(ent, graph_id=graph_id, tenant_id=tenant)
            attrs = payload["attrs"]
            self.execute_write(
                "MERGE (n:RuleEntity {name: $name, graph_id: $graph_id, tenant_id: $tenant_id}) "
                "SET n.type = $type, n += $attrs",
                {
                    "name": payload["name"],
                    "graph_id": graph_id,
                    "tenant_id": tenant,
                    "type": payload["type"],
                    "attrs": self._sanitize_props(attrs),
                },
                check_string_values=False,
            )
        # 写关系（尊重 rel.type，不再硬编码 COMPARE_TO）
        # 白名单是模块级常量 ``_ALLOWED_REL_TYPES``（legacy 8 型 + E3.1 通用 7 型）
        for rel in relationships:
            payload = edge_write_payload(rel, graph_id=graph_id, tenant_id=tenant)
            attrs = payload["attrs"]
            rel_type = payload["type"]
            # 白名单校验，防止注入。未知类型不再静默改成 COMPARE_TO（那会把
            # "存在性要求"变成"字段比对"），而是记警告后降级，日志可追。
            if rel_type not in _ALLOWED_REL_TYPES:
                logger.warning(
                    "图谱关系类型 %s 不在白名单，已降级为 COMPARE_TO（rule_id=%s）",
                    rel_type, attrs.get("rule_id"),
                )
                rel_type = "COMPARE_TO"
            # 带 rule_id 的关系按 (起点, 类型, 终点, rule_id) 幂等：不同规则即使
            # 引用同一字段对（如 物流/承运人 与 代收方（C/O）都归一为 代收方），
            # 也各自保留一条边，避免 MERGE 把多条规则折叠成一条。
            if payload.get("rule_id"):
                cypher = (
                    "MATCH (a:RuleEntity {name: $src, graph_id: $graph_id, tenant_id: $tenant_id}), "
                    "(b:RuleEntity {name: $tgt, graph_id: $graph_id, tenant_id: $tenant_id}) "
                    f"MERGE (a)-[r:{rel_type} {{rule_id: $rule_id}}]->(b) "
                    "SET r += $attrs"
                )
            else:
                cypher = (
                    "MATCH (a:RuleEntity {name: $src, graph_id: $graph_id, tenant_id: $tenant_id}), "
                    "(b:RuleEntity {name: $tgt, graph_id: $graph_id, tenant_id: $tenant_id}) "
                    f"MERGE (a)-[r:{rel_type}]->(b) "
                    "SET r += $attrs"
                )
            self.execute_write(
                cypher,
                {
                    "src": payload["source"],
                    "tgt": payload["target"],
                    "graph_id": graph_id,
                    "tenant_id": tenant,
                    "rule_id": payload.get("rule_id"),
                    "attrs": self._sanitize_props(attrs),
                },
                check_string_values=False,
            )
        return {"nodes": len(entities), "relationships": len(relationships)}

    def get_ontology(self, graph_id: str, tenant_id: uuid.UUID | str) -> dict:
        """查询图谱本体层（批次 10 Phase D）：
        文档类型（含 HAS_FIELD 字段清单）、检查意图（含关联规则数）、规则清单。
        """
        params = {"graph_id": graph_id, "tenant_id": str(tenant_id)}
        doc_types = self.execute_read(
            "MATCH (n:RuleEntity {graph_id: $graph_id, tenant_id: $tenant_id, type: 'DocumentType'}) "
            "OPTIONAL MATCH (n)-[h:HAS_FIELD]->"
            "(f:RuleEntity {graph_id: $graph_id, tenant_id: $tenant_id, type: 'Field'}) "
            "WHERE h.tenant_id = $tenant_id "
            "RETURN n.name AS name, properties(n) AS props, collect(DISTINCT f.name) AS fields",
            params,
        )
        check_intents = self.execute_read(
            "MATCH (n:RuleEntity {graph_id: $graph_id, tenant_id: $tenant_id, type: 'CheckIntent'}) "
            "OPTIONAL MATCH (n)<-[c:CHECKS]-"
            "(r:RuleEntity {graph_id: $graph_id, tenant_id: $tenant_id, type: 'Rule'}) "
            "WHERE c.tenant_id = $tenant_id "
            "RETURN n.name AS name, properties(n) AS props, count(DISTINCT r.name) AS rule_count",
            params,
        )
        rules = self.execute_read(
            "MATCH (n:RuleEntity {graph_id: $graph_id, tenant_id: $tenant_id, type: 'Rule'}) "
            "RETURN n.name AS name, properties(n) AS props",
            params,
        )
        return {
            "graph_id": graph_id,
            "doc_types": doc_types,
            "check_intents": check_intents,
            "rules": rules,
        }

    # ---------- 图谱驱动审查查询 ----------

    def get_required_docs(
        self, graph_id: str, tenant_id: uuid.UUID | str
    ) -> list[dict]:
        """查所有齐套性要求（REQUIRED 关系）。

        返回: [{"doc_type": "委托出口确认单", "rule_id": "R001", "rule_text": "...", ...}]
        """
        records = self.execute_read(
            "MATCH (a:RuleEntity)-[r:REQUIRED]->(b:RuleEntity) "
            "WHERE a.graph_id = $graph_id AND b.graph_id = $graph_id "
            "AND a.tenant_id = $tenant_id AND b.tenant_id = $tenant_id "
            "AND r.tenant_id = $tenant_id "
            "RETURN a.name AS source, b.name AS target, "
            "a.type AS source_type, b.type AS target_type, "
            "properties(r) AS rel_props, properties(a) AS source_props, "
            "properties(b) AS target_props",
            {"graph_id": graph_id, "tenant_id": str(tenant_id)},
        )
        return records

    def get_stamp_requirements(
        self, graph_id: str, tenant_id: uuid.UUID | str
    ) -> list[dict]:
        """查所有印章要求（MUST_STAMP 关系）。

        返回: [{"source": "代理协议", "rule_id": "R001", ...}]
        """
        records = self.execute_read(
            "MATCH (a:RuleEntity)-[r:MUST_STAMP]->(b:RuleEntity) "
            "WHERE a.graph_id = $graph_id AND b.graph_id = $graph_id "
            "AND a.tenant_id = $tenant_id AND b.tenant_id = $tenant_id "
            "AND r.tenant_id = $tenant_id "
            "RETURN a.name AS source, b.name AS target, "
            "a.type AS source_type, b.type AS target_type, "
            "properties(r) AS rel_props, properties(a) AS source_props, "
            "properties(b) AS target_props",
            {"graph_id": graph_id, "tenant_id": str(tenant_id)},
        )
        return records

    def get_exist_requirements(
        self, graph_id: str, tenant_id: uuid.UUID | str
    ) -> list[dict]:
        """查所有存在性/齐备要求（MUST_EXIST 关系，P3）。

        返回: [{"source": "存在性检查", "target": "报销单.部门负责人签字",
               "rel_props": {"rule_id": "R0016", "must": "signed", "condition": {...}}, ...}]
        """
        records = self.execute_read(
            "MATCH (a:RuleEntity)-[r:MUST_EXIST]->(b:RuleEntity) "
            "WHERE a.graph_id = $graph_id AND b.graph_id = $graph_id "
            "AND a.tenant_id = $tenant_id AND b.tenant_id = $tenant_id "
            "AND r.tenant_id = $tenant_id "
            "RETURN a.name AS source, b.name AS target, "
            "a.type AS source_type, b.type AS target_type, "
            "properties(r) AS rel_props, properties(a) AS source_props, "
            "properties(b) AS target_props",
            {"graph_id": graph_id, "tenant_id": str(tenant_id)},
        )
        return records

    def get_compare_relationships(
        self, graph_id: str, tenant_id: uuid.UUID | str
    ) -> list[dict]:
        """查所有字段比对要求（COMPARE_TO 关系）。

        返回: [{"source": "代理协议.协议方", "target": "委托单.委托方",
               "operator": "等于", "tolerance": 0, "rule_id": "R001", ...}]
        """
        records = self.execute_read(
            "MATCH (a:RuleEntity)-[r:COMPARE_TO]->(b:RuleEntity) "
            "WHERE a.graph_id = $graph_id AND b.graph_id = $graph_id "
            "AND a.tenant_id = $tenant_id AND b.tenant_id = $tenant_id "
            "AND r.tenant_id = $tenant_id "
            "RETURN a.name AS source, b.name AS target, "
            "a.type AS source_type, b.type AS target_type, "
            "properties(r) AS rel_props, properties(a) AS source_props, "
            "properties(b) AS target_props",
            {"graph_id": graph_id, "tenant_id": str(tenant_id)},
        )
        return records

    def get_graph_data(
        self, graph_id: str, tenant_id: uuid.UUID | str
    ) -> dict:
        """获取指定图谱的节点和边，供前端力导向图渲染。"""
        params = {"graph_id": graph_id, "tenant_id": str(tenant_id)}
        nodes = self.execute_read(
            "MATCH (n:RuleEntity) WHERE n.graph_id = $graph_id "
            "AND n.tenant_id = $tenant_id "
            "RETURN elementId(n) AS id, n.name AS name, n.type AS type, "
            "properties(n) AS properties",
            params,
        )
        edges = self.execute_read(
            "MATCH (a:RuleEntity)-[r]->(b:RuleEntity) "
            "WHERE a.graph_id = $graph_id AND b.graph_id = $graph_id "
            "AND a.tenant_id = $tenant_id AND b.tenant_id = $tenant_id "
            "AND r.tenant_id = $tenant_id "
            "RETURN elementId(r) AS id, a.name AS source, b.name AS target, "
            "type(r) AS type, properties(r) AS properties",
            params,
        )
        return {"graph_id": graph_id, "nodes": nodes, "edges": edges, "node_count": len(nodes), "edge_count": len(edges)}

    def update_node_properties(
        self,
        graph_id: str,
        tenant_id: uuid.UUID | str,
        node_name: str,
        properties: dict,
        *,
        allow_v2_write: bool = False,
    ) -> None:
        assert_graph_writable(graph_id, allow_v2_write=allow_v2_write)
        safe_properties = {
            key: value
            for key, value in properties.items()
            if key not in _RESERVED_GRAPH_IDENTITY_PROPERTIES
        }
        if not safe_properties:
            return
        self.execute_write(
            "MATCH (n:RuleEntity {name: $name, graph_id: $graph_id, tenant_id: $tenant_id}) "
            "SET n += $props",
            {
                "name": node_name,
                "graph_id": graph_id,
                "tenant_id": str(tenant_id),
                "props": self._sanitize_props(safe_properties),
            },
        )

    def update_edge_properties(
        self,
        graph_id: str,
        tenant_id: uuid.UUID | str,
        source: str,
        target: str,
        properties: dict,
        *,
        allow_v2_write: bool = False,
    ) -> None:
        assert_graph_writable(graph_id, allow_v2_write=allow_v2_write)
        safe_properties = {
            key: value
            for key, value in properties.items()
            if key not in _RESERVED_GRAPH_IDENTITY_PROPERTIES
        }
        if not safe_properties:
            return
        self.execute_write(
            "MATCH (a:RuleEntity {name: $src, graph_id: $graph_id, tenant_id: $tenant_id})"
            "-[r]->(b:RuleEntity {name: $tgt, graph_id: $graph_id, tenant_id: $tenant_id}) "
            "WHERE r.tenant_id = $tenant_id "
            "SET r += $props",
            {
                "src": source,
                "tgt": target,
                "graph_id": graph_id,
                "tenant_id": str(tenant_id),
                "props": self._sanitize_props(safe_properties),
            },
        )

    def delete_node(
        self,
        graph_id: str,
        tenant_id: uuid.UUID | str,
        node_name: str,
        *,
        allow_v2_write: bool = False,
    ) -> None:
        assert_graph_writable(graph_id, allow_v2_write=allow_v2_write)
        self.execute_write(
            "MATCH (n:RuleEntity {name: $name, graph_id: $graph_id, tenant_id: $tenant_id}) "
            "DETACH DELETE n",
            {"name": node_name, "graph_id": graph_id, "tenant_id": str(tenant_id)},
        )

    def delete_edge(
        self,
        graph_id: str,
        tenant_id: uuid.UUID | str,
        source: str,
        target: str,
        *,
        allow_v2_write: bool = False,
    ) -> None:
        assert_graph_writable(graph_id, allow_v2_write=allow_v2_write)
        self.execute_write(
            "MATCH (a:RuleEntity {name: $src, graph_id: $graph_id, tenant_id: $tenant_id})"
            "-[r]->(b:RuleEntity {name: $tgt, graph_id: $graph_id, tenant_id: $tenant_id}) "
            "WHERE r.tenant_id = $tenant_id "
            "DELETE r",
            {
                "src": source,
                "tgt": target,
                "graph_id": graph_id,
                "tenant_id": str(tenant_id),
            },
        )

    def delete_relationship(
        self,
        graph_id: str,
        tenant_id: uuid.UUID | str,
        source: str,
        target: str,
        *,
        rel_type: str | None = None,
        rule_id: str | None = None,
        allow_v2_write: bool = False,
    ) -> int:
        """按幂等键精确删除一条关系（E3.2 reconcile 清"多余边"用）。

        与 :meth:`delete_edge`（删同一对节点间的**全部**关系）不同：这里带
        ``rel_type`` / ``rule_id`` 约束，不会误伤同节点对上的兄弟关系
        （不同 rule_id 各自一条边是既有幂等键的语义）。返回删除条数。
        """

        assert_graph_writable(graph_id, allow_v2_write=allow_v2_write)
        clauses = ["r.tenant_id = $tenant_id"]
        params: dict[str, object] = {
            "src": source,
            "tgt": target,
            "graph_id": graph_id,
            "tenant_id": str(tenant_id),
        }
        if rel_type:
            clauses.append("type(r) = $rel_type")
            params["rel_type"] = rel_type
        if rule_id is not None:
            clauses.append("r.rule_id = $rule_id")
            params["rule_id"] = str(rule_id)
        # 关系类型不能参数化 ⇒ 只在 ``type(r) = $rel_type`` 里过滤（不拼 Cypher）
        rows = self.execute_write(
            "MATCH (a:RuleEntity {name: $src, graph_id: $graph_id, tenant_id: $tenant_id})"
            "-[r]->(b:RuleEntity {name: $tgt, graph_id: $graph_id, tenant_id: $tenant_id}) "
            "WHERE " + " AND ".join(clauses) + " "
            "DELETE r RETURN count(r) AS cnt",
            params,
        )
        return int(rows[0]["cnt"]) if rows else 0

    def remove_nodes_by_rule_id(
        self,
        graph_id: str,
        tenant_id: uuid.UUID | str,
        rule_id: str,
        *,
        allow_v2_write: bool = False,
    ) -> int:
        """从图谱中移除指定 rule_id 对应的所有节点和关系（**仅 legacy 维护用途**）。

        通过节点属性 rule_id 匹配（图谱构建时为每个节点/关系注入 rule_id）。
        返回删除的节点数。

        **E3.2 起是死代码（已登记）**：E2.1 的调用点（``routers/rules.py`` 规则禁用）已删除——
        规则状态不再直接改图。因此全仓**只剩注释与测试假客户端**引用它；保留是因为它是
        legacy 图的运维维护入口（且删掉它会动到"'不删旧接口'（§1.2）"这条约束）。
        V2 图默认拿不到写权（``allow_v2_write`` 只有投影 / reconcile 传）。
        """
        assert_graph_writable(graph_id, allow_v2_write=allow_v2_write)
        # 先删与该 rule_id 相关的关系
        self.execute_write(
            "MATCH (a:RuleEntity {graph_id: $graph_id, tenant_id: $tenant_id})"
            "-[r]->(b:RuleEntity {graph_id: $graph_id, tenant_id: $tenant_id}) "
            "WHERE r.rule_id = $rule_id AND r.tenant_id = $tenant_id "
            "DELETE r",
            {
                "graph_id": graph_id,
                "tenant_id": str(tenant_id),
                "rule_id": rule_id,
            },
        )
        # 再删节点
        result = self.execute_write(
            "MATCH (n:RuleEntity {graph_id: $graph_id, tenant_id: $tenant_id}) "
            "WHERE n.rule_id = $rule_id "
            "DETACH DELETE n "
            "RETURN count(n) AS cnt",
            {
                "graph_id": graph_id,
                "tenant_id": str(tenant_id),
                "rule_id": rule_id,
            },
        )
        count = result[0]["cnt"] if result else 0
        logger.info("从图谱 %s 中移除 rule_id=%s 的 %d 个节点", graph_id, rule_id, count)
        return count

    def backfill_graph_tenant(
        self,
        graph_id: str,
        tenant_id: uuid.UUID | str,
    ) -> dict[str, int]:
        """只给旧图中尚无租户属性的节点/关系补租户归属。

        维护用途（启动时按 ``rule_snapshots`` 回填 legacy 图）；V2 图由投影写入时
        必然带租户，因此这里拿不到 V2 写权是正确方向（fail-closed）。
        """
        assert_graph_writable(graph_id)
        tenant = str(tenant_id)
        conflicts = self.execute_read(
            "MATCH (n:RuleEntity {graph_id: $graph_id}) "
            "WHERE n.tenant_id IS NOT NULL AND n.tenant_id <> $tenant_id "
            "RETURN count(DISTINCT n.tenant_id) AS cnt",
            {"graph_id": graph_id, "tenant_id": tenant},
        )
        if conflicts and int(conflicts[0]["cnt"]) > 0:
            logger.warning(
                "图谱 %s 存在与快照租户冲突的节点归属，冲突租户数=%s",
                graph_id,
                conflicts[0]["cnt"],
            )
        node_rows = self.execute_write(
            "MATCH (n:RuleEntity {graph_id: $graph_id}) "
            "WHERE n.tenant_id IS NULL "
            "SET n.tenant_id = $tenant_id "
            "RETURN count(n) AS cnt",
            {"graph_id": graph_id, "tenant_id": tenant},
        )
        rel_rows = self.execute_write(
            "MATCH (a:RuleEntity)-[r]->(b:RuleEntity) "
            "WHERE a.graph_id = $graph_id AND b.graph_id = $graph_id "
            "AND r.tenant_id IS NULL "
            "SET r.tenant_id = $tenant_id "
            "RETURN count(r) AS cnt",
            {"graph_id": graph_id, "tenant_id": tenant},
        )
        return {
            "nodes": int(node_rows[0]["cnt"]) if node_rows else 0,
            "relationships": int(rel_rows[0]["cnt"]) if rel_rows else 0,
        }

    def list_unowned_graph_ids(self) -> list[str]:
        """列出仍无法映射到租户的旧图谱，仅用于启动时告警。"""
        rows = self.execute_read(
            "MATCH (n:RuleEntity) WHERE n.tenant_id IS NULL "
            "RETURN DISTINCT n.graph_id AS graph_id "
            "ORDER BY graph_id",
        )
        return [str(row["graph_id"]) for row in rows if row.get("graph_id")]


def get_neo4j_client() -> Neo4jClient:
    """全局单例 Neo4j 客户端。"""
    global _global_driver
    if _global_driver is not None:
        return _global_driver
    with _global_lock:
        if _global_driver is None:
            _global_driver = Neo4jClient()
        return _global_driver


__all__ = [
    "LEGACY_GRAPH_ID_PREFIXES",
    "V2_GRAPH_ID_PREFIX",
    "GraphReadOnlyError",
    "Neo4jClient",
    "assert_graph_writable",
    "edge_merge_key",
    "edge_write_payload",
    "get_neo4j_client",
    "node_write_payload",
]
