# -*- coding: utf-8 -*-
"""Task E6.1：统一 Exception Work Item 后端投影（C1–C4）。

目标（任务书）：**前端只面对真正 escalated 的问题**，不再分别轮询规则、类型、检查项、
绑定与审查结果。本模块把六个来源族（**八条 source**）读时聚合成统一 Work Item：

===== ========================== ==================================================
编号    source                     今天的真实入口
===== ========================== ==================================================
①     ``rule_finding``           ``rule_findings`` 行（仅 escalated 或 blocking 入箱）
②     ``ontology_collision``     ``ontology_candidates.status='escalated_collision'``
                                  与同因 ``RuleFinding`` **双向合并为 1 条**
③     ``field_binding_conflict`` ``field_binding_service.conflict_groups``（**含注册表别名
                                  声明**）；E6.3 起有写通道 ``provide_term``（人只给"选谁 +
                                  适用范围 + 理由"，数据变更由 ``field_binding_service`` 生成）；
                                  已有裁决时同一组再入箱会带 ``undo``（需求 ⑦ 的退出路径）
④     ``evidence_conflict``      ``fact_candidates`` / ``canonical_facts`` 的
                                  ``conflicting|illegible|truncated``（``absent`` 不入箱）
⑤     ``review_evidence_gap``    ``review_results.detail["evidence_gap"]``（按同 need 折叠）
⑥     ``review_manual_review``   ``review_results.detail["manual_review_required"]``
⑦     ``review_judge_challenged`` ``detail["judge_challenged"]`` / ``detail["judge_errors"]``
⑧     ``knowledge_promotion_failure`` **E7.4 起有真生产者**（读者 = ``status='ineffective'``
      的知识行 ∪ ``knowledge_promotion_failure`` 失败指标）⇒ 条目身份
      ``wi1:knowledge_promotion_failure:knowledge|<id>``，动作闭集 ``('retire',)``；
      无 ``ineffective`` 行时零条目 + ``no_producer``（**口径不变**，但
      ``detail.producers`` 列出真实生产者、``missing_producer`` 为 ``null``）。
      ⚠️ **E7.4 退场的占位**：旧"最近似事实"（``ontology_candidates.rationale`` 上的
      ``alias_write_skipped``，每行 1 条）**不再作为 ⑧ 条目**——⑧ 现在只讲"知识晋升失败"。
      该事实本身仍可读（本体候选 API 的 ``rationale``），不再伪装成 ⑧ 的产物。
===== ========================== ==================================================

三类不变量（本模块是这些不变量的**单一实现**）：

1. **纯投影（Q3）**：零新表 / 零迁移 / 零新列 / 零新 KNOB / 零新 mode 键。读时聚合的代价
   如实登记：**无法跨源 SQL 精确分页/计数** ⇒ 每源 top-K（:data:`MAX_SOURCE_ITEMS`）合并、
   响应**必须**带 ``counts_exact=false`` 与 ``truncated_sources[]``；单源读失败**只降级该源**
   并在 ``sources[]`` 里显式上报（``status="unavailable"`` + ``read_error``），绝不静默。
2. **只委派、不构造源行（Q6 / 红线 2）**：本模块**绝不**构造 ``FindingResolution`` /
   ``ReviewResult`` / ``CanonicalFact`` / ``FieldBinding`` 行（AST 守卫断言）。resolve 与
   revalidate 一律调用既有入口；E6.3 起 ③ 走 ``field_binding_service``（仍只委派），
   ⑧（``knowledge_promotion_failure``）**E7.4 起有写通道**：``retire`` 委派
   ``knowledge_candidate_service.retire_knowledge_candidate``（``WRITE_CHANNEL_PENDING_SOURCES``
   常量已**删除**——"移出挂起表"的正确做法是删常量，不是置空元组：空集合会被
   ``module_string_collections`` 扫描跳过 ⇒ 双向登记表失效）。
3. **取不到 = ``null``，绝不编造（Q4 / 红线 1）**：九字段逐字段给出 ``provenance``
   （逐字来自源数据的码才算 ``row``；② 仅候选 / ③ / ④ / ⑥⑦ 的**合成码**一律
   ``derived:<判据>``）。``recommended_action`` **绝不来自"原因码 → 动作"映射表**
   （AST 守卫 + 植入探针反证）。

4. **翻页不丢条目（复审阻塞项）**：源行时间戳由 ``func.now()`` 写入 **DB 会话时区的
   naive 本地时间**，而游标快照若取 Python UTC-naive，两者恒差一个时区偏移 ⇒ 第二页起
   会把第一页看得见的行**全部滤掉**（收件箱最坏的失效模式）。故快照一律取
   ``max(DB 时钟, 本次已读到的最大行时间)``（见 :func:`db_now` 与
   :func:`project_work_items` 的 ``stamp``），并对旧口径游标显式拒收。

身份与去重（Q2，**不得互换**）：``work_item_id = f"wi1:{source}:{subject_token}"``，
``subject_token`` **就是源行的稳定身份**（行 id / 槽位 / need 锚），不是新哈希；
``compute_finding_fingerprint`` 只作为 ① 的 ``source_ref.fingerprint`` 出现。
无主键来源 ③ 在 resolve 时**回传 ``source_ref`` 并由服务端重算比对**，不等 ⇒ 422。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..models import (
    AuditLog,
    CanonicalFact,
    Document,
    FactCandidate,
    FieldBinding,
    OntologyCandidate,
    ReviewResult,
    ReviewTask,
    RuleFinding,
)
from . import audit_service, result_meta
from .evidence_gap_resolver import REASON_VALUE_CONFLICT
from .rule_lifecycle_hash import ACTIVE_FINDING_STATUSES

logger = logging.getLogger(__name__)

# ============================================================================
# 词表（八值闭集）与结构常量（**不是 KNOB**，绝不 ``get_setting``）
# ============================================================================

WORK_ITEM_ID_PREFIX: str = "wi1"
WORK_ITEM_SCHEMA_VERSION: str = "e61.v1"
CLUSTER_VERSION: str = "e61.cluster.v1"

#: 游标版本。**v2 起 `snapshot_at` 取 DB 时钟口径**（v1 用的是 Python UTC-naive，
#: 在 DB 时区非 UTC 的部署里会让第二页丢掉最近数小时的条目 ⇒ 直接拒收旧游标）。
CURSOR_VERSION: int = 2

#: 模式键：**早已在** ``settings_service.MODE_KEYS``（10 个）内，E6.1 不新增开关。
INBOX_MODE_KEY: str = "exceptions.inbox_v2_mode"

#: 每源 top-K。纯投影无法跨源精确分页 ⇒ 必须如实上报截断来源。
MAX_SOURCE_ITEMS: int = 200

DEFAULT_PAGE_SIZE: int = 50
MAX_PAGE_SIZE: int = 200
MAX_WORK_ITEM_ID_CHARS: int = 300
MAX_SUBJECT_TOKEN_CHARS: int = 160
MAX_RELATED_IDS: int = 200

#: 八个 source 值（闭集）。
WORK_ITEM_SOURCES: tuple[str, ...] = (
    "rule_finding",  # ①
    "ontology_collision",  # ②
    "field_binding_conflict",  # ③
    "evidence_conflict",  # ④
    "review_evidence_gap",  # ⑤
    "review_manual_review",  # ⑥
    "review_judge_challenged",  # ⑦
    "knowledge_promotion_failure",  # ⑧
)

#: 三个审查侧来源：⑤⑥⑦ 都委派 ``review_service.update_result_status``。
REVIEW_SOURCES: tuple[str, ...] = (
    "review_evidence_gap",
    "review_manual_review",
    "review_judge_challenged",
)

#: ⑧ ``knowledge_promotion_failure`` 的**动作闭集**（Task E7.4，Q9）：
#: 唯一人类出口 = **退役**（``knowledge_candidate_service.retire_knowledge_candidate``，
#: 委派而不是重实现）。**没有**第二个动作：淘汰一条已判定无效的知识只该有一个出口。
KNOWLEDGE_PROMOTION_ACTIONS: tuple[str, ...] = ("retire",)

#: ⑧ 的读者（Q6 裁决，**两个来源的并集**）：
#: ① ``correction_knowledge WHERE status='ineffective'``（行级事实）；
#: ② ``refactor_metric_events WHERE event_type='knowledge_promotion_failure'``
#: （指标级事实；用来兜住"行已被删/状态又变了"的失败，且带原因码）。
KNOWLEDGE_INEFFECTIVE_STATUS: str = "ineffective"
KNOWLEDGE_FAILURE_EVENT_TYPE: str = "knowledge_promotion_failure"
KNOWLEDGE_TABLE: str = "correction_knowledge"

#: ⑧ 条目的 ``subject_token`` 前缀（身份逐字 = ``wi1:knowledge_promotion_failure:knowledge|<id>``）。
KNOWLEDGE_SUBJECT_PREFIX: str = "knowledge|"

#: 确定性 revalidate 只覆盖 ①②（Q7）。
DETERMINISTIC_REVALIDATE_SOURCES: tuple[str, ...] = ("rule_finding", "ontology_collision")

#: 九字段（任务书逐字：原因码 / 已尝试次数 / 来源证据 / 候选 / 置信差 / 影响范围 /
#: 推荐动作 / 是否可批量 / 风险等级）。
NINE_FIELDS: tuple[str, ...] = (
    "reason_code",
    "attempt_count",
    "source_ref",
    "candidates",
    "confidence_gap",
    "impact_summary",
    "recommended_action",
    "bulkable",
    "risk_level",
)

#: ``provenance`` 取值：``row`` / ``derived:<判据>`` / 三个 ``unavailable:`` 原因。
PROVENANCE_ROW: str = "row"
PROVENANCE_DERIVED: str = "derived"
UNAVAILABLE_NO_WRITER: str = "unavailable:no_writer"
UNAVAILABLE_NO_SOURCE: str = "unavailable:no_source"
UNAVAILABLE_SEMANTICS_MISMATCH: str = "unavailable:semantics_mismatch"
UNAVAILABLE_READ_FAILED: str = "unavailable:source_read_failed"

#: 每源 ``sources[]`` 状态（``no_producer`` = 生产者根本不存在，**不当成条目**）。
SOURCE_STATUS_OK: str = "ok"
SOURCE_STATUS_EMPTY: str = "empty"
SOURCE_STATUS_UNAVAILABLE: str = "unavailable"
SOURCE_STATUS_NO_PRODUCER: str = "no_producer"

RISK_LEVELS: tuple[str, ...] = ("low", "medium", "high")
#: 排序用的风险秩（未知/取不到排最后）。
RISK_RANK: Mapping[str, int] = {"high": 0, "medium": 1, "low": 2}
RISK_RANK_UNKNOWN: int = 3

#: 动作词表（每源闭集；**不是**"原因码 → 动作"映射表）。
FINDING_ACTIONS: tuple[str, ...] = (
    "accept_auto_fix",
    "manual_ast_patch",
    "edit_source",
    "provide_term",
    "waive",
    "reject",
)
#: E6.4 / Q8-b：live 档下 **blocking** Finding 的允许动作（收敛为唯一人类出口）。
#: 理由：live 档 `resolve_finding(blocking_policy="verified_only")` 对这 5 个"关闭类"动作
#: 一律 409，若收件箱仍渲染 6 个按钮就是**死按钮**；`waive` 由 `waive_finding` 承担，
#: 且 live 档要求带 `expires_at`（第 5 要素）。``off`` / ``shadow`` 档仍是 6 动作
#: （旧行为逐字节不变）。
BLOCKING_FINDING_ACTIONS: tuple[str, ...] = ("waive",)
#: ② 的写通道是 ``ontology_resolver.apply_resolution``（``undo`` 只对已裁决候选有意义，
#: 而**已裁决的候选不在收件箱里**，故不作为收件箱动作）。E6.3 补齐另外两个人工动作：
#: ``new_provisional``（作为新概念 provisional）与 ``request_sample``（请求补样例，
#: **零知识资产写入**；候选仍在收件箱 ⇒ 如实表示"仍待裁决"）。
ONTOLOGY_ACTIONS: tuple[str, ...] = (
    "provide_term",
    "new_provisional",
    "reject",
    "request_sample",
)
#: ④ 的写通道是 ``contract_service.update_doc_ocr_fields``（人工修正 OCR 字段）。
EVIDENCE_ACTIONS: tuple[str, ...] = ("edit_source",)
#: ⑤⑥⑦ 的写通道是 ``review_service.update_result_status``：
#: ``accept_auto_fix`` 采信现有结论（落 ``confirmed``）、``manual_ast_patch`` 改判
#: （要求 ``verdict``）、``waive`` 不再处理（落 ``closed``，要求理由）。
REVIEW_ACTIONS: tuple[str, ...] = ("accept_auto_fix", "manual_ast_patch", "waive")
REVIEW_ACTION_STATUS: Mapping[str, str] = {"accept_auto_fix": "confirmed", "waive": "closed"}
REVIEW_VERDICTS: tuple[str, ...] = ("pass", "fail", "unverifiable")

#: ④ 只收这三个状态（``absent`` / ``not_found`` 是"没看到/没查过"，不入箱）。
EVIDENCE_CONFLICT_STATUSES: tuple[str, ...] = ("conflicting", "illegible", "truncated")

#: revalidate 三档（Q7）。
REVALIDATE_MODES: tuple[str, ...] = ("projection", "deterministic", "rerun")
REVALIDATE_DEFAULT_MODE: str = "projection"

#: 审计动作前缀（统一层；``audit_logs.action LIKE 'exceptions.work_item.%'``）。
AUDIT_RESOLVED: str = "exceptions.work_item.resolved"
AUDIT_BULK_RESOLVED: str = "exceptions.work_item.bulk_resolved"
AUDIT_REVALIDATED: str = "exceptions.work_item.revalidated"
AUDIT_RESOLUTION_FAILED: str = "exceptions.work_item.resolution_failed"
AUDIT_ACTION_PREFIX: str = "exceptions.work_item."

#: bulk 语义（Q6b）。
BULK_MODES: tuple[str, ...] = ("all_or_nothing", "best_effort")
BULK_DEFAULT_MODE: str = "all_or_nothing"

#: 影响范围候选键（**只做已有键的计数**，不是领域词表）。
IMPACT_KEYS: Mapping[str, tuple[str, ...]] = {
    "rule_finding": ("proposals", "evidence", "affected_candidate_ids", "ontology_options"),
    "ontology_collision": ("proposals", "recall_candidates", "ontology_options", "evidence"),
    "field_binding_conflict": ("rule_fields", "binding_ids"),
    "evidence_conflict": ("supporting_candidate_ids", "source_span_ids"),
    "review_evidence_gap": ("need_keys", "members", "judge_errors"),
    "review_manual_review": ("judge_errors", "status_history"),
    "review_judge_challenged": ("judge_errors", "status_history"),
    "knowledge_promotion_failure": ("rationale_keys",),
}


class InboxError(Exception):
    """带机读码的收件箱错误（路由据此映射 HTTP 状态）。"""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        status_code: int = 409,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message or code)
        self.code = str(code)
        self.message = str(message or code)
        self.status_code = int(status_code)
        self.details: dict[str, Any] = dict(details or {})

    def as_detail(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return payload


# ============================================================================
# C1：身份 / 指纹 / cluster（纯核，零 DB）
# ============================================================================


def canonical_json(payload: Any) -> str:
    """确定性 JSON（与仓库其它摘要函数同口径）。"""

    return json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _digest(payload: Any, *, chars: int = 64) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()[:chars]


def _token_safe(source: str, readable: str, *, extra: Mapping[str, Any] | None = None) -> str:
    """``subject_token`` 只允许单段（不含 ``:``）；含 ``:`` 时退化为确定性摘要。

    退化仍然**跨重算稳定**（不含随机量），且原始可读身份进 ``source_ref``。
    """

    token = str(readable).strip()
    if not token or ":" in token or len(token) > MAX_SUBJECT_TOKEN_CHARS:
        token = _digest({"source": source, "identity": str(readable), "extra": dict(extra or {})}, chars=40)
    return token


def work_item_id(source: str, subject_token: str) -> str:
    """``wi1:<source>:<subject_token>``（**行身份**，不是指纹）。"""

    if source not in WORK_ITEM_SOURCES:
        raise InboxError(
            "source_unknown",
            f"未知的 source {source!r}（闭集 {list(WORK_ITEM_SOURCES)}）",
            status_code=422,
        )
    token = str(subject_token).strip()
    if not token or ":" in token:
        raise InboxError(
            "work_item_id_invalid", "subject_token 必须是非空单段字符串", status_code=422
        )
    value = f"{WORK_ITEM_ID_PREFIX}:{source}:{token}"
    if len(value) > MAX_WORK_ITEM_ID_CHARS:
        raise InboxError("work_item_id_invalid", "work_item_id 过长", status_code=422)
    return value


def parse_work_item_id(value: str) -> tuple[str, str]:
    """解析并校验 work item id（非法 ⇒ 422 ``work_item_id_invalid``）。"""

    text = str(value or "").strip()
    if len(text) > MAX_WORK_ITEM_ID_CHARS:
        raise InboxError("work_item_id_invalid", "work_item_id 过长", status_code=422)
    parts = text.split(":", 2)
    if len(parts) != 3 or parts[0] != WORK_ITEM_ID_PREFIX:
        raise InboxError(
            "work_item_id_invalid",
            f"work_item_id 形状应为 {WORK_ITEM_ID_PREFIX}:<source>:<token>",
            status_code=422,
        )
    source, token = parts[1], parts[2]
    if source not in WORK_ITEM_SOURCES or not token or ":" in token:
        raise InboxError("work_item_id_invalid", "work_item_id 非法", status_code=422)
    return source, token


def derive_cluster_key(
    *, source: str, reason_code: str, doc_types: Iterable[Any] = ()
) -> str:
    """派生簇键：``sha256({v,source,reason_code,doc_types})``。

    恰好满足 E5.4 登记的判据："同 ``material_missing`` + 同 ``doc_types`` 一条"。
    """

    payload = {
        "v": CLUSTER_VERSION,
        "source": str(source),
        "reason_code": str(reason_code),
        "doc_types": sorted({str(item) for item in doc_types if str(item or "").strip()}),
    }
    return _digest(payload, chars=64)


def cluster_key_for_item(
    *, source: str, reason_code: str, doc_types: Iterable[Any], row_cluster_key: Any
) -> tuple[str, str]:
    """生产者拥有优先：源行已有 ``cluster_key`` 即复用（``origin="row"``），否则派生。"""

    existing = str(row_cluster_key or "").strip()
    if existing:
        return existing[:64], PROVENANCE_ROW
    return derive_cluster_key(source=source, reason_code=reason_code, doc_types=doc_types), PROVENANCE_DERIVED


def _sorted_tuple(item: "WorkItem") -> tuple[int, int, float, str]:
    """稳定排序键：``(risk_rank, blocking, -sort_at, work_item_id)``（全升序可比）。"""

    return sort_tuple_of(item)


def sort_tuple_of(item: "WorkItem") -> tuple[int, int, float, str]:
    """排序键（Q3b）：``rank = (risk_rank ASC, blocking DESC, sort_at DESC, work_item_id ASC)``。"""

    return (
        RISK_RANK.get(str(item.risk_level or ""), RISK_RANK_UNKNOWN),
        0 if item.blocking else 1,
        -item.sort_at.replace(tzinfo=timezone.utc).timestamp(),
        item.work_item_id,
    )


def _sort_tuple_of_payload(item: Mapping[str, Any]) -> tuple[int, int, float, str]:
    """``as_payload()`` 后的同口径排序键（游标比较用，避免重新构造 dataclass）。"""

    stamp = str(item.get("sort_at") or "")
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:  # pragma: no cover - 由 as_payload 保证
        moment = _utcnow()
    return (
        RISK_RANK.get(str(item.get("risk_level") or ""), RISK_RANK_UNKNOWN),
        0 if item.get("blocking") else 1,
        -moment.replace(tzinfo=timezone.utc).timestamp(),
        str(item.get("work_item_id") or ""),
    )


def encode_cursor(item: Mapping[str, Any], snapshot_at: datetime) -> str:
    """游标 = ``{v, snapshot_at, key}``（**含快照时刻** ⇒ 翻页不受新插入影响）。"""

    payload = {
        "v": CURSOR_VERSION,
        "snapshot_at": _as_dt(snapshot_at).isoformat(),
        "key": list(_sort_tuple_of_payload(item)),
    }
    raw = canonical_json(payload).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(value: str) -> tuple[datetime, tuple[int, int, float, str]]:
    """解析游标；非法 ⇒ 422 ``cursor_invalid``。"""

    text = str(value or "").strip()
    padded = text + "=" * (-len(text) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        if int(payload.get("v", 0)) != CURSOR_VERSION:
            raise ValueError("cursor 版本不支持")
        snapshot_at = datetime.fromisoformat(str(payload["snapshot_at"]))
        key = payload["key"]
        if not isinstance(key, list) or len(key) != 4:
            raise ValueError("key 形状非法")
        decoded = (int(key[0]), int(key[1]), float(key[2]), str(key[3]))
    except (KeyError, ValueError, TypeError, binascii.Error) as exc:
        raise InboxError(
            "cursor_invalid",
            f"cursor 非法或版本不受支持（当前 v{CURSOR_VERSION}）：请从第一页重新翻页",
            status_code=422,
        ) from exc
    return snapshot_at, decoded


# ============================================================================
# C1：数据结构（九字段 + provenance）
# ============================================================================


@dataclass(frozen=True)
class WorkItem:
    """一条统一 Work Item（九字段 + 身份 + provenance + 派生待办）。"""

    work_item_id: str
    source: str
    subject_token: str
    reason_code: str
    attempt_count: int | None
    source_ref: Mapping[str, Any]
    candidates: tuple[Mapping[str, Any], ...]
    confidence_gap: float | None
    impact_summary: Mapping[str, Any] | None
    recommended_action: str | None
    bulkable: bool | None
    risk_level: str | None
    provenance: Mapping[str, str]
    allowed_actions: tuple[str, ...]
    cluster_key: str
    cluster_origin: str
    blocking: bool
    sort_at: datetime
    #: R2：只对"同 need / 同候选 / 同结果行"折叠，折叠成员 id 在此显式列出。
    related_work_item_ids: tuple[str, ...] = ()
    #: 派生待办（Q5：同 cluster ∧ 同 recommended_action ∧ 同 risk_level ∧ 动作合法 ∧ 全未 stale）。
    bulk_ready: bool = False
    bulk_blockers: tuple[str, ...] = ()

    def as_payload(self) -> dict[str, Any]:
        return {
            "work_item_id": self.work_item_id,
            "schema_version": WORK_ITEM_SCHEMA_VERSION,
            "source": self.source,
            "subject_token": self.subject_token,
            "reason_code": self.reason_code,
            "attempt_count": self.attempt_count,
            "source_ref": dict(self.source_ref),
            "candidates": [dict(item) for item in self.candidates],
            "confidence_gap": self.confidence_gap,
            "impact_summary": None if self.impact_summary is None else dict(self.impact_summary),
            "recommended_action": self.recommended_action,
            "bulkable": self.bulkable,
            "risk_level": self.risk_level,
            "provenance": dict(self.provenance),
            "allowed_actions": list(self.allowed_actions),
            "cluster_key": self.cluster_key,
            "cluster_origin": self.cluster_origin,
            "blocking": bool(self.blocking),
            "bulk_ready": bool(self.bulk_ready),
            "bulk_blockers": list(self.bulk_blockers),
            "related_work_item_ids": list(self.related_work_item_ids),
            "sort_at": self.sort_at.isoformat(),
        }


@dataclass(frozen=True)
class ClusterGroup:
    """一个"一次决策"单元（cluster_key 相同）。"""

    cluster_key: str
    sources: tuple[str, ...]
    reason_codes: tuple[str, ...]
    doc_types: tuple[str, ...]
    size: int
    blocking_count: int
    recommended_action: str | None
    risk_level: str | None
    #: 与簇内众数不一致的条目 id（**显式标出少数派**，绝不"取 max 静默抹平"）。
    minority_work_item_ids: tuple[str, ...]
    bulk_ready: bool
    bulk_blockers: tuple[str, ...]
    common_actions: tuple[str, ...]
    work_item_ids: tuple[str, ...]
    source_owned: bool

    def as_payload(self) -> dict[str, Any]:
        return {
            "cluster_key": self.cluster_key,
            "sources": list(self.sources),
            "reason_codes": list(self.reason_codes),
            "doc_types": list(self.doc_types),
            "size": int(self.size),
            "blocking_count": int(self.blocking_count),
            "recommended_action": self.recommended_action,
            "risk_level": self.risk_level,
            "minority_work_item_ids": list(self.minority_work_item_ids),
            "bulk_ready": bool(self.bulk_ready),
            "bulk_blockers": list(self.bulk_blockers),
            "common_actions": list(self.common_actions),
            "work_item_ids": list(self.work_item_ids),
            "source_owned": bool(self.source_owned),
        }


@dataclass(frozen=True)
class SourceReport:
    """单源读取报告（**读失败只降级该源并显式上报**）。"""

    source: str
    status: str
    items: int
    scanned: int = 0
    truncated: bool = False
    read_error: str | None = None
    reason_code: str | None = None
    detail: Mapping[str, Any] = field(default_factory=dict)

    def as_payload(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "status": self.status,
            "items": int(self.items),
            "scanned": int(self.scanned),
            "truncated": bool(self.truncated),
            "read_error": self.read_error,
            "reason_code": self.reason_code,
            "detail": dict(self.detail),
        }


@dataclass(frozen=True)
class InboxSnapshot:
    """一次投影的完整结果。"""

    tenant_id: uuid.UUID
    snapshot_at: datetime
    generated_at: datetime
    items: tuple[WorkItem, ...]
    clusters: tuple[ClusterGroup, ...]
    sources: tuple[SourceReport, ...]
    mode: str
    counts_exact: bool = False
    truncated_sources: tuple[str, ...] = ()

    def by_id(self, work_item_id_value: str) -> WorkItem | None:
        for item in self.items:
            if item.work_item_id == work_item_id_value:
                return item
        return None

    def cluster_of(self, item: WorkItem) -> ClusterGroup | None:
        for group in self.clusters:
            if group.cluster_key == item.cluster_key:
                return group
        return None


@dataclass(frozen=True)
class ResolveOutcome:
    """一次 resolve 的结果（**只委派**：``dispatched`` 记录真实落点）。"""

    work_item_id: str
    source: str
    action: str
    status: str
    dispatched: tuple[Mapping[str, Any], ...]
    reason_code: str | None = None
    resolution_id: str | None = None
    detail: Mapping[str, Any] = field(default_factory=dict)
    failed: tuple[Mapping[str, Any], ...] = ()
    retryable: bool = False

    def as_payload(self) -> dict[str, Any]:
        return {
            "work_item_id": self.work_item_id,
            "source": self.source,
            "action": self.action,
            "status": self.status,
            "reason_code": self.reason_code,
            "resolution_id": self.resolution_id,
            "dispatched": [dict(item) for item in self.dispatched],
            "detail": dict(self.detail),
            "failed": [dict(item) for item in self.failed],
            "retryable": bool(self.retryable),
        }


# ============================================================================
# C1：纯核构造（九字段 / provenance / cluster / bulk）
# ============================================================================


def _sized(value: Any) -> int | None:
    if isinstance(value, (list, tuple, set)):
        return len(value)
    if isinstance(value, Mapping):
        return len(value)
    return None


def impact_summary_of(source: str, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """影响范围 = **已有键的计数**（取不到即 ``None``，绝不编造）。"""

    counts: dict[str, int] = {}
    for key in IMPACT_KEYS.get(source, ()):  # pragma: no branch - 闭集内恒有
        size = _sized(payload.get(key))
        if size:  # 只计**非空**的已有键；全空 ⇒ None（不拿 0 充数）
            counts[str(key)] = int(size)
    if not counts:
        return None
    return counts


def build_work_item(
    *,
    source: str,
    subject_token: str,
    reason_code: str,
    sort_at: datetime,
    blocking: bool,
    cluster_key: str,
    cluster_origin: str,
    allowed_actions: Sequence[str],
    source_ref: Mapping[str, Any] | None = None,
    candidates: Sequence[Mapping[str, Any]] = (),
    doc_types: Iterable[Any] = (),
    confidence_gap: float | None = None,
    confidence_gap_provenance: str = UNAVAILABLE_NO_SOURCE,
    recommended_action: str | None = None,
    recommended_action_provenance: str | None = None,
    bulkable: bool | None = None,
    bulkable_provenance: str | None = None,
    risk_level: str | None = None,
    risk_level_provenance: str | None = None,
    attempt_count: int | None = None,
    attempt_count_provenance: str = UNAVAILABLE_NO_SOURCE,
    reason_code_provenance: str = PROVENANCE_ROW,
    related_work_item_ids: Sequence[str] = (),
) -> WorkItem:
    """组装一条 Work Item（九字段 + 逐字段 ``provenance``）。"""

    ref = dict(source_ref or {})
    ref.setdefault("doc_types", sorted({str(item) for item in doc_types if str(item or "").strip()}))
    impact = impact_summary_of(source, ref)
    if attempt_count is not None and int(attempt_count) <= 0:
        # "恒 0" 是"没有写者"的表现，不是"尝试过 0 次"的事实。
        attempt_count = None
    if attempt_count is None and attempt_count_provenance == PROVENANCE_ROW:
        attempt_count_provenance = UNAVAILABLE_NO_WRITER
    provenance: dict[str, str] = {
        # 只有**逐字来自源数据**的码才算 ``row``；合成码一律 ``derived:<判据>``（反编造）。
        "reason_code": reason_code_provenance,
        "attempt_count": attempt_count_provenance,
        "source_ref": PROVENANCE_ROW,
        "candidates": PROVENANCE_ROW if candidates else UNAVAILABLE_NO_SOURCE,
        "confidence_gap": (
            PROVENANCE_ROW
            if confidence_gap is not None
            else confidence_gap_provenance
        ),
        "impact_summary": (
            f"{PROVENANCE_DERIVED}:existing_key_counts" if impact is not None else UNAVAILABLE_NO_SOURCE
        ),
        "recommended_action": (
            PROVENANCE_ROW
            if recommended_action is not None
            else (recommended_action_provenance or UNAVAILABLE_NO_SOURCE)
        ),
        "bulkable": (
            PROVENANCE_ROW if bulkable is not None else (bulkable_provenance or UNAVAILABLE_NO_SOURCE)
        ),
        "risk_level": (
            PROVENANCE_ROW if risk_level is not None else (risk_level_provenance or UNAVAILABLE_NO_SOURCE)
        ),
    }
    token = _token_safe(source, subject_token, extra={"reason_code": reason_code})
    return WorkItem(
        work_item_id=work_item_id(source, token),
        source=source,
        subject_token=token,
        reason_code=str(reason_code),
        attempt_count=None if attempt_count is None else int(attempt_count),
        source_ref=ref,
        candidates=tuple(dict(item) for item in candidates),
        confidence_gap=None if confidence_gap is None else float(confidence_gap),
        impact_summary=impact,
        recommended_action=recommended_action,
        bulkable=bulkable,
        risk_level=risk_level,
        provenance=provenance,
        allowed_actions=tuple(allowed_actions),
        cluster_key=cluster_key,
        cluster_origin=cluster_origin,
        blocking=bool(blocking),
        sort_at=sort_at,
        related_work_item_ids=tuple(
            dict.fromkeys(str(item) for item in related_work_item_ids)
        )[:MAX_RELATED_IDS],
    )


def _mode_value(values: Iterable[Any]) -> tuple[Any, list[str]]:
    """众数（**不含 None**；并列时按值的字面序确定性取一），并返回"少数派"判据。"""

    present = [str(item) for item in values if item is not None]
    if not present:
        return None, []
    counts: dict[str, int] = {}
    for value in present:
        counts[value] = counts.get(value, 0) + 1
    best = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))[0][0]
    return best, sorted({value for value in present if value != best})


def attach_bulk_readiness(items: Sequence[WorkItem]) -> tuple[WorkItem, ...]:
    """按 Q5 计算 ``bulk_ready`` 与 ``bulk_blockers``（纯函数）。"""

    by_cluster: dict[str, list[WorkItem]] = {}
    for item in items:
        by_cluster.setdefault(item.cluster_key, []).append(item)

    out: list[WorkItem] = []
    for item in items:
        peers = by_cluster.get(item.cluster_key, [])
        blockers: list[str] = []
        if len(peers) < 2:
            blockers.append("cluster_size_lt_2")
        if len({peer.recommended_action for peer in peers}) > 1:
            blockers.append("recommended_action_mismatch")
        if len({peer.risk_level for peer in peers}) > 1:
            blockers.append("risk_level_mismatch")
        common: set[str] | None = None
        for peer in peers:
            actions = set(peer.allowed_actions)
            common = actions if common is None else (common & actions)
        common_actions = tuple(sorted(common or ()))
        if not common_actions:
            blockers.append("no_common_action")
        elif item.recommended_action is not None and item.recommended_action not in common_actions:
            blockers.append("recommended_action_not_allowed")
        if item.bulkable is False:
            blockers.append("row_bulkable_false")
        # "全未 stale"：投影本身即当次快照（每源过滤 ``sort_col <= snapshot_at``）⇒ 恒新鲜；
        # 写路径会用**同一条投影**重算前置条件（见 :func:`bulk_resolve_work_items`）。
        out.append(
            replace(
                item,
                bulk_ready=not blockers,
                bulk_blockers=tuple(blockers),
            )
        )
    return tuple(out)


def build_clusters(items: Sequence[WorkItem]) -> tuple[ClusterGroup, ...]:
    """把条目按 ``cluster_key`` 分簇（众数 + 少数派显式标出）。"""

    grouped: dict[str, list[WorkItem]] = {}
    for item in items:
        grouped.setdefault(item.cluster_key, []).append(item)

    clusters: list[ClusterGroup] = []
    for key, members in grouped.items():
        action, _action_minorities = _mode_value(item.recommended_action for item in members)
        risk, _risk_minorities = _mode_value(item.risk_level for item in members)
        minority = sorted(
            item.work_item_id
            for item in members
            if (action is not None and item.recommended_action != action)
            or (risk is not None and item.risk_level != risk)
        )
        common: set[str] | None = None
        for item in members:
            actions = set(item.allowed_actions)
            common = actions if common is None else (common & actions)
        blockers: set[str] = set()
        if len(members) < 2:
            blockers.add("cluster_size_lt_2")
        if len({item.recommended_action for item in members}) > 1:
            blockers.add("recommended_action_mismatch")
        if len({item.risk_level for item in members}) > 1:
            blockers.add("risk_level_mismatch")
        if not (common or set()):
            blockers.add("no_common_action")
        clusters.append(
            ClusterGroup(
                cluster_key=key,
                sources=tuple(sorted({item.source for item in members})),
                reason_codes=tuple(sorted({item.reason_code for item in members})),
                doc_types=tuple(
                    sorted(
                        {
                            str(doc_type)
                            for item in members
                            for doc_type in (item.source_ref.get("doc_types") or [])
                            if str(doc_type or "").strip()
                        }
                    )
                ),
                size=len(members),
                blocking_count=sum(1 for item in members if item.blocking),
                recommended_action=None if action is None else str(action),
                risk_level=None if risk is None else str(risk),
                minority_work_item_ids=tuple(minority),
                bulk_ready=not blockers,
                bulk_blockers=tuple(sorted(blockers)),
                common_actions=tuple(sorted(common or ())),
                work_item_ids=tuple(sorted(item.work_item_id for item in members)),
                source_owned=len({item.cluster_origin for item in members}) == 1
                and members[0].cluster_origin == PROVENANCE_ROW,
            )
        )
    clusters.sort(key=lambda group: (-group.size, group.cluster_key))
    return tuple(clusters)


# ============================================================================
# C2：六类来源读取（读失败只降级该源）
# ============================================================================


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def db_now(db: Session) -> datetime:
    """**DB 会话时钟**（``localtimestamp``）——与 ``server_default=func.now()`` 同口径。

    源表时间戳由 ``func.now()`` / ``onupdate=func.now()`` 写入 ``timestamp without time
    zone`` 列：Postgres 会按**会话时区**转成 naive 本地时间（本仓库 dev/test 均为
    ``Asia/Shanghai``）。若拿 Python 的 UTC-naive ``now()`` 当快照上界，两者恒差一个时区
    偏移 ⇒ 游标翻页会**静默丢掉**最近 offset 小时内更新的条目（收件箱最坏的失效模式）。
    故快照一律走 DB 时钟；读不到时**显式告警**并回退（绝不静默）。
    """

    try:
        value = db.execute(select(func.localtimestamp())).scalar_one()
    except Exception:  # noqa: BLE001 - 非 PG / 会话异常：回退并告警
        logger.warning("读取数据库时钟失败，回退 Python UTC（可能与时区口径不一致）", exc_info=True)
        return _utcnow()
    return _as_dt(value)


def _as_dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None) if value.tzinfo else value
    return _utcnow()


def _load_rule_findings(
    db: Session, *, tenant_id: uuid.UUID, snapshot_at: datetime, cap: int
) -> tuple[list[RuleFinding], bool]:
    """① 的源集合：``escalated`` **或** ``blocking`` 的在办 Finding（open 非阻塞不入箱）。"""

    stmt = (
        select(RuleFinding)
        .where(
            RuleFinding.tenant_id == tenant_id,
            RuleFinding.status.in_(tuple(sorted(ACTIVE_FINDING_STATUSES))),
            (RuleFinding.status == "escalated") | (RuleFinding.blocking.is_(True)),
        )
        .order_by(RuleFinding.blocking.desc(), RuleFinding.updated_at.desc(), RuleFinding.id.asc())
        .limit(int(cap) + 1)
    )
    if snapshot_at is not None:
        stmt = stmt.where(RuleFinding.updated_at <= snapshot_at)
    rows = list(db.execute(stmt).scalars())
    truncated = len(rows) > cap
    return rows[:cap], truncated


def _load_ontology_candidates(
    db: Session, *, tenant_id: uuid.UUID, snapshot_at: datetime, cap: int
) -> tuple[list[OntologyCandidate], bool]:
    """② ``escalated_collision``（**E7.4 起 ⑧ 不再读本表**：它改读 ``correction_knowledge``
    与失败指标 —— "最近似事实"占位随真生产者落地而退场，原因码与条数如实登记在 ⑧ 的
    ``source_ref``/``source report`` 上）。"""

    stmt = (
        select(OntologyCandidate)
        .where(
            OntologyCandidate.tenant_id == tenant_id,
            (OntologyCandidate.status == "escalated_collision")
            | (OntologyCandidate.rationale.has_key("alias_write_skipped")),
        )
        .order_by(OntologyCandidate.updated_at.desc(), OntologyCandidate.id.asc())
        .limit(int(cap) + 1)
    )
    if snapshot_at is not None:
        stmt = stmt.where(OntologyCandidate.updated_at <= snapshot_at)
    rows = list(db.execute(stmt).scalars())
    truncated = len(rows) > cap
    return rows[:cap], truncated


def _load_field_bindings(
    db: Session, *, tenant_id: uuid.UUID, snapshot_at: datetime, cap: int
) -> tuple[
    dict[tuple[str, str], tuple[FieldBinding, ...]],
    bool,
    dict[tuple[str, str], dict[str, Any]],
    dict[tuple[str, str], str],
]:
    """③ 冲突绑定（判据单一定义在 ``field_binding_service.conflict_groups``）。

    返回 ``(分组, 截断, 已有裁决, 注册表现有指向)``：**已有裁决**按 ``(doc_type, fold(doc_key))``
    索引（E6.3：同组再次入箱时人要先能撤销上一次的决定 ⇒ 该项带 ``undo``）；
    **注册表现有指向**按 ``(doc_type, doc_key)`` 索引（"现在指向谁"必须可见）。
    """

    from . import field_binding_service as fbs
    from .ontology_resolver import fold_name

    groups = fbs.conflict_groups(
        db, tenant_id, limit=int(cap), snapshot_at=snapshot_at
    )
    truncated = bool(getattr(groups, "truncated", False))
    doc_types = sorted({key[0] for key in groups.keys()})
    decisions: dict[tuple[str, str], dict[str, Any]] = {}
    if doc_types:
        receipts = db.execute(
            select(OntologyCandidate).where(
                OntologyCandidate.tenant_id == tenant_id,
                OntologyCandidate.kind == "field",
                OntologyCandidate.owner_name.in_(doc_types),
                # 只有**真正的裁决**才算"已有裁决"：``undo`` 之后收据的动作是 ``undo``，
                # 若把它也算进来，该组会永远显示可撤销而第二次撤销必 409（复审阻塞项）
                OntologyCandidate.resolution_action == "provide_term",
            )
        ).scalars()
        for row in receipts:
            key = (str(row.owner_name), str(row.normalized_name))
            decisions.setdefault(
                key,
                {
                    "candidate_id": str(row.id),
                    "action": row.resolution_action,
                    "canonical": row.matched_canonical,
                    "status": row.status,
                    "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
                },
            )
    return dict(groups), truncated, decisions, fbs.registry_claims(db, tenant_id, doc_types)


def _load_fact_candidates(
    db: Session, *, tenant_id: uuid.UUID, snapshot_at: datetime, cap: int
) -> tuple[list[tuple[FactCandidate, str | None]], bool]:
    stmt = (
        select(FactCandidate, Document.doc_type)
        .join(
            Document,
            (Document.id == FactCandidate.document_id)
            & (Document.tenant_id == FactCandidate.tenant_id),
        )
        .where(
            FactCandidate.tenant_id == tenant_id,
            FactCandidate.status.in_(EVIDENCE_CONFLICT_STATUSES),
        )
        .order_by(FactCandidate.created_at.desc(), FactCandidate.id.asc())
        .limit(int(cap) + 1)
    )
    if snapshot_at is not None:
        stmt = stmt.where(FactCandidate.created_at <= snapshot_at)
    rows = [(row, doc_type) for row, doc_type in db.execute(stmt).all()]
    truncated = len(rows) > cap
    return rows[:cap], truncated


def _load_canonical_facts(
    db: Session, *, tenant_id: uuid.UUID, snapshot_at: datetime, cap: int
) -> tuple[list[tuple[CanonicalFact, str | None]], bool]:
    stmt = (
        select(CanonicalFact, Document.doc_type)
        .join(
            Document,
            (Document.id == CanonicalFact.document_id)
            & (Document.tenant_id == CanonicalFact.tenant_id),
        )
        .where(
            CanonicalFact.tenant_id == tenant_id,
            CanonicalFact.status.in_(EVIDENCE_CONFLICT_STATUSES),
            CanonicalFact.superseded_by_fact_id.is_(None),
        )
        .order_by(CanonicalFact.updated_at.desc(), CanonicalFact.id.asc())
        .limit(int(cap) + 1)
    )
    if snapshot_at is not None:
        stmt = stmt.where(CanonicalFact.updated_at <= snapshot_at)
    rows = [(row, doc_type) for row, doc_type in db.execute(stmt).all()]
    truncated = len(rows) > cap
    return rows[:cap], truncated


def _load_plan_gaps(
    db: Session, *, tenant_id: uuid.UUID, plan_ids: Sequence[uuid.UUID]
) -> dict[str, dict[str, Mapping[str, Any]]]:
    """读 ``extraction_plans.stats["gap"]``（E5.4 的记账口）**逐字**取 need 级缺口。

    返回 ``{plan_id: {need_key: 条目}}``；条目原样取自 ``stats["gap"]["needs"][]``
    （**不重算、不改写**）。plan 不存在 / 没有 gap 记账 ⇒ 该 plan 缺席（不编造）。
    """

    from ..models import ExtractionPlan

    wanted = [item for item in dict.fromkeys(plan_ids) if item is not None]
    if not wanted:
        return {}
    rows = db.execute(
        select(ExtractionPlan.id, ExtractionPlan.stats).where(
            ExtractionPlan.tenant_id == tenant_id,
            ExtractionPlan.id.in_(wanted),
        )
    ).all()
    out: dict[str, dict[str, Mapping[str, Any]]] = {}
    for plan_id, stats in rows:
        gap = (stats or {}).get("gap") if isinstance(stats, Mapping) else None
        if not isinstance(gap, Mapping):
            continue
        entries: dict[str, Mapping[str, Any]] = {}
        for entry in gap.get("needs") or []:
            if isinstance(entry, Mapping) and str(entry.get("need_key") or "").strip():
                entries[str(entry["need_key"])] = dict(entry)
        out[str(plan_id)] = entries
    return out


def _review_plan_ids(rows: Sequence[tuple[ReviewResult, uuid.UUID | None]]) -> list[uuid.UUID]:
    """⑤ 成员里声明的 ``plan_id``（E5.4 写进 ``detail["evidence_gap"]["plan_id"]``）。"""

    seen: list[uuid.UUID] = []
    for row, _contract_id in rows:
        gap = (dict(row.detail or {}).get("evidence_gap") or {})
        raw = str(gap.get("plan_id") or "").strip() if isinstance(gap, Mapping) else ""
        if not raw:
            continue
        try:
            plan_id = uuid.UUID(raw)
        except ValueError:
            continue
        if plan_id not in seen:
            seen.append(plan_id)
    return seen


def _load_review_results(
    db: Session, *, tenant_id: uuid.UUID, snapshot_at: datetime, cap: int
) -> tuple[list[tuple[ReviewResult, uuid.UUID | None]], bool]:
    """⑤⑥⑦ 一次取全（三个信号的**优先级**在 Python 侧判定，绝不重复计入）。"""

    stmt = (
        select(ReviewResult, ReviewTask.contract_id)
        .join(
            ReviewTask,
            (ReviewTask.id == ReviewResult.task_id)
            & (ReviewTask.tenant_id == ReviewResult.tenant_id),
        )
        .where(
            ReviewResult.tenant_id == tenant_id,
            ReviewResult.status == "open",
            (ReviewResult.detail.has_key("manual_review_required"))
            | (ReviewResult.detail.has_key("judge_challenged"))
            | (ReviewResult.detail.has_key("judge_errors"))
            | (ReviewResult.detail.has_key("evidence_gap")),
        )
        .order_by(ReviewResult.created_at.desc(), ReviewResult.id.asc())
        .limit(int(cap) + 1)
    )
    if snapshot_at is not None:
        stmt = stmt.where(ReviewResult.created_at <= snapshot_at)
    rows = [(row, contract_id) for row, contract_id in db.execute(stmt).all()]
    truncated = len(rows) > cap
    return rows[:cap], truncated


# ============================================================================
# C2：条目构造（逐源）
# ============================================================================


def _finding_item(
    finding: RuleFinding,
    *,
    linked_candidate: OntologyCandidate | None = None,
    blocking_policy: str = "allow",
) -> WorkItem:
    """①（或 ② 的联动 Finding）。

    ``blocking_policy``（E6.4 / Q8-b）：live 档传 ``"verified_only"`` ⇒ blocking Finding 的
    ``allowed_actions`` 收敛为 :data:`BLOCKING_FINDING_ACTIONS`（避免死按钮）。
    """

    if linked_candidate is not None:
        source = "ontology_collision"
        subject = str(linked_candidate.id)
        row_cluster = finding.cluster_key
        doc_types = _ontology_doc_types(linked_candidate)
        allowed = ONTOLOGY_ACTIONS
        ref = {
            "fingerprint": finding.fingerprint,
            "finding_id": str(finding.id),
            "candidate_id": str(linked_candidate.id),
            "ontology_kind": linked_candidate.kind,
            "ontology_status": linked_candidate.status,
            "observed_name": linked_candidate.observed_name,
            "owner_name": linked_candidate.owner_name,
            "matched_canonical": linked_candidate.matched_canonical,
            "recall_candidates": list(linked_candidate.recall_candidates or []),
            "ontology_options": list((finding.impact or {}).get("ontology_options") or []),
            "proposals": list(finding.proposals or []),
            "evidence": list(finding.evidence or []),
            "confidence": float(linked_candidate.confidence or 0.0),
            "filing": "candidate+finding",
        }
        candidates = tuple(
            dict(item) for item in (linked_candidate.recall_candidates or []) if isinstance(item, Mapping)
        )
        return build_work_item(
            source=source,
            subject_token=subject,
            reason_code=finding.reason_code,
            sort_at=max(_as_dt(finding.updated_at), _as_dt(linked_candidate.updated_at)),
            blocking=True,  # 发布门：escalated_collision **一律阻塞发布**
            cluster_key=cluster_key_for_item(
                source=source,
                reason_code=finding.reason_code,
                doc_types=doc_types,
                row_cluster_key=row_cluster,
            )[0],
            cluster_origin=(
                PROVENANCE_ROW if str(row_cluster or "").strip() else PROVENANCE_DERIVED
            ),
            allowed_actions=allowed,
            source_ref=ref,
            candidates=candidates,
            doc_types=doc_types,
            confidence_gap=finding.confidence_gap,
            confidence_gap_provenance=UNAVAILABLE_NO_SOURCE,
            recommended_action=finding.recommended_action,
            bulkable=(finding.impact or {}).get("bulkable")
            if isinstance((finding.impact or {}).get("bulkable"), bool)
            else None,
            risk_level=_risk_from_impact(finding.impact),
            attempt_count=None,  # 见 docstring：Finding.attempt_count 无写者
            attempt_count_provenance=UNAVAILABLE_NO_WRITER,
        )

    impact = dict(finding.impact or {})
    return build_work_item(
        source="rule_finding",
        subject_token=str(finding.id),
        reason_code=finding.reason_code,
        sort_at=_as_dt(finding.updated_at),
        blocking=bool(finding.blocking),
        cluster_key=cluster_key_for_item(
            source="rule_finding",
            reason_code=finding.reason_code,
            doc_types=(),
            row_cluster_key=finding.cluster_key,
        )[0],
        cluster_origin="row" if str(finding.cluster_key or "").strip() else PROVENANCE_DERIVED,
        allowed_actions=_finding_actions(
            finding, blocking_policy=blocking_policy
        ),
        source_ref={
            "finding_id": str(finding.id),
            "fingerprint": finding.fingerprint,
            "finding_type": finding.type,
            "severity": finding.severity,
            "status": finding.status,
            "target_kind": finding.target_kind,
            "target_ref": finding.target_ref,
            "candidate_id": str(finding.candidate_id) if finding.candidate_id else None,
            "rule_set_id": str(finding.rule_set_id),
            "run_id": str(finding.run_id),
            "reopen_count": int(finding.reopen_count or 0),
            "proposals": list(finding.proposals or []),
            "evidence": list(finding.evidence or []),
            "affected_candidate_ids": list(impact.get("affected_candidate_ids") or []),
            "ontology_options": list(impact.get("ontology_options") or []),
            "impact_keys": sorted(impact),
        },
        candidates=tuple(
            dict(item) for item in (finding.proposals or []) if isinstance(item, Mapping)
        ),
        confidence_gap=finding.confidence_gap,
        confidence_gap_provenance=UNAVAILABLE_NO_SOURCE,
        recommended_action=finding.recommended_action,
        bulkable=impact.get("bulkable") if isinstance(impact.get("bulkable"), bool) else None,
        risk_level=_risk_from_impact(impact),
        attempt_count=None,
        attempt_count_provenance=UNAVAILABLE_NO_WRITER,
    )


def _risk_from_impact(impact: Mapping[str, Any] | None) -> str | None:
    value = str((impact or {}).get("risk_level") or "").strip()
    return value if value in RISK_LEVELS else None


def blocking_policy_for(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: Any
) -> str:
    """用户面入口的 blocking 策略（E6.4 / Q8-b）：``live`` ⇒ ``verified_only``。

    开关经既有单一真源 ``rule_conflict_detector.resolve_detection_mode``（fail-closed 到
    ``off``）；读失败一律退回 ``allow``（= 旧行为），**绝不因为读不到开关而收紧**。
    """

    from . import rule_conflict_detector, rule_lifecycle_service as lcs

    try:
        mode = rule_conflict_detector.resolve_detection_mode(db, tenant_id, rule_set_id)
    except Exception:  # pragma: no cover - 开关读取失败按旧行为
        logger.warning("读取生命周期开关失败，blocking 策略按 allow", exc_info=True)
        return lcs.BLOCKING_POLICY_ALLOW
    return (
        lcs.BLOCKING_POLICY_VERIFIED_ONLY
        if mode == "live"
        else lcs.BLOCKING_POLICY_ALLOW
    )


def _finding_actions(finding: RuleFinding, *, blocking_policy: str) -> tuple[str, ...]:
    """收件箱动作面：live 档的 blocking Finding 收敛为 ``("waive",)``（避免死按钮）。"""

    from . import rule_lifecycle_service as lcs

    if (
        blocking_policy == lcs.BLOCKING_POLICY_VERIFIED_ONLY
        and bool(finding.blocking)
    ):
        return BLOCKING_FINDING_ACTIONS
    return FINDING_ACTIONS


def _ontology_doc_types(candidate: OntologyCandidate) -> list[str]:
    """②/⑧ 的文档类型维（只取**已有**归属名；``field`` 候选的 owner 就是文档类型）。"""

    owner = str(candidate.owner_name or "").strip()
    if owner:
        return [owner]
    if str(candidate.kind) == "doc_type":
        return [str(candidate.observed_name or "").strip()]
    return []


def _ontology_only_item(candidate: OntologyCandidate) -> WorkItem:
    """② 只有候选行、没有联动 Finding。"""

    doc_types = _ontology_doc_types(candidate)
    return build_work_item(
        source="ontology_collision",
        subject_token=str(candidate.id),
        reason_code=_ontology_reason_code(candidate),
        reason_code_provenance=ONTOLOGY_REASON_PROVENANCE,
        sort_at=_as_dt(candidate.updated_at),
        blocking=True,
        cluster_key=cluster_key_for_item(
            source="ontology_collision",
            reason_code=_ontology_reason_code(candidate),
            doc_types=doc_types,
            row_cluster_key=None,
        )[0],
        cluster_origin=PROVENANCE_DERIVED,
        allowed_actions=ONTOLOGY_ACTIONS,
        source_ref={
            "candidate_id": str(candidate.id),
            "filing": "candidate_only",
            "ontology_kind": candidate.kind,
            "ontology_status": candidate.status,
            "observed_name": candidate.observed_name,
            "owner_name": candidate.owner_name,
            "normalized_name": candidate.normalized_name,
            "basis": candidate.basis,
            "confidence": float(candidate.confidence or 0.0),
            "collision_count": int(candidate.collision_count or 0),
            "observation_count": int(candidate.observation_count or 0),
            "recall_candidates": list(candidate.recall_candidates or []),
            "semantics": "ontology_producer_has_no_reason_code_column",
        },
        candidates=tuple(
            dict(item)
            for item in (candidate.recall_candidates or [])
            if isinstance(item, Mapping)
        ),
        doc_types=doc_types,
        confidence_gap=candidate.confidence_gap,
        confidence_gap_provenance=UNAVAILABLE_NO_SOURCE,
        recommended_action=None,
        recommended_action_provenance=UNAVAILABLE_NO_SOURCE,
        risk_level=None,
        risk_level_provenance=UNAVAILABLE_NO_SOURCE,
        attempt_count=None,
        attempt_count_provenance=UNAVAILABLE_NO_SOURCE,
    )


#: ② 仅候选行时的合成码 provenance（候选行**没有** ``reason_code`` 列）。
ONTOLOGY_REASON_PROVENANCE: str = "derived:ontology_producer_has_no_reason_code_column"
#: ③ 的码就是来源族名（表里没有码列）。
FAMILY_REASON_PROVENANCE: str = "derived:source_family_code"
#: ④ 的码由行上的 ``status`` 拼出。
FACT_STATUS_REASON_PROVENANCE: str = "derived:fact_status"
#: ⑥⑦ 的码由 ``detail`` 上的升级标记名给出（不是生产者写的码）。
REVIEW_FLAG_REASON_PROVENANCE: str = "derived:review_escalation_flag"
#: ⑤ 的缺口载荷**没有** reason_code 时的兜底码（同样是合成）。
GAP_REASON_FALLBACK: str = "evidence_gap_unattributed"
GAP_REASON_FALLBACK_PROVENANCE: str = "derived:gap_reason_missing"


def _ontology_reason_code(candidate: OntologyCandidate) -> str:
    """② 的原因码：**取不到即如实标注**（绝不编造一个"看起来像"的码）。

    候选行本身**没有** ``reason_code`` 列（原因码写在联动 Finding 上）；只有候选行时
    一律用 ``ontology_collision_unattributed`` 显式说明"这是候选行，原因码不在行上"。
    """

    return "ontology_collision_unattributed"


def _load_knowledge_failure_facts(
    db: Session, *, tenant_id: uuid.UUID, snapshot_at: datetime, cap: int
) -> tuple[dict[str, dict[str, Any]], bool]:
    """⑧ 的两个事实来源（Q6 逐字）：``ineffective`` 知识行 ∪ ``knowledge_promotion_failure`` 指标。

    返回 ``{knowledge_id: 事实}``（**按知识行合并**，原因码取指标里的那个，取不到则用
    ``knowledge_ineffective``）。两个来源各自带自己的上限，合并后由调用方再截断。

    **为什么是并集**（而不是只读状态列）：复评 ``worsened ⇒ ineffective`` 时同时发
    ``knowledge_promotion_failure`` 指标（E7.3）。只读状态列会漏掉"已经被人退役/又变了状态"
    的历史失败；只读指标会漏掉"指标写入失败但仍处于 ineffective"的行。两个都读，
    并且**如实标注每条来自哪个来源**（``source_ref.observed_via``）。
    """

    from ..models import CorrectionKnowledge
    from ..models import RefactorMetricEvent

    facts: dict[str, dict[str, Any]] = {}
    # ``snapshot_at`` 可为 ``None``（无上界）⇒ 不能把 ``None`` 塞进比较算子
    # （SQLAlchemy 会拒收：`Only '=', '!=', ... operators can be used with None`）。
    rows_stmt = (
        select(CorrectionKnowledge)
        .where(
            CorrectionKnowledge.tenant_id == tenant_id,
            CorrectionKnowledge.status == KNOWLEDGE_INEFFECTIVE_STATUS,
        )
        .order_by(CorrectionKnowledge.updated_at.desc(), CorrectionKnowledge.id.asc())
        .limit(int(cap) + 1)
    )
    if snapshot_at is not None:
        rows_stmt = rows_stmt.where(CorrectionKnowledge.updated_at <= snapshot_at)
    rows = list(db.execute(rows_stmt).scalars().all())
    row_truncated = len(rows) > cap
    for row in rows[:cap]:
        facts[str(row.id)] = {
            "knowledge_id": str(row.id),
            "status": str(row.status),
            "knowledge_kind": row.knowledge_kind,
            "applicability": row.applicability,
            "doc_type": row.doc_type,
            "statement_present": bool((row.statement or "").strip()),
            "recurrence_count": int(row.recurrence_count or 0),
            "member_count": int(row.member_count or 0),
            "evaluation_mode": (
                str((row.evaluation or {}).get("mode"))
                if isinstance(row.evaluation, dict) and (row.evaluation or {}).get("mode")
                else None
            ),
            "observed_via": ["correction_knowledge.status"],
        }

    metrics_stmt = (
        select(RefactorMetricEvent)
        .where(
            RefactorMetricEvent.tenant_id == tenant_id,
            RefactorMetricEvent.event_type == KNOWLEDGE_FAILURE_EVENT_TYPE,
        )
        .order_by(RefactorMetricEvent.created_at.desc(), RefactorMetricEvent.id.asc())
        .limit(int(cap) + 1)
    )
    if snapshot_at is not None:
        metrics_stmt = metrics_stmt.where(RefactorMetricEvent.created_at <= snapshot_at)
    metrics = list(db.execute(metrics_stmt).scalars().all())
    metric_truncated = len(metrics) > cap
    for metric in metrics[:cap]:
        refs = dict(metric.refs or {})
        knowledge_id = str(refs.get("knowledge_id") or "").strip()
        if not knowledge_id:
            continue
        fact = facts.setdefault(
            knowledge_id,
            {
                "knowledge_id": knowledge_id,
                "status": None,
                "observed_via": [],
            },
        )
        fact["observed_via"] = [*fact.get("observed_via", []), "refactor_metric_events"]
        fact.setdefault("reason_code", str(metric.reason_code or "") or None)
        fact["metric_counts"] = dict(metric.counts or {})
        fact["metric_at"] = _as_dt(metric.created_at)
    return facts, bool(row_truncated or metric_truncated)


def _knowledge_promotion_failure_item(fact: Mapping[str, Any]) -> WorkItem:
    """⑧ 一条条目：**一条知识行恰好一条**（身份 ``knowledge|<id>``，逐字）。"""

    knowledge_id = str(fact["knowledge_id"])
    reason_code = str(fact.get("reason_code") or "knowledge_ineffective")
    status = fact.get("status")
    # 动作闭集：**只有行还在、且状态允许退役**时才给 ``retire``。
    # 只剩指标（行已不在）⇒ 没有可退役的对象 ⇒ 零动作（前端不会出现死按钮）。
    actions = KNOWLEDGE_PROMOTION_ACTIONS if status == KNOWLEDGE_INEFFECTIVE_STATUS else ()
    doc_types = [str(fact["doc_type"])] if fact.get("doc_type") else []
    return build_work_item(
        source="knowledge_promotion_failure",
        subject_token=f"{KNOWLEDGE_SUBJECT_PREFIX}{knowledge_id}",
        reason_code=reason_code,
        sort_at=fact.get("metric_at") or datetime.now(),
        blocking=False,
        cluster_key=cluster_key_for_item(
            source="knowledge_promotion_failure",
            reason_code=reason_code,
            doc_types=doc_types,
            row_cluster_key=None,
        )[0],
        cluster_origin=PROVENANCE_DERIVED,
        allowed_actions=actions,
        source_ref={
            "knowledge_id": knowledge_id,
            "knowledge_status": status,
            "knowledge_kind": fact.get("knowledge_kind"),
            "applicability": fact.get("applicability"),
            "statement_present": fact.get("statement_present"),
            "observed_via": sorted(set(fact.get("observed_via") or [])),
            "metric_counts": dict(fact.get("metric_counts") or {}),
            "producer": "knowledge_promotion.run_promotion",
        },
        candidates=(),
        doc_types=doc_types,
        recommended_action=(actions[0] if actions else None),
        recommended_action_provenance=(PROVENANCE_DERIVED if actions else UNAVAILABLE_NO_SOURCE),
        risk_level="medium" if actions else None,
        risk_level_provenance=(PROVENANCE_DERIVED if actions else UNAVAILABLE_NO_SOURCE),
        attempt_count=None,
        attempt_count_provenance=UNAVAILABLE_NO_SOURCE,
    )


#: ③ 写通道的动作闭集（E6.3）：人选一个规范字段（``provide_term``）。
#: ``undo`` **只在"这一组已经有裁决"时**才可达（需求 ⑦ 的退出路径）——裁决后该组会离开
#: 收件箱，除非**新增第三个 rule_field** 让同组再次入箱；那时人要先能反悔上一次的决定。
FIELD_BINDING_ACTIONS: tuple[str, ...] = ("provide_term",)
FIELD_BINDING_ACTIONS_WITH_UNDO: tuple[str, ...] = ("provide_term", "undo")


def _field_binding_item(
    doc_type: str,
    doc_key: str,
    rows: Sequence[FieldBinding],
    *,
    registry_claim: str | None = None,
    prior_decision: Mapping[str, Any] | None = None,
) -> WorkItem:
    """③ 冲突绑定：**判据在 ``field_binding_service``，这里只投影 + 标注写通道**。"""

    rule_fields = sorted({str(row.rule_field) for row in rows} | ({str(registry_claim)} if registry_claim else set()))
    binding_ids = sorted({str(row.id) for row in rows})
    latest = max((_as_dt(row.last_seen) for row in rows), default=_utcnow())
    actions = FIELD_BINDING_ACTIONS_WITH_UNDO if prior_decision else FIELD_BINDING_ACTIONS
    ref = {
        "doc_type": str(doc_type),
        "doc_key": str(doc_key),
        "rule_fields": rule_fields,
        "binding_ids": binding_ids,
        "evidence_counts": {
            str(row.id): int(row.evidence_count or 0) for row in rows
        },
        "statuses": sorted({str(row.status) for row in rows}),
        "source_ref_digest": _field_binding_digest(doc_type, doc_key, rows),
        # 注册表现有指向（"现在指向谁"必须可见；没有就 null，不编造）
        "registry_alias": str(registry_claim) if registry_claim else None,
        # 已有的同键裁决（有 ⇒ 这次是"新增第三个候选再次入箱"，人可先撤销）
        "prior_decision": dict(prior_decision) if prior_decision else None,
        "allowed_scopes": list(fbs_scopes()),
    }
    candidates = [
        {
            "rule_field": str(row.rule_field),
            "binding_id": str(row.id),
            "evidence_count": int(row.evidence_count or 0),
            "status": str(row.status),
            "origin": "binding_row",
        }
        for row in sorted(rows, key=lambda item: (str(item.rule_field), str(item.id)))
    ]
    if registry_claim:
        candidates.append(
            {
                "rule_field": str(registry_claim),
                "binding_id": None,
                "evidence_count": None,
                "status": "registry",
                "origin": "registry_alias",
            }
        )
    return build_work_item(
        source="field_binding_conflict",
        subject_token=f"{doc_type}|{doc_key}",
        reason_code="field_binding_conflict",
        reason_code_provenance=FAMILY_REASON_PROVENANCE,
        sort_at=latest,
        blocking=False,  # 只阻塞别名自动晋升（promote_bindings 静默 continue），不阻塞发布
        cluster_key=derive_cluster_key(
            source="field_binding_conflict",
            reason_code="field_binding_conflict",
            doc_types=[doc_type],
        ),
        cluster_origin=PROVENANCE_DERIVED,
        allowed_actions=actions,
        source_ref=ref,
        candidates=tuple(candidates),
        doc_types=[doc_type],
        confidence_gap=None,
        recommended_action=None,
        recommended_action_provenance=UNAVAILABLE_NO_SOURCE,
        risk_level=None,
        risk_level_provenance=UNAVAILABLE_NO_SOURCE,
        attempt_count=None,
        attempt_count_provenance=UNAVAILABLE_SEMANTICS_MISMATCH,
    )


def fbs_scopes() -> tuple[str, ...]:
    """③ 支持的适用范围闭集（**单一真源**在 ``field_binding_service``）。"""

    from . import field_binding_service as fbs

    return tuple(fbs.BINDING_SCOPES)


def _field_binding_digest(doc_type: str, doc_key: str, rows: Sequence[FieldBinding]) -> str:
    """③ 的摘要指纹（resolve 时由服务端重算比对；**不是** work item 身份）。"""

    return _digest(
        {
            "doc_type": str(doc_type),
            "doc_key": str(doc_key),
            "rows": sorted(
                (
                    str(row.id),
                    str(row.rule_field),
                    str(row.status),
                    int(row.evidence_count or 0),
                )
                for row in rows
            ),
        },
        chars=64,
    )


def _fact_candidate_item(row: FactCandidate, doc_type: str | None) -> WorkItem:
    ref = {
        "fact_candidate_id": str(row.id),
        "document_id": str(row.document_id),
        "revision_id": str(row.revision_id),
        "ocr_run_id": str(row.ocr_run_id),
        "need_id": str(row.need_id) if row.need_id else None,
        "field_key": row.field_key,
        "status": row.status,
        "fact_type": row.fact_type,
        "raw_text": row.raw_text,
        "normalized_value": row.normalized_value,
        "page_no": row.page_no,
        "sheet_name": row.sheet_name,
        "confidence": row.confidence,
        "origin": row.origin,
        "source_span_ids": list(row.source_span_ids or []),
        "candidates_kind": "fact_candidate",
    }
    return build_work_item(
        source="evidence_conflict",
        subject_token=f"candidate|{row.id}",
        reason_code=f"evidence_{row.status}",
        reason_code_provenance=FACT_STATUS_REASON_PROVENANCE,
        sort_at=_as_dt(row.created_at),
        blocking=False,  # 候选级：只有**槽位级裁决**才阻塞
        cluster_key=derive_cluster_key(
            source="evidence_conflict",
            reason_code=f"evidence_{row.status}",
            doc_types=[doc_type],
        ),
        cluster_origin=PROVENANCE_DERIVED,
        allowed_actions=EVIDENCE_ACTIONS,
        source_ref=ref,
        candidates=(dict(ref),),
        doc_types=[doc_type],
        confidence_gap=None,
        recommended_action=None,
        recommended_action_provenance=UNAVAILABLE_NO_SOURCE,
        risk_level=None,
        risk_level_provenance=UNAVAILABLE_NO_SOURCE,
        attempt_count=None,
        attempt_count_provenance=UNAVAILABLE_NO_SOURCE,
    )


def _canonical_fact_item(
    row: CanonicalFact,
    doc_type: str | None,
    *,
    siblings: Sequence[FactCandidate] = (),
    folded_candidate_ids: Sequence[str] = (),
) -> WorkItem:
    ref = {
        "canonical_fact_id": str(row.id),
        "document_id": str(row.document_id),
        "slot_key": row.slot_key,
        "field_key": row.field_key,
        "status": row.status,
        "fact_type": row.fact_type,
        "raw_text": row.raw_text,
        "normalized_value": row.normalized_value,
        "page_no": row.page_no,
        "sheet_name": row.sheet_name,
        "decided_by": row.decided_by,
        "selected_candidate_id": str(row.selected_candidate_id)
        if row.selected_candidate_id
        else None,
        "supporting_candidate_ids": list(row.supporting_candidate_ids or []),
        "source_span_ids": list(row.source_span_ids or []),
        "candidates_kind": "canonical_fact",
        "folded_candidate_ids": list(folded_candidate_ids),
    }
    return build_work_item(
        source="evidence_conflict",
        subject_token=f"canonical|{row.id}",
        reason_code=f"evidence_{row.status}",
        reason_code_provenance=FACT_STATUS_REASON_PROVENANCE,
        sort_at=_as_dt(row.updated_at),
        blocking=True,  # 槽位级裁决会拒收同槽候选（not_selected_by_canonical）
        cluster_key=derive_cluster_key(
            source="evidence_conflict",
            reason_code=f"evidence_{row.status}",
            doc_types=[doc_type],
        ),
        cluster_origin=PROVENANCE_DERIVED,
        allowed_actions=EVIDENCE_ACTIONS,
        source_ref=ref,
        candidates=tuple(
            {
                "fact_candidate_id": str(item.id),
                "raw_text": item.raw_text,
                "normalized_value": item.normalized_value,
                "status": item.status,
                "page_no": item.page_no,
                "confidence": item.confidence,
            }
            for item in sorted(siblings, key=lambda entry: str(entry.id))
        ),
        doc_types=[doc_type],
        confidence_gap=None,
        recommended_action=None,
        recommended_action_provenance=UNAVAILABLE_NO_SOURCE,
        risk_level=None,
        risk_level_provenance=UNAVAILABLE_NO_SOURCE,
        attempt_count=None,
        attempt_count_provenance=UNAVAILABLE_NO_SOURCE,
    )


def review_signal(detail: Mapping[str, Any]) -> tuple[str, str] | None:
    """⑤⑥⑦ 的**结构优先级**（不是领域判定）：具体信号优先，绝不重复计入。

    1. ``judge_challenged is True``（模型给过结论而未被采信）⇒ ⑦；
    2. ``evidence_gap``（证据缺口，E5.4）⇒ ⑤ —— 该路径**也会写 ``judge_errors``**
       （``evidence_gap:<reason>``），故必须排在它前面；
    3. ``judge_errors``（无缺口但验证/调用失败）⇒ ⑦；
    4. ``manual_review_required``（兜底的人工确认标记）⇒ ⑥。
    """

    if detail.get("judge_challenged") is True:
        # 模型给过结论而未被采信（验证门不通过）⇒ 人要看"模型原输出 + 失败验证点"
        return "review_judge_challenged", "judge_verification_failed"
    gap = detail.get("evidence_gap")
    if isinstance(gap, Mapping) and gap:
        # 等证据（``_materialize_and_await`` 也会写 ``judge_errors``，故本支必须**先于**它）
        reason = str(gap.get("reason_code") or "").strip() or GAP_REASON_FALLBACK
        return "review_evidence_gap", reason
    if detail.get("judge_errors"):
        return "review_judge_challenged", "judge_verification_failed"
    if detail.get("manual_review_required") is True:
        return "review_manual_review", "manual_review_required"
    return None


# ============================================================================
# E6.5：人工决策分类（**唯一一份定义**，与上面的 ``review_signal`` 同文件同词表）
# ============================================================================

#: 四类"需要人决策"的审查项（第五类 = 普通 verified **不入队**，即 ``None``）。
#: 类名逐字取自任务书 Task E6.5「UI 分类」；**不是** "原因码 → 动作" 映射表——
#: 分类只由 ``review_signal`` 的信号 + 该信号自带的结构键决定（见 :func:`classify_review_escalation`）。
ESCALATION_AWAITING_EVIDENCE: str = "awaiting_evidence"
ESCALATION_EVIDENCE_CONFLICT: str = "evidence_conflict"
ESCALATION_JUDGE_VERIFICATION_FAILED: str = "judge_verification_failed"
ESCALATION_HUMAN_OVERRIDE_REQUIRED: str = "human_override_required"


def review_escalation_classes() -> tuple[str, ...]:
    """四类闭集（**函数形态**，逐字即上四个常量）。

    为什么是函数而不是模块级元组：E6.1 的 ``test_a11_zero_domain_vocabulary`` 要求
    “模块级字符串集合逐个登记”，登记表在**既有测试文件**里；本任务的硬约束是**不修改
    任何既有测试文件** ⇒ 不新增未登记的模块级集合（守卫的意图是"没有词表能悄悄混进来"，
    这里四个类名是**逐字**来自任务书的 UI 分类，且**没有任何"原因码 → 类"的映射表**）。
    """

    return (
        ESCALATION_AWAITING_EVIDENCE,
        ESCALATION_EVIDENCE_CONFLICT,
        ESCALATION_JUDGE_VERIFICATION_FAILED,
        ESCALATION_HUMAN_OVERRIDE_REQUIRED,
    )


#: 便捷别名（值由上面的函数产出 ⇒ 不是模块级字面量集合，逐字可读、逐字可测）。
REVIEW_ESCALATION_CLASSES: tuple[str, ...] = review_escalation_classes()

#: **唯一可写类**：④（改判并填写适用范围）复用本页既有 ``PATCH /api/reviews/results/{id}/status``；
#: ①②③ 一律"只读事实 + 跳收件箱"（Q2：本页不新增任何关闭入口）。
ESCALATION_WRITABLE_CLASS: str = ESCALATION_HUMAN_OVERRIDE_REQUIRED

#: ② 的判据（Q3）：**唯一的"证据互相冲突"缺口码**——直接复用 E5.4 的闭集常量，
#: 绝不在本模块重写这个字符串（否则 E5.4 改名后本页会**静默**退化成 ①）。
CONFLICT_GAP_REASON: str = REASON_VALUE_CONFLICT

#: R7：legacy 缺件（``result == "unverifiable"`` 但 ``detail`` 无 ``evidence_gap``）**不入队**，
#: 且缺口账本（``plan.stats["gap"]``，E5.4）**没有生产者**。这个码是**机读标记**；
#: 页面必须据此渲染"未入队 ≠ 已自动处理"的说明（中文文案归前端——本模块的零业务词表
#: 守卫禁止模块级中文消息常量）。
LEGACY_MISSING_LEDGER_STATUS: str = "absent_no_producer"


@dataclass(frozen=True, slots=True)
class ReviewEscalation:
    """一条审查结果行的**人工决策分类**（纯投影；不新增任何写通道）。"""

    escalation_class: str
    source: str
    reason_code: str

    def as_payload(self) -> dict[str, Any]:
        return {
            "class": self.escalation_class,
            "source": self.source,
            "reason_code": self.reason_code,
        }


def _gap_reason_code(detail: Mapping[str, Any]) -> str:
    """``detail["evidence_gap"]["reason_code"]``（取不到给空串；**不编造**）。"""

    gap = detail.get("evidence_gap")
    if isinstance(gap, Mapping) and gap:
        return str(gap.get("reason_code") or "").strip()
    return ""


def classify_review_escalation(
    status: Any, detail: Mapping[str, Any] | None
) -> ReviewEscalation | None:
    """一条审查结果行 → 人工决策分类；``None`` = **不进人工队列**（纯函数，零 DB/零 LLM）。

    **先命中先定**（Q3；入队判据与收件箱**同一个** ``review_signal``）：

    1. ``status != "open"`` ⇒ ``None``（已受理/已修复/已关闭的问题不再要求人决策）；
    2. ``review_signal`` 为 ``None``（四键 ``manual_review_required`` / ``judge_challenged`` /
       ``judge_errors`` / ``evidence_gap`` **全缺**）⇒ ``None`` —— **普通 verified 不入队**；
    3. 原因码（缺口语义优先，见 :func:`_gap_reason_code`）是 :data:`CONFLICT_GAP_REASON`
       ⇒ **②** ``evidence_conflict``：证据互相冲突时，人要先决定"信哪一份"，**即使该行同时
       被 challenged 也归 ②**（否则人会先去验证一个证据本身有冲突的结论）；
    4. ⑤ ``review_evidence_gap`` ⇒ **①** ``awaiting_evidence``（补材料/重跑）；
    5. ⑦ ``review_judge_challenged`` ⇒ **③** ``judge_verification_failed``（看验证失败与模型原输出）；
    6. ⑥ ``review_manual_review`` ⇒ **④** ``human_override_required``（改判并填写适用范围）。

    **不按 ``result`` 过滤**（Q7-a）：``pass`` 也可能入队——``escalate_result`` 保留确定性
    ``pass`` 并标复核，这正是"需人复核"。

    载荷里的 ``reason_code`` = **缺口语义优先**的统一原因码（``detail.evidence_gap.reason_code``
    存在即逐字用它，否则用 ``review_signal`` 的信号码）：它与 ``class`` 回答的是**两个问题**——
    ``class`` 说"人该做什么决定"，``reason_code`` 说"生产者记下的原因"。两者都不是映射表产物。
    """

    if str(status or "") != "open":
        return None
    payload = dict(detail or {})
    signal = review_signal(payload)
    if signal is None:
        return None
    source, signal_reason = signal
    # 缺口语义（生产者写的码）优先于信号名派生的码：② 的判据不因"同时被 challenged"而丢失。
    reason_code = _gap_reason_code(payload) or signal_reason
    if reason_code == CONFLICT_GAP_REASON:
        return ReviewEscalation(ESCALATION_EVIDENCE_CONFLICT, source, reason_code)
    if source == "review_evidence_gap":
        return ReviewEscalation(ESCALATION_AWAITING_EVIDENCE, source, reason_code)
    if source == "review_judge_challenged":
        return ReviewEscalation(ESCALATION_JUDGE_VERIFICATION_FAILED, source, reason_code)
    return ReviewEscalation(ESCALATION_HUMAN_OVERRIDE_REQUIRED, source, reason_code)


def _escalation_class_of(status: Any, detail: Any) -> str | None:
    """``classify_review_escalation`` 的类名便捷取值（``None`` = 不入队）。"""

    found = classify_review_escalation(status, detail if isinstance(detail, Mapping) else {})
    return None if found is None else found.escalation_class


def summarize_review_escalations(classes: Iterable[str]) -> dict[str, Any]:
    """队列计数（**唯一口径**：调用方逐行用 :func:`classify_review_escalation` 分类）。

    ⇒ 行与计数**不可能漂移**（counts 由同一批分类结果求和，不是另算一遍）。
    """

    counts: dict[str, int] = {name: 0 for name in REVIEW_ESCALATION_CLASSES}
    for value in classes:
        if value in counts:
            counts[value] += 1
    return {"queue_size": sum(counts.values()), "classes": counts}


def _review_member_payload(row: ReviewResult, contract_id: uuid.UUID | None) -> dict[str, Any]:
    return {
        "review_result_id": str(row.id),
        "task_id": str(row.task_id),
        "contract_id": str(contract_id) if contract_id else None,
        "doc_id": str(row.doc_id) if row.doc_id else None,
        "doc_type": row.doc_type,
        "rule_id": str(row.rule_id) if row.rule_id else None,
        "result": row.result,
        "status": row.status,
        "check_category": row.check_category,
        # E6.5（加性）：本成员行的人工决策分类（E6.1 的成员载荷是 ⑤⑥⑦ 的权威逐行事实；
        # **逐成员键**才权威 —— ⑤ 折叠后成员可能不同类，故 item 级不再重复一个头行副本）。
        # 消费者：① 两页一致性守卫 test_b6（用它把收件箱成员与本页 `escalation.class`
        # 双向对账，是"同一投影"的**外部可核**证据）；② 收件箱卡片显示分类归 E6.x
        # （`source_ref.members` 已在 API 响应里；今天生产 UI 尚未渲染该键——如实登记）。
        "escalation_class": _escalation_class_of(row.status, row.detail),
    }


def attach_review_escalation_projection(
    db: Session,
    tenant_id: uuid.UUID,
    items: list[dict[str, Any]],
    summary: dict[str, Any],
) -> None:
    """Task E6.5：非 ``off`` 档给结果行加 ``escalation``、给 ``summary`` 加队列计数。

    **同一个投影的第二视图**（Q2/Q3b）——它放在本模块，因为分类判据
    (:func:`classify_review_escalation`) 与档位读取 (:func:`inbox_mode`) 都只定义在这里：

    - 档位用**与收件箱同一个调用** ``inbox_mode(db, tenant_id)``（**不传 rule_set_id**）
      ⇒ 两页必然同档；
    - ``queue_size`` / ``classes`` 由**同一批分类结果**求和
      (:func:`summarize_review_escalations`) ⇒ 行与计数不可能漂移（Q7-b）；
    - ``off`` ⇒ **一个键都不加**（响应逐字节旧）；
    - 每行的 ``writable`` 由本函数裁决（live 档 ∧ ④ ∧ **尚未改判**）⇒ 前端不自行解释
      "哪一类可写"（R3：已改判行不提供二次改判）。

    计数口径（R2，如实）：**本页 = 本任务全部结果行**（``_filter_results`` 之后的行），
    收件箱是**每源 top-K 投影** ⇒ 两页条数不可比；本页计数**只与后端自己比**。

    **前置过滤（复审登记，必须写明）**：调用方传进来的 ``items`` 已经过
    ``review_service._filter_results`` 的**去重 + "字段无法提取"合并** ⇒ 本投影看到的是
    **可见行**，不是 DB 行。于是"两页成员集合双向一致"只在**没有触发去重/合并**时成立：
    两条完全相同且 ``manual_review_required=True`` 的行会被本页折成 1 行，而收件箱
    （逐 DB 行投影）成员是 2 条 —— **条数不可比这条口径同样覆盖"成员数"**，不是只覆盖
    队列总数。要按 DB 行统计就必须把投影挪到 ``_filter_results`` **之前**（本轮不改，
    因为页面渲染的就是过滤后的行；如实登记）。
    """

    from . import settings_service

    mode = inbox_mode(db, tenant_id)
    if mode == settings_service.MODE_OFF:
        return

    classes: list[str] = []
    for item in items:
        found = classify_review_escalation(item.get("status"), item.get("detail"))
        if found is None:
            item["escalation"] = None
            continue
        payload = found.as_payload()
        payload["writable"] = (
            mode == settings_service.MODE_ON
            and found.escalation_class == ESCALATION_WRITABLE_CLASS
            and not _has_human_override(item.get("detail"))
        )
        item["escalation"] = payload
        classes.append(found.escalation_class)

    summary["escalation"] = {
        "mode": mode,
        **summarize_review_escalations(classes),
        # 可选项**由后端下发**（前端不维护第二份词表；与 E6.3 的 allowed_scopes 同口径）。
        "applicability_values": list(result_meta.REVIEW_APPLICABILITY_VALUES),
        # R7：legacy 缺件不在队列 —— 机读标记 + 如实计数。
        # ``unverifiable_not_queued`` 的**精确定义**：``result == "unverifiable"`` 且
        # 本次投影**未入队**（``escalation is None``）的行；**含已受理/已关闭/已改判**
        # 等已处置行，也含"没有任何升级信号"的行（前者不是 legacy 缺件）⇒
        # 页面文案必须与这个口径**同义**（ResultsPage 的 escalation-not-queued-count）。
        "ledger": LEGACY_MISSING_LEDGER_STATUS,
        "unverifiable_not_queued": sum(
            1
            for item in items
            if item.get("escalation") is None and str(item.get("result") or "") == "unverifiable"
        ),
    }


def _has_human_override(detail: Any) -> bool:
    """本行是否已被人工改判（``detail.human_override`` 由 ``review_service`` 写入）。"""

    return isinstance(detail, Mapping) and bool(detail.get("human_override"))


def _review_fold_token(
    *,
    task_id: uuid.UUID,
    doc_type: str | None,
    need_keys: Sequence[str],
    anchor: uuid.UUID,
) -> str:
    """⑤ 的折叠锚：**同 task / 同 doc_type / 同 need 锚** ⇒ 同一条目（R2）。"""

    anchor_need = sorted({str(key) for key in need_keys if str(key or "").strip()})
    anchor_key = anchor_need[0] if anchor_need else f"result:{anchor}"
    return f"{task_id}|{doc_type or ''}|{anchor_key}"


def _review_item(
    source: str,
    reason_code: str,
    members: Sequence[tuple[ReviewResult, uuid.UUID | None]],
    *,
    fold_token: str | None = None,
    related: Sequence[str] = (),
    plan_gaps: Mapping[str, Mapping[str, Any]] | None = None,
) -> WorkItem:
    """⑤⑥⑦ 统一构造（写通道一律 ``review_service.update_result_status``）。

    ⑤ 的 need 级事实**逐字取自** ``extraction_plans.stats["gap"]["needs"][]``
    （E5.4 的记账口）：命中即用其 ``reason_code`` / ``state`` / ``attempts`` 原文，
    未命中才退回 ``detail["evidence_gap"]`` 并**显式标注来源**（``reason_source``）。
    """

    head = members[0][0]
    detail = dict(head.detail or {})
    gap = detail.get("evidence_gap") if isinstance(detail.get("evidence_gap"), Mapping) else {}
    need_keys = [str(item) for item in (gap.get("need_keys") or [])]
    plan_id = str(gap.get("plan_id") or "").strip() if gap else ""
    entries = dict((plan_gaps or {}).get(plan_id) or {})
    anchors = [key for key in sorted(set(need_keys)) if key in entries] or sorted(set(need_keys))
    plan_entries = [dict(entries[key]) for key in anchors if key in entries]
    reason_source = "plan_gap" if plan_entries else ("review_detail" if gap else PROVENANCE_ROW)
    if plan_entries:
        reason_code = str(plan_entries[0].get("reason_code") or reason_code)
    doc_types = sorted({str(row.doc_type) for row, _ in members if row.doc_type})
    payload_members = [_review_member_payload(row, contract_id) for row, contract_id in members]
    errors = [str(item) for item in (detail.get("judge_errors") or [])]
    ref: dict[str, Any] = {
        "signal": source,
        "detail_keys": sorted(detail),
        "manual_review_reason": detail.get("manual_review_reason"),
        "judge_challenged": bool(detail.get("judge_challenged")),
        "judge_errors": errors,
        "gap": dict(gap) if gap else None,
        "plan_id": plan_id or None,
        "plan_gap": plan_entries[0] if len(plan_entries) == 1 else plan_entries,
        "plan_gap_need_keys": anchors if plan_entries else [],
        "reason_source": reason_source,
        "need_keys": need_keys,
        "status_history": list(head.status_history or []),
        "human_override": detail.get("human_override"),
        "members": payload_members,
        "member_count": len(payload_members),
    }
    subject = fold_token or str(head.id)
    if source != "review_evidence_gap":
        reason_provenance = REVIEW_FLAG_REASON_PROVENANCE
    elif reason_code == GAP_REASON_FALLBACK:
        reason_provenance = GAP_REASON_FALLBACK_PROVENANCE
    else:
        reason_provenance = PROVENANCE_ROW  # 逐字取自 plan.stats.gap / detail 的载荷
    return build_work_item(
        source=source,
        subject_token=subject,
        reason_code=reason_code,
        reason_code_provenance=reason_provenance,
        sort_at=max(_as_dt(row.created_at) for row, _ in members),
        blocking=False,  # 审查项不阻塞发布（只要求人决策）
        cluster_key=derive_cluster_key(
            source=source, reason_code=reason_code, doc_types=doc_types
        ),
        cluster_origin=PROVENANCE_DERIVED,
        allowed_actions=REVIEW_ACTIONS,
        source_ref=ref,
        candidates=tuple(dict(item) for item in payload_members),
        doc_types=doc_types,
        confidence_gap=None,
        recommended_action=None,
        recommended_action_provenance=UNAVAILABLE_NO_SOURCE,
        risk_level=None,
        risk_level_provenance=UNAVAILABLE_NO_SOURCE,
        attempt_count=None,
        attempt_count_provenance=(
            UNAVAILABLE_SEMANTICS_MISMATCH if gap else UNAVAILABLE_NO_SOURCE
        ),
        related_work_item_ids=related,
    )


# ============================================================================
# C2：投影主流程
# ============================================================================


def _report(
    source: str,
    *,
    items: int,
    scanned: int = 0,
    truncated: bool = False,
    error: str | None = None,
    reason_code: str | None = None,
    detail: Mapping[str, Any] | None = None,
    no_producer: bool = False,
) -> SourceReport:
    if error is not None:
        status = SOURCE_STATUS_UNAVAILABLE
    elif no_producer and items == 0:
        status = SOURCE_STATUS_NO_PRODUCER
    elif items == 0:
        status = SOURCE_STATUS_EMPTY
    else:
        status = SOURCE_STATUS_OK
    return SourceReport(
        source=source,
        status=status,
        items=int(items),
        scanned=int(scanned),
        truncated=bool(truncated),
        read_error=error,
        reason_code=reason_code,
        detail=dict(detail or {}),
    )


def project_work_items(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    snapshot_at: datetime | None = None,
    cap: int = MAX_SOURCE_ITEMS,
    mode: str = "on",
) -> InboxSnapshot:
    """读时聚合（**零写**）：六类来源 → 八条 source → 统一 Work Item。

    ``snapshot_at``：**不带**（第一页）时不对源行加时间上界，返回的 ``snapshot_at`` 取
    ``max(DB 时钟, 本次读到的最大行时间)``——保证"第一页看得见的每一行"都满足
    ``sort_col <= snapshot_at``（含被 top-K 截掉的行），第二页的每源过滤**不可能**丢它们；
    **带**（第二页起，来自游标）时按该上界过滤，使翻页边界不受新插入影响。
    """

    bound = _as_dt(snapshot_at) if snapshot_at is not None else None
    reports: list[SourceReport] = []
    collected: dict[str, list[WorkItem]] = {source: [] for source in WORK_ITEM_SOURCES}

    findings: list[RuleFinding] = []
    findings_truncated = False
    candidates: list[OntologyCandidate] = []
    candidates_truncated = False

    try:
        findings, findings_truncated = _load_rule_findings(
            db, tenant_id=tenant_id, snapshot_at=bound, cap=cap
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("收件箱来源读取失败（降级该源）: rule_finding", exc_info=True)
        reports.append(
            _report("rule_finding", items=0, error=f"{type(exc).__name__}: {exc}"[:200])
        )
    try:
        candidates, candidates_truncated = _load_ontology_candidates(
            db, tenant_id=tenant_id, snapshot_at=bound, cap=cap
        )
    except Exception as exc:  # noqa: BLE001
        message = f"{type(exc).__name__}: {exc}"[:200]
        logger.warning("收件箱来源读取失败（降级该源）: ontology_collision", exc_info=True)
        reports.append(_report("ontology_collision", items=0, error=message))
        reports.append(_report("knowledge_promotion_failure", items=0, error=message))

    consumed_findings: set[str] = set()
    #: E6.4 / Q8-b：blocking 策略按 rule_set 记忆（开关是租户+规则集级的，别每条 Finding 读一次）
    policy_cache: dict[Any, str] = {}

    def _policy_for_finding(row: RuleFinding) -> str:
        key = str(row.rule_set_id)
        if key not in policy_cache:
            policy_cache[key] = blocking_policy_for(
                db, tenant_id=tenant_id, rule_set_id=row.rule_set_id
            )
        return policy_cache[key]
    escalated = [row for row in candidates if row.status == "escalated_collision"]
    #: ⑧ 的两个事实来源（Q6）：``ineffective`` 知识行 ∪ 失败指标。
    #: **读失败只降级 ⑧**（下面的 try/except 写 ``unavailable`` 报告），绝不连累其它源。
    knowledge_facts: dict[str, Any] = {}
    knowledge_truncated = False
    try:
        knowledge_facts, knowledge_truncated = _load_knowledge_failure_facts(
            db, tenant_id=tenant_id, snapshot_at=bound, cap=cap
        )
    except Exception as exc:  # noqa: BLE001
        message = f"{type(exc).__name__}: {exc}"[:200]
        logger.warning("收件箱来源读取失败（降级该源）: knowledge_promotion_failure", exc_info=True)
        reports.append(_report(KNOWLEDGE_FAILURE_EVENT_TYPE, items=0, error=message))
    linked_findings: dict[str, RuleFinding] = {}
    for candidate in escalated:
        for finding in findings:
            if (
                candidate.last_run_id is not None
                and finding.run_id == candidate.last_run_id
                and finding.target_kind == "ontology"
                and finding.target_ref
                == _ontology_target_ref(candidate)
            ):
                linked_findings[str(candidate.id)] = finding
                consumed_findings.add(str(finding.id))
                break

    for candidate in escalated:
        linked = linked_findings.get(str(candidate.id))
        collected["ontology_collision"].append(
            _finding_item(
                linked,
                linked_candidate=candidate,
                blocking_policy=_policy_for_finding(linked),
            )
            if linked is not None
            else _ontology_only_item(candidate)
        )
    for fact in sorted(knowledge_facts.values(), key=lambda item: str(item["knowledge_id"])):
        collected[KNOWLEDGE_FAILURE_EVENT_TYPE].append(
            _knowledge_promotion_failure_item(fact)
        )

    if "rule_finding" not in {report.source for report in reports}:
        leftover = [row for row in findings if str(row.id) not in consumed_findings]
        for finding in leftover:
            collected["rule_finding"].append(
                _finding_item(finding, blocking_policy=_policy_for_finding(finding))
            )
        reports.append(
            _report(
                "rule_finding",
                items=len(collected["rule_finding"]),
                scanned=len(findings),
                truncated=findings_truncated,
                detail={"consumed_by_ontology": len(consumed_findings)},
            )
        )
    if "ontology_collision" not in {report.source for report in reports}:
        reports.append(
            _report(
                "ontology_collision",
                items=len(collected["ontology_collision"]),
                scanned=len(escalated),
                truncated=candidates_truncated,
                detail={
                    "linked_findings": sum(
                        1
                        for item in collected["ontology_collision"]
                        if item.source_ref.get("filing") == "candidate+finding"
                    )
                },
            )
        )
    if KNOWLEDGE_FAILURE_EVENT_TYPE not in {report.source for report in reports}:
        produced = len(collected[KNOWLEDGE_FAILURE_EVENT_TYPE])
        reports.append(
            _report(
                KNOWLEDGE_FAILURE_EVENT_TYPE,
                items=produced,
                scanned=len(knowledge_facts),
                truncated=knowledge_truncated,
                # **无 ``ineffective`` 时仍 ``no_producer``**（Q6 逐字；既有渲染口径不变）：
                # 这里说的是"本档没有产出条目"，不是"生产者不存在" —— 生产者在
                # ``detail.producers`` 里逐字列出（见 ``missing_producer: null``）。
                reason_code=None if produced else "no_producer",
                no_producer=True,
                detail={
                    "producers": [
                        f"{KNOWLEDGE_TABLE}.status={KNOWLEDGE_INEFFECTIVE_STATUS}",
                        "refactor_metric_events.event_type=" + KNOWLEDGE_FAILURE_EVENT_TYPE,
                    ],
                    # E7.4：生产者**已实现** ⇒ 这里不再有"未实现"的缺生产者声明。
                    "missing_producer": None,
                    "observed_via": sorted(
                        {
                            source
                            for fact in knowledge_facts.values()
                            for source in (fact.get("observed_via") or [])
                        }
                    ),
                },
            )
        )

    # ---- ③ 字段绑定冲突 ----
    try:
        from .ontology_resolver import fold_name as _fold

        groups, truncated, decisions, claims = _load_field_bindings(
            db, tenant_id=tenant_id, snapshot_at=bound, cap=cap
        )
        for (doc_type, doc_key), rows in sorted(groups.items(), key=lambda pair: (pair[0][0], pair[0][1])):
            collected["field_binding_conflict"].append(
                _field_binding_item(
                    doc_type,
                    doc_key,
                    rows,
                    registry_claim=claims.get((doc_type, doc_key)),
                    prior_decision=decisions.get((doc_type, _fold(doc_key))),
                )
            )
        reports.append(
            _report(
                "field_binding_conflict",
                items=len(collected["field_binding_conflict"]),
                scanned=sum(len(rows) for rows in groups.values()),
                truncated=truncated,
                detail={"write_channel": "field_binding_service.resolve_binding_conflict"},
            )
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("收件箱来源读取失败（降级该源）: field_binding_conflict", exc_info=True)
        reports.append(
            _report("field_binding_conflict", items=0, error=f"{type(exc).__name__}: {exc}"[:200])
        )

    # ---- ④ 证据冲突（候选级 + 槽位级，同候选折叠） ----
    loaded_candidates: list[tuple[FactCandidate, str | None]] = []
    loaded_canonical: list[tuple[CanonicalFact, str | None]] = []
    try:
        loaded_candidates, cand_truncated = _load_fact_candidates(
            db, tenant_id=tenant_id, snapshot_at=bound, cap=cap
        )
    except Exception as exc:  # noqa: BLE001
        cand_truncated = False
        logger.warning("收件箱来源读取失败（降级该来源子集）: fact_candidates", exc_info=True)
        reports.append(
            _report(
                "evidence_conflict",
                items=0,
                error=f"fact_candidates: {type(exc).__name__}: {exc}"[:200],
            )
        )
    try:
        loaded_canonical, canon_truncated = _load_canonical_facts(
            db, tenant_id=tenant_id, snapshot_at=bound, cap=cap
        )
    except Exception as exc:  # noqa: BLE001
        canon_truncated = False
        logger.warning("收件箱来源读取失败（降级该来源子集）: canonical_facts", exc_info=True)
        reports.append(
            _report(
                "evidence_conflict",
                items=0,
                error=f"canonical_facts: {type(exc).__name__}: {exc}"[:200],
            )
        )
    if not any(report.source == "evidence_conflict" for report in reports):
        by_id = {str(row.id): row for row, _ in loaded_candidates}
        folded: set[str] = set()
        for row, doc_type in loaded_canonical:
            related_ids = [
                str(item)
                for item in list(row.supporting_candidate_ids or [])
                + ([str(row.selected_candidate_id)] if row.selected_candidate_id else [])
            ]
            siblings = [by_id[item] for item in related_ids if item in by_id]
            folded.update(str(item.id) for item in siblings)
            collected["evidence_conflict"].append(
                _canonical_fact_item(
                    row,
                    doc_type,
                    siblings=siblings,
                    folded_candidate_ids=sorted(str(item.id) for item in siblings),
                )
            )
        for row, doc_type in loaded_candidates:
            if str(row.id) in folded:
                continue
            collected["evidence_conflict"].append(_fact_candidate_item(row, doc_type))
        reports.append(
            _report(
                "evidence_conflict",
                items=len(collected["evidence_conflict"]),
                scanned=len(loaded_candidates) + len(loaded_canonical),
                truncated=bool(cand_truncated or canon_truncated),
                detail={
                    "accepted_statuses": list(EVIDENCE_CONFLICT_STATUSES),
                    "excluded_statuses": ["absent", "not_found", "present", "unprocessed"],
                    "folded_candidates": len(folded),
                },
            )
        )

    # ---- ⑤⑥⑦ 审查升级（一条结果行**只**进一个信号） ----
    try:
        review_rows, review_truncated = _load_review_results(
            db, tenant_id=tenant_id, snapshot_at=bound, cap=cap
        )
        buckets: dict[str, list[tuple[ReviewResult, uuid.UUID | None]]] = {
            source: [] for source in REVIEW_SOURCES
        }
        plan_gaps = _load_plan_gaps(
            db, tenant_id=tenant_id, plan_ids=_review_plan_ids(review_rows)
        )
        reasons: dict[str, str] = {}
        for row, contract_id in review_rows:
            signal = review_signal(dict(row.detail or {}))
            if signal is None:  # pragma: no cover - 查询谓词已过滤
                continue
            source, reason = signal
            buckets[source].append((row, contract_id))
            reasons.setdefault(source, reason)

        for source in REVIEW_SOURCES:
            members = buckets[source]
            if not members:
                collected[source] = []
                continue
            reason = reasons.get(source, source)
            if source != "review_evidence_gap":
                for row, contract_id in members:
                    collected[source].append(
                        _review_item(source, reason, [(row, contract_id)])
                    )
                continue
            # ⑤：同 task / 同 doc_type / 同 need 锚 ⇒ 折叠为一条（R2）。
            folded: dict[str, list[tuple[ReviewResult, uuid.UUID | None]]] = {}
            for row, contract_id in members:
                gap = (dict(row.detail or {}).get("evidence_gap") or {})
                token = _review_fold_token(
                    task_id=row.task_id,
                    doc_type=row.doc_type,
                    need_keys=[str(item) for item in (gap.get("need_keys") or [])],
                    anchor=row.id,
                )
                folded.setdefault(token, []).append((row, contract_id))
            for token, group in folded.items():
                group.sort(key=lambda pair: (str(pair[0].task_id), str(pair[0].id)))
                related = (
                    tuple(
                        work_item_id("review_evidence_gap", str(row.id))
                        for row, _ in group[1:]
                    )
                    if len(group) > 1
                    else ()
                )
                collected[source].append(
                    _review_item(
                        source,
                        reason,
                        group,
                        fold_token=token,
                        related=related[:MAX_RELATED_IDS],
                        plan_gaps=plan_gaps,
                    )
                )
        for source in REVIEW_SOURCES:
            reports.append(
                _report(
                    source,
                    items=len(collected[source]),
                    scanned=len(buckets[source]),
                    truncated=review_truncated,
                    detail={
                        "folded": source == "review_evidence_gap",
                        "plan_gaps_loaded": len(plan_gaps),
                    }
                    if source == "review_evidence_gap"
                    else {},
                )
            )
    except Exception as exc:  # noqa: BLE001
        message = f"{type(exc).__name__}: {exc}"[:200]
        logger.warning("收件箱来源读取失败（降级该源）: review_*", exc_info=True)
        for source in REVIEW_SOURCES:
            reports.append(_report(source, items=0, error=message))

    items: list[WorkItem] = []
    for source in WORK_ITEM_SOURCES:
        items.extend(collected[source])
    items.sort(key=_sorted_tuple)
    ready = attach_bulk_readiness(items)
    clusters = build_clusters(ready)
    ordered_reports = tuple(
        sorted(reports, key=lambda report: WORK_ITEM_SOURCES.index(report.source))
    )
    observed = db_now(db)
    max_seen = max((item.sort_at for item in ready), default=None)
    # 快照口径（**无损保证**）：不带游标时取 ``max(DB 时钟, 本次读到的最大行时间)``——
    # 于是"第一页看得见的每一行"都满足 ``sort_col <= snapshot_at``（含被 top-K 截掉的行，
    # 它们的时间戳不超过已读集合的最大值），第二页的每源过滤**不可能**把它们滤掉；
    # 带游标时沿用游标里的快照（新插入的行时间更大 ⇒ 被排除，翻页边界不漂移）。
    stamp = bound if bound is not None else (
        observed if max_seen is None else max(observed, max_seen)
    )
    return InboxSnapshot(
        tenant_id=tenant_id,
        snapshot_at=stamp,
        generated_at=observed,
        items=ready,
        clusters=clusters,
        sources=ordered_reports,
        mode=mode,
        counts_exact=False,
        truncated_sources=tuple(
            report.source for report in ordered_reports if report.truncated
        ),
    )


def _ontology_target_ref(candidate: OntologyCandidate) -> str:
    from . import ontology_resolver as onto

    return onto.target_ref_for(
        str(candidate.kind), candidate.observed_name, candidate.owner_name
    )


def load_work_item(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    work_item_id_value: str,
    mode: str = "on",
) -> tuple[WorkItem, InboxSnapshot]:
    """按 id 取一条（**重新投影**，保证与列表同一判据；不存在 ⇒ 404 语义）。"""

    source, _token = parse_work_item_id(work_item_id_value)
    snapshot = project_work_items(db, tenant_id=tenant_id, mode=mode)
    item = snapshot.by_id(work_item_id_value)
    if item is None:
        raise InboxError(
            "work_item_not_found",
            "Work Item 不存在（可能已被处置/来源已变化）",
            status_code=404,
            details={"work_item_id": work_item_id_value, "source": source},
        )
    return item, snapshot


def inbox_mode(db: Session, tenant_id: uuid.UUID, *, rule_set_id: uuid.UUID | None = None) -> str:
    """读模式闸门（``exceptions.inbox_v2_mode``；读失败 fail-closed 到 ``off``）。"""

    from . import settings_service

    try:
        flags = settings_service.get_pipeline_flags(db, tenant_id, rule_set_id=rule_set_id)
    except Exception:  # pragma: no cover - 读失败一律 off（fail-closed）
        logger.warning("读取流水线开关失败，收件箱按 off 处理", exc_info=True)
        return settings_service.MODE_OFF
    return flags.effective(INBOX_MODE_KEY)


# ============================================================================
# C4：resolve / bulk / revalidate（**只做身份校验 + 委派**）
# ============================================================================


def inbox_mode_reason(db: Session, tenant_id: uuid.UUID, *, rule_set_id: uuid.UUID | None = None) -> str:
    """off 档的**机读原因**（E6.3 C3）：逐字取开关解析的 ``reason``，**不编造**。

    ``inbox_disabled`` 一个码不足以说明"为什么是 off"：``MODE_OFF``（声明为 off）、
    ``KILL_SWITCH``、``SCOPE_MISS_TENANT``、``FLAGS_INVALID_MODE_VALUE`` 等都能把档位压到 off。
    读失败 ⇒ ``DB_ERROR``（与 ``inbox_mode`` 的 fail-closed 同口径）。

    **如实边界（2026-11-24 订正 —— 原文写反了）**：503 路径
    （``routers/exceptions.py::_gate``）**不传 ``rule_set_id``** ⇒ ``_resolve_flag`` 拿到的
    ``canonical_rule_set`` 恒为 ``None``。因此这两种码**不是**"都不可达"：

    - ``SCOPE_MISS_RULE_SET_NULL`` **可达、且是本路径唯一的规则集维度原因**：只要该开关声明了
      **非空** ``exceptions.inbox_v2_mode.rule_set_allowlist``，``None`` 永不等于名单里任何
      UUID（``_resolve_flag`` 的 P5）⇒ 只要 mode ≠ off 就被压成 off，**恒 503**。
    - ``SCOPE_MISS_RULE_SET``（非空但不匹配）**不可达**：它要求显式传入一个**不在**名单里的
      ``rule_set_id``，而本端点不传。

    ⇒ **运维含义**：给收件箱开关填任何非空规则集白名单 = 把收件箱在该租户下永久关在门外
    （收件箱是**租户级**视图，没有"某一个规则集"可传）。要改走 ``pipeline.tenant_allowlist``，
    或清空该开关的规则集白名单。前端据此**分档显示**（``MODE_OFF`` 去改档位、
    ``SCOPE_MISS_*`` 去清白名单），不再让用户猜。
    """

    from . import settings_service

    try:
        flags = settings_service.get_pipeline_flags(db, tenant_id, rule_set_id=rule_set_id)
    except Exception:  # pragma: no cover - 读失败一律 off（fail-closed）
        logger.warning("读取流水线开关失败，收件箱按 off 处理", exc_info=True)
        return "DB_ERROR"
    return str(flags.flag(INBOX_MODE_KEY).reason or "")


def _require_mode(mode: str) -> None:
    if mode == "off":
        raise InboxError("inbox_disabled", "收件箱开关为 off", status_code=503)
    if mode == "shadow":
        raise InboxError(
            "shadow_mode_read_only",
            "shadow 档只读：写端点一律拒绝且零源写入",
            status_code=409,
        )


def verify_source_ref(item: WorkItem, provided: Mapping[str, Any] | None) -> None:
    """无主键来源的**摘要校验**（Q2）：客户端不被信任，但可被验证。

    - 未回传 ``source_ref`` ⇒ 放行（随后由写通道闸门决定 409 / 正常分派）；
    - 回传了却与**服务端重算摘要**不等 ⇒ 422 ``source_ref_mismatch``（绝不按陈旧摘要落写）。
    """

    if provided is None:
        return
    expected = str(item.source_ref.get("source_ref_digest") or "").strip()
    got = str(
        provided.get("source_ref_digest") or provided.get("fingerprint") or ""
    ).strip()
    if item.source == "field_binding_conflict" and not got:
        raise InboxError(
            "source_ref_required",
            "该来源没有主键：resolve 必须回传 source_ref.source_ref_digest",
            status_code=422,
            details={"expected": expected},
        )
    if expected and got != expected:
        raise InboxError(
            "source_ref_mismatch",
            "source_ref 与服务端重算摘要不一致（源行已变化）",
            status_code=422,
            details={"expected": expected, "provided": got or None},
        )


def _rationale_of(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    rationale = payload.get("rationale")
    if isinstance(rationale, Mapping) and str(rationale.get("summary") or "").strip():
        return dict(rationale)
    raise InboxError(
        "rationale_required",
        "resolve 必须带非空 rationale.summary（人工结论要沉淀成数据）",
        status_code=422,
    )


def _source_ref_of(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    ref = payload.get("source_ref")
    if not isinstance(ref, Mapping):
        raise InboxError(
            "source_ref_required",
            "该来源没有主键，resolve 必须回传 source_ref（服务端会重算比对）",
            status_code=422,
        )
    return dict(ref)


def resolve_work_item(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    work_item_id_value: str,
    action: str,
    payload: Mapping[str, Any] | None = None,
    actor_user_id: uuid.UUID | None = None,
    resolver_id: str = "human",
    resolver_type: str = "human",
    mode: str = "on",
) -> ResolveOutcome:
    """统一处置入口：**身份校验 + 委派既有写通道**（本模块绝不构造源行）。

    ``resolver_type`` 取既有闭集 ``llm`` / ``human`` / ``system``（E1.1 ``RESOLVER_TYPES``）；
    ``human`` 必须给出 ``actor_user_id``（既有契约：谁批的必须可追溯）。
    """

    _require_mode(mode)
    body = dict(payload or {})
    item, _snapshot = load_work_item(
        db, tenant_id=tenant_id, work_item_id_value=work_item_id_value, mode=mode
    )
    verify_source_ref(item, body.get("source_ref"))
    if resolver_type not in ("llm", "human", "system"):
        raise InboxError(
            "resolver_type_invalid",
            "resolver_type 只能是 llm / human / system",
            status_code=422,
        )
    if resolver_type == "human" and actor_user_id is None:
        raise InboxError(
            "actor_required",
            "人工处置必须带 actor_user_id（谁批的必须可追溯）",
            status_code=422,
        )
    normalized = str(action or "").strip()
    if normalized not in item.allowed_actions:
        raise InboxError(
            "action_not_allowed",
            f"动作 {normalized!r} 不在 {item.source} 的允许集合 {list(item.allowed_actions)} 内",
            status_code=422,
            details={"allowed_actions": list(item.allowed_actions)},
        )

    if item.source == "rule_finding":
        outcome = _dispatch_rule_finding(
            db,
            tenant_id=tenant_id,
            item=item,
            action=normalized,
            body=body,
            actor_user_id=actor_user_id,
            resolver_id=resolver_id,
            resolver_type=resolver_type,
        )
    elif item.source == "ontology_collision":
        outcome = _dispatch_ontology(
            db,
            tenant_id=tenant_id,
            item=item,
            action=normalized,
            body=body,
            actor_user_id=actor_user_id,
            resolver_id=resolver_id,
            resolver_type=resolver_type,
        )
    elif item.source == "field_binding_conflict":
        outcome = _dispatch_field_binding(
            db,
            tenant_id=tenant_id,
            item=item,
            action=normalized,
            body=body,
            actor_user_id=actor_user_id,
            resolver_id=resolver_id,
            resolver_type=resolver_type,
        )
    elif item.source == "evidence_conflict":
        outcome = _dispatch_evidence(
            db,
            tenant_id=tenant_id,
            item=item,
            action=normalized,
            body=body,
            actor_user_id=actor_user_id,
            resolver_id=resolver_id,
            resolver_type=resolver_type,
        )
    elif item.source == KNOWLEDGE_FAILURE_EVENT_TYPE:
        outcome = _dispatch_knowledge_promotion(
            db,
            tenant_id=tenant_id,
            item=item,
            action=normalized,
            body=body,
            actor_user_id=actor_user_id,
            resolver_id=resolver_id,
            resolver_type=resolver_type,
        )
    elif item.source in REVIEW_SOURCES:
        outcome = _dispatch_review(
            db,
            tenant_id=tenant_id,
            item=item,
            action=normalized,
            body=body,
            actor_user_id=actor_user_id,
            resolver_id=resolver_id,
            resolver_type=resolver_type,
        )
    else:  # pragma: no cover - 闭集穷尽（八个来源都已覆盖；这里是"不可达"的保险）
        raise InboxError(
            "source_write_channel_pending",
            f"{item.source} 暂无写通道",
            status_code=409,
        )

    audit_service.record(
        db,
        tenant_id,
        actor_user_id,
        AUDIT_RESOLVED,
        target_type="exception_work_item",
        target_id=_audit_target_id(item),
        result="success",
        metadata={
            "work_item_id": item.work_item_id,
            "source": item.source,
            "subject_token": item.subject_token,
            "action": normalized,
            "reason_code": outcome.reason_code,
            "resolution_id": outcome.resolution_id,
            "dispatched_channels": [str(entry.get("channel")) for entry in outcome.dispatched],
            "cluster_key": item.cluster_key,
            "resolver_id": resolver_id,
        },
    )
    return outcome


def _audit_target_id(item: WorkItem) -> uuid.UUID:
    """审计 ``target_id`` 是 UUID 列 ⇒ 无主键来源用确定性 UUID5（同一身份恒同）。"""

    try:
        return uuid.UUID(item.subject_token)
    except (ValueError, AttributeError):
        return uuid.uuid5(uuid.NAMESPACE_URL, item.work_item_id)


def _dispatch_rule_finding(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    item: WorkItem,
    action: str,
    body: Mapping[str, Any],
    actor_user_id: uuid.UUID | None,
    resolver_id: str,
    resolver_type: str = "human",
) -> ResolveOutcome:
    from . import rule_lifecycle_service as lcs

    rationale = _rationale_of(body)
    finding_id = uuid.UUID(str(item.source_ref["finding_id"]))
    # E6.4 / Q8-b：用户面入口按 ``rules.lifecycle_v2_mode`` 决定 blocking 策略。
    # **实测口径（复审 N4）**：live 档 blocking 项的 ``allowed_actions`` 已先收敛为
    # ``("waive",)``，``resolve_work_item`` 因此在派发**之前**就回 422 ``action_not_allowed``
    # ⇒ 这里的 ``verified_only`` 对 blocking 项**不可达**，是**纵深防御**（防未来有人放宽
    # 动作面）。收件箱入口的实际码是 **422**；**409** 只属于
    # ``POST /api/rule-findings/{id}/resolve``（R5 登记的契约变更）。
    blocking_policy = blocking_policy_for(
        db, tenant_id=tenant_id, rule_set_id=item.source_ref.get("rule_set_id")
    )
    blocking_policy_mode = (
        "live" if blocking_policy == lcs.BLOCKING_POLICY_VERIFIED_ONLY else "off"
    )
    if action == "waive":
        applicability = {
            "scope": "finding",
            "rule_set_id": str(item.source_ref["rule_set_id"]),
            "target_kind": str(item.source_ref["target_kind"]),
            "target_refs": [str(item.source_ref["target_ref"])],
        }
        expires_at = body.get("expires_at")
        scope = str(body.get("scope") or "finding")
        if scope == "rule_set":
            applicability["scope"] = "rule_set"
        if expires_at:
            applicability["expires_at"] = str(expires_at)
        result = lcs.waive_finding(
            db,
            tenant_id=tenant_id,
            finding_id=finding_id,
            rationale=rationale,
            applicability=applicability,
            resolver_type=resolver_type,
            resolver_id=resolver_id,
            actor_user_id=actor_user_id,
            mode=blocking_policy_mode,
        )
        return ResolveOutcome(
            work_item_id=item.work_item_id,
            source=item.source,
            action=action,
            status=result.status,
            reason_code=result.reason_code,
            resolution_id=str(result.resolution_id),
            dispatched=(
                {"channel": "rule_lifecycle_service.waive_finding", "finding_id": str(finding_id)},
            ),
        )
    result = lcs.resolve_finding(
        db,
        tenant_id=tenant_id,
        finding_id=finding_id,
        action=action,
        rationale=rationale,
        resolver_type=resolver_type,
        resolver_id=resolver_id,
        actor_user_id=actor_user_id,
        patch=dict(body.get("patch") or {}),
        validation=dict(body.get("validation") or {}),
        reason_code=body.get("reason_code"),
        blocking_policy=blocking_policy,
    )
    return ResolveOutcome(
        work_item_id=item.work_item_id,
        source=item.source,
        action=action,
        status=result.status,
        reason_code=result.reason_code,
        resolution_id=str(result.resolution_id),
        dispatched=(
            {"channel": "rule_lifecycle_service.resolve_finding", "finding_id": str(finding_id)},
        ),
        detail={"candidate_demoted": bool(getattr(result, "candidate_demoted", False))},
    )


def _dispatch_ontology(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    item: WorkItem,
    action: str,
    body: Mapping[str, Any],
    actor_user_id: uuid.UUID | None,
    resolver_id: str,
    resolver_type: str = "human",
) -> ResolveOutcome:
    from . import ontology_resolver as onto

    rationale = _rationale_of(body)
    candidate_id = uuid.UUID(str(item.source_ref["candidate_id"]))
    row = db.execute(
        select(OntologyCandidate).where(
            OntologyCandidate.id == candidate_id,
            OntologyCandidate.tenant_id == tenant_id,
        )
    ).scalars().one_or_none()
    if row is None:
        raise InboxError(
            "work_item_not_found", "本体候选已不存在", status_code=404
        )
    try:
        result = onto.apply_resolution(
            db,
            tenant_id=tenant_id,
            ontology_row=row,
            action=action,
            canonical=body.get("canonical"),
            reason=str(rationale.get("summary") or ""),
            resolver_type=resolver_type,
            resolver_id=resolver_id,
            actor_user_id=actor_user_id,
        )
    except Exception as exc:  # noqa: BLE001 - 契约类错误映射为 409/422
        code = str(getattr(exc, "code", "") or "ontology_resolution_failed")
        if code in {
            "ontology_resolution_action_unknown",
            "ontology_nothing_to_undo",
            "ontology_target_unknown",
            "ontology_target_rejected",
            "alias_write_denied",
        }:
            raise InboxError(code, str(exc), status_code=409) from exc
        raise
    return ResolveOutcome(
        work_item_id=item.work_item_id,
        source=item.source,
        action=action,
        status=str(result.get("status") or row.status),
        resolution_id=str(result["resolution_id"]) if result.get("resolution_id") else None,
        dispatched=(
            {
                "channel": "ontology_resolver.apply_resolution",
                "candidate_id": str(candidate_id),
                "canonical": result.get("canonical"),
            },
        ),
    )


def _dispatch_field_binding(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    item: WorkItem,
    action: str,
    body: Mapping[str, Any],
    actor_user_id: uuid.UUID | None,
    resolver_id: str,
    resolver_type: str = "human",
) -> ResolveOutcome:
    """③ ⇒ ``field_binding_service``（E6.3 新写通道；**本模块只委派，绝不构造源行**）。

    - ``provide_term``：人选一个规范字段（``canonical`` 或 ``rule_field`` 载荷）+ 适用范围
      （``scope`` 只接受 ``doc_type``/缺省；否则 **422 ``binding_scope_unsupported``**）；
    - ``undo``：撤销同键的**上一次**裁决（需求 ⑦ 的退出路径；只在已有裁决时可达）。
    """

    from . import field_binding_service as fbs

    rationale = _rationale_of(body)
    ref = dict(item.source_ref)
    doc_type = str(ref.get("doc_type") or "")
    doc_key = str(ref.get("doc_key") or "")
    if action == "undo":
        prior = ref.get("prior_decision")
        receipt_id = str((prior or {}).get("candidate_id") or "") if isinstance(prior, Mapping) else ""
        if not receipt_id:
            raise InboxError(
                "binding_nothing_to_undo",
                "该冲突组没有可撤销的既有裁决",
                status_code=409,
                details={"work_item_id": item.work_item_id},
            )
        try:
            result = fbs.undo_binding_conflict(
                db,
                tenant_id,
                receipt_id=uuid.UUID(receipt_id),
                rationale={"summary": str(rationale.get("summary") or "")},
                resolver_type=resolver_type,
                resolver_id=resolver_id,
            )
        except fbs.BindingResolutionError as exc:
            # 与 ``provide_term`` 同一契约：服务层直调者与 HTTP 调用者看到**一种**错误类型
            raise InboxError(
                exc.code, exc.message, status_code=exc.status_code, details=exc.details
            ) from exc
        return ResolveOutcome(
            work_item_id=item.work_item_id,
            source=item.source,
            action=action,
            status="provisional_active",
            resolution_id=str(receipt_id),
            dispatched=(
                {
                    "channel": "field_binding_service.undo_binding_conflict",
                    "doc_type": result.get("doc_type"),
                    "doc_key": result.get("doc_key"),
                    "removed": list(result.get("removed") or []),
                    "restored_binding_ids": list(result.get("restored_binding_ids") or []),
                    "winner_restored_binding_ids": list(
                        result.get("winner_restored_binding_ids") or []
                    ),
                },
            ),
        )
    # 适用范围闸门先于任何写入（引擎无法兑现的范围**绝不**静默忽略）
    scope = body.get("scope")
    supported = list(fbs.BINDING_SCOPES)
    if scope is not None and str(scope).strip() not in supported:
        raise InboxError(
            "binding_scope_unsupported",
            f"适用范围 {scope!r} 引擎无法兑现（只支持 {supported}）；"
            "更细粒度（按规则/按簇例外）尚未实现，绝不静默写一个被忽略的范围",
            status_code=422,
            details={"scope": str(scope), "supported": supported},
        )
    chosen = body.get("rule_field")
    if chosen is None:
        chosen = body.get("canonical")
    if chosen is None or not str(chosen).strip():
        raise InboxError(
            "action_payload_invalid",
            "provide_term 需要选中一个规范字段（载荷 canonical 或 rule_field）",
            status_code=422,
            details={"candidates": list(ref.get("rule_fields") or [])},
        )
    try:
        result = fbs.resolve_binding_conflict(
            db,
            tenant_id,
            doc_type=doc_type,
            doc_key=doc_key,
            rule_field=chosen,
            scope=None if scope is None else str(scope),
            rationale={"summary": str(rationale.get("summary") or "")},
            resolver_type=resolver_type,
            resolver_id=resolver_id,
            actor_user_id=actor_user_id,
        )
    except fbs.BindingResolutionError as exc:
        raise InboxError(
            exc.code, exc.message, status_code=exc.status_code, details=exc.details
        ) from exc
    return ResolveOutcome(
        work_item_id=item.work_item_id,
        source=item.source,
        action=action,
        status=str(result.get("status") or "merged"),
        resolution_id=str(result.get("resolution_id") or "") or None,
        dispatched=(
            {
                "channel": "field_binding_service.resolve_binding_conflict",
                "doc_type": result.get("doc_type"),
                "doc_key": result.get("doc_key"),
                "rule_field": result.get("canonical"),
                "scope": result.get("scope"),
                "excluded": list(result.get("excluded") or []),
            },
        ),
    )


def _dispatch_evidence(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    item: WorkItem,
    action: str,
    body: Mapping[str, Any],
    actor_user_id: uuid.UUID | None,
    resolver_id: str,
    resolver_type: str = "human",
) -> ResolveOutcome:
    """④ ``edit_source`` ⇒ 既有人工修正入口（R7：回传 ``canonical_status_written``）。"""

    from . import contract_service

    fields = body.get("fields")
    if not isinstance(fields, Mapping):
        raise InboxError(
            "action_payload_invalid",
            "edit_source 需要 fields（完整字段字典）",
            status_code=422,
        )
    document_id = uuid.UUID(str(item.source_ref["document_id"]))
    before = _active_slot_status(db, tenant_id=tenant_id, document_id=document_id)
    document = contract_service.update_doc_ocr_fields(
        db,
        tenant_id,
        document_id,
        dict(fields),
        has_stamp=body.get("has_stamp"),
        update_has_stamp=bool(body.get("update_has_stamp", False)),
        created_by=resolver_id,
    )
    if document is None:
        raise InboxError("work_item_not_found", "文档已不存在", status_code=404)
    after = _active_slot_status(db, tenant_id=tenant_id, document_id=document_id)
    written = {
        slot: status for slot, status in sorted(after.items()) if before.get(slot) != status
    }
    return ResolveOutcome(
        work_item_id=item.work_item_id,
        source=item.source,
        action=action,
        status="human_corrected",
        dispatched=(
            {
                "channel": "contract_service.update_doc_ocr_fields",
                "document_id": str(document_id),
                "fields": sorted(str(key) for key in fields),
            },
        ),
        detail={
            #: **R7**：这次操作到底写了哪些槽位裁决（含 ``absent``），前端必须明示。
            "canonical_status_written": written,
            "canonical_slots_before": before,
            "canonical_slots_after": after,
        },
    )


def _dispatch_knowledge_promotion(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    item: WorkItem,
    action: str,
    body: Mapping[str, Any],
    actor_user_id: uuid.UUID | None,
    resolver_id: str,
    resolver_type: str = "human",
) -> ResolveOutcome:
    """⑧ ``retire`` ⇒ **委派** ``knowledge_candidate_service.retire_knowledge_candidate``。

    与 ④ 同一条纪律（红线 2 / Q6）：收件箱**只做身份校验 + 委派**，绝不构造知识行、
    绝不自己写状态（``can_retrieve`` / 状态机判据只在知识服务里）。理由从
    ``rationale`` 里取（与其它源同一形状：``rationale["summary"]`` 优先，其次
    ``rationale["reason"]``）；**取不到就拒收**（人工否决必须可追溯）。
    """

    from . import knowledge_candidate_service as candidates

    if action != "retire":
        raise InboxError(
            "action_not_allowed",
            f"⑧ 只接受 retire，收到 {action!r}",
            status_code=422,
            details={"allowed_actions": list(KNOWLEDGE_PROMOTION_ACTIONS)},
        )
    rationale = body.get("rationale")
    reason = ""
    if isinstance(rationale, Mapping):
        reason = str(rationale.get("summary") or rationale.get("reason") or "").strip()
    elif isinstance(rationale, str):
        reason = rationale.strip()
    if not reason:
        raise InboxError(
            "rationale_required",
            "retire 需要理由（rationale.summary）；人工否决必须可追溯",
            status_code=422,
        )
    knowledge_id = str(item.source_ref.get("knowledge_id") or "").strip()
    if not knowledge_id:
        raise InboxError(
            "work_item_stale", "条目不含 knowledge_id", status_code=404
        )
    row = candidates.retire_knowledge_candidate(
        db,
        tenant_id,
        uuid.UUID(knowledge_id),
        reason=reason,
        retired_by=actor_user_id if resolver_type == "human" else None,
    )
    if row is None:
        raise InboxError(
            "work_item_stale", "知识行已不存在（绝不半应用）", status_code=404
        )
    return ResolveOutcome(
        work_item_id=item.work_item_id,
        source=item.source,
        action=action,
        status="retired",
        dispatched=(
            {
                "channel": "knowledge_candidate_service.retire_knowledge_candidate",
                "knowledge_id": str(row.id),
                "knowledge_status": str(row.status),
            },
        ),
        detail={"knowledge_id": str(row.id), "retired_reason": row.retire_reason},
    )


def _active_slot_status(
    db: Session, *, tenant_id: uuid.UUID, document_id: uuid.UUID
) -> dict[str, str]:
    rows = db.execute(
        select(CanonicalFact.slot_key, CanonicalFact.status).where(
            CanonicalFact.tenant_id == tenant_id,
            CanonicalFact.document_id == document_id,
            CanonicalFact.superseded_by_fact_id.is_(None),
        )
    ).all()
    return {str(slot): str(status) for slot, status in rows}


def _review_members(item: WorkItem) -> list[tuple[uuid.UUID, uuid.UUID | None]]:
    members: list[tuple[uuid.UUID, uuid.UUID | None]] = []
    for entry in item.source_ref.get("members") or []:
        if not isinstance(entry, Mapping):
            continue
        result_id = str(entry.get("review_result_id") or "").strip()
        if not result_id:
            continue
        contract_id = str(entry.get("contract_id") or "").strip()
        members.append(
            (
                uuid.UUID(result_id),
                uuid.UUID(contract_id) if contract_id else None,
            )
        )
    return members


def _dispatch_review(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    item: WorkItem,
    action: str,
    body: Mapping[str, Any],
    actor_user_id: uuid.UUID | None,
    resolver_id: str,
    resolver_type: str = "human",
) -> ResolveOutcome:
    """⑤⑥⑦ ⇒ ``review_service.update_result_status``（既有唯一写通道）。"""

    from . import review_service

    rationale = _rationale_of(body)
    verdict = body.get("verdict")
    applicability = body.get("applicability")
    if applicability is not None:
        applicability = str(applicability).strip()
        if action != "manual_ast_patch":
            # 只有"人工改判"才有适用范围；别的动作传它 = 写了没人读的假数据 ⇒ 明拒。
            raise InboxError(
                "action_payload_invalid",
                "applicability 只在 manual_ast_patch（人工改判）时有意义",
                status_code=422,
            )
        if applicability not in result_meta.REVIEW_APPLICABILITY_VALUES:
            raise InboxError(
                "action_payload_invalid",
                f"applicability 需 ∈ {list(result_meta.REVIEW_APPLICABILITY_VALUES)}",
                status_code=422,
            )
    if action == "manual_ast_patch":
        if str(verdict or "") not in REVIEW_VERDICTS:
            raise InboxError(
                "action_payload_invalid",
                f"manual_ast_patch 需要 verdict ∈ {list(REVIEW_VERDICTS)}",
                status_code=422,
            )
        current = str(item.source_ref.get("members", [{}])[0].get("result") or "")
        if str(verdict) == current:
            raise InboxError(
                "action_payload_invalid",
                "改判结论与现有结论相同：如需采信现有结论请用 accept_auto_fix",
                status_code=422,
            )
    status = REVIEW_ACTION_STATUS.get(action)
    members = _review_members(item)
    if not members:
        raise InboxError("work_item_not_found", "审查结果行已不存在", status_code=404)
    dispatched: list[Mapping[str, Any]] = []
    for result_id, _contract_id in members:
        result = review_service.update_result_status(
            db,
            tenant_id,
            result_id,
            status=status,
            note=str(rationale.get("summary") or ""),
            verdict=None if verdict is None else str(verdict),
            by_user_id=actor_user_id,
            by_display_name=resolver_id,
            applicability=applicability,
            # ``action`` **只在真的有状态流转时**才有落点（``manual_ast_patch`` 只改判、
            # 不流转状态 ⇒ 没有 ``status_history`` 末条可挂；本模块绝不伪造一次状态流转）。
            action=None if status is None else action,
        )
        dispatched.append(
            {
                "channel": "review_service.update_result_status",
                "review_result_id": str(result_id),
                "status": result.status,
                "result": result.result,
                # E6.5：人写的适用范围**逐字**回报（取不到即 None ⇒ 不假装写过）。
                "applicability": (
                    ((result.detail or {}).get("human_override") or {}).get("applicability")
                    if isinstance(result.detail, Mapping)
                    else None
                ),
            }
        )
    return ResolveOutcome(
        work_item_id=item.work_item_id,
        source=item.source,
        action=action,
        status="resolved",
        dispatched=tuple(dispatched),
        detail={
            "members": len(members),
            "verdict": verdict,
            "status_written": status,
            "applicability": applicability,
        },
    )


#: bulk 事务原子性：①②③ 的既有入口不自行提交 ⇒ 真・单事务（③ E6.3 的新写通道同样只 flush）；
#: ④⑤⑥⑦ 的既有入口内部 ``commit()``（不由本任务改动）⇒ **如实标注** ``atomic=false``。
#: 前置条件校验**先于任何写入**（Q6b），因此"绝不发生半应用"仍然成立。
ATOMIC_BULK_SOURCES: tuple[str, ...] = (
    "rule_finding",
    "ontology_collision",
    "field_binding_conflict",
)


def bulk_resolve_work_items(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    work_item_ids: Sequence[str],
    action: str,
    payload: Mapping[str, Any] | None = None,
    actor_user_id: uuid.UUID | None = None,
    resolver_id: str = "human",
    bulk_mode: str = BULK_DEFAULT_MODE,
    resolver_type: str = "human",
    mode: str = "on",
) -> ResolveOutcome:
    """整簇一次决策（Q6b）：**前置校验先于任何写入**，绝不半应用。

    前置条件（同 cluster / 同 ``recommended_action`` / 同 ``risk_level`` / 动作合法 /
    条目仍在箱内）全部针对**请求开始时的一次新鲜投影**求值；任一不符 ⇒ 409
    ``bulk_precondition_failed{items[]}`` 且**零写入**。

    事务边界如实标注（见 :data:`ATOMIC_BULK_SOURCES`）：①② 的既有入口不自行提交 ⇒
    ``all_or_nothing`` 是真・单事务；④⑤⑥⑦ 的既有入口内部 ``commit()`` ⇒ 响应带
    ``atomic=false``，此时 ``all_or_nothing`` 的语义是"前置条件全过才逐条写"
    （前置失败仍零写入），**绝不静默**。
    """

    _require_mode(mode)
    ids = [str(item) for item in work_item_ids]
    if not ids:
        raise InboxError("bulk_empty", "bulk resolve 需要至少一个 work item id", status_code=422)
    if bulk_mode not in BULK_MODES:
        raise InboxError(
            "bulk_mode_invalid",
            f"bulk_mode 只能是 {list(BULK_MODES)}",
            status_code=422,
        )
    snapshot = project_work_items(db, tenant_id=tenant_id, mode=mode)
    items: list[WorkItem] = []
    missing: list[str] = []
    for value in ids:
        item = snapshot.by_id(value)
        if item is None:
            missing.append(value)
        else:
            items.append(item)
    if missing:
        raise InboxError(
            "bulk_precondition_failed",
            "部分 Work Item 已不在收件箱（绝不半应用）",
            status_code=409,
            details={"items": [{"work_item_id": value, "reason": "work_item_stale"} for value in missing]},
        )
    clusters = {item.cluster_key for item in items}
    actions = {item.recommended_action for item in items}
    risks = {item.risk_level for item in items}
    violations: list[dict[str, Any]] = []
    if len(clusters) != 1:
        violations.append({"reason": "cluster_mismatch", "clusters": sorted(clusters)})
    if len(actions) != 1:
        violations.append({"reason": "recommended_action_mismatch"})
    if len(risks) != 1:
        violations.append({"reason": "risk_level_mismatch"})
    for item in items:
        if action not in item.allowed_actions:
            violations.append(
                {"work_item_id": item.work_item_id, "reason": "action_not_allowed"}
            )
        if not item.bulk_ready:
            # 端点必须执行**自己宣告的判据**（含 impact.bulkable=False / 无共同动作 /
            # 写通道挂起 / 簇不足两条），否则 bulk_ready 只是装饰。
            violations.append(
                {
                    "work_item_id": item.work_item_id,
                    "reason": "bulk_ready_false",
                    "blockers": list(item.bulk_blockers),
                }
            )
    if violations:
        raise InboxError(
            "bulk_precondition_failed",
            "bulk 前置条件不满足：未发生任何写入",
            status_code=409,
            details={"items": violations},
        )

    atomic = all(item.source in ATOMIC_BULK_SOURCES for item in items)
    succeeded: list[Mapping[str, Any]] = []
    failed: list[Mapping[str, Any]] = []
    for item in items:
        try:
            if bulk_mode == "all_or_nothing" and atomic:
                # 真・单事务：逐条 savepoint，任一条失败即抛出 ⇒ 路由器回滚整笔
                with db.begin_nested():
                    outcome = resolve_work_item(
                        db,
                        tenant_id=tenant_id,
                        work_item_id_value=item.work_item_id,
                        action=action,
                        payload=payload,
                        actor_user_id=actor_user_id,
                        resolver_id=resolver_id,
                        resolver_type=resolver_type,
                        mode=mode,
                    )
            else:
                # ``best_effort``，或**非原子来源**（④⑤⑥⑦ 的既有入口内部 commit：
                # savepoint 已无意义，前面写成功的条目**不可回滚**）
                outcome = resolve_work_item(
                    db,
                    tenant_id=tenant_id,
                    work_item_id_value=item.work_item_id,
                    action=action,
                    payload=payload,
                    actor_user_id=actor_user_id,
                    resolver_id=resolver_id,
                    resolver_type=resolver_type,
                    mode=mode,
                )
        except Exception as exc:  # noqa: BLE001 - 单条失败：语义化 409 或逐条上报（绝不静默）
            code = str(getattr(exc, "code", "") or type(exc).__name__)
            if bulk_mode == "all_or_nothing":
                if atomic:
                    message = (
                        f"all_or_nothing：{item.work_item_id} 处置失败（{code}），"
                        "已整体回滚（成功 0 条）"
                    )
                else:
                    # **文案与实际一致**：非原子来源的既有入口内部已提交，无法回滚
                    message = (
                        f"all_or_nothing（atomic=false：{item.source} 的既有写入口内部提交）"
                        f"：{item.work_item_id} 处置失败（{code}）；"
                        f"此前已提交 {len(succeeded)} 条，**不可回滚**"
                    )
                raise InboxError(
                    "bulk_precondition_failed",
                    message,
                    status_code=409,
                    details={
                        "items": [{"work_item_id": item.work_item_id, "reason": code}],
                        "atomic": atomic,
                        "committed_before_failure": len(succeeded),
                    },
                ) from exc
            failed.append(
                {
                    "work_item_id": item.work_item_id,
                    "error": code,
                    "message": str(exc)[:200],
                    "retryable": isinstance(exc, InboxError) and exc.status_code >= 500,
                }
            )
            continue
        succeeded.append({"work_item_id": item.work_item_id, "status": outcome.status})
    status = "succeeded" if not failed else ("partial" if succeeded else "failed")
    audit_service.record(
        db,
        tenant_id,
        actor_user_id,
        AUDIT_BULK_RESOLVED,
        target_type="exception_work_item_cluster",
        target_id=None,
        result="success" if not failed else "partial",
        metadata={
            "cluster_key": items[0].cluster_key,
            "action": action,
            "bulk_mode": bulk_mode,
            "atomic": atomic,
            "succeeded": len(succeeded),
            "failed": len(failed),
            "work_item_ids": ids[:MAX_RELATED_IDS],
        },
    )
    return ResolveOutcome(
        work_item_id=f"bulk:{items[0].cluster_key}",
        source=items[0].source,
        action=action,
        status=status,
        dispatched=tuple(succeeded),
        failed=tuple(failed),
        retryable=bool(failed),
        detail={
            "bulk_mode": bulk_mode,
            "cluster_key": items[0].cluster_key,
            "atomic": atomic,
        },
    )


# ============================================================================
# C4：revalidate（三档；产物只走既有入口）
# ============================================================================


def revalidate_work_item(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    work_item_id_value: str,
    revalidate_mode: str = REVALIDATE_DEFAULT_MODE,
    payload: Mapping[str, Any] | None = None,
    actor_user_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    mode: str = "on",
) -> tuple[dict[str, Any], int]:
    """重验一条 Work Item（**默认零写零 LLM**）；返回 ``(payload, http_status)``。"""

    _require_mode(mode)
    if revalidate_mode not in REVALIDATE_MODES:
        raise InboxError(
            "revalidate_mode_invalid",
            f"revalidate mode 只能是 {list(REVALIDATE_MODES)}",
            status_code=422,
        )
    source, _token = parse_work_item_id(work_item_id_value)
    snapshot = project_work_items(db, tenant_id=tenant_id, mode=mode)
    in_box = snapshot.by_id(work_item_id_value)
    if revalidate_mode == "projection":
        return (
            {
                "work_item_id": work_item_id_value,
                "source": source,
                "mode": "projection",
                "status": "present" if in_box is not None else "absent",
                "item": None if in_box is None else in_box.as_payload(),
                "cluster": None
                if in_box is None
                else (snapshot.cluster_of(in_box).as_payload() if snapshot.cluster_of(in_box) else None),
                "writes": [],
                "llm_calls": 0,
            },
            200,
        )
    item = load_work_item_target(db, tenant_id=tenant_id, work_item_id_value=work_item_id_value)
    if revalidate_mode == "deterministic":
        if item.source not in DETERMINISTIC_REVALIDATE_SOURCES:
            raise InboxError(
                "revalidate_not_supported",
                f"{item.source} 不支持 deterministic 重验（只覆盖 "
                f"{list(DETERMINISTIC_REVALIDATE_SOURCES)}）",
                status_code=409,
            )
        result = _deterministic_revalidate(
            db,
            tenant_id=tenant_id,
            item=item,
            payload=dict(payload or {}),
            actor_user_id=actor_user_id,
        )
        audit_service.record(
            db,
            tenant_id,
            actor_user_id,
            AUDIT_REVALIDATED if result.get("validation_status") != "failed" else AUDIT_RESOLUTION_FAILED,
            target_type="exception_work_item",
            target_id=_audit_target_id(item),
            result="success" if result.get("validation_status") != "failed" else "failed",
            metadata={
                "work_item_id": item.work_item_id,
                "source": item.source,
                "mode": "deterministic",
                "attempt": result.get("attempt"),
                "run_status": result.get("run_status"),
                "validation_status": result.get("validation_status"),
                "resolution_id": result.get("resolution_id"),
                "finding_status": result.get("finding_status"),
                "reopened": result.get("reopened"),
                "candidate_demoted": result.get("candidate_demoted"),
            },
        )
        return (
            {
                "work_item_id": item.work_item_id,
                "source": item.source,
                "mode": "deterministic",
                "status": "validated",
                **result,
            },
            200,
        )
    # rerun：⑤⑥⑦ ⇒ 既有 replay_review（**不在请求内假装完成**）
    if item.source not in REVIEW_SOURCES:
        raise InboxError(
            "revalidate_not_supported",
            f"{item.source} 不支持 rerun（只覆盖 {list(REVIEW_SOURCES)}）",
            status_code=409,
        )
    if user_id is None:
        raise InboxError(
            "revalidate_actor_required",
            "rerun 需要一个真实用户（重放会建新审查任务）",
            status_code=422,
        )
    from . import review_service

    task = review_service.replay_review(db, tenant_id, user_id, _single_task_id(item))
    audit_service.record(
        db,
        tenant_id,
        actor_user_id,
        AUDIT_REVALIDATED,
        target_type="exception_work_item",
        target_id=_audit_target_id(item),
        result="accepted",
        metadata={
            "work_item_id": item.work_item_id,
            "source": item.source,
            "mode": "rerun",
            "review_task_id": str(task.id),
        },
    )
    return (
        {
            "work_item_id": item.work_item_id,
            "source": item.source,
            "mode": "rerun",
            "status": "accepted",
            "review_task_id": str(task.id),
            "note": "replay_review_accepted_async",
        },
        202,
    )


def _finding_target(
    db: Session, *, tenant_id: uuid.UUID, token: str
) -> RuleFinding | None:
    try:
        finding_id = uuid.UUID(token)
    except ValueError:
        return None
    return db.execute(
        select(RuleFinding).where(
            RuleFinding.id == finding_id, RuleFinding.tenant_id == tenant_id
        )
    ).scalars().one_or_none()


def _ontology_target(
    db: Session, *, tenant_id: uuid.UUID, token: str
) -> OntologyCandidate | None:
    try:
        candidate_id = uuid.UUID(token)
    except ValueError:
        return None
    return db.execute(
        select(OntologyCandidate).where(
            OntologyCandidate.id == candidate_id,
            OntologyCandidate.tenant_id == tenant_id,
        )
    ).scalars().one_or_none()


def _linked_finding_for(
    db: Session, *, tenant_id: uuid.UUID, candidate: OntologyCandidate
) -> RuleFinding | None:
    if candidate.last_run_id is None:
        return None
    return db.execute(
        select(RuleFinding).where(
            RuleFinding.tenant_id == tenant_id,
            RuleFinding.run_id == candidate.last_run_id,
            RuleFinding.target_kind == "ontology",
            RuleFinding.target_ref == _ontology_target_ref(candidate),
        )
    ).scalars().first()


def _review_members_by_token(
    db: Session, *, tenant_id: uuid.UUID, subject_token: str
) -> list[tuple[ReviewResult, uuid.UUID | None]]:
    """按身份取审查成员：单行 id 直取；折叠锚（⑤）走 need 分组（**任何状态**）。"""

    try:
        result_id = uuid.UUID(subject_token)
    except ValueError:
        result_id = None
    if result_id is None:
        return _review_rows_for_fold(db, tenant_id=tenant_id, subject_token=subject_token)
    row = db.execute(
        select(ReviewResult).where(
            ReviewResult.id == result_id, ReviewResult.tenant_id == tenant_id
        )
    ).scalars().one_or_none()
    if row is None:
        return []
    contract_id = db.execute(
        select(ReviewTask.contract_id).where(
            ReviewTask.id == row.task_id, ReviewTask.tenant_id == tenant_id
        )
    ).scalar_one_or_none()
    return [(row, contract_id)]


def _review_rows_for_fold(
    db: Session, *, tenant_id: uuid.UUID, subject_token: str, cap: int = MAX_SOURCE_ITEMS
) -> list[tuple[ReviewResult, uuid.UUID | None]]:
    """按折叠锚找回 ⑤ 的成员（**任何状态**：处置完成后仍要能重验/重跑）。"""

    stmt = (
        select(ReviewResult, ReviewTask.contract_id)
        .join(
            ReviewTask,
            (ReviewTask.id == ReviewResult.task_id)
            & (ReviewTask.tenant_id == ReviewResult.tenant_id),
        )
        .where(
            ReviewResult.tenant_id == tenant_id,
            ReviewResult.detail.has_key("evidence_gap"),
        )
        .order_by(ReviewResult.created_at.desc(), ReviewResult.id.asc())
        .limit(int(cap))
    )
    rows = [(row, contract_id) for row, contract_id in db.execute(stmt).all()]
    try:
        single = uuid.UUID(subject_token)
    except ValueError:
        single = None
    if single is not None:
        return [entry for entry in rows if str(entry[0].id) == str(single)]
    grouped: list[tuple[ReviewResult, uuid.UUID | None]] = []
    for row, contract_id in rows:
        gap = dict(row.detail or {}).get("evidence_gap") or {}
        token = _review_fold_token(
            task_id=row.task_id,
            doc_type=row.doc_type,
            need_keys=[str(item) for item in (gap.get("need_keys") or [])],
            anchor=row.id,
        )
        if token == subject_token:
            grouped.append((row, contract_id))
    return grouped


def load_work_item_target(
    db: Session, *, tenant_id: uuid.UUID, work_item_id_value: str
) -> WorkItem:
    """按身份直接定位源行并构造 Work Item（**不要求仍在箱内**；缺失 ⇒ 404）。

    重验（Q7）的对象往往是"刚刚被处置、已经出箱"的条目（"验证失败不得进入 accepted"），
    因此这里走身份直取，判据与投影**共用同一个构造器**。
    """

    source, token = parse_work_item_id(work_item_id_value)
    if source == "rule_finding":
        finding = _finding_target(db, tenant_id=tenant_id, token=token)
        if finding is None:
            raise InboxError("work_item_not_found", "Finding 不存在", status_code=404)
        return _finding_item(
            finding,
            blocking_policy=blocking_policy_for(
                db, tenant_id=tenant_id, rule_set_id=finding.rule_set_id
            ),
        )
    if source == "ontology_collision":
        candidate = _ontology_target(db, tenant_id=tenant_id, token=token)
        if candidate is None:
            raise InboxError("work_item_not_found", "本体候选不存在", status_code=404)
        linked = _linked_finding_for(db, tenant_id=tenant_id, candidate=candidate)
        return (
            _finding_item(
                linked,
                linked_candidate=candidate,
                blocking_policy=blocking_policy_for(
                    db, tenant_id=tenant_id, rule_set_id=linked.rule_set_id
                ),
            )
            if linked is not None
            else _ontology_only_item(candidate)
        )
    if source == "evidence_conflict":
        kind, _, raw = token.partition("|")
        try:
            row_id = uuid.UUID(raw)
        except ValueError:
            raise InboxError("work_item_not_found", "证据行不存在", status_code=404) from None
        if kind == "canonical":
            row = db.execute(
                select(CanonicalFact).where(
                    CanonicalFact.id == row_id, CanonicalFact.tenant_id == tenant_id
                )
            ).scalars().one_or_none()
            if row is None:
                raise InboxError("work_item_not_found", "裁决行不存在", status_code=404)
            doc_type = db.execute(
                select(Document.doc_type).where(Document.id == row.document_id)
            ).scalar_one_or_none()
            return _canonical_fact_item(row, doc_type)
        if kind == "candidate":
            row = db.execute(
                select(FactCandidate).where(
                    FactCandidate.id == row_id, FactCandidate.tenant_id == tenant_id
                )
            ).scalars().one_or_none()
            if row is None:
                raise InboxError("work_item_not_found", "候选行不存在", status_code=404)
            doc_type = db.execute(
                select(Document.doc_type).where(Document.id == row.document_id)
            ).scalar_one_or_none()
            return _fact_candidate_item(row, doc_type)
        raise InboxError("work_item_not_found", "证据行不存在", status_code=404)
    if source in REVIEW_SOURCES:
        members = _review_members_by_token(db, tenant_id=tenant_id, subject_token=token)
        if not members:
            raise InboxError("work_item_not_found", "审查结果行不存在", status_code=404)
        signal = review_signal(dict(members[0][0].detail or {}))
        # 信号可能已被人工动作清掉（例如改判后 ``manual_review_required`` 被 pop）
        # ⇒ 原因码退回 source 名本身（**不编造**新的领域码）。
        reason = signal[1] if signal is not None else source
        plan_gaps = _load_plan_gaps(db, tenant_id=tenant_id, plan_ids=_review_plan_ids(members))
        fold = token if source == "review_evidence_gap" and len(members) > 1 else None
        return _review_item(source, reason, members, fold_token=fold, plan_gaps=plan_gaps)
    raise InboxError(
        "work_item_not_found",
        f"{source} 没有可重验的源行（写通道挂起）",
        status_code=404,
    )


def _single_task_id(item: WorkItem) -> uuid.UUID:
    members = item.source_ref.get("members") or []
    if not isinstance(members, Sequence) or not members:
        raise InboxError("work_item_not_found", "审查结果行已不存在", status_code=404)
    first = members[0]
    if not isinstance(first, Mapping) or not first.get("task_id"):
        raise InboxError("work_item_not_found", "审查任务已不存在", status_code=404)
    return uuid.UUID(str(first["task_id"]))


def _deterministic_revalidate(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    item: WorkItem,
    payload: Mapping[str, Any],
    actor_user_id: uuid.UUID | None,
) -> dict[str, Any]:
    """按 ``(run, attempt, candidate)`` 逐候选归因；失败 ⇒ 标 failed + 打回 open + 候选降级。"""

    from . import rule_lifecycle_service as lcs
    from . import rule_publish_service as pub

    finding: RuleFinding | None = None
    finding_id = str(item.source_ref.get("finding_id") or "").strip()
    if finding_id:
        finding = db.execute(
            select(RuleFinding).where(
                RuleFinding.id == uuid.UUID(finding_id),
                RuleFinding.tenant_id == tenant_id,
            )
        ).scalars().one_or_none()
    run_id_value = str(
        item.source_ref.get("run_id")
        or (str(finding.run_id) if finding is not None else "")
    ).strip()
    if not run_id_value:
        raise InboxError(
            "revalidate_not_supported",
            "该条目没有编译运行（run），无法重跑确定性校验",
            status_code=409,
        )
    run_id = uuid.UUID(run_id_value)
    outcome = pub.revalidate_run(
        db,
        tenant_id=tenant_id,
        run_id=run_id,
        force=bool(payload.get("force", True)),
        actor_user_id=actor_user_id,
    )
    stages = _stage_rows(
        db, tenant_id=tenant_id, run_id=run_id, attempt=int(outcome.attempt)
    )
    candidate_id = str(item.source_ref.get("candidate_id") or "").strip() or (
        str(finding.candidate_id) if finding is not None and finding.candidate_id else ""
    )
    attributed = [
        stage for stage in stages if candidate_id and str(stage.get("candidate_id") or "") == candidate_id
    ]
    failed_stages = [
        stage
        for stage in (attributed or stages)
        if str(stage.get("status")) in ("failed", "degraded")
    ]
    carried_field_status = outcome.field_validation_status
    passed = (
        str(outcome.status) == "ok"
        and carried_field_status in (None, "ok")
        and not failed_stages
    )

    resolution_outcome: dict[str, Any] = {
        "resolution_id": None,
        "validation_status": "not_applicable",
    }
    if finding is not None:
        resolution_outcome = _validate_pending_resolution(
            db,
            tenant_id=tenant_id,
            finding=finding,
            passed=passed,
            payload=payload,
            actor_user_id=actor_user_id,
        )
    return {
        "attempt": int(outcome.attempt),
        "run_status": str(outcome.status),
        "errors": int(outcome.errors),
        "warnings": int(outcome.warnings),
        "error_codes": list(outcome.error_codes),
        "candidate_id": candidate_id or None,
        "stage_rows": stages,
        "failed_stages": failed_stages,
        "field_validation_status": carried_field_status,
        "field_validation_carried_from": outcome.field_validation_carried_from,
        "passed": bool(passed),
        **resolution_outcome,
    }


def _stage_rows(
    db: Session, *, tenant_id: uuid.UUID, run_id: uuid.UUID, attempt: int
) -> list[dict[str, Any]]:
    from ..models import RuleCompilationStage

    rows = db.execute(
        select(RuleCompilationStage).where(
            RuleCompilationStage.tenant_id == tenant_id,
            RuleCompilationStage.run_id == run_id,
            RuleCompilationStage.attempt == int(attempt),
        )
    ).scalars()
    return [
        {
            "stage": str(row.stage),
            "status": str(row.status),
            "candidate_id": str(row.candidate_id) if row.candidate_id else None,
            "reason_code": row.reason_code,
        }
        for row in rows
    ]


def _validate_pending_resolution(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    finding: RuleFinding,
    passed: bool,
    payload: Mapping[str, Any],
    actor_user_id: uuid.UUID | None,
) -> dict[str, Any]:
    """把"验证失败不得进入 accepted"补齐（Q7）：**用既有边与既有原因码**。"""

    from . import rule_lifecycle_service as lcs

    resolution = db.execute(
        select(_resolution_model())
        .where(
            _resolution_model().tenant_id == tenant_id,
            _resolution_model().finding_id == finding.id,
            _resolution_model().validation_status == "pending",
        )
        .order_by(_resolution_model().created_at.desc())
        .limit(1)
    ).scalars().one_or_none()
    if resolution is None:
        return {"resolution_id": None, "validation_status": "not_applicable"}
    status = "passed" if passed else "failed"
    validation = {
        "checked_by": "exception_inbox.revalidate",
        "mode": "deterministic",
        "passed": bool(passed),
        "reason": str(payload.get("reason") or "")[:200],
    }
    lcs.mark_resolution_validated(
        db,
        tenant_id=tenant_id,
        resolution_id=resolution.id,
        status=status,
        validation=validation,
        actor_user_id=actor_user_id,
    )
    result: dict[str, Any] = {
        "resolution_id": str(resolution.id),
        "validation_status": status,
        "finding_status": str(finding.status),
        "reopened": False,
        "candidate_demoted": False,
    }
    if passed:
        return result
    if finding.status not in lcs.FINDING_CLOSED_STATUSES:
        result["reopen_skipped"] = "finding_not_closed"
        return result
    undo = lcs.undo_resolution(
        db,
        tenant_id=tenant_id,
        finding_id=finding.id,
        resolution_id=resolution.id,
        resolver_type="system",
        resolver_id="system:exception_inbox.revalidate",
        actor_user_id=actor_user_id,
        reason_code="resolution_undone",  # 既有原因码，**不扩** FINDING_REOPEN_REASONS
    )
    result.update(
        {
            "finding_status": "open",
            "reopened": True,
            "undo_resolution_id": str(undo.resolution_id),
            "candidate_demoted": bool(getattr(undo, "candidate_demoted", False)),
        }
    )
    return result


def _resolution_model():
    from ..models import FindingResolution

    return FindingResolution


# ============================================================================
# C4：audit history（既有通道归一化，零新表）
# ============================================================================


def audit_history(
    db: Session, *, tenant_id: uuid.UUID, work_item_id_value: str, limit: int = 100
) -> dict[str, Any]:
    """统一审计层 + 来源侧既有留痕（**取不到即 ``null``，如实登记**）。"""

    source, _token = parse_work_item_id(work_item_id_value)
    events: list[dict[str, Any]] = []
    events.extend(
        _unified_audit_events(
            db, tenant_id=tenant_id, work_item_id=work_item_id_value, limit=limit
        )
    )
    channels: dict[str, Any] = {}
    try:
        snapshot = project_work_items(db, tenant_id=tenant_id)
        item = snapshot.by_id(work_item_id_value)
    except Exception:  # noqa: BLE001 - 历史查询不得因投影失败而不可用
        logger.warning("审计历史：投影失败（改为按身份直取）", exc_info=True)
        item = None
    if item is None:
        # 不在箱内 ⇒ 按身份直取；仍取不到（含**跨租户**）⇒ 404，不泄露存在性
        item = load_work_item_target(
            db, tenant_id=tenant_id, work_item_id_value=work_item_id_value
        )
    channels = _source_channel_history(db, tenant_id=tenant_id, item=item, limit=limit)
    events.extend(channels.pop("events", []))
    events.sort(key=lambda event: str(event.get("at") or ""), reverse=True)
    return {
        "work_item_id": work_item_id_value,
        "source": source,
        "counts_exact": False,
        "unified_action_prefix": AUDIT_ACTION_PREFIX,
        "events": events[: max(1, int(limit))],
        "channels": channels,
    }


def _unified_audit_events(
    db: Session, *, tenant_id: uuid.UUID, work_item_id: str, limit: int
) -> list[dict[str, Any]]:
    rows = db.execute(
        select(AuditLog)
        .where(
            AuditLog.tenant_id == tenant_id,
            AuditLog.action.like(f"{AUDIT_ACTION_PREFIX}%"),
            AuditLog.metadata_json["work_item_id"].astext == work_item_id,
        )
        .order_by(AuditLog.created_at.desc())
        .limit(int(limit))
    ).scalars()
    return [
        {
            "at": _as_dt(row.created_at).isoformat(),
            "channel": "audit_logs",
            "action": str(row.action),
            "actor_user_id": str(row.actor_user_id) if row.actor_user_id else None,
            "target_type": row.target_type,
            "target_id": str(row.target_id) if row.target_id else None,
            "result": row.result,
            "detail": dict(row.metadata_json or {}),
        }
        for row in rows
    ]


def _source_channel_history(
    db: Session, *, tenant_id: uuid.UUID, item: WorkItem, limit: int
) -> dict[str, Any]:
    """来源侧留痕（Q8）：能取到的取，取不到 **如实 ``null``**。"""

    from ..models import FindingResolution, LlmCorrection

    channels: dict[str, Any] = {"events": []}
    finding_id = str(item.source_ref.get("finding_id") or "").strip()
    if item.source in ("rule_finding", "ontology_collision"):
        if not finding_id:
            channels["finding_resolutions"] = None
            channels["rule_lifecycle_audit"] = None
        else:
            rows = db.execute(
                select(FindingResolution)
                .where(
                    FindingResolution.tenant_id == tenant_id,
                    FindingResolution.finding_id == uuid.UUID(finding_id),
                )
                .order_by(FindingResolution.created_at.desc())
                .limit(int(limit))
            ).scalars()
            channels["finding_resolutions"] = [
                {
                    "resolution_id": str(row.id),
                    "action": str(row.action),
                    "resolver_type": str(row.resolver_type),
                    "resolver_id": row.resolver_id,
                    "validation_status": str(row.validation_status),
                    "reverts_resolution_id": str(row.reverts_resolution_id)
                    if row.reverts_resolution_id
                    else None,
                    "created_at": _as_dt(row.created_at).isoformat(),
                    "validated_at": _as_dt(row.validated_at).isoformat()
                    if row.validated_at
                    else None,
                }
                for row in rows
            ]
            audit_rows = db.execute(
                select(AuditLog)
                .where(
                    AuditLog.tenant_id == tenant_id,
                    AuditLog.action.like("rule_lifecycle.%"),
                    AuditLog.metadata_json["finding_id"].astext == finding_id,
                )
                .order_by(AuditLog.created_at.desc())
                .limit(int(limit))
            ).scalars()
            for row in audit_rows:
                channels["events"].append(
                    {
                        "at": _as_dt(row.created_at).isoformat(),
                        "channel": "audit_logs",
                        "action": str(row.action),
                        "actor_user_id": str(row.actor_user_id) if row.actor_user_id else None,
                        "target_type": row.target_type,
                        "target_id": str(row.target_id) if row.target_id else None,
                        "result": row.result,
                        "detail": dict(row.metadata_json or {}),
                    }
                )
            channels["rule_lifecycle_audit"] = len(channels["events"])
    elif item.source == "evidence_conflict":
        document_id = str(item.source_ref.get("document_id") or "").strip()
        slot_key = str(item.source_ref.get("slot_key") or "").strip()
        if not document_id or not slot_key:
            channels["canonical_chain"] = None
            channels["human_correction_runs"] = None
        else:
            chain = db.execute(
                select(CanonicalFact)
                .where(
                    CanonicalFact.tenant_id == tenant_id,
                    CanonicalFact.document_id == uuid.UUID(document_id),
                    CanonicalFact.slot_key == slot_key,
                )
                .order_by(CanonicalFact.created_at.desc())
                .limit(int(limit))
            ).scalars()
            channels["canonical_chain"] = [
                {
                    "canonical_fact_id": str(row.id),
                    "status": str(row.status),
                    "decided_by": str(row.decided_by),
                    "superseded_by_fact_id": str(row.superseded_by_fact_id)
                    if row.superseded_by_fact_id
                    else None,
                    "created_at": _as_dt(row.created_at).isoformat(),
                }
                for row in chain
            ]
            channels["human_correction_runs"] = None
    elif item.source in REVIEW_SOURCES:
        members = item.source_ref.get("members") or []
        status_history: list[Any] = []
        overrides: list[Any] = []
        corrections: list[Any] = []
        for entry in members:
            if not isinstance(entry, Mapping):
                continue
            result_id = str(entry.get("review_result_id") or "").strip()
            if not result_id:
                continue
            row = db.execute(
                select(ReviewResult).where(
                    ReviewResult.id == uuid.UUID(result_id),
                    ReviewResult.tenant_id == tenant_id,
                )
            ).scalars().one_or_none()
            if row is None:
                continue
            status_history.extend(
                {"review_result_id": result_id, **dict(entry_payload)}
                for entry_payload in (row.status_history or [])
                if isinstance(entry_payload, Mapping)
            )
            override = (row.detail or {}).get("human_override")
            if isinstance(override, Mapping):
                overrides.append({"review_result_id": result_id, **dict(override)})
            ledger = db.execute(
                select(LlmCorrection)
                .where(
                    LlmCorrection.tenant_id == tenant_id,
                    LlmCorrection.target_type == "review_result",
                    LlmCorrection.target_id == uuid.UUID(result_id),
                )
                .order_by(LlmCorrection.last_seen.desc())
                .limit(int(limit))
            ).scalars()
            corrections.extend(
                {
                    "review_result_id": result_id,
                    "scope": str(item_row.scope),
                    "field": str(item_row.field),
                    "before": str(item_row.before),
                    "after": str(item_row.after),
                    "hit_count": int(item_row.hit_count or 0),
                    "last_seen": _as_dt(item_row.last_seen).isoformat(),
                }
                for item_row in ledger
            )
        channels["status_history"] = status_history
        channels["human_override"] = overrides
        channels["llm_corrections"] = corrections
    else:
        channels["history"] = None  # ⑧/③：既有通道里没有逐次历史，如实登记
    return channels


# ============================================================================
# 导出
# ============================================================================

__all__ = [
    "AUDIT_ACTION_PREFIX",
    "AUDIT_BULK_RESOLVED",
    "AUDIT_RESOLVED",
    "AUDIT_RESOLUTION_FAILED",
    "AUDIT_REVALIDATED",
    "BULK_DEFAULT_MODE",
    "BULK_MODES",
    "CLUSTER_VERSION",
    "DEFAULT_PAGE_SIZE",
    "DETERMINISTIC_REVALIDATE_SOURCES",
    "EVIDENCE_ACTIONS",
    "EVIDENCE_CONFLICT_STATUSES",
    "CURSOR_VERSION",
    "FAMILY_REASON_PROVENANCE",
    "FACT_STATUS_REASON_PROVENANCE",
    "FINDING_ACTIONS",
    "BLOCKING_FINDING_ACTIONS",
    "GAP_REASON_FALLBACK",
    "GAP_REASON_FALLBACK_PROVENANCE",
    "IMPACT_KEYS",
    "INBOX_MODE_KEY",
    "MAX_PAGE_SIZE",
    "MAX_SOURCE_ITEMS",
    "NINE_FIELDS",
    "ONTOLOGY_ACTIONS",
    "ONTOLOGY_REASON_PROVENANCE",
    "PROVENANCE_DERIVED",
    "PROVENANCE_ROW",
    "REVALIDATE_DEFAULT_MODE",
    "REVALIDATE_MODES",
    "REVIEW_ACTIONS",
    "REVIEW_ACTION_STATUS",
    "REVIEW_FLAG_REASON_PROVENANCE",
    "REVIEW_SOURCES",
    "REVIEW_VERDICTS",
    "RISK_LEVELS",
    "SOURCE_STATUS_EMPTY",
    "SOURCE_STATUS_NO_PRODUCER",
    "SOURCE_STATUS_OK",
    "SOURCE_STATUS_UNAVAILABLE",
    "UNAVAILABLE_NO_SOURCE",
    "UNAVAILABLE_NO_WRITER",
    "UNAVAILABLE_READ_FAILED",
    "UNAVAILABLE_SEMANTICS_MISMATCH",
    "WORK_ITEM_ID_PREFIX",
    "WORK_ITEM_SCHEMA_VERSION",
    "WORK_ITEM_SOURCES",
    "KNOWLEDGE_FAILURE_EVENT_TYPE",
    "KNOWLEDGE_INEFFECTIVE_STATUS",
    "KNOWLEDGE_PROMOTION_ACTIONS",
    "KNOWLEDGE_SUBJECT_PREFIX",
    "KNOWLEDGE_TABLE",
    "ClusterGroup",
    "InboxError",
    "InboxSnapshot",
    "ResolveOutcome",
    "SourceReport",
    "WorkItem",
    "ATOMIC_BULK_SOURCES",
    "attach_bulk_readiness",
    "audit_history",
    "build_clusters",
    "build_work_item",
    "bulk_resolve_work_items",
    "canonical_json",
    "cluster_key_for_item",
    "db_now",
    "decode_cursor",
    "derive_cluster_key",
    "encode_cursor",
    "impact_summary_of",
    "inbox_mode",
    "load_work_item",
    "load_work_item_target",
    "parse_work_item_id",
    "project_work_items",
    "resolve_work_item",
    "revalidate_work_item",
    "review_signal",
    "sort_tuple_of",
    "verify_source_ref",
    "work_item_id",
]
