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

规范化要点（计划 §5，直接决定哈希能否跨 PG jsonb 往返稳定）：

- dict 键排序、无空白、``ensure_ascii=False``、UTF-8；递归丢 ``None`` / ``{}`` / ``[]``
  （**保留空字符串**与 ``0`` / ``false``）；列表顺序原样（``ORDER_INSENSITIVE_AST_FIELDS``
  除外，按元素 canonical 形式排序）；
- **数字统一为十进制规范字符串**：``bool`` 先于数字判断；用 ``format(Decimal, "f")``
  定点输出（**不用** ``normalize()``——它按 context 的 28 位 ``prec`` 舍入，会让
  29 位以上、仅末位不同的数字撞成同一哈希），再去掉小数尾零；``0`` 一律 ``"0"``
  （消除 ``-0``）。理由：PG jsonb 往返会把 ``0.50 → 0.5``、``1e2 → 100``、
  ``5.0 → 5.0``，只有先规范化成十进制字符串才能保证"同一语义 ⇒ 同一哈希"；
- 非有限浮点 → ``ValueError``；不支持类型 → 带路径 ``TypeError``；
  AST 白名单外的顶层键 → ``ValueError``（D9：字段增删必须敏感，扩白名单时同步 ``schema_version``）。

"不保存隐藏思维链"由 ORM/DB 守卫负责；本模块只保证**只哈希结构化字段**。
"""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Literal

from ..models.rule_lifecycle import GROUP_LOGICS

#: 规范化 AST 的 schema 版本（参与 AST 哈希；扩白名单必须同步升版）。
AST_SCHEMA_VERSION = "2.0"

#: Finding 指纹算法版本（参与指纹载荷）。
FINGERPRINT_VERSION = 1

#: 参与哈希的 AST 顶层字段（有序，便于评审 diff）。
HASHED_AST_FIELDS: tuple[str, ...] = (
    "schema_version",
    "statement",
    "subject",
    "object",
    "obligation",
    "operator",
    "condition",
    "exceptions",
    "quantifier",
    "at_least_n",
    "aggregate",
    "currency",
    "unit",
    "tolerance",
    "evidence_requirements",
    "intents",
    "execution_hint",
    "group_id",
    "group_kind",
    "legacy_uncompiled",
)

#: 明确**不参与**哈希的字段（引用 / 出处 / 运行时来源）。
#: 出现在 AST 里合法，但不允许影响内容哈希。
UNHASHED_AST_FIELDS: tuple[str, ...] = (
    "atomic_id",
    "source_refs",
    "provenance",
    "candidate_no",
    "run_id",
    "artifact_id",
    "metadata",
)

#: 顺序不敏感的 AST 字段（哈希前按元素 canonical 形式排序）。
ORDER_INSENSITIVE_AST_FIELDS: tuple[str, ...] = ("evidence_requirements",)

#: 证据列表最多保留条数（reopen 时"保留最近 N 条"）。
MAX_EVIDENCE_ENTRIES = 20

_KNOWN_AST_FIELDS = frozenset(HASHED_AST_FIELDS) | frozenset(UNHASHED_AST_FIELDS)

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
# 规范化 JSON
# ============================================================================


class _Drop:
    """内部哨兵：``None`` / ``{}`` / ``[]`` 在容器内被丢弃。"""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover
        return "<drop>"


_DROP = _Drop()


def _decimal_text(value: Decimal) -> str:
    """定点十进制文本，**不依赖 decimal context 精度**。

    ``Decimal.normalize()`` 会按当前 context 的 ``prec``（默认 28 位有效数字）舍入，
    导致 29 位以上、仅末位不同的两个数字得到同一规范化串（不同数字 ⇒ 同哈希）。
    这里用 ``format(value, "f")``（定点、按数字自身位数输出，不按 context 舍入）
    再手工去掉小数部分的尾零；零一律 ``"0"``（消除 ``-0`` / ``0E-7``）。
    """

    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text in ("", "-", "-0", "0"):
        return "0"
    return text


def _canonical_number(value: Any, *, path: str) -> str:
    if isinstance(value, bool):  # bool 必须先于 int 判断
        raise TypeError(f"{path}: 布尔值不应进入数字规范化")
    if isinstance(value, int):
        decimal_value = Decimal(value)
    elif isinstance(value, Decimal):
        decimal_value = value
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path}: 非有限浮点不能参与哈希: {value!r}")
        decimal_value = Decimal(str(value))
    else:  # pragma: no cover - 调用点已收敛
        raise TypeError(f"{path}: 不支持的数字类型 {type(value).__name__}")

    if not decimal_value.is_finite():
        raise ValueError(f"{path}: 非有限数字不能参与哈希: {value!r}")
    return _decimal_text(decimal_value)


def _canonicalize(value: Any, *, path: str) -> Any:
    if value is None:
        return _DROP
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, Decimal)):
        return _canonical_number(value, path=path)
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key in sorted(value.keys(), key=lambda item: str(item)):
            if not isinstance(key, str):
                raise TypeError(f"{path}: JSON 对象键必须是字符串，实际 {type(key).__name__}")
            item = _canonicalize(value[key], path=f"{path}.{key}")
            if item is _DROP:
                continue
            result[key] = item
        return result if result else _DROP
    if isinstance(value, (list, tuple)):
        result_list: list[Any] = []
        for index, item in enumerate(value):
            normalized = _canonicalize(item, path=f"{path}[{index}]")
            if normalized is _DROP:
                continue
            result_list.append(normalized)
        return result_list if result_list else _DROP
    raise TypeError(f"{path}: 不支持参与哈希的类型 {type(value).__name__}")


def canonical_json(payload: Any) -> str:
    """确定性 JSON 字符串（键排序、无空白、非 ASCII 原样、数字十进制规范化）。"""

    normalized = _canonicalize(payload, path="$")
    if normalized is _DROP:
        if isinstance(payload, Mapping):
            normalized = {}
        elif isinstance(payload, (list, tuple)):
            normalized = []
        else:
            normalized = None
    return json.dumps(
        normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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
