# -*- coding: utf-8 -*-
"""Task E2.1 / C3+C4：领域中立校验器测试（零 DB、零网络、零 LLM）。

两种运行方式都支持：

    backend/.venv/bin/python tests/rule_ir/test_validators.py                 # 独立脚本，零 DB
    backend/.venv/bin/python -m pytest tests/rule_ir/test_validators.py -q    # 需要 TEST_DATABASE_URL

覆盖（37 条）：

- **报告结构 3 条**：稳定排序 / 计数与 ``ok`` / ``mode`` 与 ``requires_recompile``；
- **逐规则红绿 20 条**：九条领域中立验证逐条落成可执行断言（每条都同时验红与绿）；
- **batch 3 条**：结构重复告警、同 group_id 组合语义冲突、疑似被拆开的组合规则；
- **legacy 5 条**：Tier A/A′/B 零 error、``mode="legacy"`` 不放宽 compiler AST、
  ``legacy_uncompiled`` 需重编译、auto/显式模式一致、legacy 形状问题降级为 warning；
- **黄金集硬验收 4 条**：20 条 compiler 模式 ``errors==0``、缺 schema_version 只报版本错、
  ≥12 类篡改必须被拒、行为由 manifest 数据驱动（非逐条枚举）；
- **C4 守卫 1 条**：issue 消息纯 ASCII 且不含业务值（业务值只进 details）。
"""

from __future__ import annotations

import copy
import json
import sys
from decimal import Decimal

import rule_ir_world as world

from app.rule_ir import validate_ast, validate_batch

GOLDEN_WARNING_CODES = frozenset({"e21_warn_value_type_unknown", "e21_warn_evidence_requirement_unmapped"})


# ============================================================================
# 工具
# ============================================================================


def _codes(report) -> list[str]:
    return [issue.rule_id for issue in report.issues]


def _error_codes(report) -> list[str]:
    return [issue.rule_id for issue in report.issues if issue.severity == "error"]


def _warning_codes(report) -> list[str]:
    return [issue.rule_id for issue in report.issues if issue.severity == "warning"]


def _rule(rule_id: str, report) -> list:
    return [issue for issue in report.issues if issue.rule_id == rule_id]


def _valid_ast(**overrides) -> dict:
    return world.neutral_ast(**overrides)


def _need(need_id: str = "need.alpha_amount", **overrides) -> dict:
    need = {"need_id": need_id, "object_type": "alpha_record", "field": "alpha_amount"}
    need.update(overrides)
    return need


# ============================================================================
# 报告结构（3 条）
# ============================================================================


def test_report_issues_are_stable_sorted_and_serialisable() -> None:
    ast = _valid_ast(statement="", subject={}, extra_key=1)
    report = validate_ast(ast)
    keys = [(issue.field_path, issue.rule_id) for issue in report.issues]
    assert keys == sorted(keys), "issues 必须按 (field_path, rule_id) 稳定排序"
    assert report.ast_id == "atomic.alpha_limit"
    payload = report.as_dict()
    assert set(payload) >= {"ast_id", "mode", "ok", "errors", "warnings", "requires_recompile", "issues"}
    assert isinstance(payload["issues"], list) and payload["issues"]
    for item in payload["issues"]:
        assert set(item) == {"rule_id", "severity", "field_path", "message", "details"}
        assert item["severity"] in ("error", "warning")
        assert item["field_path"].startswith("$")
        assert isinstance(item["details"], dict)
    json.dumps(payload, ensure_ascii=False)


def test_report_counts_ok_and_legacy_uncompiled() -> None:
    clean = validate_ast(_valid_ast())
    assert clean.ok is True and clean.errors == 0 and clean.warnings == 0
    assert clean.requires_recompile is False

    broken = validate_ast(_valid_ast(statement=""))
    assert broken.ok is False
    assert broken.errors == len(_error_codes(broken)) >= 1
    assert broken.warnings == len(_warning_codes(broken))

    flagged = validate_ast(_valid_ast(legacy_uncompiled=True))
    assert flagged.requires_recompile is True

    long_statement = validate_ast(_valid_ast(statement="x" * 2001))
    assert long_statement.errors == 0
    assert _warning_codes(long_statement) == ["e21_warn_statement_too_long"]


def test_report_mode_detection_and_effective_mode() -> None:
    golden = world.golden_atomic_asts()[0]
    assert validate_ast(golden).mode == "compiler"
    legacy_ast = world.legacy_projection_asts()[0]
    assert validate_ast(legacy_ast).mode == "legacy"
    assert validate_ast(legacy_ast, mode="compiler").mode == "compiler"
    assert validate_ast(legacy_ast, mode="legacy").mode == "legacy"
    # compiler 产物误带 source_key：origin 优先，必须仍走严格判定（不得静默降级）
    compiler_with_source_key = _valid_ast(
        provenance={"origin": "compiler"},
        source_refs=[{"source_key": "rule.7", "chunk_index": 0}],
    )
    compiler_report = validate_ast(compiler_with_source_key)
    assert compiler_report.mode == "compiler"
    # 真 legacy（origin=legacy_* / origin 缺失 + source_key）仍判 legacy
    assert validate_ast(world.legacy_projection_asts()[2]).mode == "legacy"
    origin_missing = _valid_ast(source_refs=[{"source_key": "rule.7", "chunk_index": 0}])
    origin_missing.pop("atomic_id")
    assert validate_ast(origin_missing).mode == "legacy"
    try:
        validate_ast(golden, mode="nonsense")
    except ValueError:
        pass
    else:  # pragma: no cover - 守卫失败
        raise AssertionError("非法 mode 必须报错")
    not_an_ast = validate_ast(["not", "a", "mapping"])
    assert not_an_ast.ok is False and _error_codes(not_an_ast) == ["e21_ast_not_mapping"]


