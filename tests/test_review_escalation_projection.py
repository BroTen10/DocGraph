# -*- coding: utf-8 -*-
"""Task E6.5：产品化 review escalation 与 awaiting_evidence（C1–C3）测试。

**分层**：

- A 组：纯核（零 DB / 零 LLM）——四类闭集、``class ↔ source`` 逐桶一致性（8 个 detail
  形状）、② 即使被 challenged 也归 ②、普通 verified **多形状** ⇒ ``None``、
  ``status != "open"`` ⇒ ``None``、计数与逐行分类同一函数、**无 reason→action 表**
  （AST + 植入探针反证）；
- B 组：读侧投影（真 Postgres ``doc_review_test``）——``off`` 冻结键集（逐字节）、
  五形状分类与计数、两轴独立且 ``status_history`` 原样、by-rule/by-doc 计数相等、
  与收件箱成员集合**双向**一致、``ledger=="absent_no_producer"`` + note 逐字、
  ``shadow`` 分类但只读、跨租户隔离；
- C 组：API 契约（TestClient）——加性键**仅在非 off** 出现、``applicability`` 合法写入 /
  非法 422、**不传时 ``human_override`` 键集与今天逐字相同**、写端点响应无 ``escalation``、
  权限 403 / 跨租户 404 / 未知任务 404；
- D 组：写面——``applicability`` **真的进纠正账本**并被 ``judge_corrections_digest`` 读到、
  ``action`` 逐字进 ``status_history``、唯一写路径 AST 守卫、收件箱 resolve 透传。

**安全闸门（必须早于任何 ``app.*`` 导入）**：独立脚本入口若只导出 ``PG_PASSWORD`` 而没有
``TEST_DATABASE_URL``，Settings 会回落到 ``backend/.env`` 的 PG_DB（开发库 ``doc_review``），
随后 ``DROP SCHEMA`` 会抹掉开发数据（本仓库已发生的事故）。
"""

from __future__ import annotations

import ast
import contextlib
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parent
_BACKEND_DIR = _TEST_DIR.parent / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

from db_safety import bind_test_database  # noqa: E402

bind_test_database()

import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.models import (  # noqa: E402
    Contract,
    CorrectionEvent,
    Document,
    LlmCorrection,
    ReviewResult,
    ReviewTask,
    RuleSet,
    Tenant,
)
from app.services import correction_ledger  # noqa: E402
from app.services import evidence_gap_resolver as gap_resolver  # noqa: E402
from app.services import exception_inbox_service as inbox  # noqa: E402
from app.services import result_meta  # noqa: E402
from app.services import review_service  # noqa: E402

SERVICE_PATH = _BACKEND_DIR / "app" / "services" / "exception_inbox_service.py"
REVIEW_SERVICE_PATH = _BACKEND_DIR / "app" / "services" / "review_service.py"
REVIEW_ROUTER_PATH = _BACKEND_DIR / "app" / "routers" / "reviews.py"
INBOX_MODE = inbox.INBOX_MODE_KEY

#: ``off`` 档的**冻结键集**（E6.5 之前 ``_result_to_item`` 的 20 个键，逐字节旧集）。
LEGACY_ITEM_KEYS = frozenset(
    {
        "id",
        "rule_id",
        "rule_text",
        "doc_type",
        "check_category",
        "doc_id",
        "doc_name",
        "related_docs",
        "result",
        "status",
        "status_history",
        "severity",
        "deviation",
        "graph_source",
        "graph_target",
        "source",
        "confidence",
        "issue_desc",
        "detail",
        "suggestion",
    }
)

#: 今天 ``human_override`` 的键集（不传 ``applicability`` 时必须**逐字相同**）。
LEGACY_OVERRIDE_KEYS = frozenset(
    {"from", "to", "reason", "at", "by", "by_name"}
)


# ============================================================================
# 通用辅助
# ============================================================================


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _tenant(db, name: str = "E6.5 租户") -> Tenant:
    row = Tenant(name=f"{name}-{uuid.uuid4().hex[:8]}", status="active")
    db.add(row)
    db.flush()
    return row


def _rule_set(db, tenant_id: uuid.UUID) -> RuleSet:
    row = RuleSet(tenant_id=tenant_id, name=f"e65-{uuid.uuid4().hex[:10]}")
    db.add(row)
    db.flush()
    return row


def _contract(db, tenant_id: uuid.UUID, rule_set_id: uuid.UUID) -> Contract:
    row = Contract(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        contract_no=f"C-{uuid.uuid4().hex[:8]}",
        alias_list=[],
        status="uploaded",
    )
    db.add(row)
    db.flush()
    return row


def _document(db, tenant_id: uuid.UUID, contract: Contract, *, doc_type: str = "发票") -> Document:
    row = Document(
        tenant_id=tenant_id,
        contract_id=contract.id,
        file_name=f"d-{uuid.uuid4().hex[:6]}.pdf",
        file_path=f"/tmp/{uuid.uuid4().hex[:6]}.pdf",
        file_type="pdf",
        doc_type=doc_type,
        extracted_fields={},
    )
    db.add(row)
    db.flush()
    return row


def _review_task(db, tenant_id: uuid.UUID, contract: Contract, **kwargs) -> ReviewTask:
    row = ReviewTask(
        tenant_id=tenant_id,
        contract_id=contract.id,
        status=kwargs.pop("status", "done"),
        pipeline_version="test",
        **kwargs,
    )
    db.add(row)
    db.flush()
    return row


def _review_result(db, task: ReviewTask, document: Document | None, **kwargs) -> ReviewResult:
    row = ReviewResult(
        tenant_id=task.tenant_id,
        task_id=task.id,
        result=kwargs.pop("result", "unverifiable"),
        status=kwargs.pop("status", "open"),
        detail=kwargs.pop("detail", {}),
        doc_type=kwargs.pop("doc_type", "发票"),
        doc_id=document.id if document is not None else None,
        **kwargs,
    )
    db.add(row)
    db.flush()
    return row


def _escalation_row(db, task: ReviewTask, document: Document | None, name: str, **kwargs) -> ReviewResult:
    """一条**可区分**的结果行（``_filter_results`` 会按 结果/类目/描述/doc 去重 ⇒ 必须互异）。"""

    kwargs.setdefault("check_category", f"cat-{name}")
    kwargs.setdefault("issue_desc", f"issue-{name}")
    return _review_result(db, task, document, **kwargs)


