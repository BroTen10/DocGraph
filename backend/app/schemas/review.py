"""审查相关 Pydantic schemas。"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..services.result_meta import REVIEW_APPLICABILITY_VALUES


class ReviewStartRequest(BaseModel):
    contract_id: UUID
    snapshot_id: UUID | None = None  # 不传则用最新快照
    # Task E3.3：显式固定到某个具体规则版本（历史重放 / 运维定位）。
    # 不传 ⇒ 固定 active published 版本；传 legacy snapshot_id 则显式走旧读径。
    rule_set_version_id: UUID | None = None


class ReviewTaskListItem(BaseModel):
    """审查任务列表项（含合同号便于展示）。"""
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    contract_id: UUID
    contract_no: str | None = None
    status: str
    progress: int
    stage: str | None = None
    start_time: datetime
    end_time: datetime | None = None
    error: str | None = None
    summary: dict[str, Any] = Field(default_factory=dict)
    # Task E3.3：列表即可看出"这次审查的规则/图谱是不是被固定的版本"（不静默）
    rule_set_version_id: UUID | None = None
    legacy_version_mode: bool = True


class ReviewTaskStatus(BaseModel):
    """审查任务进度查询。"""
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    contract_id: UUID
    status: str
    progress: int
    stage: str | None = None
    start_time: datetime
    end_time: datetime | None = None
    error: str | None = None


class ReviewTaskSummary(ReviewTaskStatus):
    summary: dict[str, Any] = Field(default_factory=dict)
    # Task E3.3：版本固定的可核对面（列 + 启动快照）。
    # pipeline_snapshot 只含哈希 / id / 计数 / 原因码，**不含**规则或提示词正文。
    rule_set_version_id: UUID | None = None
    graph_projection_id: UUID | None = None
    legacy_version_mode: bool = True
    pipeline_snapshot: dict[str, Any] = Field(default_factory=dict)


class ReviewRelatedDoc(BaseModel):
    """审查结果涉及的单个原件文档。"""

    doc_id: UUID
    file_name: str
    doc_type: str | None = None


class ReviewResultItem(BaseModel):
    """单条审查结果。"""
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    rule_id: UUID | None = None
    rule_text: str | None = None
    doc_type: str | None = None
    check_category: str | None = None
    doc_id: UUID | None = None
    doc_name: str | None = None
    related_docs: list[ReviewRelatedDoc] = Field(default_factory=list)
    result: str  # pass / fail / unverifiable
    # 批次 9：问题状态机 / 严重度 / 偏离度 / 图谱实体关联
    status: str = "open"
    status_history: list[dict[str, Any]] = Field(default_factory=list)
    severity: str | None = None
    deviation: dict[str, Any] | None = None
    graph_source: str | None = None
    graph_target: str | None = None
    # 批次 10 Phase C：结果来源（graph/llm/legacy）与置信度
    source: str | None = None
    confidence: float | None = None
    issue_desc: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)
    suggestion: str | None = None
    # Task E6.5（加性）：人工决策分类。**只在 ``exceptions.inbox_v2_mode != off`` 时出现**
    # （``off`` ⇒ 键整个不存在，不是 ``null``），见
    # ``services/exception_inbox_service.attach_review_escalation_projection``：
    # ``{"class", "source", "reason_code", "writable"}``。
    escalation: dict[str, Any] | None = None


class ReviewResultStatusUpdate(BaseModel):
    """问题状态流转 / 人工纠正判定结论。

    - ``status``：问题状态机流转（open/confirmed/fixed/closed）；
    - ``result``：人工纠正判定结论（pass/fail/unverifiable）。纠正会写进人工修正账本，
      供后续判定提示词回灌——同一类判错不必再找人一次；
    - ``applicability``（Task E6.5 / Q5）：人工改判的**适用范围**（闭集五值，见
      ``services.result_meta.REVIEW_APPLICABILITY_VALUES``）。它逐字进
      ``detail.human_override`` 与纠正账本 context（回灌判定提示词）；
      只在传了 ``result`` 时有意义，非法取值一律 422。

    ``extra="forbid"``（Task E6.5 复审阻塞项）：**拼错的键必须响**（422），绝不静默丢弃
    人的输入 —— 曾经 ``{"result": "pass", "applicabilty": "this_rule"}``（少一个 i）会
    200 且零写入，人以为自己写了适用范围。
    """

    model_config = ConfigDict(extra="forbid")

    status: str | None = None
    result: str | None = None
    note: str | None = None
    applicability: str | None = None

    @field_validator("applicability")
    @classmethod
    def _validate_applicability(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if cleaned not in REVIEW_APPLICABILITY_VALUES:
            raise ValueError(
                f"非法适用范围: {value}（应为 {list(REVIEW_APPLICABILITY_VALUES)}）"
            )
        return cleaned


class ReviewResultByRule(BaseModel):
    """按规则维度视图。"""
    task_id: UUID
    results: list[ReviewResultItem] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)


class ReviewResultByDoc(BaseModel):
    """按文档维度视图。"""
    task_id: UUID
    docs: list[dict] = Field(default_factory=list)  # [{document, results: [...]}]
    summary: dict[str, Any] = Field(default_factory=dict)