# ============================================================================
# 九条领域中立验证（20 条红绿）
# ============================================================================


def test_subject_presence_and_type() -> None:
    missing = validate_ast({key: value for key, value in _valid_ast().items() if key != "subject"})
    assert "e21_subject_missing" in _error_codes(missing)
    not_mapping = validate_ast(_valid_ast(subject=[]))
    assert "e21_subject_not_mapping" in _error_codes(not_mapping)
    no_type = validate_ast(_valid_ast(subject={"field": "alpha_amount"}))
    assert "e21_subject_type_missing" in _error_codes(no_type)
    assert validate_ast(_valid_ast()).errors == 0


def test_single_primary_obligation() -> None:
    multi = validate_ast(_valid_ast(obligation=["compare", "require"]))
    assert "e21_obligation_invalid" in _error_codes(multi)
    unknown = validate_ast(_valid_ast(obligation="inspect"))
    assert "e21_obligation_invalid" in _error_codes(unknown)
    missing = validate_ast({key: value for key, value in _valid_ast().items() if key != "obligation"})
    assert "e21_obligation_missing" in _error_codes(missing)
    # legacy 的多义务是兼容输入：warning 而不是 error
    legacy_multi = validate_ast(
        {
            "schema_version": "2.0",
            "obligation": ["compare", "require"],
            "subject": {"doc_type": "alpha_record"},
            "execution_hint": "deterministic",
            "source_refs": [{"source_key": "rule.1", "chunk_index": 0}],
            "provenance": {"origin": "legacy_shadow_import"},
        }
    )
    assert legacy_multi.errors == 0
    assert "e21_warn_legacy_multi_obligation" in _warning_codes(legacy_multi)


def test_compare_sides_required() -> None:
    no_left = validate_ast(_valid_ast(subject={"object_type": "alpha_record"}))
    assert "e21_compare_side_missing" in _error_codes(no_left)
    no_right = validate_ast(_valid_ast(object={}))
    assert "e21_compare_side_missing" in _error_codes(no_right)
    no_object = validate_ast({key: value for key, value in _valid_ast().items() if key != "object"})
    assert "e21_object_missing" in _error_codes(no_object)
    # 非 compare：只有存在性/比较类算子才需要右侧
    require_exists = _valid_ast(obligation="require", operator="exists")
    require_exists.pop("object")
    assert validate_ast(require_exists).errors == 0
    assert validate_ast(_valid_ast()).errors == 0


def test_type_incompatibility_and_currency_mismatch() -> None:
    incompatible = validate_ast(_valid_ast(object={"literal": 3}, subject={"object_type": "alpha_record", "field": "seal", "value_type": "signature"}))
    assert "e21_type_incompatible" in _error_codes(incompatible)
    assert "e21_currency_mismatch" in _error_codes(
        validate_ast(
            _valid_ast(
                operator="within_tolerance",
                tolerance={"type": "relative", "value": 0.05},
                subject={"object_type": "alpha_record", "field": "alpha_amount", "currency": "CNY"},
                object={"literal": 3, "currency": "USD"},
            )
        )
    )
    compatible = validate_ast(
        _valid_ast(subject={"object_type": "alpha_record", "field": "alpha_amount", "currency": "CNY"}, object={"literal": 3})
    )
    assert compatible.errors == 0


def test_type_unknown_deterministic_is_error_but_semantic_is_warning() -> None:
    unknown_both = _valid_ast(subject={"object_type": "alpha_record", "field": "alpha_amount"}, object={"object_type": "beta_record", "field": "beta_amount"})
    strict = validate_ast(unknown_both)
    assert "e21_type_unknown_deterministic" in _error_codes(strict)
    relaxed = validate_ast({**unknown_both, "execution_hint": "semantic"})
    assert relaxed.errors == 0
    assert "e21_warn_value_type_unknown" in _warning_codes(relaxed)
    # 一侧可解析、一侧未知：只告警，不报错（本体解析是 E2.6 的事）
    one_side = validate_ast({**unknown_both, "object": {"literal": 3, "unit": "day"}})
    assert one_side.errors == 0
    assert "e21_warn_value_type_unknown" in _warning_codes(one_side)


