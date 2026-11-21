# -*- coding: utf-8 -*-
"""规则生命周期内容哈希、Finding 指纹与 reopen 计划器（Task E1.1 的确定性底座）。

三件事，全部是**纯函数**（不碰数据库、不碰时钟，时间可注入）：

1. **规范化 JSON 与内容哈希**：``canonical_json`` / ``hash_canonical_ast`` /
   ``hash_group_revision`` / ``hash_version_content`` / ``hash_artifact_bytes`` /
   ``hash_text_block``。
2. **Finding 稳定指纹**：``compute_finding_fingerprint``——同一问题跨运行必须得到同一指纹，
   从而支持"去重 + reopen 而不是重复新增"。
3. **Finding 落库计划**：``plan_finding_upsert``——纯函数计划器，E1.2 用它实现事务化
   ``upsert_finding``（D7：E1.1 只出计划器）。

规范化要点（计划 §5，直接决定哈希能否跨 PG jsonb 往返稳定）**已搬到纯库**
:mod:`app.rule_ir.canonicalize` 的模块文档（E2.1 / C1 的 R1 搬迁）：dict 键排序、丢空、
数字十进制定点、白名单外顶层键直接 ``ValueError``（D9：字段增删必须敏感，扩白名单时
同步 ``schema_version``）。本模块**再导出同一对象**，因此既有 AST 的 sha256 逐字节不变。

"不保存隐藏思维链"由 ORM/DB 守卫负责；本模块只保证**只哈希结构化字段**。
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

from ..models.rule_lifecycle import GROUP_LOGICS
from ..rule_ir.canonicalize import (  # noqa: F401 - C1 搬迁：定义在 rule_ir，这里再导出
    # 保"零丢失"的私有名再导出：全仓已无引用（E2.1 审查确认），**保留到 E2.3 之后清理**；
    # 公开面只有 canonical_json（对外唯一入口）。
    _DROP,
    _Drop,
    _canonical_number,
    _canonicalize,
    _decimal_text,
    _digest,
    canonical_json,
)
from ..rule_ir.schema import (
    AST_SCHEMA_VERSION,
    HASHED_AST_FIELDS,
    KNOWN_AST_FIELDS,
    ORDER_INSENSITIVE_AST_FIELDS,
    UNHASHED_AST_FIELDS,
)

#: Finding 指纹算法版本（参与指纹载荷）。
FINGERPRINT_VERSION = 1

#: 证据列表最多保留条数（reopen 时"保留最近 N 条"）。
MAX_EVIDENCE_ENTRIES = 20

#: AST 白名单（定义在 :mod:`app.rule_ir.schema`；这里保留私有别名兼容既有引用）。
_KNOWN_AST_FIELDS = KNOWN_AST_FIELDS

_ITEM_KINDS: tuple[str, ...] = ("rule", "group")

#: 再检出时视为"已在处理中"的状态：只 touch，不 reopen（避免打断自动修复/升级流程）。
#: E1.2 起为**公开名**（服务层 import 公开名，私有别名保留兼容）。
ACTIVE_FINDING_STATUSES = frozenset({"open", "auto_repairing", "escalated"})

#: 再检出时应当 reopen 的终态状态（``waived`` 由服务层按豁免是否生效决定）。
REOPEN_FINDING_STATUSES = frozenset(
    {"verified_resolved", "human_resolved", "rejected"}
)

#: 兼容别名（E1.1 内部名，勿在新代码使用）。
_ACTIVE_FINDING_STATUSES = ACTIVE_FINDING_STATUSES
_REOPEN_FINDING_STATUSES = REOPEN_FINDING_STATUSES


# ============================================================================
# 内容哈希
# ============================================================================


def hash_canonical_ast(ast: Mapping[str, Any]) -> str:
    """规范化 AST 的内容哈希（含 ``schema_version``；未知顶层键直接报错）。"""

    if not isinstance(ast, Mapping):
        raise TypeError(f"canonical_ast 必须是映射，实际 {type(ast).__name__}")
    unknown = sorted(
        str(key) for key in ast.keys() if not isinstance(key, str) or key not in _KNOWN_AST_FIELDS
    )
    if unknown:
        raise ValueError(
            f"canonical_ast 含未知顶层键: {unknown}；"
            f"新增字段必须同步 HASHED_AST_FIELDS/UNHASHED_AST_FIELDS 与 schema_version"
        )

    payload: dict[str, Any] = {}
    for key in HASHED_AST_FIELDS:
        if key not in ast:
            continue
        value = ast[key]
        if key in ORDER_INSENSITIVE_AST_FIELDS and isinstance(value, (list, tuple)):
            value = sorted(value, key=canonical_json)
        payload[key] = value
    return _digest(canonical_json(payload))


def hash_group_revision(
    *, logic: str, threshold: int | None, member_hashes: Iterable[str]
) -> str:
    """规则组修订哈希：``logic + threshold + 成员 content_hash 升序集合``。

    ``ordinal`` 与 ``group_key`` 不参与（D12：group 没有独立身份表，组内容才是身份）。
    """

    if logic not in GROUP_LOGICS:
        raise ValueError(f"未知规则组逻辑: {logic!r}（允许 {list(GROUP_LOGICS)}）")
    if logic == "at_least":
        if threshold is None or int(threshold) < 1:
            raise ValueError("logic=at_least 必须给出 >= 1 的 threshold")
    elif threshold is not None:
        raise ValueError(f"logic={logic} 不允许带 threshold")

    hashes: list[str] = []
    for item in member_hashes:
        if not isinstance(item, str) or not item:
            raise TypeError(f"成员 content_hash 必须是非空字符串，实际 {item!r}")
        hashes.append(item)
    payload = {
        "logic": logic,
        "threshold": int(threshold) if threshold is not None else None,
        "members": sorted(set(hashes)),
    }
    return _digest(canonical_json(payload))


@dataclass(frozen=True)
class VersionItemDigest:
    """发布版本成员的哈希摘要（``ref_id`` 不参与哈希）。"""

    ordinal: int
    enabled: bool
    kind: Literal["rule", "group"]
    content_hash: str


def hash_version_content(
    items: Iterable[VersionItemDigest], *, schema_version: str = AST_SCHEMA_VERSION
) -> str:
    """发布版本内容哈希：按 ``ordinal`` 排序后**紧凑重编号 1..n**（D5）。

    这样 ``1,3,4`` 与 ``1,2,3`` 得到同一哈希——消除空洞带来的假差异。
    """

    ordered = list(items)
    ordinals = [item.ordinal for item in ordered]
    if len(set(ordinals)) != len(ordinals):
        raise ValueError(f"版本成员 ordinal 重复: {sorted(ordinals)}")

    payload_items: list[dict[str, Any]] = []
    for index, item in enumerate(sorted(ordered, key=lambda entry: entry.ordinal), start=1):
        if not isinstance(item, VersionItemDigest):
            raise TypeError(f"版本成员必须是 VersionItemDigest，实际 {type(item).__name__}")
        if not isinstance(item.ordinal, int) or isinstance(item.ordinal, bool) or item.ordinal < 1:
            raise ValueError(f"版本成员 ordinal 必须是 >= 1 的整数，实际 {item.ordinal!r}")
        if item.kind not in _ITEM_KINDS:
            raise ValueError(f"版本成员 kind 非法: {item.kind!r}（允许 {list(_ITEM_KINDS)}）")
        if not isinstance(item.content_hash, str) or not item.content_hash:
            raise TypeError(f"版本成员 content_hash 必须是非空字符串，实际 {item.content_hash!r}")
        payload_items.append(
            {
                "ordinal": index,
                "enabled": bool(item.enabled),
                "kind": item.kind,
                "content_hash": item.content_hash,
            }
        )
    return _digest(
        canonical_json({"schema_version": schema_version, "items": payload_items})
    )


def hash_artifact_bytes(data: bytes) -> str:
    """原始材料字节哈希（不做换行归一：文件字节是什么就哈希什么）。"""

    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"hash_artifact_bytes 只接受字节，实际 {type(data).__name__}")
    return hashlib.sha256(bytes(data)).hexdigest()


def canonical_text_block(text: str) -> str:
    """块文本规范化：CRLF/CR → LF、行尾空白裁剪、去首尾空行（与黄金集同源）。"""

    if not isinstance(text, str):
        raise TypeError(f"块文本必须是字符串，实际 {type(text).__name__}")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).strip("\n")


def hash_text_block(text: str) -> str:
    """块文本哈希（与 ``tests/golden/golden_schema.block_sha256`` 同源）。"""

    return _digest(canonical_text_block(text))


# ============================================================================
# Finding 指纹
# ============================================================================


def compute_finding_fingerprint(
    *,
    finding_type: str,
    reason_code: str,
    target_kind: str,
    target_ref: str,
    discriminator: str | None = None,
) -> str:
    """Finding 稳定指纹。

    **不含** ``tenant_id`` / ``rule_set_id`` / ``run_id``——同一问题在不同运行、不同租户下
    指纹一致，从而可以跨运行去重与 reopen（唯一约束带租户维度，见模型）。

    ``target_ref`` 约定（E2 服务层遵守）：

    - ``candidate`` → 候选 AST 指纹；``rule`` → ``rule_key``；``group`` → ``group_key``；
    - ``source_block`` → ``f"{page|sheet|row}:{text_sha256}"``；
    - ``run`` → ``source_artifact.content_hash``；``ontology`` → 归一后的点号串。

    ``discriminator``：冲突/重复类 → 双方内容指纹**排序后**拼接；校验失败类 → 校验器规则名；
    本体碰撞类 → 双方引用排序后拼接。
    """

    for name, value in (
        ("finding_type", finding_type),
        ("reason_code", reason_code),
        ("target_kind", target_kind),
        ("target_ref", target_ref),
    ):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"fingerprint 参数 {name} 不能为空")
    payload = {
        "v": FINGERPRINT_VERSION,
        "type": finding_type,
        "reason_code": reason_code,
        "target_kind": target_kind,
        "target_ref": target_ref,
        "discriminator": discriminator,
    }
    return _digest(canonical_json(payload))


# ============================================================================
# Finding reopen 计划器（E1.2 的纯函数内核）
# ============================================================================


@dataclass(frozen=True)
class FindingSnapshot:
    """Findings 的一个快照（现有行或本次检出），供 :func:`plan_finding_upsert` 决策。"""

    fingerprint: str
    finding_type: str
    reason_code: str
    target_kind: str
    target_ref: str
    run_id: uuid.UUID
    rule_set_id: uuid.UUID
    severity: str = "info"
    blocking: bool = False
    status: str = "open"
    proposals: tuple[Any, ...] = ()
    recommended_action: str | None = None
    impact: Mapping[str, Any] = field(default_factory=dict)
    cluster_key: str | None = None
    confidence_gap: float | None = None
    evidence: tuple[Any, ...] = ()
    #: 仅"现有行"需要：reopen 时保留，不进入 updates
    id: uuid.UUID | None = None
    first_seen_run_id: uuid.UUID | None = None
    reopen_count: int = 0
    attempt_count: int = 0
    resolved_at: datetime | None = None
    created_at: datetime | None = None


@dataclass(frozen=True)
class FindingUpsertPlan:
    """一次 upsert 的动作与列更新（键为 ``RuleFinding`` 映射属性名）。"""

    action: Literal["create", "reopen", "touch", "waiver_applies"]
    updates: Mapping[str, Any]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _evidence_key(entry: Any) -> tuple[str, str, str]:
    if isinstance(entry, Mapping):
        kind = str(entry.get("kind") or "")
        ref = entry.get("ref")
        if isinstance(ref, Mapping) and ref.get("text_sha256"):
            return ("source_span", kind, str(ref["text_sha256"]))
        return ("raw", kind, canonical_json(entry))
    return ("raw", "", canonical_json(entry))


def merge_evidence(
    existing: Iterable[Any] | None,
    incoming: Iterable[Any] | None,
    *,
    limit: int = MAX_EVIDENCE_ENTRIES,
) -> list[Any]:
    """追加证据并按 ``kind + ref.text_sha256`` 去重，只保留最近 ``limit`` 条。"""

    merged: dict[tuple[str, str, str], Any] = {}
    for entry in list(existing or []) + list(incoming or []):
        key = _evidence_key(entry)
        if key in merged:
            del merged[key]  # 同一条证据再次出现：挪到"最近"位置并采用新内容
        merged[key] = dict(entry) if isinstance(entry, Mapping) else entry
    entries = list(merged.values())
    if limit <= 0:
        return []
    return entries[-limit:]


def _incoming_updates(incoming: FindingSnapshot) -> dict[str, Any]:
    return {
        "type": incoming.finding_type,
        "severity": incoming.severity,
        "blocking": bool(incoming.blocking),
        "reason_code": incoming.reason_code,
        "target_kind": incoming.target_kind,
        "target_ref": incoming.target_ref,
        "proposals": [dict(item) if isinstance(item, Mapping) else item for item in incoming.proposals],
        "recommended_action": incoming.recommended_action,
        "impact": dict(incoming.impact or {}),
        "cluster_key": incoming.cluster_key,
        "confidence_gap": incoming.confidence_gap,
    }


def plan_finding_upsert(
    existing: FindingSnapshot | None,
    incoming: FindingSnapshot,
    *,
    now: datetime | None = None,
    waiver_effective: bool | None = None,
) -> FindingUpsertPlan:
    """决定"新建 / 重开 / 触碰 / 命中豁免"以及要写哪些列。

    - ``existing is None`` → ``create``（含首次指纹与完整初始列）；
    - 现有行 ``open/auto_repairing/escalated`` → ``touch``：更新 ``last_seen_at/run_id``
      并**追加去重后的证据**（保留最近 :data:`MAX_EVIDENCE_ENTRIES` 条），但 ``status``
      与 ``reopen_count`` 不变——同一问题持续存在不等于反复重开，新证据也不能被丢掉
      （**有意偏离计划 §6 的字面"只更新 last_seen_at/run_id"**）；
    - 现有行 ``waived`` → ``waiver_applies``：豁免生效，只记录"又见了一次"，不 reopen，
      也不累积证据（豁免期内的证据留给 E2 的 waiver 复审策略决定）；
    - 现有行终态（``verified_resolved/human_resolved/rejected``）→ ``reopen``：
      保留 ``id/first_seen_run_id/created_at``，``status='open'``、``reopen_count+1``、
      ``resolved_at=NULL``、``attempt_count=0``，刷新严重度/提案/影响/置信缺口，
      证据追加去重后保留最近 :data:`MAX_EVIDENCE_ENTRIES` 条。

    ``waiver_effective``（E1.2 D6，**向后兼容的新增参数**）：``None``（默认）保持 E1.1
    旧行为——``waived`` 行一律按"豁免生效"处理；显式传 ``False`` 时表示服务层已判定
    豁免失效（过期 / 范围不符 / 没有 waiver 行），此时 ``waived`` 行走 ``reopen``。

    本函数**不落库**；E1.2 的事务化 ``upsert_finding`` 负责加锁、写行与并发去重。
    """

    if not isinstance(incoming, FindingSnapshot):
        raise TypeError(f"incoming 必须是 FindingSnapshot，实际 {type(incoming).__name__}")
    stamp = now or _utcnow()

    if existing is None:
        updates: dict[str, Any] = {
            "fingerprint": incoming.fingerprint,
            "rule_set_id": incoming.rule_set_id,
            "run_id": incoming.run_id,
            "first_seen_run_id": incoming.run_id,
            "status": "open",
            "attempt_count": 0,
            "reopen_count": 0,
            "last_seen_at": stamp,
            "resolved_at": None,
            "evidence": merge_evidence((), incoming.evidence),
            **_incoming_updates(incoming),
        }
        return FindingUpsertPlan(action="create", updates=updates)

    if not isinstance(existing, FindingSnapshot):
        raise TypeError(f"existing 必须是 FindingSnapshot，实际 {type(existing).__name__}")
    if existing.fingerprint != incoming.fingerprint:
        raise ValueError(
            f"existing/incoming 指纹不一致: {existing.fingerprint} != {incoming.fingerprint}"
        )

    touch_updates = {
        "run_id": incoming.run_id,
        "last_seen_at": stamp,
        # 已 open 的同一问题再检出：证据必须继续累积（去重 + 保留最近 N 条），
        # 否则同一问题的持续证据会被静默丢掉。
        "evidence": merge_evidence(existing.evidence, incoming.evidence),
    }

    reopen_updates: dict[str, Any] = {
        **touch_updates,
        "status": "open",
        "reopen_count": int(existing.reopen_count) + 1,
        "resolved_at": None,
        "attempt_count": 0,
        "evidence": merge_evidence(existing.evidence, incoming.evidence),
        **_incoming_updates(incoming),
    }

    if existing.status == "waived":
        if waiver_effective is None or waiver_effective:
            # 豁免期内（或调用方沿用旧行为）：只留痕，不累积证据
            return FindingUpsertPlan(
                action="waiver_applies",
                updates={"run_id": incoming.run_id, "last_seen_at": stamp},
            )
        # 豁免失效：同一问题再次出现 = reopen（原因码由服务层记 waiver_expired）
        return FindingUpsertPlan(action="reopen", updates=reopen_updates)

    if existing.status in ACTIVE_FINDING_STATUSES:
        return FindingUpsertPlan(action="touch", updates=dict(touch_updates))

    if existing.status not in REOPEN_FINDING_STATUSES:
        raise ValueError(f"未知 Finding 状态: {existing.status!r}")

    return FindingUpsertPlan(action="reopen", updates=reopen_updates)


__all__ = [
    "AST_SCHEMA_VERSION",
    "FINGERPRINT_VERSION",
    "HASHED_AST_FIELDS",
    "UNHASHED_AST_FIELDS",
    "ORDER_INSENSITIVE_AST_FIELDS",
    "MAX_EVIDENCE_ENTRIES",
    "ACTIVE_FINDING_STATUSES",
    "REOPEN_FINDING_STATUSES",
    "VersionItemDigest",
    "FindingSnapshot",
    "FindingUpsertPlan",
    "canonical_json",
    "canonical_text_block",
    "hash_canonical_ast",
    "hash_group_revision",
    "hash_version_content",
    "hash_artifact_bytes",
    "hash_text_block",
    "compute_finding_fingerprint",
    "merge_evidence",
    "plan_finding_upsert",
]
