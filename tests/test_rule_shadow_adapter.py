# -*- coding: utf-8 -*-
"""Task E1.3 / C1：影子适配器**纯函数内核**测试（无 DB、无网络、无时钟依赖）。

覆盖计划 §10 的 C1 清单：

1. AST 投影只用白名单键（``hash_canonical_ast`` 不抛）且同输入同指纹；
2. Tier A / A′ / B 三态与"混合 obligation"标记；
3. ``resolve_shadow_mode`` 的 fail-closed 矩阵（含 Kill Switch 与快照三形态）；
4. 幂等键 / 编译配置哈希的稳定性与敏感性（**换 flag 不换 key**）；
5. 旧缺陷词表守卫：映射值 ⊆ ``FINDING_TYPES`` 且覆盖全部已知旧类型（词表**实读**）；
6. Finding 投影的目标形态（候选级 / 批次级 / 覆盖率 / ontology）与思维链键守卫。

运行：backend/.venv/bin/python -m pytest tests/test_rule_shadow_adapter.py -q
"""

from __future__ import annotations

import uuid

import pytest

from app.models.rule_lifecycle import FINDING_TYPES
from app.models.rule_lifecycle_guards import find_chain_of_thought_key
from app.schemas.rule import DefectItem
from app.services import rule_defects
from app.services.rule_lifecycle_hash import (
    HASHED_AST_FIELDS,
    UNHASHED_AST_FIELDS,
    hash_canonical_ast,
    hash_text_block,
)
from app.services.rule_shadow_adapter import (
    LEGACY_DEFECT_REASON_CODES,
    LEGACY_DEFECT_TYPE_MAP,
    LEGACY_DEFECT_UNMAPPED_REASON,
    LEGACY_DEFECT_UNMAPPED_TYPE,
    LIFECYCLE_MODE_KEY,
    SHADOW_EXTRACTOR_VERSION,
    SHADOW_TASK_ID,
    LegacyRuleProjection,
    LegacyRuleView,
    build_model_snapshot,
    build_prompt_snapshot,
    build_source_metadata_from_document,
    assert_vocabulary_is_legal,
    compute_compiler_config_hash,
    compute_idempotency_key,
    map_legacy_defect,
    map_mixed_obligation_finding,
    map_ontology_declarations,
    map_source_coverage,
    project_legacy_rule,
    resolve_shadow_mode,
    skill_identity,
)

ALLOWED_AST_KEYS = frozenset(HASHED_AST_FIELDS) | frozenset(UNHASHED_AST_FIELDS)
ARTIFACT_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
RUN_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")


# ============================================================================
# 夹具：三种 tier 的 LegacyRuleView
# ============================================================================


def _tier_a_view(**overrides) -> LegacyRuleView:
    base = dict(
        rule_index=1,
        rule_text="发票价税合计不得大于合同金额",
        doc_type="增值税发票",
        check_category="金额一致性",
        intents=["信息准确性", "金额一致性"],
        structure={
            "condition": {"field": "是否跨境", "operator": "等于", "value": "是"},
            "assertion": {
                "source": {"doc_type": "增值税发票", "field": "价税合计"},
                "target": {"doc_type": "合同", "field": "合同金额"},
                "operator": "不大于",
            },
            "exceptions": [{"text": "小额采购除外"}],
        },
        tolerance={"amount_percent": 5},
        priority=10,
        confidence=0.9,
        source_ref="规则!2",
        chunk_index=1,
        chunk_text_sha256=hash_text_block("发票价税合计不得大于合同金额"),
    )
    base.update(overrides)
    return LegacyRuleView(**base)


def _tier_a_prime_view(**overrides) -> LegacyRuleView:
    base = dict(
        rule_index=2,
        rule_text="报销单应同时具备部门负责人与财务负责人签字",
        doc_type="报销单",
        check_category="齐套性",
        intents=["齐套性"],
        structure=None,
        raw_structure={
            "requirement": {
                "items": [
                    {"doc_type": "报销单", "field": "部门负责人签字", "must": "signed"},
                    {"doc_type": "报销单", "field": "财务负责人签字", "must": "signed"},
                ]
            }
        },
    )
    base.update(overrides)
    return LegacyRuleView(**base)