def _write_mode(db, tenant_id: uuid.UUID, value: str) -> None:
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from app.models import SystemSetting

    db.execute(
        pg_insert(SystemSetting)
        .values(tenant_id=tenant_id, key=INBOX_MODE, value=value)
        .on_conflict_do_update(index_elements=["tenant_id", "key"], set_={"value": value})
    )
    db.commit()


def _world(db, *, mode: str | None = None) -> tuple[Tenant, ReviewTask, Document]:
    """一个租户 + 规则集 + 合同 + 任务 + 文档（模式可选写档位）。"""

    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    contract = _contract(db, tenant.id, rule_set.id)
    task = _review_task(db, tenant.id, contract)
    document = _document(db, tenant.id, contract)
    db.commit()
    if mode is not None:
        _write_mode(db, tenant.id, mode)
    return tenant, task, document


def _auth(client, auth) -> dict[str, str]:
    client.cookies.clear()
    client.cookies.set("docgraph_session", auth.session_token)
    return {"X-CSRF-Token": auth.csrf_token}


# ---- 五种 detail 形状（逐字照 E5.4 / review_judge 的落点） ----

GAP_AWAIT = {
    "evidence_gap": {
        "state": "awaiting_evidence",
        "reason_code": "material_missing",
        "need_keys": ["need.expense.invoice"],
        "attempts": 2,
        "blocking_codes": [],
        "challenged": False,
        "plan_id": None,
    }
}
GAP_CONFLICT = {
    "evidence_gap": {
        "state": "escalated",
        "reason_code": "value_conflict",
        "need_keys": ["need.expense.amount"],
        "attempts": 3,
        "blocking_codes": ["multi_page_value_conflict"],
        "challenged": False,
        "plan_id": None,
    }
}
JUDGE_CHALLENGED = {
    "manual_review_required": True,
    "judge_challenged": True,
    "judge_errors": ["citation_not_found"],
    "judge": {"verified": False},
    "judge_rejected": {"verdict": "fail", "reason": "引用不存在", "raw": "模型当时的输出"},
}
MANUAL = {
    "manual_review_required": True,
    "manual_review_reason": "证据矛盾无法核验",
}
VERIFIED = {"judge": {"verified": True, "contract_version": 2}}


# ============================================================================
# A 组：纯核（零 DB）
# ============================================================================


def test_a1_classes_closed_set_and_conflict_code_single_source() -> None:
    """四类闭集（第五类 = 不入队）；② 的冲突码**直接复用 E5.4 的常量**（漂移即红）。"""

    assert inbox.REVIEW_ESCALATION_CLASSES == (
        "awaiting_evidence",
        "evidence_conflict",
        "judge_verification_failed",
        "human_override_required",
    )
    assert inbox.ESCALATION_WRITABLE_CLASS == "human_override_required"
    assert len(set(inbox.REVIEW_ESCALATION_CLASSES)) == 4
    # ② 的判据不是本模块重写的字符串副本
    assert inbox.CONFLICT_GAP_REASON == gap_resolver.REASON_VALUE_CONFLICT
    assert inbox.LEGACY_MISSING_LEDGER_STATUS == "absent_no_producer"
    # 四类闭集是**函数形态**（E6.1 的 test_a11 只登记模块级字面量集合，而本轮不得修改
    # 既有测试文件 ⇒ 不新增未登记的模块级集合）
    assert inbox.review_escalation_classes() == inbox.REVIEW_ESCALATION_CLASSES
    assert "note" not in vars(inbox)  # 中文说明文案归前端（本模块零业务词表守卫）


#: ``(detail, 期望 class, 期望 source)`` —— 8 个形状（含"同一信号不同原因码"）。
_BUCKETS = [
    (GAP_AWAIT, "awaiting_evidence", "review_evidence_gap"),
    (GAP_CONFLICT, "evidence_conflict", "review_evidence_gap"),
    (
        {**GAP_CONFLICT, "judge_challenged": True, "manual_review_required": True},
        "evidence_conflict",
        "review_judge_challenged",
    ),
    (JUDGE_CHALLENGED, "judge_verification_failed", "review_judge_challenged"),
    ({"judge_errors": ["provider_failure"]}, "judge_verification_failed", "review_judge_challenged"),
    (MANUAL, "human_override_required", "review_manual_review"),
    ({**MANUAL, **GAP_AWAIT}, "awaiting_evidence", "review_evidence_gap"),
    ({**MANUAL, "judge_errors": ["bad_json"]}, "judge_verification_failed", "review_judge_challenged"),
]


@pytest.mark.parametrize(
    "detail,expected_class,expected_source", _BUCKETS, ids=[str(i) for i in range(len(_BUCKETS))]
)
def test_a2_class_matches_inbox_bucket(detail, expected_class, expected_source) -> None:
    """``class ↔ source`` **逐桶一致**：分类只由 ``review_signal`` 的信号 + 缺口语义决定。"""

    found = inbox.classify_review_escalation("open", detail)
    assert found is not None
    assert (found.escalation_class, found.source) == (expected_class, expected_source)
    assert found.escalation_class in inbox.REVIEW_ESCALATION_CLASSES
    assert found.as_payload() == {
        "class": expected_class,
        "source": expected_source,
        "reason_code": found.reason_code,
    }
    # source 必须是收件箱的 8 值闭集之一（两页同一身份空间）
    assert found.source in inbox.WORK_ITEM_SOURCES


def test_a3_evidence_conflict_wins_even_when_challenged() -> None:
    """② **即使被 challenged 也归 ②**（人要先把"信哪份证据"定下来）。"""

    detail = {**GAP_CONFLICT, "judge_challenged": True, "judge_errors": ["citation"]}
    found = inbox.classify_review_escalation("open", detail)
    assert found is not None
    assert found.escalation_class == "evidence_conflict"
    # 信号仍如实是 ⑦（结构性优先级不变），分类是 **E6.5 的 UI 决策面**
    assert found.source == "review_judge_challenged"
    assert found.reason_code == "value_conflict"


@pytest.mark.parametrize(
    "detail",
    [
        {},
        {"judge": {"verified": True}},
        {"judge": {"verified": True, "contract_version": 2}, "citations": [{"page": 1}]},
        {"missing_fields": ["购货方", "金额"]},
        {"human_override": {"from": "fail", "to": "pass", "reason": "人工改判"}},
        {"severity": "high", "deviation": {"kind": "percent", "value": 3}},
    ],
    ids=["empty", "verified", "verified+cite", "missing_fields", "overridden", "severity_only"],
)
def test_a4_plain_verified_never_enters_queue(detail) -> None:
    """**普通 verified 不入队**（Q7-a）：四键全缺 ⇒ ``None``（多种形状）。"""

    assert inbox.classify_review_escalation("open", detail) is None


