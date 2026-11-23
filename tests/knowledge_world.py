# -*- coding: utf-8 -*-
"""Task E7.3 评测 / 晋升测试的共享底座（合成夹具；仿 ``tests/evidence_world.py``）。

**为什么需要合成夹具**（Q2 裁决，如实登记）：真实库里
``correction_events``/``correction_knowledge`` **全为零** ⇒ "相关历史样本"一行为零，
评测在真实数据上**不可能**产出任何绿。本模块用**真实生产者**造世界：

- 事件：``services.correction_ledger.record_correction``（唯一写者，不可变事实）；
- 知识行与归属行：``services.knowledge_candidate_service.run_clustering``（E7.2 唯一写者）
  + **打桩 LLM**（本仓测试**绝不**调用真实模型）；
- 只读判据复用真实实现（``knowledge_evaluator``），不做第二套。

所以夹具里出现的每一行**都是生产路径的产物**（不是手写 INSERT 出来的漂亮数据）；
只有"脏数据 / 人工否决 / 已生效行"这类**要构造的场景**才在用例里直接改库，
并在用例里写明它模拟的是什么。

本文件名不匹配 ``pytest.ini`` 的 ``python_files`` ⇒ **不会被 pytest 收集**
（与 ``tests/evidence_world.py`` / ``tests/rule_lifecycle_world.py`` 同一模式）。

**安全闸门（必须早于任何 ``app.*`` 导入）**：独立脚本入口若只导出了 ``PG_PASSWORD``
而没有 ``DATABASE_URL``，Settings 会回落到 ``backend/.env`` 的 PG_DB（本地开发库），
随后任何 ``TRUNCATE``/``DROP`` 都会直接抹掉开发数据（真实事故）。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select, text

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.normpath(os.path.join(_TEST_DIR, "..", "backend"))
for _candidate in (_TEST_DIR, _BACKEND_DIR):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于任何 app.* 导入（独立脚本入口缺 _test DSN 时退出码 2）。
from db_safety import bind_test_database  # noqa: E402

bind_test_database()

from app.models import (  # noqa: E402
    CorrectionEvent,
    CorrectionKnowledge,
    CorrectionKnowledgeEvent,
    DocumentType,
    Tenant,
)
from app.services import correction_clusterer as clusterer  # noqa: E402
from app.services import correction_ledger as ledger  # noqa: E402
from app.services import knowledge_candidate_service as candidates  # noqa: E402
from app.services import knowledge_evaluator as evaluator  # noqa: E402
from app.services import knowledge_promotion as promotion  # noqa: E402

REPO_ROOT = Path(_BACKEND_DIR).parent
APP_DIR = Path(_BACKEND_DIR) / "app"

#: ``shadow`` / ``live`` 档必须逐字不变的**生效面**表（行数 + 内容哈希）。
#: 与 ``tests/test_correction_clustering.py::EFFECTIVE_SURFACE_TABLES`` **同一份口径**
#: （新测试文件里有一条断言把两边钉在一起，防两处漂移）。
EFFECTIVE_SURFACE_TABLES: tuple[str, ...] = (
    "rules",
    "field_bindings",
    "rule_set_versions",
    "rule_set_version_items",
    "review_results",
    "document_types",
    "ontology_candidates",
    "rule_findings",
    "finding_resolutions",
)

#: E7.1 冻结的三张表（"今天没有任何知识生效写面"的机械判据面）。
CORRECTION_KNOWLEDGE_TABLES: tuple[str, ...] = (
    "correction_events",
    "correction_knowledge",
    "correction_knowledge_events",
)


# ============================================================================
# 建行 helper
# ============================================================================


def spec(**overrides: Any) -> dict[str, Any]:
    """一条修正事件的默认规格（同一结构桶：scope/field/doc_type/check_category）。"""

    payload: dict[str, Any] = {
        "scope": "rule_edit",
        "field": "tolerance",
        "doc_type": "增值税发票",
        "check_category": "信息准确性",
        "before": "0.01",
        "after": "0.02",
    }
    payload.update(overrides)
    return payload


def make_events(
    db, tenant_id: uuid.UUID, specs: Sequence[Mapping[str, Any]]
) -> list[str]:
    """按顺序记账并返回事件 id（``occurred_at`` **严格递增** ⇒ 最旧优先可确定性断言）。"""

    ids: list[str] = []
    for index, item in enumerate(specs):
        ledger.record_correction(db, tenant_id, **dict(item))
        db.flush()
        event_id = db.execute(
            select(CorrectionEvent.id)
            .where(CorrectionEvent.tenant_id == tenant_id)
            .order_by(CorrectionEvent.occurred_at.desc(), CorrectionEvent.id.desc())
            .limit(1)
        ).scalar_one()
        ids.append(str(event_id))
        if index < len(specs) - 1:
            time.sleep(0.002)
    db.commit()
    return ids


def make_tenant(db, prefix: str = "e73") -> uuid.UUID:
    tenant = Tenant(code=f"{prefix}-{uuid.uuid4().hex[:8]}", name=f"E7.3 {prefix}")
    db.add(tenant)
    db.flush()
    return tenant.id


def make_user(db) -> uuid.UUID:
    """建一个真实 ``user_accounts`` 行（``audit_logs.actor_user_id`` 有外键，必须存在）。"""

    from app.models import UserAccount

    suffix = uuid.uuid4().hex[:10]
    user = UserAccount(
        name=f"审批人 {suffix}",
        email_normalized=f"{suffix}@example.com",
        phone_e164=f"+8613{suffix[:8]}",
        password_hash="x" * 60,
    )
    db.add(user)
    db.flush()
    return user.id


def knowledge_rows(db, tenant_id: uuid.UUID) -> list[CorrectionKnowledge]:
    return list(
        db.execute(
            select(CorrectionKnowledge)
            .where(CorrectionKnowledge.tenant_id == tenant_id)
            .order_by(CorrectionKnowledge.created_at.asc(), CorrectionKnowledge.id.asc())
        )
        .scalars()
        .all()
    )


def memberships(db, tenant_id: uuid.UUID) -> list[CorrectionKnowledgeEvent]:
    return list(
        db.execute(
            select(CorrectionKnowledgeEvent).where(
                CorrectionKnowledgeEvent.tenant_id == tenant_id
            )
        )
        .scalars()
        .all()
    )


# ============================================================================
# LLM 桩（**绝无真实模型调用**）
# ============================================================================


class StubLLM:
    """可返回固定载荷 / 按 messages 计算 / 抛错；记录每次调用（含 messages）。"""

    def __init__(self, responder: Any = None, *, error: Exception | None = None,
                 model: str = "stub-evaluator"):
        self.responder = responder
        self.error = error
        self.model = model
        self.calls: list[dict[str, Any]] = []

    def chat_json(self, messages: Any = None, **kwargs: Any) -> Any:
        self.calls.append({"messages": messages, "kwargs": kwargs})
        if self.error is not None:
            raise self.error
        if callable(self.responder):
            return self.responder(messages)
        return self.responder

    def called_with(self, knowledge_id: uuid.UUID | str) -> bool:
        """本次桩是否处理过**这条知识**（按用户消息里的 knowledge_id 判定）。"""

        return any(str(knowledge_id) in json.dumps(call["messages"], ensure_ascii=False)
                   for call in self.calls)


def exploding_llm() -> StubLLM:
    """一旦被调用即失败（用于反证"零调用"）。"""

    return StubLLM(lambda messages: (_ for _ in ()).throw(AssertionError("LLM 不应被调用")))


class LLMError(Exception):
    """带 ``error_type`` 的桩异常（与 ``llm_client`` 的异常形状同口径）。"""

    def __init__(self, message: str, error_type: str = "invalid_response"):
        super().__init__(message)
        self.error_type = error_type


def response_payload(
    verdict: str = "improved",
    *,
    improved_basis: Sequence[str] | None = None,
    scope_basis: Sequence[str] | None = None,
    risk: str = "low",
    basis: str = "样本方向一致",
    rationale: str = "两条样本指向同一结论，且与既有生效知识不冲突",
) -> dict[str, Any]:
    """评测出参的合法形状（测试按需改一处，其余保持合法）。"""

    return {
        "verdict": verdict,
        "improved_basis": list(improved_basis or []),
        "scope_basis": list(scope_basis or []),
        "risk": {"level": risk, "basis": basis},
        "rationale": rationale,
    }


def flags(mode: str, *, kill: bool = False) -> dict[str, Any]:
    """开关快照（mapping 形态）。

    注意：快照里的**取值**是 E0.3 的四档字面量（``off``/``shadow``/``canary``/``on``），
    ``resolve_knowledge_mode`` 把 ``canary``/``on`` 解析成工作模式 ``live``
    （与 E7.2 同一读法）。本 helper 允许直接写 ``"live"`` 并翻成 ``"on"``。
    """

    value = {"live": "on"}.get(mode, mode)
    return {"effective": {clusterer.KNOWLEDGE_MODE_KEY: value}, "kill_switch": kill}


# ============================================================================
# 用**真实生产者**造知识行（E7.2 聚类：打桩 LLM）
# ============================================================================


def seed_knowledge(
    db,
    tenant_id: uuid.UUID,
    specs: Sequence[Mapping[str, Any]],
    *,
    applicability: str | None = "this_rule",
    statement: str = "同一规则下容差口径按人工最新声明执行",
    object_value: str | None = None,
    exceptions: Sequence[Mapping[str, str]] | None = None,
    extra_classes: Sequence[Mapping[str, Any]] = (),
) -> tuple[list[str], list[CorrectionKnowledge]]:
    """跑一遍 E7.2 的**真实**聚类（打桩 LLM）⇒ 得到候选知识行。

    所有 spec 必须落在**同一个结构桶**（否则会有多个簇，本 helper 只覆盖单簇场景）。
    """

    event_ids = make_events(db, tenant_id, specs)
    known = {row.id for row in knowledge_rows(db, tenant_id)}
    plan = clusterer.plan_clusters(db, tenant_id)
    assert len(plan.clusters) == 1, f"夹具前置失效：期望 1 个桶，实际 {len(plan.clusters)}"
    cluster = plan.clusters[0]
    classes = [
        {
            "group_ids": list(cluster.group_ids),
            "knowledge_kind": "rule_correction_example",
            "applicability": applicability,
            "statement": statement,
            "object": object_value,
            "exceptions": [dict(item) for item in (exceptions or ())],
            "evidence_event_ids": [],
            "target_knowledge_id": None,
        },
        *[dict(item) for item in extra_classes],
    ]
    report = candidates.run_clustering(
        db,
        tenant_id,
        apply=True,
        llm=StubLLM({"classes": classes}),
        flags_snapshot=flags("shadow"),
    )
    db.commit()
    assert report.knowledge_created >= 1, report.as_dict()
    created = [row for row in knowledge_rows(db, tenant_id) if row.id not in known]
    return event_ids, created


def add_second_knowledge(
    db,
    tenant_id: uuid.UUID,
    *,
    applicability: str | None = "this_rule",
    statement: str = "另一条结论",
    object_value: str | None = None,
    exceptions: Sequence[Mapping[str, str]] | None = None,
) -> CorrectionKnowledge:
    """再跑一轮聚类，把**当前未归属的事件**写成第二条知识行（不同种子指纹 ⇒ 不归并）。"""

    plan = clusterer.plan_clusters(db, tenant_id)
    assert len(plan.clusters) == 1, f"夹具前置失效：期望 1 个桶，实际 {len(plan.clusters)}"
    cluster = plan.clusters[0]
    known = {row.id for row in knowledge_rows(db, tenant_id)}
    classes = [
        {
            "group_ids": list(cluster.group_ids),
            "knowledge_kind": "rule_correction_example",
            "applicability": applicability,
            "statement": statement,
            "object": object_value,
            "exceptions": [dict(item) for item in (exceptions or ())],
            "evidence_event_ids": [],
            "target_knowledge_id": None,
        }
    ]
    report = candidates.run_clustering(
        db,
        tenant_id,
        apply=True,
        llm=StubLLM({"classes": classes}),
        flags_snapshot=flags("shadow"),
    )
    db.commit()
    assert report.knowledge_created == 1, report.as_dict()
    created = [row for row in knowledge_rows(db, tenant_id) if row.id not in known]
    assert len(created) == 1
    return created[0]


# ============================================================================
# 场景构造（用例里直接改库：每条都写明模拟的是什么）
# ============================================================================


def make_published_version(db, tenant_id: uuid.UUID, rule_set_id: uuid.UUID, *, version_no: int = 1):
    """建一个 **published** 的 ``rule_set_versions`` 行（⑥ 第二级"版本锚"的唯一来源）。

    版本只能**沿合法迁移**推进（INSERT 守卫只允许 ``draft``；已发布版本冻结）⇒
    ``draft → publishing → published`` 逐步 flush，绝不直插终态。
    """

    from app.models import RuleSetVersion

    version = RuleSetVersion(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        version_no=version_no,
        content_hash=hashlib.sha256(uuid.uuid4().hex.encode("utf-8")).hexdigest(),
        status="draft",
    )
    db.add(version)
    db.flush()
    version.status = "publishing"
    version.published_at = datetime.now()
    db.flush()
    version.status = "published"
    db.flush()
    return version


def attach_event(
    db,
    tenant_id: uuid.UUID,
    knowledge_id: uuid.UUID,
    *,
    cluster_key: str | None = None,
    **overrides: Any,
) -> str:
    """记一条修正事件并把它归属到指定知识行（模拟 E7.2 归并②之后的复发）。

    归属行的形状与 ``knowledge_candidate_service`` 写出的**逐字一致**
    （``match_evidence`` 带 ``cluster_key``/``match_basis``），只是这里不跑 LLM。
    """

    event_ids = make_events(db, tenant_id, [spec(**overrides)])
    event_id = event_ids[0]
    db.add(
        CorrectionKnowledgeEvent(
            tenant_id=tenant_id,
            knowledge_id=knowledge_id,
            event_id=uuid.UUID(event_id),
            match_evidence={
                "v": "me1",
                "cluster_key": cluster_key,
                "match_basis": "fixture_attach",
            },
        )
    )
    db.flush()
    db.commit()
    return event_id


#: 合法的状态推进路径（**逐跳**都必须过状态机；测试构造场景用）。
_STATUS_PATHS: dict[str, tuple[str, ...]] = {
    "retired": ("retired",),
    "validated": ("validated",),
    "active": ("validated", "active"),
    "monitored": ("validated", "active", "monitored"),
    "effective": ("validated", "active", "monitored", "effective"),
    "ineffective": ("validated", "active", "ineffective"),
}


def force_status(db, row: CorrectionKnowledge, target: str) -> None:
    """按**合法**路径把状态推到目标（走状态机 + ORM 守卫，**不用** raw SQL 绕过）。"""

    from app.models import can_transition_knowledge

    path = _STATUS_PATHS.get(target)
    assert path is not None, f"未登记的构造路径：{target}"
    for step in path:
        if str(row.status) == step:
            continue
        assert can_transition_knowledge(str(row.status), step), (
            f"构造路径非法：{row.status} → {step}"
        )
        row.status = step
        db.flush()


def add_drifted_member(
    db,
    tenant_id: uuid.UUID,
    knowledge_id: uuid.UUID,
    *,
    semantic_fingerprint_value: str = "drifted-fingerprint",
    scope: str = "rule_edit",
    field: str = "tolerance",
    doc_type: str | None = "增值税发票",
    check_category: str | None = "信息准确性",
    before: str = "0.05",
    after: str = "0.06",
) -> uuid.UUID:
    """造一条"列上的指纹与列值对不上"的**历史脏数据**事件 + 归属行（模拟旧写者缺陷）。

    事件表在 DB 层不可 UPDATE（触发器），所以只能以 INSERT 造这种形状——
    这正是"公式演进 / 旧写者"在真实现场留下的样子。
    """

    event = CorrectionEvent(
        tenant_id=tenant_id,
        scope=scope,
        field=field,
        before=before,
        after=after,
        doc_type=doc_type,
        check_category=check_category,
        semantic_fingerprint=semantic_fingerprint_value,
        event_fingerprint=f"legacy-{uuid.uuid4().hex}",
    )
    db.add(event)
    db.flush()
    db.add(
        CorrectionKnowledgeEvent(
            tenant_id=tenant_id,
            knowledge_id=knowledge_id,
            event_id=event.id,
            match_evidence={"v": "me1", "cluster_key": None, "match_basis": "legacy_fixture"},
        )
    )
    db.flush()
    return event.id


def register_field_alias(
    db, tenant_id: uuid.UUID, doc_type: str, doc_key: str, field: str
) -> DocumentType:
    """在别名注册表里登记一条 ``(doc_type, doc_key) → field``（模拟 E6.3 收件箱已裁决）。"""

    row = (
        db.execute(
            select(DocumentType).where(
                DocumentType.tenant_id == tenant_id, DocumentType.name == doc_type
            )
        )
        .scalars()
        .first()
    )
    if row is None:
        row = DocumentType(tenant_id=tenant_id, name=doc_type)
        db.add(row)
        db.flush()
    row.field_aliases = {**dict(row.field_aliases or {}), doc_key: field}
    db.flush()
    return row


# ============================================================================
# 指纹 / 指标读取
# ============================================================================


def table_fingerprint(db, table: str) -> dict[str, Any]:
    """行数 + 内容哈希（``to_jsonb`` 全列、按序列化结果排序 ⇒ 与行序无关）。"""

    payloads = [
        json.dumps(row, sort_keys=True, ensure_ascii=False, default=str)
        for row in db.execute(text(f"SELECT to_jsonb(t) AS payload FROM {table} t"))
        .scalars()
        .all()
    ]
    payloads.sort()
    return {
        "rows": len(payloads),
        "sha256": hashlib.sha256("\n".join(payloads).encode("utf-8")).hexdigest(),
    }


def surface(db) -> dict[str, dict[str, Any]]:
    """9 张生效面表的指纹（``shadow`` 零副作用的机械判据）。"""

    return {table: table_fingerprint(db, table) for table in EFFECTIVE_SURFACE_TABLES}


def metric_events(
    db,
    tenant_id: uuid.UUID,
    *,
    event_type: str | None = None,
    reason_code: str | None = None,
) -> list[dict[str, Any]]:
    """读指标事件（只读；按写入顺序）。"""

    sql = "SELECT event_type, reason_code, counts, refs FROM refactor_metric_events WHERE tenant_id = :tenant"
    params: dict[str, Any] = {"tenant": str(tenant_id)}
    if event_type is not None:
        sql += " AND event_type = :event_type"
        params["event_type"] = event_type
    if reason_code is not None:
        sql += " AND reason_code = :reason_code"
        params["reason_code"] = reason_code
    sql += " ORDER BY created_at ASC, id ASC"
    return [
        {
            "event_type": row[0],
            "reason_code": row[1],
            "counts": dict(row[2] or {}),
            "refs": dict(row[3] or {}),
        }
        for row in db.execute(text(sql), params).all()
    ]


def evaluation_of(row: CorrectionKnowledge) -> dict[str, Any]:
    return dict(row.evaluation or {})


def gate_of(row: CorrectionKnowledge, gate_id: str) -> dict[str, Any]:
    return dict((row.evaluation or {}).get("gates", {}).get(gate_id, {}))


__all__ = [
    "APP_DIR",
    "CORRECTION_KNOWLEDGE_TABLES",
    "EFFECTIVE_SURFACE_TABLES",
    "LLMError",
    "REPO_ROOT",
    "StubLLM",
    "add_drifted_member",
    "add_second_knowledge",
    "attach_event",
    "evaluation_of",
    "evaluator",
    "exploding_llm",
    "flags",
    "force_status",
    "gate_of",
    "knowledge_rows",
    "make_events",
    "make_published_version",
    "make_tenant",
    "make_user",
    "memberships",
    "metric_events",
    "promotion",
    "register_field_alias",
    "response_payload",
    "seed_knowledge",
    "spec",
    "surface",
    "table_fingerprint",
]
