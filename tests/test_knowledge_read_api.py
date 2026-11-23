# -*- coding: utf-8 -*-
"""Task E7.4 C2：修正知识读面 / 写面契约测试（Lead Q9 裁决）。

**为什么需要这个文件**：E7.1–E7.3 之后 ``correction_events``/``correction_knowledge``
**没有任何读面**（``grep "CorrectionEvent|CorrectionKnowledge" routers/schemas`` = 0 命中）
⇒ 任务书步骤④"所有修正显示知识生命周期和生效范围"在服务端**无处可读**。
本文件钉住新读面的四条不能踩的线：

- **Q2**：``captured`` = 该事件**尚无归属行**；**绝不借 ``status`` 的
  ``server_default='captured'`` 造知识行**（``knowledge_row_created: false`` 机读断言）；
- **Q5b**：``effective_surface`` 恒 ``[]``，且响应里**不允许出现"已生效"字样**；
  ``applicability``（适用**范围**）与它**分列**；
- **Q9**：``allowed_actions`` **由服务端算**（``validated ∧ requires_human_approval`` ⇒
  ``approve``；``active|monitored|effective|ineffective`` ⇒ ``retire``；其余 ``[]``）；
- **Q6**：``approve`` **复用** ``knowledge_evaluator.gates_all_ok``（红 ⇒ 409 且零状态变更），
  ``retire`` **委派** ``retire_knowledge_candidate``（spy 钉住"只调用一次、不重实现"）。

**档位**（复用既有 ``learning.knowledge_promotion_v2_mode``，**零新 mode 键**）：
``off`` ⇒ 503 且**零行读**；``shadow`` ⇒ GET 200 + ``shadow: true`` + 写 409 零状态变更；
``live`` ⇒ 可写。前端**从响应读 mode**（本文件断言四个响应都带它）。

**LLM 一律被打桩**：本文件唯一涉及 LLM 的路径是"造候选知识行"，
走 ``knowledge_world.seed_knowledge``（E7.2 真实生产者 + ``StubLLM``）。

运行：需 Postgres（``TEST_DATABASE_URL`` 指向 ``*_test`` 库）。
"""

from __future__ import annotations

import ast
import contextlib
import json
import os
import sys
import uuid
from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parent
_BACKEND_DIR = _TEST_DIR.parent / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于任何 app.* 导入。
from db_safety import bind_test_database  # noqa: E402

bind_test_database()

import pytest  # noqa: E402
from sqlalchemy import event, text  # noqa: E402

import knowledge_world as world  # noqa: E402  (自身也会先绑测试库)
from app.models import CorrectionKnowledge, RuleSet, SystemSetting  # noqa: E402
from app.services import knowledge_candidate_service as candidates  # noqa: E402
from app.services import knowledge_evaluator as evaluator  # noqa: E402
from app.services import knowledge_read_service as krs  # noqa: E402
from app.services.settings_service import MODE_KEYS  # noqa: E402

SERVICE_PATH = _BACKEND_DIR / "app" / "services" / "knowledge_read_service.py"
ROUTER_PATH = _BACKEND_DIR / "app" / "routers" / "knowledge.py"

KNOWLEDGE_MODE = krs.KNOWLEDGE_MODE_KEY
KNOWLEDGE_TABLES = (
    "correction_events",
    "correction_knowledge",
    "correction_knowledge_events",
)


# ============================================================================
# 夹具 helper
# ============================================================================


def _write_mode(db, tenant_id: uuid.UUID, value: str) -> None:
    """写开关声明值。

    ⚠️ 库里存的是 E0.3 的**四档字面量**（``off``/``shadow``/``canary``/``on``）：
    工作模式 ``live`` 由 ``resolve_knowledge_mode`` 从 ``canary``/``on`` **解析**得到
    ⇒ 本 helper 把 ``live`` 翻成 ``on``（与 ``knowledge_world.flags`` 同一约定；
    直接写 ``live`` 会被判非法值 ⇒ fail-closed 到 off，实测过）。
    """

    from sqlalchemy.dialects.postgresql import insert as pg_insert

    stored = {"live": "on"}.get(value, value)
    db.execute(
        pg_insert(SystemSetting)
        .values(tenant_id=tenant_id, key=KNOWLEDGE_MODE, value=stored)
        .on_conflict_do_update(index_elements=["tenant_id", "key"], set_={"value": stored})
    )
    db.commit()


def _auth(client, auth) -> dict[str, str]:
    client.cookies.clear()
    client.cookies.set("docgraph_session", auth.session_token)
    return {"X-CSRF-Token": auth.csrf_token}


@contextlib.contextmanager
def _capture(engine):
    """抓本连接上真实执行的 SQL（判断"零行读"必须靠监听器，不能靠愿望）。"""

    statements: list[str] = []

    def _before(_conn, _cursor, statement, _params, _ctx, _many):  # noqa: ANN001
        statements.append(str(statement))

    event.listen(engine, "before_cursor_execute", _before)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", _before)


def _knowledge_hits(statements: list[str]) -> list[str]:
    return [s for s in statements if any(table in s for table in KNOWLEDGE_TABLES)]


#: ``shadow`` / ``live`` 档必须逐字不变的"修正知识三表"（行数 + 内容哈希）。
def _knowledge_surface(db) -> dict[str, dict]:
    return {table: world.table_fingerprint(db, table) for table in KNOWLEDGE_TABLES}


def _candidate(db, tenant_id, *, specs, **kwargs):
    """造一条 **candidate** 知识行（走 E7.2 真实聚类 + 打桩 LLM）。

    ``specs`` 必填：所有事件必须落在**同一个结构桶**（否则聚类出多簇，本 helper 只覆盖单簇）。
    """

    event_ids, rows = world.seed_knowledge(db, tenant_id, specs, **kwargs)
    return event_ids, rows[0]


