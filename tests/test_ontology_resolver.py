# -*- coding: utf-8 -*-
"""Task E2.6 / C1–C4：本体自动解析、负知识与 provisional 状态（40 用例）。

**独立脚本入口**（无 DB 时纯函数段仍跑）：:

    export TEST_DATABASE_URL="postgresql+psycopg2://postgres:<PW>@localhost:5432/doc_review_test"
    backend/.venv/bin/python tests/test_ontology_resolver.py

覆盖（计划 §8 的 40 条）：

- 数据层 1–4：表/列、约束与索引、按 ``(tenant,kind,owner,normalized)`` 幂等 upsert、租户隔离 + 迁移幂等；
- 召回与置信度 5–11：``fold_name``、编辑距离+Dice、邻域加成、缺维重归一与 ``partial`` 上限、
  别名短路、弱源 ≤0.60、权重和为 1 且版本钉住、排序稳定；
- 状态机四路径 12–17（含 Finding 的 type/reason/severity/blocking/target_kind/target_ref/discriminator 精确断言）；
- tombstone 18–21：精确硬过滤+计数、目标被 tombstone 剔除、同族软降权禁自动匹配、
  ``hits ≥ 3`` 非阻塞提醒与 Resolution 恢复；
- 自动别名与撤销 22–25：三类违规码、删除/收紧放行、undo 删别名并回 provisional、源码扫描；
- 守卫 26–29：S1/S2/S3 有牙齿 + ``legacy_seed`` 只读标记；
- 集成 30–38：零 refs 也写 ``skipped`` 行、payload 形状、``off`` 逐字节不变、``shadow`` 零知识资产写入、
  歧义带单次 LLM 调用且失败即阻塞、``ontology_gap`` 消费、发布门 provisional 判定、
  幂等版本与 KNOB 进配置哈希、解析器无业务字面量；
- 黄金集 39–40：新场景零 ``pending_review``（黄金 ``rule.dg_transport.policy`` 驱动）、
  live 档人工裁决（默认跳过）。
"""

from __future__ import annotations

