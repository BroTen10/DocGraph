"""规则转图谱服务。

链路：
1. 读取所有启用规则
2. LLM 解析每条规则为 {entities, relationships}（带 confidence）
3. 三档确认：
   - confidence >= 阈值 → 自动确认
   - confidence < 阈值 → 进入人工确认队列
   - 一键自动 → 全部确认
4. 写入 Neo4j（graph_id 隔离，MERGE 幂等）
5. 保存规则快照到 Postgres

输出契约：
{
  "entities": [{"name": "代理协议.协议方", "type": "Field", "attributes": {...}}],
  "relationships": [{"source": "...", "target": "...", "type": "COMPARE_TO",
                     "attributes": {"operator": "等于", "tolerance": 0}}]
}
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..constants import CHECK_COMPLETENESS, CHECK_STAMP
from ..llm_client import LLMError, get_llm_client
from ..models import Rule, RuleSnapshot
from ..neo4j_client import (
    Neo4jClient,
    assert_graph_writable,
    get_neo4j_client,
)
from ..schemas.graph import (
    EdgeData,
    EntityData,
    GraphBuildResponse,
    GraphData,
    GraphEditOp,
    RuleGraphConvertResult,
)
from . import legacy_branch_probe as probe
from .rule_service import get_enabled_rules_for_snapshot, get_rule_set
from .settings_service import get_prompt, get_setting

logger = logging.getLogger(__name__)

RESERVED_GRAPH_IDENTITY_PROPERTIES = frozenset(
    {"name", "graph_id", "tenant_id", "source", "target", "type", "id"}
)
NODE_EDITABLE_PROPERTIES = frozenset(
    {
        "description",
        "rule_text",
        "display_name",
        "business_meaning",
        "stamp_required",
        "status",
        "category",
        "is_required",
        "priority",
        "layer",
        "low_confidence",
        "confidence",
        "tolerance",
        "tolerance_params",
        "role",
        "currency",
        "unit",
        "aggregate",
        "doc_type",
        "check_category",
        "rule_id",
        "operator",
        "condition",
        "exceptions",
        "key_fields",
        "intents",
    }
)
EDGE_EDITABLE_PROPERTIES = frozenset(
    {
        "rule_id",
        "rule_text",
        "doc_type",
        "check_category",
        "operator",
        "tolerance",
        "tolerance_params",
        "condition",
        "exceptions",
        "layer",
        "low_confidence",
        "confidence",
        "aggregate",
        "currency",
        "unit",
        "role",
    }
)
SUPPORTED_GRAPH_EDIT_OPS = frozenset(
    {"update_node", "update_edge", "delete_node", "delete_edge"}
)


# ============ LLM 提示词 ============
_SYSTEM_PROMPT = """你是规则图谱构建助手。任务：把自然语言审查规则转换为知识图谱的结构化表示。

输出契约（严格 JSON）：
{
  "entities": [
    {"name": "文件类型.字段名", "type": "Field", "attributes": {"description": "字段说明"}}
  ],
  "relationships": [
    {"source": "文件类型.字段名", "target": "文件类型.字段名", "type": "COMPARE_TO",
     "attributes": {"operator": "等于|不大于|不小于|时间早于|时间不晚于|总额等于|包含于", "tolerance": 0, "rule_id": "R0001"}}
  ],
  "confidence": 0.0-1.0
}

规则：
1. 实体名使用"文件类型.字段名"格式，如"代理协议.协议方"、"委托单.委托方"
2. 关系类型固定为 COMPARE_TO（比对关系）
3. operator 必须是上述枚举之一
4. tolerance 为数值容差（百分比、千克、天数等，0 表示严格相等）
5. rule_id 必须原样使用输入的规则流水号（如 R0001、R0002），不得自行重编号
6. 一条规则可拆出多个实体和关系
7. confidence 反映你对规则理解的确信度（0-1）"""

_USER_PROMPT_TEMPLATE = """请将以下规则转换为图谱结构：

规则编号: {rule_id}
文件类型: {doc_type}
检查项: {check_category}
规则文本: {rule_text}
容差参数: {tolerance_json}