def _tier_b_view(**overrides) -> LegacyRuleView:
    base = dict(
        rule_index=3,
        rule_text="运输条款应合理，不得显失公平",
        doc_type="运输合同",
        check_category="条款合理性",
        raw_structure=None,
    )
    base.update(overrides)
    return LegacyRuleView(**base)


# ============================================================================
# ① AST 投影：白名单 / 稳定性 / 三态
# ============================================================================


@pytest.mark.parametrize(
    "view",
    [_tier_a_view(), _tier_a_prime_view(), _tier_b_view(), LegacyRuleView(rule_index=9)],
)
def test_projection_only_uses_whitelisted_ast_keys(view: LegacyRuleView) -> None:
    projection = project_legacy_rule(view, artifact_id=ARTIFACT_ID, run_id=RUN_ID)
    ast = projection.canonical_ast

    assert set(ast) <= ALLOWED_AST_KEYS
    # 未知顶层键会让 hash_canonical_ast 抛 ValueError —— 这里必须不抛，且与指纹一致
    assert hash_canonical_ast(ast) == projection.fingerprint
    # 禁止臆造旧链路没有的信息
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


def test_projection_is_deterministic_and_sensitive() -> None:
    first = project_legacy_rule(_tier_a_view(), artifact_id=ARTIFACT_ID, run_id=RUN_ID)
    again = project_legacy_rule(_tier_a_view(), artifact_id=ARTIFACT_ID, run_id=RUN_ID)
    other_run = project_legacy_rule(
        _tier_a_view(), artifact_id=uuid.uuid4(), run_id=uuid.uuid4()
    )
    changed = project_legacy_rule(
        _tier_a_view(rule_text="完全不同的规则文本"), artifact_id=ARTIFACT_ID, run_id=RUN_ID
    )

    assert first.fingerprint == again.fingerprint
    # 身份/出处不进哈希：换 artifact / run 不换指纹（同一条规则跨次导入可对齐）
    assert other_run.fingerprint == first.fingerprint
    assert changed.fingerprint != first.fingerprint


def test_projection_legacy_defaults_are_byte_identical() -> None:
    """C1 回归（E1.4）：不传新参数 == 显式传 E1.3 的旧值，逐字节不变。"""

    omitted = project_legacy_rule(_tier_a_view(), artifact_id=ARTIFACT_ID, run_id=RUN_ID)
    explicit = project_legacy_rule(
        _tier_a_view(),
        artifact_id=ARTIFACT_ID,
        run_id=RUN_ID,
        atomic_id="legacy.1",
        provenance_origin="legacy_shadow_import",
    )

    assert omitted == explicit
    assert omitted.canonical_ast["atomic_id"] == "legacy.1"
    assert omitted.canonical_ast["source_refs"][0]["run_id"] == str(RUN_ID)
    assert omitted.canonical_ast["provenance"]["origin"] == "legacy_shadow_import"
    assert omitted.canonical_ast["provenance"]["task"] == SHADOW_TASK_ID


def test_projection_without_run_reference_keeps_fingerprint() -> None:
    """C1 回归（E1.4）：``run_id=None`` 只影响 UNHASHED 键（无编译运行的存量回填）。"""

    with_run = project_legacy_rule(_tier_a_view(), artifact_id=ARTIFACT_ID, run_id=RUN_ID)
    without_run = project_legacy_rule(_tier_a_view(), artifact_id=ARTIFACT_ID, run_id=None)

    assert without_run.canonical_ast["source_refs"][0]["run_id"] is None
    assert without_run.canonical_ast["source_refs"][0]["artifact_id"] == str(ARTIFACT_ID)
    # 出处不进哈希：同一份规则在"影子导入"与"存量回填"两条通道里指纹一致
    assert without_run.fingerprint == with_run.fingerprint
    assert hash_canonical_ast(without_run.canonical_ast) == without_run.fingerprint


