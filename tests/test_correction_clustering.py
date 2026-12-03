# -*- coding: utf-8 -*-
"""Task E7.2：LLM 聚类与知识候选生成（阶段一确定性聚类 + 阶段二 LLM 泛化）。

覆盖（与计划 §4 的 A–G 组对应）：

- **A 阶段一**：``cluster_key`` 版本化 / 结构化（``applicability``/``before``/``after`` 不改键）、
  NFKC 折叠与 NULL⇒``*``、同指纹组零 LLM、已归属事件不进 plan、**只读**、
  **触顶＝延后（最旧优先 + ``windowed``）而 ``incomplete_reasons == ()``**、空 backlog 原因码；
- **B 契约**：``extra="forbid"`` 无代码落点、6 类闭集、applicability 同源、
  **组覆盖漏/多/重复三码**、越簇 event_id / 未知 target 拒收、**代码形状双向反证**、
  单行约束、**绝不判 ``before``/``after``**；
- **C 写入**：候选行 + 归属行、一簇两类、**人工事实逐字不变**、复发递增而 statement 冻结、
  exceptions 幂等并集、同桶重跑幂等、``rule_set_id`` 仅无歧义时写、成员身份冻结、
  ``retire`` 是人工否决；
- **D 降级**：LLM 异常/输出非法 ⇒ 零写入且**下轮自然重试**、DB 失败**只回滚该簇**、
  **没有任何事件被 UPDATE/DELETE**、失败可观测（指标 + run summary）；
- **E 模式**：``off`` 静默、**``shadow`` 只写候选行而生效面表行数与内容哈希逐字不变**、
  Kill Switch fail-closed、**AST 守卫：新模块不 import 任何生效写函数**；
- **F 必办件**：ORM 守卫（事件不可变 + 状态机 + 成员身份 + 思维链拒收且**复用同一实现**）、
  ``subject_ref`` 索引顺延 E7.3 且确实不存在、写者/状态生产者登记双向；
- **G 契约/兼容**：提示词键注册与不并入编译器键、快照无正文、冻结计数、
  **无新迁移模块**、LLM 参数与错误码同口径、**零业务词表（AST + 植入探针反证）**、跨租户隔离；
- **CLI**：默认 dry-run、非 ``_test`` 库须显式授权、拒绝 ``DB_RESET_ON_STARTUP``、密码脱敏。

**LLM 一律被打桩**：本文件没有任何真实模型调用；"零调用"用**抛错桩**反证
（桩抛错却没被调用 ⇒ 该路径确实没碰 LLM）。

运行：需 Postgres（``TEST_DATABASE_URL`` 指向 ``*_test`` 库）：
``pytest tests/test_correction_clustering.py``
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import sys
import time
import uuid
from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError

# 安全闸门：必须早于任何 app.* 导入（独立脚本入口若没有映射 TEST_DATABASE_URL，
# Settings 会回落到 backend/.env 的 PG_DB —— 开发库 doc_review，历史事故）。
_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.normpath(os.path.join(_TEST_DIR, "..", "backend"))
_REPO_ROOT = Path(_BACKEND_DIR).parent
for _candidate in (_TEST_DIR, _BACKEND_DIR):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

from db_safety import bind_test_database  # noqa: E402

bind_test_database()

from app.database import engine  # noqa: E402
from app.models import (  # noqa: E402
    CorrectionEvent,
    CorrectionKnowledge,
    CorrectionKnowledgeEvent,
    SystemSetting,
    Tenant,
)
from app.models import correction_knowledge as ck  # noqa: E402
from app.models import correction_knowledge_guards as guards  # noqa: E402
from app.models import rule_lifecycle_guards as lifecycle_guards  # noqa: E402
from app.services import correction_clusterer as clusterer  # noqa: E402
from app.services import correction_ledger as ledger  # noqa: E402
from app.services import knowledge_candidate_service as service  # noqa: E402
from app.services import refactor_metrics  # noqa: E402
from app.services.rule_compiler_stages import COMPILER_PROMPT_KEYS, LLM_ERROR_CODES  # noqa: E402
from app.services.settings_service import MODE_KEYS  # noqa: E402

APP_DIR = Path(_BACKEND_DIR) / "app"

#: 本任务新增的两个模块（零业务词表 / 零生效面写函数的扫描面）。
NEW_MODULES = (
    "services/correction_clusterer.py",
    "services/knowledge_candidate_service.py",
    "models/correction_knowledge_guards.py",
)

#: **生效面写入口**（AST 守卫的禁止导入名）：别名 / 字段绑定 / 规则发布。
FORBIDDEN_EFFECT_WRITES = frozenset(
    {
        "apply_alias_mutation",
        "undo_alias_mutation",
        "record_bindings",
        "promote_bindings",
        "resolve_binding_conflict",
        "undo_binding_conflict",
        "publish_version",
        "publish_run",
        "mark_ready_to_publish",
        "evaluate_publish_gate",
    }
)

#: ``shadow`` 档必须逐字不变的**生效面**表（行数 + 内容哈希）。
EFFECTIVE_SURFACE_TABLES = (
    "rules",
    "field_bindings",
    "rule_set_versions",
    "rule_set_version_items",
    "review_results",
    "document_types",  # 别名注册表（document_types.aliases / field_aliases）
    "ontology_candidates",
    "rule_findings",  # 人工队列（E6.1 收件箱的宿主）
    "finding_resolutions",
)


# ============================================================================
# 建行 / 桩 helper
# ============================================================================


def _spec(**overrides):
    """一条修正事件的默认规格（同一结构桶：scope/field/doc_type/check_category）。"""

    payload = {
        "scope": "rule_edit",
        "field": "tolerance",
        "doc_type": "增值税发票",
        "check_category": "信息准确性",
        "before": "0.01",
        "after": "0.02",
    }
    payload.update(overrides)
    return payload


def _make_events(db, tenant_id, specs) -> list[str]:
    """按顺序记账并返回事件 id（事件时间**严格递增** ⇒ 最旧优先可确定性断言）。"""

    ids: list[str] = []
    for index, spec in enumerate(specs):
        ledger.record_correction(db, tenant_id, **spec)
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


def _events(db, tenant_id) -> list[CorrectionEvent]:
    return list(
        db.execute(
            select(CorrectionEvent)
            .where(CorrectionEvent.tenant_id == tenant_id)
            .order_by(CorrectionEvent.occurred_at.asc(), CorrectionEvent.id.asc())
        )
        .scalars()
        .all()
    )


def _unassigned_ids(db, tenant_id) -> list[str]:
    assigned = select(CorrectionKnowledgeEvent.event_id).where(
        CorrectionKnowledgeEvent.tenant_id == tenant_id
    )
    return [
        str(row)
        for row in db.execute(
            select(CorrectionEvent.id)
            .where(
                CorrectionEvent.tenant_id == tenant_id,
                CorrectionEvent.id.notin_(assigned),
            )
            .order_by(CorrectionEvent.occurred_at.asc())
        )
        .scalars()
        .all()
    ]


def _knowledge_rows(db, tenant_id) -> list[CorrectionKnowledge]:
    return list(
        db.execute(
            select(CorrectionKnowledge)
            .where(CorrectionKnowledge.tenant_id == tenant_id)
            .order_by(CorrectionKnowledge.created_at.asc())
        )
        .scalars()
        .all()
    )


def _memberships(db, tenant_id) -> list[CorrectionKnowledgeEvent]:
    return list(
        db.execute(
            select(CorrectionKnowledgeEvent).where(
                CorrectionKnowledgeEvent.tenant_id == tenant_id
            )
        )
        .scalars()
        .all()
    )


def _table_fingerprint(db, table: str) -> dict:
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


def _surface(db) -> dict[str, dict]:
    return {table: _table_fingerprint(db, table) for table in EFFECTIVE_SURFACE_TABLES}


def _flags(mode: str, *, kill: bool = False) -> dict:
    """快照（mapping 形态，与 ``flags_payload`` 的产物同形）。"""

    return {"effective": {clusterer.KNOWLEDGE_MODE_KEY: mode}, "kill_switch": kill}


class _ObjectFlags:
    """``PipelineFlagsSnapshot`` 一类的对象形态（只实现读面）。"""

    def __init__(self, mode: str, *, kill: bool = False) -> None:
        self.kill_switch = kill
        self._mode = mode

    def effective(self, key: str) -> str:
        return self._mode if key == clusterer.KNOWLEDGE_MODE_KEY else "off"


class _StubLLM:
    """LLM 桩：可返回固定载荷 / 按 messages 计算 / 抛错（**绝无真实调用**）。"""

    def __init__(self, responder=None, *, error: Exception | None = None, model="stub-cluster"):
        self.responder = responder
        self.error = error
        self.model = model
        self.calls: list[dict] = []

    def chat_json(self, messages=None, **kwargs):
        self.calls.append({"messages": messages, "kwargs": kwargs})
        if self.error is not None:
            raise self.error
        if callable(self.responder):
            return self.responder(messages)
        return self.responder


def _exploding_llm() -> _StubLLM:
    """一旦被调用即失败（用于反证"零调用"）。"""

    return _StubLLM(lambda messages: (_ for _ in ()).throw(AssertionError("LLM 不应被调用")))


def _class_payload(group_ids, **overrides) -> dict:
    payload = {
        "group_ids": list(group_ids),
        "knowledge_kind": "rule_correction_example",
        "applicability": "this_rule",
        "statement": "同一规则下容差口径按人工最新声明执行",
        "object": "容差口径",
        "exceptions": [],
        "evidence_event_ids": [],
        "target_knowledge_id": None,
    }
    payload.update(overrides)
    return payload


def _cover(groups, **overrides) -> dict:
    return {"classes": [_class_payload(groups, **overrides)]}


def _plan_of(db, tenant_id, **kwargs):
    return clusterer.plan_clusters(db, tenant_id, **kwargs)


# ============================================================================
# A 组：阶段一（确定性聚类，零 LLM）
# ============================================================================


def test_a1_cluster_key_is_versioned_and_structural() -> None:
    """桶键结构化且版本化：``cl1|<scope>|<field>|<doc_type|*>|<check_category|*>``。"""

    key = clusterer.cluster_key_for(
        scope="rule_edit",
        field="tolerance",
        doc_type="增值税发票",
        check_category="信息准确性",
    )
    assert key == "cl1|rule_edit|tolerance|增值税发票|信息准确性"
    assert key.startswith(f"{clusterer.CLUSTER_KEY_VERSION}|")


def test_a2_cluster_key_ignores_applicability_and_values(db, default_tenant_id):
    """``applicability`` / ``before`` / ``after`` **绝不进桶键**（否则 LLM 无从生成 applicability）。"""

    _make_events(
        db,
        default_tenant_id,
        [
            _spec(applicability="this_rule", before="0.01", after="0.02"),
            _spec(applicability=None, before="0.01", after="0.05"),
            _spec(applicability="tenant", before="10", after="20"),
        ],
    )
    plan = _plan_of(db, default_tenant_id)
    assert len(plan.clusters) == 1
    assert len(plan.clusters[0].groups) == 3  # 三个**指纹组**（值不同）但**一个桶**
    assert {member.applicability for member in plan.clusters[0].members} == {
        "this_rule",
        None,
        "tenant",
    }


def test_a3_cluster_key_changes_with_check_category_and_doc_type() -> None:
    base = dict(scope="rule_edit", field="tolerance", doc_type="增值税发票", check_category="信息准确性")
    other_category = dict(base, check_category="基础判断")
    other_doc = dict(base, doc_type="采购合同")
    assert clusterer.cluster_key_for(**base) != clusterer.cluster_key_for(**other_category)
    assert clusterer.cluster_key_for(**base) != clusterer.cluster_key_for(**other_doc)
    key = clusterer.cluster_key_for(**base)
    assert clusterer.cluster_key_for(**dict(base, check_category="基础判断")) == (
        clusterer.cluster_key_for(**other_category)
    )
    assert key not in (
        clusterer.cluster_key_for(**other_category),
        clusterer.cluster_key_for(**other_doc),
    )


def test_a4_cluster_key_normalizes_and_null_is_star() -> None:
    """NFKC + 折叠空白（不 casefold）；NULL / 空串 ⇒ ``*``。"""

    padded = clusterer.cluster_key_for(
        scope=" rule_edit ", field="tolerance", doc_type=" 增值税发票 ", check_category="信息准确性"
    )
    plain = clusterer.cluster_key_for(
        scope="rule_edit", field="tolerance", doc_type="增值税发票", check_category="信息准确性"
    )
    assert padded == plain
    null_key = clusterer.cluster_key_for(scope="rule_edit", field="tolerance")
    assert null_key == "cl1|rule_edit|tolerance|*|*"
    empty_key = clusterer.cluster_key_for(
        scope="rule_edit", field="tolerance", doc_type="", check_category="   "
    )
    assert empty_key == null_key


def test_a5_cluster_key_length_bounded_and_deterministic() -> None:
    """超长键退化为版本化摘要键（仍 ≤ 64 字符、仍确定性、长键之间不撞）。"""

    long_a = clusterer.cluster_key_for(scope="rule_edit", field="x" * 200)
    long_b = clusterer.cluster_key_for(scope="rule_edit", field="y" * 200)
    assert len(long_a) <= clusterer.MAX_CLUSTER_KEY_CHARS
    assert long_a == clusterer.cluster_key_for(scope="rule_edit", field="x" * 200)
    assert long_a != long_b
    assert long_a.startswith(f"{clusterer.CLUSTER_KEY_VERSION}|")


def test_a6_same_fingerprint_group_is_one_group_and_needs_no_llm(
    db, default_tenant_id, monkeypatch
):
    """同指纹 = 确定性同类（同一 group）；阶段一**零 LLM**（连 LLM 客户端都不碰）。"""

    def forbidden(*args, **kwargs):  # pragma: no cover - 命中即失败
        raise AssertionError("阶段一不得触碰 LLM")

    monkeypatch.setattr("app.llm_client.get_llm_client", forbidden)
    monkeypatch.setattr(service, "_call_model", forbidden)
    ids = _make_events(
        db,
        default_tenant_id,
        [
            _spec(before="0.01", after="0.02"),
            _spec(before="0.01", after="0.02"),
            _spec(before="0.01", after="0.05"),
        ],
    )
    plan = _plan_of(db, default_tenant_id)
    assert len(plan.clusters) == 1
    cluster = plan.clusters[0]
    assert [group.member_count for group in cluster.groups] == [2, 1]
    assert cluster.groups[0].members[0].event_id == ids[0]
    assert cluster.groups[1].members[0].event_id == ids[2]
    # 阶段一没有 LLM 参数、也不需要客户端：即便把客户端与调用点都换成抛错桩，plan 照常
    assert plan.incomplete_reasons == ()
    assert plan.events_unassigned == 3


def test_a7_applicability_is_member_fact_not_bucket_key(db, default_tenant_id):
    """人已声明 / 未声明的 applicability 落**同一个桶**（它是成员事实，不是键）。"""

    _make_events(
        db,
        default_tenant_id,
        [
            _spec(applicability="this_rule"),
            _spec(applicability=None),
        ],
    )
    plan = _plan_of(db, default_tenant_id)
    assert len(plan.clusters) == 1
    members = plan.clusters[0].members
    assert {member.applicability for member in members} == {"this_rule", None}


def test_a8_assigned_events_are_excluded_from_plan(db, default_tenant_id):
    """已归属事件不进 plan（``NOT EXISTS`` 归属行）⇒ 泛化失败/成功都幂等。"""

    ids = _make_events(db, default_tenant_id, [_spec(), _spec(before="0.03", after="0.04")])
    plan = _plan_of(db, default_tenant_id)
    assert {member.event_id for member in plan.clusters[0].members} == set(ids)

    row = CorrectionKnowledge(tenant_id=default_tenant_id, status="candidate")
    db.add(row)
    db.flush()
    db.add(
        CorrectionKnowledgeEvent(
            tenant_id=default_tenant_id, knowledge_id=row.id, event_id=uuid.UUID(ids[0])
        )
    )
    db.commit()

    plan = _plan_of(db, default_tenant_id)
    assert {member.event_id for member in plan.clusters[0].members} == {ids[1]}
    assert plan.events_unassigned == 1


def test_a9_plan_is_read_only(db, default_tenant_id):
    """不变量 ①：跑 plan 前后**三张表**行数与内容哈希逐字不变。"""

    _make_events(db, default_tenant_id, [_spec(), _spec(before="0.03", after="0.04")])
    before = {
        table: _table_fingerprint(db, table)
        for table in ("correction_events", "correction_knowledge", "correction_knowledge_events")
    }
    plan = _plan_of(db, default_tenant_id)
    assert plan.events_unassigned == 2
    after = {
        table: _table_fingerprint(db, table)
        for table in ("correction_events", "correction_knowledge", "correction_knowledge_events")
    }
    assert before == after


def test_a10_window_cap_defers_oldest_first_and_converges(db, default_tenant_id):
    """不变量 ③④：桶度超限 ⇒ 最旧优先窗口 + ``windowed``；写入后重跑只剩剩余。"""

    ids = _make_events(
        db,
        default_tenant_id,
        [
            _spec(),
            _spec(),
            _spec(),
        ],
    )
    plan = _plan_of(db, default_tenant_id, max_members=2)
    cluster = plan.clusters[0]
    assert cluster.windowed is True
    assert cluster.deferred_members == 1
    assert [member.event_id for member in cluster.members] == ids[:2]
    assert clusterer.REASON_CLUSTERS_WINDOWED in plan.reason_codes
    assert plan.incomplete_reasons == ()

    llm = _StubLLM(_cover(["g01"]))
    report = service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=llm,
        flags_snapshot=_flags("shadow"),
        max_members=2,
    )
    assert report.memberships_created == 2
    assert _unassigned_ids(db, default_tenant_id) == [ids[2]]

    second = _plan_of(db, default_tenant_id, max_members=2)
    assert len(second.clusters) == 1
    assert second.clusters[0].windowed is False
    assert [member.event_id for member in second.clusters[0].members] == [ids[2]]
    assert second.incomplete_reasons == ()


def test_a11_cluster_cap_defers_without_incomplete(db, default_tenant_id):
    """桶数超限 ⇒ ``deferred_clusters``（延后）而 ``incomplete_reasons == ()``。"""

    _make_events(
        db,
        default_tenant_id,
        [
            _spec(field="tolerance"),
            _spec(field="scenario"),
            _spec(field="rule_text"),
        ],
    )
    plan = _plan_of(db, default_tenant_id, max_clusters=2)
    assert len(plan.clusters) == 2
    assert plan.deferred_clusters == 1
    assert plan.deferred_members == 1
    assert clusterer.REASON_CLUSTERS_DEFERRED in plan.reason_codes
    assert plan.incomplete_reasons == ()
    assert plan.incomplete is False


def test_a12_empty_backlog_reason_code(db, default_tenant_id):
    plan = _plan_of(db, default_tenant_id)
    assert plan.clusters == ()
    assert plan.events_unassigned == 0
    assert plan.incomplete_reasons == ()
    assert plan.reason_codes == (clusterer.REASON_NO_UNCLUSTERED_EVENTS,)


def test_a13_missing_fingerprint_is_incomplete(db, default_tenant_id):
    """真缺陷（没有语义指纹）才进 ``incomplete_reasons`` —— 触顶绝不进。"""

    db.execute(
        text(
            "INSERT INTO correction_events "
            "(id, tenant_id, scope, field, before, after, semantic_fingerprint, event_fingerprint) "
            "VALUES (:id, :tenant_id, 'rule_edit', 'tolerance', 'a', 'b', '', :event)"
        ),
        {"id": str(uuid.uuid4()), "tenant_id": str(default_tenant_id), "event": "e" * 40},
    )
    db.commit()
    plan = _plan_of(db, default_tenant_id)
    assert plan.clusters == ()
    assert len(plan.unreadable_event_ids) == 1
    assert plan.incomplete_reasons == (clusterer.INCOMPLETE_REASON_MISSING_FINGERPRINT,)
    assert plan.incomplete is True


def test_a17_deferred_members_excludes_unreadable_events(db, default_tenant_id):
    """``deferred_members`` 只数**下一轮真的会重试**的事件；无指纹事件进 incomplete。"""

    ids = _make_events(db, default_tenant_id, [_spec(), _spec(before="0.03", after="0.04")])
    db.execute(
        text(
            "INSERT INTO correction_events "
            "(id, tenant_id, scope, field, before, after, semantic_fingerprint, event_fingerprint) "
            "VALUES (:id, :tenant_id, 'rule_edit', 'tolerance', 'a', 'b', '', :event)"
        ),
        {"id": str(uuid.uuid4()), "tenant_id": str(default_tenant_id), "event": "e" * 40},
    )
    db.commit()
    plan = _plan_of(db, default_tenant_id)
    assert plan.events_unassigned == 3
    assert plan.members_included == 2
    assert len(plan.unreadable_event_ids) == 1
    assert plan.deferred_members == 0  # 不可重试的事件**不算延后**
    assert plan.incomplete_reasons == (clusterer.INCOMPLETE_REASON_MISSING_FINGERPRINT,)
    assert {member.event_id for member in plan.clusters[0].members} == set(ids)


def test_a14_scan_truncation_is_deferral_not_incomplete(db, default_tenant_id):
    _make_events(db, default_tenant_id, [_spec(), _spec(), _spec()])
    plan = _plan_of(db, default_tenant_id, max_clusters=1, max_members=1)
    assert plan.events_scanned == 1
    assert plan.events_unassigned == 3
    assert plan.deferred_members == 2
    assert clusterer.REASON_EVENTS_SCAN_TRUNCATED in plan.reason_codes
    assert plan.incomplete_reasons == ()


@pytest.mark.parametrize(
    "snapshot,expected",
    [
        (None, "off"),
        ({}, "off"),
        ({"effective": {}}, "off"),
        ({"effective": {clusterer.KNOWLEDGE_MODE_KEY: "off"}}, "off"),
        ({"effective": {clusterer.KNOWLEDGE_MODE_KEY: "shadow"}}, "shadow"),
        ({"effective": {clusterer.KNOWLEDGE_MODE_KEY: "on"}}, "live"),
        ({"effective": {clusterer.KNOWLEDGE_MODE_KEY: "canary"}}, "live"),
        ({"effective": {clusterer.KNOWLEDGE_MODE_KEY: "bogus"}}, "off"),
        ({"effective": {clusterer.KNOWLEDGE_MODE_KEY: "on"}, "kill_switch": True}, "off"),
    ],
)
def test_a15_mode_resolution_fail_closed(snapshot, expected) -> None:
    assert clusterer.resolve_knowledge_mode(snapshot) == expected


def test_a16_mode_resolution_accepts_snapshot_object() -> None:
    """只读快照对象（``PipelineFlagsSnapshot`` 形态）同样可解析。"""

    assert clusterer.resolve_knowledge_mode(_ObjectFlags("shadow")) == "shadow"
    assert clusterer.resolve_knowledge_mode(_ObjectFlags("on")) == "live"
    assert clusterer.resolve_knowledge_mode(_ObjectFlags("on", kill=True)) == "off"
    assert clusterer.resolve_knowledge_mode(_ObjectFlags("off")) == "off"


# ============================================================================
# B 组：LLM 契约
# ============================================================================


def test_b1_response_model_has_no_code_slot() -> None:
    """结构上无处安放代码：字段闭集 + ``extra="forbid"``。"""

    fields = set(service.KnowledgeClassSpec.model_fields)
    assert fields == {
        "group_ids",
        "knowledge_kind",
        "applicability",
        "statement",
        "object",
        "exceptions",
        "evidence_event_ids",
        "target_knowledge_id",
    }
    assert not fields & {
        "code",
        "script",
        "python",
        "branch",
        "expression",
        "handler",
        "function",
    }
    assert service.KnowledgeClassSpec.model_config["extra"] == "forbid"
    assert service.ClusterClassificationResponse.model_config["extra"] == "forbid"
    with pytest.raises(ValidationError):
        service.ClusterClassificationResponse.model_validate(
            {"classes": [], "code": "def f(): pass"}
        )


def test_b2_extra_key_rejects_cluster_with_zero_writes(db, default_tenant_id):
    ids = _make_events(db, default_tenant_id, [_spec()])
    payload = _cover(["g01"])
    payload["classes"][0]["script"] = "import os"
    llm = _StubLLM(payload)
    report = service.run_clustering(
        db, default_tenant_id, apply=True, llm=llm, flags_snapshot=_flags("shadow")
    )
    assert report.clusters_failed == 1
    assert service.REASON_LLM_OUTPUT_INVALID in report.reason_codes
    assert _knowledge_rows(db, default_tenant_id) == []
    assert _memberships(db, default_tenant_id) == []
    assert _unassigned_ids(db, default_tenant_id) == ids


def test_b3_knowledge_kind_closed_set(db, default_tenant_id):
    """6 类闭集（``python_branch`` 拒收）；字面量真源在 ``models.correction_knowledge``。"""

    assert ck.KNOWLEDGE_KINDS == (
        "ontology_alias",
        "field_binding",
        "parser_instruction_data",
        "evidence_query_pattern",
        "rule_correction_example",
        "judge_precedent",
    )
    _make_events(db, default_tenant_id, [_spec()])
    plan = _plan_of(db, default_tenant_id)
    cluster = plan.clusters[0]
    for kind in ck.KNOWLEDGE_KINDS:
        response = service.ClusterClassificationResponse.model_validate(
            _cover(["g01"], knowledge_kind=kind)
        )
        assert service.validate_classification(cluster, response) == ()
    bad = service.ClusterClassificationResponse.model_validate(
        _cover(["g01"], knowledge_kind="python_branch")
    )
    assert service.validate_classification(cluster, bad) == (
        service.REASON_LLM_OUTPUT_INVALID,
    )


def test_b4_applicability_same_source(db, default_tenant_id):
    _make_events(db, default_tenant_id, [_spec()])
    cluster = _plan_of(db, default_tenant_id).clusters[0]
    for value in ck.CORRECTION_APPLICABILITY_VALUES:
        response = service.ClusterClassificationResponse.model_validate(
            _cover(["g01"], applicability=value)
        )
        assert service.validate_classification(cluster, response) == ()
    assert ck.CORRECTION_APPLICABILITY_VALUES is service.CORRECTION_APPLICABILITY_VALUES
    bad = service.ClusterClassificationResponse.model_validate(
        _cover(["g01"], applicability="everywhere")
    )
    assert service.validate_classification(cluster, bad) == (
        service.REASON_LLM_OUTPUT_INVALID,
    )


def test_b5_group_coverage_missing_duplicated_unknown(db, default_tenant_id):
    """组覆盖强制：**每个指纹组恰好放进一个类**（漏/多/重复各有原因码）。"""

    _make_events(
        db,
        default_tenant_id,
        [_spec(before="0.01", after="0.02"), _spec(before="0.01", after="0.05")],
    )
    cluster = _plan_of(db, default_tenant_id).clusters[0]
    assert cluster.group_ids == ("g01", "g02")

    ok = service.ClusterClassificationResponse.model_validate(_cover(["g01", "g02"]))
    assert service.validate_classification(cluster, ok) == ()

    missing = service.ClusterClassificationResponse.model_validate(_cover(["g01"]))
    assert service.validate_classification(cluster, missing) == (
        service.REASON_GROUP_UNCOVERED,
    )

    duplicated = service.ClusterClassificationResponse.model_validate(
        {
            "classes": [
                _class_payload(["g01", "g02"]),
                _class_payload(["g02"]),
            ]
        }
    )
    assert service.validate_classification(cluster, duplicated) == (
        service.REASON_GROUP_DUPLICATED,
    )

    unknown = service.ClusterClassificationResponse.model_validate(_cover(["g01", "g02", "g09"]))
    assert service.validate_classification(cluster, unknown) == (
        service.REASON_GROUP_UNKNOWN,
    )


def test_b6_out_of_cluster_event_and_unknown_target_rejected(db, default_tenant_id):
    ids = _make_events(db, default_tenant_id, [_spec()])
    cluster = _plan_of(db, default_tenant_id).clusters[0]

    foreign = service.ClusterClassificationResponse.model_validate(
        _cover(["g01"], evidence_event_ids=[str(uuid.uuid4())])
    )
    assert service.validate_classification(cluster, foreign) == (service.REASON_EVENT_UNKNOWN,)

    in_cluster = service.ClusterClassificationResponse.model_validate(
        _cover(["g01"], evidence_event_ids=ids)
    )
    assert service.validate_classification(cluster, in_cluster) == ()

    unknown_target = service.ClusterClassificationResponse.model_validate(
        _cover(["g01"], target_knowledge_id=str(uuid.uuid4()))
    )
    assert service.validate_classification(cluster, unknown_target) == (
        service.REASON_TARGET_UNKNOWN,
    )


@pytest.mark.parametrize(
    "text,expected",
    [
        ("def f():\n    pass", "FunctionDef"),
        ("x = 1", "Assign"),
        ("import os", "Import"),
        ("if x: y", "If"),
        ("for i in y: pass", "For"),
        ("lambda x: x", "Lambda"),
        ("raise ValueError('x')", "Raise"),
        ("x: int = 1", "AnnAssign"),  # 真赋值（value 非空）⇒ 拒
        ("容差从 0.01 改为 0.02 时按新口径判定", None),
        ("pass", None),
        ("不通过", None),
        ("字段: 值", None),  # 只有注解、无赋值（value is None）⇒ 放行
        ("x: int", None),
        ("", None),
    ],
)
def test_b7_code_shape_detection_is_bidirectional(text, expected) -> None:
    """**不许生成代码**：AST 节点种类判定（绝不用关键词表）+ 双向反证。"""

    assert service.detect_code_shape(text) == expected


def test_b8_single_line_constraint(db, default_tenant_id):
    """``statement`` / ``object`` / ``exceptions[].summary`` 拒收 ``\\n`` / ``\\r``。"""

    _make_events(db, default_tenant_id, [_spec()])
    cluster = _plan_of(db, default_tenant_id).clusters[0]

    for overrides in (
        {"statement": "第一行\n第二行"},
        {"statement": "第一行\r第二行"},
        {"object": "a\nb"},
        {"exceptions": [{"kind": "exception", "summary": "a\nb"}]},
        {"exceptions": [{"kind": "exception", "summary": "   "}]},
    ):
        response = service.ClusterClassificationResponse.model_validate(
            _cover(["g01"], **overrides)
        )
        assert service.validate_classification(cluster, response) == (
            service.REASON_LLM_OUTPUT_INVALID,
        ), overrides


def test_b9_code_in_prose_rejects_but_human_values_survive(db, default_tenant_id):
    """代码形状只在 **LLM 新写的散文** 上判；``before``/``after`` **逐字保留**、绝不判。"""

    ids = _make_events(
        db,
        default_tenant_id,
        [_spec(before="x = 1", after="import os")],
    )
    cluster = _plan_of(db, default_tenant_id).clusters[0]

    rejected = service.ClusterClassificationResponse.model_validate(
        _cover(["g01"], statement="x = 1")
    )
    assert service.validate_classification(cluster, rejected) == (
        service.REASON_CODE_REJECTED,
    )

    accepted = service.ClusterClassificationResponse.model_validate(
        _cover(["g01"], statement="该字段的人工口径按最新声明执行")
    )
    assert service.validate_classification(cluster, accepted) == ()
    report = service.run_clustering(
        db, default_tenant_id, apply=True, llm=_StubLLM(accepted.model_dump()), flags_snapshot=_flags("shadow")
    )
    assert report.knowledge_created == 1
    event = _events(db, default_tenant_id)[0]
    assert (event.before, event.after) == ("x = 1", "import os")
    assert str(event.id) == ids[0]


def test_b11_coverage_violation_zero_writes(db, default_tenant_id):
    """组覆盖不全是**整簇拒收**：零知识行、零归属行、事件仍未被归属。"""

    _make_events(
        db,
        default_tenant_id,
        [_spec(before="0.01", after="0.02"), _spec(before="0.01", after="0.05")],
    )
    report = service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(_cover(["g01"])),  # 漏 g02
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    assert report.clusters_failed == 1
    assert service.REASON_GROUP_UNCOVERED in report.reason_codes
    assert _knowledge_rows(db, default_tenant_id) == []
    assert _memberships(db, default_tenant_id) == []
    assert len(_unassigned_ids(db, default_tenant_id)) == 2


def test_b10_empty_classes_and_empty_group_ids_rejected(db, default_tenant_id):
    _make_events(db, default_tenant_id, [_spec()])
    cluster = _plan_of(db, default_tenant_id).clusters[0]
    empty = service.ClusterClassificationResponse.model_validate({"classes": []})
    assert service.validate_classification(cluster, empty) == (service.REASON_GROUP_UNCOVERED,)
    no_groups = service.ClusterClassificationResponse.model_validate(
        {"classes": [_class_payload([])]}
    )
    assert service.validate_classification(cluster, no_groups) == (
        service.REASON_LLM_OUTPUT_INVALID,
        service.REASON_GROUP_UNCOVERED,
    )


# ============================================================================
# C 组：写入
# ============================================================================


def test_c1_writes_candidate_row_and_membership(db, default_tenant_id):
    ids = _make_events(db, default_tenant_id, [_spec(context="发票容差口径", note="人工口径")])
    llm = _StubLLM(_cover(["g01"]))
    report = service.run_clustering(
        db, default_tenant_id, apply=True, llm=llm, flags_snapshot=_flags("shadow")
    )
    assert report.knowledge_created == 1
    assert report.memberships_created == 1
    assert report.llm_calls == 1
    db.commit()

    row = _knowledge_rows(db, default_tenant_id)[0]
    assert row.status == "candidate"
    assert row.knowledge_kind == "rule_correction_example"
    assert row.cluster_key == "cl1|rule_edit|tolerance|增值税发票|信息准确性"
    assert str(row.knowledge_fingerprint).startswith(f"{service.KNOWLEDGE_FINGERPRINT_VERSION}-")
    assert row.semantic_fingerprint == _events(db, default_tenant_id)[0].semantic_fingerprint
    assert row.applicability == "this_rule"
    assert row.doc_type == "增值税发票"
    assert row.source_event_id == uuid.UUID(ids[0])
    assert row.member_count == row.recurrence_count == 1
    # 零写者列（Q6 诚实清单）跑完一轮**仍然是空的**：没有 LLM 判据就没有评测结论
    assert row.evaluation == {}
    assert row.human_rationale is None
    assert row.subject is None and row.predicate is None
    assert row.promoted_at is None and row.promoted_by is None
    assert row.retired_at is None and row.retired_by is None and row.retire_reason is None
    assert row.rule_set_version_id is None and row.rule_revision_id is None
    assert row.created_by is None

    membership = _memberships(db, default_tenant_id)[0]
    assert str(membership.event_id) == ids[0]
    assert membership.knowledge_id == row.id
    assert membership.match_evidence["cluster_key"] == row.cluster_key
    assert membership.match_evidence["group_id"] == "g01"


def test_c2_one_cluster_two_classes_two_rows(db, default_tenant_id):
    _make_events(
        db,
        default_tenant_id,
        [_spec(before="0.01", after="0.02"), _spec(before="0.03", after="0.04")],
    )
    llm = _StubLLM(
        {
            "classes": [
                _class_payload(["g01"], statement="第一类口径"),
                _class_payload(["g02"], statement="第二类口径", knowledge_kind="judge_precedent"),
            ]
        }
    )
    report = service.run_clustering(
        db, default_tenant_id, apply=True, llm=llm, flags_snapshot=_flags("shadow")
    )
    assert report.classes_created == 2
    assert report.knowledge_created == 2
    assert report.memberships_created == 2
    rows = _knowledge_rows(db, default_tenant_id)
    assert {row.statement for row in rows} == {"第一类口径", "第二类口径"}
    assert {row.knowledge_kind for row in rows} == {
        "rule_correction_example",
        "judge_precedent",
    }


def test_c3_human_facts_are_byte_identical(db, default_tenant_id):
    """不变量 ①：聚类前后**事件行内容哈希相同**、没有任何事件被 UPDATE/DELETE。"""

    ids = _make_events(db, default_tenant_id, [_spec(), _spec(before="0.03", after="0.04")])
    before = _table_fingerprint(db, "correction_events")
    report = service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(_cover(["g01", "g02"])),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    after = _table_fingerprint(db, "correction_events")
    assert report.memberships_created == 2
    assert before == after
    assert [str(event.id) for event in _events(db, default_tenant_id)] == ids


def test_c4_recurrence_increments_statement_frozen_exceptions_union(db, default_tenant_id):
    """复发累加到**同一行**：statement 冻结、exceptions 幂等并集、recurrence == member_count。"""

    _make_events(db, default_tenant_id, [_spec()])
    first = service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(
            _cover(["g01"], statement="首次判定", exceptions=[{"kind": "exception", "summary": "A"}])
        ),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    assert first.knowledge_created == 1
    row = _knowledge_rows(db, default_tenant_id)[0]
    row_id = row.id
    assert row.statement == "首次判定"

    _make_events(db, default_tenant_id, [_spec()])
    second = service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(
            _cover(
                ["g01"],
                statement="第二次判定（应被冻结）",
                exceptions=[
                    {"kind": "exception", "summary": "A"},
                    {"kind": "counterexample", "summary": "B"},
                ],
            )
        ),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    assert second.knowledge_updated == 1 and second.knowledge_created == 0
    rows = _knowledge_rows(db, default_tenant_id)
    assert len(rows) == 1 and rows[0].id == row_id
    assert rows[0].statement == "首次判定"
    assert rows[0].exceptions == [
        {"kind": "exception", "summary": "A"},
        {"kind": "counterexample", "summary": "B"},
    ]
    assert rows[0].recurrence_count == rows[0].member_count == 2
    assert len(_memberships(db, default_tenant_id)) == 2

    # 幂等并集：同样的 exceptions 再来一次，不重复追加
    _make_events(db, default_tenant_id, [_spec()])
    service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(
            _cover(
                ["g01"],
                statement="第三次（冻结）",
                exceptions=[
                    {"kind": "exception", "summary": "A"},
                    {"kind": "counterexample", "summary": "B"},
                ],
            )
        ),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    assert _knowledge_rows(db, default_tenant_id)[0].exceptions == [
        {"kind": "exception", "summary": "A"},
        {"kind": "counterexample", "summary": "B"},
    ]


def test_c5_rerun_is_idempotent(db, default_tenant_id):
    """同桶重跑幂等：已归属事件不再进 plan ⇒ 不新建行、不重复归属。"""

    _make_events(db, default_tenant_id, [_spec()])
    llm = _StubLLM(_cover(["g01"]))
    service.run_clustering(
        db, default_tenant_id, apply=True, llm=llm, flags_snapshot=_flags("shadow")
    )
    db.commit()
    before = _table_fingerprint(db, "correction_knowledge")
    second = service.run_clustering(
        db, default_tenant_id, apply=True, llm=llm, flags_snapshot=_flags("shadow")
    )
    db.commit()
    assert second.planned_clusters == 0
    assert second.knowledge_created == 0 and second.memberships_created == 0
    assert _table_fingerprint(db, "correction_knowledge") == before
    assert len(llm.calls) == 1


def test_c6_rule_set_id_only_when_unambiguous(db, default_tenant_id):
    shared = uuid.uuid4()
    _make_events(db, default_tenant_id, [_spec(rule_set_id=shared), _spec(rule_set_id=shared)])
    service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(_cover(["g01"])),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    assert _knowledge_rows(db, default_tenant_id)[0].rule_set_id == shared

    other = uuid.uuid4()
    _make_events(
        db,
        default_tenant_id,
        [_spec(field="scenario", rule_set_id=uuid.uuid4()), _spec(field="scenario", rule_set_id=other)],
    )
    service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(_cover(["g01"])),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    ambiguous = [
        row
        for row in _knowledge_rows(db, default_tenant_id)
        if row.cluster_key.endswith("|scenario|增值税发票|信息准确性")
    ]
    assert len(ambiguous) == 1
    assert ambiguous[0].rule_set_id is None


def test_c7_retire_is_manual_veto_and_candidate_to_active_raises(db, default_tenant_id):
    """``retire`` 是**唯一**写 ``retired_*`` 的入口；``candidate → active`` 被状态机拒绝。"""

    _make_events(db, default_tenant_id, [_spec()])
    service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(_cover(["g01"])),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    row = _knowledge_rows(db, default_tenant_id)[0]

    # candidate → active 抛（跨级）
    row.status = "active"
    with pytest.raises(guards.ImmutableCorrectionEventError):
        db.flush()
    db.rollback()

    row = _knowledge_rows(db, default_tenant_id)[0]
    retired = service.retire_knowledge_candidate(
        db, default_tenant_id, row.id, reason="人工否决：口径不成立"
    )
    db.commit()
    assert retired is not None
    assert retired.status == "retired"
    assert retired.retire_reason == "人工否决：口径不成立"
    assert retired.retired_at is not None
    assert retired.retired_by is None
    assert retired.statement == row.statement  # 否决不改写知识内容

    # 幂等 + 终态不可复活
    again = service.retire_knowledge_candidate(
        db, default_tenant_id, row.id, reason="重复否决"
    )
    assert again.retire_reason == "人工否决：口径不成立"
    retired.status = "captured"
    with pytest.raises(guards.ImmutableCorrectionEventError):
        db.flush()
    db.rollback()


def test_c9_retired_row_is_not_remerged_and_recurrence_creates_new_candidate(
    db, default_tenant_id
):
    """**阻塞回归**：人工否决后同指纹复发 ⇒ 新事件**绝不并进退役行**，而是新建候选行。

    与审查者探针的对照：
    - 修复前：``recurrence=2, status=retired, 行数=1, 未归属=0``（新决定被静默吞掉）；
    - 修复后：旧行仍 ``retired``，**新建第 2 行** ``candidate``（人可再否决/晋升）。
    """

    _make_events(db, default_tenant_id, [_spec()])
    service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(_cover(["g01"])),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    old_row = _knowledge_rows(db, default_tenant_id)[0]
    service.retire_knowledge_candidate(
        db, default_tenant_id, old_row.id, reason="人工否决：口径不成立"
    )
    db.commit()
    assert _knowledge_rows(db, default_tenant_id)[0].status == "retired"

    # 人**再改一次**（同结构桶、同指纹）⇒ 必须被重新泛化出新候选
    new_ids = _make_events(db, default_tenant_id, [_spec()])
    report = service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(_cover(["g01"])),  # LLM 不给 target（隐式归并路径）
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    assert report.knowledge_created == 1
    assert report.memberships_created == 1
    assert _unassigned_ids(db, default_tenant_id) == []

    rows = _knowledge_rows(db, default_tenant_id)
    assert len(rows) == 2
    assert rows[0].id == old_row.id
    assert rows[0].status == "retired"
    assert rows[0].recurrence_count == rows[0].member_count == 1  # 退役行不再被 +1
    fresh = rows[1]
    assert fresh.id != old_row.id
    assert fresh.status == "candidate"
    assert fresh.recurrence_count == fresh.member_count == 1
    assert fresh.knowledge_fingerprint == old_row.knowledge_fingerprint  # 同源，故同指纹
    assert str(fresh.source_event_id) == new_ids[0]
    assert fresh.statement
    memberships = _memberships(db, default_tenant_id)
    assert {membership.knowledge_id for membership in memberships} == {
        old_row.id,
        fresh.id,
    }


def test_c8_retired_target_is_rejected(db, default_tenant_id):
    _make_events(db, default_tenant_id, [_spec()])
    service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(_cover(["g01"])),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    row = _knowledge_rows(db, default_tenant_id)[0]
    service.retire_knowledge_candidate(db, default_tenant_id, row.id, reason="否决")
    db.commit()

    _make_events(db, default_tenant_id, [_spec()])
    report = service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(_cover(["g01"], target_knowledge_id=str(row.id))),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    assert report.clusters_failed == 1
    assert service.REASON_TARGET_RETIRED in report.reason_codes
    assert len(_knowledge_rows(db, default_tenant_id)) == 1
    assert len(_memberships(db, default_tenant_id)) == 1


# ============================================================================
# D 组：降级与失败
# ============================================================================


def test_d1_llm_failure_zero_writes_and_next_round_succeeds(db, default_tenant_id):
    """泛化失败 ⇒ **零写入 + 事件仍未被归属**；下一轮自然重试并成功。"""

    ids = _make_events(db, default_tenant_id, [_spec()])
    before = _table_fingerprint(db, "correction_events")
    failing = _StubLLM(error=RuntimeError("provider down"))
    report = service.run_clustering(
        db, default_tenant_id, apply=True, llm=failing, flags_snapshot=_flags("shadow")
    )
    db.commit()
    assert report.clusters_failed == 1
    assert service.REASON_LLM_UNAVAILABLE in report.reason_codes
    assert _knowledge_rows(db, default_tenant_id) == []
    assert _memberships(db, default_tenant_id) == []
    assert _unassigned_ids(db, default_tenant_id) == ids
    assert _table_fingerprint(db, "correction_events") == before

    retry = service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(_cover(["g01"])),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    assert retry.knowledge_created == 1
    assert retry.memberships_created == 1
    assert _unassigned_ids(db, default_tenant_id) == []


def test_d2_invalid_output_zero_writes(db, default_tenant_id):
    _make_events(db, default_tenant_id, [_spec()])
    bad = _StubLLM({"classes": [{"group_ids": ["g01"]}]})  # 缺必填键
    report = service.run_clustering(
        db, default_tenant_id, apply=True, llm=bad, flags_snapshot=_flags("shadow")
    )
    assert report.clusters_failed == 1
    assert report.llm_calls == 2  # 带错误码重试 1 次后才降级
    assert _knowledge_rows(db, default_tenant_id) == []
    assert _memberships(db, default_tenant_id) == []


def test_d3_db_failure_rolls_back_only_that_cluster(db, default_tenant_id, monkeypatch):
    """写库失败**只回滚该簇**（SAVEPOINT）：其它簇照常、事件逐字不变。"""

    good = _make_events(db, default_tenant_id, [_spec(field="tolerance")])
    bad = _make_events(db, default_tenant_id, [_spec(field="scenario")])
    failing_key = clusterer.cluster_key_for(
        scope="rule_edit",
        field="scenario",
        doc_type="增值税发票",
        check_category="信息准确性",
    )
    original = service._unambiguous_rule_set_id

    def boom(db_, tenant_id, knowledge_id):
        row = db_.get(CorrectionKnowledge, knowledge_id)
        if row is not None and row.cluster_key == failing_key:
            raise RuntimeError("boom")
        return original(db_, tenant_id, knowledge_id)

    monkeypatch.setattr(service, "_unambiguous_rule_set_id", boom)
    report = service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(_cover(["g01"])),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    assert report.clusters_failed == 1
    assert service.REASON_WRITE_FAILED in report.reason_codes
    rows = _knowledge_rows(db, default_tenant_id)
    assert len(rows) == 1 and rows[0].cluster_key.endswith("|tolerance|增值税发票|信息准确性")
    assert _unassigned_ids(db, default_tenant_id) == bad
    assert good and good[0] not in _unassigned_ids(db, default_tenant_id)


def test_d4_cluster_exception_does_not_abort_the_run(db, default_tenant_id, monkeypatch):
    """单簇异常绝不放倒整轮（兜底 try/except）：其它簇照常写入。"""

    _make_events(db, default_tenant_id, [_spec(field="tolerance"), _spec(field="scenario")])
    original = service._persist_cluster

    def boom(db_, tenant_id, cluster, response):
        if cluster.cluster_key.endswith("|scenario|增值税发票|信息准确性"):
            raise RuntimeError("boom")
        return original(db_, tenant_id, cluster, response)

    monkeypatch.setattr(service, "_persist_cluster", boom)
    report = service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(_cover(["g01"])),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    assert report.planned_clusters == 2
    assert report.clusters_failed == 1
    assert report.knowledge_created == 1


def test_d5_no_event_is_updated_or_deleted(db, default_tenant_id):
    """ORM 守卫 + DB 触发器双保险：事件 UPDATE 一律拒、DELETE 仅维护上下文。"""

    ids = _make_events(db, default_tenant_id, [_spec()])
    before = _table_fingerprint(db, "correction_events")

    event = db.get(CorrectionEvent, uuid.UUID(ids[0]))
    assert event is not None
    event.after = "0.99"
    with pytest.raises(guards.ImmutableCorrectionEventError):
        db.flush()
    db.rollback()

    with pytest.raises(DBAPIError):
        db.execute(
            text("UPDATE correction_events SET after = '0.99' WHERE id = :id"),
            {"id": ids[0]},
        )
    db.rollback()

    event = db.get(CorrectionEvent, uuid.UUID(ids[0]))
    db.delete(event)
    with pytest.raises(guards.ImmutableCorrectionEventError):
        db.flush()
    db.rollback()

    assert _table_fingerprint(db, "correction_events") == before


def test_d6_failure_is_observable(db, default_tenant_id):
    """失败**可观测**：run summary 带原因码，且指标事件落库（原因码在指标词表内）。"""

    _make_events(db, default_tenant_id, [_spec()])
    report = service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(error=RuntimeError("down")),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    assert report.as_dict()["clusters_failed"] == 1
    assert set(report.reason_codes) <= set(service.CLUSTER_REASON_CODES)
    rows = db.execute(
        text(
            "SELECT reason_code, counts FROM refactor_metric_events "
            "WHERE tenant_id = :tenant AND event_type = 'knowledge_cluster_summary'"
        ),
        {"tenant": str(default_tenant_id)},
    ).all()
    assert rows, "失败必须留下可观测的指标事件"
    assert rows[0][0] in refactor_metrics.REASON_CODES
    assert rows[0][1]["clusters_failed"] == 1
    failures = db.execute(
        text(
            "SELECT reason_code, counts FROM refactor_metric_events "
            "WHERE tenant_id = :tenant AND event_type = 'knowledge_cluster_failure'"
        ),
        {"tenant": str(default_tenant_id)},
    ).all()
    assert failures, "失败簇必须单独可筛（knowledge_cluster_failure）"
    assert failures[0][1]["clusters_failed"] == 1


def test_d7_llm_client_unavailable_degrades(db, default_tenant_id, monkeypatch):
    """客户端建不起来（无凭据等）同样降级为 ``llm_unavailable``，零写入。"""

    _make_events(db, default_tenant_id, [_spec()])

    def broken():
        raise ValueError("LLM API key 未配置")

    monkeypatch.setattr("app.llm_client.get_llm_client", broken)
    report = service.run_clustering(
        db, default_tenant_id, apply=True, llm=None, flags_snapshot=_flags("shadow")
    )
    assert report.clusters_failed == 1
    assert service.REASON_LLM_UNAVAILABLE in report.reason_codes
    assert _knowledge_rows(db, default_tenant_id) == []


# ============================================================================
# E 组：模式与影子
# ============================================================================


def test_e1_off_is_silent(db, default_tenant_id):
    """``off`` ⇒ 零调用零写入（连阶段一都不跑）。"""

    _make_events(db, default_tenant_id, [_spec()])
    llm = _exploding_llm()
    report = service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=llm,
        flags_snapshot=_flags("off"),
    )
    assert report.mode == "off"
    assert report.applied is False
    assert report.reason_codes == (service.REASON_MODE_OFF,)
    assert llm.calls == []
    assert _knowledge_rows(db, default_tenant_id) == []
    assert _memberships(db, default_tenant_id) == []


def test_e2_kill_switch_fail_closed(db, default_tenant_id):
    _make_events(db, default_tenant_id, [_spec()])
    llm = _exploding_llm()
    report = service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=llm,
        flags_snapshot=_flags("on", kill=True),
    )
    assert report.mode == "off" and llm.calls == []


def test_e3_shadow_writes_only_candidates_and_touches_no_effective_surface(
    db, default_tenant_id
):
    """``shadow`` 的零副作用是**机械可测**的：生效面表行数与内容哈希逐字不变。"""

    _make_events(db, default_tenant_id, [_spec()])
    before = _surface(db)
    report = service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(_cover(["g01"])),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    assert report.mode == "shadow"
    assert report.knowledge_created == 1  # 影子数据确实写了（断言不空转）
    assert len(_knowledge_rows(db, default_tenant_id)) == 1
    assert _knowledge_rows(db, default_tenant_id)[0].status == "candidate"
    assert _surface(db) == before
    for table in EFFECTIVE_SURFACE_TABLES:
        assert _table_fingerprint(db, table) == before[table]


def test_e4_new_modules_do_not_import_effective_write_entrypoints() -> None:
    """AST 守卫：两个新模块**不 import 任何生效写函数**（植入探针反证非空转）。"""

    for relative in NEW_MODULES:
        source = (APP_DIR / relative).read_text(encoding="utf-8")
        imported: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[-1] for alias in node.names)
        assert not imported & FORBIDDEN_EFFECT_WRITES, (relative, imported & FORBIDDEN_EFFECT_WRITES)

    probe = (
        "from app.services.ontology_resolver import apply_alias_mutation\n"
        "def f():\n"
        "    return apply_alias_mutation\n"
    )
    imported: set[str] = set()
    for node in ast.walk(ast.parse(probe)):
        if isinstance(node, ast.ImportFrom):
            imported.update(alias.name for alias in node.names)
    assert imported & FORBIDDEN_EFFECT_WRITES


# ============================================================================
# F 组：E7.1 登记的两个必办件
# ============================================================================


def test_f1_guards_are_registered() -> None:
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    assert guards.is_registered()
    assert event.contains(Session, "before_flush", guards.IMMUTABILITY_HANDLER)
    assert event.contains(Session, "before_flush", guards.JSONB_POLICY_HANDLER)
    assert guards.IMMUTABLE_MODELS == (CorrectionEvent,)


def test_f2_event_delete_only_in_maintenance_context(db, default_tenant_id):
    ids = _make_events(db, default_tenant_id, [_spec()])
    event = db.get(CorrectionEvent, uuid.UUID(ids[0]))
    db.delete(event)
    with pytest.raises(guards.ImmutableCorrectionEventError):
        db.flush()
    db.rollback()

    with guards.correction_knowledge_maintenance(db):
        event = db.get(CorrectionEvent, uuid.UUID(ids[0]))
        db.delete(event)
        db.flush()
    db.rollback()
    assert _events(db, default_tenant_id)  # 回滚后事件仍在（本用例只证明通道可用）


def test_f3_status_machine_guard(db, default_tenant_id):
    row = CorrectionKnowledge(tenant_id=default_tenant_id, status="candidate")
    db.add(row)
    db.flush()
    row.status = "validated"
    db.flush()  # candidate → validated 合法
    row.status = "active"
    db.flush()  # validated → active 合法
    row.status = "captured"
    with pytest.raises(guards.ImmutableCorrectionEventError):
        db.flush()
    db.rollback()


def test_f4_membership_identity_is_frozen(db, default_tenant_id):
    _make_events(db, default_tenant_id, [_spec()])
    service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(_cover(["g01"])),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    membership = _memberships(db, default_tenant_id)[0]
    membership.match_evidence = {"v": "me1", "note": "复核"}
    db.flush()  # 只允许改 match_evidence

    membership.event_id = uuid.uuid4()
    with pytest.raises(guards.ImmutableCorrectionEventError):
        db.flush()
    db.rollback()


def test_f5_chain_of_thought_keys_rejected_on_six_columns(db, default_tenant_id):
    """本族 6 个 JSONB 列递归拒收思维链键；判据是 **import 来的同一实现**（不复制第二份）。"""

    assert guards.find_chain_of_thought_key is lifecycle_guards.find_chain_of_thought_key
    assert not hasattr(guards, "CHAIN_OF_THOUGHT_KEYS")
    assert sum(len(columns) for columns in guards.JSONB_COLUMNS.values()) == 6

    cases = [
        lambda: CorrectionEvent(
            tenant_id=default_tenant_id,
            scope="rule_edit",
            field="tolerance",
            semantic_fingerprint="s",
            event_fingerprint="e",
            subject_ref={"thinking": "..."},
        ),
        lambda: CorrectionEvent(
            tenant_id=default_tenant_id,
            scope="rule_edit",
            field="tolerance",
            semantic_fingerprint="s",
            event_fingerprint="e",
            evidence_refs=[{"chainOfThought": "..."}],
        ),
        lambda: CorrectionKnowledge(
            tenant_id=default_tenant_id,
            exceptions=[{"reasoning": "..."}],
        ),
        lambda: CorrectionKnowledge(
            tenant_id=default_tenant_id,
            evaluation={"verdict": "pass", "cot": "..."},
        ),
        lambda: CorrectionKnowledge(
            tenant_id=default_tenant_id,
            evidence_refs=[{"scratch_pad": "..."}],
        ),
        lambda: CorrectionKnowledgeEvent(
            tenant_id=default_tenant_id,
            knowledge_id=uuid.uuid4(),
            event_id=uuid.uuid4(),
            match_evidence={"internal_monologue": "..."},
        ),
    ]
    for build in cases:
        db.add(build())
        with pytest.raises(lifecycle_guards.ChainOfThoughtPayloadError):
            db.flush()
        db.rollback()


def test_f6_subject_ref_index_built_for_e74_read_shape(initialized_database) -> None:
    """E7.4：``subject_ref`` 索引**已建**（前三次顺延的理由是"没有该查询形状"；E7.4 有了）。"""

    assert ck.SUBJECT_REF_INDEX_BUILT_IN == "E7.4"
    with engine.connect() as conn:
        definitions = [
            row[0]
            for row in conn.execute(
                text("SELECT indexdef FROM pg_indexes WHERE tablename = :t"),
                {"t": ck.CORRECTION_EVENT_TABLE},
            ).all()
        ]
    assert any(ck.SUBJECT_REF_INDEX_NAME in item for item in definitions), definitions


def test_f7_writer_and_producer_registries_are_honest() -> None:
    """写者登记（三表）与状态生产者登记（双向）——**E7.3 之后**的事实。

    E7.3 的晋升服务只做 **UPDATE**（不构造行）⇒ **表级**写者登记有意不变
    （``test_e3`` 用构造正则与登记表做双向等值，登记进去反而红）；
    ``evaluation``/``promoted_at``/``promoted_by``/``rule_set_version_id`` 四列
    **转为有写者**（列级登记 ``KNOWLEDGE_COLUMN_WRITERS``），因此从零写者清单删去。
    """

    assert ck.KNOWLEDGE_TABLE_WRITERS["correction_events"] == (
        "app.services.correction_ledger",
    )
    assert ck.KNOWLEDGE_TABLE_WRITERS["correction_knowledge"] == (
        "app.services.knowledge_candidate_service",
    )
    assert ck.KNOWLEDGE_TABLE_WRITERS["correction_knowledge_events"] == (
        "app.services.knowledge_candidate_service",
    )
    # 生产者登记必须**不撒谎**：9 个状态在 E7.3 之后全部有可观察生产者
    assert ck.KNOWLEDGE_PRODUCER_STATUSES == (
        "candidate",
        "retired",
        "validated",
        "active",
        "monitored",
        "effective",
        "ineffective",
    )
    assert set(ck.KNOWLEDGE_PRODUCER_STATUSES) & set(ck.KNOWLEDGE_ZERO_PRODUCER_STATUSES) == set()
    assert ck.KNOWLEDGE_ZERO_PRODUCER_STATUSES == ("captured", "clustered")
    assert set(ck.KNOWLEDGE_PRODUCER_STATUSES) | set(ck.KNOWLEDGE_ZERO_PRODUCER_STATUSES) == set(
        ck.CORRECTION_KNOWLEDGE_STATUSES
    )
    registered = {column for table, column in ck.KNOWLEDGE_ZERO_WRITER_COLUMNS}
    assert {
        "human_rationale",
        "subject",
        "predicate",
        "rule_revision_id",
        "created_by",
    } <= registered
    assert not registered & {
        "knowledge_kind",
        "cluster_key",
        "knowledge_fingerprint",
        "semantic_fingerprint",
        "applicability",
        "statement",
        "exceptions",
        "recurrence_count",
        "member_count",
        "match_evidence",
        "retired_at",
        "retired_by",
        "retire_reason",
        # E7.3：晋升服务实写的四列（列级写者登记在 KNOWLEDGE_COLUMN_WRITERS）
        "evaluation",
        "promoted_at",
        "promoted_by",
        "rule_set_version_id",
    }


def test_f8_no_second_chain_of_thought_word_list() -> None:
    source = (APP_DIR / "models/correction_knowledge_guards.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    literals: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Set, ast.List, ast.Tuple)):
            for item in node.elts:
                if isinstance(item, ast.Constant) and isinstance(item.value, str):
                    literals.append(item.value)
    assert "chainofthought" not in {value.lower() for value in literals}
    assert "reasoning" not in {value.lower() for value in literals}


# ============================================================================
# G 组：契约与兼容
# ============================================================================


def test_g1_prompt_keys_registered_and_not_compiler_keys() -> None:
    from app import prompt_templates

    assert len(service.KNOWLEDGE_CLUSTER_PROMPT_KEYS) == 2
    for key in service.KNOWLEDGE_CLUSTER_PROMPT_KEYS:
        assert key in prompt_templates.PROMPT_TEMPLATES
        assert key in prompt_templates.PROMPT_META
    assert set(service.KNOWLEDGE_CLUSTER_PROMPT_KEYS) & set(COMPILER_PROMPT_KEYS) == set()
    assert len(COMPILER_PROMPT_KEYS) == 12
    assert len(MODE_KEYS) == 10
    assert clusterer.KNOWLEDGE_MODE_KEY in MODE_KEYS


def test_g2_prompt_snapshot_has_no_body() -> None:
    prompts = service.ClusterPrompts.resolve()
    snapshot = prompts.snapshot()
    body_probe = prompts.system.strip().splitlines()[0][:24]
    assert body_probe
    assert body_probe not in json.dumps(snapshot, ensure_ascii=False)
    for key in service.KNOWLEDGE_CLUSTER_PROMPT_KEYS:
        entry = snapshot["templates"][key]
        assert set(entry) == {"sha256", "chars"}
        assert len(entry["sha256"]) == 64


def test_g3_prompt_closed_sets_are_injected_not_duplicated(db, default_tenant_id) -> None:
    """闭集**注入**渲染（提示词正文里不写第二份字面量）⇒ 单一真源不漂移。"""

    _make_events(db, default_tenant_id, [_spec()])
    cluster = _plan_of(db, default_tenant_id).clusters[0]
    messages = service.build_messages(service.ClusterPrompts.resolve(), cluster)
    joined = "\n".join(item["content"] for item in messages)
    for value in ck.CORRECTION_APPLICABILITY_VALUES:
        assert value in joined
    for kind in ck.KNOWLEDGE_KINDS:
        assert kind in joined
    for event_id in [member.event_id for member in cluster.members]:
        assert event_id in joined  # **提示词里出现的成员 = 真的送出去的成员**
    assert '"classes"' in joined  # JSON 契约**不被吞掉**（绝不用 format_map）
    assert "{{" not in joined
    source = (APP_DIR / "prompt_templates.py").read_text(encoding="utf-8")
    found = [value for value in ck.CORRECTION_APPLICABILITY_VALUES if value in source]
    assert len(found) < 2, found


def test_g4_no_new_migration_module() -> None:
    migration_dir = APP_DIR / "migrations"
    names = sorted(path.stem for path in migration_dir.glob("*.py"))
    assert names == [
        "__init__",
        "backfill_rule_versions_v0",
        "correction_knowledge_v2",
        "evidence_v2",
        "graph_projection_comparison_v1",
        # E8.2 I1 登记：**首例**"后来任务往既有冻结清单加模块"（两份清单都是等值断言，
        # 加一行仍是等值 = 加性登记、非放宽；迁移本身是纯数据回填、零 DDL）
        "legacy_alias_seed_backfill",
        "ontology_candidates_v1",
        "review_version_pin_v1",
        "rule_execution_plan_v1",
        "rule_graph_projection_v1",
        "rule_lifecycle_v2",
        "rule_publish_v1",
        # v0.6.1 RST-09 登记：检查项确认/启用按规则集隔离（新表 + 由既有
        # ``rule_sets.check_categories`` 幂等回填）；等值断言仍是"加性登记、非放宽"。
        "rule_set_check_intents_v1",
        "security_v1",
    ], names


def test_g5_llm_params_and_error_codes_match_compiler() -> None:
    assert service.CLUSTER_LLM_ERROR_CODES == LLM_ERROR_CODES
    assert service.CLUSTER_LLM_CALL_PARAMS == {
        "temperature": 0.0,
        "max_tokens": 4096,
        "disable_thinking": True,
    }
    messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    retried = service._with_retry_note(messages, "llm_output_invalid")
    assert "llm_output_invalid" in retried[-1]["content"]
    assert retried[0] == messages[0]


def test_g6_zero_business_vocabulary_with_probe() -> None:
    """零业务词表（AST 扫描 + 植入探针反证）：判据数据驱动，不在这里造第二份词表。"""

    from app import constants

    registry = {str(value) for value in constants.ALL_DOC_TYPES}
    registry |= {str(value) for value in constants.CHECK_CATEGORIES}
    registry |= {str(name) for name in constants.FIELD_TEMPLATES}
    registry = {value for value in registry if value}
    assert {"增值税发票", "信息准确性"} <= registry  # 判据非空转

    def hits(source: str) -> list[str]:
        tree = ast.parse(source)
        docstrings = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                body = getattr(node, "body", None)
                if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                    if isinstance(body[0].value.value, str):
                        docstrings.add(id(body[0].value))
        found: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if id(node) in docstrings or not node.value:
                    continue
                if any(term in node.value for term in registry):
                    found.append(node.value)
        return found

    for relative in NEW_MODULES:
        source = (APP_DIR / relative).read_text(encoding="utf-8")
        assert hits(source) == [], (relative, hits(source))
    probe = 'PROBE = "增值税发票"\ndef f():\n    """docstring 里的业务词不算：代理协议"""\n    return 1\n'
    assert hits(probe) == ["增值税发票"]


def test_g7_cross_tenant_isolation(db, default_tenant_id):
    """跨租户隔离：别家的事件不进本家 plan；本家的候选行别家也读不到。"""

    other = Tenant(code=f"e72-{uuid.uuid4().hex[:8]}", name="E7.2 隔离租户")
    db.add(other)
    db.flush()

    _make_events(db, default_tenant_id, [_spec()])
    _make_events(db, other.id, [_spec()])

    plan = _plan_of(db, other.id)
    assert plan.events_unassigned == 1
    assert plan.members_included == 1
    report = service.run_clustering(
        db,
        other.id,
        apply=True,
        llm=_StubLLM(_cover(["g01"])),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    assert report.knowledge_created == 1
    assert len(_knowledge_rows(db, other.id)) == 1
    assert _knowledge_rows(db, default_tenant_id) == []
    assert service.list_knowledge_candidates(db, default_tenant_id) == []
    assert len(service.list_knowledge_candidates(db, other.id)) == 1


def test_g8_list_candidates_is_read_only(db, default_tenant_id):
    _make_events(db, default_tenant_id, [_spec()])
    service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(_cover(["g01"])),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    before = _table_fingerprint(db, "correction_knowledge")
    rows = service.list_knowledge_candidates(db, default_tenant_id)
    assert len(rows) == 1 and rows[0]["member_count"] == 1
    assert rows[0]["knowledge_id"] == str(_knowledge_rows(db, default_tenant_id)[0].id)
    assert _table_fingerprint(db, "correction_knowledge") == before
    assert service.list_knowledge_candidates(db, default_tenant_id, status="retired") == []


def test_g10_prompt_truncation_is_accounted(db, default_tenant_id):
    """提示词取值截断**必须可见**（run summary + 指标），而落库资产保留**原值**。"""

    long_before = "0" * 900
    _make_events(db, default_tenant_id, [_spec(before=long_before, after="0.02")])
    report = service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(_cover(["g01"])),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    assert report.values_truncated >= 1
    assert report.as_dict()["values_truncated"] == report.values_truncated
    row = _knowledge_rows(db, default_tenant_id)[0]
    assert row.before == long_before  # 落库是**原值**，不是渲染时那份截断文本
    metrics = db.execute(
        text(
            "SELECT counts FROM refactor_metric_events "
            "WHERE tenant_id = :tenant AND event_type = 'knowledge_cluster_summary'"
        ),
        {"tenant": str(default_tenant_id)},
    ).scalars().all()
    assert metrics and metrics[0]["values_truncated"] == report.values_truncated


def test_g9_dry_run_applies_nothing_and_calls_no_llm(db, default_tenant_id):
    _make_events(db, default_tenant_id, [_spec()])
    llm = _exploding_llm()
    report = service.run_clustering(
        db,
        default_tenant_id,
        apply=False,
        llm=llm,
        flags_snapshot=_flags("shadow"),
    )
    assert report.applied is False
    assert report.planned_clusters == 1
    assert report.groups_total == 1
    assert llm.calls == []
    assert _knowledge_rows(db, default_tenant_id) == []


# ============================================================================
# CLI（薄壳：安全设计）
# ============================================================================


def _load_cli():
    path = _REPO_ROOT / "scripts" / "cluster_corrections.py"
    spec = importlib.util.spec_from_file_location("cluster_corrections_cli", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_defaults_dry_run_and_redaction() -> None:
    import argparse

    cli = _load_cli()
    args = cli.build_parser().parse_args(["--tenant-id", str(uuid.uuid4())])
    assert args.dry_run is True
    assert args.max_clusters == clusterer.DEFAULT_MAX_CLUSTERS_PER_RUN
    assert args.max_members == clusterer.MAX_CLUSTER_MEMBERS
    applied = cli.build_parser().parse_args(["--tenant-id", str(uuid.uuid4()), "--apply"])
    assert applied.dry_run is False
    redacted = cli.redacted_dsn(
        "postgresql+psycopg2://postgres:secret@localhost:5432/doc_review"
    )
    assert "***" in redacted and "secret" not in redacted
    assert cli.database_name(
        "postgresql+psycopg2://postgres:secret@localhost:5432/doc_review"
    ) == "doc_review"


@pytest.mark.parametrize(
    "dsn,allow,reset,expect",
    [
        ("postgresql+psycopg2://postgres:pw@localhost:5432/doc_review", False, False, True),
        ("postgresql+psycopg2://postgres:pw@localhost:5432/doc_review", True, False, False),
        ("postgresql+psycopg2://postgres:pw@localhost:5432/doc_review_test", False, False, False),
        ("postgresql+psycopg2://postgres:pw@localhost:5432/doc_review_test", False, True, True),
    ],
)
def test_cli_safety_refusals(dsn, allow, reset, expect) -> None:
    import argparse

    cli = _load_cli()
    args = argparse.Namespace(allow_non_test_database=allow)
    assert bool(cli.safety_refusals(args, dsn=dsn, db_reset_on_startup=reset)) is expect
    assert cli.safety_refusals(
        argparse.Namespace(allow_non_test_database=allow),
        dsn=dsn,
        db_reset_on_startup=reset,
        mode=clusterer.MODE_OFF,
    )


def test_cli_dry_run_is_zero_write(db, default_tenant_id, capsys) -> None:
    cli = _load_cli()
    db.add(
        SystemSetting(
            tenant_id=default_tenant_id,
            key=clusterer.KNOWLEDGE_MODE_KEY,
            value="shadow",
            kind="text",
        )
    )
    db.commit()
    _make_events(db, default_tenant_id, [_spec()])

    code = cli.main(["--tenant-id", str(default_tenant_id), "--dry-run"])
    assert code == 0
    lines = capsys.readouterr().out.splitlines()
    head = json.loads(lines[0])
    payload = json.loads("\n".join(lines[1:]))
    assert head["action"] == "dry-run"
    assert head["mode"] == "shadow"
    assert payload["applied"] is False
    assert payload["planned_clusters"] == 1
    assert _knowledge_rows(db, default_tenant_id) == []


def test_cli_refuses_when_mode_off(db, default_tenant_id, capsys) -> None:
    cli = _load_cli()
    code = cli.main(["--tenant-id", str(default_tenant_id), "--dry-run"])
    assert code == cli.EXIT_REFUSED
    assert "拒绝执行" in capsys.readouterr().err


def test_cli_retire_is_manual_veto_and_needs_reason(db, default_tenant_id, capsys) -> None:
    """人工否决走 CLI（不受实验开关限制：``off`` 也能否决一条候选）。"""

    cli = _load_cli()
    _make_events(db, default_tenant_id, [_spec()])
    service.run_clustering(
        db,
        default_tenant_id,
        apply=True,
        llm=_StubLLM(_cover(["g01"])),
        flags_snapshot=_flags("shadow"),
    )
    db.commit()
    knowledge_id = _knowledge_rows(db, default_tenant_id)[0].id

    assert cli.main(["--tenant-id", str(default_tenant_id), "--retire-knowledge-id", str(knowledge_id)]) == cli.EXIT_REFUSED
    capsys.readouterr()

    # ``--dry-run``（默认）+ 人工否决 ⇒ **拒绝**：dry-run 必须字面为真，绝不静默写库
    assert (
        cli.main(
            [
                "--tenant-id",
                str(default_tenant_id),
                "--dry-run",
                "--retire-knowledge-id",
                str(knowledge_id),
                "--retire-reason",
                "人工否决：样例不足",
            ]
        )
        == cli.EXIT_REFUSED
    )
    assert "--dry-run 下什么都不写" in capsys.readouterr().err
    assert _knowledge_rows(db, default_tenant_id)[0].status == "candidate"

    code = cli.main(
        [
            "--tenant-id",
            str(default_tenant_id),
            "--apply",
            "--retire-knowledge-id",
            str(knowledge_id),
            "--retire-reason",
            "人工否决：样例不足",
        ]
    )
    assert code == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert payload["status"] == "retired"
    assert payload["retire_reason"] == "人工否决：样例不足"
    db.expire_all()
    assert _knowledge_rows(db, default_tenant_id)[0].status == "retired"