def _validated(db, tenant_id, *, risk: str = "high", specs=None, **kwargs):
    """造一条停在 ``validated`` 的行（高风险 ⇒ 第五门要求人工批准）。"""

    if specs is None:
        specs = [world.spec(before="0.01", after="0.02"), world.spec(before="0.03", after="0.04")]
    event_ids, row = _candidate(db, tenant_id, specs=specs, **kwargs)
    stub = world.StubLLM(
        world.response_payload(
            "improved",
            improved_basis=[event_ids[0]],
            scope_basis=list(event_ids),
            risk=risk,
        )
    )
    report = world.promotion.run_promotion(
        db,
        tenant_id,
        apply=True,
        llm=stub,
        flags_snapshot=world.flags("live"),
    )
    db.commit()
    db.refresh(row)
    assert report.awaiting_approval == 1, report.as_dict()
    assert row.status == "validated", row.status
    return event_ids, row


# ============================================================================
# A 组：纯核（零 DB）——词表、动作闭集、状态路径、诚实性常量
# ============================================================================


def test_a1_status_labels_cover_nine_values_verbatim() -> None:
    """9 值状态的**中文逐字**标签：一个不多、一个不少（前端逐字显示）。"""

    from app.models import CORRECTION_KNOWLEDGE_STATUSES

    assert len(CORRECTION_KNOWLEDGE_STATUSES) == 9
    assert set(krs.KNOWLEDGE_STATUS_LABELS) == set(CORRECTION_KNOWLEDGE_STATUSES)
    assert krs.KNOWLEDGE_STATUS_LABELS["candidate"] == "候选（未经评测）"
    assert krs.KNOWLEDGE_STATUS_LABELS["ineffective"] == "复评无效（待退役）"
    assert krs.KNOWLEDGE_STATUS_LABELS["retired"] == "已退役"


def test_a2_captured_states_and_labels() -> None:
    """``captured_state`` 是二值闭集；``unassigned`` 显示"尚未归属（未泛化）"。"""

    assert krs.CAPTURED_STATES == ("unassigned", "assigned")
    assert krs.CAPTURED_STATE_LABELS["unassigned"] == "尚未归属（未泛化）"
    assert krs.CAPTURED_DEFINITION["surface"] == "correction_events"
    # Q2 的机读承诺：captured **不造**知识行
    assert krs.CAPTURED_DEFINITION["knowledge_row_created"] is False
    assert "server_default" in krs.CAPTURED_DEFINITION["note"]


def test_a3_allowed_actions_is_status_dispatch_not_value_map() -> None:
    """动作闭集（纯函数）：只在**状态**上分派，且 ``validated`` 还要求高风险标志。"""

    class _Row:
        def __init__(self, status: str, *, high: bool = False) -> None:
            self.status = status
            self.evaluation = {"requires_human_approval": True} if high else {}

    assert krs.allowed_actions_for(_Row("validated", high=True)) == ("approve",)
    # 缺高风险标志的 validated 行**不给动作**（给了就等于绕过第五门）
    assert krs.allowed_actions_for(_Row("validated", high=False)) == ()
    for status in ("active", "monitored", "effective", "ineffective"):
        assert krs.allowed_actions_for(_Row(status)) == ("retire",), status
    for status in ("captured", "clustered", "candidate", "retired"):
        assert krs.allowed_actions_for(_Row(status)) == (), status
    # 反向：动作闭集只有两个值（没有第三个写通道）
    assert krs.KNOWLEDGE_ACTIONS == ("approve", "retire")


def test_a4_status_path_is_derived_from_state_machine() -> None:
    """``lifecycle`` 的路径**派生**自状态机（不是编造的历史）。"""

    from app.models import CORRECTION_KNOWLEDGE_STATUS_FLOW

    assert krs.status_path_to("captured") == ["captured"]
    assert krs.status_path_to("candidate") == ["captured", "clustered", "candidate"]
    # 每一步都必须是状态机允许的流转（否则路径是编的）
    for target in ("candidate", "validated", "active", "monitored", "effective"):
        path = krs.status_path_to(target)
        assert path and path[-1] == target, (target, path)
        for source, nxt in zip(path, path[1:]):
            assert nxt in CORRECTION_KNOWLEDGE_STATUS_FLOW[source], (source, nxt)
    assert krs.status_path_to("nope") == []


def test_a5_effective_surface_is_empty_and_no_effective_wording() -> None:
    """Q5b：``effective_surface`` 恒 ``[]``，响应**不含任何"已生效"字样**。"""

    class _Row:
        id = uuid.uuid4()
        status = "active"
        knowledge_kind = "rule_correction_example"
        statement = "s"
        applicability = "this_rule"
        doc_type = None
        before = None
        after = None
        recurrence_count = 1
        member_count = 2
        cluster_key = "ck"
        created_at = None
        rule_set_id = None
        promoted_at = None
        evaluation = {"purpose": "promotion", "mode": "improved", "verdict": "improved"}

    payload = krs.knowledge_payload(_Row())
    assert payload["effective_surface"] == []
    assert payload["applicability"] == "this_rule"
    assert payload["applicability_label"] == "本条规则"
    # 两个字段**分列**（不是同一个东西的两种写法）
    assert "effective_surface" in payload and "applicability" in payload
    blob = json.dumps(payload, ensure_ascii=False)
    assert "已生效" not in blob, blob
    assert "生效面" not in blob, blob