def test_projection_atomic_id_and_origin_are_unhashed() -> None:
    """C1 回归（E1.4）：``atomic_id`` / ``provenance_origin`` 不改变指纹。"""

    baseline = project_legacy_rule(_tier_a_view(), artifact_id=ARTIFACT_ID, run_id=None)
    overridden = project_legacy_rule(
        _tier_a_view(),
        artifact_id=ARTIFACT_ID,
        run_id=None,
        atomic_id="legacy.rule.3f1c1c26-7d1b-5b1a-9e0e-2a37b0d1b7e4",
        provenance_origin="legacy_backfill",
    )

    assert overridden.canonical_ast["atomic_id"] == (
        "legacy.rule.3f1c1c26-7d1b-5b1a-9e0e-2a37b0d1b7e4"
    )
    assert overridden.canonical_ast["provenance"]["origin"] == "legacy_backfill"
    assert overridden.fingerprint == baseline.fingerprint
    # 空串 / 纯空白等同"未提供"，不得写出空的 atomic_id
    blank = project_legacy_rule(
        _tier_a_view(), artifact_id=ARTIFACT_ID, run_id=None, atomic_id="  ", provenance_origin=""
    )
    assert blank.canonical_ast["atomic_id"] == "legacy.1"
    assert blank.canonical_ast["provenance"]["origin"] == "legacy_shadow_import"


def test_tier_a_projection_shape() -> None:
    ast = project_legacy_rule(_tier_a_view(), artifact_id=ARTIFACT_ID, run_id=RUN_ID).canonical_ast

    assert ast["schema_version"] == "2.0"
    assert ast["obligation"] == "compare"
    assert ast["operator"] == "不大于"
    assert ast["subject"] == {"doc_type": "增值税发票", "field": "价税合计"}
    assert ast["object"] == {"doc_type": "合同", "field": "合同金额"}
    assert ast["execution_hint"] == "deterministic"
    assert ast.get("legacy_uncompiled") is None
    assert ast["condition"][0]["field"] == "是否跨境"
    assert ast["exceptions"][0]["text"] == "小额采购除外"
    assert ast["tolerance"] == {"amount_percent": 5}
    assert ast["intents"][0] == "金额一致性"  # 首项 = check_category
    assert ast["source_refs"][0]["source_key"] == "规则!2"
    assert ast["metadata"]["legacy_schema"]["tier"] == "A"


def test_tier_a_prime_projection_shape() -> None:
    projection = project_legacy_rule(
        _tier_a_prime_view(), artifact_id=ARTIFACT_ID, run_id=RUN_ID
    )
    ast = projection.canonical_ast

    assert ast["obligation"] == "require"
    assert ast["subject"] == {"doc_type": "报销单"}
    assert "object" not in ast and "operator" not in ast
    assert ast["evidence_requirements"] == [
        {"doc_type": "报销单", "field": "部门负责人签字", "must": "signed"},
        {"doc_type": "报销单", "field": "财务负责人签字", "must": "signed"},
    ]
    assert ast["execution_hint"] == "deterministic"
    assert projection.legacy_reason is None


def test_tier_b_projection_marks_legacy_uncompiled() -> None:
    projection = project_legacy_rule(_tier_b_view(), artifact_id=ARTIFACT_ID, run_id=RUN_ID)
    ast = projection.canonical_ast

    assert ast["obligation"] == "semantic"
    assert ast["legacy_uncompiled"] is True
    assert ast["execution_hint"] == "semantic"
    assert ast["subject"] == {"doc_type": "运输合同"}
    assert projection.legacy_reason == "unstructured_rule"


def test_incomplete_assertion_falls_back_to_semantic() -> None:
    """算子缺失 / 字段缺失的 assertion 不是可执行结构：降 Tier B，不得当成 compare。"""

    view = _tier_a_view(
        structure={
            "assertion": {
                "source": {"doc_type": "发票", "field": "金额"},
                "target": {"doc_type": "合同"},
                "operator": "不大于",
            }
        }
    )
    ast = project_legacy_rule(view, artifact_id=ARTIFACT_ID, run_id=RUN_ID).canonical_ast
    assert ast["obligation"] == "semantic"
    assert ast["legacy_uncompiled"] is True


def test_mixed_obligation_flag_and_finding() -> None:
    view = _tier_a_view(
        raw_structure={
            "requirement": {"items": [{"field": "签字", "must": "signed"}]},
        }
    )
    projection = project_legacy_rule(view, artifact_id=ARTIFACT_ID, run_id=RUN_ID)

    assert projection.canonical_ast["legacy_uncompiled"] is True
    assert projection.legacy_reason == "multi_obligation"

    finding = map_mixed_obligation_finding(projection=projection, candidate_no=1)
    assert finding is not None
    assert finding.finding_type == "executability_violation"
    assert finding.reason_code == "legacy_multi_obligation_item"
    assert finding.blocking is False
    assert finding.recommended_action == "recompile"
    assert finding.target_ref == projection.fingerprint