@pytest.mark.parametrize(
    "status", ["confirmed", "fixed", "closed", "CONFIRMED", "", None]
)
def test_a5_non_open_status_never_enters_queue(status) -> None:
    """``status != "open"`` ⇒ ``None``（**对所有可入队形状**都成立）。"""

    for detail, _class, _source in _BUCKETS:
        assert inbox.classify_review_escalation(status, detail) is None


def test_a6_pass_can_enter_queue() -> None:
    """**不按 ``result`` 过滤**：``pass`` + 复核标记照样入队（这正是"需人复核"）。"""

    found = inbox.classify_review_escalation("open", {**MANUAL, "review_result": "pass"})
    assert found is not None and found.escalation_class == "human_override_required"
    found = inbox.classify_review_escalation("open", {**JUDGE_CHALLENGED, "result": "pass"})
    assert found is not None and found.escalation_class == "judge_verification_failed"


def test_a7_summary_counts_use_the_same_classes() -> None:
    """``queue_size`` / ``classes`` 由**同一批分类结果**求和（行与计数不可能漂移）。"""

    summary = inbox.summarize_review_escalations([])
    assert summary == {
        "queue_size": 0,
        "classes": {name: 0 for name in inbox.REVIEW_ESCALATION_CLASSES},
    }
    classes = [entry[1] for entry in _BUCKETS]
    summary = inbox.summarize_review_escalations(classes)
    assert summary["queue_size"] == len(classes)
    assert sum(summary["classes"].values()) == summary["queue_size"]
    assert summary["classes"]["evidence_conflict"] == 2
    assert set(summary["classes"]) == set(inbox.REVIEW_ESCALATION_CLASSES)


def test_a8_classifier_is_a_pure_two_arg_function() -> None:
    """分类器是**纯函数**（签名/导入面）：零 DB、零 session、零 LLM 客户端。"""

    import inspect

    signature = inspect.signature(inbox.classify_review_escalation)
    assert list(signature.parameters) == ["status", "detail"]
    source = inspect.getsource(inbox.classify_review_escalation)
    for forbidden in ("db", "Session", "get_llm_client", "select("):
        assert forbidden not in source, forbidden
    # 同一输入 → 同一输出（幂等、无隐藏状态）
    assert inbox.classify_review_escalation("open", GAP_CONFLICT) == inbox.classify_review_escalation(
        "open", GAP_CONFLICT
    )
    # 不修改入参
    detail = json.loads(json.dumps(GAP_CONFLICT))
    snapshot = json.dumps(detail, sort_keys=True)
    inbox.classify_review_escalation("open", detail)
    assert json.dumps(detail, sort_keys=True) == snapshot


def _code_to_action_hits(tree: ast.AST, known_actions: set[str]) -> list[tuple[str, str]]:
    """"原因码 → 动作"形态：``dict`` 字面量里**非动作键**指向**动作值**（E6.1 同口径）。"""

    hits: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values):
            if (
                isinstance(key, ast.Constant)
                and isinstance(value, ast.Constant)
                and isinstance(key.value, str)
                and isinstance(value.value, str)
                and value.value in known_actions
                and key.value not in known_actions
            ):
                hits.append((key.value, value.value))
    return hits


def test_a9_no_reason_to_action_table() -> None:
    """红线 1：E6.5 **绝不**引入"原因码 → 动作"映射表（AST + 植入探针反证）。"""

    known_actions = set(
        inbox.FINDING_ACTIONS
        + inbox.ONTOLOGY_ACTIONS
        + inbox.EVIDENCE_ACTIONS
        + inbox.REVIEW_ACTIONS
    )
    tree = ast.parse(SERVICE_PATH.read_text(encoding="utf-8"))
    assert _code_to_action_hits(tree, known_actions) == []
    tree = ast.parse(REVIEW_SERVICE_PATH.read_text(encoding="utf-8"))
    assert _code_to_action_hits(tree, known_actions) == []

    probe = _TEST_DIR / f"_probe_e65_a9_{uuid.uuid4().hex[:8]}.py"
    probe.write_text(
        "REASON_TO_ACTION = {'value_conflict': 'waive', 'material_missing': 'accept_auto_fix'}\n",
        encoding="utf-8",
    )
    try:
        assert _code_to_action_hits(ast.parse(probe.read_text(encoding="utf-8")), known_actions) == [
            ("value_conflict", "waive"),
            ("material_missing", "accept_auto_fix"),
        ]
    finally:
        probe.unlink(missing_ok=True)


# ============================================================================
# B 组：读侧投影（真 Postgres）
# ============================================================================


def _by_rule(db, tenant_id, task_id) -> dict:
    return review_service.get_results_by_rule(db, tenant_id, task_id)


def _by_doc(db, tenant_id, task_id) -> dict:
    return review_service.get_results_by_doc(db, tenant_id, task_id)


def _queued(items) -> list[dict]:
    return [item for item in items if item.get("escalation") is not None]


def test_b1_off_freezes_key_set_byte_for_byte(db) -> None:
    """``off`` ⇒ **响应零新键**：每行键集 == 20 键旧集，``summary`` 无 ``escalation``。"""

    tenant, task, document = _world(db, mode="off")
    for index, detail in enumerate((GAP_AWAIT, GAP_CONFLICT, JUDGE_CHALLENGED, MANUAL, VERIFIED)):
        _escalation_row(db, task, document, f"off-{index}", detail=dict(detail))
    db.commit()

    payload = _by_rule(db, tenant.id, task.id)
    assert "escalation" not in payload["summary"]
    assert set(payload["summary"]) == {"total", "pass", "fail", "unverifiable"}
    for row in payload["results"]:
        assert set(row) == LEGACY_ITEM_KEYS, set(row) ^ LEGACY_ITEM_KEYS

    doc_payload = _by_doc(db, tenant.id, task.id)
    assert "escalation" not in doc_payload["summary"]
    for group in doc_payload["docs"]:
        for row in group["results"]:
            assert set(row) == LEGACY_ITEM_KEYS, set(row) ^ LEGACY_ITEM_KEYS


