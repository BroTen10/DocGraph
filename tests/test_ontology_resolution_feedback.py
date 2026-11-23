# -*- coding: utf-8 -*-
"""Task E6.3 后端沉淀闭环（C1–C3）：**同一类修正第二次不再需要人**的机械证明。

覆盖验收八条里的 ①–⑦（⑧ 是环境取证，见交付报告）：

- ① **D2**：人工 ``provide_term`` 后该 run **不再** ``ontology_ref_unresolved``，
  而**未裁决的 ``observed`` 仍阻塞**；
- ② **D1**：合并**已被编译器观测过**的检查项不 500，且二次合并幂等；
- ③ **D3**：dict 形字段别名回写**不丢 ``aggregate``**；
- ④ **D8**：field 候选 undo **真的删掉** owner 的字段别名；
- ⑤ **④ ``request_sample``**：状态不变、注册表/绑定行数逐字不变、Finding 仍 escalated、
  仍在收件箱（**UI 不撒谎**），二次请求只累加计数；
- ⑥ **⑤ 闭环**：赢家写入 + 输家 rejected + 该组离开 ③ 收件箱 + 下次 ``promote_bindings``
  无需人工 + **新增第三个 rule_field 再次入箱** + ``scope`` 非 doc_type ⇒ 422 且零写入；
- ⑦ **D7**：``shadow`` 档本体裁决 ⇒ 409 且**零注册表写入**；``off`` 档保持既有语义。

另加 D6 可观测性（``promote_bindings(skipped=…)``）与契约断言（``allowed_actions`` /
``recommended_canonical`` / ``revalidate`` 的 ``response_model`` / 503 ``reason``）。

**独立脚本入口**：``backend/.venv/bin/python tests/test_ontology_resolution_feedback.py``
（缺 ``*_test`` DSN 时退出码 2；见 ``tests/db_safety.py``）。
"""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
for _candidate in (str(_BACKEND_DIR), str(_TEST_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

if not os.environ.get("DATABASE_URL") and os.environ.get("TEST_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]

import pytest  # noqa: E402

from db_safety import (  # noqa: E402
    EXIT_CODE_UNSAFE_DATABASE,
    bind_test_database,
    require_test_database,
)

bind_test_database()  # 必须早于任何 app.* 导入

from sqlalchemy import func, select  # noqa: E402

from app.database import SessionLocal, engine  # noqa: E402
from app.models import (  # noqa: E402
    CandidateRuleRevision,
    CheckIntent,
    DocumentType,
    FieldBinding,
    FindingResolution,
    OntologyCandidate,
    RuleCompilationRun,
    RuleFinding,
    RuleSet,
    RuleSourceArtifact,
    Tenant,
)
from app.services import check_intent_service as cis  # noqa: E402
from app.services import exception_inbox_service as inbox  # noqa: E402
from app.services import field_binding_service as fbs  # noqa: E402
from app.services import ontology_resolver as onto  # noqa: E402

PARSER_MODE_KEY = "rules.parser_v2_mode"
INBOX_MODE_KEY = "exceptions.inbox_v2_mode"


# ============================================================================
# 夹具（与既有用例同口径；本文件只建自己需要的最小世界）
# ============================================================================


def _tenant(db, name: str = "e63") -> Tenant:
    row = Tenant(name=f"{name}-{uuid.uuid4().hex[:8]}", status="active")
    db.add(row)
    db.flush()
    return row


def _rule_set(db, tenant_id: uuid.UUID) -> RuleSet:
    row = RuleSet(tenant_id=tenant_id, name=f"e63-{uuid.uuid4().hex[:10]}")
    db.add(row)
    db.flush()
    return row


def _run(db, rule_set: RuleSet) -> RuleCompilationRun:
    artifact = RuleSourceArtifact(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        source_type="pasted_text",
        file_name="e63.md",
        content_hash=uuid.uuid4().hex,
        extractor_version="compiler-v2",
    )
    db.add(artifact)
    db.flush()
    row = RuleCompilationRun(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        source_artifact_id=artifact.id,
        status="resolving",
        pipeline_version="compiler-v2",
    )
    db.add(row)
    db.flush()
    return row


def _doc_type(db, tenant_id: uuid.UUID, name: str, **kwargs) -> DocumentType:
    row = DocumentType(
        tenant_id=tenant_id,
        name=name,
        key_fields=kwargs.pop("key_fields", []),
        aliases=kwargs.pop("aliases", []),
        field_aliases=kwargs.pop("field_aliases", {}),
        source="manual",
        status=kwargs.pop("status", "active"),
        **kwargs,
    )
    db.add(row)
    db.flush()
    return row


def _candidate(db, tenant_id: uuid.UUID, observed: str, **kwargs) -> OntologyCandidate:
    row = OntologyCandidate(
        tenant_id=tenant_id,
        kind=kwargs.pop("kind", "doc_type"),
        owner_name=kwargs.pop("owner_name", ""),
        observed_name=observed,
        normalized_name=onto.fold_name(observed),
        status=kwargs.pop("status", "escalated_collision"),
        confidence=kwargs.pop("confidence", 0.8),
        **kwargs,
    )
    db.add(row)
    db.flush()
    return row


def _binding(db, tenant_id: uuid.UUID, doc_type: str, rule_field: str, doc_key: str, **kwargs):
    row = FieldBinding(
        tenant_id=tenant_id,
        doc_type=doc_type,
        rule_field=rule_field,
        doc_key=doc_key,
        kind=kwargs.pop("kind", "alias"),
        evidence_count=kwargs.pop("evidence_count", 5),
        status=kwargs.pop("status", "observed"),
        **kwargs,
    )
    db.add(row)
    db.flush()
    return row


def _registry_snapshot(db, tenant_id: uuid.UUID) -> dict[str, Any]:
    """注册表 + 绑定行的**逐字快照**（别名内容也进摘要 ⇒ "行数不变"不代表"内容不变"）。"""

    types = list(
        db.execute(
            select(DocumentType).where(DocumentType.tenant_id == tenant_id)
        ).scalars()
    )
    intents = list(
        db.execute(select(CheckIntent).where(CheckIntent.tenant_id == tenant_id)).scalars()
    )
    bindings = list(
        db.execute(
            select(FieldBinding).where(FieldBinding.tenant_id == tenant_id)
        ).scalars()
    )
    return {
        "document_types": len(types),
        "check_intents": len(intents),
        "field_bindings": len(bindings),
        "aliases": sorted(
            (str(row.name), tuple(str(item) for item in (row.aliases or []))) for row in types
        ),
        "field_aliases": sorted(
            (str(row.name), repr(dict(row.field_aliases or {}))) for row in types
        ),
        "intent_aliases": sorted(
            (str(row.name), tuple(str(item) for item in (row.aliases or []))) for row in intents
        ),
    }


def _write_setting(db, tenant_id: uuid.UUID, key: str, value: str) -> None:
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from app.models import SystemSetting

    db.execute(
        pg_insert(SystemSetting)
        .values(tenant_id=tenant_id, key=key, value=value)
        .on_conflict_do_update(index_elements=["tenant_id", "key"], set_={"value": value})
    )
    db.flush()


def _inbox_ids(db, tenant_id: uuid.UUID, source: str) -> list[str]:
    snapshot = inbox.project_work_items(db, tenant_id=tenant_id)
    return [item.work_item_id for item in snapshot.items if item.source == source]


def _inbox_item(db, tenant_id: uuid.UUID, source: str):
    snapshot = inbox.project_work_items(db, tenant_id=tenant_id)
    rows = [item for item in snapshot.items if item.source == source]
    assert len(rows) == 1, rows
    return rows[0]


# ============================================================================
# ① D2：人工裁决真的会放行发布（红线 2 的机械证明）
# ============================================================================


def test_d2_manual_merge_unblocks_run_but_observed_still_blocks(db) -> None:
    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    run = _run(db, rule_set)
    _doc_type(db, tenant.id, "merge_dst")
    db.add(
        CandidateRuleRevision(
            tenant_id=tenant.id,
            rule_set_id=rule_set.id,
            run_id=run.id,
            candidate_no=1,
            schema_version="rule-ast-v1",
            canonical_ast={"subject": {"object_type": "merge_src", "field": ""}},
            source_refs=[],
            fingerprint=uuid.uuid4().hex,
            status="accepted",
            origin="compiler",
        )
    )
    merged = _candidate(db, tenant.id, "merge_src", last_run_id=run.id)
    undecided = _candidate(db, tenant.id, "still_observed", status="observed", last_run_id=run.id)
    db.flush()

    before = onto.ontology_publish_blockers_for_run(db, tenant_id=tenant.id, run_id=run.id)
    assert onto.PUBLISH_BLOCKER_ESCALATED in {item["code"] for item in before}
    assert onto.PUBLISH_BLOCKER_REF_UNRESOLVED in {item["code"] for item in before}

    onto.apply_resolution(
        db,
        tenant_id=tenant.id,
        ontology_row=merged,
        action="provide_term",
        canonical="merge_dst",
        reason="人工合并",
    )
    db.flush()
    assert merged.status == "merged" and "merge_src" in list(
        db.execute(
            select(DocumentType).where(
                DocumentType.tenant_id == tenant.id, DocumentType.name == "merge_dst"
            )
        ).scalars().one().aliases
        or []
    )

    after = onto.ontology_publish_blockers_for_run(db, tenant_id=tenant.id, run_id=run.id)
    refs = {item["ref"] for item in after}
    # 已裁决的 ref 放行（D2）；未裁决的 observed **仍阻塞**
    assert "merge_src" not in refs
    assert "still_observed" in refs
    assert {item["code"] for item in after} == {onto.PUBLISH_BLOCKER_REF_UNRESOLVED}
    # 且 ``observed`` 不在放行集合里（RESOLVED_STATUSES 语义）
    assert "observed" not in onto.RESOLVED_STATUSES
    assert merged.status in onto.RESOLVED_STATUSES


def test_d4_provide_term_refuses_non_active_target(db) -> None:
    """D4：合并目标必须是 **active** 概念（pending_review / rejected ⇒ 409 且零写入）。"""

    tenant = _tenant(db)
    _doc_type(db, tenant.id, "pending_target", status="pending_review")
    cand = _candidate(db, tenant.id, "wants_merge")
    db.flush()

    from app.services.rule_lifecycle_service import LifecycleValidationError

    with pytest.raises(LifecycleValidationError) as excinfo:
        onto.apply_resolution(
            db,
            tenant_id=tenant.id,
            ontology_row=cand,
            action="provide_term",
            canonical="pending_target",
            reason="试图并入未确认概念",
        )
    assert excinfo.value.code == "ontology_target_unknown"
    # 零写入：候选仍待裁决、目标概念的别名一个都没多
    assert cand.status == "escalated_collision"
    target = db.execute(
        select(DocumentType).where(
            DocumentType.tenant_id == tenant.id, DocumentType.name == "pending_target"
        )
    ).scalars().one()
    assert list(target.aliases or []) == []
    assert (
        db.execute(
            select(OntologyCandidate).where(
                OntologyCandidate.tenant_id == tenant.id,
                OntologyCandidate.status == "merged",
            )
        ).scalars().first()
        is None
    )


def test_d2_alias_hit_second_time_needs_no_human(db) -> None:
    """① 的沉降证明：``provide_term`` 后再观察同 ref ⇒ 自动命中、零 LLM、别名仍只 1 条。"""

    tenant = _tenant(db)
    _doc_type(db, tenant.id, "alpha_concept")
    cand = _candidate(db, tenant.id, "alpha alias")
    db.flush()
    onto.apply_resolution(
        db,
        tenant_id=tenant.id,
        ontology_row=cand,
        action="provide_term",
        canonical="alpha_concept",
        reason="人工合并",
    )
    db.flush()

    outcome = onto.resolve_observations(
        db,
        tenant_id=tenant.id,
        rule_set_id=None,
        run_id=None,
        observations=[
            onto.ObservedRef(kind="doc_type", observed_name="alpha alias", source_kind="compiler_ast")
        ],
        mode="live",
    )
    db.flush()
    assert outcome.auto_matched == 1
    assert outcome.escalated == 0
    assert outcome.llm_calls == 0
    assert outcome.refs[0]["basis"] == "alias"
    row = db.execute(
        select(DocumentType).where(
            DocumentType.tenant_id == tenant.id, DocumentType.name == "alpha_concept"
        )
    ).scalars().one()
    assert list(row.aliases or []).count("alpha alias") == 1  # 幂等：不重复沉淀


# ============================================================================
# 复审阻塞 1：逐 ref 状态量不得"陈旧泄漏"（observation_count 写错 ⇒ 概念过早晋升）
# ============================================================================


def test_observation_count_is_per_ref_not_last_ref(db) -> None:
    """一批多 ref 时，每个候选的 ``observation_count`` 必须是**它自己**的历史 + 1。

    复审实测的旧缺陷：``prior_observations`` 在规划循环赋值、落库循环只读 ⇒ 一批里**每个**
    ref 都被写成**最后一个 ref** 的计数。这里让 ``hot`` 的历史计数是 9、``cold`` 是首次观测，
    且把 ``hot`` 排在**最后**（旧实现会把 9 写到 ``cold`` 上 ⇒ cold 一次观测就被当成已达晋升
    阈值 ⇒ 过早 ``active`` 并建出 live 注册行，且计数会顺着 ``_prior_counts`` 继续传播）。
    """

    tenant = _tenant(db)
    hot = _candidate(
        db,
        tenant.id,
        "hot_ref",
        status="provisional_active",
        observation_count=8,
        distinct_source_count=1,
        evidence=[{"source_kind": "compiler_ast"}] * 8,
    )
    db.flush()
    outcome = onto.resolve_observations(
        db,
        tenant_id=tenant.id,
        rule_set_id=None,
        run_id=None,
        observations=[
            onto.ObservedRef(kind="doc_type", observed_name="cold_ref", source_kind="compiler_ast"),
            onto.ObservedRef(kind="doc_type", observed_name="hot_ref", source_kind="compiler_ast"),
        ],
        mode="live",
    )
    db.flush()
    rows = {
        str(row.observed_name): row
        for row in db.execute(
            select(OntologyCandidate).where(OntologyCandidate.tenant_id == tenant.id)
        ).scalars()
    }
    # 逐 ref：cold 是首次观测（1），hot 是 8 + 1 = 9
    assert int(rows["cold_ref"].observation_count) == 1, rows["cold_ref"].observation_count
    assert int(rows["hot_ref"].observation_count) == 9, rows["hot_ref"].observation_count
    # 反向自证：计数不是"本批最后一个 ref 的值"
    assert rows["cold_ref"].observation_count != rows["hot_ref"].observation_count
    assert outcome.refs_total == 2
    assert hot is not None


def test_publish_gate_both_sides_target_available_and_unavailable(db) -> None:
    """①b 两侧都要钉住：**目标可用 ⇒ 放行** / **目标不可用 ⇒ 阻塞**（复审裁决，行为变更）。"""

    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    run = _run(db, rule_set)
    target = _doc_type(db, tenant.id, "gate_target")
    decided = _candidate(db, tenant.id, "gate_ref", last_run_id=run.id)
    # field ref 的归属文档类型缺失（复审点名的行为变更：旧行为放行，现在必须阻塞）
    ghost = _candidate(
        db,
        tenant.id,
        "ghost_field",
        kind="field",
        owner_name="ghost_doc",
        status="provisional_active",
        last_run_id=run.id,
    )
    db.flush()
    onto.apply_resolution(
        db,
        tenant_id=tenant.id,
        ontology_row=decided,
        action="provide_term",
        canonical="gate_target",
        reason="人工合并",
    )
    db.flush()

    def _blockers():
        return onto.ontology_publish_blockers_for_run(db, tenant_id=tenant.id, run_id=run.id)

    # 目标可用 ⇒ 已裁决的 ref 放行
    assert {item["ref"] for item in _blockers()} == {"ghost_field"}
    blocked = [item for item in _blockers() if item["ref"] == "ghost_field"][0]
    assert blocked["code"] == onto.PUBLISH_BLOCKER_REF_UNRESOLVED
    assert blocked["target"] == "ghost_doc" and blocked["target_unavailable"] is True

    # 目标被停用 ⇒ 同一个已裁决 ref 变阻塞（解锁不到可用目标 = 阻塞，不是放行）
    target.status = "pending_review"
    db.flush()
    refs = {item["ref"] for item in _blockers()}
    assert refs == {"gate_ref", "ghost_field"}
    assert [item for item in _blockers() if item["ref"] == "gate_ref"][0]["target_unavailable"] is True

    # 目标恢复 active ⇒ 再次放行（判据是"当下可用"，不是一次性开关）
    target.status = "active"
    db.flush()
    assert {item["ref"] for item in _blockers()} == {"ghost_field"}
    assert ghost is not None


# ============================================================================
# ② D1：合并已被编译器观测过的检查项
# ============================================================================


def test_d1_merge_intent_on_compiler_observed_intent_is_idempotent(db) -> None:
    tenant = _tenant(db)
    source = CheckIntent(
        tenant_id=tenant.id, name="merge_src", aliases=[], sort_order=100, source="manual", status="active"
    )
    target = CheckIntent(
        tenant_id=tenant.id, name="merge_dst", aliases=[], sort_order=100, source="manual", status="active"
    )
    db.add_all([source, target])
    db.flush()
    # 编译器先观测过 source ⇒ 唯一键 (tenant, kind, owner, normalized) 上已有候选行
    onto.resolve_observations(
        db,
        tenant_id=tenant.id,
        rule_set_id=None,
        run_id=None,
        observations=[
            onto.ObservedRef(kind="check_intent", observed_name="merge_src", source_kind="compiler_ast")
        ],
        mode="live",
    )
    db.flush()
    existing = list(
        db.execute(
            select(OntologyCandidate).where(
                OntologyCandidate.tenant_id == tenant.id,
                OntologyCandidate.kind == "check_intent",
                OntologyCandidate.normalized_name == onto.fold_name("merge_src"),
            )
        ).scalars()
    )
    assert len(existing) == 1
    db.commit()

    # 旧实现：无条件 INSERT ⇒ IntegrityError ⇒ 500。新实现：复用同一行收据。
    merged = cis.merge_intent(db, tenant.id, source.id, target.id)
    assert merged is not None and merged.name == "merge_dst"
    rows = list(
        db.execute(
            select(OntologyCandidate).where(
                OntologyCandidate.tenant_id == tenant.id,
                OntologyCandidate.kind == "check_intent",
                OntologyCandidate.normalized_name == onto.fold_name("merge_src"),
            )
        ).scalars()
    )
    assert len(rows) == 1  # 收据行复用，不新增第二行
    assert rows[0].status == "merged"
    assert rows[0].resolution_action == "provide_term"
    assert list(target.aliases or []) == ["merge_src"]
    assert source.status == "rejected"

    # 二次合并：幂等（不炸、不新增别名、不新增候选行、不改结论）
    again = cis.merge_intent(db, tenant.id, source.id, target.id)
    assert again is not None
    rows2 = list(
        db.execute(
            select(OntologyCandidate).where(
                OntologyCandidate.tenant_id == tenant.id,
                OntologyCandidate.kind == "check_intent",
                OntologyCandidate.normalized_name == onto.fold_name("merge_src"),
            )
        ).scalars()
    )
    assert len(rows2) == 1
    assert list(target.aliases or []).count("merge_src") == 1
    assert rows2[0].status == "merged"


# ============================================================================
# ③ D3 / ④ D8：别名回写保值与字段 undo
# ============================================================================


def test_d3_dict_field_alias_writeback_keeps_aggregate(db) -> None:
    tenant = _tenant(db)
    dt = _doc_type(
        db,
        tenant.id,
        "packing_list",
        field_aliases={"总数量": {"field": "数量", "aggregate": "SUM"}},
    )
    onto.apply_alias_mutation(
        db,
        row=dt,
        kind="field",
        additions=(("合计数量", "数量"),),
        origin="resolution",
        resolution_id=uuid.uuid4(),
        authorized=(("合计数量", "数量"),),
    )
    db.flush()
    # 写**别的**别名不得丢掉既有条目的 aggregate 语义
    assert dict(dt.field_aliases)["总数量"] == {"field": "数量", "aggregate": "SUM"}
    assert dict(dt.field_aliases)["合计数量"] == "数量"
    # 改指：语义变了 ⇒ 保留其余键、只改 field
    onto.apply_alias_mutation(
        db,
        row=dt,
        kind="field",
        additions=(("总数量", "件数"),),
        origin="resolution",
        resolution_id=uuid.uuid4(),
        authorized=(("总数量", "件数"),),
    )
    db.flush()
    assert dict(dt.field_aliases)["总数量"] == {"field": "件数", "aggregate": "SUM"}


def test_d8_field_undo_really_removes_owner_field_alias(db) -> None:
    tenant = _tenant(db)
    dt = _doc_type(db, tenant.id, "undo_doc", field_aliases={"总件数": "件数"})
    cand = _candidate(
        db,
        tenant.id,
        "总件数",
        kind="field",
        owner_name="undo_doc",
        status="matched_existing",
        matched_canonical="件数",
        alias_written=True,
        promoted_alias="总件数",
    )
    db.flush()

    result = onto.undo_alias_mutation(db, tenant_id=tenant.id, ontology_row=cand, rationale={"r": "t"})
    db.flush()
    assert result["removed"] == ["总件数"]
    assert "总件数" not in dict(dt.field_aliases or {})
    assert cand.status == "provisional_active" and cand.alias_written is False

    # 端到端口径（路由走的就是 ``apply_resolution``）：再来一个 field 候选同样删得掉
    onto.apply_alias_mutation(
        db,
        row=dt,
        kind="field",
        additions=(("总重量", "重量"),),
        origin="resolution",
        resolution_id=uuid.uuid4(),
        authorized=(("总重量", "重量"),),
    )
    second = _candidate(
        db,
        tenant.id,
        "总重量",
        kind="field",
        owner_name="undo_doc",
        status="merged",
        matched_canonical="重量",
        alias_written=True,
        promoted_alias="总重量",
    )
    db.flush()
    changed = onto.apply_resolution(
        db, tenant_id=tenant.id, ontology_row=second, action="undo", reason="撤销并入"
    )
    db.flush()
    assert changed["removed"] == ["总重量"]
    assert "总重量" not in dict(dt.field_aliases or {})


# ============================================================================
# ⑤ ④ request_sample：零知识资产写入 + 仍待裁决
# ============================================================================


def test_request_sample_writes_no_knowledge_asset_and_stays_in_inbox(db) -> None:
    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    run = _run(db, rule_set)
    _doc_type(db, tenant.id, "样本单")
    cand = _candidate(db, tenant.id, "sample_ref", last_run_id=run.id)
    finding = RuleFinding(
        tenant_id=tenant.id,
        rule_set_id=rule_set.id,
        run_id=run.id,
        first_seen_run_id=run.id,
        type="ontology_collision",
        reason_code="ontology_ambiguous_match",
        target_kind="ontology",
        target_ref=onto.target_ref_for("doc_type", "sample_ref"),
        fingerprint=uuid.uuid4().hex + uuid.uuid4().hex[:32],
        status="escalated",
        blocking=True,
        severity="error",
    )
    db.add(finding)
    db.flush()
    before = _registry_snapshot(db, tenant.id)
    work_item = inbox.work_item_id("ontology_collision", str(cand.id))
    assert work_item in _inbox_ids(db, tenant.id, "ontology_collision")

    onto.apply_resolution(
        db,
        tenant_id=tenant.id,
        ontology_row=cand,
        action="request_sample",
        reason="现有样例不足，请补一份带合计的装箱单",
        resolver_id="alice",
    )
    db.flush()
    assert cand.status == "escalated_collision"  # 状态不变 ⇒ 仍待裁决
    assert cand.resolution_action == "request_sample"
    assert int(cand.rationale["sample_request_count"]) == 1
    assert cand.rationale["sample_request"]["summary"].startswith("现有样例不足")
    assert cand.rationale["sample_request"]["requested_by"] == "alice"
    assert cand.resolved_at is None  # 没有"已裁决"的时间戳
    assert _registry_snapshot(db, tenant.id) == before  # 注册表/绑定行逐字不变
    db.refresh(finding)
    assert finding.status == "escalated"  # 联动 Finding 仍 escalated
    assert work_item in _inbox_ids(db, tenant.id, "ontology_collision")  # 仍在收件箱

    # 二次请求：只累加计数，其它一切不变（幂等语义 = 不产生第二份副作用）
    onto.apply_resolution(
        db,
        tenant_id=tenant.id,
        ontology_row=cand,
        action="request_sample",
        reason="再催一次",
        resolver_id="alice",
    )
    db.flush()
    assert int(cand.rationale["sample_request_count"]) == 2
    assert _registry_snapshot(db, tenant.id) == before
    assert work_item in _inbox_ids(db, tenant.id, "ontology_collision")


def test_new_provisional_creates_active_registry_row_and_keeps_candidate_provisional(db) -> None:
    """② 作为新概念 provisional：注册行 active（读取侧零分叉），候选仍 ``provisional_active``。"""

    tenant = _tenant(db)
    cand = _candidate(db, tenant.id, "brand_new_concept")
    db.flush()
    result = onto.apply_resolution(
        db,
        tenant_id=tenant.id,
        ontology_row=cand,
        action="new_provisional",
        reason="确为新概念",
    )
    db.flush()
    assert result["status"] == "provisional_active"
    row = db.execute(
        select(DocumentType).where(
            DocumentType.tenant_id == tenant.id,
            DocumentType.name == "brand_new_concept",
        )
    ).scalars().one()
    assert row.status == "active"
    assert cand.matched_registry_id == row.id
    # 幂等：再来一次不会建第二个概念行
    onto.apply_resolution(
        db, tenant_id=tenant.id, ontology_row=cand, action="new_provisional", reason="再来一次"
    )
    db.flush()
    count = int(
        db.execute(
            select(func.count())
            .select_from(DocumentType)
            .where(DocumentType.tenant_id == tenant.id, DocumentType.name == "brand_new_concept")
        ).scalar_one()
    )
    assert count == 1


# ============================================================================
# ⑥ ⑤ 闭环：一次决策之后**第二次不再需要人**（并保留"第三个候选再次入箱"）
# ============================================================================


def test_binding_conflict_closed_loop_and_third_candidate_reenters(db) -> None:
    tenant = _tenant(db)
    dt = _doc_type(db, tenant.id, "发票")
    winner = _binding(db, tenant.id, "发票", "金额", "合计")
    loser = _binding(db, tenant.id, "发票", "总价", "合计")
    db.flush()

    item = _inbox_item(db, tenant.id, "field_binding_conflict")
    assert item.subject_token == "发票|合计"
    assert item.allowed_actions == ("provide_term",)

    # 走**收件箱委派通道**（不是直接调服务）：证明 ③ 的新写通道真的接上了
    outcome = inbox.resolve_work_item(
        db,
        tenant_id=tenant.id,
        work_item_id_value=item.work_item_id,
        action="provide_term",
        payload={
            "rationale": {"summary": "合计就是金额"},
            "rule_field": "金额",
            "source_ref": {"source_ref_digest": item.source_ref["source_ref_digest"]},
        },
        # 服务层直调：本文件不建真实用户（人工 actor 的强约束由 test_exception_inbox 的
        # HTTP 用例覆盖）；这里只用 system 主体把**委派通道**跑通。
        actor_user_id=None,
        resolver_type="system",
        resolver_id="alice",
    )
    db.flush()
    result = {"resolution_id": outcome.resolution_id, "excluded": outcome.dispatched[0]["excluded"]}
    assert dict(dt.field_aliases or {}) == {"合计": "金额"}
    assert winner.status == "confirmed" and loser.status == "rejected"
    assert result["excluded"] == [
        {
            "binding_id": str(loser.id),
            "rule_field": "总价",
            "evidence_count": 5,
            "status": "rejected",
        }
    ]
    receipt = db.execute(
        select(OntologyCandidate).where(
            OntologyCandidate.tenant_id == tenant.id,
            OntologyCandidate.id == uuid.UUID(result["resolution_id"]),
        )
    ).scalars().one()
    assert receipt.status == "merged" and receipt.matched_canonical == "金额"
    assert receipt.rationale["exceptions"] == result["excluded"]
    assert receipt.rationale["binding_conflict"]["doc_key"] == "合计"  # E7.1 的输入事件

    # 该组离开 ③ 收件箱（人不需要再决策一次）
    assert _inbox_ids(db, tenant.id, "field_binding_conflict") == []

    # 下次 promote_bindings **无需人工**：既覆盖既有映射，也不重复写
    before = _registry_snapshot(db, tenant.id)
    promoted = fbs.promote_bindings(db, tenant.id, threshold=3, mode="live")
    db.flush()
    assert promoted == []
    assert _registry_snapshot(db, tenant.id) == before
    assert dict(dt.field_aliases or {}) == {"合计": "金额"}

    # 例外只针对本 doc_key：输家行再被观察 3 次仍是 rejected（负绑定不被复活）
    for _ in range(3):
        fbs.record_bindings(
            db, tenant.id, "发票", [{"rule_field": "总价", "doc_key": "合计", "kind": "alias"}]
        )
    db.flush()
    assert loser.status == "rejected"
    assert _inbox_ids(db, tenant.id, "field_binding_conflict") == []

    # **新增第三个 rule_field ⇒ 冲突再次入箱**（不对 doc_key 全局静音）
    fbs.record_bindings(
        db, tenant.id, "发票", [{"rule_field": "税额", "doc_key": "合计", "kind": "alias"}]
    )
    db.flush()
    again = _inbox_item(db, tenant.id, "field_binding_conflict")
    assert again.subject_token == "发票|合计"
    # 已有裁决 ⇒ 人能先撤销上一次决定（需求 ⑦ 的退出路径）
    assert again.allowed_actions == ("provide_term", "undo")
    assert again.source_ref["registry_alias"] == "金额"
    assert again.source_ref["prior_decision"]["candidate_id"] == result["resolution_id"]

    undone_outcome = inbox.resolve_work_item(
        db,
        tenant_id=tenant.id,
        work_item_id_value=again.work_item_id,
        action="undo",
        payload={
            "rationale": {"summary": "撤销上一次裁决"},
            "source_ref": {"source_ref_digest": again.source_ref["source_ref_digest"]},
        },
        actor_user_id=None,
        resolver_type="system",
        resolver_id="alice",
    )
    db.flush()
    assert undone_outcome.status == "provisional_active"
    removed = list(undone_outcome.dispatched[0]["removed"])
    assert removed == ["合计"]
    assert "合计" not in dict(dt.field_aliases or {})
    # 撤销后**两边都复原**：输家回 observed，赢家也不能留在 confirmed（复审阻塞项）
    assert loser.status == "observed" and winner.status == "observed"
    assert undone_outcome.dispatched[0]["winner_restored_binding_ids"] == [str(winner.id)]
    assert receipt.resolution_action == "undo"

    # **二次 undo 不再出现**：撤销后该组仍入箱（三个候选），但动作集合里没有 undo
    after_undo = _inbox_item(db, tenant.id, "field_binding_conflict")
    assert after_undo.allowed_actions == ("provide_term",)
    assert after_undo.source_ref["prior_decision"] is None


def test_binding_conflict_converges_linked_ontology_finding(client, admin_auth) -> None:
    """复审阻塞项：⑤ 收据复用"被编译器观测过"的 field 候选时，同身份的 escalated Finding
    必须一并收敛（否则 ① 收件箱还要人**再判一次**）。走**人工 HTTP 路径**（actor 可追溯）。"""

    tenant_id = admin_auth.tenant_id
    with SessionLocal() as db:
        rule_set = _rule_set(db, tenant_id)
        run = _run(db, rule_set)
        _doc_type(db, tenant_id, "发票")
        _binding(db, tenant_id, "发票", "金额", "合计")
        _binding(db, tenant_id, "发票", "总价", "合计")
        # 编译器先观测过这个字段 ref ⇒ 收据行就是它，且带着 escalated Finding
        observed = _candidate(
            db,
            tenant_id,
            "合计",
            kind="field",
            owner_name="发票",
            status="escalated_collision",
            last_run_id=run.id,
        )
        finding = RuleFinding(
            tenant_id=tenant_id,
            rule_set_id=rule_set.id,
            run_id=run.id,
            first_seen_run_id=run.id,
            type="ontology_collision",
            reason_code="ontology_alias_conflict",
            target_kind="ontology",
            target_ref=onto.target_ref_for("field", "合计", "发票"),
            fingerprint=uuid.uuid4().hex + uuid.uuid4().hex[:32],
            status="escalated",
            blocking=True,
            severity="error",
        )
        db.add(finding)
        _write_setting(db, tenant_id, INBOX_MODE_KEY, "on")
        db.commit()
        observed_id, finding_id = observed.id, finding.id

    headers = _resolution_env(client, admin_auth)
    detail = client.get(
        "/api/exceptions/inbox/wi1:field_binding_conflict:发票|合计", headers=headers
    )
    assert detail.status_code == 200, detail.text
    digest = detail.json()["item"]["source_ref"]["source_ref_digest"]
    resolved = client.post(
        "/api/exceptions/inbox/wi1:field_binding_conflict:发票|合计/resolve",
        headers=headers,
        json={
            "action": "provide_term",
            "rule_field": "金额",
            "rationale": {"summary": "合计就是金额"},
            "source_ref": {"source_ref_digest": digest},
        },
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["dispatched"][0]["channel"] == (
        "field_binding_service.resolve_binding_conflict"
    )
    with SessionLocal() as db:
        receipt = db.get(OntologyCandidate, observed_id)
        assert receipt.status == "merged"  # 收据复用了候选行
        assert receipt.resolution_id is not None
        row = db.get(RuleFinding, finding_id)
        assert row.status == "human_resolved"  # ① 侧不再需要人再判一次
        linked = db.execute(
            select(FindingResolution).where(FindingResolution.finding_id == finding_id)
        ).scalars().one()
        assert linked.action == "provide_term"
        assert linked.id == receipt.resolution_id  # 收据指向的正是这条联动处置


def test_binding_delegation_error_contract_is_uniform(db) -> None:
    """复审阻塞项：③ 的 ``undo`` 与 ``provide_term`` 委派**同一种**错误契约（``InboxError``）。"""

    tenant = _tenant(db)
    _doc_type(db, tenant.id, "发票")
    winner = _binding(db, tenant.id, "发票", "金额", "合计")
    loser = _binding(db, tenant.id, "发票", "总价", "合计")
    db.flush()
    item = inbox._field_binding_item("发票", "合计", [winner, loser])
    undo_item = inbox._field_binding_item(
        "发票",
        "合计",
        [winner, loser],
        prior_decision={"candidate_id": str(uuid.uuid4()), "action": "provide_term"},
    )
    body = {"rationale": {"summary": "服务层直调"}}

    with pytest.raises(inbox.InboxError) as undo_exc:
        inbox._dispatch_field_binding(
            db,
            tenant_id=tenant.id,
            item=undo_item,
            action="undo",
            body=body,
            actor_user_id=None,
            resolver_id="system",
            resolver_type="system",
        )
    with pytest.raises(inbox.InboxError) as pick_exc:
        inbox._dispatch_field_binding(
            db,
            tenant_id=tenant.id,
            item=item,
            action="provide_term",
            body={**body, "rule_field": "不存在的字段"},
            actor_user_id=None,
            resolver_id="system",
            resolver_type="system",
        )
    # 两条路径都是收件箱契约错误（不是裸 ``BindingResolutionError``）
    assert undo_exc.value.code == "binding_receipt_unknown"
    assert undo_exc.value.status_code == 404
    assert pick_exc.value.code == "binding_candidate_unknown"
    assert pick_exc.value.status_code == 422


def test_new_provisional_never_reuses_non_active_row(db) -> None:
    """复审阻塞项（D4 残留）：同名行非 active 时**不得**假装复用。

    - ``pending_review`` ⇒ 人工动作即确认：该行置 ``active``，候选指向它；
    - ``rejected`` ⇒ **明确拒绝**（``ontology_target_rejected``）且零写入，绝不悄悄复活负知识。
    """

    from app.services.rule_lifecycle_service import LifecycleValidationError

    tenant = _tenant(db)
    pending = _doc_type(db, tenant.id, "np_pending", status="pending_review")
    cand = _candidate(db, tenant.id, "np_pending")
    db.flush()
    result = onto.apply_resolution(
        db,
        tenant_id=tenant.id,
        ontology_row=cand,
        action="new_provisional",
        reason="确为新概念",
    )
    db.flush()
    assert result["status"] == "provisional_active"
    assert pending.status == "active"  # 真的可用，不是"复用了一个待审概念"
    assert cand.matched_canonical == "np_pending"
    assert cand.matched_registry_id == pending.id

    rejected = _doc_type(db, tenant.id, "np_rejected", status="rejected")
    cand2 = _candidate(db, tenant.id, "np_rejected")
    db.flush()
    with pytest.raises(LifecycleValidationError) as excinfo:
        onto.apply_resolution(
            db,
            tenant_id=tenant.id,
            ontology_row=cand2,
            action="new_provisional",
            reason="想复活被拒概念",
        )
    assert excinfo.value.code == "ontology_target_rejected"
    # 零写入：负知识没被复活、候选仍待裁决
    assert rejected.status == "rejected"
    assert cand2.status == "escalated_collision"
    assert cand2.resolution_action is None


def test_revalidate_response_model_keeps_undo_resolution_id() -> None:
    """复审阻塞项：``revalidate`` 的 ``response_model`` 必须**透出** ``undo_resolution_id``。

    用 FastAPI 的**真实序列化路径**（``route.response_field.validate``）证明——只断言
    "服务层 body 有键"抓不到"响应模型把键吃掉"。
    """

    from app.main import app

    route = next(
        item
        for item in app.routes
        if getattr(item, "path", "") == "/api/exceptions/inbox/{work_item_id}/revalidate"
    )
    body = {
        "work_item_id": "wi1:rule_finding:00000000-0000-0000-0000-000000000001",
        "source": "rule_finding",
        "mode": "deterministic",
        "status": "validated",
        "attempt": 2,
        "run_status": "degraded",
        "validation_status": "failed",
        "finding_status": "open",
        "reopened": True,
        "reopen_skipped": None,
        "undo_resolution_id": "11111111-2222-3333-4444-555555555555",
        "candidate_demoted": True,
    }
    validated = route.response_field.validate(body)
    model = validated[0] if isinstance(validated, tuple) else validated
    dumped = model.model_dump()
    assert dumped["undo_resolution_id"] == body["undo_resolution_id"]
    assert dumped["reopened"] is True and dumped["candidate_demoted"] is True


def test_no_stale_variable_between_planning_and_persist_loops() -> None:
    """AST 守卫：``resolve_observations`` 的**规划循环赋值**不得被**落库循环裸读**。

    复审用同一口径的全域扫描抓出 ``self_canonical`` / ``self_registry_id`` / ``prior_observations``
    三处"陈旧变量泄漏"（落库时读到的永远是本批**最后一个 ref** 的值）。现在这三个值随
    ``_PlannedRef`` 一起携带；本守卫把这一类缺陷钉死（新增裸读即红）。
    """

    import ast as py_ast
    from pathlib import Path

    source = Path(onto.__file__).read_text(encoding="utf-8")
    tree = py_ast.parse(source)
    fn = next(
        node
        for node in py_ast.walk(tree)
        if isinstance(node, py_ast.FunctionDef) and node.name == "resolve_observations"
    )
    loops = [node for node in py_ast.walk(fn) if isinstance(node, py_ast.For)]
    plan_loop = next(
        node for node in loops if "enumerate(actual" in py_ast.unparse(node.iter)
    )
    persist_loop = max(
        (node for node in loops if py_ast.unparse(node.iter).strip() == "plans"),
        key=lambda node: node.lineno,
    )

    def _bound(target: py_ast.AST) -> set[str]:
        found: set[str] = set()
        stack = [target]
        while stack:
            node = stack.pop()
            if isinstance(node, py_ast.Name):
                found.add(node.id)
            elif isinstance(node, (py_ast.Tuple, py_ast.List)):
                stack.extend(node.elts)
        return found

    def _assigned(node: py_ast.AST) -> set[str]:
        found: set[str] = set()
        for sub in py_ast.walk(node):
            if isinstance(sub, py_ast.Assign):
                for item in sub.targets:
                    found |= _bound(item)
            elif isinstance(sub, (py_ast.AnnAssign, py_ast.AugAssign)):
                found |= _bound(sub.target)
            elif isinstance(sub, (py_ast.For, py_ast.comprehension)):
                found |= _bound(sub.target)
            elif isinstance(sub, py_ast.withitem) and sub.optional_vars is not None:
                found |= _bound(sub.optional_vars)
        return found

    stored = _assigned(plan_loop)
    loaded = {
        node.id
        for node in py_ast.walk(persist_loop)
        if isinstance(node, py_ast.Name) and isinstance(node.ctx, py_ast.Load)
    }
    leaked = sorted((stored & loaded) - _assigned(persist_loop))
    assert leaked == [], leaked
    # 守卫有牙：探针源码必须能被判出泄漏（否则上面的断言是永真）
    probe = py_ast.parse(
        "def f(rows):\n"
        "    for index, row in enumerate(rows):\n"
        "        count = index + 1\n"
        "    for row in rows:\n"
        "        print(count)\n"
    )
    probe_loops = [node for node in py_ast.walk(probe) if isinstance(node, py_ast.For)]
    probe_leaked = sorted(
        (_assigned(probe_loops[0]) & {
            node.id
            for node in py_ast.walk(probe_loops[1])
            if isinstance(node, py_ast.Name) and isinstance(node.ctx, py_ast.Load)
        }) - _assigned(probe_loops[1])
    )
    assert probe_leaked == ["count"]


def test_binding_scope_unsupported_is_422_with_zero_writes(client, admin_auth) -> None:
    """⑤ 的适用范围：``rule`` / ``cluster`` ⇒ **422 且零写入**（引擎无法兑现绝不静默）。"""

    tenant_id = admin_auth.tenant_id
    with SessionLocal() as db:
        _doc_type(db, tenant_id, "发票")
        _binding(db, tenant_id, "发票", "金额", "合计")
        _binding(db, tenant_id, "发票", "总价", "合计")
        _write_setting(db, tenant_id, INBOX_MODE_KEY, "on")
        before = _registry_snapshot(db, tenant_id)
        db.commit()

    client.cookies.clear()
    client.cookies.set("docgraph_session", admin_auth.session_token)
    headers = {"X-CSRF-Token": admin_auth.csrf_token}
    detail = client.get(
        "/api/exceptions/inbox/wi1:field_binding_conflict:发票|合计", headers=headers
    )
    assert detail.status_code == 200, detail.text
    digest = detail.json()["item"]["source_ref"]["source_ref_digest"]

    for scope in ("rule", "cluster"):
        response = client.post(
            "/api/exceptions/inbox/wi1:field_binding_conflict:发票|合计/resolve",
            headers=headers,
            json={
                "action": "provide_term",
                "rule_field": "金额",
                "scope": scope,
                "rationale": {"summary": "想按更细粒度例外"},
                "source_ref": {"source_ref_digest": digest},
            },
        )
        assert response.status_code == 422, response.text
        assert response.json()["detail"]["error"] == "binding_scope_unsupported"
        assert response.json()["detail"]["details"]["supported"] == ["doc_type"]

    with SessionLocal() as db:
        assert _registry_snapshot(db, tenant_id) == before  # 零写入
        assert (
            db.execute(
                select(OntologyCandidate).where(OntologyCandidate.tenant_id == tenant_id)
            ).scalars().first()
            is None
        )


def test_promote_bindings_skips_are_observable(db) -> None:
    """D6：三处静默路径变成可观测明细（``skipped`` 加性出参 + 纯函数三码可达）。"""

    tenant = _tenant(db)
    _doc_type(db, tenant.id, "计划单")
    _doc_type(db, tenant.id, "报关单", field_aliases={"金额": "总价"})
    for rule_field in ("金额", "总价"):
        for _ in range(3):
            fbs.record_bindings(
                db, tenant.id, "计划单", [{"rule_field": rule_field, "doc_key": "合计", "kind": "alias"}]
            )
    for _ in range(3):
        fbs.record_bindings(
            db, tenant.id, "缺失单", [{"rule_field": "数量", "doc_key": "件数", "kind": "alias"}]
        )
        fbs.record_bindings(
            db, tenant.id, "报关单", [{"rule_field": "货值", "doc_key": "金额", "kind": "alias"}]
        )
    db.flush()

    skipped: list[dict] = []
    promoted = fbs.promote_bindings(db, tenant.id, threshold=3, mode="live", skipped=skipped)
    assert promoted == []
    assert {item["reason"] for item in skipped} == {"conflict_group", "owner_row_missing"}
    assert {
        (item["doc_type"], item["doc_key"])
        for item in skipped
        if item["reason"] == "conflict_group"
    } == {("计划单", "合计"), ("报关单", "金额")}
    assert [
        item["doc_type"] for item in skipped if item["reason"] == "owner_row_missing"
    ] == ["缺失单"]
    # 归属行缺失单独成码（生产路径可达）
    missing_owner = fbs.binding_promotion_skips(
        [row for row in db.execute(select(FieldBinding)).scalars() if row.doc_type == "缺失单"],
        threshold=3,
        conflicted=(),
        owner_names=fbs.existing_owner_names(db, tenant.id, ["缺失单"]),
    )
    assert [item["reason"] for item in missing_owner] == ["owner_row_missing"]
    # ``existing_mapping_differs`` 由纯函数保留（并轨后一般先被 conflict_group 命中）
    differs = fbs.binding_promotion_skips(
        [row for row in db.execute(select(FieldBinding)).scalars() if row.doc_type == "报关单"],
        threshold=3,
        conflicted=(),
        owner_names={"报关单"},
        existing_mappings={("报关单", "金额"): "总价"},
    )
    assert [item["reason"] for item in differs] == ["existing_mapping_differs"]


# ============================================================================
# ⑦ D7：shadow 零写入；off 保持既有语义
# ============================================================================


def _resolution_env(client, auth) -> dict[str, str]:
    client.cookies.clear()
    client.cookies.set("docgraph_session", auth.session_token)
    return {"X-CSRF-Token": auth.csrf_token}


def test_shadow_ontology_resolution_is_409_with_zero_registry_writes(client, admin_auth) -> None:
    tenant_id = admin_auth.tenant_id
    with SessionLocal() as db:
        _doc_type(db, tenant_id, "shadow_target")
        cand = _candidate(db, tenant_id, "shadow alias")
        _write_setting(db, tenant_id, PARSER_MODE_KEY, "shadow")
        before = _registry_snapshot(db, tenant_id)
        db.commit()
        candidate_id = str(cand.id)

    headers = _resolution_env(client, admin_auth)
    response = client.post(
        f"/api/ontology-candidates/{candidate_id}/resolution",
        headers=headers,
        json={"action": "provide_term", "canonical": "shadow_target", "reason": "影子档不许写"},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["error"] == "ontology_write_disabled"
    assert response.json()["detail"]["mode"] == "shadow"

    with SessionLocal() as db:
        assert _registry_snapshot(db, tenant_id) == before
        row = db.execute(
            select(OntologyCandidate).where(OntologyCandidate.id == uuid.UUID(candidate_id))
        ).scalars().one()
        assert row.status == "escalated_collision"
        assert (
            db.execute(
                select(FindingResolution).where(FindingResolution.tenant_id == tenant_id)
            ).scalars().first()
            is None
        )

    # 只读面照常可读，并显式标注 shadow（前端据此禁用写操作）
    listed = client.get("/api/ontology-candidates", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["shadow"] is True and listed.json()["mode"] == "shadow"


def test_off_mode_keeps_e2_6_semantics_for_explicit_human_resolution(client, admin_auth) -> None:
    """Q9：``off`` 档**保持 E2.6 既有语义**（显式人工裁决仍可写）——不对称如实登记。"""

    tenant_id = admin_auth.tenant_id
    with SessionLocal() as db:
        _doc_type(db, tenant_id, "off_target")
        cand = _candidate(db, tenant_id, "off alias")
        _write_setting(db, tenant_id, PARSER_MODE_KEY, "off")
        db.commit()
        candidate_id = str(cand.id)

    headers = _resolution_env(client, admin_auth)
    response = client.post(
        f"/api/ontology-candidates/{candidate_id}/resolution",
        headers=headers,
        json={"action": "provide_term", "canonical": "off_target", "reason": "off 档人工仍可写"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["mode"] == "off" and response.json()["shadow"] is False
    with SessionLocal() as db:
        row = db.execute(
            select(DocumentType).where(
                DocumentType.tenant_id == tenant_id, DocumentType.name == "off_target"
            )
        ).scalars().one()
        assert "off alias" in list(row.aliases or [])


# ============================================================================
# 契约：allowed_actions / recommended_canonical / response_model / 503 reason
# ============================================================================


def test_judge_reports_promotion_skips_in_existing_key(db) -> None:
    """D6 记账：``review_judge`` 把跳过明细写进**既有键** ``bindings_dropped``（+ 原因分布）。"""

    from app.models import Document, Rule
    from app.services import review_judge as judge

    tenant = _tenant(db)
    _doc_type(db, tenant.id, "计划单")
    # 晋升只在 live 档发生（影子/关闭档**整段跳过**，不是"丢弃"）⇒ 本用例必须开 live
    _write_setting(db, tenant.id, PARSER_MODE_KEY, "on")
    for rule_field in ("金额", "总价"):
        for _ in range(3):
            fbs.record_bindings(
                db,
                tenant.id,
                "计划单",
                [{"rule_field": rule_field, "doc_key": "合计", "kind": "alias"}],
            )
    doc = Document(
        doc_type="计划单",
        file_name="e63.docx",
        extracted_fields={},
        ocr_text="",
        ocr_confidence=0.9,
    )
    rule = Rule(
        rule_set_id=None,
        rule_no=1,
        rule_text="alpha must not exceed beta",
        doc_type="计划单",
        check_category="信息准确性",
        enabled=True,
        priority=30,
        status="confirmed",
        structure=None,
        scope={"doc_types": ["计划单"]},
        intents=["信息准确性"],
    )
    db.flush()
    # 没有可判定意图 ⇒ 零 LLM 调用；但**沉淀段照常执行**（这正是要观测的那一段）
    report = judge.run_unified_judgement(db, tenant.id, [doc], [rule], [])
    db.flush()
    assert report.bindings_promoted == 0
    assert report.bindings_dropped == 2  # 两条竞争行都没落库 ⇒ 不再静默
    assert report.bindings_dropped_reasons == {"conflict_group": 2}
    assert report.as_dict()["bindings_dropped_reasons"] == {"conflict_group": 2}


def test_contract_allowed_actions_and_recommended_canonical(client, admin_auth) -> None:
    tenant_id = admin_auth.tenant_id
    with SessionLocal() as db:
        escalated = _candidate(
            db,
            tenant_id,
            "contract_escalated",
            recall_candidates=[
                {"kind": "merge_into", "canonical": "low_score", "score": 0.61},
                {"kind": "merge_into", "canonical": "best_score", "score": 0.93},
                {"kind": "new"},
            ],
        )
        observed = _candidate(db, tenant_id, "contract_observed", status="observed")
        provisional = _candidate(db, tenant_id, "contract_provisional", status="provisional_active")
        merged = _candidate(
            db, tenant_id, "contract_merged", status="merged", matched_canonical="contract_canon"
        )
        tombstoned = _candidate(
            db, tenant_id, "contract_tombstone", status="rejected_tombstone"
        )
        db.commit()
        ids = {
            "escalated": str(escalated.id),
            "observed": str(observed.id),
            "provisional": str(provisional.id),
            "merged": str(merged.id),
            "tombstone": str(tombstoned.id),
        }

    headers = _resolution_env(client, admin_auth)
    body = client.get("/api/ontology-candidates?limit=50", headers=headers).json()
    by_id = {item["id"]: item for item in body["candidates"]}
    assert by_id[ids["escalated"]]["allowed_actions"] == [
        "provide_term",
        "new_provisional",
        "reject",
        "request_sample",
    ]
    assert by_id[ids["observed"]]["allowed_actions"] == [
        "provide_term",
        "new_provisional",
        "reject",
        "request_sample",
    ]
    assert by_id[ids["provisional"]]["allowed_actions"] == [
        "provide_term",
        "reject",
        "request_sample",
    ]
    # 已裁决的候选出口是 ``undo``（需求 ⑦ 的退出路径；服务端算，前端不自选）
    assert by_id[ids["merged"]]["allowed_actions"] == ["undo"]
    assert by_id[ids["tombstone"]]["allowed_actions"] == ["undo"]
    # recommended_canonical 由服务端按召回分取 top1（**不是**清单第一条）
    assert by_id[ids["escalated"]]["recommended_canonical"] == "best_score"
    assert by_id[ids["observed"]]["recommended_canonical"] is None  # 没有候选 ⇒ null，不编造
    assert body["mode"] == "off" and body["shadow"] is False


def test_contract_revalidate_has_response_model_and_503_reason(client, admin_auth) -> None:
    from app.main import app

    schema = app.openapi()
    revalidate = schema["paths"]["/api/exceptions/inbox/{work_item_id}/revalidate"]["post"]
    ok = revalidate["responses"]["200"]["content"]["application/json"]["schema"]
    accepted = revalidate["responses"]["202"]["content"]["application/json"]["schema"]
    assert ok["$ref"].endswith("/InboxRevalidateResponse")
    assert accepted["$ref"].endswith("/InboxRevalidateResponse")
    assert "InboxRevalidateResponse" in schema["components"]["schemas"]

    tenant_id = admin_auth.tenant_id
    with SessionLocal() as db:
        _write_setting(db, tenant_id, INBOX_MODE_KEY, "off")
        db.commit()
        expected_reason = inbox.inbox_mode_reason(db, tenant_id)
    headers = _resolution_env(client, admin_auth)
    off = client.get("/api/exceptions/inbox", headers=headers)
    assert off.status_code == 503, off.text
    detail = off.json()["detail"]
    assert detail["error"] == "inbox_disabled"
    assert detail["reason"] == expected_reason and detail["reason"]


def test_contract_actions_closed_set_matches_service(db) -> None:
    """五个动作都能被服务接受（未知动作仍 422/409 级联拒绝）。"""

    tenant = _tenant(db)
    actions = set(onto.ONTOLOGY_RESOLUTION_ACTIONS)
    assert actions == {"undo", "provide_term", "new_provisional", "reject", "request_sample"}
    assert set(inbox.ONTOLOGY_ACTIONS) <= actions
    assert set(inbox.FIELD_BINDING_ACTIONS) <= actions
    # E7.4 登记同步（**不是放宽**）：`WRITE_CHANNEL_PENDING_SOURCES` 常量已按 Q6 裁决
    # **删除**（⑧ 有真生产者 + 真写通道 `retire`）。原来的两条断言钉的是"谁还挂着"，
    # 现在钉的是"挂起表这个概念已经不存在，且 ⑧ 的动作闭集就是 retire"。
    assert not hasattr(inbox, "WRITE_CHANNEL_PENDING_SOURCES")
    assert inbox.KNOWLEDGE_PROMOTION_ACTIONS == ("retire",)

    from app.services.rule_lifecycle_service import LifecycleValidationError

    cand = _candidate(db, tenant.id, "closed_set_ref")
    db.flush()
    with pytest.raises(LifecycleValidationError) as excinfo:
        onto.apply_resolution(db, tenant_id=tenant.id, ontology_row=cand, action="merge_now", reason="x")
    assert excinfo.value.code == "ontology_resolution_action_unknown"
    db.rollback()


# ============================================================================
# 独立脚本入口
# ============================================================================


def _discover(namespace: Mapping[str, Any]) -> list[Callable[..., None]]:
    return [
        value
        for name, value in sorted(namespace.items())
        if name.startswith("test_") and callable(value)
    ]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not os.environ.get("TEST_DATABASE_URL", "").endswith("_test"):
        print(
            "[db-safety] 独立脚本入口必须先导出以 _test 结尾的 TEST_DATABASE_URL",
            file=sys.stderr,
        )
        return EXIT_CODE_UNSAFE_DATABASE
    require_test_database(engine)
    print(
        f"[db-safety] 本文件 {len(_discover(globals()))} 个用例依赖 pytest 夹具"
        "（client / admin_auth / db），请用 pytest 运行；独立脚本入口不假装通过",
        file=sys.stderr,
    )
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