def test_clause_lists_keep_original_text() -> None:
    view = _tier_a_view(
        raw_structure={
            "assertion": _tier_a_view().structure["assertion"],
            "condition": ["纯文本条件", {"field": "金额", "operator": "大于", "value": 100}, None],
            "exceptions": "整段例外说明",
        }
    )
    ast = project_legacy_rule(view, artifact_id=ARTIFACT_ID, run_id=RUN_ID).canonical_ast

    assert ast["condition"][0] == {"text": "纯文本条件"}
    assert ast["condition"][1] == {"field": "金额", "operator": "大于", "value": 100}
    assert len(ast["condition"]) == 2  # None 省略，不丢原文也不造假项
    assert ast["exceptions"] == [{"text": "整段例外说明"}]


# ============================================================================
# ② 模式解析矩阵
# ============================================================================


def _flat_snapshot(effective: str, **extra) -> dict:
    return {
        "schema": 1,
        "source": "provider",
        "captured_at": "2026-11-21T00:00:00+00:00",
        "flags": {LIFECYCLE_MODE_KEY: effective},
        **extra,
    }


@pytest.mark.parametrize(
    "payload,expected",
    [
        (None, "off"),
        ({}, "off"),
        ({"flags": {}}, "off"),
        (_flat_snapshot("off"), "off"),
        (_flat_snapshot("shadow"), "shadow"),
        (_flat_snapshot("on"), "shadow"),  # V2 读路径未接入：on 降级为影子
        (_flat_snapshot("canary"), "shadow"),
        (_flat_snapshot("不合法"), "off"),  # fail-closed
        ({"flags": {LIFECYCLE_MODE_KEY: {"effective": "shadow"}}}, "shadow"),
        ({LIFECYCLE_MODE_KEY: "shadow"}, "shadow"),
        ({"flags": {LIFECYCLE_MODE_KEY: "shadow"}, "global": {"kill_switch": True}}, "off"),
        ({"flags": {LIFECYCLE_MODE_KEY: "shadow"}, "kill_switch": "true"}, "off"),
    ],
)
def test_resolve_shadow_mode_matrix(payload, expected: str) -> None:
    assert resolve_shadow_mode(payload) == expected


def test_resolve_shadow_mode_accepts_flag_resolution_objects() -> None:
    class _Flag:
        effective = "shadow"

    class _Snapshot:
        def flag(self, key):
            assert key == LIFECYCLE_MODE_KEY
            return _Flag()

    assert resolve_shadow_mode(_Snapshot()) == "shadow"


# ============================================================================
# ③ 哈希与幂等键
# ============================================================================


def _config_hash(**overrides) -> str:
    params = dict(
        pipeline_version="legacy-v1",
        model_snapshot={"client": "StubLLM", "model": "m1", "base_url_host": "api.example.com"},
        prompt_snapshot=build_prompt_snapshot(system_template="sys", user_template="usr"),
        skill_snapshot=[{"id": "s1", "name": "通用", "priority": 0, "is_builtin": True,
                         "scenario": None, "content_sha256": "a" * 64}],
    )
    params.update(overrides)
    return compute_compiler_config_hash(**params)


def test_compiler_config_hash_is_stable_and_sensitive() -> None:
    assert _config_hash() == _config_hash()
    assert _config_hash() != _config_hash(pipeline_version="v2")
    assert _config_hash() != _config_hash(model_snapshot={"model": "m2"})
    assert _config_hash() != _config_hash(
        prompt_snapshot=build_prompt_snapshot(system_template="sys2", user_template="usr")
    )
    assert _config_hash() != _config_hash(skill_snapshot=[])


def test_compiler_config_hash_ignores_flags_and_rendered_prompt() -> None:
    """Q6：flags 与渲染后的提示词不进配置哈希（否则 off↔shadow 会重复编译）。"""

    base = _config_hash()
    rendered = build_prompt_snapshot(
        system_template="sys", user_template="usr", system_content="sys + 修正回灌"
    )
    assert _config_hash(prompt_snapshot=rendered) == base
    assert _config_hash(prompt_snapshot={**rendered, "chunk_calls": 7}) == base