def test_b2_on_classifies_five_shapes_and_counts_with_one_function(db) -> None:
    """``on`` ⇒ 四类逐行分类 + 计数（与逐行分类同一函数）+ legacy 缺件如实计数。"""

    tenant, task, document = _world(db, mode="on")
    rows = {}
    for name, detail in (
        ("await", GAP_AWAIT),
        ("conflict", GAP_CONFLICT),
        ("judge", JUDGE_CHALLENGED),
        ("manual", MANUAL),
        ("verified", VERIFIED),
    ):
        rows[name] = _escalation_row(db, task, document, name, detail=dict(detail))
    db.commit()

    payload = _by_rule(db, tenant.id, task.id)
    by_id = {row["id"]: row for row in payload["results"]}
    assert by_id[str(rows["await"].id)]["escalation"]["class"] == "awaiting_evidence"
    assert by_id[str(rows["conflict"].id)]["escalation"]["class"] == "evidence_conflict"
    assert by_id[str(rows["judge"].id)]["escalation"]["class"] == "judge_verification_failed"
    assert by_id[str(rows["manual"].id)]["escalation"]["class"] == "human_override_required"
    assert by_id[str(rows["verified"].id)]["escalation"] is None

    summary = payload["summary"]["escalation"]
    assert summary["mode"] == "on"
    assert set(summary["classes"]) == set(inbox.review_escalation_classes())
    assert summary["queue_size"] == 4
    assert summary["classes"] == {
        "awaiting_evidence": 1,
        "evidence_conflict": 1,
        "judge_verification_failed": 1,
        "human_override_required": 1,
    }
    # 计数 == 逐行分类（同一个函数）⇒ 不可能漂移
    assert summary["queue_size"] == len(_queued(payload["results"]))
    # 未入队的 ``unverifiable`` 行**如实计数**（含 judge.verified 的"确认缺数据"行）：
    # 未入队 ≠ 已自动处理，这个差额必须看得见。
    assert summary["unverifiable_not_queued"] == 1
    assert summary["ledger"] == "absent_no_producer"
    # 页面据 ``ledger`` 渲染"未入队 ≠ 已自动处理"的逐字文案（文案归前端）
    assert "note" not in summary
    assert summary["applicability_values"] == list(result_meta.REVIEW_APPLICABILITY_VALUES)
    # 每行都有键（入队 = dict，未入队 = None）——前端只渲染非 null
    assert all("escalation" in row for row in payload["results"])
    # ④ 之外的类**一律不可写**；①②③ 只是"读事实 + 跳收件箱"
    for row in _queued(payload["results"]):
        expected = (
            row["escalation"]["class"] == "human_override_required"
            and row["status"] == "open"
        )
        assert row["escalation"]["writable"] is expected


def test_b2b_related_docs_include_missing_side_and_judge_citations(db) -> None:
    """跨文档比较不能因一侧缺字段，就把该侧原件从对照附件中移除。"""

    tenant, task, source = _world(db, mode="on")
    target = _document(db, tenant.id, task.contract, doc_type="送货单")
    source.file_name = "报关单.pdf"
    target.file_name = "送货单.pdf"
    row = _review_result(
        db,
        task,
        source,
        detail={
            "evidence": {
                "source": {"docs": [{"doc_id": str(source.id)}]},
                "target": {
                    "docs": [],
                    "missing_fields": [
                        {"field": "动态字段", "doc_files": [target.file_name]}
                    ],
                },
            },
            "judge": {
                "citations": [{"doc": target.file_name, "key": "动态字段"}],
            },
        },
    )
    db.commit()

    payload = _by_rule(db, tenant.id, task.id)
    item = next(item for item in payload["results"] if item["id"] == str(row.id))
    assert {doc["doc_id"] for doc in item["related_docs"]} == {
        str(source.id),
        str(target.id),
    }

    review_service.update_result_status(
        db,
        tenant.id,
        row.id,
        verdict="pass",
        note="应先补读缺失证据再判定",
    )
    event = db.execute(
        select(CorrectionEvent).where(
            CorrectionEvent.tenant_id == tenant.id,
            CorrectionEvent.subject_ref["target_id"].astext == str(row.id),
        )
    ).scalars().one()
    assert {ref.get("document_id") for ref in event.evidence_refs} >= {str(source.id)}
    assert {ref.get("file_name") for ref in event.evidence_refs} >= {target.file_name}


def test_b3_legacy_unverifiable_is_counted_and_not_queued(db) -> None:
    """R7：legacy 缺件（``unverifiable`` 无升级信号）**不入队**，但**如实计数 + 逐字说明**。"""

    tenant, task, document = _world(db, mode="on")
    _escalation_row(db, task, document, "legacy", detail={})  # 无四键的 unverifiable
    _escalation_row(db, task, document, "verified", detail=dict(VERIFIED))  # judge.verified
    _escalation_row(db, task, document, "manual", detail=dict(MANUAL))
    db.commit()

    payload = _by_rule(db, tenant.id, task.id)
    summary = payload["summary"]["escalation"]
    assert summary["queue_size"] == 1
    assert summary["unverifiable_not_queued"] == 2
    assert summary["ledger"] == "absent_no_producer"


def test_b3b_unverifiable_not_queued_counts_disposed_rows_too(db) -> None:
    """``unverifiable_not_queued`` 的**精确口径**（复审阻塞项 3）：未入队 ∧ ``result=unverifiable``。

    审查者探针场景：3 行 ⇒ 计 2，其中一行**有 ``evidence_gap`` 且已 confirmed**（不是 legacy 缺件，
    但它同样没进队列）⇒ 前端文案必须与这个口径**同义**（已受理/已关闭/已改判也算）。
    """

    tenant, task, document = _world(db, mode="on")
    _escalation_row(db, task, document, "queued", detail=dict(GAP_AWAIT))
    _escalation_row(db, task, document, "legacy", detail={})  # 无四键 ⇒ 未入队
    _escalation_row(
        db,
        task,
        document,
        "disposed",
        status="confirmed",  # 已受理 ⇒ 即使有 gap 也不入队
        detail=dict(GAP_CONFLICT),
    )
    db.commit()

    summary = _by_rule(db, tenant.id, task.id)["summary"]["escalation"]
    assert summary["queue_size"] == 1
    assert summary["unverifiable_not_queued"] == 2  # legacy + disposed（含已处置行）
    assert summary["ledger"] == "absent_no_producer"