def test_clause_source_preservation() -> None:
    not_list = validate_ast(_valid_ast(condition="some text"))
    assert "e21_clause_not_list" in _error_codes(not_list)
    no_text = validate_ast(_valid_ast(condition=[{"source_refs": [{"source": "src.alpha", "block": "b1"}]}]))
    assert "e21_clause_text_missing" in _error_codes(no_text)
    no_source = validate_ast(_valid_ast(condition=[{"text": "alpha holds"}]))
    assert "e21_clause_source_missing" in _error_codes(no_source)
    unknown_key = validate_ast(
        _valid_ast(condition=[{"text": "alpha holds", "source_refs": [{"source": "src.alpha", "block": "b1"}], "note": 1}])
    )
    assert "e21_clause_unknown_key" in _error_codes(unknown_key)
    green = validate_ast(
        _valid_ast(
            condition=[{"text": "alpha holds", "source_refs": [{"source": "src.alpha", "block": "b2", "text_sha256": "b" * 64}]}],
            exceptions=[{"text": "alpha does not hold", "source_refs": [{"source": "src.alpha", "block": "b3"}]}],
        )
    )
    assert green.errors == 0


def test_group_pairing_and_quantifier_forms() -> None:
    pair = validate_ast(_valid_ast(group_id="group.alpha"))
    assert "e21_group_pair_mismatch" in _error_codes(pair)
    bad_id = validate_ast(_valid_ast(group_id="alpha", group_kind="and", quantifier="all"))
    assert "e21_group_id_invalid" in _error_codes(bad_id)
    bad_kind = validate_ast(_valid_ast(group_id="group.alpha", group_kind="xor", quantifier="all"))
    assert "e21_group_kind_invalid" in _error_codes(bad_kind)
    bad_quantifier = validate_ast(_valid_ast(quantifier="some"))
    assert "e21_quantifier_invalid" in _error_codes(bad_quantifier)
    needs_group = validate_ast(_valid_ast(quantifier="any", object={"literal": ["a", "b"]}))
    assert "e21_quantifier_requires_group" in _error_codes(needs_group)
    # all 是逐实例全称量词（黄金集单条规则也用 all），不强制 RuleGroup
    assert validate_ast(_valid_ast(quantifier="all")).errors == 0


def test_group_kind_quantifier_and_at_least_n() -> None:
    mismatch = validate_ast(_valid_ast(group_id="group.alpha", group_kind="and", quantifier="one"))
    assert "e21_group_kind_quantifier_mismatch" in _error_codes(mismatch)
    or_at_least = validate_ast(
        _valid_ast(obligation="require", operator="exists", quantifier="at_least", at_least_n=2, group_id="group.alpha", group_kind="or")
    )
    assert or_at_least.errors == 0
    missing_n = validate_ast(_valid_ast(quantifier="at_least", group_id="group.alpha", group_kind="at_least"))
    assert "e21_at_least_n_invalid" in _error_codes(missing_n)
    stray_n = validate_ast(_valid_ast(at_least_n=2))
    assert "e21_at_least_n_invalid" in _error_codes(stray_n)
    exceeds = validate_ast(
        _valid_ast(
            obligation="require",
            operator="exists",
            quantifier="at_least",
            at_least_n=4,
            group_id="group.alpha",
            group_kind="or",
            object={"literal": ["a", "b", "c"]},
        )
    )
    assert "e21_at_least_n_exceeds_options" in _error_codes(exceeds)


def test_operator_registry_membership_and_obligation_whitelist() -> None:
    missing = validate_ast(_valid_ast(operator=""))
    assert "e21_operator_missing" in _error_codes(missing)
    unknown = validate_ast(_valid_ast(operator="about_equal"))
    assert "e21_operator_not_in_registry" in _error_codes(unknown)
    not_allowed = validate_ast(_valid_ast(obligation="compare", operator="exists", object={"literal": ["a"]}))
    assert "e21_operator_not_allowed_for_obligation" in _error_codes(not_allowed)
    semantic_without_operator = validate_ast(_valid_ast(obligation="semantic", execution_hint="semantic", operator=None))
    assert semantic_without_operator.errors == 0


def test_semantic_operator_guards() -> None:
    on_compare = validate_ast(_valid_ast(operator="semantic", execution_hint="semantic"))
    assert "e21_semantic_operator_on_compare" in _error_codes(on_compare)
    deterministic_operator = validate_ast(_valid_ast(operator="semantic", execution_hint="deterministic"))
    assert "e21_semantic_operator_with_deterministic" in _error_codes(deterministic_operator)
    deterministic_obligation = validate_ast(_valid_ast(obligation="semantic", operator="semantic", execution_hint="deterministic"))
    assert "e21_semantic_obligation_deterministic" in _error_codes(deterministic_obligation)
    green = validate_ast(_valid_ast(obligation="semantic", operator="semantic", execution_hint="hybrid"))
    assert green.errors == 0