def test_idempotency_key_stability_and_sensitivity() -> None:
    def key(**overrides) -> str:
        params = dict(
            tenant_id=ARTIFACT_ID,
            rule_set_id=RUN_ID,
            content_hash="c" * 64,
            compiler_config_hash="d" * 64,
        )
        params.update(overrides)
        return compute_idempotency_key(**params)

    assert key() == key()
    assert key() != key(content_hash="e" * 64)
    assert key() != key(compiler_config_hash="f" * 64)
    assert key() != key(rule_set_id=uuid.uuid4())
    assert len(key()) == 64


def test_model_snapshot_never_contains_secrets() -> None:
    class _LLM:
        api_key = "sk-should-never-appear"
        base_url = "https://api.example.com/v1"
        model = "deepseek-chat"

    snapshot = build_model_snapshot(_LLM(), {"temperature": 0.1, "max_tokens": 8192})
    assert snapshot["model"] == "deepseek-chat"
    assert snapshot["base_url_host"] == "api.example.com"
    assert "api_key" not in snapshot
    assert "sk-should-never-appear" not in str(snapshot)


def test_skill_identity_only_keeps_hash_of_content() -> None:
    class _Skill:
        id = uuid.uuid4()
        name = "客户纠偏"
        priority = 100
        is_builtin = False
        scenario = "expense"
        content = {"prompt_instructions": ["金额一律以合同币别为准"]}

    identity = skill_identity(_Skill())
    assert set(identity) == {"id", "name", "priority", "is_builtin", "scenario", "content_sha256"}
    assert "合同币别" not in str(identity)


# ============================================================================
# ④ 旧缺陷词表守卫（词表从 schema / rule_defects / 导入服务**实读**）
# ============================================================================


def _declared_schema_defect_types() -> set[str]:
    description = DefectItem.model_fields["type"].description or ""
    vocabulary = description.split("：", 1)[-1]
    return {item.strip() for item in vocabulary.split("|") if item.strip()}


def test_legacy_defect_map_values_are_in_vocabulary() -> None:
    assert set(LEGACY_DEFECT_TYPE_MAP.values()) <= set(FINDING_TYPES)
    assert LEGACY_DEFECT_UNMAPPED_TYPE in FINDING_TYPES
    assert_vocabulary_is_legal()  # 生产侧自检同样必须通过


def test_legacy_defect_map_covers_every_known_legacy_type() -> None:
    known = _declared_schema_defect_types()
    # rule_defects.py 是"旧缺陷语义"的唯一真源：冲突类必须被覆盖
    known |= set(rule_defects.CONFLICT_TYPES)
    # 导入期由代码（而非 LLM）补的两类缺陷
    known |= {"unknown_field", "modeling_risk"}
    # schemas/rule.py 的 DefectItem 描述必须与投影的同值映射一致（防词表漂移）
    assert known, "未读到任何旧缺陷类型，守卫失效"
    assert known <= set(LEGACY_DEFECT_TYPE_MAP)
    assert set(LEGACY_DEFECT_TYPE_MAP) <= known | {"unknown_field", "modeling_risk"}
    assert set(LEGACY_DEFECT_REASON_CODES) == set(LEGACY_DEFECT_TYPE_MAP)


def test_legacy_defect_map_matches_schema_vocabulary_exactly() -> None:
    for legacy_type in _declared_schema_defect_types():
        assert LEGACY_DEFECT_TYPE_MAP[legacy_type] == legacy_type
        assert LEGACY_DEFECT_REASON_CODES[legacy_type] == f"legacy_{legacy_type}"


# ============================================================================
# ⑤ 缺陷 → Finding 投影
# ============================================================================


class _Artifact:
    content_hash = "a" * 64


def _defect(legacy_type: str, **overrides) -> dict:
    base = {
        "type": legacy_type,
        "severity": "warning",
        "description": f"{legacy_type} 的说明",
    }
    base.update(overrides)
    return base


def _projection() -> LegacyRuleProjection:
    return project_legacy_rule(_tier_a_view(), artifact_id=ARTIFACT_ID, run_id=RUN_ID)


@pytest.mark.parametrize("legacy_type", sorted(LEGACY_DEFECT_TYPE_MAP))
def test_known_defects_are_mapped_without_loss(legacy_type: str) -> None:
    draft = map_legacy_defect(
        defect=_defect(legacy_type),
        rule_index=1,
        candidate_no=1,
        projection=_projection(),
        artifact=_Artifact(),
    )
    assert draft.finding_type == LEGACY_DEFECT_TYPE_MAP[legacy_type]
    assert draft.reason_code == LEGACY_DEFECT_REASON_CODES[legacy_type]
    assert draft.impact["degraded_mapping"] is False
    assert draft.finding_type in FINDING_TYPES
    assert draft.target_kind == "candidate"
    assert draft.target_ref == _projection().fingerprint


