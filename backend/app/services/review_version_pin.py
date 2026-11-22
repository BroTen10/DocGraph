# -*- coding: utf-8 -*-
"""审查任务级**版本固定**（Task E3.3 / C1–C2）。

**一句话**：审查任务在**启动那一瞬**固定 "规则事实（RuleSetVersion）+ 图谱事实（版本图）"，
运行中发布不再改变在跑任务的口径；读不到版本事实时**显式标注或显式失败**，绝不静默用当前规则。

## 为什么要有这一层（现状取证）

E3.3 之前，一次审查任务的规则来自 **live ``rules`` 表的 ``enabled``**（``_load_enabled_rules``），
图谱来自 **``resolve_active_graph``**（同任务内解析 **2 次**：``run_graph_review`` 一次、
``_load_graph_data`` 一次）。这造成**三层撕裂**：

1. **时间**：读发生在 worker 线程而非启动时 ⇒ 一次发布即可改变在跑任务的口径；
2. **来源**：图来自版本投影、规则来自 live 表 ⇒ 同一任务两个事实源；
3. **同任务内二次解析**：OCR + 判定窗口是分钟级，中间发布 ⇒ 确定性结论与 LLM 意图来自不同规则集/图。

## 读哪个事实源（Q8 裁决）

**固定版本的事实**：``RuleSetVersionItem`` → ``RuleRevision.canonical_ast``（规则语义）
+ ``RuleExecutionPlan``（执行事实）+ 版本派生图（图谱事实）。live ``Rule`` 是 E2.7 的
**兼容投影**，只在 legacy 档读。

"零重写"的关键：``rule_projection.build_projection_row(ast, …, version, existing)`` 是**纯函数**，
本模块直接复用它把版本 AST 映射成审查视图 ⇒ **两条读径共用同一映射，无语义漂移**。

## 三档渐进（``review.version_pinned_mode``）

- ``off``：不解析，行为与引入前**逐字节一致**（live enabled + snapshot/active 图）；
- ``shadow``：解析并**记录** pin（可量化分歧），执行仍走 legacy；
- ``canary`` / ``on``：执行读版本事实。

无 published 版本时：``off`` 不解析；``shadow`` 记 ``no_published_version``；``canary/on``
**显式 legacy 标注**（``legacy_version_mode=true`` + 原因码，不拒绝启动）；
``review.version_pinned_require_version=true`` 时才拒绝（路由 409）。

## 硬约束（R-critical / R-intent / R-check / R-identity / R-rebuild）

- **绝不接受跨版本图回退**：``resolve_version_graph`` 会回退"同规则集最近一次成功投影"，
  pinned 档要求 ``served_version_id == rule_set_version_id``，否则视为
  ``active_projection_not_ready`` ⇒ 由 worker 重建一次 / 显式失败；
- **绝不静默用当前规则**：版本事实缺失 ⇒ 明确失败（或显式 legacy 标注 + 原因码）；
- ``rule_code``（``R%04d``）与 V2 图边的 ``rule_key``（``v2.<atomic_id>``）不是一个键：
  视图暴露 ``graph_rule_id`` 供意图关联（修 ``rule_code`` vs ``rule_key`` 缺口）；
- ``ReviewResult.rule_id`` 需要 live 行做身份映射 ⇒ best-effort 按 ``rule_no`` 映射，
  缺失计数写快照 ``identity.missing_rule_rows``；
- 重建放 **worker**（pin 已在请求内落库），只走 E3.2 的既有白名单入口。
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import (
    RuleIdentity,
    RuleRevision,
    RuleSetVersion,
    RuleSetVersionItem,
)
from . import rule_projection
from .settings_service import PipelineFlagsSnapshot, get_prompt, get_setting

logger = logging.getLogger(__name__)

#: 开关：审查任务固定 RuleSetVersion（E0.3 已有，四态，默认 off ⇒ 零新增 mode 键）。
MODE_KEY = "review.version_pinned_mode"
#: 严格档：规则集没有可固定版本时拒绝启动（默认 false ⇒ 不打断存量合同）。
REQUIRE_VERSION_KEY = "review.version_pinned_require_version"

#: 快照 schema 版本（键形状变化时 +1）。
PIN_SCHEMA_VERSION = 1

#: ``pin_source`` 取值域。
PIN_SOURCE_NONE = "none"
PIN_SOURCE_ACTIVE = "active_published"
PIN_SOURCE_EXPLICIT = "explicit"
PIN_SOURCE_REPLAY = "replay"
PIN_SOURCES: tuple[str, ...] = (
    PIN_SOURCE_NONE,
    PIN_SOURCE_ACTIVE,
    PIN_SOURCE_EXPLICIT,
    PIN_SOURCE_REPLAY,
)

#: 执行读径。
EXECUTION_LEGACY = "legacy"
EXECUTION_VERSION = "version"

#: ``legacy_reason`` 机读原因码（与 E3.2 ``versioned_graph_service`` 的原因码同一词表口径）。
REASON_MODE_OFF = "version_pinned_mode_off"
REASON_NO_PUBLISHED = "no_published_version"
REASON_EXPLICIT_SNAPSHOT = "explicit_snapshot"
REASON_VERSION_FACTS_MISSING = "version_facts_missing"
REASON_VERSION_EMPTY = "version_has_no_rule_items"
REASON_GRAPH_NOT_READY = "active_projection_not_ready"
REASON_GRAPH_REBUILD_FAILED = "version_graph_unavailable"
REASON_REPLAY_SOURCE_MISSING = "replay_source_missing"
#: 重放一个 legacy（非 pinned）源任务：忠实复现源任务的读径（live 规则 + snapshot 图）。
REASON_REPLAY_SOURCE_LEGACY = "replay_source_legacy"
#: 重放时**pin 无法复现**（版本事实缺失 / 版本图不可用且重建失败）⇒ 显式失败（409 / 任务 failed）。
#: 绝不静默改用当前 live 规则——那正是 E3.3 要消灭的版本撕裂。
REASON_REPLAY_PIN_UNAVAILABLE = "replay_pin_unavailable"
#: pinned 档**确定性检查不可用**：版本图读不出结果时，旧 4 类检查无法以"版本规则"绑定运行
#: （版本视图 ``check_category`` 恒为 None，见 ``rule_projection``），只能退化成无规则
#: （``rule=None``）的硬编码分支 = 静默少审 ⇒ 显式失败（R-check 的替代方案）。
REASON_CHECKS_UNAVAILABLE = "version_graph_checks_unavailable"

#: 版本状态里"可作为审查事实源"的集合（pinned 的 active 一定是 published；
#: 显式覆盖允许 superseded —— 历史重放必须能固定一个已被顶替的版本）。
PINNED_VERSION_STATUSES: frozenset[str] = frozenset({"published", "superseded"})

#: 结果 provenance 写入 ``ReviewResult.detail`` 的键。
RESULT_VERSION_KEY = "version"

#: 快照里**绝不允许**出现的键名（正文 / 凭据）。递归扫描用（测试与运行期共用）。
FORBIDDEN_SNAPSHOT_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "apikey",
        "authorization",
        "content",
        "messages",
        "prompt",
        "prompt_text",
        "rule_text",
        "secret",
        "system_prompt",
        "template",
        "text",
        "token",
        "user_prompt",
    }
)


class ReviewVersionError(RuntimeError):
    """版本固定的**业务性**失败（路由按 409 暴露，不静默降级）。

    ``code`` 是机读原因码（与 ``legacy_reason`` / 任务 ``error`` 同一词表）。
    """

    def __init__(self, message: str, *, code: str, details: Mapping[str, Any] | None = None):
        super().__init__(message)
        self.code = str(code)
        self.details = dict(details or {})


# ============================================================================
# 输出结构
# ============================================================================


@dataclass(frozen=True)
class PinnedRule:
    """版本 AST 映射出的**审查视图**（鸭子类型兼容 ``Rule`` 的消费面）。

    为什么不是 ORM 行：Q8 裁决要求审查读**版本事实**，而 live ``Rule`` 是 E2.7 的兼容投影
    （``check_category`` 恒为 None、本版没有的规则被置 ``enabled=False``）——
    把投影反读成事实源违反该模块的职责边界。本类只承载"审查要用的列"，
    全部由 ``rule_projection.build_projection_row`` 这个**纯函数**产出。

    ``id`` 是**身份映射**（R-identity）：best-effort 按 ``rule_no`` 找 live 行，
    找不到则为 ``None``（未投影的版本可能没有 live 行）。它不是规则事实的一部分。
    """

    id: uuid.UUID | None
    rule_no: int
    rule_key: str
    revision_id: uuid.UUID
    rule_set_id: uuid.UUID
    version_id: uuid.UUID
    rule_text: str
    doc_type: str | None
    check_category: str | None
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
    scenario: str | None
    tenant_id: Any = None

    @property
    def rule_code(self) -> str:
        """人类可读流水号（兼容 ``Rule.rule_code``）。"""
        return f"R{self.rule_no:04d}"

    @property
    def graph_rule_id(self) -> str:
        """**图谱边的 ``rule_id``**（V2 图是 identity 的 ``rule_key``，不是 ``R%04d``）。

        R-intent 缺口：``review_intent.compile_intents`` 原先用 ``rule.rule_code`` 关联
        图谱边，而 V2 图边写的是 ``rule_key`` ⇒ **V2 图上 ``by_rule`` 永不命中**，
        意图退化成 ``#requirement/#structure/#free`` 且 ``prelim=None``。
        """
        return str(self.rule_key or "")


@dataclass(frozen=True)
class PinnedRules:
    """一次"从版本读规则"的结果（含身份映射缺失计数）。"""

    rules: tuple[PinnedRule, ...]
    group_items_skipped: int = 0
    missing_rule_rows: int = 0

    def __iter__(self):
        return iter(self.rules)

    def __len__(self) -> int:
        return len(self.rules)

    @property
    def enabled_rules(self) -> tuple[PinnedRule, ...]:
        return tuple(rule for rule in self.rules if rule.enabled)


@dataclass(frozen=True)
class VersionFacts:
    """被固定的版本事实（启动时解析一次，只读）。"""

    version_id: uuid.UUID
    rule_set_id: uuid.UUID
    version_no: int
    content_hash: str
    schema_version: str
    status: str
    source: str | None = None
    publish_run_id: str | None = None

    def as_payload(self) -> dict[str, Any]:
        return {
            "version_id": str(self.version_id),
            "rule_set_id": str(self.rule_set_id),
            "version_no": int(self.version_no),
            "content_hash": self.content_hash,
            "schema_version": self.schema_version,
            "status": self.status,
            "source": self.source,
            "publish_run_id": self.publish_run_id,
        }


@dataclass(frozen=True)
class GraphPin:
    """固定版本的图解析事实（**只接受同版本自己的成功投影** —— R-critical）。"""

    graph_id: str | None
    asked_version_id: str | None
    served_version_id: str | None
    projection_id: str | None
    projector_version: str
    status: str
    fallback: bool
    reason_code: str | None
    read_mode: str
    node_count: int = 0
    edge_count: int = 0
    plan_count: int = 0
    compat_edge_count: int = 0
    needs_rebuild: bool = False

    @property
    def usable(self) -> bool:
        """能不能**直接**用它读图（同版本 + 非回退 + 有 graph_id）。"""

        return bool(self.graph_id) and not self.fallback

    def as_payload(self) -> dict[str, Any]:
        return {
            "graph_id": self.graph_id,
            "asked_version_id": self.asked_version_id,
            "served_version_id": self.served_version_id,
            "projection_id": self.projection_id,
            "projector_version": self.projector_version,
            "status": self.status,
            "fallback": bool(self.fallback),
            "reason_code": self.reason_code,
            "read_mode": self.read_mode,
            "counts": {
                "nodes": int(self.node_count),
                "edges": int(self.edge_count),
                "plans": int(self.plan_count),
                "compat_edges": int(self.compat_edge_count),
            },
            "needs_rebuild": bool(self.needs_rebuild),
        }


@dataclass(frozen=True)
class ReviewPin:
    """任务启动时冻结的 pin（写进 ``review_tasks`` 的四列 + ``pipeline_snapshot``）。"""

    legacy_version_mode: bool
    legacy_reason: str | None
    pin_source: str
    execution: str
    mode: str
    version: VersionFacts | None = None
    graph: GraphPin | None = None
    snapshot: dict[str, Any] = field(default_factory=dict)

    @property
    def version_id(self) -> uuid.UUID | None:
        return self.version.version_id if self.version is not None else None

    @property
    def graph_id(self) -> str | None:
        """运行期**唯一**的图来源（同版本自己的成功投影，否则 None ⇒ worker 重建）。"""

        return self.graph.graph_id if self.graph is not None else None

    @property
    def projection_id(self) -> uuid.UUID | None:
        if self.graph is None or not self.graph.projection_id:
            return None
        try:
            return uuid.UUID(str(self.graph.projection_id))
        except (TypeError, ValueError):  # pragma: no cover - 台账行 id 必为 UUID
            return None


@dataclass(frozen=True)
class StoredFlagsView:
    """从 ``pipeline_snapshot.flags`` 还原的**只读**开关视图。

    只实现 ``resolve_read_mode`` 消费的两个面（``kill_switch`` / ``effective``）：
    运行期读开关**只允许**走快照，绝不重新 ``get_pipeline_flags``（否则"任务启动时
    捕获配置版本与完整快照，运行中不得漂移"这条 §1.3 约束在 E3.3 上就不成立）。
    """

    kill_switch: bool
    modes: Mapping[str, str]
    snapshot_hash: str | None = None

    def effective(self, key: str) -> str:
        return str(self.modes.get(key, "off"))

    def is_live(self, key: str) -> bool:
        return self.effective(key) == "on"


# ============================================================================
# 哈希与快照卫生
# ============================================================================


def sha256_text(value: Any) -> str:
    """文本 sha256（空值 ⇒ 空串，便于"没记到"与"记到了空"区分）。"""

    if value is None:
        return ""
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def prompt_fingerprint(db: Session | None, tenant_id: uuid.UUID | None) -> dict[str, Any]:
    """启动时记下判定 / 建议两段提示词的**哈希**与模型身份（**绝不存正文**）。

    沿用 ``rule_shadow_adapter.build_prompt_snapshot`` / ``build_model_snapshot`` 的纪律：
    只存 ``sha256`` 与 ``base_url_host``，不存提示词正文、不存 api_key。

    模型身份取自 **settings**（``llm_model_name`` / ``llm_base_url``）而不是
    ``get_llm_client()``：后者在 API key 未配置时**构造即抛**，而"任务启动固定版本"
    绝不能依赖 LLM 凭据存在（没有 key 时审查仍应正常创建任务、判定阶段自行降级）。
    两者在正常配置下同值（``LLMClient`` 的默认 model/base_url 就来自 settings）。
    读取失败一律回落空哈希（任务创建不能被观测设施拖垮）。
    """

    out: dict[str, Any] = {
        "judge": {"prompt_key": "review.judge_system", "prompt_sha256": ""},
        "suggestion": {"prompt_key": "suggestion.system", "prompt_sha256": ""},
    }
    for slot, key in (("judge", "review.judge_system"), ("suggestion", "suggestion.system")):
        try:
            out[slot]["prompt_sha256"] = sha256_text(get_prompt(db, tenant_id, key))
        except Exception:  # pragma: no cover - 提示词读取失败不影响固定版本
            logger.warning("读取提示词哈希失败（不影响任务创建）: %s", key, exc_info=True)
    try:
        from urllib.parse import urlparse

        from ..config import settings as app_settings

        host = urlparse(str(getattr(app_settings, "llm_base_url", "") or "")).netloc or None
        model = str(getattr(app_settings, "llm_model_name", "") or "") or None
        for slot in ("judge", "suggestion"):
            out[slot]["model"] = model
            out[slot]["base_url_host"] = host
    except Exception:  # pragma: no cover - 配置不可读不影响任务创建
        logger.info("模型快照不可用（不影响任务创建）", exc_info=True)
    return out


def _fingerprint_matches(
    db: Session | None, tenant_id: uuid.UUID | None, stored: Mapping[str, Any]
) -> dict[str, bool]:
    """现场重算提示词哈希，与启动时记录逐项比对（只报告漂移，不改判定行为）。"""

    live = prompt_fingerprint(db, tenant_id)
    out: dict[str, bool] = {}
    for slot in ("judge", "suggestion"):
        pinned = stored.get(slot) if isinstance(stored.get(slot), Mapping) else {}
        out[slot] = bool(pinned.get("prompt_sha256")) and (
            str(pinned.get("prompt_sha256")) != str(live[slot]["prompt_sha256"])
        )
    return out


def scan_snapshot_hygiene(value: Any, *, path: str = "") -> list[str]:
    """递归扫描快照，返回违规键路径（正文 / 凭据类键名）。

    允许的"哈希"键名以 ``_sha256`` / ``_hash`` 结尾，因此本函数只看**键名**，
    不做内容启发式（避免把 UUID / 原因码误判成正文）。
    """

    findings: list[str] = []
    if isinstance(value, Mapping):
        for key, item in value.items():
            name = str(key)
            where = f"{path}.{name}" if path else name
            if name.strip().lower() in FORBIDDEN_SNAPSHOT_KEYS:
                findings.append(where)
            findings.extend(scan_snapshot_hygiene(item, path=where))
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            findings.extend(scan_snapshot_hygiene(item, path=f"{path}[{index}]"))
    return findings


def flags_payload(flags: PipelineFlagsSnapshot | None) -> dict[str, Any]:
    """开关快照 → ``pipeline_snapshot.flags``（只存 effective / 哈希 / kill switch）。"""

    if flags is None:
        return {"snapshot_hash": None, "kill_switch": False, "effective": {}}
    from .settings_service import MODE_KEYS

    return {
        "snapshot_hash": str(getattr(flags, "snapshot_hash", "") or "") or None,
        "config_hash": str(getattr(flags, "config_hash", "") or "") or None,
        "captured_at": (
            flags.captured_at.isoformat()
            if isinstance(getattr(flags, "captured_at", None), datetime)
            else None
        ),
        "kill_switch": bool(getattr(flags, "kill_switch", False)),
        "effective": {key: str(flags.effective(key)) for key in MODE_KEYS},
    }


def stored_flags_view(snapshot: Mapping[str, Any] | None) -> StoredFlagsView:
    """``pipeline_snapshot``（或其 ``flags`` 段）→ :class:`StoredFlagsView`（永不抛）。"""

    payload = snapshot if isinstance(snapshot, Mapping) else {}
    flags = payload.get("flags") if isinstance(payload.get("flags"), Mapping) else payload
    effective = flags.get("effective") if isinstance(flags.get("effective"), Mapping) else {}
    return StoredFlagsView(
        kill_switch=bool(flags.get("kill_switch", False)),
        modes={str(key): str(value) for key, value in effective.items()},
        snapshot_hash=(
            str(flags.get("snapshot_hash")) if flags.get("snapshot_hash") else None
        ),
    )


# ============================================================================
# 解析：启动时固定版本（Q3）
# ============================================================================


def _as_uuid(value: Any) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if value is None or str(value).strip() == "":
        return None
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None


def load_version_facts(
    db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID
) -> VersionFacts | None:
    """按租户读版本行（跨租户一律读不到 ⇒ 调用方按"事实缺失"处理）。"""

    row = db.execute(
        select(RuleSetVersion).where(
            RuleSetVersion.tenant_id == tenant_id,
            RuleSetVersion.id == version_id,
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    return VersionFacts(
        version_id=row.id,
        rule_set_id=row.rule_set_id,
        version_no=int(row.version_no),
        content_hash=str(row.content_hash or ""),
        schema_version=str(row.schema_version or ""),
        status=str(row.status or ""),
        source=str(row.source) if getattr(row, "source", None) else None,
        publish_run_id=str(row.publish_run_id) if row.publish_run_id else None,
    )


def resolve_graph_pin(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
    rule_set_id: uuid.UUID,
) -> GraphPin:
    """固定版本的图解析：**只接受同版本自己的成功投影**（R-critical）。

    ``resolve_version_graph`` 在"被问版本投影不是 projected"时会回退**同规则集最近一次
    成功投影**（可能是别的版本）——那正是"旧图 + 新规则"的撕裂。pinned 档一律拒绝：
    把回退结果原样记进审计（``served_version_id`` / ``fallback`` / ``reason_code``），
    但 ``graph_id`` 置空并标 ``needs_rebuild=True``，由 worker 重建一次或显式失败。
    """

    from . import versioned_graph_service as vgs
    from . import rule_graph_projector as projector

    resolution = vgs.resolve_version_graph(
        db,
        tenant_id=tenant_id,
        version_id=version_id,
        rule_set_id=rule_set_id,
        read_mode=vgs.READ_MODE_VERSION,
    )
    asked = str(version_id)
    served = resolution.served_version_id
    same_version = bool(served) and served == asked
    fallback = bool(resolution.fallback) or not same_version
    reason = resolution.reason_code
    if not same_version and reason is None:
        reason = vgs.REASON_PROJECTION_NOT_READY
    return GraphPin(
        # 跨版本回退的图**绝不**交给客户端 / 运行期（"宁可显式失败，不要跨版混用"）
        graph_id=(str(resolution.graph_id) if (resolution.graph_id and same_version) else None),
        asked_version_id=str(resolution.version_id or asked),
        served_version_id=served,
        projection_id=(str(resolution.projection_id) if same_version else None),
        projector_version=projector.PROJECTOR_VERSION,
        status=str(resolution.status or ""),
        fallback=fallback,
        reason_code=reason,
        read_mode=str(resolution.read_mode or ""),
        node_count=int(resolution.node_count),
        edge_count=int(resolution.edge_count),
        plan_count=int(resolution.plan_count),
        compat_edge_count=int(resolution.compat_edge_count),
        needs_rebuild=fallback,
    )


def build_snapshot(
    *,
    mode: str,
    pin_source: str,
    legacy_version_mode: bool,
    legacy_reason: str | None,
    execution: str,
    version: VersionFacts | None,
    graph: GraphPin | None,
    flags: PipelineFlagsSnapshot | None,
    pipeline_version: str,
    prompts: Mapping[str, Any] | None,
    rule_count: int = 0,
    group_items_skipped: int = 0,
    missing_rule_rows: int = 0,
    member_count: int | None = None,
) -> dict[str, Any]:
    """构造 ``pipeline_snapshot``：**只存哈希 / id / 计数 / 原因码**。

    键固定（Q2b）。``version`` / ``graph`` 在两处出现是有意的：
    ``pipeline_snapshot.version`` 等是**启动时冻结**的事实（写一次，worker 不重写）；
    worker 的运行期事实（是否重建、实际用了哪条检查路径、意图统计、提示词漂移）
    写在 ``pipeline_snapshot.runtime``（终态前**追加一次**）。
    """

    return {
        "schema": PIN_SCHEMA_VERSION,
        "mode": str(mode),
        "pin_source": str(pin_source),
        "pinned_at": datetime.now(timezone.utc).isoformat(),
        "legacy_version_mode": bool(legacy_version_mode),
        "legacy_reason": legacy_reason,
        "execution": {"read_mode": str(execution)},
        "pipeline_version": str(pipeline_version),
        "version": version.as_payload() if version is not None else {},
        "graph": graph.as_payload() if graph is not None else {},
        # ``rules`` = **启用**的版本成员数（真正会进判定的条数，与 legacy 档
        # ``_load_enabled_rules`` 口径一致）；``members`` = 版本成员总数。
        "intents": {"rule_id_key": "rule_key", "rules": int(rule_count)},
        "members": int(member_count if member_count is not None else rule_count),
        "judge": dict((prompts or {}).get("judge") or {}),
        "suggestion": dict((prompts or {}).get("suggestion") or {}),
        "flags": flags_payload(flags),
        "identity": {
            "rule_rows_mapped": int(rule_count) - int(missing_rule_rows),
            "missing_rule_rows": int(missing_rule_rows),
            "group_items_skipped": int(group_items_skipped),
            "enabled_members": int(rule_count),
            "members": int(member_count if member_count is not None else rule_count),
        },
    }


def _mode_flags(db: Session, tenant_id: uuid.UUID, rule_set_id: uuid.UUID) -> PipelineFlagsSnapshot:
    from .settings_service import get_pipeline_flags

    return get_pipeline_flags(db, tenant_id, rule_set_id=rule_set_id)


def resolve_review_pin(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    *,
    flags: PipelineFlagsSnapshot | None = None,
    pipeline_version: str = "legacy-v1",
    explicit_version_id: uuid.UUID | None = None,
    #: ``None`` ⇒ 由调用形态推断（显式版本 ⇒ explicit，解析 active ⇒ active_published）
    pin_source: str | None = None,
    snapshot_id: uuid.UUID | None = None,
    require_version: bool | None = None,
    snapshot_extra: Mapping[str, Any] | None = None,
    force_legacy: bool = False,
) -> ReviewPin:
    """启动时解析并冻结本次任务的版本 pin（**只读解析**，不建事务、不加锁）。

    Q3 裁决：在 ``start_review`` 的**同一请求事务**内、建任务行**之前**解析一次，
    与任务行同一次 commit（原子可见）。版本行不可变 + ``uq_rule_set_versions_published``
    保证至多一个 published ⇒ 解析与提交之间发布不会使 pin 失效。

    Args:
        explicit_version_id: 显式覆盖（历史重放 / 运维固定到某个具体版本）。
        pin_source: ``active_published`` / ``explicit`` / ``replay``。
        snapshot_id: 本次请求带了 legacy 快照 ⇒ 显式走 legacy 读径（绝不"版本规则 + 旧图"混用）。
        require_version: 覆盖严格档；``None`` 时读设置 ``review.version_pinned_require_version``。
        snapshot_extra: 追加进 ``pipeline_snapshot`` 的顶层键（如 replay 的 ``replay_of``）。
        force_legacy: 历史重放一个 legacy 源任务时**强制**走 legacy 执行读径
            （复制源 pin 但执行仍读 live + snapshot，忠实复现源任务的读法）。

    Raises:
        ReviewVersionError: 严格档下无可用版本事实（路由 409）。
    """

    extra = dict(snapshot_extra or {})
    if flags is None:
        flags = _mode_flags(db, tenant_id, rule_set_id)
    mode = str(flags.effective(MODE_KEY))
    if require_version is None:
        require_version = bool(get_setting(db, tenant_id, REQUIRE_VERSION_KEY, False))

    def _legacy(
        reason: str,
        *,
        source: str = PIN_SOURCE_NONE,
        version: VersionFacts | None = None,
        graph: GraphPin | None = None,
        rules_count: int = 0,
        groups: int = 0,
        missing_rows: int = 0,
        members: int | None = None,
    ) -> ReviewPin:
        payload = build_snapshot(
            mode=mode,
            pin_source=source,
            legacy_version_mode=True,
            legacy_reason=reason,
            execution=EXECUTION_LEGACY,
            version=version,
            graph=graph,
            flags=flags,
            pipeline_version=pipeline_version,
            prompts=prompt_fingerprint(db, tenant_id),
            rule_count=rules_count,
            group_items_skipped=groups,
            missing_rule_rows=missing_rows,
            member_count=members,
        )
        payload.update(extra)
        return ReviewPin(
            legacy_version_mode=True,
            legacy_reason=reason,
            pin_source=source,
            execution=EXECUTION_LEGACY,
            mode=mode,
            version=version,
            graph=graph,
            snapshot=payload,
        )

    # ---- off：不解析（行为与引入前逐字节一致）----
    #
    # **但显式指定版本优先于 off**（E3.3 审查修复 / Lead 裁决）：``explicit_version_id``
    # 来自 ``ReviewStartRequest.rule_set_version_id`` 或历史重放，都是**显式用户动作**。
    # 早期实现让 off 先早退，后果是：① 默认档下新端点 ``POST …/replay`` 会静默改用当前
    # live 规则跑（任务还是 completed、无 error，调用方从响应里看不出没复现版本）；
    # ② ``rule_set_version_id`` 变成静默 no-op。两者都与 Q5"复制源任务的 pin，**只在
    # 版本事实缺失时才失败**"直接冲突。显式动作 ⇒ 按 pin 记录并 ``execution=version``。
    if mode == "off" and explicit_version_id is None:
        return _legacy(REASON_MODE_OFF, source=PIN_SOURCE_NONE)

    # ---- 历史重放 legacy 源任务（源任务本身没有 pin）：复制读径，执行仍走 legacy ----
    if force_legacy and explicit_version_id is None:
        return _legacy(REASON_REPLAY_SOURCE_LEGACY, source=PIN_SOURCE_REPLAY)

    # ---- shadow：解析并记录 pin，执行仍走 legacy（可量化分歧）----
    # ``force_legacy`` + 显式版本 = 复现一个 shadow 源任务的 pin（执行仍 legacy）
    shadow = mode == "shadow" or (force_legacy and explicit_version_id is not None)
    shadow_reason = (
        REASON_REPLAY_SOURCE_LEGACY if force_legacy else "shadow_mode_records_pin_only"
    )

    # ---- 显式 legacy 快照：绝不"版本规则 + 旧图"混用 ----
    if snapshot_id is not None and explicit_version_id is None:
        return _legacy(REASON_EXPLICIT_SNAPSHOT, source=PIN_SOURCE_NONE)

    version: VersionFacts | None = None
    if explicit_version_id is not None:
        version = load_version_facts(db, tenant_id=tenant_id, version_id=explicit_version_id)
        # ``pin_source`` **原样保留**（off 档也要留痕：调用方是靠它区分 explicit/replay 的）
        source = pin_source or PIN_SOURCE_EXPLICIT
        if version is None:
            # 显式指定的版本事实缺失 ⇒ 绝不静默换一个版本
            if require_version or not shadow:
                raise ReviewVersionError(
                    f"指定的规则版本不存在: {explicit_version_id}",
                    code=REASON_VERSION_FACTS_MISSING,
                    details={"version_id": str(explicit_version_id)},
                )
            return _legacy(REASON_VERSION_FACTS_MISSING, source=PIN_SOURCE_EXPLICIT)
        if version.rule_set_id != rule_set_id or version.status not in PINNED_VERSION_STATUSES:
            raise ReviewVersionError(
                f"规则版本不可作为审查事实源: {explicit_version_id}"
                f"（规则集 {version.rule_set_id} / 状态 {version.status}）",
                code=REASON_VERSION_FACTS_MISSING,
                details={
                    "version_id": str(explicit_version_id),
                    "rule_set_id": str(version.rule_set_id),
                    "status": version.status,
                },
            )
    else:
        from . import versioned_graph_service as vgs

        active = vgs.active_published_version(db, tenant_id=tenant_id, rule_set_id=rule_set_id)
        source = PIN_SOURCE_ACTIVE
        if active is None:
            # 无 published 版本：off 不解析（上面已返回）；shadow 记录；
            # canary/on 显式 legacy 标注（不拒绝启动），严格档才拒绝。
            if require_version and not shadow:
                raise ReviewVersionError(
                    "规则集没有 active published 版本，无法固定审查版本",
                    code=REASON_NO_PUBLISHED,
                    details={"rule_set_id": str(rule_set_id)},
                )
            return _legacy(REASON_NO_PUBLISHED, source=PIN_SOURCE_NONE)
        version = load_version_facts(db, tenant_id=tenant_id, version_id=active.id)
        if version is None:  # pragma: no cover - 同一事务内刚读到行
            if require_version and not shadow:
                raise ReviewVersionError(
                    "active published 版本事实缺失",
                    code=REASON_VERSION_FACTS_MISSING,
                    details={"version_id": str(active.id)},
                )
            return _legacy(REASON_VERSION_FACTS_MISSING, source=PIN_SOURCE_NONE)

    # ---- 版本成员（规则事实）----
    loaded = load_pinned_rules(db, tenant_id=tenant_id, version=version)
    if not loaded.rules:
        if require_version and not shadow:
            raise ReviewVersionError(
                f"规则版本 {version.version_id} 没有可审查的规则成员",
                code=REASON_VERSION_EMPTY,
                details={"version_id": str(version.version_id)},
            )
        return _legacy(
            REASON_VERSION_EMPTY,
            source=source,
            version=version,
            groups=loaded.group_items_skipped,
            members=len(loaded.rules),
        )

    graph = resolve_graph_pin(
        db,
        tenant_id=tenant_id,
        version_id=version.version_id,
        rule_set_id=version.rule_set_id,
    )

    if shadow:
        # 记录 pin（可量化分歧），但**执行仍走 legacy**
        payload = build_snapshot(
            mode=mode,
            pin_source=source,
            legacy_version_mode=True,
            legacy_reason=shadow_reason,
            execution=EXECUTION_LEGACY,
            version=version,
            graph=graph,
            flags=flags,
            pipeline_version=pipeline_version,
            prompts=prompt_fingerprint(db, tenant_id),
            rule_count=len(loaded.enabled_rules),
            group_items_skipped=loaded.group_items_skipped,
            missing_rule_rows=loaded.missing_rule_rows,
            member_count=len(loaded.rules),
        )
        payload.update(extra)
        return ReviewPin(
            legacy_version_mode=True,
            legacy_reason=shadow_reason,
            pin_source=source,
            execution=EXECUTION_LEGACY,
            mode=mode,
            version=version,
            graph=graph,
            snapshot=payload,
        )

    # ---- canary / on：执行读版本事实 ----
    payload = build_snapshot(
        mode=mode,
        pin_source=source,
        legacy_version_mode=False,
        legacy_reason=None,
        execution=EXECUTION_VERSION,
        version=version,
        graph=graph,
        flags=flags,
        pipeline_version=pipeline_version,
        prompts=prompt_fingerprint(db, tenant_id),
        rule_count=len(loaded.enabled_rules),
        group_items_skipped=loaded.group_items_skipped,
        missing_rule_rows=loaded.missing_rule_rows,
        member_count=len(loaded.rules),
    )
    payload.update(extra)
    return ReviewPin(
        legacy_version_mode=False,
        legacy_reason=None,
        pin_source=source,
        execution=EXECUTION_VERSION,
        mode=mode,
        version=version,
        graph=graph,
        snapshot=payload,
    )


# ============================================================================
# 读取：从版本事实读规则（Q8 / R-intent / R-identity）
# ============================================================================


def _revision_rows(
    db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID
) -> list[tuple[RuleSetVersionItem, RuleRevision, RuleIdentity]]:
    """版本成员 → （成员行, 不可变修订, 稳定身份），按 ``ordinal``。"""

    stmt = (
        select(RuleSetVersionItem, RuleRevision, RuleIdentity)
        .join(
            RuleRevision,
            (RuleRevision.id == RuleSetVersionItem.rule_revision_id)
            & (RuleRevision.tenant_id == RuleSetVersionItem.tenant_id),
        )
        .join(
            RuleIdentity,
            (RuleIdentity.id == RuleRevision.rule_identity_id)
            & (RuleIdentity.tenant_id == RuleRevision.tenant_id),
        )
        .where(
            RuleSetVersionItem.tenant_id == tenant_id,
            RuleSetVersionItem.rule_set_version_id == version_id,
            RuleSetVersionItem.rule_revision_id.isnot(None),
        )
        .order_by(RuleSetVersionItem.ordinal.asc())
    )
    return [tuple(row) for row in db.execute(stmt).all()]  # type: ignore[misc]


def _live_rule_ids(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID, rule_nos: Sequence[int]
) -> dict[int, uuid.UUID]:
    """**唯一**允许碰 live ``rules`` 的读：只 select ``Rule.id`` / ``Rule.rule_no``。

    R-identity：``ReviewResult.rule_id`` 需要 live 行做身份映射（外键约束），
    但规则**内容**一律来自版本 AST。未投影的版本可能根本没有 live 行 ⇒ best-effort，
    缺失数如实计数（``identity.missing_rule_rows``），绝不因此换用 live 内容。
    """

    from ..models import Rule

    rows = db.execute(
        select(Rule.id, Rule.rule_no).where(
            Rule.tenant_id == tenant_id,
            Rule.rule_set_id == rule_set_id,
            Rule.rule_no.in_(list(rule_nos) or [-1]),
        )
    ).all()
    return {int(row.rule_no): row.id for row in rows}


def load_pinned_rules(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version: VersionFacts | RuleSetVersion,
) -> PinnedRules:
    """从**版本事实**读审查规则：items(ordinal, enabled) → ``canonical_ast`` → 纯函数映射。

    与 E2.7 的 live 投影**共用同一个** ``build_projection_row``，因此两条读径的
    列语义不可能漂移；区别只在"读谁的 AST"。
    """

    if isinstance(version, VersionFacts):
        facts = version
        version_row = db.execute(
            select(RuleSetVersion).where(
                RuleSetVersion.tenant_id == tenant_id,
                RuleSetVersion.id == facts.version_id,
            )
        ).scalar_one_or_none()
        if version_row is None:
            raise ReviewVersionError(
                f"规则版本事实缺失: {facts.version_id}",
                code=REASON_VERSION_FACTS_MISSING,
                details={"version_id": str(facts.version_id)},
            )
    else:  # pragma: no cover - 兼容直接传 ORM 行的调用方
        version_row = version
        facts = VersionFacts(
            version_id=version_row.id,
            rule_set_id=version_row.rule_set_id,
            version_no=int(version_row.version_no),
            content_hash=str(version_row.content_hash or ""),
            schema_version=str(version_row.schema_version or ""),
            status=str(version_row.status or ""),
        )

    rows = _revision_rows(db, tenant_id=tenant_id, version_id=facts.version_id)
    group_items = 0
    if not rows:
        # 版本只有分组项（或完全没有成员）：如实计数，不伪造规则
        total_items = db.execute(
            select(RuleSetVersionItem.id).where(
                RuleSetVersionItem.tenant_id == tenant_id,
                RuleSetVersionItem.rule_set_version_id == facts.version_id,
            )
        ).all()
        group_items = len(total_items)

    rule_nos = [int(identity.rule_no) for _item, _revision, identity in rows if identity.rule_no]
    live_ids = _live_rule_ids(
        db, tenant_id=tenant_id, rule_set_id=facts.rule_set_id, rule_nos=rule_nos
    )

    pinned: list[PinnedRule] = []
    missing_rows = 0
    for item, revision, identity in rows:
        ast = revision.canonical_ast if isinstance(revision.canonical_ast, Mapping) else {}
        if not isinstance(ast, Mapping) or not ast:
            # 修订没有 AST（不应发生：E2.1 起 canonical_ast 是发布前提）⇒ 跳过并计数
            logger.warning(
                "版本成员修订缺少 canonical_ast（跳过该成员）: revision=%s", revision.id
            )
            continue
        rule_no = int(identity.rule_no or 0)
        # 纯函数复用（Q8 "零重写"）：两条读径共用同一映射
        row = rule_projection.build_projection_row(
            ast,
            rule_no=rule_no,
            rule_key=str(identity.rule_key),
            revision_id=revision.id,
            version=version_row,
            enabled=bool(item.enabled),
            existing=None,  # 不读 live 行的 scenario/priority（那是投影事实，不是版本事实）
            actor="review.version_pin",
        )
        live_id = live_ids.get(rule_no)
        if live_id is None:
            missing_rows += 1
        pinned.append(
            PinnedRule(
                id=live_id,
                rule_no=rule_no,
                rule_key=str(identity.rule_key),
                revision_id=revision.id,
                rule_set_id=facts.rule_set_id,
                version_id=facts.version_id,
                rule_text=row.rule_text,
                doc_type=row.doc_type,
                check_category=row.check_category,
                tolerance=dict(row.tolerance or {}),
                enabled=bool(row.enabled),
                status=str(row.status),
                priority=int(row.priority),
                confidence=row.confidence,
                structure=row.structure,
                scope=row.scope,
                intents=list(row.intents or []),
                defects=list(row.defects or []),
                provenance=dict(row.provenance or {}),
                execution_route=row.execution_route,
                scenario=row.scenario,
                tenant_id=tenant_id,
            )
        )
    return PinnedRules(
        rules=tuple(pinned), group_items_skipped=group_items, missing_rule_rows=missing_rows
    )


# ============================================================================
# 运行期：pin 已经在任务行上，worker 只消费
# ============================================================================


def pin_from_snapshot(snapshot: Mapping[str, Any] | None) -> ReviewPin:
    """任务行的快照 / 列 → :class:`ReviewPin`（worker 侧**唯一**的读取入口）。

    只读快照，绝不重新解析版本或图（"运行中发布不影响任务"的机械保证）。
    """

    payload = snapshot if isinstance(snapshot, Mapping) else {}
    version_payload = payload.get("version") if isinstance(payload.get("version"), Mapping) else {}
    graph_payload = payload.get("graph") if isinstance(payload.get("graph"), Mapping) else {}
    version = None
    version_id = _as_uuid(version_payload.get("version_id"))
    if version_id is not None:
        version = VersionFacts(
            version_id=version_id,
            rule_set_id=_as_uuid(version_payload.get("rule_set_id")) or version_id,
            version_no=int(version_payload.get("version_no") or 0),
            content_hash=str(version_payload.get("content_hash") or ""),
            schema_version=str(version_payload.get("schema_version") or ""),
            status=str(version_payload.get("status") or ""),
            source=version_payload.get("source"),
            publish_run_id=version_payload.get("publish_run_id"),
        )
    counts = graph_payload.get("counts") if isinstance(graph_payload.get("counts"), Mapping) else {}
    graph = None
    if graph_payload:
        graph = GraphPin(
            graph_id=str(graph_payload["graph_id"]) if graph_payload.get("graph_id") else None,
            asked_version_id=graph_payload.get("asked_version_id"),
            served_version_id=graph_payload.get("served_version_id"),
            projection_id=graph_payload.get("projection_id"),
            projector_version=str(graph_payload.get("projector_version") or ""),
            status=str(graph_payload.get("status") or ""),
            fallback=bool(graph_payload.get("fallback", True)),
            reason_code=graph_payload.get("reason_code"),
            read_mode=str(graph_payload.get("read_mode") or ""),
            node_count=int(counts.get("nodes") or 0),
            edge_count=int(counts.get("edges") or 0),
            plan_count=int(counts.get("plans") or 0),
            compat_edge_count=int(counts.get("compat_edges") or 0),
            needs_rebuild=bool(graph_payload.get("needs_rebuild", True)),
        )
    legacy = bool(payload.get("legacy_version_mode", True))
    execution = EXECUTION_LEGACY if legacy else EXECUTION_VERSION
    return ReviewPin(
        legacy_version_mode=legacy,
        legacy_reason=payload.get("legacy_reason"),
        pin_source=str(payload.get("pin_source") or PIN_SOURCE_NONE),
        execution=execution,
        mode=str(payload.get("mode") or "off"),
        version=version,
        graph=graph,
        snapshot=dict(payload),
    )


def runtime_block(
    *,
    graph: GraphPin | None = None,
    rebuilt: bool = False,
    rebuild_reason: str | None = None,
    checks_source: str | None = None,
    intents_total: int | None = None,
    intents_with_prelim: int | None = None,
    results_total: int | None = None,
    prompt_drift: Mapping[str, bool] | None = None,
) -> dict[str, Any]:
    """worker 的运行期事实块（写进 ``pipeline_snapshot.runtime``，**只追加一次**）。"""

    payload: dict[str, Any] = {"rebuilt": bool(rebuilt), "rebuild_reason": rebuild_reason}
    if graph is not None:
        payload["graph"] = {
            **graph.as_payload(),
            "rebuilt": bool(rebuilt),
            "rebuild_reason": rebuild_reason,
        }
    if checks_source is not None:
        payload["checks"] = {"source": str(checks_source)}
    if intents_total is not None:
        payload["intents"] = {
            "total": int(intents_total),
            "with_prelim": int(intents_with_prelim or 0),
        }
    if results_total is not None:
        payload["results"] = {"total": int(results_total)}
    if prompt_drift is not None:
        payload["prompt_drift"] = {str(k): bool(v) for k, v in prompt_drift.items()}
    return payload


def detect_prompt_drift(
    db: Session | None, tenant_id: uuid.UUID | None, snapshot: Mapping[str, Any] | None
) -> dict[str, bool]:
    """运行期只**校验**提示词 / 模型是否与启动时一致（漂移只留痕，不改判定行为）。"""

    payload = snapshot if isinstance(snapshot, Mapping) else {}
    stored: dict[str, Any] = {}
    for slot in ("judge", "suggestion"):
        entry = payload.get(slot)
        stored[slot] = dict(entry) if isinstance(entry, Mapping) else {}
    try:
        return _fingerprint_matches(db, tenant_id, stored)
    except Exception:  # pragma: no cover - 校验失败不影响判定
        logger.info("提示词漂移校验失败（不影响判定）", exc_info=True)
        return {}


def replay_drift(
    db: Session | None,
    tenant_id: uuid.UUID | None,
    source_snapshot: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """历史重放的漂移标注（Q5：**如实标注而不假装确定**）。"""

    drift = detect_prompt_drift(db, tenant_id, source_snapshot)
    return {
        "prompt_drift": {key: value for key, value in drift.items() if value},
        "drifted": any(drift.values()),
    }


__all__ = [
    "EXECUTION_LEGACY",
    "EXECUTION_VERSION",
    "FORBIDDEN_SNAPSHOT_KEYS",
    "GraphPin",
    "MODE_KEY",
    "PINNED_VERSION_STATUSES",
    "PIN_SCHEMA_VERSION",
    "PIN_SOURCES",
    "PIN_SOURCE_ACTIVE",
    "PIN_SOURCE_EXPLICIT",
    "PIN_SOURCE_NONE",
    "PIN_SOURCE_REPLAY",
    "PinnedRule",
    "PinnedRules",
    "REASON_EXPLICIT_SNAPSHOT",
    "REASON_GRAPH_NOT_READY",
    "REASON_GRAPH_REBUILD_FAILED",
    "REASON_MODE_OFF",
    "REASON_NO_PUBLISHED",
    "REASON_REPLAY_SOURCE_MISSING",
    "REASON_VERSION_EMPTY",
    "REASON_VERSION_FACTS_MISSING",
    "REQUIRE_VERSION_KEY",
    "RESULT_VERSION_KEY",
    "ReviewPin",
    "ReviewVersionError",
    "StoredFlagsView",
    "VersionFacts",
    "build_snapshot",
    "detect_prompt_drift",
    "flags_payload",
    "load_pinned_rules",
    "load_version_facts",
    "pin_from_snapshot",
    "prompt_fingerprint",
    "replay_drift",
    "resolve_graph_pin",
    "resolve_review_pin",
    "runtime_block",
    "scan_snapshot_hygiene",
    "sha256_text",
    "stored_flags_view",
]
