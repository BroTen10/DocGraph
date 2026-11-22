# -*- coding: utf-8 -*-
"""Task E5.1：``ExtractionPlan`` 的**结构契约**（只有三件事，零 DB / 零 LLM / 零 IO）。

1. **LLM 出参契约**（``evidence_planner.needs.{system,user}`` 的唯一合法响应形状）：
   ``extra="forbid"``（多一个键整段输出不可用 ⇒ 降级，绝不静默丢字段）；
   每个输入 ``need_key`` **恰好出现一次**（漏项与重项都由调用方记账并降级）；
   ``doc_types`` / ``field_concepts`` / ``currency`` / ``unit`` / ``aggregate``
   **只能重述或细化 AST/本体已有取值**，新概念必须放进 ``novel_concepts``
   （登记 E6.3 走 E2.6 通道——**E5.1 不得自建别名表**，红线 1）。
2. **完成条件闭键**：need 级 **9 键**、计划级 **5 键**（``extra="forbid"`` 的等价物是
   本模块的键元组 + 测试断言键集恒等）。E4.4 登记给 E5 的四条硬契约逐条落键：
   ``gate.require_gate_ran``（legacy_projection / 缺 ``stats.quality`` ⇒ **没查过**）、
   ``legacy.projection_status="not_found"``（**没查过 ≠ 票面没有**）、
   ``scope.container_page_suppressed_when_page_count_zero``（``page_count==0`` 抑制容器页号）、
   ``scope.page_rows_only_when_page_has_rows``（页行只存在于有行内容的页）。
3. **值域映射**：``value_type``（``rule_ir.VALUE_TYPES`` 13 值）→ ``fact_type``
   （``models.evidence.FACT_TYPES`` 8 值），**全域满射**（测试断言定义域 == 13 值）。

领域中立：本模块不写任何业务字面量、不写黄金集标识符、不含关键词/模板表。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..models.evidence import FACT_STATUSES, FACT_TYPES
from ..rule_ir import AGGREGATES, VALUE_TYPES
from ..rule_ir.schema import CURRENCY_RE, NEED_ID_RE, UNIT_RE

#: 计划 schema 版本（进 ``extraction_plans.schema_version``；升版 ⇒ 新行 + 旧行 superseded）。
PLAN_SCHEMA_VERSION: Final[str] = "1.0"

#: 完成条件自身的 schema 版本（进 ``completion_condition.schema_version``）。
COMPLETION_CONDITION_VERSION: Final[str] = "evidence_plan/1"

#: 计划级完成条件的闭键（5 键）。
PLAN_COMPLETION_CONDITION_KEYS: Final[tuple[str, ...]] = (
    "schema_version",
    "satisfied_when",
    "unresolved_policy",
    "escalate_when",
    "non_terminal_statuses",
)

#: 计划级完成条件的固定取值（确定性，不做概率/阈值猜测）。
PLAN_SATISFIED_WHEN: Final[str] = "all_needs_satisfied"
PLAN_UNRESOLVED_POLICY: Final[str] = "awaiting_evidence"
PLAN_ESCALATE_WHEN: Final[str] = "any_need_escalated"
PLAN_NON_TERMINAL_STATUSES: Final[tuple[str, ...]] = ("open",)

#: need 级完成条件的闭键（9 键）。
#:
#: **顺序只描述本模块的构造顺序**：完成条件以 JSONB 落库，PostgreSQL 的 ``jsonb``
#: **不保留键序** ⇒ 消费方（E5.4 / E6.1）必须**按键取值**、只可断言键集，绝不依赖键序。
COMPLETION_CONDITION_KEYS: Final[tuple[str, ...]] = (
    "schema_version",
    "accept",
    "value",
    "scope",
    "insufficient",
    "escalate",
    "gate",
    "legacy",
    "ontology",
)

#: ``accept`` 子键（2 键）：接受哪些 fact 状态 + 最低置信度（``None`` = 不猜阈值）。
ACCEPT_KEYS: Final[tuple[str, ...]] = ("status_in", "min_confidence")

#: ``value`` 子键（5 键）：事实值域与归一化口径（``declare`` = 只声明不换算）。
VALUE_KEYS: Final[tuple[str, ...]] = (
    "fact_type",
    "currency",
    "unit",
    "aggregate",
    "normalization",
)

#: ``scope`` 子键（5 键；后两键逐条承接 E4.4 的页轴契约）。
SCOPE_KEYS: Final[tuple[str, ...]] = (
    "fields",
    "doc_types",
    "page_scope",
    "container_page_suppressed_when_page_count_zero",
    "page_rows_only_when_page_has_rows",
)

#: ``insufficient`` / ``escalate`` 子键（各 1 键）。
STATUS_SET_KEYS: Final[tuple[str, ...]] = ("status_in",)

#: ``gate`` 子键（2 键）：门没跑过绝不 ready + 禁止"以阻塞码代替没查过"。
GATE_KEYS: Final[tuple[str, ...]] = ("require_gate_ran", "forbid_blocking_codes")

#: ``legacy`` 子键（1 键）：只被 legacy 覆盖的字段 ⇒ ``not_found``（**没查过**）。
LEGACY_KEYS: Final[tuple[str, ...]] = ("projection_status",)

#: ``ontology`` 子键（1 键）：``provisional_active`` 目标必须走验证门。
ONTOLOGY_KEYS: Final[tuple[str, ...]] = ("require_verification_gate",)

#: 归一化口径（与 ``rule_execution_compiler.NORMALIZATION_MODE`` 同值：只声明不换算）。
NORMALIZATION_DECLARE: Final[str] = "declare"

#: 页轴口径：需求默认是文档级（页号只在可证时给出，由 E5.2/E5.4 消费）。
PAGE_SCOPE_DOCUMENT: Final[str] = "document"

#: ``accept.status_in``：只有"观察到的候选"才配被接受（``absent`` / ``not_found`` 是裁决，
#: 不是候选——它们绝不能当"找到证据"）。
ACCEPT_STATUSES: Final[tuple[str, ...]] = ("present",)

#: ``insufficient.status_in``：**没查过 / 查不全**（绝不等于"票面没有"）。
INSUFFICIENT_STATUSES: Final[tuple[str, ...]] = (
    "absent",
    "not_found",
    "illegible",
    "truncated",
    "unprocessed",
    "conflicting",
)

#: ``escalate.status_in``：需要**定向重读**（E5.2）的两态。
ESCALATE_STATUSES: Final[tuple[str, ...]] = ("conflicting", "illegible")

#: ``legacy.projection_status``：legacy 投影 / 缺 ``stats.quality`` 的 run ⇒ 没查过。
LEGACY_PROJECTION_STATUS: Final[str] = "not_found"

#: ``page_scope`` 的全部合法取值（本版只有文档级；页级计划由 E5.2 的定向重读产生）。
PAGE_SCOPES: Final[tuple[str, ...]] = (PAGE_SCOPE_DOCUMENT,)

#: need 的**角色**闭集（多值；同一 need 可同时是多个角色）。
#: - ``assertion``：``(object_type, field)`` 命中规则的 subject/object 侧；
#: - ``condition``：被 ``condition[].need_ids`` 声明，或该规则有条件闸门而本需求落不到侧上
#:   （闸门字段必须进计划，不能只找断言字段）；
#: - ``exception``：被 ``exceptions[].need_ids`` 声明；
#: - ``declared``：在 ``evidence_requirements`` 里但落不到上面。
NEED_ROLES: Final[tuple[str, ...]] = ("assertion", "condition", "exception", "declared")

#: 风险等级（``models.evidence.RISK_LEVELS`` 的同值再导出，供纯函数使用）。
RISK_LEVELS: Final[tuple[str, ...]] = ("low", "medium", "high")

#: 风险序（合并取 max 用）。
RISK_RANK: Final[Mapping[str, int]] = {"low": 0, "medium": 1, "high": 2}

#: ``value_type`` → ``fact_type`` 的**全域映射**（13 → 8，满射由测试断言）。
#:
#: 说明（都是"值域代数"而非业务表）：
#: ``datetime`` → ``date``（时间点同一检索轴）；``signature`` → ``boolean``（签章问的是
#: **存在性/身份**，不可与金额比较）；``entity_ref`` → ``identifier``（实体引用按标识符找）；
#: ``collection`` → ``text``（集合按文本清单找）；``count`` → ``number``（计数是数字）。
VALUE_TYPE_TO_FACT_TYPE: Final[Mapping[str, str]] = {
    "money": "money",
    "number": "number",
    "quantity": "quantity",
    "duration": "duration",
    "date": "date",
    "datetime": "date",
    "text": "text",
    "identifier": "identifier",
    "boolean": "boolean",
    "signature": "boolean",
    "entity_ref": "identifier",
    "collection": "text",
    "count": "number",
}

#: "文本类"值域（只用于 ``low`` 风险判定；领域中立，不含业务字段名）。
TEXTUAL_VALUE_TYPES: Final[tuple[str, ...]] = ("text", "identifier")

#: ``evidence_requirements[].need_id`` 缺省时派生的键前缀（**内容寻址**，无人工映射表）。
DERIVED_NEED_PREFIX: Final[str] = "need.derived."

#: 派生键取摘要的前若干位（``need.derived.`` + 12 位十六进制 = 25 字符 ≪ 160 列宽）。
DERIVED_NEED_DIGEST_CHARS: Final[int] = 12

#: 语义查询长度上限（防超长提示词 / 超长行）。
MAX_SEMANTIC_QUERY_CHARS: Final[int] = 600

#: 单个 need 的候选文档类型 / 字段概念条数上限（安全阀，不是业务阈值）。
MAX_SCOPE_NAMES: Final[int] = 12

#: 单次响应的 query 条数上限（分批后每批 ≤ 批大小；这里只兜住敌意输出）。
MAX_RESPONSE_QUERIES: Final[int] = 64

__all__ = [
    "PLAN_SCHEMA_VERSION",
    "COMPLETION_CONDITION_VERSION",
    "PLAN_COMPLETION_CONDITION_KEYS",
    "PLAN_SATISFIED_WHEN",
    "PLAN_UNRESOLVED_POLICY",
    "PLAN_ESCALATE_WHEN",
    "PLAN_NON_TERMINAL_STATUSES",
    "COMPLETION_CONDITION_KEYS",
    "ACCEPT_KEYS",
    "VALUE_KEYS",
    "SCOPE_KEYS",
    "STATUS_SET_KEYS",
    "GATE_KEYS",
    "LEGACY_KEYS",
    "ONTOLOGY_KEYS",
    "NORMALIZATION_DECLARE",
    "PAGE_SCOPE_DOCUMENT",
    "PAGE_SCOPES",
    "ACCEPT_STATUSES",
    "INSUFFICIENT_STATUSES",
    "ESCALATE_STATUSES",
    "LEGACY_PROJECTION_STATUS",
    "NEED_ROLES",
    "RISK_LEVELS",
    "RISK_RANK",
    "VALUE_TYPE_TO_FACT_TYPE",
    "TEXTUAL_VALUE_TYPES",
    "DERIVED_NEED_PREFIX",
    "DERIVED_NEED_DIGEST_CHARS",
    "MAX_SEMANTIC_QUERY_CHARS",
    "MAX_SCOPE_NAMES",
    "MAX_RESPONSE_QUERIES",
    "FACT_STATUSES",
    "FACT_TYPES",
    "VALUE_TYPES",
    "PlannerNeedQuery",
    "PlannerNeedsResponse",
]


# ============================================================================
# LLM 出参契约（``extra="forbid"``：多一个键整段不可用）
# ============================================================================


def _clean_names(values: Any, *, limit: int = MAX_SCOPE_NAMES) -> list[str]:
    out: list[str] = []
    for item in values or []:
        text = str(item or "").strip()
        if not text:
            continue
        if len(text) > 120:
            raise ValueError("概念名过长（>120 字符）")
        if text not in out:
            out.append(text)
    if len(out) > limit:
        raise ValueError(f"概念名最多 {limit} 条")
    return out


class PlannerNeedQuery(BaseModel):
    """一条 need 的语义查询（模型只给"怎么找"，不给"要不要找"）。"""

    model_config = ConfigDict(extra="forbid")

    need_key: str
    semantic_query: str
    doc_types: list[str] = Field(default_factory=list)
    field_concepts: list[str] = Field(default_factory=list)
    currency: str | None = None
    unit: str | None = None
    aggregate: str | None = None
    novel_concepts: list[str] = Field(default_factory=list)

    @field_validator("need_key")
    @classmethod
    def _need_key(cls, value: str) -> str:
        text = str(value or "").strip()
        if not NEED_ID_RE.match(text):
            raise ValueError(f"need_key 必须匹配 {NEED_ID_RE.pattern}")
        return text

    @field_validator("semantic_query")
    @classmethod
    def _semantic_query(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("semantic_query 不能为空")
        if len(text) > MAX_SEMANTIC_QUERY_CHARS:
            raise ValueError(f"semantic_query 超过 {MAX_SEMANTIC_QUERY_CHARS} 字符")
        return text

    @field_validator("doc_types", "field_concepts")
    @classmethod
    def _names(cls, value: Any) -> list[str]:
        return _clean_names(value)

    @field_validator("novel_concepts")
    @classmethod
    def _novel(cls, value: Any) -> list[str]:
        # 新概念是"登记给 E6.3 的观察项"，条数上限放宽一倍（本体演进要留空间）
        return _clean_names(value, limit=MAX_SCOPE_NAMES * 2)

    @field_validator("currency")
    @classmethod
    def _currency(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = str(value).strip().upper()
        if not text:
            return None
        if not CURRENCY_RE.match(text):
            raise ValueError("currency 必须是三字母大写代码")
        return text

    @field_validator("unit")
    @classmethod
    def _unit(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        if not UNIT_RE.match(text):
            raise ValueError("unit 不符合单位形态")
        return text

    @field_validator("aggregate")
    @classmethod
    def _aggregate(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        if text not in AGGREGATES:
            raise ValueError(f"aggregate 必须是 {list(AGGREGATES)} 之一")
        return text


class PlannerNeedsResponse(BaseModel):
    """``evidence_planner.needs`` 的响应：``queries`` 列表（每个输入 need 恰好一条）。"""

    model_config = ConfigDict(extra="forbid")

    queries: list[PlannerNeedQuery] = Field(default_factory=list)

    @field_validator("queries")
    @classmethod
    def _bounded(cls, value: list[PlannerNeedQuery]) -> list[PlannerNeedQuery]:
        if len(value) > MAX_RESPONSE_QUERIES:
            raise ValueError(f"queries 最多 {MAX_RESPONSE_QUERIES} 条")
        return value
