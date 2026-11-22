# -*- coding: utf-8 -*-
"""统一 Exception Work Item 的 API 契约（Task E6.1 C3）。

契约要点：

- 只读视图直接暴露九字段 + 逐字段 ``provenance``（**取不到即 ``null``**）；
- 写端点 ``extra="forbid"``：**不接受**裸状态/裸别名/裸裁决，只接受动作 + 理由 + 源侧参数；
- ``counts_exact`` 恒 ``false`` 且 ``truncated_sources[]`` 必填（纯投影的代价，如实上报）。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..services.exception_inbox_service import BULK_DEFAULT_MODE, REVALIDATE_DEFAULT_MODE

_STRICT = ConfigDict(extra="forbid")


class WorkItemOut(BaseModel):
    """一条 Work Item（九字段逐字 + 身份 + provenance + 派生待办）。"""

    work_item_id: str
    schema_version: str
    source: str
    subject_token: str
    reason_code: str
    attempt_count: int | None = None
    source_ref: dict[str, Any] = {}
    candidates: list[dict[str, Any]] = []
    confidence_gap: float | None = None
    impact_summary: dict[str, Any] | None = None
    recommended_action: str | None = None
    bulkable: bool | None = None
    risk_level: str | None = None
    provenance: dict[str, str] = {}
    allowed_actions: list[str] = []
    cluster_key: str
    cluster_origin: str
    blocking: bool = False
    bulk_ready: bool = False
    bulk_blockers: list[str] = []
    related_work_item_ids: list[str] = []
    sort_at: str | None = None


class ClusterOut(BaseModel):
    """一个"一次决策"单元（同 ``cluster_key``）。"""

    cluster_key: str
    sources: list[str] = []
    reason_codes: list[str] = []
    doc_types: list[str] = []
    size: int = 0
    blocking_count: int = 0
    recommended_action: str | None = None
    risk_level: str | None = None
    minority_work_item_ids: list[str] = []
    bulk_ready: bool = False
    bulk_blockers: list[str] = []
    common_actions: list[str] = []
    work_item_ids: list[str] = []
    source_owned: bool = False


class SourceReportOut(BaseModel):
    """单源读取报告（读失败只降级该源并显式上报）。"""

    source: str
    status: str
    items: int = 0
    scanned: int = 0
    truncated: bool = False
    read_error: str | None = None
    reason_code: str | None = None
    detail: dict[str, Any] = {}


class InboxListResponse(BaseModel):
    items: list[WorkItemOut]
    clusters: list[ClusterOut]
    sources: list[SourceReportOut]
    counts_exact: bool = False
    truncated_sources: list[str] = []
    total_projected: int = 0
    next_cursor: str | None = None
    snapshot_at: str
    generated_at: str
    mode: str
    shadow: bool = False
    notes: list[str] = []


class InboxDetailResponse(BaseModel):
    item: WorkItemOut
    cluster: ClusterOut | None = None
    cluster_size: int = 1
    counts_exact: bool = False
    mode: str
    shadow: bool = False


class ResolveRequest(BaseModel):
    """处置请求：**动作 + 理由 + 源侧参数**（不接受裸状态/裸别名）。"""

    model_config = _STRICT

    action: str = Field(min_length=1, max_length=32)
    rationale: dict[str, Any] = Field(default_factory=dict)
    #: ③ 无主键 ⇒ 必须回传并在服务端重算比对；其余来源可省略。
    source_ref: dict[str, Any] | None = None
    #: ④ ``edit_source``：完整字段字典（服务端归一 + 落候选/裁决）。
    fields: dict[str, Any] | None = None
    #: ⑤⑥⑦ ``manual_ast_patch``：人工改判结论。
    verdict: Literal["pass", "fail", "unverifiable"] | None = None
    #: ① ``manual_ast_patch`` / ``accept_auto_fix`` 的补丁与验证载荷。
    patch: dict[str, Any] = Field(default_factory=dict)
    validation: dict[str, Any] = Field(default_factory=dict)
    reason_code: str | None = Field(default=None, max_length=48)
    #: ② ``provide_term`` 的规范名（**不传别名清单**，数据变更由服务生成）。
    canonical: str | None = Field(default=None, max_length=128)
    #: ① ``waive`` 的适用范围（默认由服务按源行推导为 ``finding``）。
    scope: str | None = Field(default=None, max_length=32)
    expires_at: str | None = None
    has_stamp: bool | None = None
    update_has_stamp: bool = False


class ResolveResponse(BaseModel):
    work_item_id: str
    source: str
    action: str
    status: str
    reason_code: str | None = None
    resolution_id: str | None = None
    dispatched: list[dict[str, Any]] = []
    detail: dict[str, Any] = {}
    failed: list[dict[str, Any]] = []
    retryable: bool = False
    shadow: bool = False


class BulkResolveRequest(BaseModel):
    model_config = _STRICT

    work_item_ids: list[str] = Field(min_length=1, max_length=200)
    action: str = Field(min_length=1, max_length=32)
    rationale: dict[str, Any] = Field(default_factory=dict)
    payload: dict[str, Any] = Field(default_factory=dict)
    bulk_mode: Literal["all_or_nothing", "best_effort"] = BULK_DEFAULT_MODE


class RevalidateRequest(BaseModel):
    model_config = _STRICT

    mode: Literal["projection", "deterministic", "rerun"] = REVALIDATE_DEFAULT_MODE
    force: bool = True
    reason: str = Field(default="", max_length=240)


class AuditEventOut(BaseModel):
    at: str | None = None
    channel: str
    action: str | None = None
    actor_user_id: str | None = None
    target_type: str | None = None
    target_id: str | None = None
    result: str | None = None
    detail: dict[str, Any] = {}


class AuditHistoryResponse(BaseModel):
    work_item_id: str
    source: str
    counts_exact: bool = False
    unified_action_prefix: str
    events: list[AuditEventOut] = []
    channels: dict[str, Any] = {}