def test_tolerance_shape_and_usage() -> None:
    missing = validate_ast(_valid_ast(operator="within_tolerance"))
    assert "e21_tolerance_missing" in _error_codes(missing)
    not_mapping = validate_ast(_valid_ast(tolerance=[0.5]))
    assert "e21_tolerance_invalid" in _error_codes(not_mapping)
    bad_type = validate_ast(_valid_ast(tolerance={"type": "fuzzy", "value": 1}))
    assert "e21_tolerance_invalid" in _error_codes(bad_type)
    bad_value = validate_ast(_valid_ast(tolerance={"type": "absolute", "value": -1}))
    assert "e21_tolerance_invalid" in _error_codes(bad_value)
    relative_too_big = validate_ast(_valid_ast(tolerance={"type": "relative", "value": 1.5}))
    assert "e21_tolerance_invalid" in _error_codes(relative_too_big)
    # 非有限值：既不落库也不能哈希，必须在校验阶段拦住（报告本身也不得崩）
    for non_finite in (float("inf"), float("-inf"), float("nan"), Decimal("NaN"), Decimal("sNaN")):
        report = validate_ast(_valid_ast(tolerance={"type": "absolute", "value": non_finite}))
        assert "e21_tolerance_invalid" in _error_codes(report), non_finite
        json.dumps(report.as_dict(), ensure_ascii=False)
    ignored = validate_ast(
        _valid_ast(
            obligation="require",
            operator="exists",
            evidence_requirements=[_need(), _need("need.beta_amount", object_type="beta_record", field="beta_amount")],
            tolerance={"type": "absolute", "value": 0},
        )
    )
    assert "e21_warn_tolerance_ignored" in _warning_codes(ignored)
    green = validate_ast(
        _valid_ast(
            operator="within_tolerance",
            tolerance={"type": "relative", "value": 0.05},
            subject={"object_type": "alpha_record", "field": "alpha_amount", "currency": "CNY"},
            object={"literal": 3},
        )
    )
    assert green.errors == 0


def test_currency_and_unit_shape() -> None:
    bad_currency = validate_ast(_valid_ast(currency="cny"))
    assert "e21_currency_invalid" in _error_codes(bad_currency)
    bad_side_currency = validate_ast(_valid_ast(subject={"object_type": "alpha_record", "field": "alpha_amount", "currency": "CNY1"}))
    assert "e21_currency_invalid" in _error_codes(bad_side_currency)
    bad_unit = validate_ast(_valid_ast(unit="1kg"))
    assert "e21_unit_invalid" in _error_codes(bad_unit)
    bad_side_unit = validate_ast(_valid_ast(subject={"object_type": "alpha_record", "field": "alpha_amount", "unit": ""}))
    assert "e21_unit_invalid" in _error_codes(bad_side_unit)
    green_currency = validate_ast(
        _valid_ast(
            currency="CNY",
            subject={"object_type": "alpha_record", "field": "alpha_amount", "value_type": "money"},
            object={"literal": 3, "currency": "CNY"},
        )
    )
    assert green_currency.errors == 0
    green_unit = validate_ast(
        _valid_ast(unit="day", subject={"object_type": "alpha_record", "field": "alpha_amount"}, object={"literal": 3, "unit": "day"})
    )
    assert green_unit.errors == 0


def test_aggregate_declarations() -> None:
    missing = validate_ast(_valid_ast(operator="count_ge", object={"literal": ["a", "b"]}, at_least_n=1, quantifier="at_least", group_id="group.alpha", group_kind="or"))
    assert "e21_aggregate_missing" in _error_codes(missing)
    mismatch = validate_ast(
        _valid_ast(aggregate="sum", operator="count_ge", object={"literal": ["a", "b"]}, at_least_n=1, quantifier="at_least", group_id="group.alpha", group_kind="or")
    )
    assert "e21_aggregate_mismatch" in _error_codes(mismatch)
    conflict = validate_ast(_valid_ast(aggregate="sum", subject={"object_type": "alpha_record", "field": "alpha_amount", "aggregate": "count"}))
    assert "e21_aggregate_conflict" in _error_codes(conflict)
    invalid = validate_ast(_valid_ast(aggregate="total"))
    assert "e21_aggregate_invalid" in _error_codes(invalid)
    bad_side = validate_ast(_valid_ast(subject={"object_type": "alpha_record", "field": "alpha_amount", "aggregate": "total"}))
    assert "e21_side_aggregate_invalid" in _error_codes(bad_side)
    green = validate_ast(
        _valid_ast(
            operator="count_ge",
            subject={"object_type": "alpha_record", "field": "alpha_amount", "aggregate": "count"},
            object={"literal": ["a", "b", "c"]},
            quantifier="at_least",
            at_least_n=2,
            group_id="group.alpha",
            group_kind="or",
        )
    )
    assert green.errors == 0


def test_evidence_requirement_shape_and_duplicates() -> None:
    missing = validate_ast({key: value for key, value in _valid_ast().items() if key != "evidence_requirements"})
    assert "e21_evidence_requirements_missing" in _error_codes(missing)
    not_list = validate_ast(_valid_ast(evidence_requirements={}))
    assert "e21_evidence_requirements_not_list" in _error_codes(not_list)
    empty = validate_ast(_valid_ast(evidence_requirements=[]))
    assert "e21_evidence_requirements_missing" in _error_codes(empty)
    assert _rule("e21_evidence_requirements_missing", empty)[0].details.get("reason") == "empty"
    not_mapping = validate_ast(_valid_ast(evidence_requirements=["need.alpha_amount"]))
    assert "e21_evidence_requirement_not_mapping" in _error_codes(not_mapping)
    bad_need_id = validate_ast(_valid_ast(evidence_requirements=[_need("alpha_amount")]))
    assert "e21_evidence_requirement_shape" in _error_codes(bad_need_id)
    no_field = validate_ast(_valid_ast(evidence_requirements=[{"need_id": "need.alpha_amount", "object_type": "alpha_record"}]))
    assert "e21_evidence_requirement_shape" in _error_codes(no_field)
    duplicate = validate_ast(_valid_ast(evidence_requirements=[_need(), _need()]))
    assert "e21_evidence_requirement_duplicate" in _error_codes(duplicate)
    unknown_key = validate_ast(_valid_ast(evidence_requirements=[{**_need(), "must": "signed"}]))
    assert "e21_evidence_requirement_shape" in _error_codes(unknown_key)
    assert validate_ast(_valid_ast()).errors == 0


