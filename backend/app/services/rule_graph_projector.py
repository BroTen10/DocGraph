# -*- coding: utf-8 -*-
"""执行计划 → 图谱投影的**纯投影器**（Task E3.1 / C3，Q6 裁决）。

职责边界：把一份或多份 :class:`~app.services.rule_execution_compiler.ExecutionPlan` 变成
**Neo4j 写入载荷**（节点 + 关系），分两层：

1. **通用层**（``layer="plan"``）：``:RuleEntity`` 单一标签 + ``type`` 属性，关系只用
   :data:`GENERIC_REL_TYPES` 的 7 个通用名，**执行原语作为数据属性**（节点属性
   ``primitive``），不新增 label、不为原语造关系类型。
2. **兼容层**（``layer="compat"``，Q6）：把编译器产出的 ``plan['legacy']['legacy_edges']``
   （已登记 legacy 词汇的 1:1 适配结果）原样写进**同一 graph_id**，让旧消费者（
   ``graph_builder_service`` / ``graph_review_service``）在 E8 退役前继续可用。
   不可表达的形态在编译期已标 ``legacy_expressible=false`` 且**不产旧边**——这里不补、
   不猜、不降级。

**为什么投影器是纯的**：它只做"计划 → 数据"的确定性搬运（无 DB / Neo4j / LLM / 时钟 /
随机）。同输入两次调用必须逐字节相同（``projection_hash`` 可对账），幂等性由调用方
（C6 的 post-commit 影子投影）用 ``write_rule_graph`` 的 ``MERGE`` 保证。

**命名与身份**（注入契约）：

- ``rule_id`` / ``graph_id`` / ``tenant_id`` / ``layer`` 由**投影器**注入（编译器是纯函数，
  计划里这些位置是 ``None`` 占位）；每条边都带非空 ``rule_id``（含兼容层边）。
- 字段节点复用旧链路的节点名 ``文件类型.字段名[|SUM|ANY|ALL]``，因此通用层与兼容层
  的 Field 节点**合并成同一个节点**（E3.4 的"旧图 vs 新图"节点覆盖才可比）；
  非字段实体用 ASCII 前缀（``rule:`` / ``plan:`` / ``doctype:`` / ``clause:`` / ``need:`` /
  ``literal:``）与旧链路的本体节点区分开。
- Neo4j 属性不支持嵌套结构：所有 dict / list 属性在这里就用 ``json.dumps`` 序列化成
  字符串（与 ``neo4j_client._sanitize_props`` 同口径，测试对账）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from ..rule_ir import canonical_json
from .rule_execution_compiler import ExecutionPlan

logger = logging.getLogger(__name__)

__all__ = [
    "GENERIC_REL_TYPES",
    "GRAPH_ID_HASH_CHARS",
    "GRAPH_ID_TEMPLATE",
    "LAYER_COMPAT",
    "LAYER_PLAN",
    "PROJECTOR_VERSION",
    "PROJECTION_NODE_TYPES",
    "RULE_PRIVATE_NODE_PREFIXES",
    "SHADOW_STATUSES",
    "GraphEdge",
    "GraphNode",
    "GraphProjection",
    "PlanRef",
    "ShadowProjectionOutcome",
    "digest_graph",
    "graph_id_for_version",
    "plan_ref_from_plan",
    "plan_ref_from_row",
    "projector_token",
    "project_plan_set",
    "project_version_post_commit",
    "projection_digest",
    "projection_fingerprint",
    "projection_hash",
]

#: 投影器版本（进投影产物，便于 E3.4 对账"同一版本两次构建"）。
PROJECTOR_VERSION: Final[str] = "rule_graph_projector/1"

#: 通用层关系类型（Q6：**只用**这 7 个通用名；``neo4j_client`` 白名单必须包含它们，
#: 否则未知类型会被静默降级成 ``COMPARE_TO``——那是隐藏炸弹）。
GENERIC_REL_TYPES: Final[tuple[str, ...]] = (
    "COMPILES_TO",  # 规则 → 计划
    "HAS_SUBJECT",
    "HAS_OBJECT",
    "HAS_CONDITION",
    "HAS_EXCEPTION",
    "REQUIRES_EVIDENCE",
    "HAS_CHILD",  # 计划树父子（计划 → 根 → 子节点）
)

#: 通用层节点类型（``:RuleEntity`` 单标签 + ``type`` 属性）。
PROJECTION_NODE_TYPES: Final[tuple[str, ...]] = (
    "Rule",
    "ExecutionPlan",
    "PlanNode",
    "PlanSide",
    "PlanClause",
    "EvidenceNeed",
    "Field",
    "DocType",
    "Literal",
)

#: 图层标记。
LAYER_PLAN: Final[str] = "plan"
LAYER_COMPAT: Final[str] = "compat"

#: ``graph_id`` 模板（Q6：本轮就含 ``rule_set_version_id``；可选拼内容哈希前缀）。
GRAPH_ID_TEMPLATE: Final[str] = "rule_set_version:{version_id}"
GRAPH_ID_HASH_CHARS: Final[int] = 16
#: 投影器版本后缀模板（Q2b：投影器升级 = **新图**，旧图按步骤③保留 ⇒ 零残留）。
GRAPH_ID_PROJECTOR_SUFFIX_TEMPLATE: Final[str] = ":p{projector_token}"
#: ``graph_id`` 是**路径参数**（``GET /api/rules/graph/{graph_id}``）⇒ 必须 URL 路径安全。
#: 投影器版本形如 ``rule_graph_projector/1``（带 ``/``），不归一化会让端点 404
#: （E3.2 实测踩到：``/api/rules/graph/rule_set_version:…:prule_graph_projector/1`` 被当成
#: 两段路径）。归一化只做字符替换，仍由 ``PROJECTOR_VERSION`` 唯一决定 ⇒ 确定性不变。
GRAPH_ID_UNSAFE_RE: Final[re.Pattern[str]] = re.compile(r"[^A-Za-z0-9._-]")
#: 归一化后追加的原始串哈希长度（保证"不同原始版本串 ⇒ 不同 graph_id"的单射性）。
GRAPH_ID_PROJECTOR_HASH_CHARS: Final[int] = 8

#: 非字段实体的名字前缀（ASCII；避免与旧链路本体节点名撞车）。
RULE_NODE_PREFIX: Final[str] = "rule:"
PLAN_NODE_PREFIX: Final[str] = "plan:"
DOCTYPE_NODE_PREFIX: Final[str] = "doctype:"
CLAUSE_NODE_PREFIX: Final[str] = "clause:"
NEED_NODE_PREFIX: Final[str] = "need:"
LITERAL_NODE_PREFIX: Final[str] = "literal:"

#: **规则私有**节点的名字前缀（节点名里编了 ``rule_id`` ⇒ 只被一条规则写）。
#: Q7 裁决：这些节点带全三元组（``rule_revision_id`` + ``version_id`` + schema）；
#: 其余节点（``Field`` 的 ``文件类型.字段名``、``doctype:``、兼容层 ``CheckRoot``）
#: 是**跨规则共享**节点，只带 version + schema——塞 revision 会得到"最后写入者胜"的**假精确**。
RULE_PRIVATE_NODE_PREFIXES: Final[tuple[str, ...]] = (
    RULE_NODE_PREFIX,
    PLAN_NODE_PREFIX,
    CLAUSE_NODE_PREFIX,
    NEED_NODE_PREFIX,
    LITERAL_NODE_PREFIX,
)

#: 版本三元组的属性名（Q7 逐字；E3.3 的版本固定与 E3.4 的对比都按这些键读）。
REVISION_ID_ATTR: Final[str] = "rule_revision_id"
VERSION_ID_ATTR: Final[str] = "version_id"
VERSION_SCHEMA_ATTR: Final[str] = "version_schema_version"

#: ``write_rule_graph`` 在写入时注入的身份属性（digest 两侧都必须剔除，否则永远不等）。
WRITE_INJECTED_NODE_ATTRS: Final[frozenset[str]] = frozenset(
    {"graph_id", "tenant_id", "name", "type"}
)
WRITE_INJECTED_EDGE_ATTRS: Final[frozenset[str]] = frozenset({"graph_id", "tenant_id"})

#: 计划树节点 ID 的分隔符（位置路径 ``n1.2``）。
NODE_ID_SEPARATOR: Final[str] = "#"


# ============================================================================
# 输入 / 输出结构
# ============================================================================


@dataclass(frozen=True)
class PlanRef:
    """一条规则的计划引用（``rule_id`` 是发布侧分配的身份，投影器不猜）。

    ``rule_revision_id`` 是 Q7 三元组里的 ``rule_revision_id``（发布侧从
    ``rule_set_version_items`` 取；缺省 ``None`` ⇒ 不写该属性，历史口径不被动到）。
    """

    rule_id: str
    plan: Mapping[str, Any]
    plan_hash: str = ""
    status: str = ""
    planner: str = ""
    rule_revision_id: str | None = None


def plan_ref_from_plan(
    rule_id: str, plan: ExecutionPlan, *, rule_revision_id: str | None = None
) -> PlanRef:
    """从 :class:`ExecutionPlan` 构造引用（测试与 run 侧影子投影用）。"""

    return PlanRef(
        rule_id=str(rule_id),
        plan=plan.as_dict(),
        plan_hash=plan.plan_hash,
        status=plan.status,
        planner=plan.planner,
        rule_revision_id=rule_revision_id,
    )


def plan_ref_from_row(rule_id: str, row: Mapping[str, Any]) -> PlanRef:
    """从 ``rule_execution_plans`` 行（或等价映射）构造引用（C6 用）。"""

    body = row.get("plan")
    plan = body if isinstance(body, Mapping) else {}
    revision_id = row.get("rule_revision_id")
    return PlanRef(
        rule_id=str(rule_id),
        plan=plan,
        plan_hash=str(row.get("plan_hash") or ""),
        status=str(row.get("status") or plan.get("status") or ""),
        planner=str(row.get("planner") or plan.get("planner") or ""),
        rule_revision_id=(
            str(revision_id) if revision_id not in (None, "") else None
        ),
    )


@dataclass(frozen=True)
class GraphNode:
    name: str
    type: str
    attributes: Mapping[str, Any] = field(default_factory=dict)

    def as_payload(self) -> dict[str, Any]:
        return {"name": self.name, "type": self.type, "attributes": dict(self.attributes)}


@dataclass(frozen=True)
class GraphEdge:
    source: str
    target: str
    type: str
    attributes: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GraphProjection:
    """一次投影的完整产物（确定性：同输入逐字段相同）。"""

    graph_id: str
    tenant_id: str
    nodes: tuple[GraphNode, ...]
    edges: tuple[GraphEdge, ...]
    rule_ids: tuple[str, ...]
    warnings: tuple[str, ...] = ()

    @property
    def generic_edge_count(self) -> int:
        return sum(1 for edge in self.edges if edge.attributes.get("layer") == LAYER_PLAN)

    @property
    def compat_edge_count(self) -> int:
        return sum(1 for edge in self.edges if edge.attributes.get("layer") == LAYER_COMPAT)

    @property
    def rule_count(self) -> int:
        return len(self.rule_ids)

    @property
    def plan_count(self) -> int:
        return sum(1 for node in self.nodes if node.type == "ExecutionPlan")

    def as_write_payload(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """``neo4j_client.write_rule_graph`` 的 ``(entities, relationships)`` 参数。"""

        entities = [node.as_payload() for node in self.nodes]
        relationships = [
            {
                "source": edge.source,
                "target": edge.target,
                "type": edge.type,
                "attributes": dict(edge.attributes),
            }
            for edge in self.edges
        ]
        return entities, relationships


# ============================================================================
# graph_id（Q6：纯函数、可由版本重算）
# ============================================================================


def projector_token(projector_version: Any) -> str:
    """投影器版本 → graph_id 里的**路径安全且单射**的令牌。

    两步（审查修复：只做字符替换不是单射）：

    1. 归一化：``[^A-Za-z0-9._-]`` → ``-``（``graph_id`` 是路径参数，
       ``rule_graph_projector/1`` 里的 ``/`` 会把端点拆成两段路因而 404）；
    2. 追加 ``sha256(原始串)[:8]``：``rule_graph_projector/1``、``rule_graph_projector-1``、
       ``rule_graph_projector 1`` 归一化后同形，但原始串不同 ⇒ 哈希不同 ⇒ **不同 graph_id**
       （否则两个"不同投影器版本"会撞进同一张图，退化成 Q2b 要避免的陈旧节点残留）。
    """

    raw = str(projector_version)
    normalized = GRAPH_ID_UNSAFE_RE.sub("-", raw)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:GRAPH_ID_PROJECTOR_HASH_CHARS]
    return f"{normalized}-{digest}"


def graph_id_for_version(
    rule_set_version_id: Any,
    *,
    content_hash: str | None = None,
    projector_version: str | None = None,
) -> str:
    """版本 → ``graph_id``（确定性；同版本同图，历史图不删、不设 active 指针）。

    ``content_hash`` 给定时拼内容哈希前缀（E3.2 的"包含或关联 content hash"）：
    哈希前缀是**内容**的函数，不含时间戳/uuid。

    ``projector_version``（Q2b）给定时追加 ``:p<令牌>``（见 :func:`projector_token`）：
    **投影器升级 = 新图**。为什么必须这样：``write_rule_graph`` 是 MERGE（只增不删），
    投影器升级后产物变小时旧节点会**残留**在同一个 graph_id 里；把投影器版本编进 graph_id
    后，新投影器写新图，旧图按步骤③**保留为历史**（可查询、可对账），零残留。

    **向后兼容**：``projector_version=None``（默认）时逐字节等于 E3.1 的行为。
    """

    graph_id = GRAPH_ID_TEMPLATE.format(version_id=rule_set_version_id)
    if content_hash:
        graph_id = f"{graph_id}:{str(content_hash)[:GRAPH_ID_HASH_CHARS]}"
    if projector_version:
        graph_id = (
            f"{graph_id}"
            f"{GRAPH_ID_PROJECTOR_SUFFIX_TEMPLATE.format(projector_token=projector_token(projector_version))}"
        )
    return graph_id


# ============================================================================
# Q7：版本三元组（节点两类 / 边全部）
# ============================================================================


def is_rule_private_node(node_name: Any) -> bool:
    """节点名里是否编了 ``rule_id``（⇒ 规则私有 ⇒ 可带 ``rule_revision_id``）。"""

    return str(node_name or "").startswith(RULE_PRIVATE_NODE_PREFIXES)


def _version_stamps(
    *,
    version_id: Any,
    schema_version: str | None,
    rule_revision_id: str | None = None,
) -> dict[str, str]:
    """版本三元组属性（``version_id`` 缺省 ⇒ 空表 = E3.1 原行为）。"""

    if version_id in (None, ""):
        return {}
    stamps: dict[str, str] = {VERSION_ID_ATTR: str(version_id)}
    if schema_version not in (None, ""):
        stamps[VERSION_SCHEMA_ATTR] = str(schema_version)
    if rule_revision_id not in (None, ""):
        stamps[REVISION_ID_ATTR] = str(rule_revision_id)
    return stamps


# ============================================================================
# 属性收敛（与 neo4j_client._sanitize_props 同口径）
# ============================================================================


def _json_prop(value: Any) -> Any:
    """嵌套结构 → JSON 字符串（Neo4j 属性只支持标量/数组）。"""

    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return value


def _attrs(payload: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in sorted(payload):
        value = payload[key]
        if isinstance(value, (dict, list, tuple)):
            out[key] = _json_prop(value)
        else:
            out[key] = value
    return out


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


# ============================================================================
# 单条计划的投影
# ============================================================================


def _field_node_name(side: Mapping[str, Any]) -> str | None:
    object_type = _text(side.get("object_type"))
    field_name = _text(side.get("field"))
    if object_type and field_name:
        return f"{object_type}.{field_name}"
    return None


def _node_stamps(name: str, stamps: Mapping[str, str]) -> dict[str, str]:
    """节点 → 版本属性（私有节点全三元组；共享节点去掉 ``rule_revision_id``）。"""

    if not stamps:
        return {}
    if is_rule_private_node(name):
        return dict(stamps)
    return {key: value for key, value in stamps.items() if key != REVISION_ID_ATTR}


def _side_node(
    *,
    rule_id: str,
    node_id: str,
    relation: str,
    side: Mapping[str, Any],
    stamps: Mapping[str, str] = {},
) -> tuple[GraphNode, GraphEdge]:
    """一侧（subject / object / literal）→ ``(节点, 边)``。"""

    field_name = _field_node_name(side)
    shared_attrs: dict[str, Any] = {
        "rule_id": rule_id,
        "node_id": node_id,
        "layer": LAYER_PLAN,
        "relation": relation,
    }
    if field_name is not None:
        node = GraphNode(
            name=field_name,
            type="Field",
            attributes=_attrs(
                {
                    **shared_attrs,
                    **_node_stamps(field_name, stamps),
                    "object_type": _text(side.get("object_type")),
                    "field": _text(side.get("field")),
                    "value_type": side.get("value_type"),
                    "unit": side.get("unit"),
                    "currency": side.get("currency"),
                }
            ),
        )
    elif _text(side.get("object_type")):
        doctype_name = f"{DOCTYPE_NODE_PREFIX}{_text(side.get('object_type'))}"
        node = GraphNode(
            name=doctype_name,
            type="DocType",
            attributes=_attrs(
                {
                    **shared_attrs,
                    **_node_stamps(doctype_name, stamps),
                    "object_type": _text(side.get("object_type")),
                    "value_type": side.get("value_type"),
                }
            ),
        )
    else:
        literal_name = f"{LITERAL_NODE_PREFIX}{rule_id}{NODE_ID_SEPARATOR}{node_id}"
        node = GraphNode(
            name=literal_name,
            type="Literal",
            attributes=_attrs(
                {
                    **shared_attrs,
                    **_node_stamps(literal_name, stamps),
                    "value": side.get("literal"),
                    "value_type": side.get("value_type"),
                    "unit": side.get("unit"),
                    "currency": side.get("currency"),
                }
            ),
        )
    edge = GraphEdge(
        source=f"{PLAN_NODE_PREFIX}{rule_id}{NODE_ID_SEPARATOR}{node_id}",
        target=node.name,
        type="HAS_SUBJECT" if relation == "subject" else "HAS_OBJECT",
        attributes=_attrs({**shared_attrs, **dict(stamps), "node_id": node_id}),
    )
    return node, edge


def _plan_node_entities(
    rule_id: str,
    node: Mapping[str, Any],
    *,
    parent_id: str,
    stamps: Mapping[str, str] = {},
) -> tuple[list[GraphNode], list[GraphEdge]]:
    """递归展开计划树（``HAS_CHILD`` 连接父子；节点属性承载原语与参数）。"""

    nodes: list[GraphNode] = []
    edges: list[GraphEdge] = []
    node_id = _text(node.get("node_id")) or "n?"
    name = f"{PLAN_NODE_PREFIX}{rule_id}{NODE_ID_SEPARATOR}{node_id}"
    nodes.append(
        GraphNode(
            name=name,
            type="PlanNode",
            attributes=_attrs(
                {
                    "rule_id": rule_id,
                    "node_id": node_id,
                    "layer": LAYER_PLAN,
                    **_node_stamps(name, stamps),
                    "primitive": node.get("primitive"),
                    "negate": bool(node.get("negate")),
                    "cmp": node.get("cmp"),
                    "aggregate": node.get("aggregate"),
                    "aggregate_of": node.get("aggregate_of"),
                    "selector": node.get("selector"),
                    "threshold": node.get("threshold"),
                    "unit": node.get("unit"),
                    "currency": node.get("currency"),
                    "value_type": node.get("value_type"),
                    "tolerance_ref": node.get("tolerance_ref"),
                }
            ),
        )
    )
    edges.append(
        GraphEdge(
            source=parent_id,
            target=name,
            type="HAS_CHILD",
            attributes=_attrs(
                {
                    "rule_id": rule_id,
                    "layer": LAYER_PLAN,
                    **dict(stamps),
                    "node_id": node_id,
                }
            ),
        )
    )
    args = node.get("args") if isinstance(node.get("args"), Mapping) else {}
    for relation in ("subject", "object"):
        side = args.get(relation)
        if isinstance(side, Mapping) and side:
            side_node, side_edge = _side_node(
                rule_id=rule_id,
                node_id=node_id,
                relation=relation,
                side=side,
                stamps=stamps,
            )
            nodes.append(side_node)
            edges.append(side_edge)
    if "literal" in args and args.get("literal") is not None:
        literal_side = {"literal": args.get("literal"), "value_type": node.get("value_type"), "unit": node.get("unit")}
        side_node, side_edge = _side_node(
            rule_id=rule_id,
            node_id=node_id,
            relation="object",
            side=literal_side,
            stamps=stamps,
        )
        nodes.append(side_node)
        edges.append(side_edge)
    for child in node.get("children") or ():
        if isinstance(child, Mapping):
            child_nodes, child_edges = _plan_node_entities(
                rule_id, child, parent_id=name, stamps=stamps
            )
            nodes.extend(child_nodes)
            edges.extend(child_edges)
    return nodes, edges


def _plan_nodes_and_edges(
    *,
    rule_id: str,
    plan: Mapping[str, Any],
    plan_hash: str,
    status: str,
    planner: str,
    stamps: Mapping[str, str] = {},
) -> tuple[list[GraphNode], list[GraphEdge]]:
    """通用层：规则节点 → 计划节点 → 计划树 / 条款 / 证据需求。"""

    nodes: list[GraphNode] = []
    edges: list[GraphEdge] = []
    rule_name = f"{RULE_NODE_PREFIX}{rule_id}"
    plan_name = f"{PLAN_NODE_PREFIX}{rule_id}"
    obligation = plan.get("obligation") if isinstance(plan.get("obligation"), Mapping) else {}
    nodes.append(
        GraphNode(
            name=rule_name,
            type="Rule",
            attributes=_attrs(
                {
                    "rule_id": rule_id,
                    "layer": LAYER_PLAN,
                    **_node_stamps(rule_name, stamps),
                    "display_name": f"rule {rule_id}",
                    "obligation": obligation.get("name"),
                    "operator": obligation.get("operator"),
                }
            ),
        )
    )
    nodes.append(
        GraphNode(
            name=plan_name,
            type="ExecutionPlan",
            attributes=_attrs(
                {
                    "rule_id": rule_id,
                    "layer": LAYER_PLAN,
                    **_node_stamps(plan_name, stamps),
                    "plan_hash": plan_hash,
                    "status": status,
                    "planner": planner,
                    "plan_schema_version": plan.get("plan_schema_version"),
                    "compiler_version": plan.get("compiler_version"),
                    "execution_order": plan.get("execution_order"),
                    "quantifier": plan.get("quantifier"),
                    "group": plan.get("group"),
                    "aggregate": plan.get("aggregate"),
                    "tolerance": plan.get("tolerance"),
                    "normalization": plan.get("normalization"),
                    "projector_version": PROJECTOR_VERSION,
                }
            ),
        )
    )
    edges.append(
        GraphEdge(
            source=rule_name,
            target=plan_name,
            type="COMPILES_TO",
            attributes=_attrs(
                {
                    "rule_id": rule_id,
                    "layer": LAYER_PLAN,
                    **dict(stamps),
                    "plan_hash": plan_hash,
                    "status": status,
                    "planner": planner,
                }
            ),
        )
    )
    root = plan.get("root")
    if isinstance(root, Mapping) and root:
        root_nodes, root_edges = _plan_node_entities(
            rule_id, root, parent_id=plan_name, stamps=stamps
        )
        nodes.extend(root_nodes)
        edges.extend(root_edges)
    for kind, relation, edge_type in (
        ("condition", "HAS_CONDITION", "HAS_CONDITION"),
        ("exception", "HAS_EXCEPTION", "HAS_EXCEPTION"),
    ):
        for clause in plan.get("conditions" if kind == "condition" else "exceptions") or ():
            if not isinstance(clause, Mapping):
                continue
            index = clause.get("index")
            clause_name = f"{CLAUSE_NODE_PREFIX}{rule_id}{NODE_ID_SEPARATOR}{kind}.{index}"
            nodes.append(
                GraphNode(
                    name=clause_name,
                    type="PlanClause",
                    attributes=_attrs(
                        {
                            "rule_id": rule_id,
                            "layer": LAYER_PLAN,
                            **_node_stamps(clause_name, stamps),
                            "kind": kind,
                            "index": index,
                            "text": clause.get("text"),
                            "structured": bool(clause.get("structured")),
                            "evaluable": bool(clause.get("evaluable")),
                            "source_refs": clause.get("source_refs"),
                        }
                    ),
                )
            )
            edges.append(
                GraphEdge(
                    source=plan_name,
                    target=clause_name,
                    type=edge_type,
                    attributes=_attrs(
                        {
                            "rule_id": rule_id,
                            "layer": LAYER_PLAN,
                            **dict(stamps),
                            "index": index,
                        }
                    ),
                )
            )
    for position, need in enumerate(plan.get("evidence_needs") or ()):
        if not isinstance(need, Mapping):
            continue
        need_id = _text(need.get("need_id")) or f"{rule_id}{NODE_ID_SEPARATOR}need.{position}"
        need_name = f"{NEED_NODE_PREFIX}{need_id}"
        nodes.append(
            GraphNode(
                name=need_name,
                type="EvidenceNeed",
                attributes=_attrs(
                    {
                        "rule_id": rule_id,
                        "layer": LAYER_PLAN,
                        **_node_stamps(need_name, stamps),
                        "need_id": need_id,
                        "object_type": need.get("object_type"),
                        "field": need.get("field"),
                        "aggregate": need.get("aggregate"),
                        "value_type": need.get("value_type"),
                        "unit": need.get("unit"),
                        "resolved": bool(need.get("resolved")),
                    }
                ),
            )
        )
        edges.append(
            GraphEdge(
                source=plan_name,
                target=need_name,
                type="REQUIRES_EVIDENCE",
                attributes=_attrs(
                    {
                        "rule_id": rule_id,
                        "layer": LAYER_PLAN,
                        **dict(stamps),
                        "need_id": need_id,
                    }
                ),
            )
        )
    return nodes, edges


def _compat_nodes_and_edges(
    *, rule_id: str, plan: Mapping[str, Any], stamps: Mapping[str, str] = {}
) -> tuple[list[GraphNode], list[GraphEdge], int]:
    """兼容层：编译器产出的 legacy 边（``layer="compat"``，身份在此注入）。"""

    legacy = plan.get("legacy") if isinstance(plan.get("legacy"), Mapping) else {}
    nodes: list[GraphNode] = []
    edges: list[GraphEdge] = []
    skipped = 0
    for raw in legacy.get("legacy_edges") or ():
        if not isinstance(raw, Mapping):
            skipped += 1
            continue
        source = _text(raw.get("source"))
        target = _text(raw.get("target"))
        rel_type = _text(raw.get("type"))
        if not source or not target or not rel_type:
            skipped += 1
            continue
        attributes = raw.get("attributes") if isinstance(raw.get("attributes"), Mapping) else {}
        edges.append(
            GraphEdge(
                source=source,
                target=target,
                type=rel_type,
                attributes=_attrs(
                    {
                        **dict(attributes),
                        "rule_id": rule_id,
                        "layer": LAYER_COMPAT,
                        **dict(stamps),
                    }
                ),
            )
        )
        for name, payload in ((source, raw.get("source_node")), (target, raw.get("target_node"))):
            if not isinstance(payload, Mapping):
                continue
            node_attributes = (
                payload.get("attributes") if isinstance(payload.get("attributes"), Mapping) else {}
            )
            nodes.append(
                GraphNode(
                    name=name,
                    type=_text(payload.get("type")) or "Field",
                    attributes=_attrs(
                        {
                            **dict(node_attributes),
                            "rule_id": rule_id,
                            **_node_stamps(name, stamps),
                        }
                    ),
                )
            )
    return nodes, edges, skipped


# ============================================================================
# 合并（确定性 + 幂等）
# ============================================================================


def _merge_nodes(nodes: Iterable[GraphNode], warnings: list[str]) -> list[GraphNode]:
    """按名字合并节点（同名同类型合并属性，同名不同类型保留首个并告警）。"""

    merged: dict[str, GraphNode] = {}
    for node in nodes:
        existing = merged.get(node.name)
        if existing is None:
            merged[node.name] = node
            continue
        if existing.type != node.type:
            warnings.append(f"node_type_conflict:{node.name}:{existing.type}->{node.type}")
            continue
        merged[node.name] = GraphNode(
            name=node.name,
            type=node.type,
            attributes={**dict(existing.attributes), **dict(node.attributes)},
        )
    return [merged[name] for name in sorted(merged)]


def _merge_edges(edges: Iterable[GraphEdge]) -> list[GraphEdge]:
    """按 ``(起点, 类型, 终点, rule_id)`` 合并边（与写入侧 MERGE 幂等键同口径）。"""

    merged: dict[tuple[str, str, str, str], GraphEdge] = {}
    for edge in edges:
        key = (edge.source, edge.type, edge.target, str(edge.attributes.get("rule_id") or ""))
        existing = merged.get(key)
        if existing is None:
            merged[key] = edge
            continue
        merged[key] = GraphEdge(
            source=edge.source,
            target=edge.target,
            type=edge.type,
            attributes={**dict(existing.attributes), **dict(edge.attributes)},
        )
    ordered = sorted(merged.values(), key=lambda item: (item.source, item.type, item.target))
    return ordered


def project_plan_set(
    *,
    graph_id: str,
    tenant_id: Any,
    entries: Sequence[PlanRef],
    version_id: Any = None,
    schema_version: str | None = None,
) -> GraphProjection:
    """一批计划 → 图谱投影（确定性；同名节点/同键边合并）。

    ``entries`` 按 ``rule_id`` 排序处理，保证"同一批计划不同输入顺序 ⇒ 同一产物"。

    ``version_id`` / ``schema_version``（Q7 步骤⑤）给定时，节点/边带上版本三元组：
    **边全部带**；节点按"名字里是否编了 ``rule_id``"分两类（私有全带 / 共享只带 version）。
    都不给 ⇒ 逐字节等于 E3.1 的原产物（向后兼容）。
    """

    ordered = sorted(entries, key=lambda item: item.rule_id)
    nodes: list[GraphNode] = []
    edges: list[GraphEdge] = []
    rule_ids: list[str] = []
    warnings: list[str] = []
    seen_rules: set[str] = set()
    for entry in ordered:
        rule_id = _text(entry.rule_id)
        if not rule_id:
            warnings.append("rule_id_missing")
            continue
        plan = entry.plan if isinstance(entry.plan, Mapping) else {}
        plan_hash = entry.plan_hash or str(plan.get("plan_hash") or "")
        status = entry.status or str(plan.get("status") or "")
        planner = entry.planner or str(plan.get("planner") or "")
        stamps = _version_stamps(
            version_id=version_id,
            schema_version=schema_version,
            rule_revision_id=entry.rule_revision_id,
        )
        plan_nodes, plan_edges = _plan_nodes_and_edges(
            rule_id=rule_id,
            plan=plan,
            plan_hash=plan_hash,
            status=status,
            planner=planner,
            stamps=stamps,
        )
        compat_nodes, compat_edges, skipped = _compat_nodes_and_edges(
            rule_id=rule_id, plan=plan, stamps=stamps
        )
        if skipped:
            warnings.append(f"compat_edge_skipped:{rule_id}:{skipped}")
        nodes.extend(plan_nodes)
        nodes.extend(compat_nodes)
        edges.extend(plan_edges)
        edges.extend(compat_edges)
        if rule_id not in seen_rules:
            seen_rules.add(rule_id)
            rule_ids.append(rule_id)
    return GraphProjection(
        graph_id=str(graph_id),
        tenant_id=str(tenant_id),
        nodes=tuple(_merge_nodes(nodes, warnings)),
        edges=tuple(_merge_edges(edges)),
        rule_ids=tuple(sorted(rule_ids)),
        warnings=tuple(sorted(warnings)),
    )


# ============================================================================
# 内容摘要（投影侧与 Neo4j 读取侧**共用同一实现**，Q3 的机械可证判据）
# ============================================================================


def _digest_attrs(
    attributes: Mapping[str, Any] | None, *, drop: frozenset[str]
) -> dict[str, Any]:
    """属性 → 摘要口径：剔除写入侧注入的身份列与 ``None``（Neo4j 不存 null 属性）。"""

    out: dict[str, Any] = {}
    for key, value in (attributes or {}).items():
        if key in drop or value is None:
            continue
        out[str(key)] = _json_prop(value) if isinstance(value, (dict, list, tuple)) else value
    return {key: out[key] for key in sorted(out)}


def digest_graph(
    *,
    nodes: Iterable[Mapping[str, Any]],
    edges: Iterable[Mapping[str, Any]],
) -> str:
    """节点/边**多重集** → 内容摘要（sha256(canonical_json)）。

    ``nodes`` 元素形如 ``{"name", "type", "attributes"}``；``edges`` 元素形如
    ``{"source", "target", "type", "attributes"}``。投影侧（:func:`projection_digest`）与
    Neo4j 读取侧（``versioned_graph_service.graph_digest_from_neo4j``）**调用同一个函数**，
    所以"可重建"是可机械证明的等式，而不是两套各自实现的口径。
    """

    node_rows = [
        {
            "name": str(node.get("name") or ""),
            "type": str(node.get("type") or ""),
            "attributes": _digest_attrs(
                node.get("attributes"), drop=WRITE_INJECTED_NODE_ATTRS
            ),
        }
        for node in nodes
    ]
    edge_rows = [
        {
            "source": str(edge.get("source") or ""),
            "target": str(edge.get("target") or ""),
            "type": str(edge.get("type") or ""),
            "attributes": _digest_attrs(
                edge.get("attributes"), drop=WRITE_INJECTED_EDGE_ATTRS
            ),
        }
        for edge in edges
    ]
    node_rows.sort(key=lambda row: (row["name"], row["type"], canonical_json(row["attributes"])))
    edge_rows.sort(
        key=lambda row: (
            row["source"],
            row["type"],
            row["target"],
            canonical_json(row["attributes"]),
        )
    )
    payload = {"nodes": node_rows, "edges": edge_rows}
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def projection_digest(projection: GraphProjection) -> str:
    """投影产物 → 内容摘要（与 :func:`digest_graph` 同一实现）。"""

    return digest_graph(
        nodes=(
            {"name": node.name, "type": node.type, "attributes": node.attributes}
            for node in projection.nodes
        ),
        edges=(
            {
                "source": edge.source,
                "target": edge.target,
                "type": edge.type,
                "attributes": edge.attributes,
            }
            for edge in projection.edges
        ),
    )


def projection_fingerprint(
    *,
    version_id: Any,
    content_hash: str | None,
    plan_set_hash: str | None,
    projector_version: str = PROJECTOR_VERSION,
) -> str:
    """投影指纹（Q3 派生列）：绑定**版本事实**，与投影产物内容无关。

    "同一版本同一投影器 ⇒ 同一指纹"——用来判定"这次的投影是不是同一个事实"，
    与 :func:`projection_hash`（产物口径，E3.1 永久保留）互补。
    """

    payload = {
        "version_id": str(version_id),
        "content_hash": str(content_hash or ""),
        "plan_set_hash": str(plan_set_hash or ""),
        "projector_version": str(projector_version),
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def projection_hash(projection: GraphProjection) -> str:
    """投影内容哈希（E3.2 的"同一版本重复构建幂等"对账口径）。"""

    payload = {
        "graph_id": projection.graph_id,
        "tenant_id": projection.tenant_id,
        "projector_version": PROJECTOR_VERSION,
        "nodes": [
            {"name": node.name, "type": node.type, "attributes": dict(node.attributes)}
            for node in projection.nodes
        ],
        "edges": [
            {
                "source": edge.source,
                "target": edge.target,
                "type": edge.type,
                "attributes": dict(edge.attributes),
            }
            for edge in projection.edges
        ],
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


# ============================================================================
# C6：post-commit 影子投影（**绝不在事务内做外部 I/O**）
# ============================================================================

#: 影子投影的三种终态：``projected``（写入成功）/ ``skipped``（无计划，零 I/O）/
#: ``failed``（只告警；E3.2 的 reconcile 负责收敛）。
SHADOW_STATUSES: Final[tuple[str, ...]] = ("projected", "skipped", "failed")


@dataclass(frozen=True)
class ShadowProjectionOutcome:
    """一次 post-commit 影子投影的结果（**失败信息在返回值里，不抛异常**）。"""

    graph_id: str
    status: str
    node_count: int = 0
    edge_count: int = 0
    plan_count: int = 0
    compat_edge_count: int = 0
    projection_hash: str = ""
    projection_fingerprint: str = ""
    projection_digest: str = ""
    reason_code: str | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in ("projected", "skipped")

    def as_payload(self) -> dict[str, Any]:
        return {
            "graph_id": self.graph_id,
            "status": self.status,
            "node_count": int(self.node_count),
            "edge_count": int(self.edge_count),
            "plan_count": int(self.plan_count),
            "compat_edge_count": int(self.compat_edge_count),
            "projection_hash": self.projection_hash or None,
            "projection_fingerprint": self.projection_fingerprint or None,
            "projection_digest": self.projection_digest or None,
            "reason_code": self.reason_code,
            "error": self.error,
        }


def project_version_post_commit(
    *,
    version_id: Any,
    tenant_id: Any,
    entries: Sequence[PlanRef],
    client: Any,
    content_hash: str | None = None,
    schema_version: str | None = None,
    projector_version: str | None = None,
    plan_set_hash: str | None = None,
    allow_v2_write: bool = True,
) -> ShadowProjectionOutcome:
    """**提交之后**调用：把某个版本的计划集合影写进 Neo4j（E3.1 / C6）。

    为什么必须 post-commit（Q8）：发布事务持有规则集行锁，事务内做外部 I/O 会拉长锁窗口，
    而且 Neo4j 写入**不可回滚**——PG 侧回滚会留下孤儿图。因此：

    - 调用点必须在 ``db.commit()`` 之后（E3.2 正式接线；本轮只提供入口与语义）；
    - 失败**只告警**（返回 ``status="failed"``）：图谱与版本的不一致由 E3.2 的 reconcile
      用 :func:`projection_hash` / ``graph_id`` 收敛，绝不反向影响已提交的版本；
    - ``graph_id`` 由 :func:`graph_id_for_version` **纯函数**决定（可由版本重算），
      因此本函数**不需要落库任何图身份**，重复调用必然命中同一个图（``MERGE`` 幂等）；
    - 零计划 ⇒ ``skipped`` 且**零客户端调用**（没有事实就不写空图）；
    - ``allow_v2_write=True``：投影是 V2 图的**唯一合法写者**（Q8 的白名单，机器保证）。

    ``projector_version`` 缺省 ``None`` ⇒ 逐字节退回 E3.1 的 graph_id 口径（**老对账断言
    不能被动到**）。**生产路径必须显式传值**：
    ``versioned_graph_service.project_version_post_commit`` 固定传 ``PROJECTOR_VERSION``
    （Q2b：投影器升级 = 新图，旧图零残留），并有机械用例钉住那个 ``:p…`` 后缀。
    """

    graph_id = graph_id_for_version(
        version_id, content_hash=content_hash, projector_version=projector_version
    )
    fingerprint = projection_fingerprint(
        version_id=version_id,
        content_hash=content_hash,
        plan_set_hash=plan_set_hash,
        projector_version=projector_version or PROJECTOR_VERSION,
    )
    if not entries:
        return ShadowProjectionOutcome(
            graph_id=graph_id,
            status="skipped",
            projection_fingerprint=fingerprint,
            reason_code="no_plans",
        )
    try:
        projection = project_plan_set(
            graph_id=graph_id,
            tenant_id=tenant_id,
            entries=list(entries),
            version_id=version_id,
            schema_version=schema_version,
        )
        entities, relationships = projection.as_write_payload()
        client.write_rule_graph(
            graph_id=graph_id,
            tenant_id=tenant_id,
            entities=entities,
            relationships=relationships,
            allow_v2_write=allow_v2_write,
        )
    except Exception as exc:  # noqa: BLE001 - 外部 I/O 失败绝不冒泡进发布链路
        logger.warning(
            "E3.1 影子投影失败（只告警；E3.2 reconcile 收敛）: version=%s graph=%s",
            version_id,
            graph_id,
            exc_info=True,
        )
        return ShadowProjectionOutcome(
            graph_id=graph_id,
            status="failed",
            projection_fingerprint=fingerprint,
            reason_code=type(exc).__name__,
            error=str(exc)[:2000],
        )
    return ShadowProjectionOutcome(
        graph_id=graph_id,
        status="projected",
        node_count=len(projection.nodes),
        edge_count=len(projection.edges),
        plan_count=projection.plan_count,
        compat_edge_count=projection.compat_edge_count,
        projection_hash=projection_hash(projection),
        projection_fingerprint=fingerprint,
        projection_digest=projection_digest(projection),
    )