def test_b4_two_axes_stay_independent_and_history_is_verbatim(db) -> None:
    """两轴独立：``fail`` + ``closed`` 同屏互不覆盖；``status_history`` **原样**。"""

    tenant, task, document = _world(db, mode="on")
    history = [
        {"status": "confirmed", "at": "2026-11-20T10:00:00", "by": "u-1", "note": "已受理"},
        {
            "status": "closed",
            "at": "2026-11-20T11:00:00",
            "by": "u-1",
            "note": "豁免",
            "action": "waive",
        },
    ]
    row = _review_result(
        db,
        task,
        document,
        result="fail",
        status="closed",
        status_history=list(history),
        detail=dict(JUDGE_CHALLENGED),
    )
    db.commit()

    payload = _by_rule(db, tenant.id, task.id)
    rendered = next(item for item in payload["results"] if item["id"] == str(row.id))
    assert rendered["result"] == "fail"  # 判定轴原样
    assert rendered["status"] == "closed"  # 业务状态轴原样
    assert rendered["status_history"] == history  # 逐字，不被投影改写
    # 已关闭 ⇒ 不再要求人决策（两轴独立：verdict 仍是 fail）
    assert rendered["escalation"] is None
    assert payload["summary"]["escalation"]["queue_size"] == 0


def test_b5_by_rule_and_by_doc_counts_are_equal(db) -> None:
    """两页同一口径：by-rule 与 by-doc 的 ``queue_size`` / ``classes`` **相等**。"""

    tenant, task, document = _world(db, mode="on")
    for index, detail in enumerate((GAP_AWAIT, GAP_CONFLICT, JUDGE_CHALLENGED, MANUAL, VERIFIED)):
        _escalation_row(db, task, document, f"count-{index}", detail=dict(detail))
    db.commit()

    rule_summary = _by_rule(db, tenant.id, task.id)["summary"]["escalation"]
    doc_payload = _by_doc(db, tenant.id, task.id)
    doc_summary = doc_payload["summary"]["escalation"]
    assert rule_summary["queue_size"] == doc_summary["queue_size"] == 4
    assert rule_summary["classes"] == doc_summary["classes"]
    doc_rows = [row for group in doc_payload["docs"] for row in group["results"]]
    assert len(_queued(doc_rows)) == rule_summary["queue_size"]
    for row in doc_rows:
        assert set(row) >= LEGACY_ITEM_KEYS


def test_b6_inbox_members_and_classes_agree_both_ways(db) -> None:
    """两页一致（**双向**）：收件箱成员行的 ``escalation_class`` == 本页 ``escalation.class``。"""

    tenant, task, document = _world(db, mode="on")
    rows = [
        _escalation_row(db, task, document, "await", detail=dict(GAP_AWAIT)),
        _escalation_row(db, task, document, "conflict", detail=dict(GAP_CONFLICT)),
        _escalation_row(db, task, document, "judge", detail=dict(JUDGE_CHALLENGED)),
        _escalation_row(db, task, document, "manual", detail=dict(MANUAL)),
        _escalation_row(db, task, document, "verified", detail=dict(VERIFIED)),
    ]
    db.commit()

    payload = _by_rule(db, tenant.id, task.id)
    page = {row["id"]: row["escalation"] for row in _queued(payload["results"])}

    snapshot = inbox.project_work_items(db, tenant_id=tenant.id)
    review_items = [item for item in snapshot.items if item.source in inbox.REVIEW_SOURCES]
    inbox_members: dict[str, str | None] = {}
    for item in review_items:
        members = item.source_ref.get("members") or []
        assert members, item.work_item_id
        for member in members:
            inbox_members[member["review_result_id"]] = member["escalation_class"]

    # 方向 1：收件箱成员 → 本页（同 class、同集合）
    assert set(inbox_members) == set(page)
    for result_id, class_name in inbox_members.items():
        assert page[result_id]["class"] == class_name
    # 方向 2：本页入队行 → 收件箱（逐行都在）
    assert set(page) == set(inbox_members)
    # 未入队的行（verified）两边都不出现
    assert str(rows[4].id) not in page and str(rows[4].id) not in inbox_members
    # 复审后：item 级不再重复"头行副本"（无消费者 + ⑤ 折叠下语义含糊），
    # **逐成员键**是唯一权威；保留守卫防止有人再加回一个没人读的副本。
    for item in review_items:
        assert "escalation_class" not in item.source_ref


def test_b7_shadow_classifies_but_card_is_read_only(db) -> None:
    """``shadow`` ⇒ 分类照常、``mode=="shadow"``，但**一个可写类都没有**（R8）。"""

    tenant, task, document = _world(db, mode="shadow")
    _escalation_row(db, task, document, "manual", detail=dict(MANUAL))
    _escalation_row(db, task, document, "await", detail=dict(GAP_AWAIT))
    db.commit()

    payload = _by_rule(db, tenant.id, task.id)
    summary = payload["summary"]["escalation"]
    assert summary["mode"] == "shadow"
    assert summary["queue_size"] == 2
    assert all(row["escalation"]["writable"] is False for row in _queued(payload["results"]))


def test_b8_overridden_row_is_not_writable(db) -> None:
    """R3：**已改判行不提供二次改判**（``writable=False``），但事实仍如实投影。"""

    tenant, task, document = _world(db, mode="on")
    row = _review_result(
        db,
        task,
        document,
        result="pass",
        detail={
            **GAP_AWAIT,
            "human_override": {"from": "fail", "to": "pass", "reason": "人工改判"},
        },
    )
    db.commit()

    payload = _by_rule(db, tenant.id, task.id)
    rendered = next(item for item in payload["results"] if item["id"] == str(row.id))
    assert rendered["escalation"]["class"] == "awaiting_evidence"
    assert rendered["escalation"]["writable"] is False


def test_b9_projection_is_tenant_scoped(db) -> None:
    """跨租户隔离：别的租户的入队行**不进**本任务的计数。"""

    tenant, task, document = _world(db, mode="on")
    other, other_task, other_document = _world(db, mode="on")
    _escalation_row(db, task, document, "manual", detail=dict(MANUAL))
    _escalation_row(db, other_task, other_document, "await", detail=dict(GAP_AWAIT))
    db.commit()

    summary = _by_rule(db, tenant.id, task.id)["summary"]["escalation"]
    assert summary["queue_size"] == 1
    assert summary["classes"]["human_override_required"] == 1
    assert summary["classes"]["awaiting_evidence"] == 0


