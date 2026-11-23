# -*- coding: utf-8 -*-
"""Task E7.1：升级 Correction Event 数据模型（3 表 + 两个指纹 + 双写 + 回灌改读事件）。

覆盖（与计划 §4 的 A–G 组对应）：

- **A 迁移/结构**：3 表存在、迁移可重复、触发器缺失即 ``RuntimeError`` 并自愈、
  七个冻结断言不变且新表 ∉ 任一既有族、不继承 ``RuleLifecycleModel``、
  **FK 只有 ``tenants``（+ 本族自己的两张表）**、**承重：复刻 ``DROP TABLE … rule_set_versions``**、
  CHECK/索引逐名、``status`` CHECK 从 ``pg_get_constraintdef`` 反解 == 9 值、
  ``applicability`` 单一真源、形状约束、迁移无 ``settings_service`` 依赖、``init_db`` 注册序。
- **B 写入与兼容**：三条生产写路径各写事件且旧行逐字不变、``applicability`` 与
  ``human_override`` 一致、``rule_revision_id`` 两侧都断言、no-op 两表都不写、
  非法 ``applicability`` **触库前** ``ValueError``、旧表命中合并时事件仍追加、
  双写同事务（rollback ⇒ 两表零行）、旧表列名集合 == 冻结 17 项。
- **C 指纹（核心验收）**：粗粒度合并被解决的机械证明、归一、7 维逐维、golden hash、无唯一约束。
- **D 不可变性**：raw UPDATE ⇒ 55000、DELETE 无 GUC 拒绝 / 维护上下文放行、知识行可变。
- **E 两条要求**：迁移零 DML、跑完写路径后知识表零行且事件 > 0（防空转）、写者登记表双向、状态机。
- **F 回灌清单**：无事件时**逐字节回退**、读事件后适用范围独立一行 + 复发计数、
  **不再丢规则摘要**、REPLAY_FIELDS 过滤与预算、既有三处 digest 断言的复刻守卫。
- **G 成员表**：一个事件至多一簇、两个父删都级联、跨租户被拦。

运行：需 Postgres（``TEST_DATABASE_URL`` 指向 ``*_test`` 库）：
``pytest tests/test_correction_knowledge_models.py``
"""

from __future__ import annotations

import ast
import os
import re
import sys
import uuid
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

# 安全闸门：必须早于任何 app.* 导入（独立脚本入口若没有映射 TEST_DATABASE_URL，
# Settings 会回落到 backend/.env 的 PG_DB —— 开发库 doc_review，历史事故）。
_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.normpath(os.path.join(_TEST_DIR, "..", "backend"))
for _candidate in (_TEST_DIR, _BACKEND_DIR):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

from db_safety import bind_test_database  # noqa: E402

bind_test_database()

from app.database import engine  # noqa: E402
from app.models import (  # noqa: E402
    Contract,
    CorrectionEvent,
    CorrectionKnowledge,
    CorrectionKnowledgeEvent,
    LlmCorrection,
    ReviewResult,
    ReviewTask,
    Rule,
    RuleSet,
)
from app.models import correction_knowledge as ck  # noqa: E402
from app.models import evidence as evidence_models  # noqa: E402
from app.models import rule_lifecycle as lifecycle_models  # noqa: E402
from app.migrations import correction_knowledge_v2 as migration  # noqa: E402
from app.migrations import evidence_v2 as evidence_migration  # noqa: E402
from app.migrations import rule_lifecycle_v2 as lifecycle_migration  # noqa: E402
from app.schemas.graph import GraphEditOp  # noqa: E402
from app.schemas.rule import RuleUpdate  # noqa: E402
from app.services import correction_ledger as ledger  # noqa: E402
from app.services import (  # noqa: E402
    graph_builder_service,
    result_meta,
    review_judge,
    review_service,
    rule_service,
)
from app.services.rule_compiler_stages import COMPILER_PROMPT_KEYS  # noqa: E402
from app.services.settings_service import MODE_KEYS  # noqa: E402
from rule_lifecycle_world import make_identity, make_revision, make_version  # noqa: E402

BACKEND = Path(_BACKEND_DIR)
APP_DIR = BACKEND / "app"

#: 旧表 ``llm_corrections`` 的冻结列名（17 项；E7.1 **零 DDL**）。
FROZEN_LLM_CORRECTION_COLUMNS = {
    "id",
    "tenant_id",
    "scope",
    "signature",
    "rule_set_id",
    "target_type",
    "target_id",
    "doc_type",
    "field",
    "before",
    "after",
    "context",
    "note",
    "hit_count",
    "created_by",
    "first_seen",
    "last_seen",
}

#: 旧路径（5 项签名）在 review_judge 且 ``rule_set_id=None`` 时的 sha1 —— 粗粒度合并的根因。
#: 计划 §1 实测的 ``654fcd62…``；本文件用**字面量**钉住它（旧行为零漂移）。
LEGACY_REVIEW_JUDGE_SIGNATURE = "654fcd6283abc01a759725df556b55aa647f059c"

#: ``semantic_fingerprint`` 的 golden 值（固定输入 ⇒ 公式漂移必红，R3）。
GOLDEN_SEMANTIC = "e5a93221e5f47e2ecbaac4effae17e3aa6d2eb8b"
GOLDEN_EVENT = "c13f804d00610d839499206af4466f31c8380e5c"


# ============================================================================
# 建行 helper
# ============================================================================


def _utcnow() -> datetime:
    return datetime.now()


def _rule_set(db, tenant_id) -> RuleSet:
    rule_set = RuleSet(tenant_id=tenant_id, name=f"e71-{uuid.uuid4().hex[:8]}")
    db.add(rule_set)
    db.flush()
    return rule_set


def _rule(db, tenant_id, *, rule_text: str = "发票价税合计应等于报销单报销金额。") -> Rule:
    rule_set = _rule_set(db, tenant_id)
    rule = Rule(
        tenant_id=tenant_id,
        rule_set_id=rule_set.id,
        rule_no=1,
        rule_text=rule_text,
        doc_type="增值税发票",
        check_category="信息准确性",
        enabled=True,
        priority=100,
    )
    db.add(rule)
    db.commit()
    db.refresh(rule)
    return rule