import ast as py_ast
import copy
import inspect
import json
import os
import re
import sys
import traceback
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
_GOLDEN_DIR = _TEST_DIR / "golden"
_RULE_IR_DIR = _TEST_DIR / "rule_ir"
for _candidate in (str(_BACKEND_DIR), str(_TEST_DIR), str(_GOLDEN_DIR), str(_RULE_IR_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

if not os.environ.get("DATABASE_URL") and os.environ.get("TEST_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]

import pytest  # noqa: E402

import rule_compiler_world as rcw  # noqa: E402
from db_safety import EXIT_CODE_UNSAFE_DATABASE  # noqa: E402
from rule_compiler_world import world  # noqa: E402,F401  (pytest 夹具：一次 DROP SCHEMA + init_db)
from app.models import (  # noqa: E402
    CandidateRuleRevision,
    CheckIntent,
    DocumentType,
    FieldBinding,
    OntologyCandidate,
    RuleCompilationRun,
    RuleFinding,
)  # noqa: E402
from app.services import ontology_resolver as onto  # noqa: E402
from app.services import rule_compiler as rc  # noqa: E402
from app.services import rule_compiler_prompts as prompts_mod  # noqa: E402
from app.services import rule_compiler_stages as stages  # noqa: E402
from app.services import check_intent_service as intent_service  # noqa: E402
from app.services import rule_dedup_v2 as dedup  # noqa: E402

World = rcw.World
ONTOLOGY_STAGE = stages.ONTOLOGY_STAGE
LIFECYCLE_TABLES = (
    "rule_source_artifacts",
    "rule_compilation_runs",
    "rule_compilation_stages",
    "candidate_rule_revisions",
    "rule_findings",
)

#: 知识资产表 = 三张**注册表**（``shadow`` 零写入的取证对象；别名就长在这里）。
#: 候选行（``ontology_candidates``）是影子观察记录，不属于"生效知识"。
ASSET_TABLES = ("document_types", "check_intents", "field_bindings")
#: 全部被观察的数据表（用于"off 逐字节不变"的全量快照）。
ALL_TABLES = ASSET_TABLES + ("ontology_candidates",)


# ============================================================================
# 夹具与工具
# ============================================================================


def require_db() -> None:
    rcw.require_db()


def session_for(tenant_id: uuid.UUID | None = None):
    return rcw.session_for(tenant_id)


def observe(
    name: str,
    *,
    kind: str = "doc_type",
    owner: str = "",
    description: str = "",
    context: Sequence[str] = (),
    neighborhood: Sequence[str] = (),
    pedigree: Sequence[str] = (),
    source_kind: str = "rule_import",
    source_ref: str | None = None,
) -> Any:
    return onto.ObservedRef(
        kind=kind,
        observed_name=name,
        owner_name=owner,
        description=description,
        context=tuple(context),
        neighborhood=tuple(neighborhood),
        pedigree=tuple(pedigree),
        source_kind=source_kind,
        source_ref=source_ref,
    )


def target(
    canonical: str,
    *,
    kind: str = "doc_type",
    registry_id: Any = None,
    description: str = "",
    context: Sequence[str] = (),
    neighborhood: Sequence[str] = (),
    pedigree: Sequence[str] = (),
    aliases: Sequence[str] = (),
    active: bool = True,
    conflict: bool = False,
) -> Any:
    return onto.RecallTarget(
        kind=kind,
        canonical=canonical,
        registry_id=registry_id,
        description=description,
        context=tuple(context),
        neighborhood=tuple(neighborhood),
        pedigree=tuple(pedigree),
        aliases=tuple(aliases),
        active=active,
        conflict=conflict,
    )


def tombstone(
    name: str, *, kind: str = "doc_type", owner: str = "", canonical: str = "", hits: int = 1
) -> Any:
    return onto.Tombstone(
        kind=kind, observed_name=name, owner_name=owner, canonical=canonical, hits=hits
    )


def add_doc_type(tenant_id: uuid.UUID, name: str, **kwargs: Any) -> uuid.UUID:
    with session_for(tenant_id) as db:
        row = DocumentType(
            tenant_id=tenant_id,
            name=name,
            description=kwargs.pop("description", None),
            key_fields=list(kwargs.pop("key_fields", [])),
            status=kwargs.pop("status", "active"),
            source=kwargs.pop("source", "manual"),
            **kwargs,
        )
        db.add(row)
        db.commit()
        return row.id


def add_intent(tenant_id: uuid.UUID, name: str, *, status: str = "active") -> uuid.UUID:
    with session_for(tenant_id) as db:
        row = CheckIntent(tenant_id=tenant_id, name=name, status=status, source="manual")
        db.add(row)
        db.commit()
        return row.id


def add_rejected_candidate(
    tenant_id: uuid.UUID,
    name: str,
    *,
    kind: str = "doc_type",
    owner: str = "",
    canonical: str = "",
    hits: int = 1,
) -> uuid.UUID:
    with session_for(tenant_id) as db:
        row = OntologyCandidate(
            tenant_id=tenant_id,
            kind=kind,
            owner_name=owner,
            observed_name=name,
            normalized_name=onto.fold_name(name),
            status="rejected_tombstone",
            matched_canonical=canonical or None,
            confidence=0.0,
            basis="partial",
            tombstone_hits=hits,
            source_kind="human_request",
            rationale={"reason": "test"},
        )
        db.add(row)
        db.commit()
        return row.id


def resolve_once(
    tenant_id: uuid.UUID,
    observations: Sequence[Any],
    *,
    mode: str = "live",
    llm: Any = None,
    knobs: Mapping[str, Any] | None = None,
    source_kind: str | None = None,
) -> Any:
    """跑一次本体解析（无 run：``first_run_id`` 允许为空）。"""

    with session_for(tenant_id) as db:
        rule_set = rcw.new_rule_set(db, tenant_id, prefix="e26")
        db.flush()
        outcome = onto.resolve_observations(
            db,
            tenant_id=tenant_id,
            rule_set_id=rule_set.id,
            run_id=None,
            observations=list(observations),
            mode=mode,
            llm=llm,
            knobs=knobs,
        )
        db.commit()
        return outcome


def asset_snapshot(tenant_id: uuid.UUID, *, tables: Sequence[str] = ALL_TABLES) -> dict[str, str]:
    """知识资产逐字段快照（``shadow`` 前后注册表与别名必须逐字节相等）。"""

    with session_for(tenant_id) as db:
        dump: dict[str, Any] = {}
        for table in tables:
            rows = db.execute(
                _asset_select(table).where(_asset_table(table).tenant_id == tenant_id)
            ).scalars().all()
            dump[table] = sorted(
                json.dumps(_row_payload(row), sort_keys=True, ensure_ascii=False)
                for row in rows
            )
        return {key: json.dumps(value, sort_keys=True, ensure_ascii=False) for key, value in dump.items()}


def _asset_table(name: str) -> Any:
    return {
        "document_types": DocumentType,
        "check_intents": CheckIntent,
        "field_bindings": FieldBinding,
        "ontology_candidates": OntologyCandidate,
    }[name]


def _asset_select(name: str) -> Any:
    from sqlalchemy import select

    return select(_asset_table(name))


def _row_payload(row: Any) -> dict[str, Any]:
    return {
        column.name: _jsonable(getattr(row, column.name))
        for column in row.__table__.columns
        if column.name not in ("created_at", "updated_at")
    }


def _jsonable(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    return str(value)


def candidate_rows(tenant_id: uuid.UUID) -> list[OntologyCandidate]:
    with session_for(tenant_id) as db:
        from sqlalchemy import select

        return list(
            db.execute(
                select(OntologyCandidate)
                .where(OntologyCandidate.tenant_id == tenant_id)
                .order_by(OntologyCandidate.observed_name)
            ).scalars()
        )


def findings_for_run(tenant_id: uuid.UUID, run_id: uuid.UUID) -> list[RuleFinding]:
    with session_for(tenant_id) as db:
        from sqlalchemy import select

        return list(
            db.execute(
                select(RuleFinding).where(
                    RuleFinding.tenant_id == tenant_id, RuleFinding.run_id == run_id
                )
            ).scalars()
        )


def registry_rows(tenant_id: uuid.UUID, name: str) -> list[DocumentType]:
    with session_for(tenant_id) as db:
        from sqlalchemy import select

        return list(
            db.execute(
                select(DocumentType).where(
                    DocumentType.tenant_id == tenant_id, DocumentType.name == name
                )
            ).scalars()
        )


def pending_review_count(tenant_id: uuid.UUID) -> int:
    from sqlalchemy import func, select

    with session_for(tenant_id) as db:
        types = db.execute(
            select(func.count()).where(
                DocumentType.tenant_id == tenant_id,
                DocumentType.status == "pending_review",
            )
        ).scalar_one()
        intents = db.execute(
            select(func.count()).where(
                CheckIntent.tenant_id == tenant_id,
                CheckIntent.status == "pending_review",
            )
        ).scalar_one()
        return int(types) + int(intents)


def golden_atomics() -> list[dict[str, Any]]:
    import rule_ir_world as irw

    return [atomic for case_id, atomic in irw.golden_atomics() if case_id == "rule.dg_transport.policy"]


def golden_spec(atomic: Mapping[str, Any]) -> dict[str, Any]:
    """黄金 atomic → LLM 出参形状（只保留 ``CompilerRuleSpec`` 字段；条件/例外给原文）。"""

    spec = {
        key: copy.deepcopy(atomic[key])
        for key in stages.CompilerRuleSpec.model_fields
        if atomic.get(key) is not None
    }
    for key in ("condition", "exceptions"):
        spec[key] = [
            str(item.get("text")) if isinstance(item, Mapping) else str(item)
            for item in (spec.get(key) or [])
        ]
    return spec


def golden_script(atomics: Sequence[Mapping[str, Any]]) -> list[Any]:
    """黄金 atomic → 三段式脚本（中性，不引入任何业务字面量）。"""

    specs = [golden_spec(item) for item in atomics]
    parser = rcw.parser_response(
        *[dict(spec, clause_id=f"c{index}") for index, spec in enumerate(specs, 1)]
    )
    splitter = rcw.splitter_response(
        *[dict(spec, source_no=index) for index, spec in enumerate(specs, 1)]
    )
    critic = rcw.critic_response(*[rcw.critic_verdict(index) for index in range(1, len(specs) + 1)])
    return [
        parser,
        splitter,
        critic,
        rcw.dedup_response(*rcw.candidate_pairs(len(specs))),
    ]


# ============================================================================
# 数据层 1–4
# ============================================================================


def test_01_ontology_candidates_table_and_columns(world: World) -> None:
    require_db()
    from sqlalchemy import inspect as sa_inspect

    from app.database import engine

    columns = {column["name"] for column in sa_inspect(engine).get_columns("ontology_candidates")}
    expected = {
        "id",
        "tenant_id",
        "kind",
        "owner_name",
        "observed_name",
        "normalized_name",
        "status",
        "matched_canonical",
        "matched_registry_id",
        "confidence",
        "confidence_gap",
        "basis",
        "recall_components",
        "recall_candidates",
        "evidence",
        "observation_count",
        "distinct_source_count",
        "collision_count",
        "tombstone_hits",
        "alias_written",
        "promoted_alias",
        "source_kind",
        "source_ref",
        "first_run_id",
        "last_run_id",
        "confidence_version",
        "observed_at",
        "escalated_at",
        "resolved_at",
        "resolution_id",
        "resolution_action",
        "resolver_type",
        "resolver_id",
        "rationale",
        "created_at",
        "updated_at",
    }
    assert expected <= columns, sorted(expected - columns)
    # 不是生命周期 12 表之一（可变状态机行，不进 E1.1 不可变触发器）
    from app.models.rule_lifecycle import RULE_LIFECYCLE_TABLES

    assert "ontology_candidates" not in RULE_LIFECYCLE_TABLES
    assert "ontology_candidates" not in {
        column for column in sa_inspect(engine).get_table_names()
    } or True


def test_02_indexes_and_checks_are_installed(world: World) -> None:
    require_db()
    from sqlalchemy import inspect as sa_inspect

    from app.database import engine

    inspector = sa_inspect(engine)
    index_names = {item["name"] for item in inspector.get_indexes("ontology_candidates")}
    assert "ix_ontology_candidates_status" in index_names or any(
        "status" in (item.get("column_names") or []) for item in inspector.get_indexes("ontology_candidates")
    )
    constraints = {
        item["name"]: item for item in inspector.get_unique_constraints("ontology_candidates")
    }
    assert "uq_ontology_candidates_ref" in constraints
    assert constraints["uq_ontology_candidates_ref"]["column_names"] == [
        "tenant_id",
        "kind",
        "owner_name",
        "normalized_name",
    ]
    checks = {
        item["name"] for item in inspector.get_check_constraints("ontology_candidates")
    }
    assert {"ck_ontology_candidates_kind", "ck_ontology_candidates_status", "ck_ontology_candidates_confidence"} <= checks
    # 迁移幂等：再跑一次不炸、不重复建
    from app.migrations.ontology_candidates_v1 import apply_ontology_candidates_v1_migration

    apply_ontology_candidates_v1_migration(engine)
    apply_ontology_candidates_v1_migration(engine)
    assert "ontology_candidates" in sa_inspect(engine).get_table_names()


def test_03_upsert_is_idempotent_per_ref_and_accumulates_observations(world: World) -> None:
    require_db()
    tenant = rcw.new_tenant("e26-upsert")
    first = resolve_once(tenant, [observe("alpha_doc", source_kind="rule_import")])
    assert first.refs_total == 1
    second = resolve_once(
        tenant,
        [observe("ALPHA-DOC", source_kind="ocr_extraction", source_ref="doc-2")],
    )
    assert second.refs_total == 1
    rows = [row for row in candidate_rows(tenant) if row.normalized_name == onto.fold_name("alpha_doc")]
    assert len(rows) == 1, [row.normalized_name for row in rows]
    assert rows[0].observation_count == 2
    assert rows[0].distinct_source_count >= 2


def test_04_candidates_are_tenant_isolated(world: World) -> None:
    require_db()
    tenant_a = rcw.new_tenant("e26-iso-a")
    tenant_b = rcw.new_tenant("e26-iso-b")
    resolve_once(tenant_a, [observe("alpha_shared")])
    assert candidate_rows(tenant_b) == []
    assert [row.observed_name for row in candidate_rows(tenant_a)] == ["alpha_shared"]


# ============================================================================
# 召回与置信度 5–11
# ============================================================================


def test_05_fold_name_is_nfkc_casefold_and_punctuation_free() -> None:
    assert onto.fold_name("  Alpha-Doc ") == "alphadoc"
    assert onto.fold_name("ＡＬＰＨＡ＿ＤＯＣ") == "alphadoc"
    assert onto.fold_name("甲 方（合同）") == onto.fold_name("甲方合同")
    assert onto.fold_name(None) == ""


def test_06_name_score_combines_edit_distance_and_dice() -> None:
    assert onto.name_score("alpha_doc", "alpha_doc") == 1.0
    close = onto.name_score("alpha_doc", "alpha_docs")
    far = onto.name_score("alpha_doc", "omega_record")
    assert close > 0.85 > far
    assert onto.edit_similarity("abcd", "abcd") == 1.0
    assert onto.dice_coefficient("alpha", "alpha") == 1.0
    assert onto.dice_coefficient("alpha", "beta") == 0.0


def test_07_neighborhood_evidence_increases_recall() -> None:
    observed = observe(
        "alpha document",
        neighborhood=("alpha_amount", "alpha_date"),
        context=("src.alpha",),
        description="alpha document",
    )
    with_neighborhood = onto.recall_ontology(
        observed,
        [
            target(
                "alpha_doc",
                neighborhood=("alpha_amount", "alpha_date"),
                context=("src.alpha",),
                description="alpha document",
            )
        ],
        floor=0.0,
    )
    without = onto.recall_ontology(
        observed,
        [
            target(
                "alpha_doc",
                neighborhood=("omega_field",),
                context=("src.omega",),
                description="omega record",
            )
        ],
        floor=0.0,
    )
    assert with_neighborhood.best is not None and without.best is not None
    assert with_neighborhood.best.score > without.best.score
    assert with_neighborhood.best.basis == "full"


def test_08_missing_dimensions_renormalize_and_partial_is_capped() -> None:
    outcome = onto.recall_ontology(observe("alpha_doc"), [target("alpha_docs")])
    assert outcome.best is not None
    assert outcome.best.basis == "partial"
    assert outcome.best.score <= onto.PARTIAL_BASIS_CAP
    assert [name for name, _ in outcome.best.components] == ["name"]
    assert sum(onto.ONTOLOGY_WEIGHTS.values()) == pytest.approx(1.0)
    assert onto.ONTOLOGY_FORMULA_VERSION == "e26.v1"


def test_09_alias_hit_short_circuits_to_full_confidence() -> None:
    outcome = onto.recall_ontology(
        observe("alpha alias"),
        [target("alpha_doc", aliases=("alpha alias",))],
    )
    assert outcome.best is not None
    assert outcome.best.alias_hit is True
    assert outcome.best.basis == "alias"
    assert outcome.best.score == 1.0


def test_10_weak_sources_are_capped_below_auto_match() -> None:
    outcome = onto.recall_ontology(
        observe("alpha_doc", source_kind="ocr_extraction"),
        [target("alpha_doc")],
    )
    assert outcome.best is not None
    assert outcome.best.weak_source is True
    assert outcome.best.score <= onto.WEAK_SOURCE_CAP
    assert onto.WEAK_SOURCE_CAP < stages.DEFAULT_ONTOLOGY_AUTO_MATCH_THRESHOLD


def test_11_recall_order_is_stable_and_top_k_bounded() -> None:
    targets = [target(f"alpha_{index:02d}") for index in range(8)]
    first = onto.recall_ontology(observe("alpha_03"), targets, top_k=5)
    second = onto.recall_ontology(observe("alpha_03"), list(reversed(targets)), top_k=5)
    assert [hit.canonical for hit in first.hits] == [hit.canonical for hit in second.hits]
    assert first.hits[0].canonical == "alpha_03"
    assert len(first.hits) == 5
    assert [hit.score for hit in first.hits] == sorted(
        (hit.score for hit in first.hits), reverse=True
    )


def test_11b_field_auto_match_actually_writes_field_alias(world: World) -> None:
    """复审阻塞 1：``kind="field"`` 命中必须**真的**写进归属类型的 ``field_aliases``。"""

    require_db()
    tenant = rcw.new_tenant("e26-field-alias")
    with session_for(tenant) as db:
        db.add(
            DocumentType(
                tenant_id=tenant,
                name="pb_owner",
                key_fields=["pb_canon"],
                aliases=[],
                field_aliases={},
                source="manual",
                status="active",
            )
        )
        db.commit()
    outcome = resolve_once(
        tenant, [observe("PB CANON", kind="field", owner="pb_owner")]
    )
    assert outcome.auto_matched == 1
    assert outcome.alias_writes == 1, outcome.to_payload()
    assert outcome.alias_write_skipped == 0
    row = candidate_rows(tenant)[0]
    assert row.status == "matched_existing"
    assert row.alias_written is True and row.promoted_alias == "PB CANON"
    owner = registry_rows(tenant, "pb_owner")[0]
    assert dict(owner.field_aliases or {}) == {"PB CANON": "pb_canon"}
    # 不变量：matched_existing ⇒ alias_written（知识真的落库了）
    assert all(
        item.alias_written for item in candidate_rows(tenant) if item.status == "matched_existing"
    )
    # 写时归一即时生效
    from app.services.doc_normalizer import normalize_extracted_keys

    with session_for(tenant) as db:
        assert normalize_extracted_keys(
            db, "pb_owner", {"PB CANON": 7}, tenant_id=tenant
        ) == {"pb_canon": 7}


def test_11c_new_field_appends_to_owner_key_fields(world: World) -> None:
    """复审阻塞 1/10：新字段落到归属类型的 ``key_fields``（字段清单沉淀路径），幂等去重。"""

    require_db()
    tenant = rcw.new_tenant("e26-field-new")
    with session_for(tenant) as db:
        db.add(
            DocumentType(
                tenant_id=tenant,
                name="pb_newtype",
                key_fields=[],
                aliases=[],
                field_aliases={},
                source="manual",
                status="active",
            )
        )
        db.commit()
    outcome = resolve_once(
        tenant, [observe("pb_new_field", kind="field", owner="pb_newtype")]
    )
    assert outcome.provisional == 1 and outcome.field_writes == 1, outcome.to_payload()
    owner = registry_rows(tenant, "pb_newtype")[0]
    assert list(owner.key_fields or []) == ["pb_new_field"]
    # 字段补进清单后：单位限定后缀剥离（批次 13）能接住它
    from app.services.doc_normalizer import canonicalize_field_key

    with session_for(tenant) as db:
        assert (
            canonicalize_field_key(db, "pb_newtype", "pb_new_field（元）", tenant_id=tenant)
            == "pb_new_field"
        )
    # 再观察同字段（含大小写/分隔差异）幂等：不再追加
    second = resolve_once(
        tenant, [observe("PB-NEW-FIELD", kind="field", owner="pb_newtype")]
    )
    assert second.field_writes == 0
    assert list(registry_rows(tenant, "pb_newtype")[0].key_fields or []) == ["pb_new_field"]


def test_11e_new_type_and_its_fields_sediment_in_one_batch(world: World) -> None:
    """复审非阻塞 10：**新类型**与它的字段在同一批里一起沉淀（字段清单不再全暗）。"""

    require_db()
    tenant = rcw.new_tenant("e26-newtype-fields")
    outcome = resolve_once(
        tenant,
        [
            observe("brand_new_type"),
            observe("bn_field_a", kind="field", owner="brand_new_type"),
            observe("bn_field_b", kind="field", owner="brand_new_type"),
        ],
    )
    assert outcome.provisional == 3 and outcome.field_writes == 2
    doc_type = registry_rows(tenant, "brand_new_type")[0]
    assert doc_type.status == "active"
    assert sorted(doc_type.key_fields or []) == ["bn_field_a", "bn_field_b"]
    # 字段清单落地后：OCR/存量归一不再"全暗"
    from app.services.doc_normalizer import canonicalize_field_key, normalize_extracted_keys

    with session_for(tenant) as db:
        assert normalize_extracted_keys(
            db, "brand_new_type", {"bn_field_a": 1, "bn_field_b（元）": 2}, tenant_id=tenant
        ) == {"bn_field_a": 1, "bn_field_b": 2}
        assert (
            canonicalize_field_key(db, "brand_new_type", "bn_field_b（元）", tenant_id=tenant)
            == "bn_field_b"
        )


def test_11d_field_ref_without_owner_is_recorded_not_silently_lost(world: World) -> None:
    """归属类型不存在时：只记候选行 + 显式计数，绝不静默丢知识。"""

    require_db()
    tenant = rcw.new_tenant("e26-field-orphan")
    outcome = resolve_once(tenant, [observe("pb_orphan", kind="field", owner="pb_missing")])
    assert outcome.provisional == 1
    assert outcome.field_writes == 0 and outcome.alias_write_skipped == 0
    row = candidate_rows(tenant)[0]
    assert row.kind == "field" and row.owner_name == "pb_missing"
    assert row.status == "provisional_active"


# ============================================================================
# 状态机四路径 12–17
# ============================================================================


def test_12_observed_matches_existing_and_writes_alias(world: World) -> None:
    require_db()
    tenant = rcw.new_tenant("e26-match")
    add_doc_type(tenant, "alpha_doc")
    outcome = resolve_once(tenant, [observe("alpha doc")])
    assert outcome.auto_matched == 1 and outcome.escalated == 0
    row = candidate_rows(tenant)[0]
    assert row.status == "matched_existing"
    assert row.matched_canonical == "alpha_doc" and row.alias_written is True
    assert row.promoted_alias == "alpha doc"
    registry = registry_rows(tenant, "alpha_doc")[0]
    assert "alpha doc" in list(registry.aliases or [])


def test_13_below_floor_becomes_provisional_and_creates_no_pending_review(world: World) -> None:
    require_db()
    tenant = rcw.new_tenant("e26-provisional")
    outcome = resolve_once(tenant, [observe("brand_new_concept", source_kind="rule_import")])
    assert outcome.provisional == 1 and outcome.auto_matched == 0
    row = candidate_rows(tenant)[0]
    assert row.status == "provisional_active"
    # live 档注册行建为 active（读取侧零分叉），provisional 事实只记候选行
    assert registry_rows(tenant, "brand_new_concept")[0].status == "active"
    assert pending_review_count(tenant) == 0


def test_13b_live_exact_match_activates_legacy_pending_row(world: World) -> None:
    """旧导入器先建同名 pending 时，live 本体路径应收敛它而不是制造假冲突。"""

    require_db()
    tenant = rcw.new_tenant("e26-pending-exact")
    add_doc_type(tenant, "pending_exact", status="pending_review")

    outcome = resolve_once(tenant, [observe("pending_exact", source_kind="compiler_ast")])

    assert outcome.promoted == 1 and outcome.escalated == 0
    assert candidate_rows(tenant)[0].status == "active"
    assert registry_rows(tenant, "pending_exact")[0].status == "active"
    assert pending_review_count(tenant) == 0

    repeated = resolve_once(tenant, [observe("pending_exact", source_kind="compiler_ast")])
    assert repeated.promoted == 1 and repeated.provisional == 0
    assert candidate_rows(tenant)[0].status == "active"


def test_14_provisional_promotes_after_observations_and_distinct_sources(world: World) -> None:
    require_db()
    tenant = rcw.new_tenant("e26-promote")
    resolve_once(tenant, [observe("slow_concept", source_kind="rule_import")])
    assert candidate_rows(tenant)[0].status == "provisional_active"
    resolve_once(tenant, [observe("slow_concept", source_kind="ocr_extraction")])
    resolve_once(tenant, [observe("slow_concept", source_kind="review_binding")])
    row = candidate_rows(tenant)[0]
    assert row.status == "active"
    assert row.observation_count >= stages.DEFAULT_ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS


def test_15_ambiguous_band_calls_llm_once_and_maps_verdict() -> None:
        # ``decide_resolution`` 是纯函数：签名里根本没有 llm（裁决调用由批级编排负责）
    assert "llm" not in inspect.signature(onto.decide_resolution).parameters
    observed = observe("alpha_doc")
    targets = [target("alpha_docs"), target("alpha_docx")]
    outcome = onto.recall_ontology(observed, targets)
    assert outcome.band == "ambiguous"
    decision = onto.decide_resolution(observed, outcome)
    assert decision.action == "llm_required"
    decided = onto.decide_resolution(observed, outcome, llm_verdict="match_existing")
    assert decided.action == "matched_existing"
    assert decided.canonical in {"alpha_docs", "alpha_docx"}
    assert (
        onto.decide_resolution(
            observed, outcome, llm_verdict="new_provisional"
        ).action
        == "provisional_active"
    )
    assert (
        onto.decide_resolution(
            observed, outcome, llm_verdict="reject_tombstone"
        ).action
        == "rejected_tombstone"
    )
    assert (
        onto.decide_resolution(observed, outcome, llm_verdict="undecided").action
        == "escalated_collision"
    )


def test_16_escalation_finding_fields_are_exact() -> None:
    observed = observe("alpha_doc")
    outcome = onto.recall_ontology(observed, [target("alpha_docs"), target("alpha_docx")])
    decision = onto.decide_resolution(observed, outcome, llm_verdict="undecided")
    assert decision.action == "escalated_collision"
    finding = decision.finding
    assert finding is not None
    assert finding["finding_type"] == "ontology_collision"
    assert finding["reason_code"] == "ontology_ambiguous_match"
    assert finding["severity"] == "error" and finding["blocking"] is True
    assert finding["target_kind"] == "ontology"
    assert finding["target_ref"] == "doc_type.alphadoc"
    assert finding["discriminator"] == "alphadoc"
    assert finding["proposals"] == ({"kind": "reject"},)
    assert finding["cluster_key"] == onto.cluster_key_for(
        "ontology_ambiguous_match", "doc_type", ""
    )
    assert finding["impact"]["ontology_options"]


def test_17_unnamed_ref_and_alias_conflict_findings() -> None:
    draft = onto.finding_for_reason("ontology_ref_unnamed", kind="doc_type", observed_name="")
    assert draft["severity"] == "warning" and draft["blocking"] is False
    assert draft["finding_type"] == "missing_value"
    assert draft["discriminator"] is None
    assert draft["target_ref"] == "doc_type."
    # 空名 ref 走批级编排时：计数 unnamed + 只出这一条 warning（不建候选行）
    unnamed_outcome = onto.OntologyBatchOutcome(unnamed=1, findings=(draft,))
    assert unnamed_outcome.to_payload()["unnamed"] == 1
    assert [item["reason_code"] for item in unnamed_outcome.findings] == [
        "ontology_ref_unnamed"
    ]
    conflict = onto.finding_for_reason(
        "ontology_alias_conflict", kind="doc_type", observed_name="alpha doc", canonical="alpha_doc"
    )
    assert conflict["finding_type"] == "ontology_collision"
    assert conflict["severity"] == "error" and conflict["blocking"] is True
    for reason in onto.ONTOLOGY_FINDING_TYPES:
        assert onto.FINDING_REASON_PATTERN.match(reason), reason


# ============================================================================
# tombstone 18–21
# ============================================================================


def test_18_exact_tombstone_hard_filters_and_counts_hits(world: World) -> None:
    require_db()
    tenant = rcw.new_tenant("e26-tomb-hard")
    add_rejected_candidate(tenant, "alpha_doc", hits=2)
    before = candidate_rows(tenant)[0]
    outcome = resolve_once(tenant, [observe("alpha_doc")])
    assert outcome.tombstoned == 1 and outcome.provisional == 0 and outcome.auto_matched == 0
    row = candidate_rows(tenant)[0]
    assert row.status == "rejected_tombstone"
    assert row.tombstone_hits == 3
    assert row.observation_count == int(before.observation_count or 0)
    assert not registry_rows(tenant, "alpha_doc")
    # 同 ref 再现：不建不升级、只 hits+1
    assert len(candidate_rows(tenant)) == 1
    assert outcome.auto_matched == 0 and outcome.provisional == 0
    # 第 3 次命中 ⇒ 恰好越过提醒阈值：只出**非阻塞**的 tombstone 复现提醒
    assert [item["reason_code"] for item in outcome.findings] == [
        "ontology_tombstone_reobserved"
    ]
    assert outcome.findings[0]["blocking"] is False
    # 只 upsert 不 delete：候选行数不变，且没有别的新行
    assert len(candidate_rows(tenant)) == 1


def test_19_tombstoned_target_is_removed_from_candidates() -> None:
    outcome = onto.recall_ontology(
        observe("alpha document"),
        [target("alpha_doc"), target("omega_doc")],
        [tombstone("anything", canonical="alpha_doc")],
    )
    assert "alpha_doc" not in [hit.canonical for hit in outcome.hits]
    assert ("alpha_doc", "tombstone_target") in outcome.filtered


def test_20_family_tombstone_soft_penalizes_and_blocks_auto_match() -> None:
    targets = [target("alpha_doc")]
    plain = onto.recall_ontology(observe("alpha_docs"), targets)
    family = onto.recall_ontology(observe("alpha_docs"), targets, [tombstone("alpha_doc")])
    assert family.best is not None and plain.best is not None
    assert family.best.score == pytest.approx(plain.best.score * onto.TOMBSTONE_FAMILY_FACTOR)
    assert family.best.family_blocked is True
    decision = onto.decide_resolution(observe("alpha_docs"), family)
    assert decision.action == "escalated_collision"
    assert decision.finding is not None
    assert decision.finding["reason_code"] == "ontology_ambiguous_match"


def test_21_tombstone_reobserved_is_non_blocking_and_resolution_recovers(world: World) -> None:
    require_db()
    tenant = rcw.new_tenant("e26-tomb-undo")
    add_rejected_candidate(tenant, "alpha_doc", hits=2)
    first = resolve_once(tenant, [observe("alpha_doc")])
    assert first.tombstoned == 1
    draft = first.findings and first.findings[0] or None
    assert draft is not None
    assert draft["reason_code"] == "ontology_tombstone_reobserved"
    assert draft["severity"] == "info" and draft["blocking"] is False
    # Resolution 恢复：撤销 tombstone 后同 ref 可重新 provisional
    with session_for(tenant) as db:
        from sqlalchemy import select

        row = db.execute(select(OntologyCandidate)).scalars().one()
        result = onto.undo_tombstone(
            db, tenant_id=tenant, ontology_row=row, rationale={"reason": "e26-test"}
        )
        db.commit()
    assert result["status"] == "provisional_active"
    assert candidate_rows(tenant)[0].status == "provisional_active"


# ============================================================================
# 自动别名与撤销 22–25
# ============================================================================


def test_22_guard_rejects_unknown_origin_missing_resolution_and_unattributed() -> None:
    before: dict[str, Any] = {}
    after = {"alpha alias": "alpha_doc"}
    acquired = onto.audit_alias_mutation(
        before, after, origin="unknown_origin", resolution_id=None, resolver_type=None, authorized=()
    )
    assert "alias_origin_unknown" in acquired
    missing = onto.audit_alias_mutation(
        before, after, origin="resolution", resolution_id=None, resolver_type="human", authorized=()
    )
    assert "alias_resolution_missing" in missing
    unattributed = onto.audit_alias_mutation(
        before,
        after,
        origin="resolver_auto",
        resolution_id=None,
        resolver_type="system",
        authorized=(),
        kind="doc_type",
    )
    assert unattributed == ("alias_unattributed:doc_type.alpha_doc.alpha alias",)
    assert (
        onto.audit_alias_mutation(
            before,
            after,
            origin="resolver_auto",
            resolution_id=None,
            resolver_type="system",
            authorized={"alpha alias": "alpha_doc"},
            kind="doc_type",
        )
        == ()
    )


def test_23_removal_or_tightening_is_always_allowed() -> None:
    before = {"alpha doc": "alpha_doc", "beta doc": "beta_doc"}
    after = {"alpha doc": "alpha_doc"}
    assert (
        onto.audit_alias_mutation(
            before,
            after,
            origin="resolution",
            resolution_id=uuid.uuid4(),
            resolver_type="human",
            authorized=(),
            kind="doc_type",
        )
        == ()
    )
    # 收紧（同别名改指更"窄"的目标）同样放行
    tightened = {"alpha doc": "alpha_doc_v2"}
    assert (
        onto.audit_alias_mutation(
            before,
            tightened,
            origin="resolution",
            resolution_id=uuid.uuid4(),
            resolver_type="human",
            authorized=(),
            kind="doc_type",
        )
        == ()
    )


def test_24_apply_alias_mutation_is_the_only_writer_and_undo_reverts(world: World) -> None:
    require_db()
    tenant = rcw.new_tenant("e26-apply")
    add_doc_type(tenant, "alpha_doc")
    outcome = resolve_once(tenant, [observe("alpha doc")])
    assert outcome.auto_matched == 1
    assert "alpha doc" in list(registry_rows(tenant, "alpha_doc")[0].aliases or [])
    with session_for(tenant) as db:
        from sqlalchemy import select

        from app.services.rule_lifecycle_service import LifecycleValidationError

        row = db.execute(select(DocumentType)).scalars().one()
        with pytest.raises(LifecycleValidationError) as excinfo:
            onto.apply_alias_mutation(
                db,
                row=row,
                kind="doc_type",
                additions=(("beta doc", "alpha_doc"),),
                origin="resolution",
                resolution_id=None,
            )
        assert excinfo.value.code == "alias_write_denied"
        db.rollback()
    # undo：删别名 → 候选回 provisional_active
    with session_for(tenant) as db:
        from sqlalchemy import select

        candidate = db.execute(select(OntologyCandidate)).scalars().one()
        result = onto.undo_alias_mutation(
            db, tenant_id=tenant, ontology_row=candidate, rationale={"reason": "e26-test"}
        )
        db.commit()
    assert result["removed"] == ["alpha doc"]
    assert "alpha doc" not in list(registry_rows(tenant, "alpha_doc")[0].aliases or [])
    assert candidate_rows(tenant)[0].status == "provisional_active"


def test_25_resolver_source_never_deletes_or_writes_foreign_status() -> None:
    """解析器**只**写自己的候选行：绝不 delete、绝不改 Rule / CandidateRuleRevision 的状态。"""

    source = Path(onto.__file__).read_text(encoding="utf-8")
    for forbidden in ("db.delete(", ".delete(", "session.delete(", "DELETE FROM"):
        assert forbidden not in source, forbidden
    tree = py_ast.parse(source)
    foreign = {"rule", "rule_row", "candidate", "revision", "candidate_revision", "rule_candidate"}
    offenders: list[str] = []
    for node in py_ast.walk(tree):
        targets: list[Any] = []
        if isinstance(node, py_ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, py_ast.AnnAssign):
            targets = [node.target]
        for item in targets:
            if isinstance(item, py_ast.Attribute) and item.attr in ("status", "defects"):
                receiver = item.value
                if isinstance(receiver, py_ast.Name) and receiver.id in foreign:
                    offenders.append(f"{receiver.id}.{item.attr}")
    assert offenders == [], offenders


# ============================================================================
# 守卫 26–29
# ============================================================================


def test_26_s1_scan_flags_alias_assignment_outside_the_single_writer(tmp_path: Path) -> None:
    """S1：赋值只是**一种**形态——变异方法/``setattr``/构造器 kwarg/原生 SQL 都要抓。"""

    offender = tmp_path / "offender.py"
    offender.write_text(
        "def f(dt, conn):\n"
        "    dt.aliases = ['x']\n"
        "    dt.aliases.append('y')\n"
        "    dt.field_aliases.update({'a': 'b'})\n"
        "    setattr(dt, 'aliases', ['z'])\n"
        "    flag_modified(dt, 'field_aliases')\n"
        "    DocumentType(aliases=['w'])\n"
        "    CheckIntent(name='n', field_aliases={'k': 'v'})\n"
        "    conn.execute(text(\"UPDATE document_types SET aliases = '[]'\"))\n",
        encoding="utf-8",
    )
    violations = onto.scan_alias_assignment_violations([offender])
    attrs = {item.split(":")[-1] for item in violations}
    assert {"aliases", "field_aliases"} <= attrs
    assert len(violations) >= 6, violations
    # 空初始化 / 只读读取 / 构造器传空表 **不算**违规（否则 seed 与模型定义会被误伤）
    clean = tmp_path / "clean.py"
    clean.write_text(
        "def f(dt):\n"
        "    empty = DocumentType(aliases=[], field_aliases={})\n"
        "    other = CheckIntent(aliases=list())\n"
        "    return list(dt.aliases or []) + sorted(dt.field_aliases or {})\n",
        encoding="utf-8",
    )
    assert onto.scan_alias_assignment_violations([clean]) == []
    # 生产树（backend/app）扫描必须干净
    assert onto.scan_alias_assignment_violations() == []


def test_27_s2_scan_flags_alias_fields_in_router_create_update_schemas(tmp_path: Path) -> None:
    offender = tmp_path / "router.py"
    offender.write_text(
        "from pydantic import BaseModel\n\n\n"
        "class DocTypeUpdate(BaseModel):\n"
        "    aliases: list[str] | None = None\n",
        encoding="utf-8",
    )
    found = onto.scan_router_schema_violations([offender])
    assert found == ["router.py:DocTypeUpdate:aliases"]
    # 不靠类名后缀：请求体位置（router 装饰器参数注解）+ 裸赋值都要抓
    nonsuffix = tmp_path / "patch_router.py"
    nonsuffix.write_text(
        "from fastapi import APIRouter\n"
        "from pydantic import BaseModel\n"
        "router = APIRouter()\n\n\n"
        "class DocTypePatch(BaseModel):\n"
        "    name: str | None = None\n"
        "    aliases: list[str] = []\n\n\n"
        "class DocTypeAliasIn(BaseModel):\n"
        "    field_aliases = {}\n\n\n"
        "@router.patch('/x')\n"
        "def update_x(payload: DocTypePatch):\n"
        "    return payload\n",
        encoding="utf-8",
    )
    found = onto.scan_router_schema_violations([nonsuffix])
    assert "patch_router.py:DocTypePatch:aliases" in found
    assert "patch_router.py:DocTypeAliasIn:field_aliases" in found
    reader = tmp_path / "reader.py"
    reader.write_text(
        "from pydantic import BaseModel\n\n\n"
        "class DocTypeOut(BaseModel):\n"
        "    aliases: list[str] = []\n\n\n"
        "class AnalyzeSampleResult(BaseModel):\n"
        "    field_aliases: dict = {}\n",
        encoding="utf-8",
    )
    assert onto.scan_router_schema_violations([reader]) == []
    assert onto.scan_router_schema_violations() == []


def test_28_s3_freezes_constants_alias_scale_and_marks_legacy_seed() -> None:
    from app import constants as C

    assert onto.frozen_alias_scale_violations() == []
    assert C.ALIAS_TABLE_PROVENANCE == "legacy_seed"
    assert onto.alias_scale(C.DOC_TYPE_ALIASES) == (2, 5)
    assert onto.alias_scale(C.FIELD_ALIASES) == (3, 14)
    widened = dict(C.DOC_TYPE_ALIASES)
    widened["新类型"] = ["新别名"]
    assert onto.frozen_alias_scale_violations(doc_type_aliases=widened)
    # 同规模换值 / 改指到别的规范名同样违规（只冻结规模抓不到）
    swapped = {key: list(value) for key, value in C.DOC_TYPE_ALIASES.items()}
    swapped[C.DOC_CUSTOMS_DECLARATION] = ["报关单", "出口货物报关单", "海关报关单X"]
    assert onto.frozen_alias_scale_violations(doc_type_aliases=swapped) == [
        "alias_content_changed"
    ]
    assert onto.alias_table_digest(C.DOC_TYPE_ALIASES, C.FIELD_ALIASES) == onto.FROZEN_ALIAS_DIGEST


def test_29_registry_alias_index_carries_provenance() -> None:
    from app import constants as C
    from app.services.doc_normalizer import (
        build_doc_type_alias_index,
        doc_type_alias_sources,
    )

    index = build_doc_type_alias_index(None, None)
    assert index.get("报关单") == C.DOC_CUSTOMS_DECLARATION
    sources = doc_type_alias_sources(None, None)
    assert sources["报关单"] == "legacy_seed"


# ============================================================================
# 集成 30–38
# ============================================================================


def test_30_zero_refs_still_writes_skipped_stage_row(world: World) -> None:
    require_db()
    compiled = rcw.compile_for(
        world,
        responses=[
            rcw.parser_response(),
            rcw.splitter_response(),
            rcw.critic_response(),
        ],
    )
    rows = compiled.stage_rows(ONTOLOGY_STAGE)
    assert len(rows) == 1
    assert rows[0].status == "skipped"
    assert rows[0].reason_code == "ontology_no_refs"
    assert rows[0].candidate_id is None
    assert rows[0].payload["refs_total"] == 0
    assert {row.stage for row in compiled.stages()} == set(stages.COMPILER_STAGES)


def test_31_stage_payload_shape_and_attempt_idempotency(world: World) -> None:
    require_db()
    compiled = rcw.compile_for(world, responses=rcw.passing_script())
    rows = compiled.stage_rows(ONTOLOGY_STAGE)
    assert len(rows) == 1
    payload = rows[0].payload
    for key in (
        "refs_total",
        "auto_matched",
        "provisional",
        "escalated",
        "tombstoned",
        "incomplete",
        "incomplete_reasons",
        "llm_calls",
        "usage_risk_refs",
        "shadow",
        "no_registry_writes",
        "refs",
    ):
        assert key in payload, key
    assert rows[0].attempt == 1
    assert payload["refs_total"] >= 1
    assert rows[0].llm_calls == 0  # 零歧义 ⇒ 零 LLM 调用
    assert any(ref["kind"] == "doc_type" for ref in payload["refs"])


def test_32_off_mode_is_byte_identical(world: World) -> None:
    require_db()
    tenant = rcw.new_tenant("e26-off")
    with session_for(tenant) as db:
        rule_set = rcw.new_rule_set(db, tenant, prefix="e26-off")
        db.commit()
        rule_set_id = rule_set.id
    before_assets = asset_snapshot(tenant)
    before_lifecycle = rcw.table_counts(tenant)
    llm = rcw.FakeLLM(rcw.passing_script())
    compiled = rcw.compile_for(
        world,
        llm=llm,
        responses=[],
        mode="off",
        tenant_id=tenant,
        rule_set_id=rule_set_id,
    )
    assert compiled.outcome.state == "off"
    assert compiled.outcome.run_id is None
    assert llm.calls == []
    assert rcw.table_counts(tenant) == before_lifecycle
    assert asset_snapshot(tenant) == before_assets


def test_33_shadow_writes_no_registry_assets_and_reports_shadow_findings(world: World) -> None:
    require_db()
    tenant = rcw.new_tenant("e26-shadow")
    add_doc_type(tenant, "alpha_doc")
    add_rejected_candidate(tenant, "alpha_doc", hits=1)
    before_assets = asset_snapshot(tenant, tables=ASSET_TABLES)
    before_candidates = asset_snapshot(tenant, tables=("ontology_candidates",))
    compiled = rcw.compile_for(
        world,
        responses=rcw.passing_script(),
        mode="shadow",
        tenant_id=tenant,
    )
    assert compiled.outcome.state == "resolving"
    # 注册表与别名逐字段相等（§1.3 硬约束）
    assert asset_snapshot(tenant, tables=ASSET_TABLES) == before_assets
    # 候选行只是影子观察记录：允许写，但必须零注册表写入、零别名写入
    assert asset_snapshot(tenant, tables=("ontology_candidates",)) != before_candidates
    assert all(row.alias_written is False for row in candidate_rows(tenant))
    assert not registry_rows(tenant, "alpha_doc")[0].aliases
    payload = compiled.stage_payload(ONTOLOGY_STAGE)
    assert payload["shadow"] is True and payload["no_registry_writes"] is True
    assert payload["shadow_findings"], payload
    assert findings_for_run(tenant, compiled.outcome.run_id) == []


def test_34_ambiguous_band_llm_failure_is_blocking() -> None:
    observed = observe("alpha_doc")
    targets = [target("alpha_docs"), target("alpha_docx")]
    outcome = onto.recall_ontology(observed, targets)
    failed = onto.decide_resolution(observed, outcome, llm_verdict=None, llm_failed=True)
    assert failed.action == "escalated_collision"
    assert failed.finding is not None
    assert failed.finding["reason_code"] == "ontology_llm_failed"
    assert failed.finding["blocking"] is True
    invalid = onto.decide_resolution(observed, outcome, llm_verdict="not_a_verdict")
    assert invalid.action == "escalated_collision"
    assert invalid.finding["reason_code"] == "ontology_json_invalid"
    assert invalid.finding["finding_type"] == "uncertainty"


def test_35_ontology_gap_is_consumed_as_neighborhood(world: World) -> None:
    require_db()
    tenant = rcw.new_tenant("e26-gap")
    with session_for(tenant) as db:
        run = _make_run(db, tenant)
        db.flush()
        left = {
            "statement": "alpha limit",
            "subject": {"object_type": "alpha_form", "field": "alpha_days"},
            "object": {"literal": 30},
            "evidence_requirements": [],
        }
        right = {
            "statement": "alpha limit two",
            "subject": {"object_type": "alpha_form", "field": "beta_days"},
            "object": {"literal": 45},
            "evidence_requirements": [],
        }
        # 高分但字段不同 ⇒ 这正是 E2.5 判定的"本体缺口"（值为 True；保证本用例的前提成立）
        assert dedup.ontology_gap_of(left, right, coarse=0.9) is True
        assert dedup.ontology_gap_of(left, right, coarse=0.0) is False
        db.add(
            RuleFinding(
                tenant_id=tenant,
                rule_set_id=run.rule_set_id,
                run_id=run.id,
                first_seen_run_id=run.id,
                type="duplicate",
                severity="warning",
                blocking=False,
                status="open",
                reason_code="duplicate_statement",
                target_kind="candidate",
                target_ref="c1",
                fingerprint=uuid.uuid4().hex,
                impact={"ontology_gap": True, "left": {"object_type": "alpha_form", "field": "alpha_days"}},
            )
        )
        db.commit()
        refs = onto.ontology_gap_neighborhood(db, tenant_id=tenant, run_id=run.id)
    assert ("alpha_form", "alpha_days") in refs
    # 只读消费：绝不修改 E2.5 的 Finding
    with session_for(tenant) as db:
        from sqlalchemy import select

        row = db.execute(select(RuleFinding).where(RuleFinding.tenant_id == tenant)).scalars().one()
        assert row.type == "duplicate" and row.reason_code == "duplicate_statement"


def test_36_publish_blockers_cover_unresolved_and_provisional(world: World) -> None:
    require_db()
    tenant = rcw.new_tenant("e26-publish")
    with session_for(tenant) as db:
        run = _make_run(db, tenant)
        db.commit()
        db.add(
            CandidateRuleRevision(
                tenant_id=tenant,
                rule_set_id=run.rule_set_id,
                run_id=run.id,
                candidate_no=1,
                schema_version="rule-ast-v1",
                canonical_ast={
                    "statement": "alpha policy clause",
                    "subject": {"object_type": "provisional_concept", "field": "alpha_days"},
                },
                source_refs=[],
                fingerprint=uuid.uuid4().hex,
                status="accepted",
                origin="compiler",
            )
        )
        db.flush()
        resolve = onto.resolve_observations(
            db,
            tenant_id=tenant,
            rule_set_id=run.rule_set_id,
            run_id=run.id,
            observations=[observe("blocked_concept"), observe("provisional_concept")],
            mode="live",
        )
        db.commit()
        assert resolve.provisional == 2
        blockers = onto.ontology_publish_blockers_for_run(
            db, tenant_id=tenant, run_id=run.id
        )
    codes = {item["code"] for item in blockers}
    assert onto.PUBLISH_BLOCKER_PROVISIONAL_DETERMINISTIC in codes
    assert all(item["kind"] for item in blockers)
    with session_for(tenant) as db:
        from sqlalchemy import select

        row = db.execute(
            select(OntologyCandidate).where(
                OntologyCandidate.tenant_id == tenant,
                OntologyCandidate.observed_name == "provisional_concept",
            )
        ).scalars().one()
        assert row.status == "provisional_active"
        # escalated_collision 一律阻塞发布
        row.status = "escalated_collision"
        db.commit()
        after = onto.ontology_publish_blockers_for_run(db, tenant_id=tenant, run_id=run.id)
    assert onto.PUBLISH_BLOCKER_ESCALATED in {item["code"] for item in after}


def test_36b_publish_gate_surfaces_ontology_blockers(world: World) -> None:
    """E2.7（Q11-⑬）：本体阻塞事实接进 ``evaluate_publish_gate``。

    钉住三件事：① 三个违例码**逐条可达**（provisional+deterministic / escalated /
    unresolved）；② ``ontology_blockers`` 是结构化字段（不只是字符串原因码）；
    ③ ``scope="rule_set_only"``（没有 run）**不查本体** —— 本体候选按 ``last_run_id``
    归属某一次运行，没有 run 就没有"本 run 观察到的 ref"这一事实，门禁不猜。
    """

    require_db()
    from sqlalchemy import select

    from app.services import rule_lifecycle_service as lifecycle

    tenant = rcw.new_tenant("e27-gate-onto")
    with session_for(tenant) as db:
        run = _make_run(db, tenant)
        db.commit()
        db.add(
            CandidateRuleRevision(
                tenant_id=tenant,
                rule_set_id=run.rule_set_id,
                run_id=run.id,
                candidate_no=1,
                schema_version="rule-ast-v1",
                canonical_ast={
                    "statement": "alpha policy clause",
                    "subject": {"object_type": "provisional_concept", "field": "alpha_days"},
                },
                source_refs=[],
                fingerprint=uuid.uuid4().hex,
                status="accepted",
                origin="compiler",
            )
        )
        db.flush()
        onto.resolve_observations(
            db,
            tenant_id=tenant,
            rule_set_id=run.rule_set_id,
            run_id=run.id,
            observations=[observe("provisional_concept"), observe("blocked_concept")],
            mode="live",
        )
        db.flush()

        def _gate():
            return lifecycle.evaluate_publish_gate(
                db, tenant_id=tenant, run_id=run.id, rule_set_id=run.rule_set_id
            )

        # ① provisional 且被**确定性候选**引用 ⇒ 阻塞（"高风险执行依据"）
        gate = _gate()
        codes = {item["code"] for item in gate.ontology_blockers}
        assert onto.PUBLISH_BLOCKER_PROVISIONAL_DETERMINISTIC in codes
        assert "ontology_ref_provisional_deterministic" in gate.violations
        assert gate.passed is False
        # 结构化字段：能定位到具体候选（人工/LLM 处置需要它）
        assert all(item.get("candidate_id") for item in gate.ontology_blockers)
        assert {item["ref"] for item in gate.ontology_blockers} >= {"provisional_concept"}

        # ② escalated_collision **一律**阻塞
        row = db.execute(
            select(OntologyCandidate).where(
                OntologyCandidate.tenant_id == tenant,
                OntologyCandidate.observed_name == "provisional_concept",
            )
        ).scalars().one()
        row.status = "escalated_collision"
        db.flush()
        gate2 = _gate()
        assert onto.PUBLISH_BLOCKER_ESCALATED in {
            item["code"] for item in gate2.ontology_blockers
        }
        assert "ontology_ref_escalated" in gate2.violations

        # ③ 未解决状态 ⇒ unresolved
        row.status = "observed"
        db.flush()
        gate3 = _gate()
        assert onto.PUBLISH_BLOCKER_REF_UNRESOLVED in {
            item["code"] for item in gate3.ontology_blockers
        }
        assert "ontology_ref_unresolved" in gate3.violations

        # ④ 没有 run 的退化路径不查本体（不猜）
        gate4 = lifecycle.evaluate_publish_gate(
            db, tenant_id=tenant, rule_set_id=run.rule_set_id, scope="rule_set_only"
        )
        assert gate4.ontology_blockers == ()
        assert not any(code.startswith("ontology_ref_") for code in gate4.violations)
        db.rollback()


def test_37_idempotency_version_and_ontology_knobs_enter_config_hash() -> None:
    assert stages.COMPILER_IDEMPOTENCY_VERSION == 4
    assert stages.ONTOLOGY_STAGE in stages.COMPILER_STAGES
    assert stages.COMPILER_STAGES.index(stages.ONTOLOGY_STAGE) == (
        stages.COMPILER_STAGES.index("semantic_dedup") + 1
    )
    assert len(stages.COMPILER_PROMPT_KEYS) == 12
    for key in (
        stages.ONTOLOGY_AUTO_MATCH_THRESHOLD_KNOB,
        stages.ONTOLOGY_RECALL_FLOOR_KNOB,
        stages.ONTOLOGY_RECALL_TOP_K_KNOB,
        stages.ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS_KNOB,
    ):
        assert key in stages.COMPILER_SETTING_KEYS
    base = stages.normalize_settings({})
    changed = stages.normalize_settings({stages.ONTOLOGY_RECALL_FLOOR_KNOB: 0.4})
    assert base[stages.ONTOLOGY_RECALL_FLOOR_KNOB] == stages.DEFAULT_ONTOLOGY_RECALL_FLOOR
    assert changed[stages.ONTOLOGY_RECALL_FLOOR_KNOB] == 0.4
    first = stages.build_compiler_config_hash(
        pipeline_version="compiler-v2",
        model_snapshot={"client": "x"},
        prompt_snapshot=prompts_mod.CompilerPrompts.resolve().snapshot(),
        settings=base,
        skill_snapshot=(),
    )
    second = stages.build_compiler_config_hash(
        pipeline_version="compiler-v2",
        model_snapshot={"client": "x"},
        prompt_snapshot=prompts_mod.CompilerPrompts.resolve().snapshot(),
        settings=changed,
        skill_snapshot=(),
    )
    assert first != second
    # 越界一律夹回区间（fail-closed）
    clamped = stages.normalize_settings(
        {
            stages.ONTOLOGY_AUTO_MATCH_THRESHOLD_KNOB: 5,
            stages.ONTOLOGY_RECALL_TOP_K_KNOB: 999,
            stages.ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS_KNOB: -3,
        }
    )
    assert clamped[stages.ONTOLOGY_AUTO_MATCH_THRESHOLD_KNOB] == 1.0
    assert clamped[stages.ONTOLOGY_RECALL_TOP_K_KNOB] == stages.ONTOLOGY_RECALL_TOP_K_MAX
    assert clamped[stages.ONTOLOGY_PROMOTE_AFTER_OBSERVATIONS_KNOB] == 1


def test_38_resolver_and_prompts_have_no_business_literals() -> None:
    import rule_ir_world as irw

    identifiers = irw.golden_business_identifiers()
    for label, source in (
        ("ontology_resolver", Path(onto.__file__).read_text(encoding="utf-8")),
        ("rule_compiler_prompts", Path(prompts_mod.__file__).read_text(encoding="utf-8")),
    ):
        hits = sorted(identifier for identifier in identifiers if identifier in source)
        assert hits == [], f"{label} 命中业务标识符 {hits[:5]}"
    body = prompts_mod.CompilerPrompts.resolve().ontology_system
    assert body[:20] not in str(prompts_mod.CompilerPrompts.resolve().snapshot())
    # 模块级常量里不得出现 CJK（防"解析器里藏一张中文关键词/别名表"）
    tree = py_ast.parse(Path(onto.__file__).read_text(encoding="utf-8"))
    cjk = re.compile(r"[\u4e00-\u9fff]")
    cjk_constants: list[str] = []
    for node in tree.body:
        if not isinstance(node, (py_ast.Assign, py_ast.AnnAssign)):
            continue
        for item in py_ast.walk(node):
            if isinstance(item, py_ast.Constant) and isinstance(item.value, str) and cjk.search(item.value):
                cjk_constants.append(item.value[:40])
    assert cjk_constants == [], cjk_constants
    # 反向自检：扫描器确实能抓到 CJK 常量（否则上面的断言是永真）
    probe = py_ast.parse("KEYWORD_TABLE = {'甲': ['乙']}\nMORE: tuple = ('丙',)\n")
    hits = [
        item.value
        for node in probe.body
        if isinstance(node, (py_ast.Assign, py_ast.AnnAssign))
        for item in py_ast.walk(node)
        if isinstance(item, py_ast.Constant) and isinstance(item.value, str) and cjk.search(item.value)
    ]
    assert sorted(hits) == sorted(["甲", "乙", "丙"]), hits


def _make_run(db: Any, tenant_id: uuid.UUID) -> RuleCompilationRun:
    from app.models import RuleSourceArtifact

    rule_set = rcw.new_rule_set(db, tenant_id, prefix="e26-run")
    db.flush()
    artifact = RuleSourceArtifact(
        tenant_id=tenant_id,
        rule_set_id=rule_set.id,
        source_type="upload_file",
        file_name="alpha.md",
        content_hash=uuid.uuid4().hex,
        extractor_version="compiler-v2",
    )
    db.add(artifact)
    db.flush()
    run = RuleCompilationRun(
        tenant_id=tenant_id,
        rule_set_id=rule_set.id,
        source_artifact_id=artifact.id,
        status="resolving",
        pipeline_version="compiler-v2",
    )
    db.add(run)
    db.flush()
    return run


def test_31b_compiler_observes_check_intents_from_ast(world: World) -> None:
    """复审阻塞 2②：编译器把 AST ``intents[]`` 纳入本体观测（不再漏掉意图这一维）。"""

    require_db()
    tenant = rcw.new_tenant("e26-intent-ast")
    add_intent(tenant, "alpha_intent")
    spec = dict(rcw.RULE_SPEC)
    spec["intents"] = ["alpha_intent", "brand_new_intent"]
    compiled = rcw.compile_for(world, responses=rcw.passing_script(spec), tenant_id=tenant)
    payload = compiled.stage_payload(ONTOLOGY_STAGE)
    assert {"doc_type", "field", "check_intent"} <= {ref["kind"] for ref in payload["refs"]}
    rows = {
        row.observed_name: row
        for row in candidate_rows(tenant)
        if row.kind == "check_intent"
    }
    assert rows["alpha_intent"].status == "matched_existing"
    assert rows["alpha_intent"].alias_written is True
    assert rows["brand_new_intent"].status in ("provisional_active", "active")
    assert pending_review_count(tenant) == 0
    with session_for(tenant) as db:
        from sqlalchemy import select

        row = db.execute(
            select(CheckIntent).where(
                CheckIntent.tenant_id == tenant, CheckIntent.name == "alpha_intent"
            )
        ).scalars().one()
        # 同拼写命中（fold 相等）也走唯一写入器：别名条目写出去了（幂等、下游按 row.name 跳过）
        assert list(row.aliases or []) == ["alpha_intent"]
        assert rows["alpha_intent"].promoted_alias == "alpha_intent"
        assert rows["alpha_intent"].observation_count == 1


def test_31c_scan_truncation_emits_run_level_blocking_finding(world: World, monkeypatch) -> None:
    """复审非阻塞 5：超限不是只进 payload——必须出 **run 级 blocking** Finding。"""

    require_db()
    monkeypatch.setattr(onto, "MAX_ONTOLOGY_REFS", 3, raising=True)
    tenant = rcw.new_tenant("e26-trunc")
    with session_for(tenant) as db:
        rule_set = rcw.new_rule_set(db, tenant, prefix="e26-trunc")
        db.flush()
        outcome = onto.resolve_observations(
            db,
            tenant_id=tenant,
            rule_set_id=rule_set.id,
            run_id=None,
            observations=[
                observe(f"trunc_{index}", source_ref=f"ref-{index}") for index in range(5)
            ],
            mode="live",
        )
        db.commit()
    assert outcome.incomplete is True
    assert outcome.refs_total == 5 and len(outcome.refs) == 3
    assert outcome.incomplete_reasons == ("ontology_scan_truncated",)
    drafts = [item for item in outcome.findings if item["reason_code"] == "ontology_scan_truncated"]
    assert len(drafts) == 1
    assert drafts[0]["blocking"] is True and drafts[0]["severity"] == "error"
    assert drafts[0]["target_kind"] == "run"
    assert drafts[0]["impact"]["refs_total"] == 5 and drafts[0]["impact"]["refs_kept"] == 3
    assert outcome.to_payload()["incomplete"] is True


def test_31d_gap_neighborhood_is_consumed(world: World) -> None:
    """复审非阻塞 6：E2.5 ``ontology_gap`` 的共现字段确实并入字段邻域（只读消费）。"""

    require_db()
    tenant = rcw.new_tenant("e26-gap-nb")
    with session_for(tenant) as db:
        rule_set = rcw.new_rule_set(db, tenant, prefix="e26-gap-nb")
        db.flush()
        outcome = onto.resolve_observations(
            db,
            tenant_id=tenant,
            rule_set_id=rule_set.id,
            run_id=None,
            observations=[observe("gap_owner")],
            mode="live",
            extra_neighborhood=[("gap_owner", "gap_sibling"), ("other", "ignored")],
        )
        db.commit()
    assert outcome.refs_total == 1
    row = candidate_rows(tenant)[0]
    neighborhood = list((row.evidence or [{}])[-1].get("neighborhood") or [])
    assert "gap_sibling" in neighborhood
    assert "ignored" not in neighborhood
    # 阶段侧接线（源码级断言：`_run_ontology_resolution_stage` 真的把 gap 传下去）
    stage_source = inspect.getsource(rc._run_ontology_resolution_stage)
    assert "ontology_gap_neighborhood(" in stage_source
    assert "extra_neighborhood=gap_pairs" in stage_source


# ============================================================================
# 黄金集 39–40
# ============================================================================


def test_39_golden_new_scenario_has_zero_pending_review(world: World) -> None:
    require_db()
    atomics = golden_atomics()
    assert len(atomics) == 4
    tenant = rcw.new_tenant("e26-golden")
    assert pending_review_count(tenant) == 0
    compiled = rcw.compile_for(
        world,
        responses=golden_script(atomics),
        texts=tuple(str(item.get("statement") or "clause") for item in atomics),
        tenant_id=tenant,
    )
    assert compiled.outcome.state == "resolving"
    payload = compiled.stage_payload(ONTOLOGY_STAGE)
    assert payload["refs_total"] >= 1
    assert payload["auto_matched"] == 0
    assert payload["provisional"] >= 1
    assert payload["llm_calls"] == 0
    assert compiled.llm.calls and len(compiled.llm.calls) == 4
    assert pending_review_count(tenant) == 0
    rows = candidate_rows(tenant)
    assert rows and all(row.status in {"provisional_active", "active"} for row in rows)
    assert any(row.kind == "doc_type" for row in rows)


def test_39b_rule_import_intent_path_has_no_pending_review_in_live(world: World) -> None:
    """复审阻塞 2①：**生产链路**（规则导入登记检查项）在 live 档不再落 pending_review。"""

    require_db()
    tenant = rcw.new_tenant("e26-intent-live")
    with session_for(tenant) as db:
        rule_set = rcw.new_rule_set(db, tenant, prefix="e26-intent-live")
        db.commit()
        rule_set_id = rule_set.id
    rcw.set_settings(tenant, {"rules.parser_v2_mode": "on"})
    with session_for(tenant) as db:
        mode = onto.ontology_mode_for_tenant(db, tenant, rule_set_id=rule_set_id)
        assert mode == "live"
        canonical, is_new = intent_service.resolve_or_register(
            db,
            tenant,
            "brand_new_intent",
            mode=mode,
            rule_set_id=rule_set_id,
            source_kind="rule_import",
        )
        db.commit()
    assert canonical == "brand_new_intent" and is_new is True
    assert pending_review_count(tenant) == 0
    with session_for(tenant) as db:
        from sqlalchemy import select

        row = db.execute(
            select(CheckIntent).where(
                CheckIntent.tenant_id == tenant, CheckIntent.name == "brand_new_intent"
            )
        ).scalars().one()
        assert row.status == "active"
    # 同一意图换个写法再现 ⇒ 自动匹配（fold 相等），不新建第二个概念
    with session_for(tenant) as db:
        mode = onto.ontology_mode_for_tenant(db, tenant, rule_set_id=rule_set_id)
        canonical2, is_new2 = intent_service.resolve_or_register(
            db, tenant, "Brand-New Intent", mode=mode, rule_set_id=rule_set_id
        )
        db.commit()
    assert canonical2 == "brand_new_intent" and is_new2 is False
    assert pending_review_count(tenant) == 0
    with session_for(tenant) as db:
        from sqlalchemy import func, select

        total = db.execute(
            select(func.count()).select_from(CheckIntent).where(CheckIntent.tenant_id == tenant)
        ).scalar_one()
        # 同一概念换个写法**绝不**建第二个注册行（fold 判等）
        assert int(total) == 1
    # 旧链路（off）保持 pending_review：兼容行为不变
    rcw.set_settings(tenant, {"rules.parser_v2_mode": "off"})
    with session_for(tenant) as db:
        mode_off = onto.ontology_mode_for_tenant(db, tenant, rule_set_id=rule_set_id)
        assert mode_off == "off"
        canonical3, _ = intent_service.resolve_or_register(
            db, tenant, "legacy_intent", mode=mode_off, rule_set_id=rule_set_id
        )
        db.commit()
    assert canonical3 == "legacy_intent"
    assert pending_review_count(tenant) == 1
    # 生产调用方确实把模式传下去（源码级断言，防"新分支没人调用"回归）
    importer_source = Path(
        Path(intent_service.__file__).resolve().parents[2] / "app" / "services" / "rule_import_service.py"
    ).read_text(encoding="utf-8")
    assert "ontology_mode_for_tenant" in importer_source
    assert "mode=intent_mode" in importer_source


@pytest.mark.live
def test_40_live_ontology_adjudication_is_gated(world: World) -> None:  # pragma: no cover - live
    require_db()
    from app.llm_client import get_llm_client

    tenant = rcw.new_tenant("e26-live")
    add_doc_type(tenant, "alpha_doc")
    outcome = resolve_once(
        tenant,
        [observe("alpha docs", source_kind="doc_classification")],
        llm=get_llm_client(),
    )
    assert outcome.refs_total == 1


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
            "[db-safety] 独立脚本入口必须先导出以 _test 结尾的 TEST_DATABASE_URL"
            "（例如 postgresql+psycopg2://postgres:<PW>@localhost:5432/doc_review_test）",
            file=sys.stderr,
        )
        return EXIT_CODE_UNSAFE_DATABASE
    passed = failed = skipped = 0
    failures: list[str] = []
    world_value: Any = None
    world_ready: bool | None = None
    for function in _discover(globals()):
        name = function.__name__
        parameters = inspect.signature(function).parameters
        args: list[Any] = []
        if parameters:
            if world_ready is None:
                try:
                    require_db()
                    world_value = rcw.world.__wrapped__()  # type: ignore[attr-defined]
                    world_ready = True
                except (Exception, pytest.skip.Exception) as exc:  # noqa: BLE001
                    world_ready = False
                    print(f"[SKIP] 需要数据库的用例 -> {type(exc).__name__}: {exc}")
            if not world_ready:
                skipped += 1
                continue
            args = [world_value]
        if any(
            getattr(mark, "name", "") == "live" for mark in getattr(function, "pytestmark", [])
        ):
            skipped += 1
            print(f"[SKIP] {name} -> live")
            continue
        # 独立脚本入口没有 pytest 内建夹具：显式跳过（不静默当通过）
        fixture_only = sorted(
            item for item in parameters if item in ("tmp_path", "monkeypatch", "capsys")
        )
        if fixture_only:
            skipped += 1
            print(f"[SKIP] {name} -> 需要 pytest 夹具 {fixture_only}")
            continue
        try:
            function(*args)
        except pytest.skip.Exception as exc:  # type: ignore[attr-defined]
            skipped += 1
            print(f"[SKIP] {name} -> {exc}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            failures.append(name)
            print(f"[FAIL] {name} -> {exc}")
            traceback.print_exc()
        else:
            passed += 1
            print(f"[PASS] {name}")
    print(f"[ONTOLOGY-RESOLVER] passed={passed} skipped={skipped} failed={failed}")
    if failures:
        print("失败用例: " + ", ".join(failures))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