def test_evidence_requirement_unmapped_is_warning() -> None:
    ast = _valid_ast(
        evidence_requirements=[
            _need("need.gamma_amount", object_type="gamma_record", field="gamma_amount"),
        ]
    )
    report = validate_ast(ast)
    assert report.errors == 0
    assert _warning_codes(report) == ["e21_warn_evidence_requirement_unmapped"]
    unmapped = _rule("e21_warn_evidence_requirement_unmapped", report)[0]
    assert unmapped.details.get("need_id") == "need.gamma_amount"
    # 条件里用 need_ids 显式归属也算已映射
    mapped_by_clause = _valid_ast(
        condition=[{"text": "alpha holds", "source_refs": [{"source": "src.alpha", "block": "b2"}], "need_ids": ["need.gamma_amount"]}],
        evidence_requirements=[_need("need.gamma_amount", object_type="gamma_record", field="gamma_amount")],
    )
    assert _warning_codes(validate_ast(mapped_by_clause)) == []


def test_source_refs_presence_shape_and_locatability() -> None:
    missing = validate_ast({key: value for key, value in _valid_ast().items() if key != "source_refs"})
    assert "e21_source_refs_missing" in _error_codes(missing)
    empty = validate_ast(_valid_ast(source_refs=[]))
    assert "e21_source_refs_missing" in _error_codes(empty)
    not_list = validate_ast(_valid_ast(source_refs={}))
    assert "e21_source_refs_not_list" in _error_codes(not_list)
    not_mapping = validate_ast(_valid_ast(source_refs=["src.alpha#b1"]))
    assert "e21_source_ref_not_mapping" in _error_codes(not_mapping)
    unknown_key = validate_ast(_valid_ast(source_refs=[{"source": "src.alpha", "block": "b1", "note": "x"}]))
    assert "e21_source_ref_unknown_key" in _error_codes(unknown_key)
    bad_sha = validate_ast(_valid_ast(source_refs=[{"source": "src.alpha", "block": "b1", "text_sha256": "zz"}]))
    assert "e21_source_ref_sha_invalid" in _error_codes(bad_sha)
    unresolvable = validate_ast(_valid_ast(source_refs=[{"text_sha256": "a" * 64}]))
    assert "e21_source_ref_unresolvable" in _error_codes(unresolvable)
    legacy_ref_ast = _valid_ast(source_refs=[{"source_key": "rule.1", "chunk_index": 0}])
    legacy_ref_ast.pop("atomic_id")
    legacy_shape = validate_ast(legacy_ref_ast)
    assert legacy_shape.mode == "legacy" and legacy_shape.errors == 0
    assert validate_ast(_valid_ast()).errors == 0


def test_provenance_shape_and_origin() -> None:
    not_mapping = validate_ast(_valid_ast(provenance=[]))
    assert "e21_provenance_not_mapping" in _error_codes(not_mapping)
    bad_origin = validate_ast(_valid_ast(provenance={"origin": "somewhere"}))
    assert "e21_provenance_origin_invalid" in _error_codes(bad_origin)
    bad_legacy_block = validate_ast(_valid_ast(provenance={"origin": "compiler", "legacy": []}))
    assert "e21_provenance_not_mapping" in _error_codes(bad_legacy_block)
    assert validate_ast(_valid_ast(provenance={"origin": "compiler", "task": "e2.3"})).errors == 0


def test_schema_version_and_statement() -> None:
    missing = validate_ast({key: value for key, value in _valid_ast().items() if key != "schema_version"})
    assert _error_codes(missing) == ["e21_schema_version_missing"]
    unsupported = validate_ast(_valid_ast(schema_version="3.0"))
    assert "e21_schema_version_unsupported" in _error_codes(unsupported)
    no_statement = validate_ast({key: value for key, value in _valid_ast().items() if key != "statement"})
    assert "e21_statement_missing" in _error_codes(no_statement)
    assert validate_ast(_valid_ast(statement="x" * 2001)).errors == 0