def test_unknown_field_is_non_blocking_and_modeling_risk_is_blocking() -> None:
    unknown_field = map_legacy_defect(
        defect=_defect("unknown_field"),
        rule_index=1,
        candidate_no=1,
        projection=_projection(),
        artifact=_Artifact(),
    )
    modeling_risk = map_legacy_defect(
        defect=_defect("modeling_risk"),
        rule_index=1,
        candidate_no=1,
        projection=_projection(),
        artifact=_Artifact(),
    )
    assert (unknown_field.finding_type, unknown_field.reason_code) == (
        "executability_violation",
        "field_not_registered_in_template",
    )
    assert unknown_field.blocking is False
    assert (modeling_risk.finding_type, modeling_risk.reason_code) == (
        "executability_violation",
        "legacy_modeling_risk",
    )
    assert modeling_risk.blocking is True


def test_conflict_defects_are_blocking() -> None:
    for legacy_type in sorted(rule_defects.CONFLICT_TYPES):
        draft = map_legacy_defect(
            defect=_defect(legacy_type, severity="info"),
            rule_index=1,
            candidate_no=1,
            projection=_projection(),
            artifact=_Artifact(),
        )
        assert draft.blocking is True, legacy_type


def test_free_form_defect_degrades_but_is_never_dropped() -> None:
    for legacy_type in ("unknown", "未来新增类型", ""):
        draft = map_legacy_defect(
            defect=_defect(legacy_type),
            rule_index=None,
            candidate_no=None,
            projection=None,
            artifact=_Artifact(),
        )
        assert draft.finding_type == LEGACY_DEFECT_UNMAPPED_TYPE
        assert draft.reason_code == LEGACY_DEFECT_UNMAPPED_REASON
        assert draft.impact["degraded_mapping"] is True
        assert draft.severity == "warning"


def test_batch_level_defect_targets_run_with_stable_discriminator() -> None:
    defect = _defect("contradiction", description="同批次两条规则互相矛盾")
    first = map_legacy_defect(
        defect=defect, rule_index=None, candidate_no=None, projection=None, artifact=_Artifact()
    )
    again = map_legacy_defect(
        defect=dict(defect), rule_index=None, candidate_no=None, projection=None, artifact=_Artifact()
    )
    other = map_legacy_defect(
        defect=_defect("contradiction", description="另一条批次级问题"),
        rule_index=None,
        candidate_no=None,
        projection=None,
        artifact=_Artifact(),
    )

    assert first.target_kind == "run"
    assert first.target_ref == _Artifact.content_hash
    assert first.discriminator == again.discriminator  # 同描述 → 同指纹（跨运行去重）
    assert first.discriminator != other.discriminator
    assert len(first.discriminator) == 64


def test_defect_evidence_avoids_chain_of_thought_keys() -> None:
    draft = map_legacy_defect(
        defect=_defect("uncertainty"),
        rule_index=1,
        candidate_no=1,
        projection=_projection(),
        artifact=_Artifact(),
    )
    assert find_chain_of_thought_key({"evidence": list(draft.evidence), "impact": draft.impact}) is None
    assert draft.evidence[0]["kind"] == "legacy_defect"
    assert draft.evidence[0]["ref"]["text_sha256"]


# ============================================================================
# ⑥ 覆盖率 / ontology → Finding
# ============================================================================


