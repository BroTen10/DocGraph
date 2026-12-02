# -*- coding: utf-8 -*-
"""Task E2.7 / C3：``RuleSetVersion`` → live ``rules`` 的**兼容投影**（不变量⑧）。

职责边界——"投影不可反向成为事实源"的可执行版本：

1. 本模块是 V2 通道下 live ``rules`` 的**唯一写入者**（:func:`project_version`）。
2. 它**只读** ``rule_set_versions`` / ``rule_set_version_items`` / ``rule_revisions`` /
   ``rule_identities``，**绝不写**任何 ``rule_*`` 生命周期表（不可变表也只能新增，
   见 ``migrations/rule_lifecycle_v2.py`` 的 8 个触发器）。
3. 它**不 import** ``app.services.rule_service``：没有 ``update_rule`` / ``delete_rule``
   的代码路径，就不存在"从 live 表反向改事实"的可能（AST 扫描用例钉住这条依赖方向）。
   ``rule_no`` 只**复用** identity 上已经分配好的值，分配动作归发布服务（走既有
   ``rule_service.allocate_rule_no``，E1.4 登记）。
4. :func:`detect_projection_drift` **只报告**（:class:`ProjectionDriftReport`），
   没有任何回写分支：漂移的处置是"重新发布一版"或"人工裁决"，不是就地改版本。

**已知等价缺口（本轮如实登记，不静默）**：canonical AST 的 ``tolerance`` 是
``{"type": "absolute"|"relative", "value": n}``，而旧链路的 ``rules.tolerance`` 是**按
值域键**组织的 ``{"amount_percent"|"weight_kg"|"time_days"|"allow_same_day"}``。
"value=0.05 该落 amount_percent 还是 time_days"**确定性代码判不了**（E2.1 登记：归属
属本体层职责）。投影因此只做**白名单过滤**（:func:`legacy_tolerance_view`）：
旧形状（E1.3/E1.4 投影出来的 legacy 规则）原样保留，canonical 形状落 ``{}`` 并把丢了
哪些键记进 ``provenance.projection.dropped_tolerance_keys``。**不写"金额→amount_percent"
这类人手映射表**——那正是基线禁止的硬编码。

**E3.1 增强（§0-F 真实缺口的修复，登记 E8.4 退役）**：``to_legacy_structure`` 的
``assertion.operator`` 从"canonical 算子原样搬运"改为**查已登记别名表归一**
（:func:`legacy_operator_of`：数值域 ↔ :data:`~app.services.rule_execution_compiler.
LEGACY_OPERATOR_ALIASES`，日期域 ↔ ``LEGACY_DATE_OPERATOR_ALIASES``；日期与否由
``resolve_side_type`` 的值域判定，**不是字段名关键词**）。此前投影产物会让旧图谱引擎
（``graph_builder_service`` → ``COMPARE_TO`` → ``graph_review_service._dispatch_compare``）
把每条 V2 compare 规则判成 ``unverifiable / unsupported_operator``：查表替换修掉了这个
真实缺口；查不到的算子**原样保留**并记进 ``provenance.projection.operator_unnormalized``
（绝不静默改写、绝不抛）。表退役（E8.4）时本函数随之退场。
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models.rule import Rule
from ..models.rule_lifecycle import (
    RuleIdentity,
    RuleRevision,
    RuleSetVersion,
    RuleSetVersionItem,
)
from ..rule_ir.operators import operator_spec, resolve_side_type
from ..rule_ir.schema import EXECUTION_HINTS
from .rule_execution_compiler import (
    LEGACY_DATE_OPERATOR_ALIASES,
    LEGACY_DATE_VALUE_TYPES,
    LEGACY_OPERATOR_ALIASES,
)
from .rule_lifecycle_service import LifecycleValidationError

__all__ = [
    "LEGACY_TOLERANCE_KEYS",
    "PROJECTION_COLUMNS",
    "PROJECTION_KEY",
    "PROJECTION_SCHEMA_VERSION",
    "PROJECTION_SOURCE_TYPE",
    "PROJECTION_TASK_ID",
    "ROUTE_BY_HINT",
    "LegacyToleranceView",
    "ProjectionDrift",
    "ProjectionDriftReport",
    "ProjectionResult",
    "ProjectionRow",
    "build_projection_row",
    "detect_projection_drift",
    "execution_route_of",
    "is_projected_row",
    "legacy_operator_of",
    "legacy_tolerance_view",
    "project_version",
    "projection_documents",
    "to_legacy_structure",
]

PROJECTION_TASK_ID: Final[str] = "E2.7"

#: 投影标记的 schema 版本（进 ``Rule.provenance.projection.version``）。
PROJECTION_SCHEMA_VERSION: Final[int] = 1

#: ``Rule.provenance.source_type``：这一行是**版本投影**，不是旧导入链路写的。
PROJECTION_SOURCE_TYPE: Final[str] = "rule_set_version"

#: ``Rule.provenance`` 里的投影子对象键。
PROJECTION_KEY: Final[str] = "projection"

#: 旧链路 ``rules.tolerance`` 的 4 个合法键（来源：``rule_import_service`` 的
#: tolerance 归一化白名单 + ``rule_conflict_detector`` 的展示口径）。**只做过滤**：
#: 投影不新增键、不改名、不做值域推断。
LEGACY_TOLERANCE_KEYS: Final[tuple[str, ...]] = (
    "amount_percent",
    "weight_kg",
    "time_days",
    "allow_same_day",
)

#: 执行路由标签（Q3）：AST 的 ``execution_hint`` → 静态路由串。
#:
#: 本轮**只出标签、不出计划**：``ExecutionPlan`` 是 E3.1 的产物，``semantic`` / ``hybrid``
#: 没有确定性产物，硬造计划等于造假。标签进 ``RuleRevision.canonical_ast.metadata``
#: （``metadata`` 在 ``UNHASHED_AST_FIELDS``，不影响内容哈希）后由 "每条规则有
#: execution route" 那条不变量机械校验。
ROUTE_BY_HINT: Final[dict[str, str]] = {
    "deterministic": "planner.deterministic.v1",
    "semantic": "planner.semantic.v1",
    "hybrid": "planner.hybrid.v1",
}

#: :func:`project_version` 实际写入的列（**逐列映射表**，§Q4）。
#:
#: 元组是 ``(rules 列名, 来源口径)``。``rule_set_id`` / ``tenant_id`` / ``id`` 是身份列，
#: 由投影按定位键写入，不参与"内容是否漂移"的比较。
PROJECTION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("rule_no", "RuleIdentity.rule_no（发布服务经 allocate_rule_no 分配；投影只复用）"),
    ("rule_text", 'canonical_ast["statement"]'),
    ("doc_type", 'canonical_ast["subject"]["object_type"]（空 ⇒ None；1:1 直映，零别名）'),
    ("check_category", "None（**有意置空**：E3.1 删分派，投影不得把它变回事实源）"),
    ("scenario", "既有行原值；新行 None（不猜；场景留在 provenance.projection）"),
    ("tolerance", "legacy_tolerance_view(canonical_ast)（4 键白名单过滤）"),
    ("enabled", "RuleSetVersionItem.enabled"),
    ("status", '"confirmed"（并写 confirmed_at / confirmed_by：发布即已确认）'),
    ("priority", "既有行原值；新行 100（不改排序语义）"),
    ("confidence", 'canonical_ast["metadata"]["confidence"]["value"]（缺失 ⇒ None）'),
    ("structure", "to_legacy_structure(canonical_ast)（旧审查链路读它；None ⇒ 走 rule_text）"),
    ("scope", 'canonical_ast["subject"]["object_type"] ⇒ {"doc_types": [object_type]}；整批 ⇒ None'),
    ("intents", 'canonical_ast["intents"]（缺失 ⇒ []）'),
    ("defects", "[]（**不搬运 Finding**：缺陷是 rule_findings 的事实，搬运会造第二事实源）"),
    (
        "provenance",
        "投影标记 {source_type, source_version_id, source_revision_id, content_hash, "
        "run_id, projection{...}}（复用既有 provenance 列 ⇒ Rule 表零列变更）",
    ),
)

#: 漂移类别（稳定 ASCII，测试锁定）。
DRIFT_VERSION_MISSING: Final[str] = "version_missing"
DRIFT_MISSING_RULE: Final[str] = "missing_rule"
DRIFT_NOT_PROJECTED: Final[str] = "not_projected"
DRIFT_FOREIGN_VERSION: Final[str] = "foreign_version"
DRIFT_FIELD: Final[str] = "field_drift"
DRIFT_STALE_HASH: Final[str] = "stale_content_hash"
DRIFT_ORPHAN: Final[str] = "orphan_rule"

#: 漂移比较**跳过**的列（保留既有行原值 + 投影时刻的时间戳，非版本可推导）。
_DRIFT_SKIPPED_COLUMNS: Final[frozenset[str]] = frozenset(
    {"id", "tenant_id", "rule_set_id", "scenario", "priority", "created_at", "updated_at"}
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _text(value: Any) -> str:
    return str(value or "").strip()


def _side_of(ast: Mapping[str, Any], key: str) -> dict[str, Any]:
    side = ast.get(key)
    return dict(side) if isinstance(side, Mapping) else {}


def _doc_type_of(side: Mapping[str, Any]) -> str | None:
    return _text(side.get("object_type") or side.get("doc_type")) or None


def legacy_operator_of(ast: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """canonical ``operator`` → ``(写进旧结构的算子, 未归一的 canonical 算子)``。

    **§0-F 真实缺口的修复**（E3.1 登记，E8.4 退役）：canonical 算子（``le`` / ``ge`` / …）
    与旧引擎 ``_dispatch_compare`` 认识的 9 个中文分支**不是同一套词**；不归一的投影会让
    旧图谱引擎把每条 V2 compare 规则判成 ``unverifiable / unsupported_operator``。

    实现纪律（**只查表、零业务分支**）：

    - 表就是编译器里**已登记**的 :data:`LEGACY_OPERATOR_ALIASES` /
      :data:`LEGACY_DATE_OPERATOR_ALIASES`（keys 与 ``doc_normalizer`` 对账，见
      ``tests/test_rule_execution_compiler.py``）；本模块**不新增别名、不做值域猜测**；
    - 日期域与数值域**分开**：值域由 :func:`resolve_side_type` 判定（与编译器同一条
      文档化顺序），任一侧是 ``date`` / ``datetime`` ⇒ 走日期细化表（``le`` ⇒ 时间不晚于），
      否则走通用表（``le`` ⇒ 不大于）；日期细化表未登记该算子时回落通用表（与编译器同序）；
    - **查不到 ⇒ 原样返回**（第二个返回值即"未归一"的 canonical 算子），由调用方
      记进 ``provenance.projection.operator_unnormalized``：绝不静默改写、绝不抛。
    """

    if not isinstance(ast, Mapping):
        return None, None
    operator = _text(ast.get("operator")) or None
    if operator is None:
        return None, None
    spec = operator_spec(operator)
    currency = _text(ast.get("currency")) or None
    subject_type = resolve_side_type(
        ast.get("subject") if isinstance(ast.get("subject"), Mapping) else None,
        currency=currency,
        operator=spec,
    ).value_type
    object_type = resolve_side_type(
        ast.get("object") if isinstance(ast.get("object"), Mapping) else None,
        currency=currency,
        operator=spec,
    ).value_type
    is_date = (
        subject_type in LEGACY_DATE_VALUE_TYPES or object_type in LEGACY_DATE_VALUE_TYPES
    )
    if is_date and operator in LEGACY_DATE_OPERATOR_ALIASES:
        return LEGACY_DATE_OPERATOR_ALIASES[operator], None
    alias = LEGACY_OPERATOR_ALIASES.get(operator)
    if alias is None:
        return operator, operator
    return alias, None


def execution_route_of(ast: Mapping[str, Any]) -> str | None:
    """``execution_hint`` → 静态路由标签；非法/缺失 ⇒ ``None``（不猜、不回落）。"""

    hint = _text(ast.get("execution_hint")) if isinstance(ast, Mapping) else ""
    if hint not in EXECUTION_HINTS:
        return None
    return ROUTE_BY_HINT[hint]


# ============================================================================
# ① 纯函数：格式适配器（零业务字面量、零判定）
# ============================================================================


@dataclass(frozen=True)
class LegacyToleranceView:
    """``rules.tolerance`` 的投影视图（白名单过滤 + **丢弃记账**）。"""

    tolerance: Mapping[str, Any] = field(default_factory=dict)
    dropped_keys: tuple[str, ...] = ()
    #: 输入是 canonical 形状（``{"type", "value", ...}``）而**一个键都没能落**：
    #: 不是"没有容差"，是"格式对不上"。发布门/审查侧据此区分两种情况。
    canonical_unmapped: bool = False


def legacy_tolerance_view(ast: Mapping[str, Any] | None) -> LegacyToleranceView:
    """canonical AST（或其 ``tolerance`` 子对象）→ 旧链路 4 键容差视图。

    入参既可以是 AST（读 ``ast["tolerance"]``），也可以直接是 tolerance 映射。
    只做三件事：白名单过滤、非空值保留、丢键记账。**不做值域推断、不写别名表。**
    """

    if not isinstance(ast, Mapping):
        return LegacyToleranceView()
    raw: Any = ast.get("tolerance") if "tolerance" in ast else ast
    if not isinstance(raw, Mapping):
        return LegacyToleranceView()
    tolerance: dict[str, Any] = {}
    for key in LEGACY_TOLERANCE_KEYS:
        if key not in raw:
            continue
        value = raw[key]
        if value is None:
            continue
        tolerance[key] = value
    dropped = tuple(sorted(str(key) for key in raw if key not in LEGACY_TOLERANCE_KEYS))
    canonical = dropped and not tolerance
    return LegacyToleranceView(
        tolerance=tolerance, dropped_keys=dropped, canonical_unmapped=bool(canonical)
    )


def _clause_list(value: Any) -> list[Any]:
    """旧链路的 ``condition`` / ``exceptions`` 只认列表（dict 包一层，标量不编造）。"""

    if value in (None, "", [], {}):
        return []
    if isinstance(value, Mapping):
        return [dict(value)]
    if isinstance(value, (list, tuple)):
        return [dict(item) if isinstance(item, Mapping) else item for item in value]
    return [value]


def to_legacy_structure(
    ast: Mapping[str, Any] | None, *, tolerance: LegacyToleranceView | None = None
) -> dict[str, Any] | None:
    """canonical AST → 旧链路 ``rules.structure``（``{condition, assertion, requirement, exceptions}``）。

    契约来源是**读旧消费者**（``graph_builder_service`` 的 ``_convert_assertion_rule`` /
    ``_requirement_items`` 与 ``rule_shadow_adapter.project_legacy_rule`` 的 Tier 判定），
    不是猜测：

    - ``assertion.source/target`` 读 ``doc_type`` / ``field``：``doc_type`` 是
      ``object_type`` 的**已登记 legacy 别名**（E2.1：compiler 模式告警，E8.4 后退场），
      这里做的是 1:1 结构别名，不是业务映射；
    - ``assertion.operator`` 经 :func:`legacy_operator_of` **查表归一**为旧引擎
      ``_dispatch_compare`` 认识的拼写（E3.1 增强；查不到原样保留并由调用方记进
      ``provenance.projection.operator_unnormalized``）；
    - ``assertion.tolerance`` 是旧链路的**标量**口径（取 ``amount_percent``）；
    - ``requirement.items`` 读 ``doc_type`` / ``field`` / ``must``；
    - 任何一侧都凑不出内容时返回 ``None``：旧链路据此走 ``rule_text`` 兼容路径，
      **不伪造空结构**（空 dict 会被旧链路当成"有结构但缺字段"而抛错）。
    """

    if not isinstance(ast, Mapping):
        return None
    obligation = _text(ast.get("obligation"))
    subject = _side_of(ast, "subject")
    obj = _side_of(ast, "object")
    condition = _clause_list(ast.get("condition"))
    exceptions = _clause_list(ast.get("exceptions"))
    view = tolerance if tolerance is not None else legacy_tolerance_view(ast)

    structure: dict[str, Any] = {}

    assertion: dict[str, Any] = {}
    if obligation == "compare":
        source: dict[str, Any] = {}
        target: dict[str, Any] = {}
        src_doc = _doc_type_of(subject)
        tgt_doc = _doc_type_of(obj)
        if src_doc:
            source["doc_type"] = src_doc
        if _text(subject.get("field")):
            source["field"] = _text(subject.get("field"))
        if tgt_doc:
            target["doc_type"] = tgt_doc
        if _text(obj.get("field")):
            target["field"] = _text(obj.get("field"))
        operator = _text(ast.get("operator"))
        if operator:
            legacy_operator, _unnormalized = legacy_operator_of(ast)
            assertion["operator"] = legacy_operator or operator
        if source:
            assertion["source"] = source
        if target:
            assertion["target"] = target
        if assertion:
            assertion["tolerance"] = view.tolerance.get("amount_percent", 0) or 0
            for key in ("aggregate", "currency", "unit"):
                value = ast.get(key)
                if value not in (None, "", [], {}):
                    assertion[key] = value
            structure["assertion"] = assertion

    requirement: dict[str, Any] = {}
    if obligation == "require":
        items: list[dict[str, Any]] = []
        for raw in ast.get("evidence_requirements") or ():
            if not isinstance(raw, Mapping):
                continue
            item: dict[str, Any] = {}
            doc = _text(raw.get("object_type") or raw.get("doc_type"))
            if doc:
                item["doc_type"] = doc
            if _text(raw.get("field")):
                item["field"] = _text(raw.get("field"))
            if _text(raw.get("must")):
                item["must"] = _text(raw.get("must"))
            if item:
                items.append(item)
        if items:
            requirement["items"] = items
            structure["requirement"] = requirement

    if condition:
        structure["condition"] = condition
    if exceptions:
        structure["exceptions"] = exceptions
    return structure or None


# ============================================================================
# ② 逐列映射（纯函数）
# ============================================================================


@dataclass(frozen=True)
class ProjectionRow:
    """一条投影的目标列取值（**纯函数产物**，不碰会话）。"""

    rule_no: int
    rule_text: str
    doc_type: str | None
    #: **恒为 None**（构造点显式传 ``None``）：E3.1 要删掉 check_category 业务分派，
    #: 投影不得把它变回事实源。
    check_category: None
    scenario: str | None
    tolerance: dict[str, Any]
    enabled: bool
    status: str
    priority: int
    confidence: float | None
    structure: dict[str, Any] | None
    scope: dict[str, Any] | None
    intents: list[Any]
    defects: list[Any]
    provenance: dict[str, Any]
    execution_route: str | None
    dropped_tolerance_keys: tuple[str, ...]

    def columns(self) -> dict[str, Any]:
        """除身份列（``id`` / ``tenant_id`` / ``rule_set_id``）外的全部列。"""

        return {
            "rule_no": self.rule_no,
            "rule_text": self.rule_text,
            "doc_type": self.doc_type,
            "check_category": self.check_category,
            "scenario": self.scenario,
            "tolerance": self.tolerance,
            "enabled": self.enabled,
            "status": self.status,
            "priority": self.priority,
            "confidence": self.confidence,
            "structure": self.structure,
            "scope": self.scope,
            "intents": self.intents,
            "defects": self.defects,
            "provenance": self.provenance,
        }


def build_projection_row(
    ast: Mapping[str, Any],
    *,
    rule_no: int,
    rule_key: str,
    revision_id: uuid.UUID,
    version: RuleSetVersion,
    enabled: bool = True,
    existing: Rule | None = None,
    actor: str | None = None,
    now: datetime | None = None,
) -> ProjectionRow:
    """按 :data:`PROJECTION_COLUMNS` 把一条修订映射成 ``rules`` 列取值（纯函数）。

    ``existing`` 给定时沿用它的 ``scenario`` / ``priority``（"不猜、不改排序语义"）；
    ``None`` 表示这是新行 ⇒ ``scenario=None`` / ``priority=100``。
    """

    if not isinstance(ast, Mapping):
        raise LifecycleValidationError(
            f"修订 AST 必须是映射，实际 {type(ast).__name__}",
            code="projection_ast_invalid",
        )
    subject = _side_of(ast, "subject")
    doc_type = _doc_type_of(subject)
    tolerance_view = legacy_tolerance_view(ast)
    structure = to_legacy_structure(ast, tolerance=tolerance_view)
    statement = _text(ast.get("statement"))
    metadata = ast.get("metadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    confidence_block = metadata.get("confidence")
    confidence: float | None = None
    if isinstance(confidence_block, Mapping):
        raw_confidence = confidence_block.get("value")
        if isinstance(raw_confidence, bool) or not isinstance(raw_confidence, (int, float)):
            confidence = None
        else:
            confidence = float(raw_confidence)
    elif isinstance(confidence_block, (int, float)) and not isinstance(confidence_block, bool):
        confidence = float(confidence_block)

    intents_raw = ast.get("intents")
    intents = [item for item in intents_raw] if isinstance(intents_raw, (list, tuple)) else []

    at = (now or _utcnow()).isoformat()
    # **幂等**：同一版本、同一修订重复投影时，沿用既有标记（含原 ``at`` / ``actor``），
    # 否则每次重放都会因为时间戳不同而把 ``provenance`` 判成"变了" ⇒ 假 updated、
    # 假漂移。内容真的变了（换版本 / 换修订）才写新标记。
    same_projection = (
        existing is not None
        and projected_version_id(existing) == str(version.id)
        and str(
            (existing.provenance or {}).get("source_revision_id")
            if isinstance(existing.provenance, Mapping)
            else ""
        )
        == str(revision_id)
    )
    if same_projection:
        marker = dict(existing.provenance or {})
    else:
        marker = {
            "source_type": PROJECTION_SOURCE_TYPE,
            "source_version_id": str(version.id),
            "source_version_no": int(version.version_no),
            "source_revision_id": str(revision_id),
            "source_rule_key": rule_key,
            "content_hash": str(version.content_hash),
            "run_id": str(version.publish_run_id) if version.publish_run_id else None,
            PROJECTION_KEY: {
                "version": PROJECTION_SCHEMA_VERSION,
                "task": PROJECTION_TASK_ID,
                "at": at,
                "actor": actor,
                "execution_route": execution_route_of(ast),
                # 登记契约（Q2-⑧ / §F-13 / E2.7 交接说明）按 ``provenance.projection.*``
                # 取证这三个身份键；canonical 位置仍是顶层的 ``provenance.*``
                # （读侧与漂移检测只看顶层）。两处同值由
                # ``test_projection_row_maps_every_declared_column`` 钉住。
                "source_version_id": str(version.id),
                "source_revision_id": str(revision_id),
                "content_hash": str(version.content_hash),
                "scenario_preserved": existing is not None,
                "priority_preserved": existing is not None,
                "dropped_tolerance_keys": list(tolerance_view.dropped_keys),
                "canonical_tolerance_unmapped": bool(tolerance_view.canonical_unmapped),
                # §0-F 修复的可审计面：canonical 算子**没能**查到已登记 legacy 别名时，
                # 这里原样记下它（``structure.assertion.operator`` 也保持原样）。
                "operator_unnormalized": legacy_operator_of(ast)[1],
            },
        }

    return ProjectionRow(
        rule_no=int(rule_no),
        rule_text=statement,
        doc_type=doc_type,
        check_category=None,
        scenario=(existing.scenario if existing is not None else None),
        tolerance=dict(tolerance_view.tolerance),
        enabled=bool(enabled),
        status="confirmed",
        priority=(
            int(existing.priority)
            if existing is not None and isinstance(existing.priority, int)
            else 100
        ),
        confidence=confidence,
        structure=structure,
        scope={"doc_types": [doc_type]} if doc_type else None,
        intents=intents,
        defects=[],
        provenance=marker,
        execution_route=execution_route_of(ast),
        dropped_tolerance_keys=tolerance_view.dropped_keys,
    )


def projection_documents(ast: Mapping[str, Any] | None) -> dict[str, Any]:
    """投影的**只读物化**：``RuleRevision`` → 可比较的列取值（漂移检测 / 测试共用）。

    与 :func:`build_projection_row` 同一口径，但不需要 ``version`` / ``rule_no``
    ——只回答"这一版 AST 投影出来应该长什么样"。
    """

    if not isinstance(ast, Mapping):
        return {}
    tolerance_view = legacy_tolerance_view(ast)
    subject = _side_of(ast, "subject")
    doc_type = _doc_type_of(subject)
    return {
        "rule_text": _text(ast.get("statement")),
        "doc_type": doc_type,
        "check_category": None,
        "tolerance": dict(tolerance_view.tolerance),
        "structure": to_legacy_structure(ast, tolerance=tolerance_view),
        "scope": {"doc_types": [doc_type]} if doc_type else None,
        "defects": [],
    }


def is_projected_row(rule: Rule) -> bool:
    """这一行是不是 V2 兼容投影写出来的（**不是** legacy 导入/回填）。"""

    provenance = rule.provenance
    if not isinstance(provenance, Mapping):
        return False
    return str(provenance.get("source_type") or "") == PROJECTION_SOURCE_TYPE


def _projection_marker(rule: Rule) -> Mapping[str, Any]:
    provenance = rule.provenance
    if not isinstance(provenance, Mapping):
        return {}
    marker = provenance.get(PROJECTION_KEY)
    return marker if isinstance(marker, Mapping) else {}


def projected_version_id(rule: Rule) -> str | None:
    """这一行是**哪个版本**投出来的（无标记 ⇒ ``None``）。

    canonical 位置是 ``provenance.source_version_id``（表达式索引只认它）；
    ``provenance.projection.source_version_id`` 是登记契约里的同值别名，这里一并接受。
    """

    provenance = rule.provenance
    if not isinstance(provenance, Mapping):
        return None
    value = provenance.get("source_version_id")
    if not value:
        value = _projection_marker(rule).get("source_version_id")
    return str(value) if value else None


# ============================================================================
# ③ 写侧：版本 → live rules（唯一写入者；只 flush，绝不 commit）
# ============================================================================


@dataclass(frozen=True)
class ProjectionResult:
    """一次投影的计数（发布事务把它写进审计 / 响应）。"""

    version_id: uuid.UUID
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    disabled: int = 0
    groups_skipped: int = 0
    created_rule_ids: tuple[uuid.UUID, ...] = ()
    updated_rule_ids: tuple[uuid.UUID, ...] = ()
    disabled_rule_ids: tuple[uuid.UUID, ...] = ()

    @property
    def touched(self) -> int:
        return self.created + self.updated + self.disabled


def _load_version(db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID) -> RuleSetVersion:
    row = db.execute(
        select(RuleSetVersion).where(
            RuleSetVersion.tenant_id == tenant_id, RuleSetVersion.id == version_id
        )
    ).scalar_one_or_none()
    if row is None:
        raise LifecycleValidationError(
            f"版本不存在: {version_id}", code="projection_version_not_found"
        )
    return row


def _load_rule_items(
    db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID
) -> list[RuleSetVersionItem]:
    return list(
        db.execute(
            select(RuleSetVersionItem)
            .where(
                RuleSetVersionItem.tenant_id == tenant_id,
                RuleSetVersionItem.rule_set_version_id == version_id,
            )
            .order_by(RuleSetVersionItem.ordinal.asc())
        )
        .scalars()
        .all()
    )


def _live_row(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID, rule_no: int
) -> Rule | None:
    return db.execute(
        select(Rule).where(
            Rule.tenant_id == tenant_id,
            Rule.rule_set_id == rule_set_id,
            Rule.rule_no == int(rule_no),
        )
    ).scalar_one_or_none()


def _apply(rule: Rule, columns: Mapping[str, Any]) -> list[str]:
    """把目标列写进 ORM 行，返回**真正变化**的列名（顺序固定，便于断言）。"""

    changed: list[str] = []
    for key, value in columns.items():
        current = getattr(rule, key)
        if current == value:
            continue
        setattr(rule, key, value)
        changed.append(key)
    return changed


def project_version(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
    actor: str | None = None,
    now: datetime | None = None,
) -> ProjectionResult:
    """把版本成员投影到 live ``rules``（幂等：同版本重复投影零变化）。

    - **只 INSERT / UPDATE ``rules``**：``rule_no`` 取 identity 上已分配的值
      （分配归发布服务走 ``allocate_rule_no``，E1.4 登记）；
    - **不 commit、不 flush 生命周期表**：事务归调用方（发布路由）；
    - 版本里没有、但上一版投影出来的行 ⇒ ``enabled=False`` + ``disabled_by_version_id``
      （"版本＝事实源"：本版没有的规则不得继续在旧链路里生效）；
    - 分组项**不投影**（``rules`` 表没有分组表示），只计数上报，不静默。
    """

    version = _load_version(db, tenant_id=tenant_id, version_id=version_id)
    items = _load_rule_items(db, tenant_id=tenant_id, version_id=version_id)
    if not items:
        raise LifecycleValidationError(
            f"版本 {version_id} 没有成员，无法投影", code="projection_version_empty"
        )

    at = now or _utcnow()
    created_ids: list[uuid.UUID] = []
    updated_ids: list[uuid.UUID] = []
    disabled_ids: list[uuid.UUID] = []
    unchanged = 0
    groups_skipped = 0
    expected_nos: set[int] = set()

    for item in items:
        if not item.enabled:
            continue
        if item.rule_revision_id is None:
            groups_skipped += 1
            continue
        revision = db.execute(
            select(RuleRevision).where(
                RuleRevision.tenant_id == tenant_id,
                RuleRevision.id == item.rule_revision_id,
            )
        ).scalar_one_or_none()
        if revision is None:
            raise LifecycleValidationError(
                f"版本成员引用的修订不存在: {item.rule_revision_id}",
                code="projection_revision_missing",
            )
        identity = db.execute(
            select(RuleIdentity).where(
                RuleIdentity.tenant_id == tenant_id,
                RuleIdentity.id == revision.rule_identity_id,
            )
        ).scalar_one_or_none()
        if identity is None or identity.rule_no is None:
            raise LifecycleValidationError(
                f"修订 {revision.id} 的身份没有 rule_no（发布服务必须先分配）",
                code="projection_rule_no_missing",
            )
        rule_no = int(identity.rule_no)
        expected_nos.add(rule_no)
        existing = _live_row(
            db, tenant_id=tenant_id, rule_set_id=version.rule_set_id, rule_no=rule_no
        )
        row = build_projection_row(
            revision.canonical_ast,
            rule_no=rule_no,
            rule_key=str(identity.rule_key),
            revision_id=revision.id,
            version=version,
            enabled=bool(item.enabled),
            existing=existing,
            actor=actor,
            now=at,
        )
        if existing is None:
            rule = Rule(
                tenant_id=tenant_id,
                rule_set_id=version.rule_set_id,
                **row.columns(),
            )
            rule.confirmed_at = at
            rule.confirmed_by = actor
            db.add(rule)
            db.flush()
            created_ids.append(rule.id)
            continue
        changed = _apply(existing, row.columns())
        if changed:
            updated_ids.append(existing.id)
        else:
            unchanged += 1

    # 上一版投影出来、本版不再包含的行 ⇒ 停用（不删除：行是审计事实）
    stale = (
        db.execute(
            select(Rule).where(
                Rule.tenant_id == tenant_id,
                Rule.rule_set_id == version.rule_set_id,
                Rule.enabled.is_(True),
            )
        )
        .scalars()
        .all()
    )
    for rule in stale:
        if int(rule.rule_no) in expected_nos:
            continue
        if not is_projected_row(rule):
            continue  # 旧导入链路写的行不归本投影管（"触即迁"，不做批量停用）
        if projected_version_id(rule) == str(version.id):
            continue
        provenance = dict(rule.provenance or {})
        provenance[PROJECTION_KEY] = {
            **_projection_marker(rule),
            "disabled_by_version_id": str(version.id),
            "disabled_at": at.isoformat(),
        }
        rule.provenance = provenance
        rule.enabled = False
        disabled_ids.append(rule.id)

    db.flush()
    return ProjectionResult(
        version_id=version.id,
        created=len(created_ids),
        updated=len(updated_ids),
        unchanged=unchanged,
        disabled=len(disabled_ids),
        groups_skipped=groups_skipped,
        created_rule_ids=tuple(created_ids),
        updated_rule_ids=tuple(updated_ids),
        disabled_rule_ids=tuple(disabled_ids),
    )


# ============================================================================
# ④ 漂移检测（**只报告，绝不回写**）
# ============================================================================


@dataclass(frozen=True)
class ProjectionDrift:
    """一条漂移事实。"""

    kind: str
    rule_no: int | None = None
    revision_id: uuid.UUID | None = None
    columns: tuple[str, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProjectionDriftReport:
    """漂移报告（**只读**；没有任何回写字段或方法）。"""

    tenant_id: uuid.UUID
    version_id: uuid.UUID
    checked: int = 0
    entries: tuple[ProjectionDrift, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.entries

    @property
    def kinds(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(entry.kind for entry in self.entries))


def _marker_expected(version: RuleSetVersion, revision: RuleRevision, rule_key: str) -> dict[str, Any]:
    """标记里**可由版本推导**的那部分（时间戳/actor 不参与比较）。"""

    return {
        "source_type": PROJECTION_SOURCE_TYPE,
        "source_version_id": str(version.id),
        "source_revision_id": str(revision.id),
        "content_hash": str(version.content_hash),
        "source_rule_key": rule_key,
    }


def detect_projection_drift(
    db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID
) -> ProjectionDriftReport:
    """比较"版本应该投影成什么"与"live ``rules`` 现在是什么"（**只报告**）。

    覆盖 7 类事实（每类都有稳定 kind）：

    - ``version_missing``：版本行不存在（调用方给了错误 id）；
    - ``missing_rule``：版本成员在 live 表里没有对应行；
    - ``not_projected``：行存在但**没有**投影标记（被人换成了手工/旧链路写法）；
    - ``foreign_version``：标记指向**别的**版本（版本撕裂）；
    - ``field_drift``：映射列与版本口径不一致（含 ``check_category`` 被写回值、
      ``defects`` 被塞了缺陷）；
    - ``stale_content_hash``：标记里的版本哈希与当前版本哈希不一致；
    - ``orphan_rule``：行标着"来自本版本"但版本成员里没有它。

    **绝不回写**：本函数只 ``SELECT``。
    """

    version = db.execute(
        select(RuleSetVersion).where(
            RuleSetVersion.tenant_id == tenant_id, RuleSetVersion.id == version_id
        )
    ).scalar_one_or_none()
    if version is None:
        return ProjectionDriftReport(
            tenant_id=tenant_id,
            version_id=version_id,
            entries=(ProjectionDrift(kind=DRIFT_VERSION_MISSING),),
        )

    items = _load_rule_items(db, tenant_id=tenant_id, version_id=version_id)
    entries: list[ProjectionDrift] = []
    expected_nos: set[int] = set()
    checked = 0
    for item in items:
        if item.rule_revision_id is None:
            continue
        revision = db.execute(
            select(RuleRevision).where(
                RuleRevision.tenant_id == tenant_id,
                RuleRevision.id == item.rule_revision_id,
            )
        ).scalar_one_or_none()
        if revision is None:
            continue
        identity = db.execute(
            select(RuleIdentity).where(
                RuleIdentity.tenant_id == tenant_id,
                RuleIdentity.id == revision.rule_identity_id,
            )
        ).scalar_one_or_none()
        if identity is None or identity.rule_no is None:
            continue
        rule_no = int(identity.rule_no)
        expected_nos.add(rule_no)
        checked += 1
        rule = _live_row(
            db, tenant_id=tenant_id, rule_set_id=version.rule_set_id, rule_no=rule_no
        )
        if rule is None:
            entries.append(
                ProjectionDrift(kind=DRIFT_MISSING_RULE, rule_no=rule_no, revision_id=revision.id)
            )
            continue
        provenance = rule.provenance if isinstance(rule.provenance, Mapping) else {}
        if str(provenance.get("source_type") or "") != PROJECTION_SOURCE_TYPE:
            entries.append(
                ProjectionDrift(kind=DRIFT_NOT_PROJECTED, rule_no=rule_no, revision_id=revision.id)
            )
            continue
        expected_marker = _marker_expected(version, revision, str(identity.rule_key))
        if str(provenance.get("source_version_id") or "") != str(version.id):
            entries.append(
                ProjectionDrift(
                    kind=DRIFT_FOREIGN_VERSION,
                    rule_no=rule_no,
                    revision_id=revision.id,
                    details={"actual_version_id": provenance.get("source_version_id")},
                )
            )
        if str(provenance.get("content_hash") or "") != str(version.content_hash):
            entries.append(
                ProjectionDrift(
                    kind=DRIFT_STALE_HASH,
                    rule_no=rule_no,
                    revision_id=revision.id,
                    details={
                        "expected": str(version.content_hash),
                        "actual": provenance.get("content_hash"),
                    },
                )
            )
        expected = projection_documents(revision.canonical_ast)
        for key, value in expected_marker.items():
            if provenance.get(key) != value:
                entries.append(
                    ProjectionDrift(
                        kind=DRIFT_FIELD,
                        rule_no=rule_no,
                        revision_id=revision.id,
                        columns=(f"provenance.{key}",),
                        details={"expected": value, "actual": provenance.get(key)},
                    )
                )
        drifted: list[str] = []
        for key, value in expected.items():
            if key in _DRIFT_SKIPPED_COLUMNS:
                continue
            if getattr(rule, key) != value:
                drifted.append(key)
        if drifted:
            entries.append(
                ProjectionDrift(
                    kind=DRIFT_FIELD,
                    rule_no=rule_no,
                    revision_id=revision.id,
                    columns=tuple(sorted(drifted)),
                )
            )

    for rule in (
        db.execute(
            select(Rule).where(
                Rule.tenant_id == tenant_id,
                Rule.rule_set_id == version.rule_set_id,
            )
        )
        .scalars()
        .all()
    ):
        marker = _projection_marker(rule)
        if projected_version_id(rule) != str(version.id):
            continue
        if int(rule.rule_no) in expected_nos:
            continue
        entries.append(
            ProjectionDrift(
                kind=DRIFT_ORPHAN,
                rule_no=int(rule.rule_no),
                details={"disabled_by_version_id": marker.get("disabled_by_version_id")},
            )
        )

    return ProjectionDriftReport(
        tenant_id=tenant_id, version_id=version.id, checked=checked, entries=tuple(entries)
    )