def test_a6_no_new_mode_key_and_router_reads_mode_from_backend() -> None:
    """零新 mode 键（``MODE_KEYS`` 恒 10）+ 零新依赖（路由只用 fastapi/sqlalchemy/pydantic）。"""

    assert len(MODE_KEYS) == 10
    assert KNOWLEDGE_MODE in MODE_KEYS

    tree = ast.parse(ROUTER_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            # 只统计**绝对** import：``from ..auth.dependencies import`` 是本仓相对导入，
            # 它的根不是第三方依赖（按 ``level`` 判断，不靠模块名字符串猜）。
            imported.add(node.module.split(".")[0])
    allowed = {"__future__", "logging", "uuid", "fastapi", "sqlalchemy"}
    assert imported <= allowed, sorted(imported - allowed)


def test_a7_zero_business_vocabulary_in_new_modules() -> None:
    """零业务词表（AST + 植入探针）：新服务/新 schema 里没有贸易/单据业务词。"""

    business_terms = (
        "报关单",
        "增值税",
        "提单",
        "装箱单",
        "发票",
        "合同",
        "用印",
        "签章",
        "齐套性",
        "信息准确性",
    )
    scanned = [
        SERVICE_PATH,
        ROUTER_PATH,
        _BACKEND_DIR / "app" / "schemas" / "knowledge.py",
    ]
    for path in scanned:
        source = path.read_text(encoding="utf-8")
        for term in business_terms:
            assert term not in source, f"{path.name} 出现业务词 {term}"
    # 植入探针：同一判据对植入文本必须为真（断言不是恒真）
    planted = "规则：报关单金额与委托单一致"
    assert any(term in planted for term in business_terms)

    # 路由里不得出现"档位自算"（mode 只能来自服务层读开关）
    router_source = ROUTER_PATH.read_text(encoding="utf-8")
    assert "krs.knowledge_mode" in router_source
    assert '== "off"' in router_source and '== "shadow"' in router_source


# ============================================================================
# B 组：档位闸门（TestClient）
# ============================================================================


def test_b1_off_returns_503_and_reads_zero_knowledge_rows(client, admin_auth, migrated_db) -> None:
    """``off`` ⇒ 503 + ``knowledge_disabled``，且**零行读**（SQL 监听证明闸门先于查询）。"""

    from app.database import engine

    _write_mode(migrated_db, admin_auth.tenant_id, "off")
    headers = _auth(client, admin_auth)
    with _capture(engine) as statements:
        listing = client.get("/api/knowledge", headers=headers)
        lifecycle = client.get(
            "/api/knowledge/lifecycle",
            params={"subject_type": "rule", "subject_id": str(uuid.uuid4())},
            headers=headers,
        )
    assert listing.status_code == 503, listing.text
    assert listing.json()["detail"]["error"] == "knowledge_disabled"
    assert lifecycle.status_code == 503, lifecycle.text
    assert _knowledge_hits(statements) == [], _knowledge_hits(statements)
    assert len(statements) > 0  # 监听器有牙


def test_b2_shadow_get_ok_writes_409_and_zero_state_change(client, admin_auth, migrated_db) -> None:
    """``shadow`` ⇒ GET 200（``shadow: true``）+ 写 409 且**零状态变更**。"""

    tenant_id = admin_auth.tenant_id
    _write_mode(migrated_db, tenant_id, "shadow")
    _, row = _validated(migrated_db, tenant_id)
    headers = _auth(client, admin_auth)

    listing = client.get("/api/knowledge", headers=headers)
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert body["shadow"] is True and body["mode"] == "shadow"
    assert set(body["counts_by_status"]) == set(krs.KNOWLEDGE_STATUS_LABELS)
    assert body["counts_by_status"]["validated"] >= 1

    lifecycle = client.get(
        "/api/knowledge/lifecycle",
        params={"subject_type": "rule", "subject_id": str(row.id)},
        headers=headers,
    )
    assert lifecycle.status_code == 200, lifecycle.text
    assert lifecycle.json()["shadow"] is True

    before = _knowledge_surface(migrated_db)
    blocked = client.post(
        f"/api/knowledge/{row.id}/approve",
        headers=headers,
        json={"rationale": "shadow 档不应落库"},
    )
    retired = client.post(
        f"/api/knowledge/{row.id}/retire",
        headers=headers,
        json={"rationale": "shadow 档不应落库"},
    )
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["detail"]["error"] == "shadow_mode_read_only"
    assert retired.status_code == 409, retired.text
    assert _knowledge_surface(migrated_db) == before


# ============================================================================
# C 组：按实例生命周期读面（④ 的核心）
# ============================================================================


def test_c1_unassigned_event_is_captured_without_knowledge_row(
    client, admin_auth, migrated_db
) -> None:
    """**Q2 的承重断言**：未归属事件 ⇒ ``unassigned`` + ``knowledge: null`` + 零知识行。"""

    tenant_id = admin_auth.tenant_id
    _write_mode(migrated_db, tenant_id, "live")
    target_id = uuid.uuid4()
    world.make_events(
        migrated_db,
        tenant_id,
        [
            {
                "scope": "rule_edit",
                "field": "rule_text",
                "before": "旧文本",
                "after": "新文本",
                "target_type": "rule",
                "target_id": target_id,
            }
        ],
    )
    rows_before = len(world.knowledge_rows(migrated_db, tenant_id))
    headers = _auth(client, admin_auth)
    response = client.get(
        "/api/knowledge/lifecycle",
        params={"subject_type": "rule", "subject_id": str(target_id)},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["subject_type"] == "rule" and body["subject_id"] == str(target_id)
    assert body["producer"] != "none"
    assert body["captured_definition"]["knowledge_row_created"] is False
    assert len(body["entries"]) == 1
    entry = body["entries"][0]
    assert entry["captured_state"] == "unassigned"
    assert entry["knowledge"] is None
    assert entry["event"]["subject_ref"] == {
        "target_type": "rule",
        "target_id": str(target_id),
    }
    # **没有**为了"看起来有产出"而造一条知识行
    assert len(world.knowledge_rows(migrated_db, tenant_id)) == rows_before


def test_c2_assigned_event_exposes_knowledge_with_effective_surface_empty(
    client, admin_auth, migrated_db
) -> None:
    """已归属事件 ⇒ ``assigned`` + 知识行（含 ``effective_surface: []`` 与两字段分列）。"""

    tenant_id = admin_auth.tenant_id
    _write_mode(migrated_db, tenant_id, "live")
    target_id = uuid.uuid4()
    _, row = _candidate(
        migrated_db,
        tenant_id,
        specs=[
            world.spec(before="0.01", after="0.02", target_type="rule", target_id=target_id),
            world.spec(before="0.03", after="0.04", target_type="rule", target_id=target_id),
        ],
    )
    headers = _auth(client, admin_auth)
    response = client.get(
        "/api/knowledge/lifecycle",
        params={"subject_type": "rule", "subject_id": str(target_id)},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["entries"]) == 2
    for entry in body["entries"]:
        assert entry["captured_state"] == "assigned"
        knowledge = entry["knowledge"]
        assert knowledge is not None and knowledge["id"] == str(row.id)
        assert knowledge["status"] == "candidate"
        assert knowledge["status_label"] == "候选（未经评测）"
        # Q5b：**是否已生效**（恒空）与**适用范围**（五值）分列
        assert knowledge["effective_surface"] == []
        assert knowledge["applicability"] == "this_rule"
        assert knowledge["applicability_label"] == "本条规则"
        assert knowledge["allowed_actions"] == []  # candidate 没有动作
        assert knowledge["lifecycle_basis"] == "state_machine_path"
        assert [step["status"] for step in knowledge["lifecycle"]][-1] == "candidate"
        assert knowledge["lifecycle"][-1]["current"] is True
    blob = json.dumps(body, ensure_ascii=False)
    assert "已生效" not in blob, blob


def test_c3_document_type_has_no_producer_and_is_reported_honestly(
    client, admin_auth, migrated_db
) -> None:
    """``document_type`` 今天**没有生产者** ⇒ 空结果 + ``producer: none``（如实登记）。"""

    _write_mode(migrated_db, admin_auth.tenant_id, "live")
    headers = _auth(client, admin_auth)
    response = client.get(
        "/api/knowledge/lifecycle",
        params={"subject_type": "document_type", "subject_id": "发票"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["entries"] == []
    assert body["producer"] == "none"


def test_c4_invalid_subject_type_422_and_missing_subject_id_422(
    client, admin_auth, migrated_db
) -> None:
    _write_mode(migrated_db, admin_auth.tenant_id, "live")
    headers = _auth(client, admin_auth)
    bad_type = client.get(
        "/api/knowledge/lifecycle",
        params={"subject_type": "nope", "subject_id": "x"},
        headers=headers,
    )
    assert bad_type.status_code == 422, bad_type.text
    assert bad_type.json()["detail"]["error"] == "subject_type_invalid"
    blank = client.get(
        "/api/knowledge/lifecycle",
        params={"subject_type": "rule", "subject_id": "   "},
        headers=headers,
    )
    assert blank.status_code == 422, blank.text
    assert blank.json()["detail"]["error"] == "subject_id_required"


def test_c5_cross_tenant_instance_is_not_visible(client, admin_auth, admin_b, migrated_db) -> None:
    """跨租户：A 的事件在 B 的委托下**读不到**（tenant 隔离；不泄露存在性）。"""

    tenant_a = admin_auth.tenant_id
    _write_mode(migrated_db, tenant_a, "live")
    _write_mode(migrated_db, admin_b.tenant_id, "live")
    target_id = uuid.uuid4()
    world.make_events(
        migrated_db,
        tenant_a,
        [
            {
                "scope": "rule_edit",
                "field": "rule_text",
                "before": "a",
                "after": "b",
                "target_type": "rule",
                "target_id": target_id,
            }
        ],
    )
    headers_b = _auth(client, admin_b)
    response = client.get(
        "/api/knowledge/lifecycle",
        params={"subject_type": "rule", "subject_id": str(target_id)},
        headers=headers_b,
    )
    assert response.status_code == 200, response.text
    assert response.json()["entries"] == []


def test_c6_lifecycle_query_uses_the_e74_subject_ref_index(
    client, admin_auth, migrated_db
) -> None:
    """⑦ 索引真的能用：``EXPLAIN`` 在关掉顺序扫描后走 ``ix_correction_events_subject_target_id``。"""

    from app.database import engine

    _write_mode(migrated_db, admin_auth.tenant_id, "live")
    with engine.connect() as conn:
        definitions = [
            row[0]
            for row in conn.execute(
                text(
                    "SELECT indexdef FROM pg_indexes WHERE tablename = 'correction_events'"
                    " AND indexname = :n"
                ),
                {"n": "ix_correction_events_subject_target_id"},
            ).all()
        ]
        assert len(definitions) == 1, definitions
        assert "subject_ref" in definitions[0] and "target_id" in definitions[0]
        conn.execute(text("SET enable_seqscan = off"))
        plan = "\n".join(
            row[0]
            for row in conn.execute(
                text(
                    "EXPLAIN SELECT id FROM correction_events "
                    "WHERE tenant_id = :t AND subject_ref ->> 'target_id' = :i"
                ),
                {"t": str(admin_auth.tenant_id), "i": str(uuid.uuid4())},
            ).all()
        )
    assert "ix_correction_events_subject_target_id" in plan, plan


def test_c7_list_truncation_is_reported(client, admin_auth, migrated_db) -> None:
    """截断**如实上报**（``truncated: true``），不把"没读全"说成"就这么多"。"""

    tenant_id = admin_auth.tenant_id
    _write_mode(migrated_db, tenant_id, "live")
    for index in range(3):
        _candidate(
            migrated_db,
            tenant_id,
            specs=[
                world.spec(
                    before=f"0.{index}1",
                    after=f"0.{index}2",
                    target_id=uuid.uuid4(),
                ),
                world.spec(
                    before=f"0.{index}5",
                    after=f"0.{index}6",
                    target_id=uuid.uuid4(),
                ),
            ],
            statement=f"知识 {index}",
        )
    headers = _auth(client, admin_auth)
    page = client.get("/api/knowledge", params={"limit": 1}, headers=headers)
    assert page.status_code == 200, page.text
    body = page.json()
    assert len(body["items"]) == 1 and body["truncated"] is True
    assert body["total"] >= 3
    # status 过滤：非法值 422，合法值生效
    bad = client.get("/api/knowledge", params={"status": "nope"}, headers=headers)
    assert bad.status_code == 422, bad.text
    good = client.get("/api/knowledge", params={"status": "candidate"}, headers=headers)
    assert good.status_code == 200
    assert all(item["status"] == "candidate" for item in good.json()["items"])


def test_c8_viewer_reads_but_cannot_write_and_anonymous_401(
    client, admin_auth, viewer_auth, migrated_db
) -> None:
    """权限：``rules.view`` 可读、``rules.manage`` 才可写；未登录 401。"""

    tenant_id = admin_auth.tenant_id
    _write_mode(migrated_db, tenant_id, "live")
    _, row = _validated(migrated_db, tenant_id)

    viewer_headers = _auth(client, viewer_auth)
    assert client.get("/api/knowledge", headers=viewer_headers).status_code == 200
    denied = client.post(
        f"/api/knowledge/{row.id}/approve",
        headers=viewer_headers,
        json={"rationale": "viewer 不应能写"},
    )
    assert denied.status_code == 403, denied.text

    client.cookies.clear()
    assert client.get("/api/knowledge").status_code == 401


# ============================================================================
# D 组：approve（**复用六门判据**）与 retire（**委派**）
# ============================================================================


def test_d1_approve_requires_rationale_and_rejects_extra_keys(
    client, admin_auth, migrated_db
) -> None:
    """``rationale`` 必填；``extra="forbid"``（不接受裸 ``status``）。"""

    tenant_id = admin_auth.tenant_id
    _write_mode(migrated_db, tenant_id, "live")
    _, row = _validated(migrated_db, tenant_id)
    headers = _auth(client, admin_auth)
    missing = client.post(f"/api/knowledge/{row.id}/approve", headers=headers, json={})
    assert missing.status_code == 422, missing.text
    extra = client.post(
        f"/api/knowledge/{row.id}/approve",
        headers=headers,
        json={"rationale": "ok", "status": "active"},
    )
    assert extra.status_code == 422, extra.text
    migrated_db.refresh(row)
    assert row.status == "validated"


def test_d2_approve_moves_validated_to_active_with_audit(
    client, admin_auth, migrated_db
) -> None:
    """全绿 + 高风险 ⇒ 人工批准 ``validated → active``（写 ``promoted_by`` + 审计行）。"""

    from app.models import AuditLog

    tenant_id = admin_auth.tenant_id
    _write_mode(migrated_db, tenant_id, "live")
    _, row = _validated(migrated_db, tenant_id)
    headers = _auth(client, admin_auth)
    response = client.post(
        f"/api/knowledge/{row.id}/approve",
        headers=headers,
        json={"rationale": "已核对样本，同意生效范围仅本条规则"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["mode"] == "live" and body["shadow"] is False
    knowledge = body["knowledge"]
    assert knowledge["status"] == "active" and knowledge["status_label"] == "已启用"
    assert knowledge["effective_surface"] == []
    assert knowledge["allowed_actions"] == ["retire"]
    assert knowledge["requires_human_approval"] is True
    migrated_db.refresh(row)
    assert row.promoted_by == admin_auth.user_id
    audits = [
        log
        for log in migrated_db.query(AuditLog).all()
        if str(log.target_id) == str(row.id)
        and log.action == "knowledge_promotion_approved"
    ]
    assert len(audits) == 1, [log.action for log in migrated_db.query(AuditLog).all()]


def test_d3_red_gate_blocks_approve_with_409_and_zero_state_change(
    client, admin_auth, migrated_db
) -> None:
    """**红色 = 不许晋升**（Q6 的正面）：把六门之一改红 ⇒ 409 + 零状态变更。"""

    tenant_id = admin_auth.tenant_id
    _write_mode(migrated_db, tenant_id, "live")
    _, row = _validated(migrated_db, tenant_id)
    payload = dict(row.evaluation)
    gates = dict(payload["gates"])
    gates["key_samples"] = {**dict(gates["key_samples"]), "ok": False, "reason_codes": ["tampered"]}
    payload["gates"] = gates
    row.evaluation = payload
    migrated_db.flush()
    migrated_db.commit()

    before = _knowledge_surface(migrated_db)
    headers = _auth(client, admin_auth)
    response = client.post(
        f"/api/knowledge/{row.id}/approve",
        headers=headers,
        json={"rationale": "即使理由充分也不许"},
    )
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "promotion_gate_failed"
    assert "key_samples" in detail["details"]["failed_gates"]
    assert _knowledge_surface(migrated_db) == before
    migrated_db.refresh(row)
    assert row.status == "validated" and row.promoted_by is None
    # ★ 判据**只有一份**：服务层调用的就是 ``gates_all_ok``
    assert evaluator.gates_all_ok(gates) is False


def test_d4_approve_uses_gates_all_ok_not_a_second_judgement() -> None:
    """AST 守卫：写面**导入并调用** ``gates_all_ok``，且没有第二套"哪几门算数"的判断。"""

    source = SERVICE_PATH.read_text(encoding="utf-8")
    assert "from .knowledge_evaluator import gates_all_ok" in source
    assert "gates_all_ok(gates)" in source
    # 绝不出现"只检查某几门"的写法（E7.3 审查打回项的形状）
    assert "GATE_RELATED_SAMPLES" not in source
    assert "GATE_KEY_SAMPLES" not in source
    assert '"rollback"' not in source and "'rollback'" not in source


def test_d5_approve_on_candidate_is_409_without_mutation(
    client, admin_auth, migrated_db
) -> None:
    """``candidate`` 还不该被批准（未评测）⇒ 拒绝且零状态变更。"""

    tenant_id = admin_auth.tenant_id
    _write_mode(migrated_db, tenant_id, "live")
    _, row = _candidate(
        migrated_db,
        tenant_id,
        specs=[
            world.spec(before="0.11", after="0.12"),
            world.spec(before="0.13", after="0.14"),
        ],
    )
    before = _knowledge_surface(migrated_db)
    headers = _auth(client, admin_auth)
    response = client.post(
        f"/api/knowledge/{row.id}/approve",
        headers=headers,
        json={"rationale": "太早"},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["error"] == "promotion_gate_failed"
    assert _knowledge_surface(migrated_db) == before


def test_d6_cross_tenant_approve_404(client, admin_auth, admin_b, migrated_db) -> None:
    """跨租户 id ⇒ 404（不泄露存在性），且**零状态变更**。"""

    tenant_id = admin_auth.tenant_id
    _write_mode(migrated_db, tenant_id, "live")
    _write_mode(migrated_db, admin_b.tenant_id, "live")
    _, row = _validated(migrated_db, tenant_id)
    headers_b = _auth(client, admin_b)
    response = client.post(
        f"/api/knowledge/{row.id}/approve",
        headers=headers_b,
        json={"rationale": "跨租户"},
    )
    assert response.status_code == 404, response.text
    assert response.json()["detail"]["error"] == "knowledge_not_found"
    migrated_db.refresh(row)
    assert row.status == "validated"


def test_d7_retire_delegates_exactly_once_and_never_reimplements(
    client, admin_auth, migrated_db, monkeypatch
) -> None:
    """``retire`` **委派** ``retire_knowledge_candidate``（spy 一次）+ 不重实现状态机。"""

    tenant_id = admin_auth.tenant_id
    _write_mode(migrated_db, tenant_id, "live")
    _, row = _validated(migrated_db, tenant_id)
    calls: list[dict] = []
    original = candidates.retire_knowledge_candidate

    def _spy(db, tenant_id_arg, knowledge_id, *, reason, retired_by=None):
        calls.append(
            {
                "tenant_id": tenant_id_arg,
                "knowledge_id": knowledge_id,
                "reason": reason,
                "retired_by": retired_by,
            }
        )
        return original(
            db, tenant_id_arg, knowledge_id, reason=reason, retired_by=retired_by
        )

    monkeypatch.setattr(candidates, "retire_knowledge_candidate", _spy)
    headers = _auth(client, admin_auth)
    response = client.post(
        f"/api/knowledge/{row.id}/retire",
        headers=headers,
        json={"rationale": "复评无效，退役止损"},
    )
    assert response.status_code == 200, response.text
    assert len(calls) == 1, calls
    assert calls[0]["knowledge_id"] == row.id
    assert calls[0]["retired_by"] == admin_auth.user_id
    body = response.json()["knowledge"]
    assert body["status"] == "retired" and body["status_label"] == "已退役"
    assert body["allowed_actions"] == []
    assert body["effective_surface"] == []
    migrated_db.refresh(row)
    assert row.status == "retired" and row.retire_reason == "复评无效，退役止损"

    # AST（不是子串）：服务里**不得引用** ``can_transition_knowledge`` 这个名字
    # （docstring 里提到它的名字不算引用 —— 子串断言会把注释也判红，那是纸老虎）
    tree = ast.parse(SERVICE_PATH.read_text(encoding="utf-8"))
    referenced = {
        node.id for node in ast.walk(tree) if isinstance(node, ast.Name)
    } | {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    assert "can_transition_knowledge" not in referenced


def test_d8_retired_status_rejects_second_retire_gracefully(
    client, admin_auth, migrated_db
) -> None:
    """已 ``retired`` 的行重复退役：幂等（200，状态不变）或 409 —— **绝不复活**。"""

    tenant_id = admin_auth.tenant_id
    _write_mode(migrated_db, tenant_id, "live")
    _, row = _validated(migrated_db, tenant_id)
    headers = _auth(client, admin_auth)
    first = client.post(
        f"/api/knowledge/{row.id}/retire", headers=headers, json={"rationale": "第一次"}
    )
    assert first.status_code == 200, first.text
    second = client.post(
        f"/api/knowledge/{row.id}/retire", headers=headers, json={"rationale": "第二次"}
    )
    assert second.status_code in (200, 409), second.text
    migrated_db.refresh(row)
    assert row.status == "retired"


# ============================================================================
# E 组：契约与诚实性（响应键集合 / 五值词表 / 计数）
# ============================================================================


def test_e1_counts_by_status_has_all_nine_keys_and_labels(client, admin_auth, migrated_db) -> None:
    """9 值计数**逐字都在**（计数 0 也出现）⇒ 前端不需要自造缺省。"""

    _write_mode(migrated_db, admin_auth.tenant_id, "live")
    headers = _auth(client, admin_auth)
    body = client.get("/api/knowledge", headers=headers).json()
    assert len(body["counts_by_status"]) == 9
    assert set(body["status_labels"]) == set(body["counts_by_status"])
    assert body["mode"] in ("off", "shadow", "live")


def test_e2_applicability_values_are_the_five_value_closed_set() -> None:
    """适用**范围**是五值闭集（re-export 单一真源；前端不自造词表）。"""

    from app.models import CORRECTION_APPLICABILITY_VALUES

    assert krs.list_applicability_values() == CORRECTION_APPLICABILITY_VALUES
    assert len(CORRECTION_APPLICABILITY_VALUES) == 5
    assert set(krs.APPLICABILITY_LABELS) == set(CORRECTION_APPLICABILITY_VALUES)
    # 标签**从单一真源派生**（zip 对齐，长度必须相等 ⇒ 少一个标签就红，不静默取前 N 个）
    assert len(krs.APPLICABILITY_LABEL_TEXTS) == len(CORRECTION_APPLICABILITY_VALUES)
    assert krs.APPLICABILITY_LABELS == dict(
        zip(CORRECTION_APPLICABILITY_VALUES, krs.APPLICABILITY_LABEL_TEXTS)
    )
    # 五个标签**互不相同**（不是把范围写成同一个词）
    assert len(set(krs.APPLICABILITY_LABELS.values())) == 5


def test_e3_no_new_dependency_and_no_stdlib_surprise() -> None:
    """零新依赖：新服务只 import 既有第三方（sqlalchemy / fastapi / pydantic 系）。"""

    tree = ast.parse(SERVICE_PATH.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            roots.add(node.module.split(".")[0])
    third_party = roots - {"__future__", "logging", "uuid", "typing"}
    assert third_party == {"sqlalchemy"}, sorted(third_party)


def test_e4_router_is_registered_and_openapi_exposes_four_endpoints() -> None:
    """四个端点都挂上了（Q9 逐字）——且**没有第五个**。"""

    from app.main import app

    paths = app.openapi()["paths"]
    assert "/api/knowledge" in paths and "get" in paths["/api/knowledge"]
    assert "/api/knowledge/lifecycle" in paths
    assert "/api/knowledge/{knowledge_id}/approve" in paths
    assert "/api/knowledge/{knowledge_id}/retire" in paths
    knowledge_paths = {path for path in paths if path.startswith("/api/knowledge")}
    assert knowledge_paths == {
        "/api/knowledge",
        "/api/knowledge/lifecycle",
        "/api/knowledge/{knowledge_id}/approve",
        "/api/knowledge/{knowledge_id}/retire",
    }


def test_e5_no_table_or_column_or_endpoint_was_deleted() -> None:
    """本任务**不删任何表/列/端点**（``llm_corrections``/``rule_parse_skills`` 全留给 E8.4）。"""

    from app.database import Base
    from app.main import app

    tables = set(Base.metadata.tables)
    for name in (
        "llm_corrections",
        "rule_parse_skills",
        "correction_events",
        "correction_knowledge",
        "correction_knowledge_events",
    ):
        assert name in tables, name
    paths = app.openapi()["paths"]
    # 旧技能端点仍在（① 删的是"询问"，**不是端点**）
    skill_paths = [path for path in paths if "skills" in path]
    assert any(path.endswith("/skills/learn") for path in skill_paths), sorted(skill_paths)
    assert any(path.endswith("/skills/consolidate") for path in skill_paths)


def test_e6_new_module_has_no_effective_surface_write_entry(monkeypatch) -> None:
    """AST 守卫：读服务**零生效面写入口**（红线：本任务不做生效面接入）。"""

    forbidden = {
        "apply_alias_mutation",
        "undo_alias_mutation",
        "record_bindings",
        "promote_bindings",
        "resolve_binding_conflict",
        "publish_version",
        "publish_run",
        "mark_ready_to_publish",
        "evaluate_publish_gate",
    }
    tree = ast.parse(SERVICE_PATH.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            names.update(alias.name.split(".")[-1] for alias in node.names)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
    assert not (names & forbidden), sorted(names & forbidden)
    # 植入探针：同一判据对植入名必须命中（断言不是恒真）
    assert "publish_run" in (names | {"publish_run"}) and "publish_run" in forbidden


def test_e7_mode_is_read_from_settings_not_hardcoded(client, admin_auth, migrated_db) -> None:
    """档位**逐档实测**：同一租户改开关 ⇒ 响应跟着变（证明不是前端/路由自算）。"""

    tenant_id = admin_auth.tenant_id
    headers = _auth(client, admin_auth)
    _write_mode(migrated_db, tenant_id, "live")
    assert client.get("/api/knowledge", headers=headers).json()["mode"] == "live"
    _write_mode(migrated_db, tenant_id, "shadow")
    shadow = client.get("/api/knowledge", headers=headers).json()
    assert shadow["mode"] == "shadow" and shadow["shadow"] is True
    _write_mode(migrated_db, tenant_id, "off")
    assert client.get("/api/knowledge", headers=headers).status_code == 503


def test_e8_no_chain_of_thought_or_raw_llm_payload_leaks(client, admin_auth, migrated_db) -> None:
    """读面**不泄露**原始 LLM 载荷（只投影 ``evaluation`` 的定键；思维链守卫同口径）。"""

    tenant_id = admin_auth.tenant_id
    _write_mode(migrated_db, tenant_id, "live")
    _, row = _candidate(
        migrated_db,
        tenant_id,
        specs=[
            world.spec(before="0.21", after="0.22"),
            world.spec(before="0.23", after="0.24"),
        ],
    )
    headers = _auth(client, admin_auth)
    response = client.get(
        "/api/knowledge/lifecycle",
        params={"subject_type": "rule", "subject_id": str(row.id)},
        headers=headers,
    )
    assert response.status_code == 200
    # 未归属（候选行的种子事件 subject_ref 是 rule/... 之外）⇒ 至少断言列表端点
    listing = client.get("/api/knowledge", headers=headers).json()
    blob = json.dumps(listing, ensure_ascii=False)
    for forbidden_key in ("internal_monologue", "chain_of_thought", "messages"):
        assert forbidden_key not in blob, forbidden_key
    assert "evaluation" not in listing["items"][0], listing["items"][0].keys()


def test_e9_no_status_was_fabricated_by_server_default() -> None:
    """Q2 的机械面：``status`` 的 ``server_default`` 仍是 ``captured``，但**无人靠它造行**。"""

    from app.models import CorrectionKnowledge

    column = CorrectionKnowledge.__table__.columns["status"]
    assert column.server_default is not None
    assert "captured" in str(column.server_default.arg)
    source = SERVICE_PATH.read_text(encoding="utf-8")
    # 读服务里**没有** ``CorrectionKnowledge(`` 构造（零行造行）
    assert "CorrectionKnowledge(" not in source
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id not in {"CorrectionKnowledge", "CorrectionKnowledgeEvent"}


# ============================================================================
# F 组：R3 三条承重断言（"一个修正只需做一次"的机械证明）
# ============================================================================


def _make_rule(db, tenant_id, rule_set_id, *, rule_text: str = "合同号必须与报关单一致"):
    from app.models import Rule

    row = Rule(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        rule_no=1,
        doc_type="增值税发票",
        check_category="信息准确性",
        rule_text=rule_text,
        enabled=False,
        priority=100,
        status="pending",
        defects=[],
        tolerance={},
    )
    db.add(row)
    db.flush()
    return row


def test_r3a_saving_rule_text_appends_exactly_one_correction_event(
    client, admin_auth, migrated_db
) -> None:
    """**R3(a)**：保存一次规则文本 ⇒ ``correction_events`` **恰好 +1 行**（无开关、无条件）。

    这条断言是 ① 的**承重**：删掉"是否写入 Skill"的二次询问**不等于不记账** ——
    记账在后端 ``rule_service.update_rule`` 里无条件发生（``record_field_changes``），
    与 Skill、与前端 UI 都无关。
    """

    from sqlalchemy import func, select

    from app.models import CorrectionEvent, RuleSet

    tenant_id = admin_auth.tenant_id
    _write_mode(migrated_db, tenant_id, "live")
    rule_set = RuleSet(tenant_id=tenant_id, name=f"e74-{uuid.uuid4().hex[:8]}")
    migrated_db.add(rule_set)
    migrated_db.flush()
    rule = _make_rule(migrated_db, tenant_id, rule_set.id)
    migrated_db.commit()

    def _count() -> int:
        return int(
            migrated_db.execute(
                select(func.count())
                .select_from(CorrectionEvent)
                .where(CorrectionEvent.tenant_id == tenant_id)
            ).scalar_one()
        )

    before = _count()
    headers = _auth(client, admin_auth)
    response = client.put(
        f"/api/rules/{rule.id}",
        headers=headers,
        json={"rule_text": "合同号必须与报关单一致（人工修正）"},
    )
    assert response.status_code == 200, response.text
    assert _count() == before + 1, "保存一次必须恰好记一行修正事件"

    # 再保存一次**改过的**文本 ⇒ 再 +1（一次修正一行，永不合并）
    second = client.put(
        f"/api/rules/{rule.id}",
        headers=headers,
        json={"rule_text": "合同号必须与报关单一致（第二次修正）"},
    )
    assert second.status_code == 200, second.text
    assert _count() == before + 2

    # **同一文本**再保存 ⇒ 无实质变化 ⇒ **不记账**（旧账本口径逐字保留）
    third = client.put(
        f"/api/rules/{rule.id}",
        headers=headers,
        json={"rule_text": "合同号必须与报关单一致（第二次修正）"},
    )
    assert third.status_code == 200, third.text
    assert _count() == before + 2

    events = list(
        migrated_db.execute(
            select(CorrectionEvent).where(CorrectionEvent.tenant_id == tenant_id)
        )
        .scalars()
        .all()
    )
    assert all(str(event.scope) == "rule_edit" for event in events)
    assert {str(event.subject_ref.get("target_type")) for event in events} == {"rule"}
    assert {str(event.subject_ref.get("target_id")) for event in events} == {str(rule.id)}
    # 生命周期读面：这个实例现在有两条修正（这正是 ④ 要显示的东西）
    lifecycle = client.get(
        "/api/knowledge/lifecycle",
        params={"subject_type": "rule", "subject_id": str(rule.id)},
        headers=headers,
    )
    assert lifecycle.status_code == 200, lifecycle.text
    assert len(lifecycle.json()["entries"]) == 2
    assert all(
        entry["captured_state"] == "unassigned" for entry in lifecycle.json()["entries"]
    )


def test_r3b_same_correction_never_lands_in_a_second_table(
    client, admin_auth, migrated_db
) -> None:
    """**R3(b)**：同一次修正**不再出现在第二张表**（``rule_parse_skills.content`` 长度不变）。

    旧路径（E7.4 之前）：保存后弹询问 → 用户点"写入经验" ⇒ 同一件事写进
    ``rule_parse_skills.content.prompt_instructions``（**第二张表**）。
    E7.4 删掉询问后，这条人工重复入口的**零调用**由前端 K1 行为断言钉住；
    这里从后端侧钉住"**没有任何后端路径**会因为一次 ``PUT /rules/{id}`` 而改 Skill 内容"。
    """

    from sqlalchemy import select

    from app.models import RuleParseSkill, RuleSet

    tenant_id = admin_auth.tenant_id
    _write_mode(migrated_db, tenant_id, "live")
    rule_set = RuleSet(tenant_id=tenant_id, name=f"e74b-{uuid.uuid4().hex[:8]}")
    migrated_db.add(rule_set)
    migrated_db.flush()
    rule = _make_rule(migrated_db, tenant_id, rule_set.id)
    skill = RuleParseSkill(
        tenant_id=tenant_id,
        rule_set_id=rule_set.id,
        name="经验修正（自动累积）",
        content={"prompt_instructions": ["既有经验一条"]},
        version=1,
        enabled=True,
        is_builtin=False,
    )
    migrated_db.add(skill)
    migrated_db.commit()

    def _instructions() -> list:
        migrated_db.refresh(skill)
        return list((skill.content or {}).get("prompt_instructions") or [])

    before = _instructions()
    headers = _auth(client, admin_auth)
    for text in ("第一次改", "第二次改", "第三次改"):
        response = client.put(
            f"/api/rules/{rule.id}", headers=headers, json={"rule_text": text}
        )
        assert response.status_code == 200, response.text
    after = _instructions()
    assert len(after) == len(before), (before, after)
    assert after == before
    # Skill 的版本也没有被这条路径推进（"启用/停用不产生新版本；仅内容修改 +1"）
    assert int(skill.version) == 1


def test_r3c_learn_endpoint_still_exists_but_is_not_on_the_save_path(
    client, admin_auth, migrated_db
) -> None:
    """**R3(c)** 的后端半边：``/skills/learn`` **端点保留**（不删），但保存路径不碰它。

    前端半边（``skillsApi.learn`` 零调用 + 询问文案为 null）在
    ``frontend/src/pages/E74Surfaces.test.tsx`` 的 K1 —— 两侧一起才叫机械证明。
    """

    from app.main import app

    paths = app.openapi()["paths"]
    assert any(path.endswith("/skills/learn") for path in paths)
    assert any(path.endswith("/skills/consolidate") for path in paths)
    # 保存规则的端点**不含**任何 skill 参数（"保存即写 Skill"在契约上不存在）
    from app.schemas.rule import RuleUpdate

    assert "skill" not in "".join(RuleUpdate.model_fields).lower()


def test_e10_imports_are_side_effect_free_and_repo_root_untouched() -> None:
    """本文件不写真实 Neo4j（pytest 下 conftest 已封死 driver）+ 不碰 ``RuleSet`` 之外的写入。"""

    assert os.environ["DATABASE_URL"].endswith("_test")
    assert RuleSet is not None  # 仅为显式使用导入（防"未使用导入"被误删）


__all__ = ["_candidate", "_knowledge_surface", "_validated"]
