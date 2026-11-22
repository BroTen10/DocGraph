"""审查相关 Pydantic schemas。"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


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


class ReviewResultStatusUpdate(BaseModel):
    """问题状态流转 / 人工纠正判定结论。

    - ``status``：问题状态机流转（open/confirmed/fixed/closed）；
    - ``result``：人工纠正判定结论（pass/fail/unverifiable）。纠正会写进人工修正账本，
      供后续判定提示词回灌——同一类判错不必再找人一次。
    两者至少提供一个。
    """

    status: str | None = None
    result: str | None = None
    note: str | None = None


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