def _review_result(
    db,
    tenant_id,
    *,
    result: str = "fail",
    rule_text: str = "发票价税合计应等于报销单报销金额。",
    issue_desc: str = "金额不一致",
) -> ReviewResult:
    rule_set = _rule_set(db, tenant_id)
    contract = Contract(
        tenant_id=tenant_id,
        rule_set_id=rule_set.id,
        contract_no=f"E71-{uuid.uuid4().hex[:6]}",
        status="uploaded",
    )
    db.add(contract)
    db.flush()
    task = ReviewTask(
        tenant_id=tenant_id,
        contract_id=contract.id,
        status="completed",
        progress=100,
        summary={},
    )
    db.add(task)
    db.flush()
    row = ReviewResult(
        tenant_id=tenant_id,
        task_id=task.id,
        rule_text=rule_text,
        doc_type="增值税发票",
        check_category="信息准确性",
        result=result,
        status="open",
        status_history=[],
        source="judge",
        issue_desc=issue_desc,
        detail={"manual_review_required": True},
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


class _StubNeo4j:
    """图谱写回路径的最小桩（只实现读图 + 更新边属性；**零真实 Neo4j**）。"""

    def __init__(self, rule_code: str = "R0001") -> None:
        self.rule_code = rule_code
        self.updates: list[tuple] = []

    def get_graph_data(self, graph_id, tenant_id):
        return {
            "graph_id": graph_id,
            "nodes": [],
            "edges": [
                {
                    "id": "e1",
                    "source": "增值税发票.价税合计",
                    "target": "报销单.报销金额",
                    "type": "COMPARE_TO",
                    "properties": {"rule_id": self.rule_code, "layer": "execution"},
                }
            ],
            "node_count": 0,
            "edge_count": 1,
        }

    def update_edge_properties(self, graph_id, tenant_id, source, target, properties, **kwargs):
        self.updates.append((source, target, dict(properties)))

    def update_node_properties(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("本用例不应触发节点更新")

    def delete_node(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("本用例不应触发节点删除")

    def delete_edge(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("本用例不应触发边删除")


def _events(db, *conditions) -> list[CorrectionEvent]:
    return list(
        db.execute(select(CorrectionEvent).where(*conditions)).scalars().all()
    )


def _source_files() -> list[tuple[str, str]]:
    """``backend/app`` 下的全部 Python 模块（模块名, 源码）。"""

    out: list[tuple[str, str]] = []
    for path in sorted(APP_DIR.rglob("*.py")):
        module = ".".join(path.relative_to(BACKEND).with_suffix("").parts)
        out.append((module, path.read_text(encoding="utf-8")))
    return out


def _insert_event_sql(tenant_id, **overrides) -> tuple[str, dict]:
    params = {
        "id": str(uuid.uuid4()),
        "tenant_id": str(tenant_id),
        "scope": "rule_edit",
        "field": "doc_type",
        "before": "采购合同",
        "after": "采购协议",
        "semantic": "s" * 40,
        "event": "e" * 40,
    }
    params.update({key: str(value) for key, value in overrides.items()})
    sql = (
        "INSERT INTO correction_events "
        "(id, tenant_id, scope, field, before, after, semantic_fingerprint, event_fingerprint) "
        "VALUES (:id, :tenant_id, :scope, :field, :before, :after, :semantic, :event) "
        "RETURNING id"
    )
    return sql, params


# ============================================================================
# A 组：迁移与结构
# ============================================================================


def test_a1_three_tables_exist_and_migration_is_idempotent(initialized_database) -> None:
    names = set(inspect(engine).get_table_names())
    assert set(ck.CORRECTION_KNOWLEDGE_TABLES).issubset(names), sorted(names)
    # 连跑两次（同一进程、同一 schema）不炸：幂等只增
    migration.apply_correction_knowledge_v2_migration(engine)
    migration.apply_correction_knowledge_v2_migration(engine)
    assert set(ck.CORRECTION_KNOWLEDGE_TABLES).issubset(
        set(inspect(engine).get_table_names())
    )


def test_a2_missing_trigger_raises_and_self_heals(
    initialized_database, monkeypatch
) -> None:
    """触发器缺失 ⇒ ``RuntimeError``（启动失败，不只留日志）；下一次迁移自愈。"""

    with engine.begin() as conn:
        conn.execute(text("DROP TRIGGER IF EXISTS trg_correction_events_immutable ON correction_events"))
    monkeypatch.setattr(
        migration, "install_correction_knowledge_triggers", lambda conn: None
    )
    with pytest.raises(RuntimeError) as excinfo:
        migration.apply_correction_knowledge_v2_migration(engine)
    assert "trg_correction_events_immutable" in str(excinfo.value)
    monkeypatch.undo()
    migration.apply_correction_knowledge_v2_migration(engine)
    with engine.connect() as conn:
        assert migration.correction_knowledge_trigger_installed(
            conn, "correction_events", "trg_correction_events_immutable"
        )


def test_a3_seven_frozen_assertions_unchanged_and_new_tables_outside() -> None:
    """七个冻结断言全部不得改；新表**不进**任何既有元组（Q3b：零冲突）。"""

    assert len(MODE_KEYS) == 10
    assert len(evidence_models.EVIDENCE_TABLES) == 10
    assert len(lifecycle_models.RULE_LIFECYCLE_TABLES) == 12
    assert len(evidence_migration.TRIGGER_SPECS) == 5
    assert len(evidence_migration.ALL_TRIGGER_SPECS) == 6
    assert len(lifecycle_migration.TRIGGER_SPECS) == 9
    assert len(COMPILER_PROMPT_KEYS) == 12
    # 本族**自己的** TRIGGER_SPECS（1 行级 + 1 语句级 TRUNCATE 守卫），与既有两个族无交集
    assert len(migration.TRIGGER_SPECS) == 1
    assert len(migration.TRUNCATE_TRIGGER_SPECS) == 1
    assert len(migration.ALL_TRIGGER_SPECS) == 2
    for table in ck.CORRECTION_KNOWLEDGE_TABLES:
        assert table not in evidence_models.EVIDENCE_TABLES
        assert table not in lifecycle_models.RULE_LIFECYCLE_TABLES
    assert "learning.knowledge_promotion_v2_mode" in MODE_KEYS


def test_a14_subject_ref_index_built_and_definition_matches_read_shape(
    initialized_database,
) -> None:
    """E7.4：``subject_ref`` 表达式索引**真的建了**（三次顺延 → 本次落地）。

    改名同步：旧名 ``SUBJECT_REF_INDEX_REGISTERED_FOR``（"登记给谁"）→
    ``SUBJECT_REF_INDEX_BUILT_IN``（"建在哪个版本"）+ ``SUBJECT_REF_INDEX_NAME``（单一真源）。
    判据从"索引**不存在**"反转为"索引**存在**且定义就是读面用的形状"。
    """

    assert ck.SUBJECT_REF_INDEX_BUILT_IN == "E7.4"
    with engine.connect() as conn:
        definitions = [
            row[0]
            for row in conn.execute(
                text("SELECT indexdef FROM pg_indexes WHERE tablename = :t"),
                {"t": ck.CORRECTION_EVENT_TABLE},
            ).all()
        ]
    hit = [item for item in definitions if ck.SUBJECT_REF_INDEX_NAME in item]
    assert len(hit) == 1, definitions
    # 定义必须含 ``subject_ref`` 与 ``target_id``（``->>`` 表达式，不是别的列上的同名索引）
    assert "subject_ref" in hit[0] and "target_id" in hit[0], hit[0]
    assert "tenant_id" in hit[0], hit[0]


def test_a4_new_models_do_not_inherit_rule_lifecycle_marker() -> None:
    for model in (CorrectionEvent, CorrectionKnowledge, CorrectionKnowledgeEvent):
        assert not issubclass(model, lifecycle_models.RuleLifecycleModel)
        assert not getattr(model, "__rule_lifecycle__", False)


def test_a5_only_tenant_and_own_family_foreign_keys(initialized_database) -> None:
    """地雷已避开：新表的 FK **只**指向 ``tenants`` 与本族两张表。"""

    allowed = {"tenants", "correction_events", "correction_knowledge"}
    forbidden = (
        set(lifecycle_models.RULE_LIFECYCLE_TABLES)
        | set(evidence_models.EVIDENCE_TABLES)
        | {"llm_corrections", "rules", "rule_sets"}
    )
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT c.conname, t.relname AS source, f.relname AS target
                FROM pg_constraint AS c
                JOIN pg_class AS t ON t.oid = c.conrelid
                JOIN pg_class AS f ON f.oid = c.confrelid
                WHERE c.contype = 'f' AND t.relname = ANY(:tables)
                """
            ),
            {"tables": list(ck.CORRECTION_KNOWLEDGE_TABLES)},
        ).all()
    targets = {row.target for row in rows}
    assert targets <= allowed, rows
    assert not (targets & forbidden), rows
    # tenant_id 的 FK 必须在（租户隔离）
    assert any(row.target == "tenants" for row in rows), rows


def test_a6_replicating_lifecycle_drop_is_not_blocked(initialized_database) -> None:
    """**承重用例**：复刻既有测试的 ``DROP TABLE … rule_set_versions …``（无 CASCADE）不报错。

    E1.1 的结构快照用例会真 drop 生命周期表；新表一旦对它们建外键，该用例就会
    以 ``DependentObjectsStillExist`` 失败（E2.6 已实测过同形地雷）。整个过程在
    **同一个可回滚事务**里 ⇒ 回滚后结构与数据原样恢复。
    """

    drop_sql = (
        "DROP TABLE IF EXISTS canonical_facts, fact_candidates, extraction_needs, "
        "extraction_plans, rule_graph_projections, graph_projection_comparisons, "
        "rule_set_version_items, rule_set_versions"
    )
    unpin = (
        "ALTER TABLE review_tasks DROP CONSTRAINT IF EXISTS "
        "fk_review_tasks_rule_set_version_tenant, "
        "DROP CONSTRAINT IF EXISTS fk_review_tasks_graph_projection_tenant"
    )
    with engine.connect() as conn:
        trans = conn.begin()
        try:
            conn.execute(text(unpin))
            conn.execute(text(drop_sql))
        finally:
            trans.rollback()
    with engine.connect() as conn:
        assert conn.execute(text("SELECT to_regclass('rule_set_versions')")).scalar()
        for table in ck.CORRECTION_KNOWLEDGE_TABLES:
            assert conn.execute(
                text("SELECT to_regclass(:name)"), {"name": table}
            ).scalar()


def test_a7_indexes_and_constraints_by_name(initialized_database) -> None:
    with engine.connect() as conn:
        indexes = {
            row[0]
            for row in conn.execute(
                text(
                    "SELECT indexname FROM pg_indexes WHERE tablename = ANY(:tables)"
                ),
                {"tables": list(ck.CORRECTION_KNOWLEDGE_TABLES)},
            ).all()
        }
        constraints = {
            row[0]
            for row in conn.execute(
                text(
                    """
                    SELECT c.conname FROM pg_constraint AS c
                    JOIN pg_class AS t ON t.oid = c.conrelid
                    WHERE t.relname = ANY(:tables)
                    """
                ),
                {"tables": list(ck.CORRECTION_KNOWLEDGE_TABLES)},
            ).all()
        }
    assert {
        "ix_correction_events_scope_field",
        "ix_correction_events_semantic",
        "ix_correction_events_event_fp",
        "ix_correction_events_occurred_at",
        "ix_correction_events_rule_set_id",
        "ix_correction_events_rule_set_version_id",
        "ix_correction_events_rule_identity_id",
        "ix_correction_events_rule_revision_id",
        "ix_correction_events_legacy_correction_id",
    } <= indexes
    assert {"ix_correction_knowledge_status", "ix_correction_knowledge_cluster_key"} <= indexes
    assert {
        "uq_correction_events_id_tenant",
        "uq_correction_knowledge_id_tenant",
        "uq_correction_knowledge_events_id_tenant",
        "uq_correction_knowledge_events_event",
        "ck_correction_events_applicability",
        "ck_correction_events_fingerprint_version",
        "ck_correction_events_event_fingerprint_version",
        "ck_correction_knowledge_status",
        "ck_correction_knowledge_applicability",
        "ck_correction_knowledge_exceptions_array",
        "ck_correction_knowledge_evaluation_shape",
        "fk_correction_knowledge_events_knowledge_tenant",
        "fk_correction_knowledge_events_event_tenant",
    } <= constraints
    # **两个指纹绝不建唯一约束**（否则等于把粗粒度合并换个字段复活）
    assert not {
        "uq_correction_events_semantic",
        "uq_correction_events_event_fp",
        "uq_correction_knowledge_cluster_key",
    } & constraints


def test_a8_status_check_literals_equal_tuple(initialized_database) -> None:
    """Q3d：从 ``pg_get_constraintdef`` 反解字面量 == Python 元组（顺序也要一致）。"""

    with engine.connect() as conn:
        status_def = conn.execute(
            text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
            {"n": "ck_correction_knowledge_status"},
        ).scalar_one()
        applicability_def = conn.execute(
            text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n"),
            {"n": "ck_correction_events_applicability"},
        ).scalar_one()
    assert tuple(re.findall(r"'([a-z_]+)'", status_def)) == ck.CORRECTION_KNOWLEDGE_STATUSES
    assert (
        tuple(re.findall(r"'([a-z_]+)'", applicability_def))
        == ck.CORRECTION_APPLICABILITY_VALUES
    )


def test_a9_applicability_single_source_and_no_second_literal_site() -> None:
    """Q4：单一真源（对象同一）+ AST/源码扫描**无第二处字面量**。"""

    assert result_meta.REVIEW_APPLICABILITY_VALUES is ck.CORRECTION_APPLICABILITY_VALUES
    hits = []
    for module, source in _source_files():
        if module == "app.models.correction_knowledge":
            continue
        found = [value for value in ck.CORRECTION_APPLICABILITY_VALUES if value in source]
        if len(found) >= 2:
            hits.append((module, found))
    assert hits == [], hits


def test_a10_shape_constraints_enforced(db, default_tenant_id) -> None:
    """``exceptions`` 必须是数组；``evaluation`` 不允许"没有结论的评测"（Q5/Q9）。"""

    bad_exceptions = CorrectionKnowledge(
        tenant_id=default_tenant_id, exceptions={"kind": "exception"}
    )
    db.add(bad_exceptions)
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()

    bad_evaluation = CorrectionKnowledge(
        tenant_id=default_tenant_id, evaluation={"samples": 3}
    )
    db.add(bad_evaluation)
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()

    # 合法形状（含 `{}` = 尚未评测）写入成功
    ok = CorrectionKnowledge(
        tenant_id=default_tenant_id,
        exceptions=[{"kind": "exception", "summary": "出口退税单据不适用"}],
        evaluation={"verdict": "improved"},
    )
    db.add(ok)
    db.flush()
    assert ok.id is not None


def test_a11_migration_has_no_settings_dependency() -> None:
    source = (APP_DIR / "migrations" / "correction_knowledge_v2.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")
        elif isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
    assert not any("settings_service" in name for name in imported), imported


def test_a12_init_db_registers_migration_after_evidence() -> None:
    source = (APP_DIR / "database.py").read_text(encoding="utf-8")
    assert "correction_knowledge," in source
    assert (
        source.index("apply_evidence_v2_migration(engine)")
        < source.index("apply_correction_knowledge_v2_migration(engine)")
    )


def test_a13_guard_function_and_guc_names_are_distinct() -> None:
    """Q3c：守卫函数与 GUC 名与既有两个都不同（三族互不干扰）。"""

    functions = {
        migration.IMMUTABLE_GUARD_FUNCTION,
        evidence_migration.IMMUTABLE_GUARD_FUNCTION,
        lifecycle_migration.IMMUTABLE_GUARD_FUNCTION,
        evidence_migration.PAGE_FREEZE_GUARD_FUNCTION,
    }
    assert len(functions) == 4
    assert len(
        {
            migration.MAINTENANCE_SETTING,
            evidence_migration.MAINTENANCE_SETTING,
            lifecycle_migration.MAINTENANCE_SETTING,
        }
    ) == 3


# ============================================================================
# B 组：写入路径与旧表兼容
# ============================================================================


def test_b1_rule_edit_writes_event_and_legacy_row_unchanged(db, default_tenant_id) -> None:
    rule = _rule(db, default_tenant_id)
    rule_service.update_rule(db, default_tenant_id, rule.id, RuleUpdate(doc_type="代理协议"))

    legacy = db.execute(
        select(LlmCorrection).where(LlmCorrection.scope == "rule_edit")
    ).scalars().one()
    assert legacy.field == "doc_type"
    assert (legacy.before, legacy.after) == ("增值税发票", "代理协议")
    assert legacy.hit_count == 1
    assert legacy.target_id == rule.id
    assert legacy.rule_set_id == rule.rule_set_id
    assert legacy.context and "价税合计" in legacy.context

    event = _events(db, CorrectionEvent.scope == "rule_edit")
    assert len(event) == 1
    assert (event[0].before, event[0].after) == ("增值税发票", "代理协议")
    assert event[0].legacy_correction_id == legacy.id
    assert event[0].rule_set_id == rule.rule_set_id
    assert event[0].check_category == "信息准确性"
    assert event[0].doc_type == "代理协议"
    assert event[0].created_by is None
    assert event[0].subject_ref == {"target_type": "rule", "target_id": str(rule.id)}


def test_b2_graph_edit_writes_event(db, default_tenant_id) -> None:
    rule = _rule(db, default_tenant_id)
    stub = _StubNeo4j()
    graph_builder_service.apply_graph_edits(
        stub,
        default_tenant_id,
        "graph_e71_writeback",
        [
            GraphEditOp(
                op="update_edge",
                source="增值税发票.价税合计",
                target="报销单.报销金额",
                properties={"rule_text": "发票价税合计与报销金额应一致（容差 5%）。"},
            )
        ],
        db=db,
        rule_set_id=rule.rule_set_id,
    )
    events = _events(db, CorrectionEvent.scope == "graph_edit")
    assert [event.field for event in events] == ["rule_text"]
    assert events[0].rule_set_id == rule.rule_set_id
    assert events[0].legacy_correction_id is not None
    assert db.execute(
        select(LlmCorrection).where(LlmCorrection.scope == "graph_edit")
    ).scalars().one().field == "rule_text"


def test_b3_review_judge_applicability_matches_override(db, default_tenant_id) -> None:
    row = _review_result(db, default_tenant_id)
    review_service.update_result_status(
        db, default_tenant_id, row.id, verdict="pass", note="容差内", applicability="this_rule"
    )
    db.refresh(row)
    assert row.detail["human_override"]["applicability"] == "this_rule"
    event = _events(db, CorrectionEvent.scope == "review_judge")
    assert len(event) == 1
    assert event[0].applicability == row.detail["human_override"]["applicability"]
    assert event[0].check_category == "信息准确性"
    assert event[0].human_rationale == "容差内"
    assert event[0].subject_ref == {
        "target_type": "review_result",
        "target_id": str(row.id),
    }


def test_b4_rule_revision_backfill_both_sides(db, default_tenant_id) -> None:
    """``rule_revision_id`` 回填可得 / 未回填为 NULL —— **两侧都断言**（best-effort）。"""

    resolved = _rule(db, default_tenant_id)
    rule_set = db.get(RuleSet, resolved.rule_set_id)
    identity = make_identity(db, rule_set, rule_no=resolved.rule_no)
    revision = make_revision(db, rule_set, identity)
    make_version(
        db,
        rule_set,
        status="published",
        items=[(1, revision, None, True)],
    )
    db.commit()

    ledger.record_correction(
        db,
        default_tenant_id,
        scope="rule_edit",
        field="doc_type",
        before="增值税发票",
        after="代理协议",
        rule_set_id=resolved.rule_set_id,
        target_type="rule",
        target_id=resolved.id,
    )
    filled = _events(
        db, CorrectionEvent.subject_ref["target_id"].astext == str(resolved.id)
    ).pop()
    assert filled.rule_set_version_id is not None
    assert filled.rule_identity_id == identity.id
    assert filled.rule_revision_id == revision.id

    plain = _rule(db, default_tenant_id)
    ledger.record_correction(
        db,
        default_tenant_id,
        scope="rule_edit",
        field="doc_type",
        before="增值税发票",
        after="代理协议",
        rule_set_id=plain.rule_set_id,
        target_type="rule",
        target_id=plain.id,
    )
    unfilled = _events(
        db, CorrectionEvent.subject_ref["target_id"].astext == str(plain.id)
    ).pop()
    assert unfilled.rule_set_id == plain.rule_set_id
    assert unfilled.rule_set_version_id is None
    assert unfilled.rule_identity_id is None
    assert unfilled.rule_revision_id is None


def test_b5_noop_writes_nothing(db, default_tenant_id) -> None:
    rule = _rule(db, default_tenant_id)
    rule_service.update_rule(db, default_tenant_id, rule.id, RuleUpdate(doc_type="增值税发票"))
    assert db.execute(select(LlmCorrection)).scalars().all() == []
    assert _events(db) == []


def test_b6_illegal_applicability_raises_before_touching_db(db, default_tenant_id) -> None:
    with pytest.raises(ValueError) as excinfo:
        ledger.record_correction(
            db,
            default_tenant_id,
            scope="review_judge",
            field="result",
            before="fail",
            after="pass",
            applicability="everything",
        )
    assert "非法适用范围" in str(excinfo.value)
    # 事务未被毒化（还能正常查询）且两表零行
    assert db.execute(select(LlmCorrection)).scalars().all() == []
    assert _events(db) == []
    assert db.execute(text("SELECT 1")).scalar() == 1


def test_b7_legacy_merge_still_appends_event(db, default_tenant_id) -> None:
    """旧表命中合并（1 行 ``hit_count=2``）时，事件仍**每次调用追加一行**（2 行）。"""

    rule = _rule(db, default_tenant_id)
    rule_service.update_rule(db, default_tenant_id, rule.id, RuleUpdate(doc_type="代理协议"))
    rule_service.update_rule(db, default_tenant_id, rule.id, RuleUpdate(doc_type="增值税发票"))
    rule_service.update_rule(db, default_tenant_id, rule.id, RuleUpdate(doc_type="代理协议"))

    legacy = db.execute(
        select(LlmCorrection).where(
            LlmCorrection.field == "doc_type",
            LlmCorrection.before == "增值税发票",
            LlmCorrection.after == "代理协议",
        )
    ).scalars().one()
    assert legacy.hit_count == 2
    events = [
        event
        for event in _events(db, CorrectionEvent.field == "doc_type")
        if (event.before, event.after) == ("增值税发票", "代理协议")
    ]
    assert len(events) == 2
    assert all(event.legacy_correction_id == legacy.id for event in events)
    assert len({event.semantic_fingerprint for event in events}) == 1
    # 三次调用 → 三行事件（含反向还原那次）；旧行只有两行（签名不同）
    assert len(_events(db, CorrectionEvent.field == "doc_type")) == 3
    assert len(
        db.execute(
            select(LlmCorrection).where(LlmCorrection.field == "doc_type")
        ).scalars().all()
    ) == 2


def test_b8_dual_write_is_same_transaction(db, default_tenant_id) -> None:
    ledger.record_correction(
        db,
        default_tenant_id,
        scope="rule_edit",
        field="doc_type",
        before="采购合同",
        after="采购协议",
    )
    db.rollback()
    assert db.execute(select(LlmCorrection)).scalars().all() == []
    assert _events(db) == []


def test_b9_legacy_column_set_frozen(db) -> None:
    assert {column.name for column in LlmCorrection.__table__.columns} == (
        FROZEN_LLM_CORRECTION_COLUMNS
    )


def test_b11_event_failure_does_not_roll_back_main_flow(
    db, default_tenant_id, monkeypatch
) -> None:
    """Q8③ 的**机制**证明：事件写失败只回滚事件 —— 旧行与规则更新照常提交。

    制造一次**真实**的 PG 级事件写失败：把事件指纹版本钉改成非法值（撞
    ``ck_correction_events_event_fingerprint_version``），其余代码路径完全不改。
    """

    monkeypatch.setattr(ledger, "EVENT_FINGERPRINT_VERSION", "ce-bogus")
    rule = _rule(db, default_tenant_id)
    rule_service.update_rule(db, default_tenant_id, rule.id, RuleUpdate(doc_type="代理协议"))
    monkeypatch.undo()

    db.refresh(rule)
    assert rule.doc_type == "代理协议", "规则更新不受事件记账失败影响"
    legacy = db.execute(
        select(LlmCorrection).where(LlmCorrection.scope == "rule_edit")
    ).scalars().one()
    assert (legacy.before, legacy.after) == ("增值税发票", "代理协议")
    assert _events(db, CorrectionEvent.scope == "rule_edit") == []
    # 事务仍然可用（没被 PG 事务中毒），并且主流程已提交
    from app.database import SessionLocal

    with SessionLocal() as probe:
        assert probe.execute(
            text("SELECT count(*) FROM llm_corrections WHERE id = :id"), {"id": legacy.id}
        ).scalar_one() == 1
        assert probe.execute(
            text("SELECT count(*) FROM correction_events WHERE tenant_id = :t"),
            {"t": default_tenant_id},
        ).scalar_one() == 0


def test_b13_batch_entry_honours_explicit_rule_refs(db, default_tenant_id) -> None:
    """登记项转修复：批量入口的**显式规则引用优先于解析**（早先版本会无声忽略它们）。"""

    rule = _rule(db, default_tenant_id)
    explicit = (uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    ledger.record_field_changes(
        db,
        default_tenant_id,
        scope="rule_edit",
        changes={"doc_type": ("增值税发票", "代理协议")},
        rule_set_id=rule.rule_set_id,
        target_type="rule",
        target_id=rule.id,
        rule_set_version_id=explicit[0],
        rule_identity_id=explicit[1],
        rule_revision_id=explicit[2],
    )
    db.commit()
    event = _events(db, CorrectionEvent.field == "doc_type").pop()
    assert (
        event.rule_set_version_id,
        event.rule_identity_id,
        event.rule_revision_id,
    ) == explicit
    assert event.rule_set_id == rule.rule_set_id


def test_b12_migration_has_no_statement_about_legacy_table() -> None:
    """Q7①：迁移里**没有任何针对旧表的语句**（提到表名只出现在说明文字里是允许的）。"""

    source = (APP_DIR / "migrations" / "correction_knowledge_v2.py").read_text(
        encoding="utf-8"
    )
    for pattern in (
        r"ALTER\s+TABLE\s+llm_corrections",
        r"INSERT\s+INTO\s+llm_corrections",
        r"UPDATE\s+llm_corrections",
        r"DELETE\s+FROM\s+llm_corrections",
        r"DROP\s+TABLE[^;]*llm_corrections",
        r"CREATE\s+TABLE[^;]*llm_corrections",
    ):
        assert not re.search(pattern, source, re.IGNORECASE), pattern


# ============================================================================
# C 组：两个指纹（核心验收）
# ============================================================================


def test_c1_coarse_merge_is_solved(db, default_tenant_id) -> None:
    """**承重验收**：同向不同因 ⇒ 旧表 1 行 ``hit_count=2``、事件 2 行、两指纹各 2 值。"""

    context_a = "适用范围：this_rule；规则：发票价税合计应等于报销单报销金额。；模型原判：金额不一致"
    context_b = "适用范围：tenant；规则：代理协议应经双方盖章。；模型原判：缺章"
    ledger.record_correction(
        db,
        default_tenant_id,
        scope="review_judge",
        field="result",
        before="fail",
        after="pass",
        doc_type="增值税发票",
        context=context_a,
    )
    ledger.record_correction(
        db,
        default_tenant_id,
        scope="review_judge",
        field="result",
        before="fail",
        after="pass",
        doc_type="代理协议",
        context=context_b,
    )

    legacy = db.execute(
        select(LlmCorrection).where(
            LlmCorrection.scope == "review_judge", LlmCorrection.after == "pass"
        )
    ).scalars().all()
    assert len(legacy) == 1, "旧表兼容逐字不变：仍然只有一行"
    assert legacy[0].hit_count == 2
    # 旧路径复算出的**同一个 sha1**（粗粒度合并的根因）：rule_set_id=None
    assert legacy[0].signature == ledger._signature(
        "review_judge", None, "result", "fail", "pass"
    )
    assert legacy[0].signature == LEGACY_REVIEW_JUDGE_SIGNATURE
    # 旧表只留下**第一次**的业务原因（后续原因被丢弃）——这正是要修的问题
    assert "发票价税合计" in (legacy[0].context or "")
    assert "代理协议" not in (legacy[0].context or "")

    events = _events(db, CorrectionEvent.scope == "review_judge")
    assert len(events) == 2, "事件行数 = 修正发生次数"
    assert len({event.semantic_fingerprint for event in events}) == 2
    assert len({event.event_fingerprint for event in events}) == 2
    assert {event.legacy_correction_id for event in events} == {legacy[0].id}
    assert {event.applicability for event in events} == {None}
    assert {"发票价税合计" in (event.context or "") for event in events} == {True, False}


def test_c2_same_semantics_different_instance(db, default_tenant_id) -> None:
    """全语义相同、仅实例不同 ⇒ 两行事件但 ``semantic_fingerprint`` **相同**（复发可数）。"""

    first = _review_result(db, default_tenant_id)
    second = _review_result(db, default_tenant_id)
    for row in (first, second):
        review_service.update_result_status(db, default_tenant_id, row.id, verdict="pass")
    legacy = db.execute(
        select(LlmCorrection).where(LlmCorrection.scope == "review_judge")
    ).scalars().one()
    assert legacy.hit_count == 2
    events = _events(db, CorrectionEvent.scope == "review_judge")
    assert len(events) == 2
    assert len({event.semantic_fingerprint for event in events}) == 1
    assert len({event.event_fingerprint for event in events}) == 2


@pytest.mark.parametrize(
    ("left", "right", "equal"),
    [
        ("１０００", "1000", True),  # NFKC 兼容分解
        ("  容差   内  ", "容差 内", True),  # 折叠空白
        ("ABC", "abc", False),  # **不** casefold
    ],
)
def test_c3_normalization(left, right, equal) -> None:
    def fingerprint(value: str) -> str:
        return ck.semantic_fingerprint(
            scope="review_judge", field="result", before=value, after="pass"
        )

    assert (fingerprint(left) == fingerprint(right)) is equal


@pytest.mark.parametrize(
    ("dimension", "value"),
    [
        ("scope", "rule_edit"),
        ("field", "doc_type"),
        ("doc_type", "代理协议"),
        ("check_category", "基础判断"),
        ("applicability", "tenant"),
        ("before", "unverifiable"),
        ("after", "fail"),
    ],
)
def test_c4_each_dimension_changes_fingerprint(dimension, value) -> None:
    base = dict(
        scope="review_judge",
        field="result",
        doc_type="增值税发票",
        check_category="信息准确性",
        applicability="this_rule",
        before="fail",
        after="pass",
    )
    assert ck.semantic_fingerprint(**base) != ck.semantic_fingerprint(
        **{**base, dimension: value}
    )


def test_c5_golden_hash_and_version_pins(db, default_tenant_id) -> None:
    semantic = ck.semantic_fingerprint(
        scope="review_judge",
        field="result",
        doc_type="增值税发票",
        check_category="信息准确性",
        applicability="this_rule",
        before="fail",
        after="pass",
    )
    assert semantic == GOLDEN_SEMANTIC
    event_fp = ck.event_fingerprint(
        semantic_fingerprint_value=semantic,
        subject_ref={
            "target_type": "review_result",
            "target_id": "11111111-1111-1111-1111-111111111111",
        },
        human_rationale="容差内",
    )
    assert event_fp == GOLDEN_EVENT
    assert ck.SEMANTIC_FINGERPRINT_VERSION == "ck1"
    assert ck.EVENT_FINGERPRINT_VERSION == "ce1"

    row = _review_result(db, default_tenant_id)
    review_service.update_result_status(
        db, default_tenant_id, row.id, verdict="pass", applicability="this_rule"
    )
    event = _events(db, CorrectionEvent.scope == "review_judge").pop()
    assert event.fingerprint_version == "ck1"
    assert event.event_fingerprint_version == "ce1"
    assert len(event.semantic_fingerprint) == 40 and len(event.event_fingerprint) == 40


def test_c6_no_unique_constraint_on_fingerprints(db, default_tenant_id) -> None:
    """直插 3 条**完全相同**的事件 ⇒ 3 行（唯一约束等于把粗粒度合并换个字段复活）。"""

    for _ in range(3):
        db.add(
            CorrectionEvent(
                tenant_id=default_tenant_id,
                scope="rule_edit",
                field="doc_type",
                before="采购合同",
                after="采购协议",
                semantic_fingerprint="a" * 40,
                event_fingerprint="b" * 40,
            )
        )
    db.flush()
    assert len(_events(db, CorrectionEvent.semantic_fingerprint == "a" * 40)) == 3


# ============================================================================
# D 组：不可变性
# ============================================================================


def test_d1_raw_update_is_rejected(initialized_database, default_tenant_id) -> None:
    with engine.connect() as conn:
        trans = conn.begin()
        try:
            sql, params = _insert_event_sql(default_tenant_id)
            event_id = conn.execute(text(sql), params).scalar_one()
            with pytest.raises(DBAPIError) as excinfo:
                conn.execute(
                    text("UPDATE correction_events SET field = 'doc_type' WHERE id = :id"),
                    {"id": event_id},
                )
            assert excinfo.value.orig.pgcode == "55000"
        finally:
            trans.rollback()


def test_d2_delete_requires_maintenance_context(
    initialized_database, default_tenant_id
) -> None:
    with engine.connect() as conn:
        trans = conn.begin()
        try:
            sql, params = _insert_event_sql(default_tenant_id)
            event_id = conn.execute(text(sql), params).scalar_one()
            with pytest.raises(DBAPIError) as excinfo:
                conn.execute(
                    text("DELETE FROM correction_events WHERE id = :id"), {"id": event_id}
                )
            assert excinfo.value.orig.pgcode == "55000"
        finally:
            trans.rollback()

    with engine.connect() as conn:
        trans = conn.begin()
        try:
            sql, params = _insert_event_sql(default_tenant_id)
            event_id = conn.execute(text(sql), params).scalar_one()
            conn.execute(
                text(f"SET LOCAL {migration.MAINTENANCE_SETTING} = 'on'")
            )
            conn.execute(
                text("DELETE FROM correction_events WHERE id = :id"), {"id": event_id}
            )
            assert conn.execute(
                text("SELECT count(*) FROM correction_events WHERE id = :id"),
                {"id": event_id},
            ).scalar_one() == 0
        finally:
            trans.rollback()  # 维护上下文是事务级的：回滚后事件原样还在（零残留）


def test_d3_knowledge_rows_are_mutable(db, default_tenant_id) -> None:
    """两张知识表**不装触发器**（可变状态机行；E7.2/E7.3 要就地推进状态）。"""

    row = CorrectionKnowledge(tenant_id=default_tenant_id)
    db.add(row)
    db.flush()
    row.status = "clustered"
    db.flush()
    assert row.status == "clustered"
    with engine.connect() as conn:
        triggers = {
            trigger
            for (trigger,) in conn.execute(
                text(
                    """
                    SELECT t.tgname FROM pg_trigger AS t
                    JOIN pg_class AS c ON c.oid = t.tgrelid
                    WHERE c.relname = ANY(:tables) AND NOT t.tgisinternal
                    """
                ),
                {"tables": [ck.CORRECTION_KNOWLEDGE_TABLE, ck.CORRECTION_KNOWLEDGE_EVENT_TABLE]},
            ).all()
        }
    assert triggers == set()


def test_d4_triggers_only_on_events_table(initialized_database) -> None:
    with engine.connect() as conn:
        installed = {
            (table, trigger)
            for table, trigger, _function, _events in migration.ALL_TRIGGER_SPECS
            if migration.correction_knowledge_trigger_installed(conn, table, trigger)
        }
    assert installed == {
        ("correction_events", "trg_correction_events_immutable"),
        ("correction_events", "trg_correction_events_truncate_guard"),
    }


def test_d5_truncate_requires_maintenance_context(initialized_database, default_tenant_id) -> None:
    """**审查打回项 3**：行级触发器对 TRUNCATE 不触发 ⇒ 语句级守卫必须拦住 ``CASCADE``。

    实测背景：裸 ``TRUNCATE correction_events`` 会被成员表外键以 ``0A000`` 挡（顺带），
    但 ``TRUNCATE correction_events CASCADE`` 会放行并清空全部事件。
    """

    sql, params = _insert_event_sql(default_tenant_id)
    with engine.begin() as conn:  # 先**提交**一行，供最后核对"维护上下文可回滚"
        event_id = conn.execute(text(sql), params).scalar_one()

    with engine.connect() as conn:
        trans = conn.begin()
        try:
            conn.execute(text("SET LOCAL lock_timeout = '5s'"))
            with pytest.raises(DBAPIError) as excinfo:
                conn.execute(text("TRUNCATE correction_events CASCADE"))
            assert excinfo.value.orig.pgcode == "55000", excinfo.value.orig
        finally:
            trans.rollback()

    with engine.connect() as conn:
        trans = conn.begin()
        try:
            conn.execute(text("SET LOCAL lock_timeout = '5s'"))
            conn.execute(text(f"SET LOCAL {migration.MAINTENANCE_SETTING} = 'on'"))
            conn.execute(text("TRUNCATE correction_events CASCADE"))
            assert conn.execute(
                text("SELECT count(*) FROM correction_events")
            ).scalar_one() == 0
        finally:
            trans.rollback()  # 事务级：回滚后事件原样还在

    with engine.connect() as conn:
        assert conn.execute(
            text("SELECT count(*) FROM correction_events WHERE id = :id"), {"id": event_id}
        ).scalar_one() == 1


# ============================================================================
# E 组：两条要求（旧表兼容 + 不迁移成 active knowledge）
# ============================================================================


#: 迁移模块**不得出现**的数据操作/搬运通道（Q7② 第 1 条机械保证）。
#: 后三条是 E7.1 审查打回项 4 补的：``TRUNCATE``、``CREATE TABLE … AS SELECT``、``COPY … FROM``
#: 都是"把旧数据搬进新表"或"绕过不可变性"的结构性通道，必须与 INSERT/UPDATE/DELETE 同罪。
MIGRATION_DML_PATTERNS: tuple[str, ...] = (
    r"\bINSERT\s+INTO\b",
    r"\bUPDATE\s+\w+\s+SET\b",
    r"\bDELETE\s+FROM\b",
    r"\.insert\(",
    r"\.update\(",
    r"\.delete\(",
    # ``TRUNCATE <表>``：**不**误伤触发器事件关键字 ``BEFORE TRUNCATE ON <表>``
    r"\bTRUNCATE\s+(?!ON\b)\w",
    r"\bCREATE\s+(?:UNLOGGED\s+|TEMP(?:ORARY)?\s+)?TABLE\b[^;]*\bAS\b",
    r"\bCOPY\s+\w+[^;]*\bFROM\b",
    r"\bSELECT\b[^;]*\bINTO\b",
)


def _executable_source(path) -> str:
    """模块的**可执行源码文本**（AST unparse，docstring 已剔除）。

    为什么不用原始文本：docstring 会写到"某某语句能绕过守卫"这类说明，把说明文字当违规是
    假阳性；判据要落在**真会执行的代码**上（与业务词表扫描同口径）。
    """

    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None)
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    node.body = body[1:] or [ast.Pass()]
    return ast.unparse(tree)


def _migration_dml_hits(source: str) -> list[str]:
    """返回命中的模式（空 = 零 DML）；供真实模块与**植入探针**共用同一判据。"""

    return [
        pattern
        for pattern in MIGRATION_DML_PATTERNS
        if re.search(pattern, source, re.IGNORECASE)
    ]


def test_e1_migration_module_has_no_dml() -> None:
    """Q7②①：迁移模块**零 DML** ⇒ 旧数据在结构上不可能被搬进新表。"""

    path = APP_DIR / "migrations" / "correction_knowledge_v2.py"
    assert _migration_dml_hits(_executable_source(path)) == []

    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {"insert", "update", "delete"}, ast.dump(node)


def test_e9_migration_dml_scanner_catches_planted_statements() -> None:
    """**植入反证**：每条扫描规则都必须能抓到一条真实的搬运/清空语句（守卫不空转）。"""

    probes = {
        "INSERT INTO": "INSERT INTO correction_knowledge (id) SELECT id FROM llm_corrections",
        "UPDATE ... SET": "UPDATE llm_corrections SET hit_count = 0",
        "DELETE FROM": "DELETE FROM llm_corrections",
        ".insert(": "conn.execute(LlmCorrection.__table__.insert().values(...))",
        ".update(": "conn.execute(LlmCorrection.__table__.update().values(...))",
        ".delete(": "conn.execute(LlmCorrection.__table__.delete())",
        "TRUNCATE": "TRUNCATE correction_events CASCADE",
        "CREATE TABLE ... AS": (
            "CREATE TABLE correction_events AS SELECT * FROM llm_corrections"
        ),
        "COPY ... FROM": "COPY correction_knowledge FROM '/tmp/dump.csv' WITH CSV",
        "SELECT ... INTO": "SELECT * INTO correction_events FROM llm_corrections",
    }
    assert len(probes) == len(MIGRATION_DML_PATTERNS)
    for label, statement in probes.items():
        assert _migration_dml_hits(statement), f"扫描器漏掉了植入语句：{label}"
    # 反向：合法的触发器 DDL（含 `UPDATE OR DELETE` 字样）**不得**误报
    assert _migration_dml_hits(
        "CREATE TRIGGER trg BEFORE UPDATE OR DELETE ON correction_events "
        "FOR EACH ROW EXECUTE FUNCTION guard()"
    ) == []
    assert _migration_dml_hits("CREATE OR REPLACE FUNCTION f() RETURNS trigger AS $$ $$") == []


def test_e2_four_write_paths_leave_knowledge_tables_empty(db, default_tenant_id) -> None:
    """Q7②②：跑完 4 条写路径后**两张知识表零行**，且 ``correction_events > 0``（防空转）。"""

    rule = _rule(db, default_tenant_id)
    rule_service.update_rule(db, default_tenant_id, rule.id, RuleUpdate(doc_type="代理协议"))

    graph_rule = _rule(db, default_tenant_id)
    graph_builder_service.apply_graph_edits(
        _StubNeo4j(),
        default_tenant_id,
        "graph_e71_zero_rows",
        [
            GraphEditOp(
                op="update_edge",
                source="增值税发票.价税合计",
                target="报销单.报销金额",
                properties={"rule_text": "发票价税合计与报销金额应一致。"},
            )
        ],
        db=db,
        rule_set_id=graph_rule.rule_set_id,
    )

    row = _review_result(db, default_tenant_id)
    review_service.update_result_status(
        db, default_tenant_id, row.id, verdict="pass", applicability="this_doc_type"
    )
    ledger.record_correction(
        db,
        default_tenant_id,
        scope="rule_edit",
        field="check_category",
        before="信息准确性",
        after="基础判断",
    )
    db.commit()

    assert db.execute(text("SELECT count(*) FROM correction_events")).scalar_one() > 0
    assert db.execute(text("SELECT count(*) FROM correction_knowledge")).scalar_one() == 0
    assert db.execute(
        text("SELECT count(*) FROM correction_knowledge_events")
    ).scalar_one() == 0


def _writers_of(table: str) -> set[str]:
    class_name = {
        "correction_events": "CorrectionEvent",
        "correction_knowledge": "CorrectionKnowledge",
        "correction_knowledge_events": "CorrectionKnowledgeEvent",
    }[table]
    patterns = (
        rf"\b{class_name}\s*\(",
        rf"INSERT\s+INTO\s+{table}\b",
    )
    writers: set[str] = set()
    for module, source in _source_files():
        if module in {"app.models.correction_knowledge", "app.models"}:
            continue
        if any(re.search(pattern, source) for pattern in patterns):
            writers.add(module)
    return writers


def test_e3_writer_registry_is_bidirectional() -> None:
    """Q7②③：写者登记表**双向**——未登记命中即红、登记未命中也红。"""

    for table, registered in ck.KNOWLEDGE_TABLE_WRITERS.items():
        actual = _writers_of(table)
        assert actual == set(registered), (
            f"{table}: 源码命中的写者 {sorted(actual)} != 登记 {sorted(registered)}"
        )
    assert ck.KNOWLEDGE_TABLE_WRITERS["correction_events"] == (
        "app.services.correction_ledger",
    )
    assert ck.KNOWLEDGE_TABLE_WRITERS["correction_knowledge"] == (
        "app.services.knowledge_candidate_service",
    )
    assert ck.KNOWLEDGE_TABLE_WRITERS["correction_knowledge_events"] == (
        "app.services.knowledge_candidate_service",
    )


def test_e4_zero_producer_statuses_listed_and_state_machine() -> None:
    """Q6 诚实清单：E7.2 起 ``candidate``（INSERT）与 ``retired``（人工否决流转）有生产者，
    **E7.3 起**晋升服务再写 ``validated``/``active``/``monitored``/``effective``/``ineffective``
    ⇒ 9 个状态**全部有可观察生产者**，零生产者只剩 ``captured``/``clustered`` **2 项**；
    状态机含终态。"""

    assert ck.KNOWLEDGE_PRODUCER_STATUSES == (
        "candidate",
        "retired",
        "validated",
        "active",
        "monitored",
        "effective",
        "ineffective",
    )
    assert set(ck.KNOWLEDGE_PRODUCER_STATUSES) & set(
        ck.KNOWLEDGE_ZERO_PRODUCER_STATUSES
    ) == set()
    assert ck.KNOWLEDGE_ZERO_PRODUCER_STATUSES == ("captured", "clustered")
    assert set(ck.KNOWLEDGE_PRODUCER_STATUSES) | set(
        ck.KNOWLEDGE_ZERO_PRODUCER_STATUSES
    ) == set(ck.CORRECTION_KNOWLEDGE_STATUSES)
    assert ck.can_transition_knowledge(None, "captured") is True
    assert ck.can_transition_knowledge("captured", "captured") is True
    assert ck.can_transition_knowledge("captured", "clustered") is True
    assert ck.can_transition_knowledge("captured", "active") is False
    assert ck.can_transition_knowledge("captured", "retired") is True
    assert ck.can_transition_knowledge("retired", "captured") is False
    assert ck.can_transition_knowledge("retired", "retired") is True
    assert ck.can_transition_knowledge("captured", "unknown") is False
    # 全链路可达：captured → … → retired
    chain = ("clustered", "candidate", "validated", "active", "monitored", "effective")
    current = "captured"
    for target in chain:
        assert ck.can_transition_knowledge(current, target) is True
        current = target
    assert ck.can_transition_knowledge(current, "retired") is True
    assert ck.IMMUTABLE_ORM_GUARD_REGISTERED_FOR == "E7.2"


def test_e5_zero_writer_columns_registered_and_unwritten() -> None:
    """Q6 诚实清单第 3 条：零写者列**完整登记**，且知识表的写者**恰是候选服务**。

    "零写者"由机制保证：写者登记表（``KNOWLEDGE_TABLE_WRITERS``）双向（``test_e3``）⇒
    E7.1 之后只有 ``knowledge_candidate_service`` 能写这两张表，而它**只写**登记为非零写者的列。
    本用例再钉一条**完整性**：知识表的每一列都必须在"零写者清单"或"允许的非零写者集合"里
    —— 将来新增列而不登记就会红。
    """

    structural = ck.KNOWLEDGE_STRUCTURAL_COLUMNS
    for table, model in (
        (ck.CORRECTION_KNOWLEDGE_TABLE, CorrectionKnowledge),
        (ck.CORRECTION_KNOWLEDGE_EVENT_TABLE, CorrectionKnowledgeEvent),
    ):
        zero_writer = {
            column for name, column in ck.KNOWLEDGE_ZERO_WRITER_COLUMNS if name == table
        }
        written = set(ck.KNOWLEDGE_WRITER_COLUMNS[table])
        columns = {column.name for column in model.__table__.columns}
        assert zero_writer <= columns, (table, sorted(zero_writer - columns))
        # 三向穷尽且互不相交：结构列 ∪ 有写者列 ∪ 零写者列 == 全部列
        assert zero_writer.isdisjoint(written), (table, sorted(zero_writer & written))
        assert columns == zero_writer | written | set(structural[table]), (
            table,
            sorted(columns ^ (zero_writer | written | set(structural[table]))),
        )
        assert ck.KNOWLEDGE_TABLE_WRITERS[table] == (
            "app.services.knowledge_candidate_service",
        )
        assert _writers_of(table) == {"app.services.knowledge_candidate_service"}


def _business_registry() -> set[str]:
    """仓库既有的业务词表（**数据驱动**：不在这里再造第二份词表）。"""

    from app import constants

    registry = {str(value) for value in constants.ALL_DOC_TYPES}
    registry |= {str(value) for value in constants.CHECK_CATEGORIES}
    for alias, canonical in constants.DOC_TYPE_ALIASES.items():
        registry.add(str(alias))
        registry.add(str(canonical))
    registry |= {str(name) for name in constants.FIELD_TEMPLATES}
    return {value for value in registry if value}


def _business_vocabulary_hits(source: str, registry: set[str]) -> list[str]:
    """AST：取出**非 docstring** 的字符串字面量，返回其中的业务词命中（供探针反证复用）。"""

    tree = ast.parse(source)
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None)
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    docstrings.add(id(body[0].value))
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in docstrings or not node.value:
                continue
            if any(term in node.value for term in registry):
                hits.append(node.value)
    return hits


def test_e6_no_business_vocabulary_in_new_modules() -> None:
    """零业务词表：新模块的**可执行字符串字面量**里不得出现既有业务词（AST 扫描）。

    判据是数据驱动的：命中集合来自仓库既有注册表（文件类型 / 别名 / 检查项 / 字段模板），
    本文件**不维护第二份词表**。
    """

    registry = _business_registry()
    assert {"增值税发票", "信息准确性"} <= registry  # 注册表本身非空（判据不空转）
    for relative in ("models/correction_knowledge.py", "migrations/correction_knowledge_v2.py"):
        source = (APP_DIR / relative).read_text(encoding="utf-8")
        violations = _business_vocabulary_hits(source, registry)
        assert violations == [], (relative, violations)


def test_e7_business_vocabulary_probe_is_not_vacuous() -> None:
    """**植入探针反证**：把业务词写进新模块（合成源码）⇒ 同一个判据必须报红。"""

    registry = _business_registry()
    probe = (
        "from sqlalchemy import CheckConstraint\n"
        'PROBE_BUSINESS = "增值税发票"\n'
        "def f():\n"
        '    """docstring 里的业务词不算（只扫可执行字面量）：代理协议"""\n'
        "    return CheckConstraint(\"doc_type = '信息准确性'\", name='ck_probe')\n"
    )
    hits = _business_vocabulary_hits(probe, registry)
    assert "增值税发票" in hits
    assert "doc_type = '信息准确性'" in hits
    assert not any("docstring" in hit for hit in hits)
    assert _business_vocabulary_hits(
        (APP_DIR / "models/correction_knowledge.py").read_text(encoding="utf-8"), registry
    ) == []


def test_e8_no_settings_dependency_in_ledger_path() -> None:
    """本任务**零 mode 分支**：账本与迁移都不 import、不调用 mode 开关。"""

    for relative in ("services/correction_ledger.py", "migrations/correction_knowledge_v2.py"):
        source = (APP_DIR / relative).read_text(encoding="utf-8")
        assert "knowledge_promotion_v2_mode" not in source, relative
        imported: list[str] = []
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom):
                imported.append(node.module or "")
            elif isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
        assert not any("settings_service" in name for name in imported), imported
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Attribute):
                assert node.attr not in {"flag", "effective", "mode_of"}, ast.dump(node)


# ============================================================================
# F 组：回灌清单（C3）
# ============================================================================


def _legacy_row(db, tenant_id, **kwargs) -> LlmCorrection:
    signature = kwargs.pop("signature", None) or ledger._signature(
        kwargs.get("scope"), kwargs.get("rule_set_id"), kwargs["field"],
        kwargs["before"], kwargs["after"],
    )
    row = LlmCorrection(
        tenant_id=tenant_id,
        signature=signature,
        hit_count=kwargs.pop("hit_count", 1),
        first_seen=_utcnow(),
        last_seen=_utcnow(),
        **kwargs,
    )
    db.add(row)
    db.commit()
    return row


def test_f1_fallback_is_byte_identical_without_events(db, default_tenant_id) -> None:
    """无事件行时走**原实现的同一份渲染代码**：与手写期望串**完全相等**。"""

    _legacy_row(
        db,
        default_tenant_id,
        scope="rule_edit",
        field="doc_type",
        before="采购合同",
        after="采购协议",
        doc_type="增值税发票",
        hit_count=2,
    )
    digest = ledger.corrections_digest(db, default_tenant_id)
    assert digest == "- [增值税发票] 文件类型：把「采购合同」改为「采购协议」（人工修正 2 次）"
    assert digest == ledger._legacy_corrections_digest(db, default_tenant_id)

    _legacy_row(
        db,
        default_tenant_id,
        scope="review_judge",
        field="result",
        before="fail",
        after="pass",
        context="规则：发票价税合计应等于报销单报销金额。；模型原判：金额不一致",
        hit_count=3,
    )
    judge = ledger.judge_corrections_digest(db, default_tenant_id)
    assert judge == (
        "- 人工把「不通过」纠正为「通过」："
        "规则：发票价税合计应等于报销单报销金额。；模型原判：金额不一致（人工纠正 3 次）"
    )
    assert judge == ledger._legacy_judge_corrections_digest(db, default_tenant_id)


def test_f2_event_digest_has_applicability_line_and_recurrence(db, default_tenant_id) -> None:
    """读事件后：适用范围**独立一行**；``（人工纠正 N 次）`` 按 ``semantic_fingerprint`` 计。"""

    reasons = ("金额不一致", "缺章", "税率不符")
    for reason in reasons:
        row = _review_result(db, default_tenant_id, issue_desc=reason)
        review_service.update_result_status(
            db, default_tenant_id, row.id, verdict="pass", note=reason, applicability="tenant"
        )
    digest = ledger.judge_corrections_digest(db, default_tenant_id)
    lines = digest.splitlines()
    assert sum(1 for line in lines if line.startswith("- 人工把「不通过」纠正为「通过」")) == 3
    assert all("（人工纠正 3 次）" in line for line in lines if line.startswith("- "))
    assert lines.count("  - 适用范围：tenant") == 3
    # 三条不同业务原因各自成行（不再首写者胜）
    assert all(reason in digest for reason in reasons), digest


def test_f3_rule_summary_is_no_longer_lost(db, default_tenant_id) -> None:
    """**承重**：尾部标记串在旧 60 字里不存在、在新 digest 里存在（E6.5 登记项闭环）。"""

    rule_text = (
        "票面价税合计与报销单报销金额在容差内一致并按合同汇率折算以签署日中间价为准marker-Z9"
    )
    row = _review_result(db, default_tenant_id, rule_text=rule_text, issue_desc="金额不一致")
    review_service.update_result_status(
        db,
        default_tenant_id,
        row.id,
        verdict="pass",
        note="口径统一",
        applicability="this_semantic_cluster",
    )
    legacy_digest = ledger._legacy_judge_corrections_digest(db, default_tenant_id)
    new_digest = ledger.judge_corrections_digest(db, default_tenant_id)
    assert "marker-Z9" not in legacy_digest, legacy_digest
    assert "marker-Z9" in new_digest, new_digest
    assert "适用范围：this_semantic_cluster" in new_digest
    # 旧的 60 字窗口被适用范围前缀吃掉：规则摘要的后半段整段丢失（逐字复核，对照证据）
    assert legacy_digest.count("适用范围：this_semantic_cluster") == 1
    assert "签署日中间价为准" not in legacy_digest
    assert "签署日中间价为准" in new_digest


def test_f4_replay_fields_filter_and_budget(db, default_tenant_id) -> None:
    """复刻既有断言：非回放字段不回灌；预算同时约束字符数与行数。"""

    ledger.record_correction(
        db, default_tenant_id, scope="rule_edit", field="doc_type",
        before="采购合同", after="采购协议",
    )
    ledger.record_correction(
        db, default_tenant_id, scope="rule_edit", field="enabled",
        before="true", after="false",
    )
    db.commit()
    digest = ledger.corrections_digest(db, default_tenant_id)
    assert "文件类型" in digest and "采购协议" in digest
    assert "enabled" not in digest and "false" not in digest

    for index in range(30):
        ledger.record_correction(
            db, default_tenant_id, scope="rule_edit", field="doc_type",
            before=f"旧类型{index}", after=f"新类型{index}",
        )
    db.commit()
    budgeted = ledger.corrections_digest(db, default_tenant_id, limit=5, max_chars=100)
    assert len(budgeted) <= 100
    assert len(budgeted.splitlines()) <= 5


def test_f5_existing_digest_assertions_replicated(db, default_tenant_id) -> None:
    """把既有三处 digest 断言复刻为本文件守卫（既有文件**零改动**）。"""

    # ① ``test_correction_ledger.test_digest_filters_fields_and_orders_by_hits``
    ledger.record_correction(
        db, default_tenant_id, scope="rule_edit", field="doc_type",
        before="采购合同", after="采购协议",
    )
    for _ in range(3):
        ledger.record_correction(
            db, default_tenant_id, scope="rule_edit", field="check_category",
            before="信息准确性", after="基础判断",
        )
    ledger.record_correction(
        db, default_tenant_id, scope="rule_edit", field="enabled",
        before="true", after="false",
    )
    db.commit()
    lines = ledger.corrections_digest(db, default_tenant_id).splitlines()
    assert lines[0].startswith("- 检查项"), lines
    assert "3 次" in lines[0]
    digest = "\n".join(lines)
    assert "文件类型" in digest and "采购协议" in digest
    assert "enabled" not in digest and "false" not in digest

    # ② ``test_judge_correction_feedback.test_judge_prompt_carries_human_corrections``
    row = _review_result(db, default_tenant_id)
    review_service.update_result_status(
        db, default_tenant_id, row.id, verdict="pass", note="容差内"
    )
    prompt = review_judge.judge_system_prompt(db, default_tenant_id, "基础判定提示词")
    assert prompt.startswith("基础判定提示词")
    assert "人工纠正过的判定" in prompt
    assert "不通过" in prompt and "通过" in prompt
    assert "价税合计" in prompt


def test_f6_import_digest_carries_corrections(db, default_tenant_id) -> None:
    """闭环：新规则导入时解析提示词仍带上历史修正（读事件后不退化）。"""

    from app.services.rule_import_service import _with_correction_digest

    ledger.record_correction(
        db, default_tenant_id, scope="rule_edit", field="doc_type",
        before="采购合同", after="采购协议",
    )
    db.commit()
    prompt = _with_correction_digest("系统提示词", db, default_tenant_id, uuid.uuid4())
    assert prompt.startswith("系统提示词")
    assert "本租户人工裁定" in prompt
    assert "采购协议" in prompt
    empty = _with_correction_digest("系统提示词", db, uuid.uuid4(), uuid.uuid4())
    assert empty == "系统提示词"


def test_f7_same_rule_set_events_rank_first(db, default_tenant_id) -> None:
    """**审查打回项 1**：事件路径必须保留旧实现的"本规则集优先"（``rule_set_id`` 参与排序）。

    构造与审查者探针 H2 同形：A 集 1 条（**先**发生）+ B 集 20 条（后发生）。
    若无 ``same_set`` 维度，A 的修正会按 recency 排到最后；同时给**无规则集**调用的对照，
    证明这一维真的在起作用（不是"恰好"）。
    """

    rule_a = _rule(db, default_tenant_id)
    set_a = rule_a.rule_set_id
    set_b = _rule_set(db, default_tenant_id).id
    ledger.record_correction(
        db, default_tenant_id, scope="rule_edit", field="doc_type",
        before="采购合同", after="采购协议", rule_set_id=set_a,
    )
    for index in range(20):
        ledger.record_correction(
            db, default_tenant_id, scope="rule_edit", field="doc_type",
            before=f"旧类型{index}", after=f"新类型{index}", rule_set_id=set_b,
        )
    db.commit()

    expected_first = "- 文件类型：把「采购合同」改为「采购协议」（人工修正 1 次）"
    lines = ledger.corrections_digest(db, default_tenant_id, set_a, limit=15).splitlines()
    assert lines[0] == expected_first, lines[:3]
    assert len(lines) == 15

    # 对照①：不给 rule_set_id ⇒ 按 recency，A 的修正排不到第 1（敏感性反证）
    plain = ledger.corrections_digest(db, default_tenant_id, None, limit=15).splitlines()
    assert plain[0] != expected_first, plain[:3]
    assert expected_first not in plain, "A 集修正被挤出了无规则集调用的清单"

    # 对照②：旧实现（回退渲染）同样把 A 排第 1 —— 新路径与旧口径一致
    legacy = ledger._legacy_corrections_digest(db, default_tenant_id, set_a, limit=15).splitlines()
    assert legacy[0] == expected_first, legacy[:3]


def test_f8_unshadowed_legacy_rows_are_still_replayed(db, default_tenant_id) -> None:
    """**审查打回项 2**：切换粒度是**按行**的 —— 旧行不因"该租户有了事件"整片消失。

    并集规则：事件行 + ``NOT EXISTS``（无事件指向）的旧行；**有事件指向的旧行不重复**。
    """

    ledger.record_correction(
        db, default_tenant_id, scope="rule_edit", field="doc_type",
        before="采购合同", after="采购协议",
    )
    db.commit()
    shadowed = db.execute(
        select(LlmCorrection).where(LlmCorrection.before == "采购合同")
    ).scalars().one()
    assert _events(db, CorrectionEvent.legacy_correction_id == shadowed.id)
    # 升级前的旧行：没有事件指向（hit_count=3 是它真实发生过的次数）
    _legacy_row(
        db,
        default_tenant_id,
        signature="legacy-only-e71",
        scope="rule_edit",
        field="doc_type",
        before="旧口径",
        after="新口径",
        hit_count=3,
    )

    digest = ledger.corrections_digest(db, default_tenant_id)
    lines = digest.splitlines()
    assert "- 文件类型：把「旧口径」改为「新口径」（人工修正 3 次）" in lines, lines
    # 有事件指向的旧行只由事件行代表（不重复渲染）
    assert digest.count("把「采购合同」改为「采购协议」") == 1
    assert digest.count("把「旧口径」改为「新口径」") == 1
    # 无事件行时仍然是**整份回退**（逐字相同）
    other_tenant = uuid.uuid4()
    assert ledger.corrections_digest(db, other_tenant) == ""


def test_f9_judge_digest_appends_unshadowed_legacy_rows(db, default_tenant_id) -> None:
    """判定侧同一并集规则（审查打回项 2 的两处切换点都要修）。"""

    row = _review_result(db, default_tenant_id)
    review_service.update_result_status(
        db, default_tenant_id, row.id, verdict="pass", applicability="tenant"
    )
    _legacy_row(
        db,
        default_tenant_id,
        signature="legacy-only-e71-judge",
        scope="review_judge",
        field="result",
        before="fail",
        after="pass",
        context="规则：代理协议应经双方盖章。；模型原判：缺章",
        hit_count=2,
    )
    lines = ledger.judge_corrections_digest(db, default_tenant_id).splitlines()
    assert sum(1 for line in lines if line.startswith("- 人工把")) == 2, lines
    assert any("代理协议应经双方盖章" in line and "（人工纠正 2 次）" in line for line in lines)
    # 有事件指向的那条旧行只由**事件行**代表（不重复渲染成第二行）
    assert sum(1 for line in lines if "发票价税合计应等于报销单报销金额" in line) == 1, lines
    assert sum(1 for line in lines if "代理协议应经双方盖章" in line) == 1, lines


# ============================================================================
# G 组：成员表
# ============================================================================


def _membership_world(db, tenant_id):
    event = CorrectionEvent(
        tenant_id=tenant_id,
        scope="rule_edit",
        field="doc_type",
        before="采购合同",
        after="采购协议",
        semantic_fingerprint="c" * 40,
        event_fingerprint="d" * 40,
    )
    knowledge = CorrectionKnowledge(tenant_id=tenant_id)
    db.add_all([event, knowledge])
    db.flush()
    return event, knowledge


def test_g1_one_event_belongs_to_at_most_one_cluster(db, default_tenant_id) -> None:
    event, first = _membership_world(db, default_tenant_id)
    second = CorrectionKnowledge(tenant_id=default_tenant_id)
    db.add(second)
    db.flush()
    db.add(
        CorrectionKnowledgeEvent(
            tenant_id=default_tenant_id, knowledge_id=first.id, event_id=event.id
        )
    )
    db.flush()
    db.add(
        CorrectionKnowledgeEvent(
            tenant_id=default_tenant_id, knowledge_id=second.id, event_id=event.id
        )
    )
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_g2_deleting_event_removes_membership(db, default_tenant_id) -> None:
    event, knowledge = _membership_world(db, default_tenant_id)
    db.add(
        CorrectionKnowledgeEvent(
            tenant_id=default_tenant_id, knowledge_id=knowledge.id, event_id=event.id
        )
    )
    db.commit()

    with engine.begin() as conn:
        conn.execute(text(f"SET LOCAL {migration.MAINTENANCE_SETTING} = 'on'"))
        conn.execute(text("DELETE FROM correction_events WHERE id = :id"), {"id": event.id})
    # 用一个**全新会话**取证（旧会话的 identity map 里还留着刚被外部删掉的行）
    from app.database import SessionLocal

    with SessionLocal() as probe:
        assert probe.execute(
            text("SELECT count(*) FROM correction_events WHERE id = :id"),
            {"id": event.id},
        ).scalar_one() == 0
        assert probe.execute(
            select(CorrectionKnowledgeEvent).where(
                CorrectionKnowledgeEvent.event_id == event.id
            )
        ).scalars().all() == []


def test_g3_deleting_knowledge_removes_membership_but_keeps_event(
    db, default_tenant_id
) -> None:
    event, knowledge = _membership_world(db, default_tenant_id)
    db.add(
        CorrectionKnowledgeEvent(
            tenant_id=default_tenant_id, knowledge_id=knowledge.id, event_id=event.id
        )
    )
    db.commit()
    db.delete(knowledge)
    db.commit()
    db.expire_all()
    assert db.execute(
        select(CorrectionKnowledgeEvent).where(
            CorrectionKnowledgeEvent.knowledge_id == knowledge.id
        )
    ).scalars().all() == []
    from app.database import SessionLocal

    with SessionLocal() as probe:
        assert probe.execute(
            text("SELECT count(*) FROM correction_events WHERE id = :id"), {"id": event.id}
        ).scalar_one() == 1


def test_g4_cross_tenant_membership_is_blocked(db, two_tenants) -> None:
    tenant_a, tenant_b = two_tenants
    event_b = CorrectionEvent(
        tenant_id=tenant_b.id,
        scope="rule_edit",
        field="doc_type",
        before="采购合同",
        after="采购协议",
        semantic_fingerprint="e" * 40,
        event_fingerprint="f" * 40,
    )
    knowledge_a = CorrectionKnowledge(tenant_id=tenant_a.id)
    db.add_all([event_b, knowledge_a])
    db.flush()
    db.add(
        CorrectionKnowledgeEvent(
            tenant_id=tenant_a.id, knowledge_id=knowledge_a.id, event_id=event_b.id
        )
    )
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()