def test_unknown_top_level_and_side_keys() -> None:
    unknown = validate_ast(_valid_ast(brand_new_field=1))
    assert "e21_unknown_top_level_key" in _error_codes(unknown)
    assert _rule("e21_unknown_top_level_key", unknown)[0].details.get("key") == "brand_new_field"
    side_unknown = validate_ast(_valid_ast(subject={"object_type": "alpha_record", "field": "alpha_amount", "note": 1}))
    assert "e21_side_unknown_key" in _error_codes(side_unknown)
    # doc_type 是 legacy 别名：compiler 模式必须告警收敛（R2）
    alias = validate_ast(_valid_ast(subject={"doc_type": "alpha_record", "field": "alpha_amount"}))
    assert "e21_warn_legacy_doc_type_alias" in _warning_codes(alias)
    assert alias.errors == 0
    # legacy 输入用 doc_type 不再告警（兼容期）
    legacy_alias = validate_ast(
        {"schema_version": "2.0", "subject": {"doc_type": "alpha_record"}, "obligation": "semantic", "provenance": {"origin": "legacy_shadow_import"}}
    )
    assert "e21_warn_legacy_doc_type_alias" not in _warning_codes(legacy_alias)


def test_execution_hint_intents_metadata_and_ids() -> None:
    bad_hint = validate_ast(_valid_ast(execution_hint="maybe"))
    assert "e21_execution_hint_invalid" in _error_codes(bad_hint)
    no_hint = {key: value for key, value in _valid_ast().items() if key != "execution_hint"}
    assert "e21_execution_hint_invalid" in _error_codes(validate_ast(no_hint))
    bad_intents = validate_ast(_valid_ast(intents="alpha"))
    assert "e21_intents_invalid" in _error_codes(bad_intents)
    assert "e21_intents_invalid" in _error_codes(validate_ast(_valid_ast(intents=[1])))
    assert "e21_intents_invalid" in _error_codes(validate_ast(_valid_ast(intents=["x"] * 33)))
    bad_metadata = validate_ast(_valid_ast(metadata=[]))
    assert "e21_metadata_not_mapping" in _error_codes(bad_metadata)
    bad_atomic = validate_ast(_valid_ast(atomic_id="alpha_limit"))
    assert "e21_atomic_id_invalid" in _error_codes(bad_atomic)
    bad_candidate = validate_ast(_valid_ast(candidate_no=0))
    assert "e21_candidate_no_invalid" in _error_codes(bad_candidate)
    bad_run = validate_ast(_valid_ast(run_id="not-a-uuid"))
    assert "e21_run_id_invalid" in _error_codes(bad_run)
    bad_artifact = validate_ast(_valid_ast(artifact_id=7))
    assert "e21_artifact_id_invalid" in _error_codes(bad_artifact)
    bad_flag = validate_ast(_valid_ast(legacy_uncompiled="yes"))
    assert "e21_legacy_uncompiled_invalid" in _error_codes(bad_flag)
    green = validate_ast(
        _valid_ast(
            intents=["alpha_intent"],
            metadata={"note": "x"},
            candidate_no=3,
            run_id="11111111-1111-1111-1111-111111111111",
            artifact_id="22222222-2222-2222-2222-222222222222",
        )
    )
    assert green.errors == 0


def test_side_value_type_invalid() -> None:
    bad = validate_ast(_valid_ast(subject={"object_type": "alpha_record", "field": "alpha_amount", "value_type": "whatever"}))
    assert "e21_side_value_type_invalid" in _error_codes(bad)
    green = validate_ast(_valid_ast(subject={"object_type": "alpha_record", "field": "alpha_amount", "value_type": "money"}))
    assert green.errors == 0


# ============================================================================
# batch（3 条）
# ============================================================================


def test_batch_duplicate_structures_are_warned() -> None:
    duplicates = [
        world.golden_ast(atomic)
        for _, atomic in world.golden_atomics()
        if str(atomic["atomic_id"]) in {pair for pair in sum(world.golden_dedup_expectations()["duplicate_pairs"], [])}
    ]
    assert len(duplicates) == 2
    report = validate_batch(duplicates)
    assert report.errors == 0
    assert "e21_warn_batch_duplicate_structure" in [issue.rule_id for issue in report.issues]
    assert report.ok is True
    assert len(report.reports) == 2


def test_batch_group_kind_conflict_is_error() -> None:
    first = _valid_ast(group_id="group.alpha", group_kind="and", quantifier="all", atomic_id="atomic.alpha_one")
    second = _valid_ast(group_id="group.alpha", group_kind="or", quantifier="any", atomic_id="atomic.alpha_two")
    report = validate_batch([first, second])
    assert "e21_batch_group_kind_conflict" in [issue.rule_id for issue in report.issues]
    assert report.errors >= 1 and report.ok is False
    assert report.requires_recompile is False


def test_batch_possible_split_group_is_warned() -> None:
    first = _valid_ast(object={"literal": 3}, atomic_id="atomic.alpha_one")
    second = _valid_ast(object={"literal": 5}, atomic_id="atomic.alpha_two")
    report = validate_batch([first, second])
    assert report.errors == 0
    assert "e21_warn_possible_split_group" in [issue.rule_id for issue in report.issues]
    # 已有 RuleGroup 的组合语义不再告警
    grouped = validate_batch(
        [
            _valid_ast(group_id="group.alpha", group_kind="or", quantifier="any", object={"literal": 3}, atomic_id="atomic.alpha_one"),
            _valid_ast(group_id="group.alpha", group_kind="or", quantifier="any", object={"literal": 5}, atomic_id="atomic.alpha_two"),
        ]
    )
    assert "e21_warn_possible_split_group" not in [issue.rule_id for issue in grouped.issues]


