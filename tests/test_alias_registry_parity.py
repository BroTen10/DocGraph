# -*- coding: utf-8 -*-
"""Task E8.2 增量 I1（+I2 的读侧取值）：legacy 别名 → 本体注册表。

**这一轮要证明的三件事**（每条都必须是机械判据，不是叙述）：

1. **唯一写入器**：``document_types.aliases`` / ``field_aliases`` 只能经
   ``ontology_resolver.apply_alias_mutation`` 写——回填/租户初始化都过闸门，
   测试用**运行期属性事件**证明"每一次赋值都发生在唯一写入器内部"，并用 S1 扫描
   把生产树的直写面钉成"只剩唯一写入器一个文件"；
2. **对账为空**：``registry_parity_report`` 的三集合（``missing`` / ``extra`` /
   ``mismatch``）在"任取租户 × 内置类型"下全空；反向探针（``/tmp`` 副本删一行别名、
   经唯一写入器删注册表一行）**必须变红**；
3. **来源留痕三处**：审计行 ``metadata.origin == "legacy_seed"``、
   ``document_types.source == "seed"``、``doc_type_alias_sources()`` 真被生产调用
   （调用点：``routers/tenant_audit.list_audit_logs`` 与
   ``ontology_resolver.registry_parity_report``）。

运行（需 Postgres，``TEST_DATABASE_URL`` 指向 ``*_test`` 库）：
    backend/.venv/bin/python -m pytest tests/test_alias_registry_parity.py -q
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from types import SimpleNamespace

_TEST_DIR = Path(__file__).resolve().parent
_BACKEND_DIR = _TEST_DIR.parent / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须在任何 ``app.*`` 导入之前（详见 tests/db_safety.py）。
from db_safety import bind_test_database  # noqa: E402

bind_test_database()

import pytest  # noqa: E402
from sqlalchemy import event, func, select  # noqa: E402

from app import constants as C  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.models import AuditLog, DocumentType, Tenant  # noqa: E402
from app.routers import tenant_audit  # noqa: E402
from app.services import doc_normalizer  # noqa: E402
from app.services import legacy_branch_probe as probe  # noqa: E402
from app.services import ontology_resolver as onto  # noqa: E402
from app.services import refactor_metrics as metrics  # noqa: E402
from app.services.settings_service import MODE_KEYS, seed_tenant_defaults  # noqa: E402
from refactor_metrics_world import World, world  # noqa: E402,F401  （模块级 schema 夹具）


# ============================================================================
# 夹具与工具
# ============================================================================


def _session():
    return SessionLocal()


def _make_tenant(name: str) -> uuid.UUID:
    """建一个独占租户（用例之间靠租户隔离，不靠执行顺序）。"""

    with SessionLocal() as seed:
        tenant = Tenant(name=name, status="active")
        seed.add(tenant)
        seed.commit()
        return tenant.id


def _seed_names() -> list[str]:
    seed = onto.legacy_alias_seed()
    return sorted({*seed["doc_type_aliases"], *seed["field_aliases"]})


def _bare_rows(db, tenant_id: uuid.UUID) -> list[DocumentType]:
    """只建"名字对、别名全空"的注册行（空初始化不是知识写入，S1 口径）。"""

    rows: list[DocumentType] = []
    for name in _seed_names():
        row = DocumentType(
            tenant_id=tenant_id,
            name=name,
            category="required",
            is_required=True,
            key_fields=C.FIELD_TEMPLATES.get(name, []),
            aliases=[],
            field_aliases={},
            source="seed",
            status="active",
        )
        db.add(row)
        rows.append(row)
    db.flush()
    return rows


def _content_hash(db, tenant_id: uuid.UUID) -> str:
    """该租户注册行（名称 + 别名 + 字段别名）的规范化内容摘要。"""

    rows = db.execute(
        select(DocumentType).where(DocumentType.tenant_id == tenant_id)
    ).scalars().all()
    payload = sorted(
        [
            str(row.name),
            list(row.aliases or []),
            dict(row.field_aliases or {}),
        ]
        for row in rows
    )
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _audit_rows(db, tenant_id: uuid.UUID) -> list[AuditLog]:
    return list(
        db.execute(
            select(AuditLog).where(
                AuditLog.tenant_id == tenant_id,
                AuditLog.action == onto.AUDIT_ACTION_ALIAS_MUTATION,
            )
        ).scalars()
    )


# ============================================================================
# I1-① 对账为空（任取租户 × ALL_DOC_TYPES）
# ============================================================================


def test_parity_is_empty_for_every_tenant_and_doc_type(world: World) -> None:
    seed = onto.legacy_alias_seed()
    scope = sorted({*seed["doc_type_aliases"], *seed["field_aliases"]})
    # 种子里的规范名必须都在内置类型清单里（否则"任取 ALL_DOC_TYPES"就落空）
    assert set(scope) <= set(C.ALL_DOC_TYPES), sorted(set(scope) - set(C.ALL_DOC_TYPES))

    with _session() as db:
        for tenant_id in (world.tenant_a, world.tenant_b):
            seed_tenant_defaults(db, tenant_id)
        db.commit()
        for tenant_id in (world.tenant_a, world.tenant_b):
            backfill = onto.backfill_legacy_alias_registry(db, tenant_id=tenant_id)
            db.commit()
            report = onto.registry_parity_report(db, tenant_id=tenant_id)
            assert report.missing == (), report.missing
            assert report.extra == (), report.extra
            assert report.mismatch == (), report.mismatch
            assert report.is_empty() and report.violations() == ()
            assert report.scope == tuple(scope)
            # 注册表完备 ⇒ 没有任何别名还依赖遗留常量表兜底
            assert report.fallback_sources == (), report.fallback_sources
            # ALL_DOC_TYPES 全量：每个内置规范名在注册表语义下都解析成自身（迁移不改口径）
            for name in C.ALL_DOC_TYPES:
                assert doc_normalizer.normalize_doc_type(
                    db, name, tenant_id=tenant_id
                ) == name, name
            # 租户初始化已走闸门 ⇒ 回填本身零新增（幂等）
            assert backfill["added"] == {}, backfill["added"]


def test_parity_reports_unprovisioned_tenant_instead_of_hiding_it(world: World) -> None:
    """没建注册行的租户**如实报红**：回填不新建概念行，也不把缺口吞掉。"""

    tenant_id = _make_tenant("e82-unprovisioned")
    with _session() as db:
        before = db.execute(
            select(func.count(DocumentType.id)).where(
                DocumentType.tenant_id == tenant_id
            )
        ).scalar_one()
        result = onto.backfill_legacy_alias_registry(db, tenant_id=tenant_id)
        db.commit()
        after = db.execute(
            select(func.count(DocumentType.id)).where(
                DocumentType.tenant_id == tenant_id
            )
        ).scalar_one()
        assert before == after == 0
        assert result["added"] == {}
        assert set(result["skipped"].values()) == {"no_registry_row"}
        report = onto.registry_parity_report(db, tenant_id=tenant_id)
        assert not report.is_empty()
        assert all("|doc_type|" in item or "|field|" in item for item in report.missing)


# ============================================================================
# I1-② 回填幂等
# ============================================================================


def test_backfill_is_idempotent(world: World) -> None:
    tenant_id = _make_tenant("e82-idempotent")
    with _session() as db:
        _bare_rows(db, tenant_id)
        db.commit()
        first = onto.backfill_legacy_alias_registry(db, tenant_id=tenant_id)
        db.commit()
        assert first["added"], first
        hash_first = _content_hash(db, tenant_id)
        second = onto.backfill_legacy_alias_registry(db, tenant_id=tenant_id)
        db.commit()
        assert second["added"] == {}
        assert second["audited"] == ()
        assert _content_hash(db, tenant_id) == hash_first
        assert onto.registry_parity_report(db, tenant_id=tenant_id).is_empty()


# ============================================================================
# I1-③ 唯一写入器（运行期属性事件 + S1 扫描双向证明）
# ============================================================================


def test_backfill_writes_through_the_only_writer(world: World, monkeypatch) -> None:
    tenant_id = _make_tenant("e82-only-writer")
    with _session() as db:
        _bare_rows(db, tenant_id)
        db.commit()
        calls = {"n": 0}
        inside = {"value": False}
        original = onto.apply_alias_mutation

        def spy(inner_db, **kwargs):
            calls["n"] += 1
            inside["value"] = True
            try:
                return original(inner_db, **kwargs)
            finally:
                inside["value"] = False

        monkeypatch.setattr(onto, "apply_alias_mutation", spy)
        assignments: list[bool] = []

        def _on_set(target, value, oldvalue, initiator):
            assignments.append(inside["value"])

        event.listen(DocumentType.aliases, "set", _on_set, active_history=True)
        event.listen(DocumentType.field_aliases, "set", _on_set, active_history=True)
        try:
            result = onto.backfill_legacy_alias_registry(db, tenant_id=tenant_id)
        finally:
            event.remove(DocumentType.aliases, "set", _on_set)
            event.remove(DocumentType.field_aliases, "set", _on_set)
        db.commit()
        assert calls["n"] >= 1
        assert result["added"], result
        # 每一次赋值都发生在唯一写入器内部（direct assignment 会是 False）
        assert assignments and all(assignments), assignments

    # 仓库级：生产树零直写，豁免面只剩唯一写入器本身
    assert onto.scan_alias_assignment_violations() == []
    assert onto.ALIAS_ASSIGNMENT_ALLOWED_FILES == frozenset({"ontology_resolver.py"})


def test_row_creation_paths_really_call_the_gate(world: World, monkeypatch) -> None:
    """两个历史直写点**真的**调闸门（不是字符串、不是死代码）：行为探针 + S1 扫描。"""

    from app import database as db_module

    calls = {"n": 0}
    original = onto.apply_legacy_seed_aliases

    def spy(inner_db, **kwargs):
        calls["n"] += 1
        return original(inner_db, **kwargs)

    monkeypatch.setattr(onto, "apply_legacy_seed_aliases", spy)
    seeded = _make_tenant("e82-gate-seed")
    migrated = _make_tenant("e82-gate-migrate")
    with _session() as db:
        seed_tenant_defaults(db, seeded)
        db.commit()
    db_module._migrate_canonical_types(migrated)
    # 两条路径都过闸门（把调用删掉 ⇒ 这里必红）
    assert calls["n"] >= 2, calls
    with _session() as db:
        rows = db.execute(
            select(DocumentType).where(DocumentType.tenant_id == migrated)
        ).scalars().all()
        assert rows and {row.source for row in rows} == {"seed"}
    # 真正的判据：生产树零直写，豁免面只剩唯一写入器本身
    assert onto.scan_alias_assignment_violations() == []
    assert onto.ALIAS_ASSIGNMENT_ALLOWED_FILES == frozenset({"ontology_resolver.py"})


def test_restart_backfill_never_reverts_removals_or_repoints(world: World) -> None:
    """**阻塞回归**：删除 / 改指之后**重启**（两条真实启动路径）⇒ 人的决定不变 + 对账报红。

    种子是"一次性搬运"，**不是每次启动的"重 assert"**：

    - 删除（``apply_alias_mutation(removals=…)``——与 ``undo_alias_mutation`` 逐字同一条
      闸门调用：``origin="resolution"`` + ``resolution_id`` + ``authorized=()``）⇒ 重启后
      **不复活**（迁移账认得出"曾经种过"）；
    - 改指（``origin="binding_promotion"``）⇒ 重启后**不被改回**；
    - 分歧**不静默**：``registry_parity_report`` 报红（``missing`` / ``mismatch``），
      且不新增任何"静默改写"审计。
    """

    from app import database as db_module
    from app.migrations.legacy_alias_seed_backfill import apply_legacy_alias_seed_backfill

    tenant_id = _make_tenant("e82-restart")
    with _session() as db:
        seed_tenant_defaults(db, tenant_id)
        db.commit()
        rows = {
            row.name: row
            for row in db.execute(
                select(DocumentType).where(DocumentType.tenant_id == tenant_id)
            ).scalars()
        }
        customs = rows[C.DOC_CUSTOMS_DECLARATION]
        packing = rows[C.DOC_PACKING_LIST]
        audits_before_edits = len(_audit_rows(db, tenant_id))

        # 删除：报关单（LLM/人撤销别名走的唯一写入器，参数与 undo_alias_mutation 一致）
        onto.apply_alias_mutation(
            db,
            row=customs,
            kind="doc_type",
            origin="resolution",
            resolution_id=uuid.uuid4(),
            resolver_type="human",
            removals=("报关单",),
        )
        # 改指：装箱单 总数量 → 件数（字段绑定晋升语义）
        onto.apply_alias_mutation(
            db,
            row=packing,
            kind="field",
            origin="binding_promotion",
            additions=(("总数量", "件数"),),
            authorized=(("总数量", "件数"),),
        )
        db.commit()
        assert "报关单" not in list(customs.aliases or [])
        # D3 保值：改指只换 ``field``，``aggregate`` 等语义键原样保留
        assert packing.field_aliases["总数量"] == {"field": "件数", "aggregate": "SUM"}
        audits_after_edits = len(_audit_rows(db, tenant_id))

    # ---- 重启：两条真实启动路径都跑一遍 ----
    db_module._migrate_canonical_types(tenant_id)
    apply_legacy_alias_seed_backfill()

    with _session() as db:
        customs = db.execute(
            select(DocumentType).where(
                DocumentType.tenant_id == tenant_id,
                DocumentType.name == C.DOC_CUSTOMS_DECLARATION,
            )
        ).scalars().one()
        packing = db.execute(
            select(DocumentType).where(
                DocumentType.tenant_id == tenant_id,
                DocumentType.name == C.DOC_PACKING_LIST,
            )
        ).scalars().one()
        assert "报关单" not in list(customs.aliases or [])  # 删除没被复活
        assert packing.field_aliases["总数量"] == {
            "field": "件数",
            "aggregate": "SUM",
        }  # 改指没被改回
        # 没有"静默改写"：重启不写任何新的 alias.mutation 审计
        assert len(_audit_rows(db, tenant_id)) == audits_after_edits
        assert audits_after_edits == audits_before_edits
        # 分歧报红（而不是被改回）
        report = onto.registry_parity_report(db, tenant_id=tenant_id)
        assert not report.is_empty(), report.as_payload()
        assert any(item.endswith("|报关单") for item in report.missing), report.missing
        assert f"{tenant_id}|field|总数量|数量|件数" in report.mismatch, report.mismatch


def test_restart_guard_has_teeth(world: World, monkeypatch) -> None:
    """反向探针：抹掉"迁移账"（= 旧行为：每次启动**重 assert**）⇒ 删除**会被静默复活**。

    这条证明上一个用例不是恒真：旧行为下"删除 → 重启 → 别名又回来 + 多 1 条审计"
    （正是审查者 R1 复现的症状）。
    """

    from app.migrations.legacy_alias_seed_backfill import apply_legacy_alias_seed_backfill

    tenant_id = _make_tenant("e82-restart-teeth")
    with _session() as db:
        seed_tenant_defaults(db, tenant_id)
        db.commit()
        customs = db.execute(
            select(DocumentType).where(
                DocumentType.tenant_id == tenant_id,
                DocumentType.name == C.DOC_CUSTOMS_DECLARATION,
            )
        ).scalars().one()
        onto.apply_alias_mutation(
            db,
            row=customs,
            kind="doc_type",
            origin="resolution",
            resolution_id=uuid.uuid4(),
            removals=("报关单",),
        )
        db.commit()
        assert "报关单" not in list(customs.aliases or [])
        audits_before = len(_audit_rows(db, tenant_id))

    monkeypatch.setattr(onto, "_legacy_seed_stamps", lambda *args, **kwargs: set())
    apply_legacy_alias_seed_backfill()

    with _session() as db:
        customs = db.execute(
            select(DocumentType).where(
                DocumentType.tenant_id == tenant_id,
                DocumentType.name == C.DOC_CUSTOMS_DECLARATION,
            )
        ).scalars().one()
        assert "报关单" in list(customs.aliases or [])  # 旧行为：静默复活
        assert len(_audit_rows(db, tenant_id)) == audits_before + 1  # 且多写 1 条审计


def test_new_seed_entries_still_reach_existing_tenants(world: World) -> None:
    """方案 ② 不能把迁移卡死：**已满的老租户**仍能收到"从未种过"的新种子条目。"""

    production = Path(onto.LEGACY_ALIAS_SEED_PATH)
    digest_before = hashlib.sha256(production.read_bytes()).hexdigest()
    tenant_id = _make_tenant("e82-new-seed-entry")
    with _session() as db:
        seed_tenant_defaults(db, tenant_id)
        db.commit()
        assert onto.backfill_legacy_alias_registry(db, tenant_id=tenant_id)["added"] == {}
        data = json.loads(production.read_text(encoding="utf-8"))
        data["doc_type_aliases"][C.DOC_PACKING_LIST].append("打包单")
        data["field_aliases"][C.DOC_CUSTOMS_DECLARATION]["关单编号"] = "报关单号"
        result = onto.backfill_legacy_alias_registry(db, tenant_id=tenant_id, seed=data)
        db.commit()
        assert result["added"] == {
            f"{tenant_id}|doc_type|{C.DOC_PACKING_LIST}": {"打包单": C.DOC_PACKING_LIST},
            f"{tenant_id}|field|{C.DOC_CUSTOMS_DECLARATION}": {"关单编号": "报关单号"},
        }, result["added"]
        packing = db.execute(
            select(DocumentType).where(
                DocumentType.tenant_id == tenant_id,
                DocumentType.name == C.DOC_PACKING_LIST,
            )
        ).scalars().one()
        assert "打包单" in list(packing.aliases or [])
        # 再跑一次：新条目也进迁移账 ⇒ 第二次零新增
        assert onto.backfill_legacy_alias_registry(db, tenant_id=tenant_id, seed=data)[
            "added"
        ] == {}
    assert hashlib.sha256(production.read_bytes()).hexdigest() == digest_before


def test_doc_type_repoint_is_reported_as_mismatch(world: World) -> None:
    """跨行改指：doc_type 别名被搬到别的 active 行 ⇒ ``mismatch``（带真实指向）+ ``missing``。"""

    tenant_id = _make_tenant("e82-doc-repoint")
    with _session() as db:
        seed_tenant_defaults(db, tenant_id)
        db.commit()
        customs = db.execute(
            select(DocumentType).where(
                DocumentType.tenant_id == tenant_id,
                DocumentType.name == C.DOC_CUSTOMS_DECLARATION,
            )
        ).scalars().one()
        other = db.execute(
            select(DocumentType).where(
                DocumentType.tenant_id == tenant_id,
                DocumentType.name == C.DOC_AGENCY_AGREEMENT,
            )
        ).scalars().one()
        assert onto.registry_parity_report(db, tenant_id=tenant_id).is_empty()
        onto.apply_alias_mutation(
            db,
            row=customs,
            kind="doc_type",
            origin="binding_promotion",
            removals=("报关单",),
        )
        onto.apply_alias_mutation(
            db,
            row=other,
            kind="doc_type",
            origin="binding_promotion",
            additions=(("报关单", C.DOC_AGENCY_AGREEMENT),),
            authorized=(("报关单", C.DOC_AGENCY_AGREEMENT),),
        )
        db.commit()
        report = onto.registry_parity_report(db, tenant_id=tenant_id)
        assert not report.is_empty()
        assert f"{tenant_id}|doc_type|{C.DOC_CUSTOMS_DECLARATION}|报关单" in report.missing
        assert (
            f"{tenant_id}|doc_type|报关单|{C.DOC_CUSTOMS_DECLARATION}|{C.DOC_AGENCY_AGREEMENT}"
            in report.mismatch
        ), report.mismatch


# ============================================================================
# I1-④ 来源留痕（三处）
# ============================================================================


def test_backfill_records_legacy_seed_origin(world: World) -> None:
    tenant_id = _make_tenant("e82-origin")
    with _session() as db:
        rows = _bare_rows(db, tenant_id)
        db.commit()
        first = onto.backfill_legacy_alias_registry(db, tenant_id=tenant_id)
        db.commit()
        logs = _audit_rows(db, tenant_id)
        # 每次真实新增恰好 1 条
        assert len(logs) == len(first["added"]) >= 1
        assert set(first["audited"]) == set(first["added"])
        for log in logs:
            assert log.metadata_json["origin"] == "legacy_seed"
            assert log.metadata_json["kind"] in {"doc_type", "field"}
            assert log.metadata_json["added"]
            assert log.target_type == "document_types"
            assert log.target_id is not None
            assert log.result == "success"
        assert {log.metadata_json["kind"] for log in logs} == {"doc_type", "field"}
        # ② 注册行来源标记
        assert {row.source for row in rows} == {"seed"}
        # 幂等重跑不再写审计
        second = onto.backfill_legacy_alias_registry(db, tenant_id=tenant_id)
        db.commit()
        assert second["added"] == {}
        assert len(_audit_rows(db, tenant_id)) == len(logs)


def test_audit_read_side_reports_alias_sources(world: World, monkeypatch) -> None:
    """③ ``doc_type_alias_sources()`` 真被生产调用：审计读侧把来源贴回每条写入。"""

    tenant_id = _make_tenant("e82-audit-read")
    with _session() as db:
        seed_tenant_defaults(db, tenant_id)
        db.commit()
        calls = {"n": 0}
        original = doc_normalizer.doc_type_alias_sources

        def spy(inner_db, tenant=None, *args, **kwargs):
            calls["n"] += 1
            return original(inner_db, tenant, *args, **kwargs)

        monkeypatch.setattr(tenant_audit, "doc_type_alias_sources", spy)
        ctx = SimpleNamespace(tenant=SimpleNamespace(id=tenant_id))
        out = tenant_audit.list_audit_logs(
            action=onto.AUDIT_ACTION_ALIAS_MUTATION,
            actor_user_id=None,
            created_from=None,
            created_to=None,
            offset=0,
            limit=50,
            ctx=ctx,
            db=db,
        )
        assert calls["n"] == 1
        assert out.total >= 1
        by_kind = {
            entry.metadata["kind"]: entry
            for entry in out.items
            if entry.metadata.get("kind")
        }
        doc_items = [item for item in out.items if item.metadata.get("kind") == "doc_type"]
        assert doc_items
        for item in doc_items:
            assert item.metadata["origin"] == "legacy_seed"
        alias_sources = {
            alias: source
            for item in doc_items
            for alias, source in item.metadata["alias_sources"].items()
        }
        # 每一条写入都贴回来源：注册表登记 ⇒ registry
        assert alias_sources["报关单"] == "registry"
        assert alias_sources["海关报关单"] == "registry"
        assert alias_sources["装箱明细"] == "registry"
        # 字段别名不在 doc_type_alias_sources 的覆盖范围内 ⇒ 如实 unknown（不猜来源）
        field_item = by_kind["field"]
        assert set(field_item.metadata["alias_sources"]) == set(field_item.metadata["added"])
        assert set(field_item.metadata["alias_sources"].values()) <= {
            "unknown",
            "registry",
            "legacy_seed",
        }
        # 非别名写入的行保持原样（零分叉）
        other = tenant_audit.list_audit_logs(
            action="settings.update",
            actor_user_id=None,
            created_from=None,
            created_to=None,
            offset=0,
            limit=5,
            ctx=ctx,
            db=db,
        )
        assert all("alias_sources" not in entry.metadata for entry in other.items)


# ============================================================================
# I1-⑤ 字段别名聚合语义逐字保留
# ============================================================================


def test_field_alias_aggregate_survives_backfill(world: World) -> None:
    tenant_id = _make_tenant("e82-field-payload")
    with _session() as db:
        rows = {row.name: row for row in _bare_rows(db, tenant_id)}
        db.commit()
        result = onto.backfill_legacy_alias_registry(db, tenant_id=tenant_id)
        db.commit()
        for canonical, mapping in C.FIELD_ALIASES.items():
            row = rows[canonical]
            db.refresh(row)
            assert dict(row.field_aliases) == dict(mapping), canonical
        packing = rows[C.DOC_PACKING_LIST]
        assert packing.field_aliases["总数量"] == {"field": "数量", "aggregate": "SUM"}
        waybill = rows[C.DOC_WAYBILL]
        assert waybill.field_aliases["总重量"] == {"field": "重量", "aggregate": "SUM"}
        # 闸门的归一视图与审计留痕一致（别名字符串），语义键留在注册表取值里
        added = {
            key.split("|")[-1]: value
            for key, value in result["added"].items()
            if "|field|" in key
        }
        assert added[C.DOC_PACKING_LIST]["总数量"] == "数量"


# ============================================================================
# I1-⑥ 反向探针（有牙）
# ============================================================================


def test_reverse_probe_missing_alias_line_turns_red(world: World) -> None:
    """``/tmp`` 副本删一行别名 ⇒ 对账红；经唯一写入器删注册表一行 ⇒ missing 红。"""

    production = Path(onto.LEGACY_ALIAS_SEED_PATH)
    digest_before = hashlib.sha256(production.read_bytes()).hexdigest()
    data = json.loads(production.read_text(encoding="utf-8"))
    removed = data["doc_type_aliases"][C.DOC_CUSTOMS_DECLARATION].pop()
    workdir = Path(tempfile.mkdtemp(prefix="e82-reverse-", dir="/tmp"))
    copy_path = workdir / "legacy_alias_seed_missing.json"
    copy_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        tenant_id = _make_tenant("e82-reverse")
        with _session() as db:
            _bare_rows(db, tenant_id)
            db.commit()
            onto.backfill_legacy_alias_registry(db, tenant_id=tenant_id)
            db.commit()
            assert onto.registry_parity_report(db, tenant_id=tenant_id).is_empty()
            # 反向①：种子缺一行 ⇒ 注册表多出来的那条以 extra 暴露 ⇒ 红
            tampered = onto.registry_parity_report(
                db, tenant_id=tenant_id, seed=onto.legacy_alias_seed(copy_path)
            )
            assert not tampered.is_empty()
            assert any(item.endswith(f"|{removed}") for item in tampered.extra), tampered.extra
            # 反向②：注册表缺一行（经唯一写入器删除）⇒ missing 暴露 ⇒ 红
            row = db.execute(
                select(DocumentType).where(
                    DocumentType.tenant_id == tenant_id,
                    DocumentType.name == C.DOC_CUSTOMS_DECLARATION,
                )
            ).scalars().one()
            onto.apply_alias_mutation(
                db,
                row=row,
                kind="doc_type",
                origin=onto.LEGACY_ALIAS_ORIGIN,
                removals=["报关单"],
            )
            db.flush()
            broken = onto.registry_parity_report(db, tenant_id=tenant_id)
            assert any(item.endswith("|报关单") for item in broken.missing), broken.missing
            assert not broken.is_empty()
            db.rollback()
        # 生产种子文件零残留：副本**真的**少了那一行，生产文件**逐字未变**
        produced = json.loads(production.read_text(encoding="utf-8"))
        copied = json.loads(copy_path.read_text(encoding="utf-8"))
        assert removed not in copied["doc_type_aliases"][C.DOC_CUSTOMS_DECLARATION]
        assert removed in produced["doc_type_aliases"][C.DOC_CUSTOMS_DECLARATION]
        assert hashlib.sha256(production.read_bytes()).hexdigest() == digest_before
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# ============================================================================
# I1-⑦ 判据与常量面的冻结
# ============================================================================


def test_seed_is_a_verbatim_copy_of_constants() -> None:
    seed = onto.legacy_alias_seed()
    assert seed["origin"] == onto.LEGACY_ALIAS_ORIGIN
    assert seed["doc_type_aliases"] == {
        key: list(value) for key, value in C.DOC_TYPE_ALIASES.items()
    }
    assert seed["field_aliases"] == {
        key: dict(value) for key, value in C.FIELD_ALIASES.items()
    }
    assert C.ALIAS_TABLE_PROVENANCE == "legacy_seed"
    # S3 一字不改：常量表**没删也没改**，冻结断言继续绿（删除归 E8.4）
    assert onto.frozen_alias_scale_violations() == []
    assert onto.alias_scale(C.DOC_TYPE_ALIASES) == (2, 5)
    assert onto.alias_scale(C.FIELD_ALIASES) == (3, 14)
    assert C.DOC_TYPE_ALIASES and C.FIELD_ALIASES


def test_no_new_mode_key_or_stage() -> None:
    assert len(MODE_KEYS) == 10
    assert len(metrics.STAGES) == 6
    assert len(metrics.REF_KEYS) == 17
    assert onto.ONTOLOGY_ORIGINS == (
        "resolver_auto",
        "binding_promotion",
        "resolution",
        "legacy_seed",
    )


# ============================================================================
# I2（读侧取值）：注册表优先 + 常量兜底仍然生效
# ============================================================================


def test_registry_first_reads_lose_nothing_and_fallback_still_works(world: World) -> None:
    with _session() as db:
        complete = _make_tenant("e82-i2-complete")
        seed_tenant_defaults(db, complete)
        db.commit()
        index = doc_normalizer.build_doc_type_alias_index(db, complete)
        for canonical, aliases in C.DOC_TYPE_ALIASES.items():
            for alias in aliases:
                assert index[alias] == canonical, alias
        sources = doc_normalizer.doc_type_alias_sources(db, complete)
        assert all(source == "registry" for source in sources.values()), sources
        for canonical, mapping in C.FIELD_ALIASES.items():
            assert doc_normalizer.resolve_field_aliases(db, canonical, tenant_id=complete) == (
                dict(mapping)
            ), canonical

        # 注册表里没有该规范名 ⇒ 遗留常量表兜底仍然生效（"收窄为兜底"，不是删除）
        fallback = _make_tenant("e82-i2-fallback")
        assert doc_normalizer.normalize_doc_type(db, "报关单", tenant_id=fallback) == (
            C.DOC_CUSTOMS_DECLARATION
        )
        assert doc_normalizer.doc_type_alias_sources(db, fallback)["报关单"] == (
            C.ALIAS_TABLE_PROVENANCE
        )
        assert doc_normalizer.resolve_field_aliases(
            db, C.DOC_CUSTOMS_DECLARATION, tenant_id=fallback
        ) == dict(C.FIELD_ALIASES[C.DOC_CUSTOMS_DECLARATION])

        # 空容器不遮蔽兜底（doc_type 与 field 同口径；HEAD 上 doc_type 也不遮蔽）
        hollow = _make_tenant("e82-i2-hollow")
        for name in (C.DOC_CUSTOMS_DECLARATION, C.DOC_PACKING_LIST):
            db.add(
                DocumentType(
                    tenant_id=hollow,
                    name=name,
                    category="required",
                    is_required=True,
                    key_fields=C.FIELD_TEMPLATES.get(name, []),
                    aliases=[],
                    field_aliases={},
                    source="seed",
                    status="active",
                )
            )
        db.flush()
        assert doc_normalizer.normalize_doc_type(db, "报关单", tenant_id=hollow) == (
            C.DOC_CUSTOMS_DECLARATION
        )
        assert doc_normalizer.doc_type_alias_sources(db, hollow)["报关单"] == (
            C.ALIAS_TABLE_PROVENANCE
        )
        assert doc_normalizer.resolve_field_aliases(
            db, C.DOC_PACKING_LIST, tenant_id=hollow
        ) == dict(C.FIELD_ALIASES[C.DOC_PACKING_LIST])
        db.rollback()
    # 探针模块仍登记着这三条常量读（"仍插桩"由 test_legacy_branch_metrics 的 T0/T1 保证）
    keys = {entry.key for entry in probe.LEGACY_BRANCH_INVENTORY if entry.instrumented}
    assert {
        "normalizer_doc_type_alias_table",
        "normalizer_alias_sources_table",
        "normalizer_field_alias_table",
    } <= keys