def test_b10_plan_gap_divergence_is_reported_not_hidden(db) -> None:
    """如实边界：本页原因码取 ``detail``（**plan.stats 的真值源只在收件箱侧读**）。

    ⑤ 的 need 级真值在 ``extraction_plans.stats["gap"]``；结果页**不加查询**，
    故 detail 与 plan 不一致时两页的 ``reason_code`` 可以不同 —— 本用例把这个
    已知边界钉住（**class 仍两页一致**，因为 class 只看 detail 的缺口语义）。
    """

    from app.models import RuleSetVersion
    from app.models import evidence as ev_models

    tenant, task, document = _world(db, mode="on")
    contract = db.get(Contract, task.contract_id)
    version = RuleSetVersion(
        tenant_id=tenant.id,
        rule_set_id=contract.rule_set_id,
        version_no=1,
        content_hash=uuid.uuid4().hex,
        status="draft",
    )
    db.add(version)
    db.flush()
    plan = ev_models.ExtractionPlan(
        tenant_id=tenant.id,
        rule_set_version_id=version.id,
        stats={
            "gap": {
                "needs": [
                    {
                        "need_key": "need.expense.invoice",
                        "state": "escalated",
                        "reason_code": "value_conflict",
                        "attempts": 4,
                    }
                ]
            }
        },
    )
    db.add(plan)
    db.flush()
    detail = json.loads(json.dumps(GAP_AWAIT))
    detail["evidence_gap"]["plan_id"] = str(plan.id)
    _review_result(db, task, document, detail=detail)
    db.commit()

    page = _queued(_by_rule(db, tenant.id, task.id)["results"])[0]["escalation"]
    item = next(
        item
        for item in inbox.project_work_items(db, tenant_id=tenant.id).items
        if item.source == "review_evidence_gap"
    )
    # 收件箱：原因码逐字取 plan.stats（真值源）；结果页：逐字取 detail
    assert item.reason_code == "value_conflict"
    assert page["reason_code"] == "material_missing"
    # class 两页一致（都由**行自己的**缺口语义 + review_signal 决定）
    assert page["class"] == "awaiting_evidence"
    assert item.source_ref["members"][0]["escalation_class"] == "awaiting_evidence"


# ============================================================================
# C 组：API 契约（TestClient）
# ============================================================================


def test_c1_off_response_has_no_new_keys(client, admin_auth, migrated_db) -> None:
    """``off`` ⇒ by-rule/by-doc 响应**零新键**（读端点逐字节旧）。"""

    tenant_id = admin_auth.tenant_id
    tenant = migrated_db.get(Tenant, tenant_id)
    rule_set = _rule_set(migrated_db, tenant_id)
    contract = _contract(migrated_db, tenant_id, rule_set.id)
    task = _review_task(migrated_db, tenant_id, contract)
    document = _document(migrated_db, tenant_id, contract)
    _review_result(migrated_db, task, document, detail=dict(MANUAL))
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "off")
    headers = _auth(client, admin_auth)

    payload = client.get(f"/api/reviews/{task.id}/by-rule", headers=headers).json()
    assert "escalation" not in payload["summary"]
    assert set(payload["summary"]) == {"total", "pass", "fail", "unverifiable"}
    for row in payload["results"]:
        assert set(row) == LEGACY_ITEM_KEYS, set(row) ^ LEGACY_ITEM_KEYS

    doc_payload = client.get(f"/api/reviews/{task.id}/by-doc", headers=headers).json()
    assert "escalation" not in doc_payload["summary"]
    for group in doc_payload["docs"]:
        for row in group["results"]:
            assert set(row) == LEGACY_ITEM_KEYS, set(row) ^ LEGACY_ITEM_KEYS
    assert tenant is not None  # 夹具租户确实存在


def test_c2_on_response_is_additive(client, admin_auth, migrated_db) -> None:
    """``on`` ⇒ 每行多 ``escalation``、``summary`` 多队列计数（其余键不动）。"""

    tenant_id = admin_auth.tenant_id
    rule_set = _rule_set(migrated_db, tenant_id)
    contract = _contract(migrated_db, tenant_id, rule_set.id)
    task = _review_task(migrated_db, tenant_id, contract)
    document = _document(migrated_db, tenant_id, contract)
    queued = _escalation_row(migrated_db, task, document, "conflict", detail=dict(GAP_CONFLICT))
    _escalation_row(migrated_db, task, document, "verified", detail=dict(VERIFIED))
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "on")
    headers = _auth(client, admin_auth)

    payload = client.get(f"/api/reviews/{task.id}/by-rule", headers=headers).json()
    rows = {row["id"]: row for row in payload["results"]}
    assert set(rows[str(queued.id)]) == LEGACY_ITEM_KEYS | {"escalation"}
    assert rows[str(queued.id)]["escalation"] == {
        "class": "evidence_conflict",
        "source": "review_evidence_gap",
        "reason_code": "value_conflict",
        "writable": False,
    }
    summary = payload["summary"]["escalation"]
    assert summary["mode"] == "on" and summary["queue_size"] == 1
    assert summary["applicability_values"] == list(result_meta.REVIEW_APPLICABILITY_VALUES)
    assert payload["summary"]["total"] == 2  # 既有汇总未被改动