请输出 JSON。"""


def _convert_one_rule(
    rule: Rule,
    rule_index: int,
    db=None,
    tenant_id: uuid.UUID | None = None,
) -> RuleGraphConvertResult:
    """调用 LLM 将单条规则转换为图谱结构。"""
    llm = get_llm_client()
    rule_id_str = rule.rule_code
    user_prompt = get_prompt(db, tenant_id, "graph_builder.user").format(
        rule_id=rule_id_str,
        doc_type=rule.doc_type or "",
        check_category=rule.check_category or "",
        rule_text=rule.rule_text,
        tolerance_json=json.dumps(rule.tolerance or {}, ensure_ascii=False),
    )
    try:
        resp = llm.chat_json(
            messages=[
                {
                    "role": "system",
                    "content": get_prompt(db, tenant_id, "graph_builder.system"),
                },
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.1,
            max_tokens=2048,
            disable_thinking=True,
        )
    except LLMError as e:
        logger.warning("规则 %s 转换失败: %s", rule_id_str, e)
        return RuleGraphConvertResult(
            entities=[], relationships=[], confidence=0.0, auto_confirmed=False
        )

    entities = [EntityData(**e) for e in resp.get("entities", [])]
    rels = [EdgeData(**r) for r in resp.get("relationships", [])]
    confidence = float(resp.get("confidence", 0.0))

    # 给每个实体的 attributes 注入 rule_id 和 doc_type
    for ent in entities:
        ent.attributes.setdefault("rule_id", rule_id_str)
        ent.attributes.setdefault("doc_type", rule.doc_type)
        ent.attributes.setdefault("check_category", rule.check_category)
        # 批次 10 Phase D：Field 节点属于本体层
        ent.attributes.setdefault("layer", "ontology")
        # 批次 8-4：容差统一挂到 Value 节点（tolerance_params 完整声明 + tolerance 标量），
        # 审查时优先取节点属性，关系属性仅作旧图兜底
        ent.attributes.setdefault("tolerance_params", rule.tolerance or {})
        ent.attributes.setdefault(
            "tolerance",
            (rule.structure or {}).get("assertion", {}).get("tolerance", 0) or 0,
        )
    for rel in rels:
        rel.attributes.setdefault("rule_id", rule_id_str)
        rel.attributes.setdefault("doc_type", rule.doc_type)
        rel.attributes.setdefault("check_category", rule.check_category)
        # 结果解释性：LLM 路径同样注入 rule_text，供审查结果与证据链展示（验收暴露缺失）
        rel.attributes.setdefault("rule_text", rule.rule_text)
        # 1-4：注入规则声明的完整容差参数，供审查时统一取用（amount_percent/weight_kg 等）
        rel.attributes.setdefault("tolerance_params", rule.tolerance or {})
        # 批次 7：注入结构化意图元数据（条件/例外），供审查与可视化使用
        rel.attributes.setdefault("condition", (rule.structure or {}).get("condition"))
        rel.attributes.setdefault("exceptions", (rule.structure or {}).get("exceptions") or [])
        # 批次 10 Phase D：执行层边
        rel.attributes.setdefault("layer", "execution")

    return RuleGraphConvertResult(
        entities=entities,
        relationships=rels,
        confidence=confidence,
        auto_confirmed=False,
    )


# ============ 程序化转换（齐套性 / 印章，不调 LLM） ============
# 这两类规则结构固定，程序化生成更可靠，且能产出 REQUIRED / MUST_STAMP 关系。

# 虚拟节点：表示"齐套性检查"这一动作，作为 REQUIRED 关系的 source
_COMPLETENESS_ROOT = "齐套性检查"
# 虚拟节点：表示"印章要求"这一动作，作为 MUST_STAMP 关系的 target
_STAMP_ROOT = "印章要求"


def _node_name(doc_type: str, field: str, aggregate: Optional[str] = None) -> str:
    """字段节点名。聚合语义以 |SUM|ANY|ALL 后缀显式编码（批次 7-2）。"""
    name = f"{doc_type}.{field}"
    if aggregate and aggregate.upper() in ("SUM", "ANY", "ALL"):
        name += f"|{aggregate.upper()}"
    return name


def _has_complete_assertion(rule: Rule) -> bool:
    """结构化断言可确定性转图的前提：source/target 都有字段。"""
    assertion = (rule.structure or {}).get("assertion")
    if not isinstance(assertion, dict):
        return False
    for side in ("source", "target"):
        value = assertion.get(side)
        if not isinstance(value, dict) or not str(value.get("field") or "").strip():
            return False
    return True


def _convert_structured_rule(rule: Rule, rule_index: int) -> RuleGraphConvertResult:
    """结构化规则程序化转换（批次 7）：从 rule.structure.assertion 生成图谱。

    不再依赖 LLM 转图谱：断言结构（源/算子/目标/聚合/角色/币别/单位）由规则导入时
    LLM 解析产出，此处确定性映射为 Field 节点 + COMPARE_TO 边，置信度恒 1.0。
    无 structure 的旧规则仍走 LLM 转换路径。
    """
    rule_id_str = rule.rule_code
    structure = rule.structure or {}
    assertion = structure.get("assertion") or {}
    source = assertion.get("source") or {}
    target = assertion.get("target") or {}

    src_doc_type = source.get("doc_type") or rule.doc_type
    tgt_doc_type = target.get("doc_type") or rule.doc_type
    src_field = (source.get("field") or "").strip()
    tgt_field = (target.get("field") or "").strip()
    if not src_field or not tgt_field:
        raise ValueError(f"规则 {rule_id_str} structure.assertion 缺少 source/target 字段")

    operator = str(assertion.get("operator") or "等于").strip()
    # aggregate 允许声明在 assertion 顶层或 source/target 内（两处均可）
    aggregate = str(
        assertion.get("aggregate") or source.get("aggregate") or target.get("aggregate") or ""
    ).strip().upper() or None
    currency = assertion.get("currency") or None
    unit = assertion.get("unit") or None
    src_role = source.get("role") or None
    tgt_role = target.get("role") or None

    src_name = _node_name(src_doc_type, src_field, aggregate)
    tgt_name = _node_name(tgt_doc_type, tgt_field, aggregate)

    src_attrs: dict = {
        "doc_type": src_doc_type, "field": src_field, "rule_id": rule_id_str,
        "layer": "ontology",
    }
    tgt_attrs: dict = {
        "doc_type": tgt_doc_type, "field": tgt_field, "rule_id": rule_id_str,
        "layer": "ontology",
    }
    if aggregate:
        src_attrs["aggregate"] = aggregate
        tgt_attrs["aggregate"] = aggregate
    if src_role:
        src_attrs["role"] = src_role
    if tgt_role:
        tgt_attrs["role"] = tgt_role
    if currency:
        src_attrs["currency"] = currency
        tgt_attrs["currency"] = currency
    if unit:
        src_attrs["unit"] = unit
        tgt_attrs["unit"] = unit
    # 批次 8-4：容差挂到 Value 节点（完整参数 + 标量），审查时节点优先、关系兜底
    src_attrs["tolerance_params"] = rule.tolerance or {}
    tgt_attrs["tolerance_params"] = rule.tolerance or {}
    src_attrs["tolerance"] = assertion.get("tolerance", 0) or 0
    tgt_attrs["tolerance"] = assertion.get("tolerance", 0) or 0

    rel_attrs: dict = {
        "rule_id": rule_id_str,
        "rule_text": rule.rule_text,
        "doc_type": rule.doc_type,
        "check_category": rule.check_category,
        "operator": operator,
        "tolerance": assertion.get("tolerance", 0) or 0,
        "tolerance_params": rule.tolerance or {},
        "condition": structure.get("condition") or None,
        "exceptions": structure.get("exceptions") or [],
        "layer": "execution",
    }
    if aggregate:
        rel_attrs["aggregate"] = aggregate
    if currency:
        rel_attrs["currency"] = currency
    if unit:
        rel_attrs["unit"] = unit

    return RuleGraphConvertResult(
        entities=[
            EntityData(name=src_name, type="Field", attributes=src_attrs),
            EntityData(name=tgt_name, type="Field", attributes=tgt_attrs),
        ],
        relationships=[
            EdgeData(source=src_name, target=tgt_name, type="COMPARE_TO", attributes=rel_attrs),
        ],
        confidence=1.0,  # 程序化生成，置信度满分
        auto_confirmed=False,
    )


def _requirement_items(rule: Rule) -> list[dict]:
    """结构化存在性要求（P3）：structure.requirement.items，如"应同时具备两种签字"。"""
    req = (rule.structure or {}).get("requirement")
    if not isinstance(req, dict):
        return []
    items = req.get("items") or req.get("all_of") or []
    return [x for x in items if isinstance(x, dict) and x.get("field")]


# 虚拟节点：表示"存在性/齐备要求"这一动作，作为 MUST_EXIST 关系的 source
_EXIST_ROOT = "存在性检查"


def _convert_requirement_rule(rule: Rule, rule_index: int) -> RuleGraphConvertResult:
    """存在性要求规则程序化转换：生成 Value 节点 + MUST_EXIST 关系（确定性，不调 LLM）。

    规则形如"报销金额达到5000元及以上的报销单，应同时具备部门负责人与财务负责人签字审批"：
    - 触发条件挂在关系上（condition），审查时先做条件预检；
    - 每个要求落成一条 MUST_EXIST 边：source=存在性检查, target=文件类型.字段。
    """
    rule_id_str = rule.rule_code
    structure = rule.structure or {}
    condition = structure.get("condition") or None
    items = _requirement_items(rule)
    doc_type_default = rule.doc_type
    entities: list[EntityData] = [
        EntityData(
            name=_EXIST_ROOT,
            type="CheckRoot",
            attributes={"rule_id": rule_id_str, "layer": "execution"},
        )
    ]
    rels: list[EdgeData] = []
    for item in items:
        doc_type = str(item.get("doc_type") or doc_type_default or "").strip()
        field = str(item.get("field") or "").strip()
        if not doc_type or not field:
            continue
        node = _node_name(doc_type, field)
        entities.append(
            EntityData(
                name=node,
                type="Field",
                attributes={
                    "doc_type": doc_type,
                    "field": field,
                    "must": str(item.get("must") or "present"),
                    "rule_id": rule_id_str,
                    "layer": "ontology",
                },
            )
        )
        rels.append(
            EdgeData(
                source=_EXIST_ROOT,
                target=node,
                type="MUST_EXIST",
                attributes={
                    "rule_id": rule_id_str,
                    "rule_text": rule.rule_text,
                    "doc_type": doc_type,
                    "check_category": rule.check_category,
                    "must": str(item.get("must") or "present"),
                    "condition": condition,
                    "exceptions": structure.get("exceptions") or [],
                    "tolerance_params": rule.tolerance or {},
                    "layer": "execution",
                },
            )
        )
    if not rels:
        raise ValueError(f"规则 {rule_id_str} structure.requirement 无有效条目")
    return RuleGraphConvertResult(
        entities=entities,
        relationships=rels,
        confidence=1.0,
        auto_confirmed=False,
    )


def _convert_completeness_rule(rule: Rule, rule_index: int) -> RuleGraphConvertResult:
    """齐套性规则程序化转换：生成 RequiredDoc 节点 + REQUIRED 关系。

    节点: {name: doc_type, type: "RequiredDoc"}
    关系: {source: "齐套性检查", target: doc_type, type: "REQUIRED"}
    """
    rule_id_str = rule.rule_code
    doc_type = rule.doc_type
    # 根节点
    root_ent = EntityData(
        name=_COMPLETENESS_ROOT,
        type="CheckRoot",
        attributes={"description": "齐套性检查入口", "rule_id": rule_id_str, "layer": "execution"},
    )
    # 文件节点
    doc_ent = EntityData(
        name=doc_type,
        type="RequiredDoc",
        attributes={
            "doc_type": doc_type,
            "rule_id": rule_id_str,
            "rule_text": rule.rule_text,
            "check_category": rule.check_category,
            "layer": "execution",
        },
    )
    rel = EdgeData(
        source=_COMPLETENESS_ROOT,
        target=doc_type,
        type="REQUIRED",
        attributes={
            "rule_id": rule_id_str,
            "rule_text": rule.rule_text,
            "doc_type": doc_type,
            "check_category": rule.check_category,
            "layer": "execution",
        },
    )
    return RuleGraphConvertResult(
        entities=[root_ent, doc_ent],
        relationships=[rel],
        confidence=1.0,  # 程序化生成，置信度满分
        auto_confirmed=False,
    )


def _convert_stamp_rule(rule: Rule, rule_index: int) -> RuleGraphConvertResult:
    """印章规则程序化转换：生成 StampRequirement 节点 + MUST_STAMP 关系。

    节点: {name: doc_type, type: "StampRequirement"}
    关系: {source: doc_type, target: "印章要求", type: "MUST_STAMP"}
    """
    rule_id_str = rule.rule_code
    doc_type = rule.doc_type
    doc_ent = EntityData(
        name=doc_type,
        type="StampRequirement",
        attributes={
            "doc_type": doc_type,
            "rule_id": rule_id_str,
            "rule_text": rule.rule_text,
            "check_category": rule.check_category,
            "layer": "execution",
        },
    )
    root_ent = EntityData(
        name=_STAMP_ROOT,
        type="CheckRoot",
        attributes={"description": "印章要求检查入口", "rule_id": rule_id_str, "layer": "execution"},
    )
    rel = EdgeData(
        source=doc_type,
        target=_STAMP_ROOT,
        type="MUST_STAMP",
        attributes={
            "rule_id": rule_id_str,
            "rule_text": rule.rule_text,
            "doc_type": doc_type,
            "check_category": rule.check_category,
            "layer": "execution",
        },
    )
    return RuleGraphConvertResult(
        entities=[doc_ent, root_ent],
        relationships=[rel],
        confidence=1.0,
        auto_confirmed=False,
    )


def _rule_doc_types(rule: Rule) -> set[str]:
    """收集规则涉及的文档类型（标签 + scope + 结构断言），用于本体层 APPLIES_TO。"""
    names: set[str] = set()
    if rule.doc_type:
        names.add(rule.doc_type)
    scope_dt = (rule.scope or {}).get("doc_types")
    if isinstance(scope_dt, list):
        names.update(x for x in scope_dt if x and str(x).upper() not in ("ALL", "整批", "全部"))
    assertion = (rule.structure or {}).get("assertion") or {}
    for side in ("source", "target"):
        sdt = str(((assertion.get(side) or {}).get("doc_type")) or "").strip()
        if sdt:
            names.add(sdt)
    return names


def _rule_field_refs(rule: Rule) -> list[str]:
    """规则结构断言涉及的字段节点名（与执行层 _node_name 命名保持一致）。"""
    refs: list[str] = []
    assertion = (rule.structure or {}).get("assertion") or {}
    for side in ("source", "target"):
        s = assertion.get(side) or {}
        dt = s.get("doc_type") or rule.doc_type
        field = str(s.get("field") or "").strip()
        if dt and field:
            refs.append(_node_name(dt, field, s.get("aggregate")))
    return refs


def build_graph(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    neo4j: Optional[Neo4jClient] = None,
    auto_confirm_all: bool = False,
    operator: str = "system",
    progress_callback: Optional[callable] = None,
) -> GraphBuildResponse:
    """一键重建图谱：全量替换。

    Args:
        db: 数据库会话
        rule_set_id: 规则集 ID（按规则集查规则、写快照，命名空间隔离）
        neo4j: Neo4j 客户端（不传则用全局单例）
        auto_confirm_all: 是否一键自动确认全部（忽略置信度）
        operator: 操作人
        progress_callback: 可选的进度回调函数 (stage: str, progress: int, message: str) -> None
    """
    probe.begin(tenant_id, scope_id=str(rule_set_id), refs={"rule_set_id": rule_set_id})
    neo4j = neo4j or get_neo4j_client()
    rule_set = get_rule_set(db, tenant_id, rule_set_id)
    if rule_set is None:
        raise ValueError("规则集不存在")

    def _report(stage: str, progress: int, message: str) -> None:
        if progress_callback:
            try:
                progress_callback(stage, progress, message)
            except Exception:
                pass  # 进度回调不应影响主流程

    # 1. 读取启用规则（按 rule_set_id 过滤）
    _report("读取启用规则", 5, "正在读取启用的规则")
    rules = get_enabled_rules_for_snapshot(db, tenant_id, rule_set_id)
    if not rules:
        raise ValueError("无已确认且已启用的规则，请先在规则管理中确认并启用规则")

    threshold = (
        get_setting(db, tenant_id, "llm.confidence_threshold")
        or settings.llm_confidence_threshold
    )
    _report("读取启用规则", 10, f"共 {len(rules)} 条启用规则")

    # 2. 逐条转换
    all_entities: list[EntityData] = []
    all_relationships: list[EdgeData] = []
    auto_confirmed_count = 0
    manual_pending_count = 0
    total = len(rules)

    # 批次 10 Phase D：本体层（DocumentType/CheckIntent/Rule 节点 + APPLIES_TO/CHECKS/INVOLVES/HAS_FIELD 边）
    from sqlalchemy import select as sa_select
    from ..models import DocumentType as DocTypeModel

    all_doc_type_names: set[str] = set()
    for r in rules:
        all_doc_type_names |= _rule_doc_types(r)
    doc_type_reg: dict[str, Any] = {}
    if all_doc_type_names:
        rows = db.execute(
            sa_select(DocTypeModel).where(
                DocTypeModel.tenant_id == tenant_id,
                DocTypeModel.name.in_(sorted(all_doc_type_names)),
            )
        ).scalars().all()
        doc_type_reg = {dt.name: dt for dt in rows}

    ontology_entities: list[EntityData] = []
    ontology_rels: list[EdgeData] = []
    doc_nodes: dict[str, str] = {}
    intent_nodes: dict[str, str] = {}

    def _ensure_doc_node(name: str) -> str:
        if name in doc_nodes:
            return doc_nodes[name]
        node = f"文件类型:{name}"
        dt = doc_type_reg.get(name)
        doc_nodes[name] = node
        ontology_entities.append(
            EntityData(
                name=node,
                type="DocumentType",
                attributes={
                    "display_name": name,
                    "description": dt.description if dt else None,
                    "key_fields": dt.key_fields if dt else [],
                    "business_meaning": dt.business_meaning if dt else None,
                    "stamp_required": dt.stamp_required if dt else None,
                    "status": dt.status if dt else None,
                    "category": dt.category if dt else None,
                    "is_required": dt.is_required if dt else None,
                    "layer": "ontology",
                },
            )
        )
        return node

    def _ensure_intent_node(intent: str) -> str:
        if intent in intent_nodes:
            return intent_nodes[intent]
        node = f"检查意图:{intent}"
        intent_nodes[intent] = node
        ontology_entities.append(
            EntityData(
                name=node,
                type="CheckIntent",
                attributes={"display_name": intent, "layer": "ontology"},
            )
        )
        return node

    for idx, rule in enumerate(rules, start=1):
        # ----- 本体层：规则节点与类型/意图/字段关联（与执行层共用同一 R 编号）-----
        rid = rule.rule_code
        rule_node = f"规则:{rid}"
        ontology_entities.append(
            EntityData(
                name=rule_node,
                type="Rule",
                attributes={
                    "display_name": f"规则 {rid}",
                    "rule_id": rid,
                    "rule_text": rule.rule_text,
                    "check_category": rule.check_category,
                    "doc_type": rule.doc_type,
                    "intents": rule.intents or [],
                    "priority": rule.priority,
                    "layer": "rule",
                },
            )
        )
        for name in sorted(_rule_doc_types(rule)):
            ontology_rels.append(
                EdgeData(
                    source=rule_node,
                    target=_ensure_doc_node(name),
                    type="APPLIES_TO",
                    attributes={"layer": "ontology", "rule_id": rid},
                )
            )
        rule_intents: set[str] = set(rule.intents or [])
        if rule.check_category:
            rule_intents.add(rule.check_category)
        for intent in sorted(rule_intents):
            ontology_rels.append(
                EdgeData(
                    source=rule_node,
                    target=_ensure_intent_node(intent),
                    type="CHECKS",
                    attributes={"layer": "ontology", "rule_id": rid},
                )
            )
        for fname in _rule_field_refs(rule):
            ontology_rels.append(
                EdgeData(
                    source=rule_node,
                    target=fname,
                    type="INVOLVES",
                    attributes={"layer": "ontology", "rule_id": rid},
                )
            )

        # 按 check_category 分派：齐套性/印章程序化，其余走 LLM
        # 批次 10：齐套性/印章需要明确的文件类型；无类型（整批语义）暂跳过，避免节点名为空
        if rule.check_category == CHECK_COMPLETENESS and not rule.doc_type:
            logger.warning("跳过齐套性规则（缺文件类型，整批必备语义待后续支持）: %s", rule.id)
            probe.note("graph_build_dispatch_completeness_skipped")
            continue
        if rule.check_category == CHECK_STAMP and not rule.doc_type:
            logger.warning("跳过印章规则（缺文件类型）: %s", rule.id)
            probe.note("graph_build_dispatch_stamp_skipped")
            continue
        if rule.check_category == CHECK_COMPLETENESS:
            result = _convert_completeness_rule(rule, idx)
            probe.note("graph_build_dispatch_completeness")
        elif rule.check_category == CHECK_STAMP:
            result = _convert_stamp_rule(rule, idx)
            probe.note("graph_build_dispatch_stamp")
        elif _requirement_items(rule):
            # P3：存在性/齐备要求（"应同时具备…签字/盖章"）程序化转 MUST_EXIST，不调 LLM
            _report(
                "存在性要求转换",
                10 + int((idx - 1) / total * 70),
                f"正在转换规则 {idx}/{total}：[{rule.doc_type}] {rule.rule_text[:40]}...",
            )
            result = _convert_requirement_rule(rule, idx)
        elif _has_complete_assertion(rule):
            # 批次 7：有结构化断言的规则程序化转图谱（确定性，不调 LLM）
            _report(
                "结构化规则转换",
                10 + int((idx - 1) / total * 70),
                f"正在转换规则 {idx}/{total}：[{rule.doc_type}] {rule.rule_text[:40]}...",
            )
            result = _convert_structured_rule(rule, idx)
        else:
            if (rule.structure or {}).get("assertion"):
                logger.warning(
                    "规则 %s 的结构化断言不完整，回退按原文转换",
                    rule.rule_code,
                )
                _report(
                    "兼容转换规则",
                    10 + int((idx - 1) / total * 70),
                    f"规则 {rule.rule_code} 结构化断言不完整，已改为按原文转换",
                )
            else:
                _report(
                    "LLM 转换规则",
                    10 + int((idx - 1) / total * 70),
                    f"正在转换规则 {idx}/{total}：[{rule.doc_type}] {rule.rule_text[:40]}...",
                )
            result = _convert_one_rule(rule, idx, db, tenant_id=tenant_id)
        if auto_confirm_all or result.confidence >= threshold:
            result.auto_confirmed = True
            auto_confirmed_count += 1
            all_entities.extend(result.entities)
            all_relationships.extend(result.relationships)
        else:
            # 低置信度仍写入图谱，但标记 low_confidence（供前端高亮）
            manual_pending_count += 1
            for ent in result.entities:
                ent.attributes["low_confidence"] = True
                ent.attributes["confidence"] = result.confidence
            for rel in result.relationships:
                rel.attributes["low_confidence"] = True
                rel.attributes["confidence"] = result.confidence
            all_entities.extend(result.entities)
            all_relationships.extend(result.relationships)

    # ----- 本体层收尾：DocumentType → Field（HAS_FIELD）并合并入图 -----
    for ent in all_entities:
        if ent.type == "Field" and ent.attributes.get("doc_type"):
            dt_name = str(ent.attributes["doc_type"])
            if dt_name in doc_nodes:
                ontology_rels.append(
                    EdgeData(
                        source=doc_nodes[dt_name],
                        target=ent.name,
                        type="HAS_FIELD",
                        attributes={"layer": "ontology"},
                    )
                )
    all_entities.extend(ontology_entities)
    all_relationships.extend(ontology_rels)

    # 3. 生成 graph_id（与快照绑定）
    graph_id = f"graph_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"

    # 4. 全量替换：先清除旧图谱，再写入新图谱
    # 注：每次重建生成新 graph_id，旧 graph_id 的节点自然保留为历史快照
    _report(
        "写入 Neo4j",
        85,
        f"正在写入 Neo4j：{len(all_entities)} 实体 / {len(all_relationships)} 关系",
    )
    neo4j.write_rule_graph(
        graph_id=graph_id,
        tenant_id=tenant_id,
        entities=[e.model_dump() for e in all_entities],
        relationships=[r.model_dump() for r in all_relationships],
    )

    # 5. 统计节点/关系数
    graph_data = neo4j.get_graph_data(graph_id, tenant_id)

    # 6. 保存规则快照（带 rule_set_id）
    _report("保存规则快照", 95, "正在保存规则快照")
    snapshot = RuleSnapshot(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        snapshot_time=datetime.now(),
        rule_count=len(rules),
        rules_json=[
            {
                "id": str(r.id),
                "doc_type": r.doc_type,
                "check_category": r.check_category,
                "rule_text": r.rule_text,
                "tolerance": r.tolerance,
                "enabled": r.enabled,
                "priority": r.priority,
            }
            for r in rules
        ],
        graph_id=graph_id,
        node_count=graph_data["node_count"],
        edge_count=graph_data["edge_count"],
        operator=operator,
        note=f"auto_confirm_all={auto_confirm_all}, threshold={threshold}",
    )
    db.add(snapshot)
    # E8.1：构图路径的 check_category 分派命中，随快照一起提交（失败路径不回 flush，见清单）。
    probe.flush(
        db,
        stage="graph",
        scope_id=str(rule_set_id),
        refs={"graph_id": graph_id, "rule_set_id": rule_set_id},
    )
    db.commit()
    db.refresh(snapshot)

    # 1-1（E3.2 步骤③）：**不再删除历史图**。
    # 旧实现（`graph_builder_service.py:842-847`）在这里循环
    # `neo4j.clear_graph(old_gid, tenant_id)` 把该规则集所有历史图谱清掉，理由是
    # "全量替换、避免陈旧图占空间"。它带来三个不可接受的后果：
    #   ① 历史版本不可查询（"历史版本仍可查询"是 E3.2 的验收条件之一）；
    #   ② 与 E3.2 的版本化 graph_id / 投影台账直接冲突（图是版本的事实，不是临时产物）；
    #   ③ 人工编辑写回（apply_graph_edits）之后重建会连带抹掉旧图，无法对账。
    # 新的保留策略：每个版本一张图（graph_id 由版本纯函数派生）、投影失败保留上一
    # active 图；空间回收只走 `versioned_graph_service.prune_projections`
    # （默认 keep_all，published 与最近 N 版永不可删；真实回收登记 E8）。
    # 影响面：删除后 `rule_snapshots` 只增不删 ⇒ 读侧仍按 snapshot_time desc 取最新，
    # 行为不变；`DELETE /api/rule-sets/{id}`（D2）仍会清空该规则集的**全部**图。

    return GraphBuildResponse(
        snapshot_id=snapshot.id,
        graph_id=graph_id,
        node_count=graph_data["node_count"],
        edge_count=graph_data["edge_count"],
        rule_count=len(rules),
        auto_confirmed_count=auto_confirmed_count,
        manual_pending_count=manual_pending_count,
        message=f"图谱构建完成：{graph_data['node_count']} 节点 / {graph_data['edge_count']} 关系",
    )


def resolve_snapshot_for_graph(
    db: Session,
    tenant_id: uuid.UUID,
    graph_id: str,
) -> RuleSnapshot | None:
    """Resolve graph ownership from PostgreSQL; graph_id never authorizes by itself."""
    return db.execute(
        select(RuleSnapshot).where(
            RuleSnapshot.tenant_id == tenant_id,
            RuleSnapshot.graph_id == graph_id,
        )
    ).scalar_one_or_none()


def get_graph(
    neo4j: Optional[Neo4jClient],
    tenant_id: uuid.UUID,
    graph_id: str,
) -> GraphData:
    """获取图谱可视化数据。"""
    neo4j = neo4j or get_neo4j_client()
    data = neo4j.get_graph_data(graph_id, tenant_id)
    return GraphData(**data)


def apply_graph_edits(
    neo4j: Optional[Neo4jClient],
    tenant_id: uuid.UUID,
    graph_id: str,
    edits: list[GraphEditOp],
    *,
    db: Optional[Session] = None,
    rule_set_id: Optional[uuid.UUID] = None,
    by_user_id: Optional[uuid.UUID] = None,
) -> GraphData:
    """应用人工编辑（确认生效）。

    图谱是**规则的派生视图**：只改 Neo4j 的编辑会在下一次重建时被覆盖掉。
    因此当传入 ``db`` 时，边上的规则属性会**写回 PG 规则数据**，并把这次人工修正
    记进修正账本（scope=graph_edit），供解析提示词回灌——人工改一次，模型学一次。
    """
    neo4j = neo4j or get_neo4j_client()
    planned: list[tuple[GraphEditOp, dict]] = []
    edge_rule_ids: dict[tuple[str, str], str] = {}
    if db is not None:
        edge_rule_ids = _edge_rule_ids(neo4j, graph_id, tenant_id)
    for op in edits:
        if op.op not in SUPPORTED_GRAPH_EDIT_OPS:
            raise ValueError(f"不支持的图谱编辑操作: {op.op}")

        if op.op in {"update_node", "update_edge"}:
            reserved = sorted(
                RESERVED_GRAPH_IDENTITY_PROPERTIES.intersection(op.properties)
            )
            if reserved:
                raise ValueError(
                    "图谱身份字段不可编辑: " + ", ".join(reserved)
                )
            allowed = (
                NODE_EDITABLE_PROPERTIES
                if op.op == "update_node"
                else EDGE_EDITABLE_PROPERTIES
            )
            unknown = sorted(set(op.properties).difference(allowed))
            if unknown:
                raise ValueError(
                    "图谱属性不在可编辑白名单中: " + ", ".join(unknown)
                )
        elif op.properties:
            raise ValueError("删除操作不接受 properties")

        if op.op == "update_node" and not op.node_name:
            raise ValueError("update_node 缺少 node_name")
        if op.op in {"update_edge", "delete_edge"} and (
            not op.source or not op.target
        ):
            raise ValueError(f"{op.op} 缺少 source 或 target")
        if op.op == "delete_node" and not op.node_name:
            raise ValueError("delete_node 缺少 node_name")
        planned.append((op, dict(op.properties)))

    # E3.2 / Q8：**参数校验之后、任何写入之前**判定图可写性。
    # V2 版本图只读（403 v2_graph_readonly）：修改必须回到 Finding / Resolution / 新版本；
    # legacy 图（`graph_` 前缀）行为逐字不变。顺序很关键：让"属性白名单"这类**确定性
    # 参数错误**先以 400 暴露，而不是被 403 掩盖（既有回归用例钉住这个顺序）。
    assert_graph_writable(graph_id)

    for op, properties in planned:
        if op.op == "update_node" and op.node_name:
            neo4j.update_node_properties(
                graph_id, tenant_id, op.node_name, properties
            )
        elif op.op == "update_edge" and op.source and op.target:
            neo4j.update_edge_properties(
                graph_id,
                tenant_id,
                op.source,
                op.target,
                properties,
            )
            if db is not None:
                rule_code = edge_rule_ids.get((str(op.source), str(op.target)))
                if rule_code:
                    _write_back_rule_edit(
                        db,
                        tenant_id,
                        rule_set_id,
                        rule_code,
                        properties,
                        by_user_id=by_user_id,
                    )
                else:
                    logger.warning(
                        "图谱边 %s → %s 上没有 rule_id，编辑无法写回规则数据（重建会丢失）",
                        op.source,
                        op.target,
                    )
        elif op.op == "delete_node" and op.node_name:
            neo4j.delete_node(graph_id, tenant_id, op.node_name)
        elif op.op == "delete_edge" and op.source and op.target:
            neo4j.delete_edge(
                graph_id,
                tenant_id,
                op.source,
                op.target,
            )
        if op.op in {"delete_node", "delete_edge"}:
            logger.warning(
                "图谱删除操作（%s）目前只作用于图谱，未投影到规则数据；重建后该规则会重新出现",
                op.op,
            )
    return get_graph(neo4j, tenant_id, graph_id)


# ============ 图谱人工编辑 → 规则数据写回 ============
# 图谱属性 → 规则字段路径（点号表示 structure 内的嵌套路径）。
# 说明：`tolerance` 标量是从 structure.assertion.tolerance 派生的，写回会覆盖
# 完整容差表，因此只写回 tolerance_params → rule.tolerance。
_EDGE_PROP_TO_RULE_FIELD: dict[str, str] = {
    "rule_text": "rule_text",
    "doc_type": "doc_type",
    "check_category": "check_category",
    "tolerance_params": "tolerance",
    "condition": "structure.condition",
    "exceptions": "structure.exceptions",
    "operator": "structure.assertion.operator",
}
# 明确不支持写回的边属性（派生/本体层属性）：编辑只留在图谱里，写日志告知
_EDGE_PROPS_NOT_WRITTEN_BACK = frozenset(
    {"layer", "low_confidence", "confidence", "aggregate", "currency", "unit", "role", "tolerance"}
)


def _edge_rule_ids(
    neo4j: Neo4jClient, graph_id: str, tenant_id: uuid.UUID
) -> dict[tuple[str, str], str]:
    """读图建立 (source, target) → rule_id 索引，供编辑写回定位规则。"""
    try:
        data = neo4j.get_graph_data(graph_id, tenant_id)
    except Exception:  # pragma: no cover - 读图失败不应阻断编辑生效
        logger.warning("读取图谱失败，本次编辑不写回规则数据", exc_info=True)
        return {}
    index: dict[tuple[str, str], str] = {}
    for edge in data.get("edges") or []:
        props = edge.get("properties") or {}
        rule_id = props.get("rule_id")
        if rule_id:
            index[(str(edge.get("source")), str(edge.get("target")))] = str(rule_id)
    return index


def _read_rule_field(rule: Rule, path: str) -> Any:
    if path == "structure.assertion.operator":
        return ((rule.structure or {}).get("assertion") or {}).get("operator")
    if path.startswith("structure."):
        return (rule.structure or {}).get(path.split(".", 1)[1])
    return getattr(rule, path, None)


def _apply_rule_field(rule: Rule, path: str, value: Any) -> None:
    if path == "structure.assertion.operator":
        structure = dict(rule.structure or {})
        assertion = dict(structure.get("assertion") or {})
        assertion["operator"] = value
        structure["assertion"] = assertion
        rule.structure = structure
    elif path.startswith("structure."):
        structure = dict(rule.structure or {})
        structure[path.split(".", 1)[1]] = value
        rule.structure = structure
    else:
        setattr(rule, path, value)


def _write_back_rule_edit(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: Optional[uuid.UUID],
    rule_code: str,
    properties: dict,
    *,
    by_user_id: Optional[uuid.UUID] = None,
) -> list[str]:
    """把图谱边上的规则属性写回 PG，并记入人工修正账本。返回写回的字段路径。"""
    from . import correction_ledger
    from .doc_normalizer import normalize_doc_type, normalize_structure

    stmt = select(Rule).where(Rule.tenant_id == tenant_id)
    if rule_set_id is not None:
        stmt = stmt.where(Rule.rule_set_id == rule_set_id)
    rule = next(
        (r for r in db.execute(stmt).scalars().all() if r.rule_code == rule_code),
        None,
    )
    if rule is None:
        logger.warning(
            "图谱编辑写回：规则集 %s 内未找到规则 %s，本次编辑仅存在于图谱", rule_set_id, rule_code
        )
        return []

    written: list[str] = []
    changes: dict[str, tuple[Any, Any]] = {}
    for prop, value in properties.items():
        field_path = _EDGE_PROP_TO_RULE_FIELD.get(prop)
        if field_path is None:
            continue
        before = _read_rule_field(rule, field_path)
        _apply_rule_field(rule, field_path, value)
        after = _read_rule_field(rule, field_path)
        changes[field_path] = (before, after)
        written.append(field_path)

    untouched = sorted(set(properties).intersection(_EDGE_PROPS_NOT_WRITTEN_BACK))
    if untouched:
        logger.info(
            "图谱编辑写回：规则 %s 的派生属性 %s 不写回（由规则数据派生）",
            rule_code,
            ", ".join(untouched),
        )
    if not written:
        return []

    # 与规则编辑同口径归一：文件类型与结构里的字段名
    if "doc_type" in changes:
        rule.doc_type = (
            normalize_doc_type(db, rule.doc_type, tenant_id=tenant_id) or rule.doc_type
        )
    if any(path.startswith("structure.") for path in written):
        rule.structure = normalize_structure(
            db, rule.structure, rule.doc_type, tenant_id=tenant_id
        )
    for path in written:
        changes[path] = (changes[path][0], _read_rule_field(rule, path))

    try:
        correction_ledger.record_field_changes(
            db,
            tenant_id,
            scope="graph_edit",
            changes=changes,
            rule_set_id=rule.rule_set_id,
            target_type="rule",
            target_id=rule.id,
            doc_type=rule.doc_type,
            check_category=rule.check_category,
            context=rule.rule_text,
            by_user_id=by_user_id,
        )
    except Exception:  # pragma: no cover - 记账失败不影响写回
        logger.warning("图谱编辑记账失败（不影响写回）", exc_info=True)

    db.commit()
    db.refresh(rule)
    logger.info("图谱编辑已写回规则 %s：%s", rule_code, ", ".join(written))
    return written


def backfill_graph_tenant_ownership(
    db: Session,
    neo4j: Optional[Neo4jClient] = None,
) -> dict[str, int]:
    """Backfill legacy graph properties from tenant-owned PostgreSQL snapshots."""
    neo4j = neo4j or get_neo4j_client()
    snapshots = db.execute(
        select(RuleSnapshot).where(RuleSnapshot.graph_id.isnot(None))
    ).scalars().all()
    nodes = 0
    relationships = 0
    known_graph_ids: set[str] = set()
    for snapshot in snapshots:
        graph_id = snapshot.graph_id
        if not graph_id:
            continue
        known_graph_ids.add(graph_id)
        result = neo4j.backfill_graph_tenant(graph_id, snapshot.tenant_id)
        nodes += result["nodes"]
        relationships += result["relationships"]

    orphan_ids = [
        graph_id
        for graph_id in neo4j.list_unowned_graph_ids()
        if graph_id not in known_graph_ids
    ]
    if orphan_ids:
        logger.warning(
            "发现 %d 个无法映射租户的孤儿图谱，已拒绝访问: %s",
            len(orphan_ids),
            ", ".join(orphan_ids[:20]),
        )
    return {
        "nodes": nodes,
        "relationships": relationships,
        "orphan_graphs": len(orphan_ids),
    }
