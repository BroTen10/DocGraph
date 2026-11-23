# -*- coding: utf-8 -*-
"""修正知识读面的 API 契约（Task E7.4 C2，Lead Q9 裁决）。

四个端点共用本模块的 DTO。三条契约要点：

1. **``effective_surface`` 恒为空数组**（Q5b）：它是"这条知识**是否已生效**"的机械表达，
   今天**没有任何生效面写入通道** ⇒ 服务端**只**返回 ``[]``，绝不返回任何"已生效"字样。
   ``applicability`` 是另一个字段 = 适用**范围**（五值闭集）——两者**不混同**。
2. **``allowed_actions`` 由服务端算**（前端逐字取，不自算）：``validated`` 且
   ``requires_human_approval`` ⇒ ``['approve']``；``active|monitored|effective|ineffective``
   ⇒ ``['retire']``；``candidate|retired`` ⇒ ``[]``。
3. 写端点 ``extra="forbid"``：只接受 ``rationale``（**必填**），不接受裸状态。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

_STRICT = ConfigDict(extra="forbid")


class KnowledgeRowOut(BaseModel):
    """一条知识行的只读视图（9 值状态 + 五值适用范围 + 生效面）。"""

    id: str
    status: str
    status_label: str
    knowledge_kind: str | None = None
    statement: str | None = None
    #: 适用**范围**（五值闭集；``None`` = LLM 未给出，绝不编造）
    applicability: str | None = None
    applicability_label: str | None = None
    doc_type: str | None = None
    before: str | None = None
    after: str | None = None
    recurrence_count: int = 0
    member_count: int = 0
    cluster_key: str | None = None
    created_at: str | None = None
    rule_set_id: str | None = None
    promoted_at: str | None = None
    #: ``evaluation.purpose`` / ``evaluation.mode`` / ``evaluation.verdict``（``{}`` ⇒ ``None``）
    evaluation_purpose: str | None = None
    evaluation_mode: str | None = None
    evaluation_verdict: str | None = None
    requires_human_approval: bool = False
    #: **是否已生效**：今天恒 ``[]``（见模块 docstring 第 1 条）
    effective_surface: list[str] = Field(default_factory=list)
    #: 服务端算出的动作闭集（前端逐字取）
    allowed_actions: list[str] = Field(default_factory=list)
    #: 状态机派生路径（``lifecycle_basis`` 说清它是派生的，不是审计历史）
    lifecycle: list[dict[str, Any]] = Field(default_factory=list)
    lifecycle_basis: str = "state_machine_path"
    #: 真实审计行（append-only ``audit_logs``；**不完整**，见 ``audit_trail_note``）
    audit_trail: list[dict[str, Any]] = Field(default_factory=list)
    audit_trail_note: str | None = None


class KnowledgeEventOut(BaseModel):
    """一条修正事件（**不可变事实**；``captured`` 的载体）。"""

    id: str
    scope: str
    field: str
    before: str = ""
    after: str = ""
    doc_type: str | None = None
    check_category: str | None = None
    #: 人工声明的适用范围（五值闭集；``None`` = 未声明）
    applicability: str | None = None
    context: str | None = None
    human_rationale: str | None = None
    semantic_fingerprint: str
    subject_ref: dict[str, Any] = Field(default_factory=dict)
    rule_set_id: str | None = None
    occurred_at: str | None = None


class KnowledgeLifecycleEntryOut(BaseModel):
    """一个实例的一行：事件 + 捕获态 + （可选）归属知识。"""

    event: KnowledgeEventOut
    #: ``unassigned`` = 尚无归属行（**captured 的机械定义**，Q2）；``assigned`` = 已归属知识
    captured_state: str
    captured_basis: str
    knowledge: KnowledgeRowOut | None = None


class CapturedDefinitionOut(BaseModel):
    """``captured`` 的机读定义（防"captured 靠 ``status`` 的 ``server_default`` 造行"）。"""

    surface: str
    unassigned: str
    assigned: str
    knowledge_row_created: bool = False
    note: str


class KnowledgeLifecycleResponse(BaseModel):
    """``GET /api/knowledge/lifecycle`` 的响应。"""

    subject_type: str
    subject_id: str
    #: 该 ``subject_type`` 今天**有没有真实生产者**（``document_type`` 今天没有，如实上报）
    producer: str
    captured_definition: CapturedDefinitionOut
    entries: list[KnowledgeLifecycleEntryOut] = Field(default_factory=list)
    entries_truncated: bool = False
    max_entries: int
    mode: str
    shadow: bool


class KnowledgeListResponse(BaseModel):
    """``GET /api/knowledge`` 的响应（9 值计数 + 档位）。"""

    items: list[KnowledgeRowOut] = Field(default_factory=list)
    #: 9 个状态**逐字**出现（计数为 0 也出现 ⇒ 前端不需要自造缺省）
    counts_by_status: dict[str, int] = Field(default_factory=dict)
    status_labels: dict[str, str] = Field(default_factory=dict)
    total: int = 0
    truncated: bool = False
    mode: str
    shadow: bool


class KnowledgeApproveRequest(BaseModel):
    """人工批准（``rationale`` **必填**；不接受裸状态）。"""

    model_config = _STRICT

    rationale: str = Field(min_length=1, max_length=2000)


class KnowledgeRetireRequest(BaseModel):
    """退役/否决（``rationale`` **必填**；委派 ``retire_knowledge_candidate``）。"""

    model_config = _STRICT

    rationale: str = Field(min_length=1, max_length=2000)


class KnowledgeMutationResponse(BaseModel):
    """写端点响应：返回**变更后**的行视图（前端据此刷新，不自算状态）。"""

    knowledge: KnowledgeRowOut
    mode: str
    shadow: bool


__all__ = [
    "CapturedDefinitionOut",
    "KnowledgeApproveRequest",
    "KnowledgeLifecycleEntryOut",
    "KnowledgeLifecycleResponse",
    "KnowledgeListResponse",
    "KnowledgeMutationResponse",
    "KnowledgeRetireRequest",
    "KnowledgeRowOut",
]