def test_source_coverage_missing_row_is_blocking_finding() -> None:
    source_rows = [
        {"source_ref": "规则!2", "sheet": "规则", "row": 2, "values": {"规则描述": "甲"}},
        {"source_ref": "规则!3", "sheet": "规则", "row": 3, "values": {"规则描述": "乙"}},
    ]
    coverage = {
        "expected_rows": 2,
        "covered_rows": 1,
        "missing_rows": ["规则!3"],
        "unexpected_rows": ["规则!99"],
    }
    drafts = map_source_coverage(coverage=coverage, source_rows=source_rows, artifact=_Artifact())

    assert [draft.finding_type for draft in drafts] == ["source_uncovered", "format_violation"]
    missing, unexpected = drafts
    assert missing.blocking is True and missing.severity == "warning"
    assert missing.recommended_action == "recompile"
    assert missing.target_kind == "source_block"
    # E2.7（E2.2 §登记 ④）：委托 E2.2 后 target_ref 由旧 3 段 ``{sheet}:{row}:{digest}``
    # 改为 E2.2 的 2 段 ``{locator}:{text_sha256}``（已登记：影子 fingerprint 重建，
    # 影子链路不写 live rules ⇒ live 零副作用）。reason_code 同步取 E2.2 词表。
    assert missing.reason_code == "source_block_uncovered"
    assert missing.target_ref.startswith("xlsx:规则!r3:")
    assert len(missing.target_ref.split(":")[-1]) == 64
    assert missing.evidence[0]["kind"] == "source_block"
    assert missing.evidence[0]["ref"]["sheet"] == "规则"
    assert missing.candidate_no is None
    assert unexpected.blocking is False and unexpected.reason_code == "source_ref_unknown"
    assert unexpected.target_ref.endswith("#规则!99")
    # 同一缺口跨运行稳定
    again = map_source_coverage(coverage=coverage, source_rows=source_rows, artifact=_Artifact())
    assert [d.target_ref for d in drafts] == [d.target_ref for d in again]
    assert map_source_coverage(coverage=None, source_rows=source_rows, artifact=_Artifact()) == []


def test_ontology_declarations_are_uncertainty_findings() -> None:
    ontology = {
        "doc_types": [{"name": "原产地证", "description": "新增文件类型"}],
        "fields": [{"doc_type": "原产地证", "name": "签发机关"}],
        "check_intents": [{"name": "原产地合规"}],
    }
    projections = [_projection()]
    drafts = map_ontology_declarations(ontology=ontology, projections=projections)

    assert len(drafts) == 3  # 每个声明一条，声明了但没被引用也不丢
    assert {draft.target_ref for draft in drafts} == {
        "doc_type.原产地证",
        "field.原产地证.签发机关",
        "intent.原产地合规",
    }
    for draft in drafts:
        assert draft.finding_type == "uncertainty"
        assert draft.reason_code == "ontology_new_concept"
        assert draft.target_kind == "ontology"
        assert draft.blocking is False
        assert draft.candidate_no is None
    assert all(draft.impact["referenced_by_rule_count"] == 0 for draft in drafts)


def test_ontology_reference_count_is_observed() -> None:
    view = _tier_a_view(scenario="trade")
    projection = project_legacy_rule(view, artifact_id=ARTIFACT_ID, run_id=RUN_ID)
    drafts = map_ontology_declarations(
        ontology={"check_intents": [{"name": "金额一致性"}]}, projections=[projection]
    )
    assert drafts[0].impact["referenced_by_rule_count"] == 1


# ============================================================================
# ⑦ 请求元数据（不含正文 / 表头 / 单元格值）
# ============================================================================


def test_source_metadata_keeps_structure_without_content() -> None:
    class _Document:
        text = "规则正文甲\n规则正文乙"
        source_rows = [{"source_ref": "规则!2", "values": {"规则描述": "甲"}}]
        warnings = ["已跳过非规则工作表：填写说明"]
        metadata = {
            "file_type": "excel",
            "sheets": [{"sheet": "规则", "headers": ["规则描述"], "source_row_count": 1}],
            "skipped_sheets": ["填写说明"],
            "fallback_sheets": [],
            "scenario": "trade",
            "glossary": [{"a": "b"}],
            "notes": ["n"],
        }

    metadata = build_source_metadata_from_document(
        _Document(), filename="规则清单.xlsx", content_hash="c" * 64, file_ext="xlsx"
    )
    dumped = str(metadata)
    assert metadata["shadow"]["task"] == SHADOW_TASK_ID
    assert metadata["extractor"]["version"] == SHADOW_EXTRACTOR_VERSION
    assert metadata["source_row_count"] == 1
    assert metadata["sheet_count"] == 1
    assert metadata["glossary_count"] == 1
    assert metadata["scenario_declared"] == "trade"
    # 正文 / 表头 / 单元格值一律不进元数据
    assert "规则正文甲" not in dumped
    assert "规则描述" not in dumped
    assert "甲" not in dumped
    assert find_chain_of_thought_key(metadata) is None