# ============================================================================
# legacy（5 条）
# ============================================================================


def test_legacy_tier_projections_pass_without_errors() -> None:
    tiers = world.legacy_tier_ids()
    assert tiers == ["A", "A_prime", "B"]
    for tier, ast in zip(tiers, world.legacy_projection_asts()):
        report = validate_ast(ast)
        assert report.mode == "legacy", tier
        assert report.errors == 0, (tier, _error_codes(report))
        assert report.requires_recompile is True, tier


def test_legacy_mode_never_relaxes_compiler_ast() -> None:
    broken_compiler = _valid_ast(provenance={"origin": "compiler"})
    broken_compiler.pop("subject")
    strict = validate_ast(broken_compiler, mode="legacy")
    assert strict.mode == "compiler"
    assert "e21_subject_missing" in _error_codes(strict)
    # 调用方即使显式写 legacy，也不能把 LLM 产物降级成告警
    assert validate_ast(broken_compiler).errors == validate_ast(broken_compiler, mode="legacy").errors


def test_legacy_uncompiled_requires_recompile() -> None:
    tier_b = world.legacy_projection_asts()[2]
    report = validate_ast(tier_b)
    assert tier_b.get("legacy_uncompiled") is True
    assert report.requires_recompile is True
    assert validate_ast(_valid_ast()).requires_recompile is False
    compiler_flagged = validate_ast(_valid_ast(legacy_uncompiled=True))
    assert compiler_flagged.mode == "compiler" and compiler_flagged.requires_recompile is True


def test_legacy_auto_detection_and_explicit_mode_agree() -> None:
    for ast in world.legacy_projection_asts():
        auto = validate_ast(ast)
        explicit = validate_ast(ast, mode="legacy")
        assert auto.mode == explicit.mode == "legacy"
        assert _codes(auto) == _codes(explicit)
        as_compiler = validate_ast(ast, mode="compiler")
        assert as_compiler.mode == "compiler"
        assert as_compiler.errors >= auto.errors


def test_legacy_shape_problems_degrade_to_warnings() -> None:
    tier_a, tier_a_prime, _tier_b = world.legacy_projection_asts()
    report = validate_ast(tier_a)
    assert report.errors == 0
    warnings = set(_warning_codes(report))
    assert {
        "e21_warn_operator_not_in_registry",
        "e21_warn_tolerance_invalid",
        "e21_warn_clause_text_missing",
        "e21_warn_clause_source_missing",
        "e21_warn_clause_unknown_key",
        "e21_warn_evidence_requirements_missing",
    } <= warnings, sorted(warnings)
    prime = validate_ast(tier_a_prime)
    assert prime.errors == 0
    prime_warnings = set(_warning_codes(prime))
    assert "e21_warn_operator_missing" in prime_warnings
    assert "e21_warn_evidence_requirement_shape" in prime_warnings
    # 硬契约在 legacy 下不放宽：这些是 error 而不是 warning
    hard = validate_ast({"schema_version": "2.0", "obligation": "compare", "provenance": {"origin": "legacy_backfill"}})
    assert "e21_subject_missing" in _error_codes(hard)
    assert "e21_source_refs_missing" in _error_codes(hard)


# ============================================================================
# 黄金集硬验收（4 条）
# ============================================================================


def test_all_20_golden_atomics_pass_compiler_mode() -> None:
    atomics = world.golden_atomics()
    assert len(atomics) == 20
    for case_id, atomic in atomics:
        ast = world.golden_ast(atomic)
        # 硬验收必须显式走严格模式：不允许依赖 auto 判据的回退
        report = validate_ast(ast, mode="compiler")
        label = f"{case_id}#{atomic['atomic_id']}"
        assert report.mode == "compiler", label
        assert report.errors == 0, (label, _error_codes(report))
        assert set(_warning_codes(report)) <= GOLDEN_WARNING_CODES, (label, _warning_codes(report))
        assert report.ast_id == str(atomic["atomic_id"]), label
    # 两类 warning 在黄金集上都必须真的出现过（否则验收是空转）
    seen: set[str] = set()
    for _, atomic in atomics:
        seen |= set(_warning_codes(validate_ast(world.golden_ast(atomic))))
    assert seen == GOLDEN_WARNING_CODES, sorted(seen)


def test_golden_without_injected_version_reports_only_version_error() -> None:
    for case_id, atomic in world.golden_atomics():
        raw = copy.deepcopy(atomic)
        raw.pop("schema_version", None)
        report = validate_ast(raw)
        assert _error_codes(report) == ["e21_schema_version_missing"], (case_id, _error_codes(report))


