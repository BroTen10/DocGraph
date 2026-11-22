# -*- coding: utf-8 -*-
"""Task E1.4：存量规则 → ``legacy_v0`` 版本回填测试（G1–G34 + 审查必修回归 G35–G41）。

计划书 §8 的 34 条用例，按提交切分：

- C2（投影与摘要）：G1–G9；
- C3（回填与条件发布）：G10–G21；
- C4（回滚与引用检查）：G22–G27；
- C5（批量入口与 CLI）：G28–G34。

另加独立审查必修项回归（`test_g35`–`test_g41`）：过期 plan 拒绝与重规划、他人草稿不代发、
非规范 shape 兜底保真、规则集级失败指标、CLI 参数退出码、publishing 中的回填、
`purge_revisions` 跨版本共享修订保护。

夹具复用 ``tests/rule_lifecycle_world.py``（module 级 ``world`` = 一次 DROP SCHEMA +
``init_db()``）；每个用例自建规则集，互不影响。**不联网、不依赖真实 LLM。**

运行：backend/.venv/bin/python -m pytest tests/test_rule_version_backfill.py -q
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, inspect as sa_inspect, select, text

from app.database import Base, engine
from app.migrations import backfill_rule_versions_v0 as cli
from app.models import (
    AuditLog,
    Contract,
    RefactorMetricEvent,
    ReviewTask,
    Rule,
    RuleIdentity,
    RuleRevision,
    RuleSet,
    RuleSetVersion,
    RuleSetVersionItem,
    RuleSourceArtifact,
)
from app.models.rule_lifecycle import (
    RULE_IDENTITY_ORIGINS,
    REVISION_ORIGINS,
    VERSION_SOURCES,
)
from app.models.rule_lifecycle_guards import find_chain_of_thought_key
from app.services import refactor_metrics
from app.services import rule_lifecycle_service as lc
from app.services import rule_version_backfill as backfill
from app.services.rule_lifecycle_hash import (
    HASHED_AST_FIELDS,
    UNHASHED_AST_FIELDS,
    VersionItemDigest,
    hash_canonical_ast,
    hash_version_content,
)
from rule_lifecycle_world import (  # noqa: F401  (world / autouse 夹具由 pytest 发现)
    World,
    _guards_registered,  # noqa: F401  (autouse 夹具由 pytest 从模块命名空间发现)
    make_artifact,
    make_candidate,
    make_finding,
    make_run,
    new_rule_set,
    session_for,
    utcnow,
    world,
)

ALLOWED_AST_KEYS = frozenset(HASHED_AST_FIELDS) | frozenset(UNHASHED_AST_FIELDS)
RULES_TABLE = Base.metadata.tables["rules"]
LIFECYCLE_TABLES = (
    "rule_source_artifacts",
    "rule_identities",
    "rule_revisions",
    "rule_set_versions",
    "rule_set_version_items",
)

#: Tier A 结构（断言两侧都有 field + operator ⇒ 可直接确定性执行）。
TIER_A_STRUCTURE: dict = {
    "condition": {"field": "是否跨境", "operator": "等于", "value": "是"},
    "assertion": {
        "source": {"doc_type": "增值税发票", "field": "价税合计"},
        "target": {"doc_type": "合同", "field": "合同金额"},
        "operator": "不大于",
    },
    "exceptions": [{"text": "小额采购除外"}],
}

#: Tier A′ 结构（存在性要求）。
TIER_A_PRIME_STRUCTURE: dict = {
    "requirement": {
        "items": [
            {"doc_type": "报销单", "field": "部门负责人签字", "must": "signed"},
            {"doc_type": "报销单", "field": "财务负责人签字", "must": "signed"},
        ]
    }
}

#: 混合 obligation（断言 + 存在性要求）⇒ 投影为 Tier A 但 ``legacy_uncompiled=True``。
MIXED_STRUCTURE: dict = {
    "assertion": {
        "source": {"doc_type": "发票", "field": "价税合计"},
        "target": {"doc_type": "合同", "field": "金额"},
        "operator": "不大于",
    },
    "requirement": {"items": [{"doc_type": "发票", "field": "发票号码", "must": "present"}]},
}


# ============================================================================
# 夹具 / 工具
# ============================================================================


@pytest.fixture
def env(world: World) -> SimpleNamespace:
    """每个用例一个独立规则集（避免用例间串味）。"""

    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="backfill")
        db.commit()
        return SimpleNamespace(tenant_id=world.tenant_a, rule_set_id=rule_set.id)


def make_rule(db, rule_set, **overrides) -> Rule:
    """建一条存量规则（默认 confirmed + enabled + Tier A 结构）。"""

    rule_no = overrides.pop("rule_no", None)
    if rule_no is None:
        current = db.execute(
            select(func.max(Rule.rule_no)).where(Rule.rule_set_id == rule_set.id)
        ).scalar_one_or_none()
        rule_no = int(current or 0) + 1
    status = overrides.pop("status", "confirmed")
    fields = dict(
        rule_text="发票价税合计不得大于合同金额",
        doc_type="增值税发票",
        check_category="金额一致性",
        scenario=None,
        tolerance={"amount_percent": 5},
        enabled=True,
        priority=100,
        confidence=0.9,
        intents=["信息准确性"],
        structure=TIER_A_STRUCTURE,
        scope=None,
        provenance=None,
        defects=[],
    )
    fields.update(overrides)
    rule = Rule(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        rule_no=int(rule_no),
        status=status,
        confirmed_at=utcnow() if status == "confirmed" else None,
        confirmed_by="tester" if status == "confirmed" else None,
        **fields,
    )
    db.add(rule)
    db.flush()
    return rule


def seed_rules(db, rule_set, *, count: int = 3) -> list[Rule]:
    """标准三条：Tier A / Tier A′ / Tier B（后者 ``legacy_uncompiled``）。"""

    rules = [
        make_rule(
            db,
            rule_set,
            rule_no=1,
            rule_text="发票价税合计不得大于合同金额",
            intents=["信息准确性", "金额一致性"],
            scenario="trade",
            scope={"doc_types": ["增值税发票", "合同"]},
            provenance={"source_type": "text", "chunk_index": 1, "text": "发票价税合计"},
        ),
        make_rule(
            db,
            rule_set,
            rule_no=2,
            rule_text="报销单应同时具备部门负责人与财务负责人签字",
            doc_type="报销单",
            check_category="齐套性",
            structure=TIER_A_PRIME_STRUCTURE,
            intents=["齐套性"],
            tolerance={},
        ),
        make_rule(
            db,
            rule_set,
            rule_no=3,
            rule_text="运输条款应合理，不得显失公平",
            doc_type="运输合同",
            check_category="条款合理性",
            structure=None,
            intents=["条款合理性"],
            tolerance={},
        ),
    ]
    return rules[:count] if count < len(rules) else rules


def run_backfill(tenant_id, rule_set_id, **kwargs) -> backfill.BackfillUnitResult:
    """走 CLI 批量入口的单规则集回填（真实路径：独立会话 + 独立事务）。"""

    result = cli.backfill_legacy_versions(
        tenant_ids=[tenant_id], rule_set_ids=[rule_set_id], **kwargs
    )
    assert result.rule_set_total == 1
    return result.units[0]


def plan_for(tenant_id, rule_set_id) -> backfill.BackfillUnitPlan:
    with session_for(tenant_id) as db:
        return backfill.plan_legacy_v0_version(
            db, tenant_id=tenant_id, rule_set_id=rule_set_id
        )


def versions_of(tenant_id, rule_set_id, *, source: str | None = None) -> list[RuleSetVersion]:
    with session_for(tenant_id) as db:
        stmt = select(RuleSetVersion).where(
            RuleSetVersion.rule_set_id == rule_set_id
        )
        if source is not None:
            stmt = stmt.where(RuleSetVersion.source == source)
        return list(db.execute(stmt.order_by(RuleSetVersion.version_no)).scalars().all())


def count(db_session, model, *, tenant_id=None, **filters) -> int:
    """计数（显式租户过滤：``select(func.count())`` 不会触发会话级租户条件）。"""

    stmt = select(func.count()).select_from(model)
    if tenant_id is not None and hasattr(model, "tenant_id"):
        stmt = stmt.where(model.tenant_id == tenant_id)
    for key, value in filters.items():
        stmt = stmt.where(getattr(model, key) == value)
    return int(db_session.execute(stmt).scalar_one())


def rule_set_counts(tenant_id, rule_set_id) -> dict[str, int]:
    with session_for(tenant_id) as db:
        version_ids = select(RuleSetVersion.id).where(
            RuleSetVersion.rule_set_id == rule_set_id
        )
        return {
            "versions": count(
                db, RuleSetVersion, tenant_id=tenant_id, rule_set_id=rule_set_id
            ),
            "items": int(
                db.execute(
                    select(func.count())
                    .select_from(RuleSetVersionItem)
                    .where(RuleSetVersionItem.rule_set_version_id.in_(version_ids))
                ).scalar_one()
            ),
            "identities": count(
                db, RuleIdentity, tenant_id=tenant_id, rule_set_id=rule_set_id
            ),
            "revisions": count(
                db, RuleRevision, tenant_id=tenant_id, rule_set_id=rule_set_id
            ),
            "artifacts": count(
                db, RuleSourceArtifact, tenant_id=tenant_id, rule_set_id=rule_set_id
            ),
        }


def audit_counts(tenant_id, rule_set_id=None) -> dict[str, int]:
    with session_for(tenant_id) as db:
        stmt = select(AuditLog.action, func.count()).where(
            AuditLog.tenant_id == tenant_id
        )
        if rule_set_id is not None:
            stmt = stmt.where(
                AuditLog.metadata_json["rule_set_id"].astext == str(rule_set_id)
            )
        rows = db.execute(stmt.group_by(AuditLog.action)).all()
        return {str(action): int(total) for action, total in rows}


def audit_results(tenant_id, action: str, rule_set_id=None) -> list[str]:
    with session_for(tenant_id) as db:
        stmt = select(AuditLog.result).where(
            AuditLog.tenant_id == tenant_id, AuditLog.action == action
        )
        if rule_set_id is not None:
            stmt = stmt.where(
                AuditLog.metadata_json["rule_set_id"].astext == str(rule_set_id)
            )
        return list(db.execute(stmt.order_by(AuditLog.created_at, AuditLog.id)).scalars().all())


def metric_events(tenant_id, rule_set_id=None) -> list[RefactorMetricEvent]:
    with session_for(tenant_id) as db:
        stmt = select(RefactorMetricEvent).where(
            RefactorMetricEvent.tenant_id == tenant_id
        )
        if rule_set_id is not None:
            stmt = stmt.where(
                RefactorMetricEvent.refs["rule_set_id"].astext == str(rule_set_id)
            )
        return list(
            db.execute(stmt.order_by(RefactorMetricEvent.created_at, RefactorMetricEvent.id))
            .scalars()
            .all()
        )


def snapshot_rule_rows(tenant_id, rule_set_id) -> list[tuple]:
    """``rules`` 全列快照（**含 updated_at**），逐字段可比对。"""

    with session_for(tenant_id) as db:
        rows = db.execute(
            select(RULES_TABLE)
            .where(RULES_TABLE.c.rule_set_id == rule_set_id)
            .order_by(RULES_TABLE.c.rule_no)
        ).all()
        return [tuple(row) for row in rows]


def table_dump(tenant_id, table: str) -> list[tuple]:
    with session_for(tenant_id) as db:
        target = Base.metadata.tables[table]
        return sorted(tuple(row) for row in db.execute(select(target)).all())


#: 写语句是否命中 ``rules`` 表（容忍引号 / ``public.`` 模式限定 / ``ONLY``）。
_RULES_WRITE_RE = re.compile(
    r"^(insert\s+into|update|delete\s+from)\s+(only\s+)?(public\.)?[\"`]?rules[\"`]?\b",
    re.IGNORECASE,
)


def _touches_rules_table(sql: str) -> bool:
    return bool(_RULES_WRITE_RE.match(sql.strip()))


@contextmanager
def capture_statements():
    """引擎级 SQL 捕获（断言回填链路**从不 UPDATE rules**）。"""

    captured: list[str] = []

    def _listener(conn, cursor, statement, parameters, context, executemany):
        captured.append(statement)

    event.listen(engine, "before_cursor_execute", _listener)
    try:
        yield captured
    finally:
        event.remove(engine, "before_cursor_execute", _listener)


def rule_row_by_no(tenant_id, rule_set_id, rule_no: int) -> Rule:
    with session_for(tenant_id) as db:
        return db.execute(
            select(Rule).where(
                Rule.rule_set_id == rule_set_id, Rule.rule_no == rule_no
            )
        ).scalars().one()


def projection_of(rule: Rule) -> backfill.LegacyRuleProjection:
    return backfill.project_rule_row(rule, artifact_id=uuid.uuid4())


# ============================================================================
# C2 / G1–G9：投影与摘要
# ============================================================================


def test_g1_projection_reuses_shadow_adapter_for_rule_row() -> None:
    rule = Rule(
        id=uuid.uuid4(),
        rule_set_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        rule_no=7,
        rule_text="发票价税合计不得大于合同金额",
        doc_type="增值税发票",
        check_category="金额一致性",
        structure=TIER_A_STRUCTURE,
        tolerance={"amount_percent": 5},
        intents=["信息准确性"],
        priority=10,
        confidence=0.9,
        status="confirmed",
        enabled=True,
    )
    projection = projection_of(rule)
    ast = projection.canonical_ast

    assert set(ast) <= ALLOWED_AST_KEYS
    assert hash_canonical_ast(ast) == projection.fingerprint
    assert ast["obligation"] == "compare" and ast["operator"] == "不大于"
    assert ast["subject"] == {"doc_type": "增值税发票", "field": "价税合计"}
    assert ast["object"] == {"doc_type": "合同", "field": "合同金额"}
    assert ast["execution_hint"] == "deterministic"
    # E1.4 侧：无 run 引用 + 可反查 live 规则
    assert ast["atomic_id"] == f"legacy.rule.{rule.id}"
    assert ast["source_refs"][0]["run_id"] is None
    assert ast["provenance"]["origin"] == backfill.BACKFILL_PROVENANCE_ORIGIN
    assert ast["metadata"]["legacy_backfill"]["live_rule_id"] == str(rule.id)
    assert ast["metadata"]["legacy_backfill"]["rule_no"] == 7
    assert ast["metadata"]["legacy_structure"] == TIER_A_STRUCTURE


def test_g2_uncompiled_rule_does_not_fabricate_ast_fields() -> None:
    rule = Rule(
        id=uuid.uuid4(),
        rule_set_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        rule_no=3,
        rule_text="运输条款应合理，不得显失公平",
        doc_type="运输合同",
        check_category="条款合理性",
        structure=None,
        tolerance={},
        intents=[],
        priority=100,
        status="confirmed",
        enabled=True,
    )
    ast = projection_of(rule).canonical_ast

    assert ast["legacy_uncompiled"] is True
    assert ast["obligation"] == "semantic"
    for forbidden in (
        "quantifier",
        "at_least_n",
        "aggregate",
        "currency",
        "unit",
        "group_id",
        "group_kind",
    ):
        assert forbidden not in ast
    # 不得伪造断言两侧与操作性字段
    assert "object" not in ast and "operator" not in ast
    assert "evidence_requirements" not in ast
    assert ast["metadata"]["legacy_backfill"]["rule_status"] == "confirmed"


def test_g3_multi_obligation_rule_is_uncompiled_but_keeps_requirements() -> None:
    rule = Rule(
        id=uuid.uuid4(),
        rule_set_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        rule_no=4,
        rule_text="发票金额不得超合同，且必须有发票号码",
        doc_type="发票",
        structure=MIXED_STRUCTURE,
        tolerance={},
        intents=[],
        priority=100,
        status="confirmed",
        enabled=True,
    )
    projection = projection_of(rule)
    ast = projection.canonical_ast

    assert ast["legacy_uncompiled"] is True
    assert projection.legacy_reason == "multi_obligation"
    assert ast["obligation"] == "compare"  # 主 obligation 仍是 compare
    # **与计划书的偏离（以现实为准）**：E1.3 的 Tier A 分支不把 requirement.items 写进
    # HASHED 的 ``evidence_requirements``（只有 Tier A′ 分支才写），而 C1 要求 E1.3 输出
    # 逐字节不变，因此 E1.4 的保真载体是 UNHASHED 的 ``metadata.legacy_structure``。
    assert "evidence_requirements" not in ast
    assert (
        ast["metadata"]["legacy_structure"]["requirement"]["items"]
        == MIXED_STRUCTURE["requirement"]["items"]
    )
    assert ast["metadata"]["legacy_reason"] == "multi_obligation"


def test_g4_legacy_payloads_are_preserved_in_metadata() -> None:
    scope = {"doc_types": ["增值税发票", "合同"]}
    provenance = {"source_type": "text", "chunk_index": 3, "text": "发票价税合计"}
    tolerance = {"amount_percent": 5, "time_days": 0}
    rule = Rule(
        id=uuid.uuid4(),
        rule_set_id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        rule_no=1,
        rule_text="发票价税合计不得大于合同金额",
        doc_type="增值税发票",
        check_category="金额一致性",
        scenario="trade",
        structure=TIER_A_STRUCTURE,
        scope=scope,
        provenance=provenance,
        tolerance=tolerance,
        intents=["信息准确性", "金额一致性"],
        priority=10,
        confidence=0.9,
        status="confirmed",
        enabled=True,
    )
    ast = projection_of(rule).canonical_ast

    assert ast["metadata"]["legacy_scope"] == scope
    assert ast["metadata"]["legacy_structure"] == TIER_A_STRUCTURE
    assert ast["metadata"]["legacy_provenance"] == provenance
    assert ast["metadata"]["scenario"] == "trade"
    assert ast["tolerance"] == tolerance
    # 意图：首项是 check_category，其余原样保留
    assert ast["intents"] == ["金额一致性", "信息准确性"]
    assert ast["condition"] == [TIER_A_STRUCTURE["condition"]]
    assert ast["exceptions"] == TIER_A_STRUCTURE["exceptions"]
    # provenance.legacy 填真值，但不编造 E1.3 的 outcome 词表值
    legacy = ast["provenance"]["legacy"]
    assert legacy["outcome"] is None
    assert legacy["live_rule_id"] == str(rule.id)
    assert legacy["live_rule_code"] == "R0001"
    assert legacy["live_rule_status"] == "confirmed"
    assert legacy["live_rule_enabled"] is True
    assert ast["metadata"]["legacy_schema"]["tier"] == "A"


def test_g5_cot_keys_are_dropped_from_copied_legacy_blobs(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="cot")
        make_rule(
            db,
            rule_set,
            rule_no=1,
            structure={
                "assertion": MIXED_STRUCTURE["assertion"],
                "condition": {"field": "是否跨境", "operator": "等于", "value": "是",
                              "cot": "条件里的思维链键"},
                "chain_of_thought": "先看金额再看签字",
                "nested": {"thinkingProcess": "…", "ok": 1},
            },
            # tolerance / intents 会**原样**进 HASHED AST，同样必须过 sanitizer
            tolerance={"amount_percent": 5, "reasoning": "容差里的思维链键"},
            provenance={"source_type": "text", "reasoning": "内部推理", "text": "原文"},
        )
        db.commit()
        rule_set_id = rule_set.id

    plan = plan_for(env.tenant_id, rule_set_id)
    ast = plan.asts[0].canonical_ast
    assert find_chain_of_thought_key(ast) is None
    assert "chain_of_thought" not in json.dumps(ast["metadata"]["legacy_structure"])
    # HASHED 侧也不得残留：tolerance 只留非思维链键，condition 同理
    assert ast["tolerance"] == {"amount_percent": 5}
    assert ast["condition"] == [
        {"field": "是否跨境", "operator": "等于", "value": "是"}
    ]
    assert ast["metadata"]["legacy_backfill"]["dropped_chain_of_thought_keys"] >= 4
    assert plan.dropped_chain_of_thought_keys >= 4

    # 真库 INSERT 不抛（E1.1 的 jsonb_policy_watcher 在岗）
    unit = run_backfill(env.tenant_id, rule_set_id)
    assert unit.state in ("created_published", "created_draft")
    with session_for(env.tenant_id) as db:
        revision = db.execute(
            select(RuleRevision).where(RuleRevision.rule_set_id == rule_set_id)
        ).scalars().one()
        assert find_chain_of_thought_key(revision.canonical_ast) is None
        assert (
            revision.canonical_ast["metadata"]["legacy_backfill"][
                "dropped_chain_of_thought_keys"
            ]
            >= 4
        )
        assert revision.canonical_ast["tolerance"] == {"amount_percent": 5}


def test_g6_oversized_legacy_blob_is_truncated_with_hash(env: SimpleNamespace) -> None:
    big_structure = {"big": "x" * 70000, "note": "y"}
    big_provenance = {"source_type": "text", "text": "z" * 9000}
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="big")
        make_rule(
            db,
            rule_set,
            rule_no=1,
            structure=big_structure,
            provenance=big_provenance,
        )
        db.commit()
        rule_set_id = rule_set.id

    ast = plan_for(env.tenant_id, rule_set_id).asts[0].canonical_ast

    def _digest_and_size(payload) -> tuple[str, int]:
        raw = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest(), len(raw)

    structure_placeholder = ast["metadata"]["legacy_structure"]
    expected_digest, expected_size = _digest_and_size(big_structure)
    assert structure_placeholder["truncated"] is True
    assert structure_placeholder["sha256"] == expected_digest
    assert structure_placeholder["bytes"] == expected_size > backfill.LEGACY_STRUCTURE_MAX_BYTES
    assert structure_placeholder["top_level_keys"] == ["big", "note"]

    provenance_placeholder = ast["metadata"]["legacy_provenance"]
    expected_prov_digest, expected_prov_size = _digest_and_size(big_provenance)
    assert provenance_placeholder["truncated"] is True
    assert provenance_placeholder["sha256"] == expected_prov_digest
    assert provenance_placeholder["bytes"] == expected_prov_size > backfill.LEGACY_PROVENANCE_MAX_BYTES

    # 截断不影响内容哈希（UNHASHED），且真库可落
    assert hash_canonical_ast(ast) == plan_for(env.tenant_id, rule_set_id).asts[0].content_hash
    unit = run_backfill(env.tenant_id, rule_set_id)
    assert unit.state in ("created_published", "created_draft")


def test_g7_only_confirmed_and_enabled_rules_are_included(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="quadrant")
        included = make_rule(db, rule_set, rule_no=1, status="confirmed", enabled=True)
        excluded = [
            make_rule(db, rule_set, rule_no=2, status="confirmed", enabled=False),
            make_rule(db, rule_set, rule_no=3, status="pending", enabled=True),
            make_rule(db, rule_set, rule_no=4, status="pending", enabled=False),
        ]
        db.commit()
        rule_set_id = rule_set.id

    plan = plan_for(env.tenant_id, rule_set_id)
    assert [entry.rule_no for entry in plan.asts] == [1]
    assert plan.rule_total == 4 and plan.excluded_disabled == 3
    assert plan.snapshot.rule_count == 1

    unit = run_backfill(env.tenant_id, rule_set_id)
    assert unit.rule_count == 1 and unit.excluded_disabled == 3
    assert rule_set_counts(env.tenant_id, rule_set_id)["identities"] == 1
    with session_for(env.tenant_id) as db:
        keys = set(
            db.execute(
                select(RuleIdentity.rule_key).where(RuleIdentity.rule_set_id == rule_set_id)
            )
            .scalars()
            .all()
        )
    assert keys == {f"legacy.rule.{included.id}"}
    for rule in excluded:
        assert f"legacy.rule.{rule.id}" not in keys


def test_g8_rule_set_without_confirmed_rules_is_exempt(env: SimpleNamespace) -> None:
    # ① 完全空的规则集
    with session_for(env.tenant_id) as db:
        empty = new_rule_set(db, env.tenant_id, prefix="empty")
        db.commit()
        empty_id = empty.id
    # ② 只有 pending 规则
    with session_for(env.tenant_id) as db:
        pending = new_rule_set(db, env.tenant_id, prefix="pending")
        make_rule(db, pending, rule_no=1, status="pending", enabled=True)
        db.commit()
        pending_id = pending.id

    for rule_set_id in (empty_id, pending_id):
        plan = plan_for(env.tenant_id, rule_set_id)
        assert plan.state == "no_rules" and plan.reason_code == "no_rules"
        assert plan.expected_content_hash is None and plan.asts == ()
        unit = run_backfill(env.tenant_id, rule_set_id)
        assert unit.state == "no_rules" and unit.version_id is None
        assert rule_set_counts(env.tenant_id, rule_set_id) == {
            "versions": 0,
            "items": 0,
            "identities": 0,
            "revisions": 0,
            "artifacts": 0,
        }
        events = metric_events(env.tenant_id, rule_set_id)
        assert events[-1].reason_code == "no_rules"
        assert events[-1].event_type == "import_summary"


def test_g9_backfill_does_not_change_live_rule_rows(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="immutable")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    before = snapshot_rule_rows(env.tenant_id, rule_set_id)
    with capture_statements() as statements:
        unit = run_backfill(env.tenant_id, rule_set_id)
    after = snapshot_rule_rows(env.tenant_id, rule_set_id)

    assert unit.state == "created_published"
    assert before == after and before  # 全列（含 updated_at）逐字段相等
    # 捕获器自身必须有效（否则"没抓到 UPDATE rules"是假阴性）
    assert any(
        re.match(r"^insert\s+into\s+(public\.)?rule_set_versions\b", sql.strip(), re.IGNORECASE)
        for sql in statements
    ), "SQL 捕获器为空，断言不可信"
    writes = [sql for sql in statements if _touches_rules_table(sql)]
    assert writes == [], f"回填链路触碰了 rules 表: {writes}"


# ============================================================================
# C3 / G10–G21：回填与条件发布
# ============================================================================


def test_g10_first_backfill_publishes_when_no_published_version(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="first")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    unit = run_backfill(env.tenant_id, rule_set_id)

    assert unit.state == "created_published" and unit.reason_code is None
    assert unit.version_status == "published" and unit.version_no == 1
    assert unit.revision_created == 3 and unit.revision_reused == 0
    assert unit.uncompiled_total == 1
    version = versions_of(env.tenant_id, rule_set_id)[0]
    assert version.source == backfill.BACKFILL_SOURCE
    assert version.label == backfill.BACKFILL_VERSION_LABEL
    assert version.publish_run_id is None
    assert version.published_at is not None and version.published_by == backfill.BACKFILL_ACTOR
    assert version.created_by == backfill.BACKFILL_ACTOR
    assert version.parent_version_id is None
    assert version.stats["item_total"] == 3
    assert version.stats["legacy_uncompiled_members"] == 1
    assert version.content_hash == unit.content_hash


def test_g11_backfill_never_supersedes_existing_published_version(env: SimpleNamespace) -> None:
    from rule_lifecycle_world import make_version

    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="keeps-published")
        seed_rules(db, rule_set)
        existing = make_version(db, rule_set, version_no=1, status="published")
        db.commit()
        rule_set_id = rule_set.id
        existing_id = existing.id

    unit = run_backfill(env.tenant_id, rule_set_id)

    assert unit.state == "created_draft"
    assert unit.reason_code == backfill.BACKFILL_REASON_PUBLISHED_EXISTS
    assert unit.published_version_id == existing_id
    assert unit.version_status == "draft"
    versions = versions_of(env.tenant_id, rule_set_id)
    assert len(versions) == 2
    assert versions[0].id == existing_id and versions[0].status == "published"
    assert versions[0].superseded_by_version_id is None
    assert versions[0].superseded_at is None
    assert versions[1].parent_version_id == existing_id
    assert audit_counts(env.tenant_id, rule_set_id).get(lc.AUDIT_VERSION_SUPERSEDED, 0) == 0


def test_g12_gate_denied_keeps_draft_and_writes_denial_audit(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="gate")
        seed_rules(db, rule_set)
        artifact = make_artifact(db, rule_set)
        run = make_run(db, rule_set, artifact)
        make_finding(
            db, rule_set, run, blocking=True, severity="error", status="open",
            reason_code="boundary_overlap",
        )
        db.commit()
        rule_set_id = rule_set.id

    unit = run_backfill(env.tenant_id, rule_set_id)

    assert unit.state == "created_draft"
    assert unit.reason_code == backfill.BACKFILL_REASON_GATE_DENIED
    assert unit.version_status == "draft"
    version = versions_of(env.tenant_id, rule_set_id)[0]
    assert version.status == "draft" and version.published_at is None
    counts = audit_counts(env.tenant_id, rule_set_id)
    assert counts.get(lc.AUDIT_PUBLISH_DENIED, 0) == 1
    assert counts.get(backfill.AUDIT_BACKFILL_VERSION_CREATED, 0) == 1
    assert audit_results(env.tenant_id, lc.AUDIT_PUBLISH_DENIED, rule_set_id) == ["denied"]
    assert audit_results(
        env.tenant_id, backfill.AUDIT_BACKFILL_VERSION_CREATED, rule_set_id
    ) == ["skipped"]
    event = metric_events(env.tenant_id, rule_set_id)[-1]
    assert event.event_type == "import_failure" and event.reason_code == "blocking_finding"


def test_g13_ungated_publish_requires_flag_and_maintenance_context(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="ungated")
        seed_rules(db, rule_set)
        artifact = make_artifact(db, rule_set)
        run = make_run(db, rule_set, artifact)
        make_finding(db, rule_set, run, blocking=True, severity="error", status="open")
        db.commit()
        rule_set_id = rule_set.id

    with session_for(env.tenant_id) as db:
        plan = backfill.plan_legacy_v0_version(
            db, tenant_id=env.tenant_id, rule_set_id=rule_set_id
        )
        unit = backfill.apply_legacy_v0_version(db, plan, publish=False)
        db.commit()
    assert unit.state == "created_draft" and unit.reason_code is None
    version = versions_of(env.tenant_id, rule_set_id)[0]
    assert version.status == "draft"

    # ① 免门禁发布**必须**在维护上下文内，否则服务层直接拒绝
    with session_for(env.tenant_id) as db:
        with pytest.raises(lc.LifecycleValidationError) as excinfo:
            lc.publish_version(
                db,
                tenant_id=env.tenant_id,
                version_id=version.id,
                allow_ungated_publish=True,
            )
        assert excinfo.value.code == "ungated_publish_requires_maintenance"
        db.rollback()

    # ② 不开 allow_ungated：走门禁 → 被影子 blocking Finding 挡住，版本留在 draft
    gated = run_backfill(env.tenant_id, rule_set_id)
    assert gated.state == "duplicate_draft"
    assert gated.reason_code == backfill.BACKFILL_REASON_GATE_DENIED
    assert versions_of(env.tenant_id, rule_set_id)[0].status == "draft"

    # ③ 显式 allow_ungated=True：免门禁发布 + publish.ungated 审计
    unit = run_backfill(env.tenant_id, rule_set_id, allow_ungated=True)
    assert unit.state == "published_existing_draft"
    assert unit.version_id == version.id
    assert versions_of(env.tenant_id, rule_set_id)[0].status == "published"
    assert audit_counts(env.tenant_id, rule_set_id).get(lc.AUDIT_PUBLISH_UNGATED, 0) == 1
    assert audit_results(env.tenant_id, lc.AUDIT_PUBLISH_UNGATED, rule_set_id) == ["ungated"]
    assert audit_counts(env.tenant_id, rule_set_id).get(lc.AUDIT_PUBLISH_DENIED, 0) == 1


def test_g14_rerun_is_idempotent_no_new_version(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="idem")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    first = run_backfill(env.tenant_id, rule_set_id)
    assert first.state == "created_published"
    counts_after_first = rule_set_counts(env.tenant_id, rule_set_id)
    audits_after_first = audit_counts(env.tenant_id, rule_set_id)

    second = run_backfill(env.tenant_id, rule_set_id)

    assert second.state == "duplicate_published"
    assert second.reason_code == backfill.BACKFILL_REASON_DUPLICATE
    assert second.version_id == first.version_id
    assert second.revision_created == 0 and second.revision_reused == 0
    assert rule_set_counts(env.tenant_id, rule_set_id) == counts_after_first
    # 零生命周期写入：不新增"版本级"审计动作
    audits_after_second = audit_counts(env.tenant_id, rule_set_id)
    assert audits_after_second.get(backfill.AUDIT_BACKFILL_VERSION_CREATED, 0) == audits_after_first.get(
        backfill.AUDIT_BACKFILL_VERSION_CREATED, 0
    )
    assert audits_after_second.get(lc.AUDIT_VERSION_PUBLISHED, 0) == audits_after_first.get(
        lc.AUDIT_VERSION_PUBLISHED, 0
    )
    # 跳过路径留一条 skipped 审计（§6 的 3 个动作之一），且指标去重键为空
    assert audits_after_second.get(backfill.AUDIT_BACKFILL_SKIPPED, 0) == 1
    events = metric_events(env.tenant_id, rule_set_id)
    assert len(events) == 2
    assert events[-1].reason_code == "skipped" and events[-1].dedup_key is None


def test_g15_rerun_reuses_revisions_and_identities(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="reuse")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    first = run_backfill(env.tenant_id, rule_set_id)
    with session_for(env.tenant_id) as db:
        original_revisions = set(
            db.execute(
                select(RuleRevision.id).where(RuleRevision.rule_set_id == rule_set_id)
            ).scalars().all()
        )
        original_identities = set(
            db.execute(
                select(RuleIdentity.id).where(RuleIdentity.rule_set_id == rule_set_id)
            ).scalars().all()
        )
        backfill.delete_backfill_version(
            db, tenant_id=env.tenant_id, version_id=first.version_id, include_published=True
        )
        db.commit()

    second = run_backfill(env.tenant_id, rule_set_id)

    assert second.state == "created_published"
    assert second.revision_created == 0 and second.revision_reused == 3
    with session_for(env.tenant_id) as db:
        assert set(
            db.execute(
                select(RuleRevision.id).where(RuleRevision.rule_set_id == rule_set_id)
            ).scalars().all()
        ) == original_revisions
        assert set(
            db.execute(
                select(RuleIdentity.id).where(RuleIdentity.rule_set_id == rule_set_id)
            ).scalars().all()
        ) == original_identities


def test_g16_content_change_reports_drift_without_new_version(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="drift")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    first = run_backfill(env.tenant_id, rule_set_id)
    counts_after_first = rule_set_counts(env.tenant_id, rule_set_id)

    with session_for(env.tenant_id) as db:
        rule = db.execute(
            select(Rule).where(Rule.rule_set_id == rule_set_id, Rule.rule_no == 1)
        ).scalars().one()
        rule.rule_text = "发票价税合计不得大于合同金额（含税口径）"
        db.commit()

    plan = plan_for(env.tenant_id, rule_set_id)
    assert plan.state == "content_changed"
    unit = run_backfill(env.tenant_id, rule_set_id)

    assert unit.state == "content_changed"
    assert unit.reason_code == backfill.BACKFILL_REASON_CONTENT_CHANGED
    assert unit.version_id is None
    assert rule_set_counts(env.tenant_id, rule_set_id) == counts_after_first
    assert audit_counts(env.tenant_id, rule_set_id).get(backfill.AUDIT_BACKFILL_SKIPPED, 0) == 1
    assert metric_events(env.tenant_id, rule_set_id)[-1].reason_code == "skipped"

    with session_for(env.tenant_id) as db:
        drift = backfill.evaluate_legacy_drift(
            db, tenant_id=env.tenant_id, rule_set_id=rule_set_id
        )
    assert drift.published_version_id == first.version_id
    assert drift.drifted is True
    assert drift.missing_rule_nos == () and drift.extra_rule_nos == ()


def test_g17_reconcile_mode_appends_next_v0_version(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="reconcile")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    first = run_backfill(env.tenant_id, rule_set_id)
    first_version = versions_of(env.tenant_id, rule_set_id)[0]

    with session_for(env.tenant_id) as db:
        rule = db.execute(
            select(Rule).where(Rule.rule_set_id == rule_set_id, Rule.rule_no == 2)
        ).scalars().one()
        rule.rule_text = "报销单应同时具备两级负责人签字（含电子签）"
        db.commit()

    second = run_backfill(env.tenant_id, rule_set_id, mode="reconcile")

    assert second.state == "created_draft"
    assert second.reason_code == backfill.BACKFILL_REASON_PUBLISHED_EXISTS
    assert second.version_no == 2 and second.version_status == "draft"
    assert second.revision_created == 1 and second.revision_reused == 2
    versions = versions_of(env.tenant_id, rule_set_id)
    assert [item.version_no for item in versions] == [1, 2]
    assert versions[1].parent_version_id == first_version.id
    # 第一版未被 supersede（Q1：E1.4 永不 supersede 任何版本）
    assert versions[0].status == "published"
    assert versions[0].superseded_by_version_id is None
    assert versions[0].content_hash == first.content_hash


def test_g18_same_content_after_rollback_is_deduplicated(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="rollback")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    first = run_backfill(env.tenant_id, rule_set_id)
    with session_for(env.tenant_id) as db:
        report = backfill.delete_backfill_version(
            db, tenant_id=env.tenant_id, version_id=first.version_id, include_published=True
        )
        db.commit()
    assert report.deleted_version == 1 and report.deleted_items == 3
    assert rule_set_counts(env.tenant_id, rule_set_id)["versions"] == 0
    # 默认 purge_revisions=False：修订/身份保留，供"删版本→重跑"复现同一份内容
    assert rule_set_counts(env.tenant_id, rule_set_id)["revisions"] == 3

    second = run_backfill(env.tenant_id, rule_set_id)

    assert second.state == "created_published"
    assert second.content_hash == first.content_hash
    assert second.revision_created == 0 and second.revision_reused == 3
    assert second.version_no == 1  # 版本号按**现存行**重算（唯一版本被删后回到 1）
    assert rule_set_counts(env.tenant_id, rule_set_id) == {
        "versions": 1,
        "items": 3,
        "identities": 3,
        "revisions": 3,
        "artifacts": 1,
    }


def test_g19_version_content_hash_matches_member_hashes(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="hash")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    unit = run_backfill(env.tenant_id, rule_set_id)
    with session_for(env.tenant_id) as db:
        rows = db.execute(
            select(RuleSetVersionItem.ordinal, RuleSetVersionItem.enabled, RuleRevision.content_hash)
            .select_from(RuleSetVersionItem)
            .join(RuleRevision, RuleRevision.id == RuleSetVersionItem.rule_revision_id)
            .where(RuleSetVersionItem.rule_set_version_id == unit.version_id)
            .order_by(RuleSetVersionItem.ordinal)
        ).all()
        recomputed = hash_version_content(
            VersionItemDigest(
                ordinal=int(ordinal), enabled=bool(enabled), kind="rule", content_hash=str(h)
            )
            for ordinal, enabled, h in rows
        )
        assert recomputed == unit.content_hash
        stats = lc.recompute_version_stats(
            db, unit.version_id, tenant_id=env.tenant_id, persist=False
        )
        assert stats.content_hash_computed == unit.content_hash
        assert stats.matches_stored is True
        assert stats.mismatches == {}
        version = db.execute(
            select(RuleSetVersion).where(RuleSetVersion.id == unit.version_id)
        ).scalars().one()
        assert version.stats["item_total"] == 3
        assert version.stats["item_enabled"] == 3
        assert version.stats["item_rule"] == 3
        assert version.stats["legacy_uncompiled_members"] == 1
        assert version.stats["client_count_mismatch"] == 0


def test_g20_tenant_isolation_versions_and_revisions(world: World) -> None:
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="iso-a")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    unit = run_backfill(world.tenant_a, rule_set_id)
    assert unit.state == "created_published"

    # 租户 B 看不到 A 的版本 / 修订 / 身份
    assert versions_of(world.tenant_b, rule_set_id) == []
    with session_for(world.tenant_b) as db:
        assert backfill.find_legacy_versions(
            db, tenant_id=world.tenant_b, rule_set_id=rule_set_id
        ) == []
        assert count(
            db, RuleRevision, tenant_id=world.tenant_b, rule_set_id=rule_set_id
        ) == 0
        assert count(
            db, RuleIdentity, tenant_id=world.tenant_b, rule_set_id=rule_set_id
        ) == 0
        with pytest.raises(lc.LifecycleEntityNotFound):
            backfill.plan_legacy_v0_version(
                db, tenant_id=world.tenant_b, rule_set_id=rule_set_id
            )
        with pytest.raises(lc.LifecycleEntityNotFound):
            backfill.apply_legacy_v0_version(
                db,
                plan_for(world.tenant_a, rule_set_id),
            )
        db.rollback()


def test_g21_concurrent_backfill_serializes_on_rule_set_lock(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="concurrent")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    barrier = threading.Barrier(2)
    outcomes: list[object] = [None, None]

    def _worker(index: int) -> None:
        db = session_for(env.tenant_id)
        try:
            plan = backfill.plan_legacy_v0_version(
                db, tenant_id=env.tenant_id, rule_set_id=rule_set_id
            )
            barrier.wait(timeout=15)
            outcomes[index] = backfill.apply_legacy_v0_version(db, plan)
            db.commit()
        except BaseException as exc:  # noqa: BLE001 - 线程内异常带回主线程断言
            db.rollback()
            outcomes[index] = exc
        finally:
            db.close()

    threads = [threading.Thread(target=_worker, args=(i,)) for i in (0, 1)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
        assert not thread.is_alive(), "并发回填线程未在 60s 内结束"

    assert not any(isinstance(item, BaseException) for item in outcomes), outcomes
    states = sorted(item.state for item in outcomes)
    assert states == ["created_published", "duplicate_published"]
    assert rule_set_counts(env.tenant_id, rule_set_id) == {
        "versions": 1,
        "items": 3,
        "identities": 3,
        "revisions": 3,
        "artifacts": 1,
    }


# ============================================================================
# C4 / G22–G27：回滚与引用检查
# ============================================================================


def test_g22_delete_removes_unreferenced_backfill_version(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="delete")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    unit = run_backfill(env.tenant_id, rule_set_id)
    with session_for(env.tenant_id) as db:
        report = backfill.delete_backfill_version(
            db, tenant_id=env.tenant_id, version_id=unit.version_id, include_published=True
        )
        db.commit()

    assert report.deleted_version == 1 and report.deleted_items == 3
    assert report.deleted_revisions == 0 and report.deleted_identities == 0  # 默认保留修订
    assert report.references is not None and report.references.referenced is False
    assert rule_set_counts(env.tenant_id, rule_set_id) == {
        "versions": 0,
        "items": 0,
        "identities": 3,
        "revisions": 3,
        "artifacts": 1,
    }
    assert audit_counts(env.tenant_id, rule_set_id).get(
        backfill.AUDIT_BACKFILL_VERSION_DELETED, 0
    ) == 1

    # purge_revisions=True：修订无任何 items 引用时一并清理，身份随后清空
    with session_for(env.tenant_id) as db:
        purge_set = new_rule_set(db, env.tenant_id, prefix="purge")
        seed_rules(db, purge_set)
        db.commit()
        purge_set_id = purge_set.id
    purged = run_backfill(env.tenant_id, purge_set_id)
    with session_for(env.tenant_id) as db:
        report = backfill.delete_backfill_version(
            db,
            tenant_id=env.tenant_id,
            version_id=purged.version_id,
            include_published=True,
            purge_revisions=True,
        )
        db.commit()
    assert report.deleted_revisions == 3 and report.deleted_identities == 3
    assert rule_set_counts(env.tenant_id, purge_set_id) == {
        "versions": 0,
        "items": 0,
        "identities": 0,
        "revisions": 0,
        "artifacts": 1,
    }


def test_g23_delete_refuses_published_version_by_default(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="frozen")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    unit = run_backfill(env.tenant_id, rule_set_id)
    with session_for(env.tenant_id) as db:
        with pytest.raises(lc.LifecycleValidationError) as excinfo:
            backfill.delete_backfill_version(
                db, tenant_id=env.tenant_id, version_id=unit.version_id
            )
        assert excinfo.value.code == "version_frozen"
        db.rollback()

    assert rule_set_counts(env.tenant_id, rule_set_id)["versions"] == 1
    with session_for(env.tenant_id) as db:
        report = backfill.delete_backfill_version(
            db, tenant_id=env.tenant_id, version_id=unit.version_id, include_published=True
        )
        db.commit()
    assert report.deleted_version == 1


def test_g24_delete_refuses_when_version_is_parent_or_superseded_by(env: SimpleNamespace) -> None:
    from rule_lifecycle_world import make_version

    # ① 被别的版本当作 parent
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="has-child")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id
    first = run_backfill(env.tenant_id, rule_set_id)
    with session_for(env.tenant_id) as db:
        rule = db.execute(
            select(Rule).where(Rule.rule_set_id == rule_set_id, Rule.rule_no == 1)
        ).scalars().one()
        rule.rule_text = "发票价税合计不得大于合同金额（改）"
        db.commit()
    child = run_backfill(env.tenant_id, rule_set_id, mode="reconcile")
    # 默认先撞"已发布冻结"闸门；显式 include_published=True 后撞"被引用"闸门
    with session_for(env.tenant_id) as db:
        with pytest.raises(lc.LifecycleValidationError) as excinfo:
            backfill.delete_backfill_version(
                db, tenant_id=env.tenant_id, version_id=first.version_id
            )
        assert excinfo.value.code == "version_frozen"
        db.rollback()
    with session_for(env.tenant_id) as db:
        with pytest.raises(lc.LifecycleValidationError) as excinfo:
            backfill.delete_backfill_version(
                db,
                tenant_id=env.tenant_id,
                version_id=first.version_id,
                include_published=True,
            )
        assert excinfo.value.code == "referenced_by_review_task"
        db.rollback()
    with session_for(env.tenant_id) as db:
        report = backfill.find_version_references(
            db, tenant_id=env.tenant_id, version_id=first.version_id
        )
    assert report.parent_of_version_ids == (child.version_id,)
    assert report.referenced is True

    # ② 被别的版本声明为 superseded_by
    with session_for(env.tenant_id) as db:
        other = new_rule_set(db, env.tenant_id, prefix="superseded-by")
        seed_rules(db, other)
        db.commit()
        other_id = other.id
    with session_for(env.tenant_id) as db:
        plan = backfill.plan_legacy_v0_version(
            db, tenant_id=env.tenant_id, rule_set_id=other_id
        )
        backfill.apply_legacy_v0_version(db, plan, publish=False)
        db.commit()
    target = versions_of(env.tenant_id, other_id)[0]
    with session_for(env.tenant_id) as db:
        other_rule_set = db.execute(
            select(RuleSet).where(RuleSet.id == other_id)
        ).scalars().one()
        make_version(
            db,
            other_rule_set,
            version_no=2,
            status="draft",
            source=backfill.BACKFILL_SOURCE,
            superseded_by_version_id=target.id,
        )
        db.commit()
    with session_for(env.tenant_id) as db:
        with pytest.raises(lc.LifecycleValidationError) as excinfo:
            backfill.delete_backfill_version(
                db, tenant_id=env.tenant_id, version_id=target.id
            )
        assert excinfo.value.code == "referenced_by_review_task"
        db.rollback()
    with session_for(env.tenant_id) as db:
        report = backfill.find_version_references(
            db, tenant_id=env.tenant_id, version_id=target.id
        )
    assert len(report.superseded_by_version_ids) == 1
    assert report.referenced is True


def test_g25_delete_refuses_when_future_review_task_references_version(env: SimpleNamespace) -> None:
    """被审查任务引用的版本禁止删除（E3.3 起该列已**真实存在**，不再靠 ALTER 造未来态）。

    E1.4 写这条用例时 ``review_tasks.rule_set_version_id`` 还不存在，只能临时
    ``ALTER TABLE`` 加一列来模拟"未来列"；E3.3 落地后它已是永久列，于是本用例
    改成用**真列**取证（更强：走的是生产路径的列与外键）。
    """

    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="future-ref")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id
    unit = run_backfill(env.tenant_id, rule_set_id)

    db = session_for(env.tenant_id)
    try:
        contract = Contract(
            tenant_id=env.tenant_id, rule_set_id=rule_set_id, contract_no=f"C-{uuid.uuid4().hex[:8]}"
        )
        db.add(contract)
        db.flush()
        task = ReviewTask(
            tenant_id=env.tenant_id,
            contract_id=contract.id,
            rule_set_version_id=unit.version_id,
        )
        db.add(task)
        db.flush()

        report = backfill.find_version_references(
            db, tenant_id=env.tenant_id, version_id=unit.version_id
        )
        assert report.probes["review_tasks.rule_set_version_id"] is True
        assert report.review_task_ids == (task.id,)
        assert report.referenced is True

        with pytest.raises(lc.LifecycleValidationError) as excinfo:
            backfill.delete_backfill_version(
                db,
                tenant_id=env.tenant_id,
                version_id=unit.version_id,
                include_published=True,  # 越过"已发布冻结"闸门，验证"被引用"闸门
            )
        assert excinfo.value.code == "referenced_by_review_task"
    finally:
        db.rollback()
        db.close()

    # ROLLBACK 复原：任务行没了，但列是 E3.3 的永久列（探测仍为真）⇒ 不再有引用
    with session_for(env.tenant_id) as db:
        report = backfill.find_version_references(
            db, tenant_id=env.tenant_id, version_id=unit.version_id
        )
    assert report.probes["review_tasks.rule_set_version_id"] is True
    assert report.review_task_ids == ()
    assert report.referenced is False
    assert rule_set_counts(env.tenant_id, rule_set_id)["versions"] == 1


def test_g26_reference_probe_reports_schema_honestly(env: SimpleNamespace) -> None:
    """探测结果**随实际 schema 自适应**（E3.3 加列后本用例仍成立，不再写死 False）。"""

    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="probe")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id
    unit = run_backfill(env.tenant_id, rule_set_id)

    with session_for(env.tenant_id) as db:
        report = backfill.find_version_references(
            db, tenant_id=env.tenant_id, version_id=unit.version_id
        )
        inspector = sa_inspect(db.connection())
        expected_probes = {}
        for table, column in backfill.REFERENCE_PROBES:
            key = f"{table}.{column}"
            exists = inspector.has_table(table) and column in {
                str(item["name"]) for item in inspector.get_columns(table)
            }
            expected_probes[key] = bool(exists)

    # ① 探测键集合 == 有文档依据的列清单；② 探测值与独立反射一致
    assert set(report.probes) == {f"{t}.{c}" for t, c in backfill.REFERENCE_PROBES}
    assert report.probes == expected_probes
    # ③ 引用语义与探测结果一致（列不存在 ⇒ 该维度必然查不到引用）
    if not report.probes["review_tasks.rule_set_version_id"]:
        assert report.review_task_ids == ()
    assert report.referenced == bool(
        report.review_task_ids
        or report.graph_projection_ids
        or report.graph_projection_comparison_ids
        or report.extraction_plan_ids
        or report.parent_of_version_ids
        or report.superseded_by_version_ids
    )
    assert report.status == "published" and report.published is True
    assert report.source == backfill.BACKFILL_SOURCE


def test_g42_extraction_plan_reference_blocks_delete(env: SimpleNamespace) -> None:
    """E4.1（R6）：只被 ``extraction_plans`` 引用的版本也必须给 409 语义，而不是撞 FK 的 500。

    修复前 ``REFERENCE_PROBES`` 有这个探测、``_build_version_reference_report`` 却
    **没有对应查询** ⇒ ``report.referenced`` 为假 ⇒ 删除走到真正 DELETE 时撞
    ``fk_extraction_plans_version_tenant``（NO ACTION DEFERRED）→ 500。
    """

    from app.models import ExtractionPlan

    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="plan-ref")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id
    unit = run_backfill(env.tenant_id, rule_set_id)

    with session_for(env.tenant_id) as db:
        plan = ExtractionPlan(
            tenant_id=env.tenant_id,
            rule_set_version_id=unit.version_id,
            schema_version="1.0",
            planner_version="evidence_planner/1",
        )
        db.add(plan)
        db.commit()
        plan_id = plan.id

    with session_for(env.tenant_id) as db:
        report = backfill.find_version_references(
            db, tenant_id=env.tenant_id, version_id=unit.version_id
        )
        assert report.probes["extraction_plans.rule_set_version_id"] is True
        assert report.extraction_plan_ids == (plan_id,)
        assert report.referenced is True

        with pytest.raises(lc.LifecycleValidationError) as excinfo:
            backfill.delete_backfill_version(
                db,
                tenant_id=env.tenant_id,
                version_id=unit.version_id,
                include_published=True,  # 越过"已发布冻结"闸门，验证"被引用"闸门
            )
        assert excinfo.value.code == "referenced_by_review_task"  # 409 语义，不是 500
        assert excinfo.value.details["extraction_plan_ids"] == [str(plan_id)]
        db.rollback()

    # 版本仍在（拒绝删除没有副作用）
    assert rule_set_counts(env.tenant_id, rule_set_id)["versions"] == 1


def test_g43_comparison_reference_blocks_delete(env: SimpleNamespace) -> None:
    """E4.1（R6）：E3.4 遗留缺陷——``graph_projection_comparisons`` 有 probe 无 query。"""

    from app.models import GraphProjectionComparison, RuleGraphProjection

    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="compare-ref")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id
    unit = run_backfill(env.tenant_id, rule_set_id)

    with session_for(env.tenant_id) as db:
        graph_id = f"rule_set_version:{uuid.uuid4().hex}"
        projection = RuleGraphProjection(
            tenant_id=env.tenant_id,
            rule_set_id=rule_set_id,
            rule_set_version_id=unit.version_id,
            graph_id=graph_id,
            projector_version="rule_graph_projector/1",
            content_hash=hashlib.sha256(str(uuid.uuid4()).encode()).hexdigest(),
            projection_hash=hashlib.sha256(str(uuid.uuid4()).encode()).hexdigest(),
            status="projected",
        )
        db.add(projection)
        db.flush()
        comparison = GraphProjectionComparison(
            tenant_id=env.tenant_id,
            rule_set_id=rule_set_id,
            rule_set_version_id=unit.version_id,
            graph_id=graph_id,
            projector_version="rule_graph_projector/1",
            gate_status="passed",
            manifest_digest=hashlib.sha256(str(uuid.uuid4()).encode()).hexdigest(),
            report_hash=hashlib.sha256(str(uuid.uuid4()).encode()).hexdigest(),
        )
        db.add(comparison)
        db.commit()
        comparison_id = comparison.id

    with session_for(env.tenant_id) as db:
        report = backfill.find_version_references(
            db, tenant_id=env.tenant_id, version_id=unit.version_id
        )
        assert report.probes["graph_projection_comparisons.rule_set_version_id"] is True
        assert comparison_id in report.graph_projection_comparison_ids
        assert report.referenced is True

        with pytest.raises(lc.LifecycleValidationError) as excinfo:
            backfill.delete_backfill_version(
                db,
                tenant_id=env.tenant_id,
                version_id=unit.version_id,
                include_published=True,
            )
        assert excinfo.value.code == "referenced_by_review_task"
        assert str(comparison_id) in excinfo.value.details["graph_projection_comparison_ids"]
        db.rollback()


def test_g27_delete_refuses_non_backfill_source(env: SimpleNamespace) -> None:
    from rule_lifecycle_world import make_version

    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="compiler-src")
        compiler_version = make_version(db, rule_set, version_no=1, status="draft")
        db.commit()
        rule_set_id = rule_set.id
        version_id = compiler_version.id

    with session_for(env.tenant_id) as db:
        with pytest.raises(lc.LifecycleValidationError) as excinfo:
            backfill.delete_backfill_version(
                db, tenant_id=env.tenant_id, version_id=version_id
            )
        assert excinfo.value.code == "source_mismatch"
        db.rollback()

    assert rule_set_counts(env.tenant_id, rule_set_id)["versions"] == 1


# ============================================================================
# C5 / G28–G34：批量入口与 CLI
# ============================================================================


def test_g28_batch_failure_is_isolated_per_rule_set(
    env: SimpleNamespace, monkeypatch, capsys
) -> None:
    with session_for(env.tenant_id) as db:
        good = new_rule_set(db, env.tenant_id, prefix="iso-good")
        bad = new_rule_set(db, env.tenant_id, prefix="iso-bad")
        seed_rules(db, good)
        seed_rules(db, bad)
        db.commit()
        good_id, bad_id = good.id, bad.id

    real_plan = backfill.plan_legacy_v0_version

    def _flaky(db, *, tenant_id, rule_set_id):
        if rule_set_id == bad_id:
            raise RuntimeError("模拟规则集级 DB 故障")
        return real_plan(db, tenant_id=tenant_id, rule_set_id=rule_set_id)

    monkeypatch.setattr(backfill, "plan_legacy_v0_version", _flaky)

    result = cli.backfill_legacy_versions(
        tenant_ids=[env.tenant_id], rule_set_ids=[good_id, bad_id]
    )

    assert result.rule_set_total == 2
    by_rule_set = {unit.rule_set_id: unit for unit in result.units}
    assert by_rule_set[good_id].state == "created_published"
    assert by_rule_set[bad_id].state == "failed"
    assert by_rule_set[bad_id].reason_code == backfill.BACKFILL_REASON_UNEXPECTED
    assert result.failed_units == (by_rule_set[bad_id],)
    assert result.counts["backfill_failed_total"] == 1
    assert result.counts["backfill_version_created"] == 1
    assert rule_set_counts(env.tenant_id, good_id)["versions"] == 1
    assert rule_set_counts(env.tenant_id, bad_id)["versions"] == 0

    # CLI 契约：有失败单元 → 退出码 1，JSON 摘要里能看出失败原因
    exit_code = cli.main(
        ["--tenant", str(env.tenant_id), "--rule-set", str(bad_id), "--quiet"]
    )
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert payload["units"][0]["state"] == "failed"
    assert payload["counts"]["backfill_failed_total"] == 1


def test_g29_single_rule_projection_failure_does_not_abort_batch(
    env: SimpleNamespace, monkeypatch
) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="proj-fail")
        rules = seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id
        failing_no = rules[1].rule_no

    real_project = backfill.project_rule_row

    def _flaky(rule, *, artifact_id, chunk_index=None):
        if int(rule.rule_no) == failing_no:
            raise ValueError("模拟单条规则投影失败")
        return real_project(rule, artifact_id=artifact_id, chunk_index=chunk_index)

    monkeypatch.setattr(backfill, "project_rule_row", _flaky)

    plan = plan_for(env.tenant_id, rule_set_id)
    assert len(plan.projection_failures) == 1
    assert plan.projection_failures[0].rule_no == failing_no
    assert plan.projection_failures[0].error_type == "ValueError"
    assert [entry.rule_no for entry in plan.asts] == [1, 3]
    assert plan.rule_total == 3 and plan.excluded_disabled == 0

    unit = run_backfill(env.tenant_id, rule_set_id)
    assert unit.state == "created_published"
    assert unit.rule_count == 2 and unit.excluded_disabled == 0
    assert len(unit.projection_failures) == 1
    assert rule_set_counts(env.tenant_id, rule_set_id) == {
        "versions": 1,
        "items": 2,
        "identities": 2,
        "revisions": 2,
        "artifacts": 1,
    }
    event = metric_events(env.tenant_id, rule_set_id)[-1]
    assert event.counts["backfill_projection_failed"] == 1
    assert event.counts["backfill_revision_total"] == 2


def test_g30_batch_dry_run_writes_nothing(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="dry")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    before_tables = {table: table_dump(env.tenant_id, table) for table in LIFECYCLE_TABLES}
    before_audits = audit_counts(env.tenant_id, rule_set_id)
    before_metrics = len(metric_events(env.tenant_id, rule_set_id))

    result = cli.backfill_legacy_versions(
        tenant_ids=[env.tenant_id], rule_set_ids=[rule_set_id], dry_run=True
    )

    assert result.dry_run is True
    assert result.rule_set_total == 1
    unit = result.units[0]
    assert unit.state == "created_published"  # 预测状态
    assert unit.version_id is None and unit.version_status is None
    assert unit.rule_count == 3 and unit.uncompiled_total == 1
    assert unit.artifact_id is not None
    after_tables = {table: table_dump(env.tenant_id, table) for table in LIFECYCLE_TABLES}
    assert after_tables == before_tables
    assert audit_counts(env.tenant_id, rule_set_id) == before_audits
    assert len(metric_events(env.tenant_id, rule_set_id)) == before_metrics


def test_g31_batch_slices_and_resumes_by_rule_set(env: SimpleNamespace, capsys) -> None:
    with session_for(env.tenant_id) as db:
        first_set = new_rule_set(db, env.tenant_id, prefix="slice-1")
        second_set = new_rule_set(db, env.tenant_id, prefix="slice-2")
        seed_rules(db, first_set)
        seed_rules(db, second_set)
        db.commit()
        first_id, second_id = first_set.id, second_set.id

    sliced = cli.backfill_legacy_versions(
        tenant_ids=[env.tenant_id], rule_set_ids=[first_id, second_id], limit=1
    )
    assert sliced.rule_set_total == 1
    # 切片顺序由 (created_at, id) 决定；同一事务内 created_at 相同，故只断言"切中其中之一"
    sliced_id = sliced.units[0].rule_set_id
    remaining_id = second_id if sliced_id == first_id else first_id
    assert sliced_id in {first_id, second_id}
    assert sliced.units[0].state == "created_published"
    assert rule_set_counts(env.tenant_id, sliced_id)["versions"] == 1
    assert rule_set_counts(env.tenant_id, remaining_id)["versions"] == 0

    resumed = cli.backfill_legacy_versions(
        tenant_ids=[env.tenant_id], rule_set_ids=[remaining_id], limit=1
    )
    assert resumed.rule_set_total == 1
    assert resumed.units[0].rule_set_id == remaining_id
    assert resumed.units[0].state == "created_published"
    assert rule_set_counts(env.tenant_id, remaining_id)["versions"] == 1

    # 再次切片到已完成的规则集：幂等（不新增版本）
    exit_code = cli.main(
        [
            "--tenant", str(env.tenant_id),
            "--rule-set", str(first_id), "--rule-set", str(second_id),
            "--limit", "1", "--quiet",
        ]
    )
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["rule_set_total"] == 1 and payload["tenant_total"] == 1
    assert payload["units"][0]["state"] == "duplicate_published"
    assert payload["counts"]["backfill_rule_set_total"] == 1
    assert rule_set_counts(env.tenant_id, first_id)["versions"] == 1
    assert rule_set_counts(env.tenant_id, second_id)["versions"] == 1


def test_g32_metrics_and_audit_use_existing_vocabulary(env: SimpleNamespace) -> None:
    from app.models.rule_lifecycle import SOURCE_TYPES
    from app.services.rule_lifecycle_service import AUDIT_METADATA_KEYS
    from app.services.rule_shadow_adapter import SHADOW_TASK_ID

    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="vocab")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    run_backfill(env.tenant_id, rule_set_id)

    # ① 常量一律落在 E1.1 既有词表内
    assert backfill.BACKFILL_SOURCE in VERSION_SOURCES
    assert backfill.BACKFILL_IDENTITY_ORIGIN in RULE_IDENTITY_ORIGINS
    assert backfill.BACKFILL_REVISION_ORIGIN in REVISION_ORIGINS
    assert backfill.BACKFILL_ARTIFACT_SOURCE_TYPE in SOURCE_TYPES
    assert backfill.BACKFILL_TASK_ID != SHADOW_TASK_ID
    from app.models.rule_lifecycle import VERSION_STATUSES

    states = set(backfill.BACKFILL_STATES)
    assert len(states) == len(backfill.BACKFILL_STATES), "BACKFILL_STATES 不得重复"
    assert len(set(backfill.SKIP_REASONS)) == len(backfill.SKIP_REASONS)
    assert backfill.BACKFILL_VERSION_LABEL == "legacy_v0"
    # 指标原因码映射必须**覆盖全部状态**，且每个原因码都在 E0.1 词表内
    assert set(backfill._METRIC_REASON_BY_STATE) == states
    for reason in backfill._METRIC_REASON_BY_STATE.values():
        assert reason in refactor_metrics.REASON_CODES, reason
    assert set(backfill.SKIPPED_STATES) <= states
    assert not set(backfill.SKIPPED_STATES) & set(backfill.CREATED_STATES)
    assert set(backfill.CREATED_STATES) | set(backfill.PUBLISHED_STATES) | set(
        backfill.SKIPPED_STATES
    ) <= states
    for status in ("draft", "published", "superseded", "failed"):
        assert status in VERSION_STATUSES
    pattern = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
    for reason in backfill.SKIP_REASONS + (
        backfill.BACKFILL_REASON_OK,
        backfill.BACKFILL_REASON_UNEXPECTED,
        backfill.BACKFILL_REASON_ROLLBACK,
    ):
        assert pattern.fullmatch(reason), reason

    # ② 指标：stage / event_type / reason_code / counts / refs 全部取自 E0.1 词表
    events = metric_events(env.tenant_id, rule_set_id)
    assert events
    for event in events:
        assert event.stage in refactor_metrics.STAGES
        assert event.event_type in refactor_metrics.EVENT_TYPES
        assert event.reason_code in refactor_metrics.REASON_CODES
        assert set(event.counts) <= set(backfill.BACKFILL_COUNT_KEYS)
        assert set(event.refs) <= set(refactor_metrics.REF_KEYS)
        assert event.correlation_id.startswith("legacy-backfill-")
    assert events[-1].reason_code == "ok"
    assert events[-1].counts["backfill_rule_set_total"] == 1

    # ③ 审计：3 个 backfill 动作 + 既有生命周期动作，metadata 键在白名单内
    with session_for(env.tenant_id) as db:
        rows = list(
            db.execute(
                select(AuditLog)
                .where(
                    AuditLog.tenant_id == env.tenant_id,
                    AuditLog.metadata_json["rule_set_id"].astext == str(rule_set_id),
                )
                .order_by(AuditLog.created_at, AuditLog.id)
            )
            .scalars()
            .all()
        )
    backfill_rows = [
        row for row in rows if row.action.startswith("rule_lifecycle.backfill.")
    ]
    assert [row.action for row in backfill_rows] == [backfill.AUDIT_BACKFILL_VERSION_CREATED]
    assert backfill_rows[0].result == "success"
    assert backfill_rows[0].target_type == "rule_set_version"
    for row in rows:
        assert set(row.metadata_json) <= set(AUDIT_METADATA_KEYS), row.action
        assert row.result in {"success", "skipped", "denied", "ungated"}


def test_g33_artifact_identity_is_deterministic_and_reused(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="artifact")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    plan = plan_for(env.tenant_id, rule_set_id)
    expected_id = uuid.uuid5(
        backfill.LEGACY_BACKFILL_NAMESPACE,
        f"{env.tenant_id}:{rule_set_id}:{plan.snapshot.digest}",
    )
    assert plan.artifact_id == expected_id
    # 摘要只由身份 + 流水号 + 内容哈希构成：同一份内容重复计划得到同一 artifact id
    assert plan_for(env.tenant_id, rule_set_id).artifact_id == expected_id

    unit = run_backfill(env.tenant_id, rule_set_id)
    with session_for(env.tenant_id) as db:
        artifact = db.execute(
            select(RuleSourceArtifact).where(RuleSourceArtifact.rule_set_id == rule_set_id)
        ).scalars().one()
    assert artifact.id == expected_id and unit.artifact_id == expected_id
    assert artifact.content_hash == plan.snapshot.digest
    assert artifact.extractor_version == backfill.BACKFILL_EXTRACTOR_VERSION
    assert artifact.storage_ref is None
    assert artifact.source_metadata["backfill"]["rule_count"] == 3
    assert artifact.source_metadata["backfill"]["excluded_disabled"] == 0
    assert "feature_flags" in artifact.source_metadata
    assert find_chain_of_thought_key(artifact.source_metadata) is None

    # 删版本→重跑：复用同一 artifact 行（不新增）
    with session_for(env.tenant_id) as db:
        backfill.delete_backfill_version(
            db, tenant_id=env.tenant_id, version_id=unit.version_id, include_published=True
        )
        db.commit()
    again = run_backfill(env.tenant_id, rule_set_id)
    assert again.artifact_id == expected_id
    assert rule_set_counts(env.tenant_id, rule_set_id)["artifacts"] == 1


def test_g34_shadow_candidates_and_backfill_revisions_are_separable(env: SimpleNamespace) -> None:
    from app.models import CandidateRuleRevision

    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="shadow-sep")
        rules = seed_rules(db, rule_set)
        artifact = make_artifact(db, rule_set)
        run = make_run(db, rule_set, artifact)
        candidate_ids = []
        for index in range(1, 4):
            candidate = make_candidate(db, rule_set, run, candidate_no=index)
            candidate_ids.append(candidate.id)
        db.commit()
        rule_set_id = rule_set.id

    unit = run_backfill(env.tenant_id, rule_set_id)

    with session_for(env.tenant_id) as db:
        # ① E1.3 影子候选一行不动
        assert count(
            db, CandidateRuleRevision, tenant_id=env.tenant_id, rule_set_id=rule_set_id
        ) == 3
        assert set(
            db.execute(
                select(CandidateRuleRevision.id).where(
                    CandidateRuleRevision.rule_set_id == rule_set_id
                )
            ).scalars().all()
        ) == set(candidate_ids)
        # ② 回填新增修订，且与候选没有 created_from 关联
        revisions = list(
            db.execute(
                select(RuleRevision)
                .where(RuleRevision.rule_set_id == rule_set_id)
                .order_by(RuleRevision.revision_no)
            )
            .scalars()
            .all()
        )
    assert len(revisions) == 3
    assert all(revision.created_from_candidate_id is None for revision in revisions)
    assert all(revision.origin == backfill.BACKFILL_REVISION_ORIGIN for revision in revisions)
    # ③ 从修订可反查 live_rule_id / rule_code（每条规则的 identity rule_key 与之一致）
    live_ids = {
        revision.canonical_ast["metadata"]["legacy_backfill"]["live_rule_id"]
        for revision in revisions
    }
    assert live_ids == {str(rule.id) for rule in rules}
    assert {
        revision.canonical_ast["metadata"]["legacy_backfill"]["rule_code"]
        for revision in revisions
    } == {"R0001", "R0002", "R0003"}
    with session_for(env.tenant_id) as db:
        keys = set(
            db.execute(
                select(RuleIdentity.rule_key).where(RuleIdentity.rule_set_id == rule_set_id)
            )
            .scalars()
            .all()
        )
    assert keys == {f"legacy.rule.{live_id}" for live_id in live_ids}
    assert unit.revision_created == 3


# ============================================================================
# 独立审查必修回归（G35–G41）
# ============================================================================


def test_g35_stale_plan_is_refused_and_cli_replans(env: SimpleNamespace, monkeypatch) -> None:
    """Fix 1：锁内快照与 plan 不一致 → **零写入** `plan_stale`；CLI 会重新规划后再建版本。"""

    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="stale-plan")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    # ① plan 之后另一个事务改掉规则正文 → 继续用旧 plan apply 必须被拒（不静默写旧内容）
    stale_plan = plan_for(env.tenant_id, rule_set_id)
    with session_for(env.tenant_id) as other:
        rule = other.execute(
            select(Rule).where(Rule.rule_set_id == rule_set_id, Rule.rule_no == 1)
        ).scalars().one()
        rule.rule_text = "锁内已被改写（含税口径）"
        other.commit()

    with session_for(env.tenant_id) as db:
        result = backfill.apply_legacy_v0_version(db, stale_plan)
        db.commit()
    assert result.state == "plan_stale"
    assert result.reason_code == backfill.BACKFILL_REASON_PLAN_STALE
    assert result.version_id is None and result.version_status is None
    assert rule_set_counts(env.tenant_id, rule_set_id)["versions"] == 0
    assert audit_counts(env.tenant_id, rule_set_id).get(
        backfill.AUDIT_BACKFILL_SKIPPED, 0
    ) == 1
    assert metric_events(env.tenant_id, rule_set_id)[-1].reason_code == "skipped"

    # ② CLI：首次 apply 返回 plan_stale → 重新规划并建出版本（内容是**新**内容）
    real_apply = backfill.apply_legacy_v0_version
    calls = {"stale": 0}

    def _stale_first(db, plan, **kwargs):
        if calls["stale"] == 0:
            calls["stale"] += 1
            return backfill._base_unit_result(
                plan,
                state="plan_stale",
                reason_code=backfill.BACKFILL_REASON_PLAN_STALE,
                published_version_id=None,
            )
        return real_apply(db, plan, **kwargs)

    monkeypatch.setattr(backfill, "apply_legacy_v0_version", _stale_first)
    unit = run_backfill(env.tenant_id, rule_set_id)

    assert calls["stale"] == 1  # 确实重试过一次
    assert unit.state == "created_published"
    with session_for(env.tenant_id) as db:
        statements = set(
            db.execute(
                select(RuleRevision.canonical_ast["statement"].astext).where(
                    RuleRevision.rule_set_id == rule_set_id
                )
            )
            .scalars()
            .all()
        )
    assert "锁内已被改写（含税口径）" in statements  # 落库的是**新**内容


def test_g36_foreign_draft_with_same_content_is_not_published(env: SimpleNamespace) -> None:
    """Fix 2：内容哈希命中的既有草稿若来源不是 ``legacy_backfill``，绝不代为发布。"""

    from rule_lifecycle_world import make_version

    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="foreign-draft")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    plan = plan_for(env.tenant_id, rule_set_id)
    with session_for(env.tenant_id) as db:
        rule_set_row = db.get(RuleSet, rule_set_id)
        foreign = make_version(
            db,
            rule_set_row,
            version_no=1,
            status="draft",
            source="manual",
            content_hash=plan.expected_content_hash,
        )
        db.commit()
        foreign_id = foreign.id

    unit = run_backfill(env.tenant_id, rule_set_id)

    assert unit.state == "duplicate_draft"
    assert unit.version_id == foreign_id
    versions = versions_of(env.tenant_id, rule_set_id)
    assert len(versions) == 1
    assert versions[0].source == "manual" and versions[0].status == "draft"
    assert versions[0].published_at is None
    counts = audit_counts(env.tenant_id, rule_set_id)
    assert counts.get(lc.AUDIT_VERSION_PUBLISHED) is None
    assert counts.get(backfill.AUDIT_BACKFILL_VERSION_CREATED) is None
    assert counts.get(backfill.AUDIT_BACKFILL_SKIPPED) == 1


def test_g37_non_canonical_legacy_shapes_are_preserved_in_metadata(env: SimpleNamespace) -> None:
    """Fix 3：非规范 JSONB shape 的原值不丢——兜底进 ``metadata.legacy_*`` 并登记字段名。"""

    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="shape")
        make_rule(
            db,
            rule_set,
            rule_no=1,
            structure=["not-a-mapping"],
            scope="ALL",
            tolerance=["weird"],
            intents={"a": 1},
            provenance=["raw"],
        )
        db.commit()
        rule_set_id = rule_set.id

    ast = plan_for(env.tenant_id, rule_set_id).asts[0].canonical_ast
    metadata = ast["metadata"]
    assert metadata["legacy_structure"] == ["not-a-mapping"]
    assert metadata["legacy_scope"] == "ALL"
    assert metadata["legacy_tolerance"] == ["weird"]
    assert metadata["legacy_intents"] == {"a": 1}
    assert metadata["legacy_provenance"] == ["raw"]
    assert metadata["legacy_backfill"]["dropped_non_canonical_shape_keys"] == [
        "intents",
        "provenance",
        "scope",
        "structure",
        "tolerance",
    ]
    # 不进 HASHED AST：不伪造 tolerance / 断言两侧
    assert "tolerance" not in ast and "object" not in ast and "operator" not in ast
    assert ast["legacy_uncompiled"] is True

    unit = run_backfill(env.tenant_id, rule_set_id)
    assert unit.state == "created_published"
    with session_for(env.tenant_id) as db:
        revision = db.execute(
            select(RuleRevision).where(RuleRevision.rule_set_id == rule_set_id)
        ).scalars().one()
    assert revision.canonical_ast["metadata"]["legacy_tolerance"] == ["weird"]
    assert revision.canonical_ast["metadata"]["legacy_intents"] == {"a": 1}
    assert find_chain_of_thought_key(revision.canonical_ast) is None


def test_g38_rule_set_failure_writes_failure_metric(env: SimpleNamespace, monkeypatch) -> None:
    """Fix 5：规则集级硬失败也要**每单元可观**（新会话补 ``import_failure`` 指标）。"""

    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="failed-metric")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    def _boom(db, *, tenant_id, rule_set_id):
        raise RuntimeError("模拟规则集级 DB 故障")

    monkeypatch.setattr(backfill, "plan_legacy_v0_version", _boom)

    result = cli.backfill_legacy_versions(
        tenant_ids=[env.tenant_id], rule_set_ids=[rule_set_id]
    )

    unit = result.units[0]
    assert unit.state == "failed"
    assert unit.reason_code == backfill.BACKFILL_REASON_UNEXPECTED
    events = metric_events(env.tenant_id, rule_set_id)
    assert len(events) == 1
    event = events[0]
    assert event.stage == "import"
    assert event.event_type == "import_failure"
    assert event.reason_code == "import_error"
    assert event.counts["backfill_failed_total"] == 1
    assert event.refs["rule_set_id"] == str(rule_set_id)
    assert event.correlation_id.startswith("legacy-backfill-")
    assert rule_set_counts(env.tenant_id, rule_set_id)["versions"] == 0


def test_g39_cli_rejects_bad_arguments_with_exit_code_2(capsys) -> None:
    """Fix 6：非法参数走 ``parser.error``（退出码 2），与"有失败单元=1"区分且不 traceback。"""

    with pytest.raises(SystemExit) as bad_uuid:
        cli.main(["--tenant", "not-a-uuid", "--quiet"])
    assert bad_uuid.value.code == 2
    captured = capsys.readouterr()
    assert "not-a-uuid" in (captured.err + captured.out)
    assert "Traceback" not in (captured.err + captured.out)

    with pytest.raises(SystemExit) as bad_limit:
        cli.main(["--limit", "0", "--quiet"])
    assert bad_limit.value.code == 2
    captured = capsys.readouterr()
    assert "Traceback" not in (captured.err + captured.out)

    with pytest.raises(SystemExit) as not_int:
        cli.main(["--limit", "abc", "--quiet"])
    assert not_int.value.code == 2


def test_g40_backfill_while_another_version_is_publishing(env: SimpleNamespace) -> None:
    """Fix 9①：既有 ``publishing`` 版本不被触碰；新版本留 draft + ``another_publish_in_progress``。"""

    from rule_lifecycle_world import make_version

    # ① 不同内容的 publishing（compiler 源）→ 新建版本只能停在 draft
    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="publishing")
        seed_rules(db, rule_set)
        inflight = make_version(db, rule_set, version_no=1, status="publishing")
        db.commit()
        rule_set_id, inflight_id = rule_set.id, inflight.id

    unit = run_backfill(env.tenant_id, rule_set_id)

    assert unit.state == "created_draft"
    assert unit.reason_code == backfill.BACKFILL_REASON_PUBLISH_IN_PROGRESS
    versions = versions_of(env.tenant_id, rule_set_id)
    assert [item.status for item in versions] == ["publishing", "draft"]
    assert versions[0].id == inflight_id  # 既有 publishing 行原样不动
    assert versions[0].error is None and versions[0].published_at is None
    assert versions[1].id == unit.version_id

    # ② 同内容的 publishing（legacy_backfill 源）→ duplicate_draft，零写入
    with session_for(env.tenant_id) as db:
        same_set = new_rule_set(db, env.tenant_id, prefix="publishing-same")
        seed_rules(db, same_set)
        db.commit()
        same_set_id = same_set.id
    plan = plan_for(env.tenant_id, same_set_id)
    with session_for(env.tenant_id) as db:
        make_version(
            db,
            db.get(RuleSet, same_set_id),
            version_no=1,
            status="publishing",
            source=backfill.BACKFILL_SOURCE,
            content_hash=plan.expected_content_hash,
        )
        db.commit()

    again = run_backfill(env.tenant_id, same_set_id)

    assert again.state == "duplicate_draft"
    assert again.reason_code == backfill.BACKFILL_REASON_DUPLICATE
    assert rule_set_counts(env.tenant_id, same_set_id) == {
        "versions": 1,
        "items": 0,
        "identities": 0,
        "revisions": 0,
        "artifacts": 0,
    }


def test_g41_purge_revisions_protects_revisions_shared_across_versions(
    env: SimpleNamespace,
) -> None:
    """Fix 9②：``purge_revisions=True`` 只清该版本**独有**的修订，跨版本共享的必须幸存。"""

    with session_for(env.tenant_id) as db:
        rule_set = new_rule_set(db, env.tenant_id, prefix="purge-share")
        seed_rules(db, rule_set)
        db.commit()
        rule_set_id = rule_set.id

    first = run_backfill(env.tenant_id, rule_set_id)
    with session_for(env.tenant_id) as db:
        rule = db.execute(
            select(Rule).where(Rule.rule_set_id == rule_set_id, Rule.rule_no == 1)
        ).scalars().one()
        rule.rule_text = "改一条规则，另两条内容不变"
        db.commit()
    second = run_backfill(env.tenant_id, rule_set_id, mode="reconcile")
    assert second.revision_created == 1 and second.revision_reused == 2

    with session_for(env.tenant_id) as db:
        before = set(
            db.execute(
                select(RuleRevision.id).where(RuleRevision.rule_set_id == rule_set_id)
            ).scalars().all()
        )
        v1_revisions = set(
            db.execute(
                select(RuleSetVersionItem.rule_revision_id).where(
                    RuleSetVersionItem.rule_set_version_id == first.version_id
                )
            ).scalars().all()
        )
        v2_revisions = set(
            db.execute(
                select(RuleSetVersionItem.rule_revision_id).where(
                    RuleSetVersionItem.rule_set_version_id == second.version_id
                )
            ).scalars().all()
        )
    assert len(before) == 4  # 3 条 v1 修订 + 1 条 v2 新修订
    assert len(v1_revisions) == 3 and len(v2_revisions) == 3
    shared = v1_revisions & v2_revisions
    assert len(shared) == 2, "两条未改动的规则应共享 v1/v2 修订"
    assert len(v2_revisions - v1_revisions) == 1, "只有被改动的那条规则有 v2 独有修订"

    # 删 v2：只清它独有的 1 条；被 v1 引用的 2 条共享修订必须幸存
    with session_for(env.tenant_id) as db:
        report = backfill.delete_backfill_version(
            db,
            tenant_id=env.tenant_id,
            version_id=second.version_id,
            purge_revisions=True,
        )
        db.commit()
    assert report.deleted_revisions == 1
    with session_for(env.tenant_id) as db:
        after_v2 = set(
            db.execute(
                select(RuleRevision.id).where(RuleRevision.rule_set_id == rule_set_id)
            ).scalars().all()
        )
    assert after_v2 == v1_revisions, "共享修订被误删"
    assert shared <= after_v2
    assert rule_set_counts(env.tenant_id, rule_set_id)["identities"] == 3

    # 删 v1：此时它的 3 条修订已无任何 items 引用 → 全部清理，身份随之清空
    with session_for(env.tenant_id) as db:
        report = backfill.delete_backfill_version(
            db,
            tenant_id=env.tenant_id,
            version_id=first.version_id,
            include_published=True,
            purge_revisions=True,
        )
        db.commit()
    assert report.deleted_revisions == 3 and report.deleted_identities == 3
    # 内容变过 ⇒ 前后是两个不同的内容快照，各有一份材料行（artifacts=2）
    assert rule_set_counts(env.tenant_id, rule_set_id) == {
        "versions": 0,
        "items": 0,
        "identities": 0,
        "revisions": 0,
        "artifacts": 2,
    }