# ============================================================================
# ⑧ 降级告警（on / canary 命中：写影子但不接读路径）
# ============================================================================


def test_on_and_canary_hit_downgrade_with_warning(caplog) -> None:
    import logging

    with caplog.at_level(logging.WARNING, logger="app.services.rule_shadow_adapter"):
        assert resolve_shadow_mode(_flat_snapshot("on")) == "shadow"
        assert resolve_shadow_mode(_flat_snapshot("canary")) == "shadow"

    messages = [record.getMessage() for record in caplog.records]
    assert sum("V2 读路径尚未接入" in message for message in messages) == 2
    assert all("仍写影子数据" in message for message in messages)
    assert resolve_shadow_mode(_flat_snapshot("shadow")) == "shadow"


def test_shadow_mode_does_not_warn(caplog) -> None:
    import logging

    with caplog.at_level(logging.WARNING, logger="app.services.rule_shadow_adapter"):
        assert resolve_shadow_mode(_flat_snapshot("shadow")) == "shadow"
        assert resolve_shadow_mode(_flat_snapshot("off")) == "off"
    assert not [record for record in caplog.records if "V2 读路径" in record.getMessage()]


# ============================================================================
# E2.7 / C3：map_source_coverage **委托 E2.2**（E2.2 §登记 ④）
# ============================================================================


def test_map_source_coverage_delegates_to_e22_block_factories() -> None:
    """委托取证：影子侧的 Finding 与 E2.2 工厂**逐字段同源**（不是"看起来像"）。

    同一份缺口分别走两条路：① 影子适配器（legacy ``missing_rows``）；
    ② E2.2 的建块 + ``build_coverage_findings``。两条必须给出同一个
    ``target_ref`` / ``reason_code`` / ``discriminator`` / ``evidence``。
    """

    from app.services import rule_source_blocks as rsb

    source_rows = [
        {"source_ref": "规则!2", "sheet": "规则", "row": 2, "values": {"规则描述": "甲"}},
        {"source_ref": "规则!3", "sheet": "规则", "row": 3, "values": {"规则描述": "乙"}},
    ]
    coverage = {"expected_rows": 2, "covered_rows": 1, "missing_rows": ["规则!3"]}
    artifact = _Artifact()
    shadow = map_source_coverage(coverage=coverage, source_rows=source_rows, artifact=artifact)
    assert len(shadow) == 1
    draft = shadow[0]

    # E2.2 侧：同样的行 → 块素材 → 建块 → 覆盖率 Finding
    blocks = rsb.build_source_blocks(
        [
            rsb.BlockMaterialItem(
                kind="table_row",
                locator="xlsx:规则!r3",
                text=__import__("json").dumps(
                    {"规则描述": "乙"}, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ),
                sheet="规则",
                row=3,
            )
        ],
        source=artifact.content_hash,
    )
    expected = rsb.build_coverage_findings(blocks, source=artifact.content_hash)[0]

    assert draft.finding_type == expected.finding_type == "source_uncovered"
    assert draft.reason_code == expected.reason_code == "source_block_uncovered"
    assert draft.target_kind == expected.target_kind == "source_block"
    assert draft.target_ref == expected.target_ref
    assert draft.discriminator == expected.discriminator
    assert draft.blocking is True and draft.recommended_action == "recompile"
    assert [dict(item) for item in draft.evidence] == [dict(item) for item in expected.evidence]
    assert dict(draft.impact) == dict(expected.impact)


def test_map_source_coverage_unknown_rows_and_missing_source_rows_are_kept() -> None:
    """未命中的来源行与不存在的行都不能被静默丢掉（fail-closed）。"""

    artifact = _Artifact()
    # 源表里查不到这一行 ⇒ 仍要出一条阻塞 Finding（用 ref 自身兜底建块）
    drafts = map_source_coverage(
        coverage={"missing_rows": ["规则!77"], "unexpected_rows": []},
        source_rows=[],
        artifact=artifact,
    )
    assert len(drafts) == 1
    assert drafts[0].blocking is True
    assert drafts[0].target_ref.startswith("规则!77:")
    # 空/缺失输入零 Finding（不编造）
    assert map_source_coverage(coverage={}, source_rows=[], artifact=artifact) == []
    assert map_source_coverage(coverage=None, source_rows=[], artifact=artifact) == []