def test_golden_mutations_are_rejected() -> None:
    mutations: dict[str, tuple] = {
        "drop_subject": (lambda ast: ast.pop("subject"), "e21_subject_missing"),
        "drop_subject_type": (lambda ast: ast["subject"].pop("object_type", None), "e21_subject_type_missing"),
        "drop_obligation": (lambda ast: ast.pop("obligation"), "e21_obligation_missing"),
        "multi_obligation": (lambda ast: ast.update(obligation=["compare", "require"]), "e21_obligation_invalid"),
        "unknown_operator": (lambda ast: ast.update(operator="about_equal"), "e21_operator_not_in_registry"),
        "drop_source_refs": (lambda ast: ast.pop("source_refs"), "e21_source_refs_missing"),
        "bad_source_sha": (lambda ast: ast["source_refs"][0].update(text_sha256="nope"), "e21_source_ref_sha_invalid"),
        "drop_evidence": (lambda ast: ast.pop("evidence_requirements"), "e21_evidence_requirements_missing"),
        "unknown_top_key": (lambda ast: ast.update(brand_new_field=1), "e21_unknown_top_level_key"),
        "unknown_side_key": (lambda ast: ast["subject"].update(note=1), "e21_side_unknown_key"),
        "bad_quantifier": (lambda ast: ast.update(quantifier="some"), "e21_quantifier_invalid"),
        "bad_execution_hint": (lambda ast: ast.update(execution_hint="maybe"), "e21_execution_hint_invalid"),
        "bad_atomic_id": (lambda ast: ast.update(atomic_id="alpha"), "e21_atomic_id_invalid"),
        "bad_currency": (lambda ast: ast.update(currency="cny"), "e21_currency_invalid"),
        "bad_unit": (lambda ast: ast.update(unit="1kg"), "e21_unit_invalid"),
        "bad_metadata": (lambda ast: ast.update(metadata=[]), "e21_metadata_not_mapping"),
        "bad_provenance": (lambda ast: ast.update(provenance={"origin": "somewhere"}), "e21_provenance_origin_invalid"),
        "bad_intents": (lambda ast: ast.update(intents="alpha"), "e21_intents_invalid"),
        "bad_condition": (lambda ast: ast.update(condition=[{"text": "x"}]), "e21_clause_source_missing"),
    }
    assert len(mutations) >= 12, "篡改类必须 ≥12"
    golden_atomics = world.golden_atomics()
    caught: dict[str, int] = {name: 0 for name in mutations}
    for case_id, atomic in golden_atomics:
        for name, (mutate, expected_code) in mutations.items():
            ast = world.golden_ast(atomic)
            mutate(ast)
            report = validate_ast(ast)
            if expected_code in _error_codes(report):
                caught[name] += 1
    missed = sorted(name for name, count in caught.items() if count == 0)
    assert missed == [], f"篡改未被拒: {missed}"


def test_validator_behaviour_is_data_driven_over_golden() -> None:
    cases = world.golden_cases()
    atomics = world.golden_atomics()
    assert len(cases) == 4 and len(atomics) == 20
    # 每条 atomic 都来自 manifest（不是测试里枚举的），且基线干净
    for case_id, atomic in atomics:
        report = validate_ast(world.golden_ast(atomic))
        assert report.ast_id == str(atomic["atomic_id"])
        assert report.errors == 0, case_id
    # 同一套篡改在 20 条上都必须报出同一条错误码（行为是数据的函数，不是 case 的函数）
    for _, atomic in atomics:
        ast = world.golden_ast(atomic)
        ast.pop("subject")
        assert "e21_subject_missing" in _error_codes(validate_ast(ast)), atomic["atomic_id"]
    # 上下文（condition/exceptions 数量、group、量词）不同的规则混在一起也互不影响
    combined = validate_batch([world.golden_ast(atomic) for _, atomic in atomics])
    assert combined.errors == 0
    assert len(combined.reports) == 20
    assert combined.ok is True


# ============================================================================
# 批次 C4：守卫加固（1 条）
# ============================================================================


def test_issue_messages_are_ascii_and_free_of_business_values() -> None:
    identifiers = world.golden_business_identifiers()
    asts = [world.golden_ast(atomic) for _, atomic in world.golden_atomics()]
    produced = []
    for ast in asts[:5]:
        ast = copy.deepcopy(ast)
        ast.pop("subject", None)
        ast["brand_new_field"] = 1
        ast["provenance"] = {"origin": "somewhere"}
        produced.append(validate_ast(ast))
    noisy = _valid_ast(
        statement="",
        currency="cny",
        unit="1kg",
        evidence_requirements=[_need("need.gamma_amount", object_type="gamma_record", field="gamma_amount")],
        metadata=[],
    )
    produced.append(validate_ast(noisy))
    issues = [issue for report in produced for issue in report.issues]
    assert issues
    value_bearing = {
        "e21_unknown_top_level_key",
        "e21_side_unknown_key",
        "e21_unknown_top_level_key",
        "e21_currency_invalid",
        "e21_unit_invalid",
        "e21_provenance_origin_invalid",
        "e21_warn_evidence_requirement_unmapped",
        "e21_intents_invalid",
    }
    for issue in issues:
        assert issue.message.isascii(), issue.message
        assert not any(identifier in issue.message for identifier in identifiers), issue.message
        if issue.rule_id in value_bearing:
            assert issue.details, (issue.rule_id, "业务值必须进 details 而不是 message")
    # details 里真的带上了业务值（否则问题无法定位）
    unknown_key = [
        issue for report in produced for issue in report.issues if issue.rule_id == "e21_unknown_top_level_key"
    ]
    assert unknown_key and unknown_key[0].details.get("key") == "brand_new_field"


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(world.run_standalone(globals(), label="RULE-IR-VALIDATORS"))