def test_c3_patch_applicability_written_and_response_has_no_escalation(
    client, admin_auth, migrated_db
) -> None:
    """``applicability`` 合法 ⇒ 写入；写端点响应**任何档位**都不含 ``escalation``。"""

    tenant_id = admin_auth.tenant_id
    rule_set = _rule_set(migrated_db, tenant_id)
    contract = _contract(migrated_db, tenant_id, rule_set.id)
    task = _review_task(migrated_db, tenant_id, contract)
    document = _document(migrated_db, tenant_id, contract)
    row = _review_result(migrated_db, task, document, result="fail", detail=dict(MANUAL))
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "on")
    headers = _auth(client, admin_auth)

    response = client.patch(
        f"/api/reviews/results/{row.id}/status",
        headers=headers,
        json={"result": "pass", "note": "人工核对", "applicability": "this_semantic_cluster"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert "escalation" not in body
    assert set(body) == LEGACY_ITEM_KEYS
    assert body["result"] == "pass"

    migrated_db.expire_all()
    stored = migrated_db.get(ReviewResult, row.id)
    override = (stored.detail or {}).get("human_override") or {}
    assert override["applicability"] == "this_semantic_cluster"

    # 非法取值 ⇒ 422（请求校验层）
    bad = client.patch(
        f"/api/reviews/results/{row.id}/status",
        headers=headers,
        json={"result": "fail", "applicability": "everything"},
    )
    assert bad.status_code == 422, bad.text


def test_c4_without_applicability_override_keys_are_unchanged(
    client, admin_auth, migrated_db
) -> None:
    """**不传 ``applicability``** ⇒ ``human_override`` 键集与今天**逐字相同**。"""

    tenant_id = admin_auth.tenant_id
    rule_set = _rule_set(migrated_db, tenant_id)
    contract = _contract(migrated_db, tenant_id, rule_set.id)
    task = _review_task(migrated_db, tenant_id, contract)
    document = _document(migrated_db, tenant_id, contract)
    row = _review_result(migrated_db, task, document, result="fail", detail=dict(MANUAL))
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "off")
    headers = _auth(client, admin_auth)

    response = client.patch(
        f"/api/reviews/results/{row.id}/status",
        headers=headers,
        json={"result": "pass", "note": "人工核对"},
    )
    assert response.status_code == 200, response.text
    migrated_db.expire_all()
    stored = migrated_db.get(ReviewResult, row.id)
    override = (stored.detail or {}).get("human_override") or {}
    assert set(override) == LEGACY_OVERRIDE_KEYS, set(override) ^ LEGACY_OVERRIDE_KEYS
    correction = migrated_db.execute(
        select(LlmCorrection).where(
            LlmCorrection.tenant_id == tenant_id,
            LlmCorrection.target_id == row.id,
        )
    ).scalars().one()
    # 本行没有 rule_text/issue_desc 也没传 applicability ⇒ context 如实为空
    # （绝不编造一个没人写过的适用范围）
    assert not (correction.context or "").strip()
    assert "适用范围" not in (correction.context or "")


def test_c6_typo_key_is_rejected_not_silently_dropped(
    client, admin_auth, migrated_db
) -> None:
    """复审阻塞项 1：请求体 ``extra="forbid"`` ⇒ 拼错的键 **422**（曾经 200 + 零写入）。"""

    tenant_id = admin_auth.tenant_id
    rule_set = _rule_set(migrated_db, tenant_id)
    contract = _contract(migrated_db, tenant_id, rule_set.id)
    task = _review_task(migrated_db, tenant_id, contract)
    document = _document(migrated_db, tenant_id, contract)
    row = _review_result(migrated_db, task, document, result="fail", detail=dict(MANUAL))
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "on")
    headers = _auth(client, admin_auth)

    typo = client.patch(
        f"/api/reviews/results/{row.id}/status",
        headers=headers,
        json={"result": "pass", "applicabilty": "this_rule"},  # 少一个 i
    )
    assert typo.status_code == 422, typo.text
    migrated_db.expire_all()
    stored = migrated_db.get(ReviewResult, row.id)
    assert stored.result == "fail"  # 零写入
    assert "human_override" not in (stored.detail or {})

    # 正确拼写仍然通过（守卫不是"一律拒绝"）
    ok = client.patch(
        f"/api/reviews/results/{row.id}/status",
        headers=headers,
        json={"result": "pass", "applicability": "this_rule"},
    )
    assert ok.status_code == 200, ok.text


def test_c5_permission_and_cross_tenant(client, admin_auth, admin_b, viewer_auth, migrated_db) -> None:
    """权限 403 / 跨租户 404 / 未知任务 404（读端点与写端点都查）。"""

    tenant_id = admin_auth.tenant_id
    rule_set = _rule_set(migrated_db, tenant_id)
    contract = _contract(migrated_db, tenant_id, rule_set.id)
    task = _review_task(migrated_db, tenant_id, contract)
    document = _document(migrated_db, tenant_id, contract)
    row = _review_result(migrated_db, task, document, result="fail", detail=dict(MANUAL))
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "on")

    other = client.get(f"/api/reviews/{task.id}/by-rule", headers=_auth(client, admin_b))
    assert other.status_code == 404, other.text
    missing = client.get(f"/api/reviews/{uuid.uuid4()}/by-rule", headers=_auth(client, admin_auth))
    assert missing.status_code == 404, missing.text

    viewer_write = client.patch(
        f"/api/reviews/results/{row.id}/status",
        headers=_auth(client, viewer_auth),
        json={"result": "pass"},
    )
    assert viewer_write.status_code == 403, viewer_write.text
    reader = client.get(f"/api/reviews/{task.id}/by-rule", headers=_auth(client, viewer_auth))
    assert reader.status_code == 200, reader.text


# ============================================================================
# D 组：写面（账本 / action / 唯一写路径）
# ============================================================================


def test_d1_applicability_reaches_the_correction_digest(db) -> None:
    """``applicability`` **真的进纠正账本 context**，且被 ``judge_corrections_digest`` 读到。

    （否则就是死数据 —— 与 E6.4 否决 ``exit_condition`` 的理由同源。）
    """

    tenant, task, document = _world(db, mode="on")
    row = _review_result(
        db,
        task,
        document,
        result="fail",
        detail=dict(MANUAL),
        rule_text="发票金额必须等于报销单金额",
        issue_desc="金额不一致",
    )
    db.commit()

    review_service.update_result_status(
        db,
        tenant.id,
        row.id,
        verdict="pass",
        note="容差内",
        applicability="this_rule",
    )
    db.commit()

    correction = db.execute(
        select(LlmCorrection).where(
            LlmCorrection.tenant_id == tenant.id,
            LlmCorrection.target_id == row.id,
        )
    ).scalars().one()
    assert correction.scope == "review_judge" and correction.field == "result"
    assert "适用范围：this_rule" in (correction.context or "")

    event = db.execute(
        select(CorrectionEvent).where(
            CorrectionEvent.tenant_id == tenant.id,
            CorrectionEvent.subject_ref["target_id"].astext == str(row.id),
        )
    ).scalars().one()
    assert event.human_rationale == "容差内"
    assert event.evidence_refs == [
        {"document_id": str(document.id), "role": "primary"}
    ]

    digest = correction_ledger.judge_corrections_digest(db, tenant.id)
    assert "适用范围：this_rule" in digest, digest
    assert "人工把「不通过」纠正为「通过」" in digest
    assert "人工理由：容差内" in digest
    # 既有内容（规则摘要）仍被回灌
    assert "发票金额必须等于报销单金额" in digest


def test_d2_action_recorded_verbatim_in_status_history(db) -> None:
    """``action`` **逐字**写进 ``status_history`` 末条；无 ``action`` 的入口不伪造该键。"""

    tenant, task, document = _world(db, mode="on")
    waived = _escalation_row(db, task, document, "waive", result="fail", detail=dict(MANUAL))
    plain = _escalation_row(db, task, document, "plain", result="fail", detail=dict(GAP_AWAIT))
    db.commit()

    review_service.update_result_status(
        db, tenant.id, waived.id, status="closed", note="风险豁免", action="waive"
    )
    review_service.update_result_status(db, tenant.id, plain.id, status="confirmed", note="受理")
    db.commit()

    assert waived.status_history[-1]["action"] == "waive"
    assert waived.status_history[-1]["status"] == "closed"
    assert "action" not in plain.status_history[-1]  # 取不到 = 没有这个键（前端显示"未记录"）

    # 落点守卫：没有状态流转就没有"关闭路径"可挂 ⇒ 明拒，绝不静默丢弃
    with pytest.raises(ValueError):
        review_service.update_result_status(
            db, tenant.id, plain.id, verdict="fail", action="waive"
        )
    with pytest.raises(ValueError):
        review_service.update_result_status(
            db, tenant.id, plain.id, status="fixed", applicability="this_rule"
        )
    with pytest.raises(ValueError):
        review_service.update_result_status(
            db, tenant.id, plain.id, status="fixed", action="nope", applicability="everything"
        )


