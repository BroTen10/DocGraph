# -*- coding: utf-8 -*-
"""规则生命周期服务层入参契约（Task E1.2，D8）。

只放 **``rule_lifecycle_service`` 真正消费的 7 个入参模型**：``FindingUpsertInput``、
``ApplicabilitySpec``、``RationaleSpec``、``WaiverRequest``、``ResolutionRequest``、
``UndoResolutionRequest``、``RunStatsClaim``。响应 / 路由 DTO 归 E2.7（避免死代码）。

约定（D8，单一真源）：

1. 所有枚举值用 ``field_validator`` / ``model_validator`` 校验 ``∈``
   ``models.rule_lifecycle`` 里的词表常量，**禁止** ``Literal[...]`` 或再枚举一遍；
2. 全部模型 ``extra="forbid"``：路由层多传字段是编程错误，直接失败；
3. 服务层拿到契约即视为"已清洗"：``to_payload()`` 的产物可以直接写 JSONB 列，
   ``waive_finding`` / ``resolve_finding`` 的正文（rationale / applicability）
   永远不会进审计 ``metadata``（审计只放 sha256 与键名，见服务层）。
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..models.rule_lifecycle import (
    FINDING_SEVERITIES,
    FINDING_TARGET_KINDS,
    FINDING_TYPES,
    PROPOSAL_KINDS,
    REASON_CODE_PATTERN_TEXT,
    RESOLUTION_ACTIONS,
    RESOLVER_TYPES,
)

#: 原因码形态（真源在 models.rule_lifecycle）：它会进审计与指标，是有界入口。
_REASON_CODE_RE = re.compile(REASON_CODE_PATTERN_TEXT)

# ============================================================================
# 派生词表（**不重新枚举**，只从 models.rule_lifecycle 的真源派生）
# ============================================================================

#: waiver 适用范围种类（服务层 ``waiver_covers_finding`` 的短路顺序）。
APPLICABILITY_SCOPES: tuple[str, ...] = ("finding", "finding_type", "target", "rule_set")

#: ``resolve_finding`` 能用的处置动作 = Resolution 动作词表去掉 ``waive`` / ``undo``
#: （那两个分别由 ``waive_finding`` / ``revoke_waiver`` / ``undo_resolution`` 负责）。
RESOLUTION_DECISION_ACTIONS: tuple[str, ...] = tuple(
    action for action in RESOLUTION_ACTIONS if action not in ("waive", "undo")
)

#: 理由 / 适用范围的规模上限（防"把正文塞进结构化字段"）。
MAX_RATIONALE_CHARS = 1000
MIN_RATIONALE_CHARS = 10
MAX_APPLICABILITY_REFS = 50
MAX_EVIDENCE_REFS = 20

__all__ = [
    "APPLICABILITY_SCOPES",
    "RESOLUTION_DECISION_ACTIONS",
    "MAX_RATIONALE_CHARS",
    "MIN_RATIONALE_CHARS",
    "MAX_APPLICABILITY_REFS",
    "MAX_EVIDENCE_REFS",
    "FindingUpsertInput",
    "ApplicabilitySpec",
    "RationaleSpec",
    "WaiverRequest",
    "ResolutionRequest",
    "UndoResolutionRequest",
    "RunStatsClaim",
]

_STRICT = ConfigDict(extra="forbid")


def _one_of(field: str, value: str, vocabulary: tuple[str, ...]) -> str:
    if value not in vocabulary:
        raise ValueError(f"{field} 必须是 {list(vocabulary)} 之一，实际 {value!r}")
    return value


def _short_text(field: str, value: str, *, limit: int, minimum: int = 1) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是字符串")
    text = value.strip()
    if len(text) < minimum:
        raise ValueError(f"{field} 至少需要 {minimum} 个字符（收到 {len(text)}）")
    if len(text) > limit:
        raise ValueError(f"{field} 最长 {limit} 个字符（收到 {len(text)}）")
    return text


# ============================================================================
# ① Finding 上报（upsert_finding 的入参）
# ============================================================================


class FindingUpsertInput(BaseModel):
    """一次 Finding 检出（编译器 / 校验器 / 冲突检查的输出）。

    ``fingerprint`` 缺省时由服务层用 E1.1 的 ``compute_finding_fingerprint`` 生成，
    客户端**不能**自造身份（否则 dedup / reopen 失效）。
    """

    model_config = _STRICT

    rule_set_id: uuid.UUID
    run_id: uuid.UUID
    finding_type: str
    reason_code: str
    target_kind: str
    target_ref: str
    severity: str = "info"
    blocking: bool = False
    candidate_id: uuid.UUID | None = None
    discriminator: str | None = None
    fingerprint: str | None = None
    proposals: list[dict[str, Any]] = Field(default_factory=list)
    recommended_action: str | None = None
    impact: dict[str, Any] = Field(default_factory=dict)
    cluster_key: str | None = None
    confidence_gap: float | None = None
    evidence: list[dict[str, Any]] = Field(default_factory=list)

    @field_validator("finding_type")
    @classmethod
    def _finding_type(cls, value: str) -> str:
        return _one_of("finding_type", value, FINDING_TYPES)

    @field_validator("severity")
    @classmethod
    def _severity(cls, value: str) -> str:
        return _one_of("severity", value, FINDING_SEVERITIES)

    @field_validator("target_kind")
    @classmethod
    def _target_kind(cls, value: str) -> str:
        return _one_of("target_kind", value, FINDING_TARGET_KINDS)

    @field_validator("reason_code")
    @classmethod
    def _reason_code(cls, value: str) -> str:
        text = _short_text("reason_code", value, limit=48)
        if not _REASON_CODE_RE.fullmatch(text):
            raise ValueError(f"reason_code 必须是 {REASON_CODE_PATTERN_TEXT}（小写蛇形）")
        return text

    @field_validator("target_ref")
    @classmethod
    def _target_ref(cls, value: str) -> str:
        return _short_text("target_ref", value, limit=255)

    @field_validator("cluster_key")
    @classmethod
    def _cluster_key(cls, value: str | None) -> str | None:
        return None if value is None else _short_text("cluster_key", value, limit=64)

    @field_validator("discriminator")
    @classmethod
    def _discriminator(cls, value: str | None) -> str | None:
        return None if value is None else _short_text("discriminator", value, limit=255)

    @field_validator("recommended_action")
    @classmethod
    def _recommended_action(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _one_of("recommended_action", value, PROPOSAL_KINDS)

    @field_validator("fingerprint")
    @classmethod
    def _fingerprint(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = str(value).strip().lower()
        if len(text) != 64 or any(ch not in "0123456789abcdef" for ch in text):
            raise ValueError("fingerprint 必须是 64 位十六进制 sha256")
        return text

    @field_validator("proposals")
    @classmethod
    def _proposals(cls, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for index, proposal in enumerate(value):
            if not isinstance(proposal, dict):
                raise ValueError(f"proposals[{index}] 必须是对象")
            kind = proposal.get("kind")
            if kind is not None:
                _one_of(f"proposals[{index}].kind", str(kind), PROPOSAL_KINDS)
        return value

    @field_validator("confidence_gap")
    @classmethod
    def _confidence_gap(cls, value: float | None) -> float | None:
        if value is None:
            return None
        number = float(value)
        if number != number or number in (float("inf"), float("-inf")):
            raise ValueError("confidence_gap 必须是有限数字")
        return number


# ============================================================================
# ② waiver 适用范围 / ③ 理由
# ============================================================================


class ApplicabilitySpec(BaseModel):
    """waiver 的适用范围（DB CHECK 只保证"非空"，语义由服务层逐条短路判定）。

    ``scope`` 语义（``waiver_covers_finding`` 按序短路）：

    - ``finding``：``target_kind`` 相等且 ``target_refs`` 含本 ``target_ref``；
    - ``finding_type``：``finding_type`` 等于 Finding 的 type；
    - ``target``：``target_kind`` 相等且（``target_refs`` 为空 或 含本 ``target_ref``）；
    - ``rule_set``：整个规则集生效，**必须**带 ``expires_at``（D14）。
    """

    model_config = _STRICT

    scope: str
    rule_set_id: uuid.UUID
    finding_type: str | None = None
    target_kind: str | None = None
    target_refs: list[str] = Field(default_factory=list)
    expires_at: datetime | None = None

    @field_validator("scope")
    @classmethod
    def _scope(cls, value: str) -> str:
        return _one_of("scope", value, APPLICABILITY_SCOPES)

    @field_validator("finding_type")
    @classmethod
    def _finding_type(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _one_of("finding_type", value, FINDING_TYPES)

    @field_validator("target_kind")
    @classmethod
    def _target_kind(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _one_of("target_kind", value, FINDING_TARGET_KINDS)

    @field_validator("target_refs")
    @classmethod
    def _target_refs(cls, value: list[str]) -> list[str]:
        if len(value) > MAX_APPLICABILITY_REFS:
            raise ValueError(f"target_refs 最多 {MAX_APPLICABILITY_REFS} 条")
        return [_short_text("target_refs[]", item, limit=255) for item in value]

    @model_validator(mode="after")
    def _require_discriminator(self) -> "ApplicabilitySpec":
        if self.scope == "finding_type" and not self.finding_type:
            raise ValueError("scope=finding_type 必须给出 finding_type")
        if self.scope in ("finding", "target") and not self.target_kind:
            raise ValueError(f"scope={self.scope} 必须给出 target_kind")
        if self.scope == "finding" and not self.target_refs:
            raise ValueError("scope=finding 必须给出 target_refs")
        if self.scope == "rule_set" and self.expires_at is None:
            raise ValueError("scope=rule_set 的宽豁免必须给出 expires_at（D14）")
        return self

    def to_payload(self) -> dict[str, Any]:
        """写 ``finding_resolutions.applicability`` 的 JSONB（时间转 ISO8601）。"""

        payload: dict[str, Any] = {
            "scope": self.scope,
            "rule_set_id": str(self.rule_set_id),
        }
        if self.finding_type:
            payload["finding_type"] = self.finding_type
        if self.target_kind:
            payload["target_kind"] = self.target_kind
        if self.target_refs:
            payload["target_refs"] = list(self.target_refs)
        if self.expires_at is not None:
            payload["expires_at"] = self.expires_at.isoformat()
        return payload


class RationaleSpec(BaseModel):
    """处置理由：只允许结构化短文本 + 证据哈希，禁止把正文/思维链塞进来。"""

    model_config = _STRICT

    summary: str
    decided_by: str | None = None
    evidence_refs: list[str] = Field(default_factory=list)

    @field_validator("summary")
    @classmethod
    def _summary(cls, value: str) -> str:
        return _short_text("summary", value, limit=MAX_RATIONALE_CHARS)

    @field_validator("decided_by")
    @classmethod
    def _decided_by(cls, value: str | None) -> str | None:
        return None if value is None else _short_text("decided_by", value, limit=128)

    @field_validator("evidence_refs")
    @classmethod
    def _evidence_refs(cls, value: list[str]) -> list[str]:
        if len(value) > MAX_EVIDENCE_REFS:
            raise ValueError(f"evidence_refs 最多 {MAX_EVIDENCE_REFS} 条")
        return [_short_text("evidence_refs[]", item, limit=64) for item in value]

    @property
    def has_substance(self) -> bool:
        """是否"内容不空洞"（四要素②）：足够长的理由，或带证据哈希。"""

        return len(self.summary.strip()) >= MIN_RATIONALE_CHARS or bool(self.evidence_refs)

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"summary": self.summary}
        if self.decided_by:
            payload["decided_by"] = self.decided_by
        if self.evidence_refs:
            payload["evidence_refs"] = list(self.evidence_refs)
        return payload


# ============================================================================
# ④ waiver 请求 / ⑤ 处置请求 / ⑥ 撤销请求
# ============================================================================


def _validate_resolver(
    *, resolver_type: str, resolver_id: str, actor_user_id: uuid.UUID | None
) -> None:
    """处置主体四要素③：``human`` 必须带真实操作者，``llm/system`` 必须带来源前缀。"""

    _one_of("resolver_type", resolver_type, RESOLVER_TYPES)
    if len(resolver_id.strip()) < 3:
        raise ValueError("resolver_id 至少 3 个字符")
    if len(resolver_id) > 128:
        raise ValueError("resolver_id 最长 128 个字符")
    if resolver_type == "human":
        if actor_user_id is None:
            raise ValueError("resolver_type=human 必须给出 actor_user_id（谁批的必须可追溯）")
        return
    if not resolver_id.startswith(f"{resolver_type}:"):
        raise ValueError(f"resolver_type={resolver_type} 的 resolver_id 必须形如 {resolver_type}:<name>")


class WaiverRequest(BaseModel):
    """``waive_finding`` 的入参（四要素：理由 / 适用范围 / 操作者 / 影响快照）。"""

    model_config = _STRICT

    finding_id: uuid.UUID
    rationale: RationaleSpec
    applicability: ApplicabilitySpec
    resolver_type: str
    resolver_id: str
    actor_user_id: uuid.UUID | None = None
    reason_code: str = "waiver_granted"

    @model_validator(mode="after")
    def _resolver(self) -> "WaiverRequest":
        _validate_resolver(
            resolver_type=self.resolver_type,
            resolver_id=self.resolver_id,
            actor_user_id=self.actor_user_id,
        )
        return self


class ResolutionRequest(BaseModel):
    """``resolve_finding`` 的入参（人工 / LLM 的处置决定）。"""

    model_config = _STRICT

    finding_id: uuid.UUID
    action: str
    rationale: RationaleSpec
    resolver_type: str
    resolver_id: str
    actor_user_id: uuid.UUID | None = None
    patch: dict[str, Any] = Field(default_factory=dict)
    validation: dict[str, Any] = Field(default_factory=dict)
    reason_code: str | None = None

    @field_validator("action")
    @classmethod
    def _action(cls, value: str) -> str:
        return _one_of("action", value, RESOLUTION_DECISION_ACTIONS)

    @field_validator("reason_code")
    @classmethod
    def _reason_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        text = _short_text("reason_code", value, limit=48)
        if not _REASON_CODE_RE.fullmatch(text):
            raise ValueError(f"reason_code 必须是 {REASON_CODE_PATTERN_TEXT}（小写蛇形）")
        return text

    @model_validator(mode="after")
    def _resolver(self) -> "ResolutionRequest":
        _validate_resolver(
            resolver_type=self.resolver_type,
            resolver_id=self.resolver_id,
            actor_user_id=self.actor_user_id,
        )
        return self


class UndoResolutionRequest(BaseModel):
    """``undo_resolution`` 的入参：撤销最近一次（或指定的）处置。"""

    model_config = _STRICT

    finding_id: uuid.UUID
    resolution_id: uuid.UUID | None = None
    resolver_type: str = "human"
    resolver_id: str
    actor_user_id: uuid.UUID | None = None
    reason_code: str = "resolution_undone"

    @model_validator(mode="after")
    def _resolver(self) -> "UndoResolutionRequest":
        _validate_resolver(
            resolver_type=self.resolver_type,
            resolver_id=self.resolver_id,
            actor_user_id=self.actor_user_id,
        )
        return self


# ============================================================================
# ⑦ 客户端计数声明（只用于对账，绝不落库）
# ============================================================================


class RunStatsClaim(BaseModel):
    """客户端自报的运行计数。**不信任**：只经 ``clean_counts`` 清洗后逐键比对。"""

    model_config = _STRICT

    run_id: uuid.UUID
    claimed: dict[str, int] = Field(default_factory=dict)

    @field_validator("claimed")
    @classmethod
    def _claimed(cls, value: dict[str, int]) -> dict[str, int]:
        cleaned: dict[str, int] = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key:
                raise ValueError("claimed 的键必须是非空字符串")
            if isinstance(item, bool) or not isinstance(item, int):
                raise ValueError(f"claimed[{key}] 必须是整数（原始计数不以字符串传递）")
            cleaned[key] = int(item)
        return cleaned