def test_d3_inbox_resolve_forwards_applicability_and_action(
    client, admin_auth, migrated_db
) -> None:
    """收件箱 resolve：``applicability`` 透传（不丢适用范围）；``waive`` 的 action 逐字落库。"""

    tenant_id = admin_auth.tenant_id
    rule_set = _rule_set(migrated_db, tenant_id)
    contract = _contract(migrated_db, tenant_id, rule_set.id)
    task = _review_task(migrated_db, tenant_id, contract)
    document = _document(migrated_db, tenant_id, contract)
    # ⑥ 的身份就是**行 id**（⑤ 按 need 锚折叠，身份不是行 id ⇒ 不用它做 URL）
    manual = _escalation_row(
        migrated_db,
        task,
        document,
        "manual",
        result="unverifiable",
        detail={"manual_review_required": True, "manual_review_reason": "无法核验"},
    )
    other = _escalation_row(
        migrated_db,
        task,
        document,
        "manual2",
        result="unverifiable",
        detail={"manual_review_required": True, "manual_review_reason": "另一条待复核"},
    )
    waived_row = _escalation_row(
        migrated_db,
        task,
        document,
        "manual3",
        result="unverifiable",
        detail={"manual_review_required": True, "manual_review_reason": "准备豁免"},
    )
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "on")
    headers = _auth(client, admin_auth)

    # ① 非改判动作带 applicability ⇒ 422（写了没人读的假数据）
    bad = client.post(
        f"/api/exceptions/inbox/wi1:review_manual_review:{other.id}/resolve",
        headers=headers,
        json={
            "action": "accept_auto_fix",
            "applicability": "tenant",
            "rationale": {"summary": "非改判动作不该带适用范围"},
        },
    )
    assert bad.status_code == 422 and bad.json()["detail"]["error"] == "action_payload_invalid"

    # ① 非法 applicability ⇒ 422
    bad = client.post(
        f"/api/exceptions/inbox/wi1:review_manual_review:{manual.id}/resolve",
        headers=headers,
        json={
            "action": "manual_ast_patch",
            "verdict": "pass",
            "applicability": "nope",
            "rationale": {"summary": "非法适用范围"},
        },
    )
    assert bad.status_code == 422 and bad.json()["detail"]["error"] == "action_payload_invalid"

    # ② 改判 + applicability ⇒ 落库 + 账本回灌
    ok = client.post(
        f"/api/exceptions/inbox/wi1:review_manual_review:{manual.id}/resolve",
        headers=headers,
        json={
            "action": "manual_ast_patch",
            "verdict": "pass",
            "applicability": "this_doc_type",
            "rationale": {"summary": "同类型单据口径一致"},
        },
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["dispatched"][0]["applicability"] == "this_doc_type"
    migrated_db.expire_all()
    stored = migrated_db.get(ReviewResult, manual.id)
    assert (stored.detail or {})["human_override"]["applicability"] == "this_doc_type"
    assert "适用范围：this_doc_type" in correction_ledger.judge_corrections_digest(
        migrated_db, tenant_id
    )

    # ③ ``waive`` ⇒ status=closed + action 逐字进 status_history
    waive = client.post(
        f"/api/exceptions/inbox/wi1:review_manual_review:{waived_row.id}/resolve",
        headers=headers,
        json={"action": "waive", "rationale": {"summary": "风险可接受，予以豁免"}},
    )
    assert waive.status_code == 200, waive.text
    migrated_db.expire_all()
    waived = migrated_db.get(ReviewResult, waived_row.id)
    assert waived.status == "closed"
    assert waived.status_history[-1]["action"] == "waive"


def _calls_to(path: Path, attr: str) -> int:
    """``X(...)`` / ``mod.X(...)`` 两种调用形态都算（E6.1 同口径）。"""

    tree = ast.parse(path.read_text(encoding="utf-8"))
    total = 0
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == attr:
            total += 1
        elif isinstance(func, ast.Attribute) and func.attr == attr:
            total += 1
    return total


def test_d4_single_write_channel_guard() -> None:
    """**写通道唯一**：两页都只调 ``review_service.update_result_status``（AST 守卫 + 反证）。"""

    assert _calls_to(REVIEW_ROUTER_PATH, "update_result_status") == 1
    assert _calls_to(SERVICE_PATH, "update_result_status") == 1
    # 反向自查：守卫有牙 —— 探针里两种调用形态都要被数到
    probe = _TEST_DIR / f"_probe_e65_d4_{uuid.uuid4().hex[:8]}.py"
    probe.write_text(
        "import app.services.review_service as rs\n"
        "def a():\n"
        "    return rs.update_result_status(None, None, None)\n"
        "def b():\n"
        "    return update_result_status(None, None, None)\n",
        encoding="utf-8",
    )
    try:
        assert _calls_to(probe, "update_result_status") == 2
    finally:
        probe.unlink(missing_ok=True)
    # 结果页的写端点：PATCH 路由确实走该函数（不是自己改 ORM 行）
    router_source = REVIEW_ROUTER_PATH.read_text(encoding="utf-8")
    assert "review_service.update_result_status(" in router_source


def test_d5_projection_never_writes(db) -> None:
    """读侧投影**零写**：分类后行/账本/审计都没变（含 ``off`` 与 ``on`` 两档）。"""

    tenant, task, document = _world(db, mode="on")
    row = _review_result(db, task, document, result="fail", detail=dict(MANUAL))
    db.commit()
    before = (row.result, row.status, json.dumps(row.detail, sort_keys=True, default=str))
    history_before = json.dumps(row.status_history or [], sort_keys=True)

    _by_rule(db, tenant.id, task.id)
    _by_doc(db, tenant.id, task.id)
    db.expire_all()
    fresh = db.get(ReviewResult, row.id)
    assert (fresh.result, fresh.status) == before[:2]
    assert json.dumps(fresh.detail, sort_keys=True, default=str) == before[2]
    assert json.dumps(fresh.status_history or [], sort_keys=True) == history_before
    assert (
        db.execute(
            select(LlmCorrection).where(LlmCorrection.target_id == row.id)
        ).scalars().all()
        == []
    )
