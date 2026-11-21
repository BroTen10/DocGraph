# -*- coding: utf-8 -*-
"""Task E2.1：Canonical Rule AST v2 的**结构契约**测试（零 DB、零网络、零 LLM）。

两种运行方式都支持：

    backend/.venv/bin/python tests/rule_ir/test_schema.py                 # 独立脚本，零 DB
    backend/.venv/bin/python -m pytest tests/rule_ir/test_schema.py -q    # 需要 TEST_DATABASE_URL

文件按**提交批次**（E2.1 计划 §6）分段，便于分批提交时逐段落地：

- 批次 C1（11 条）：schema 白名单 / 版本、``rule_lifecycle_hash`` 再导出同一对象与
  搬迁前指纹、``canonicalize``/``canonical_json`` 行为、``is_legacy_projection``、三条领域中立守卫；
- 批次 C2（12 条）：词表对账、registry（49）、算子族、值域矩阵、义务白名单、
  ``structural_signature``、``resolve_side_type`` 推导顺序；
- 批次 C4（2 条）：守卫加固（数据驱动 + 有牙齿）。

分段约定：**只有 C1 需要的符号在模块顶部 import**；C2 段用到的符号在函数体内 import，
因此"删掉 C2/C4 段"即可得到 C1 提交版本，且仍能独立跑绿。
"""

from __future__ import annotations

import ast as py_ast
import copy
import sys
from decimal import Decimal
from pathlib import Path

import rule_ir_world as world

from app.rule_ir import (
    HASHED_AST_FIELDS,
    KNOWN_AST_FIELDS,
    ORDER_INSENSITIVE_AST_FIELDS,
    PROVENANCE_ORIGINS,
    SUPPORTED_SCHEMA_VERSIONS,
    UNHASHED_AST_FIELDS,
    canonicalize_ast,
    is_legacy_projection,
    structural_signature,
)
from app.rule_ir import AST_SCHEMA_VERSION as IR_AST_SCHEMA_VERSION
from app.rule_ir import canonical_json as ir_canonical_json
from app.services import rule_lifecycle_hash as legacy_hash

#: E2.1 C1 搬迁前的 sha256 基线（``git show 3dfd1b8`` 时期的实现对 23 条既有 AST 的实测值）。
#: C1 只搬定义位置、不得改行为：这张表把"逐字节不变"钉成可执行断言。
PRE_MOVE_AST_DIGESTS: tuple[tuple[str, str], ...] = (
    ("rule.dg_transport.policy#atomic.dg.un_number_required", "51697844ca16bd5abd92bc1480747d3680d7540ec4cc83ed32c0268dd3aada72"),
    ("rule.dg_transport.policy#atomic.dg.class_and_packing_group", "57c6ea0eb9d252acea1566a8bc601fe78a610622bd6ae657f928dc87da2c0c94"),
    ("rule.dg_transport.policy#atomic.dg.emergency_option", "168a399de677f0798d13379f12097a469474dfb520b42bbb6d37e3809495d873"),
    ("rule.dg_transport.policy#atomic.dg.net_weight_limit", "5d6d76b15e6d4d7c2be53ec9cb689da0ea4871425ae2e9779dc89de61e061997"),
    ("rule.edge.cases#atomic.edge.ambiguous", "4fc3a74de20818f73a7ae31dd4ff6c348a45f98ab59d79cfb33b4d815b4e273d"),
    ("rule.edge.cases#atomic.edge.terms_30_a", "73c1aeaa51b2705b8af5fa6dcd189a07462e8565c0ddd568f19ef0fce9bb73b4"),
    ("rule.edge.cases#atomic.edge.terms_45", "197e70d6d3b97ea5debde9723a13d51f5d00dab296d11a471fd2e205917e66c6"),
    ("rule.edge.cases#atomic.edge.terms_30_b", "73c1aeaa51b2705b8af5fa6dcd189a07462e8565c0ddd568f19ef0fce9bb73b4"),
    ("rule.edge.cases#atomic.edge.cross_block", "8c3c9feea87353938ae4723c75501810fc2fbeb2c1fe5c0de79cd0e2f6201455"),
    ("rule.edge.cases#atomic.edge.or_group", "7f4f7b18ef6505eb62221573c332e8d33188b4be098c258745e22b47ad632af5"),
    ("rule.edge.cases#atomic.edge.and_group", "3ddf3d4cb1229ae87b3e02fcd6c901e7e708a092310632928c0dc5ea76e7223d"),
    ("rule.edge.cases#atomic.edge.at_least_n", "3d9d3b117719c2459619fd2fff8a566e6eda636722b53cadcd1bb75a405e23cc"),
    ("rule.expense.policy#atomic.expense.finance_signature_conditional", "70ab9872d77c03f7385375c2decb56a2d9228d91bce6b109eb47e9600fe43aa3"),
    ("rule.expense.policy#atomic.expense.approval_level", "96d00035f3268597ed2b12e681b54f66388ae9131741bb41364363b230184a08"),
    ("rule.expense.policy#atomic.expense.submit_deadline", "52c06efadcf8dc0f620f7a0a4147f1c1cf09d689f6ab8526296ee88944ba9df5"),
    ("rule.expense.policy#atomic.expense.usd_note_required", "4a50c0fdb071b081c2bfe2db439bd58f65ba6d794b77048a2bea73020a1720b4"),
    ("rule.trade.reconcile#atomic.trade.amount_consistency", "28f15a02087983949dc721e016285fd49dae7999cb1e3639f73f38898a5ee4a5"),
    ("rule.trade.reconcile#atomic.trade.signature_required", "1e0811f11de41e0ea6264e863d478b320ad2b0323586b3aba80a7ad696825a95"),
    ("rule.trade.reconcile#atomic.trade.date_order", "1c8f0e31759d2541581bcc782ff501d0f2f5bf11837c95a08cf9cbbe1cadff2e"),
    ("rule.trade.reconcile#atomic.trade.docs_completeness", "acd1186e6fac6a2e715ca21024902ff11586b5a8419165d1349440bb5e9ae99d"),
    ("legacy_projection#A", "760d44a161dc686d9d576bbd7e61edda1b5b8b42f31307bd4ee83c0172f52508"),
    ("legacy_projection#A_prime", "7919c8242d9a39b4b638f58ed84413186134978cf47861252694f160c35ac0a4"),
    ("legacy_projection#B", "8c8d029e2e0f8830e241dcb2ff78589fa5c27bebda48f9e370d40642d782a0ad"),
)

RULE_IR_DIR = Path(world._BACKEND_DIR) / "app" / "rule_ir"
CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x3000, 0x303F),  # CJK 标点
    (0x3400, 0x4DBF),  # 扩展 A
    (0x4E00, 0x9FFF),  # 基本区
    (0xF900, 0xFAFF),  # 兼容表意
    (0xFF00, 0xFFEF),  # 全角
)


def _base_ast(**overrides) -> dict:
    return world.neutral_ast(**overrides)


# ============================================================================
# 守卫用扫描器（C1/C4 共用；测试侧工具，不是生产代码）
# ============================================================================


def rule_ir_modules() -> list[Path]:
    return sorted(RULE_IR_DIR.glob("*.py"))


def _docstring_nodes(tree: py_ast.AST) -> set[int]:
    """收集所有 docstring 常量节点的 id（守卫只约束**非 docstring**字符串）。"""

    skip: set[int] = set()
    for node in py_ast.walk(tree):
        if isinstance(node, (py_ast.Module, py_ast.ClassDef, py_ast.FunctionDef, py_ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if (
                body
                and isinstance(body[0], py_ast.Expr)
                and isinstance(body[0].value, py_ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                skip.add(id(body[0].value))
    return skip


def string_constants(path: Path) -> list[str]:
    tree = py_ast.parse(path.read_text(encoding="utf-8"))
    skip = _docstring_nodes(tree)
    return [
        node.value
        for node in py_ast.walk(tree)
        if isinstance(node, py_ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in skip
    ]


def contains_cjk(text: str) -> bool:
    return any(any(low <= ord(char) <= high for low, high in CJK_RANGES) for char in text)


def identifiers_in_text(text: str, identifiers: set[str]) -> list[str]:
    return sorted(identifier for identifier in identifiers if identifier in text)


# ============================================================================
# 批次 C1（提交 1）：单一规范化实现 + 领域中立守卫
# ============================================================================


def test_ast_v2_top_level_keys_match_whitelist() -> None:
    """① 白名单恰好 27 键；白名单外顶层键必须直接报错（不许静默忽略）。"""

    assert len(HASHED_AST_FIELDS) == 20, HASHED_AST_FIELDS
    assert len(UNHASHED_AST_FIELDS) == 7, UNHASHED_AST_FIELDS
    assert len(KNOWN_AST_FIELDS) == 27, sorted(KNOWN_AST_FIELDS)
    assert KNOWN_AST_FIELDS == frozenset(HASHED_AST_FIELDS) | frozenset(UNHASHED_AST_FIELDS)
    assert len(set(HASHED_AST_FIELDS)) == len(HASHED_AST_FIELDS)
    assert len(set(UNHASHED_AST_FIELDS)) == len(UNHASHED_AST_FIELDS)
    assert not set(HASHED_AST_FIELDS) & set(UNHASHED_AST_FIELDS)
    assert set(ORDER_INSENSITIVE_AST_FIELDS) <= set(HASHED_AST_FIELDS)

    mutated = _base_ast()
    mutated["extra_key"] = 1
    try:
        legacy_hash.hash_canonical_ast(mutated)
    except ValueError as exc:
        assert "extra_key" in str(exc)
    else:  # pragma: no cover - 守卫失败
        raise AssertionError("白名单外顶层键必须让 hash_canonical_ast 报错")


def test_rule_lifecycle_hash_reexports_are_identical_objects() -> None:
    """② 再导出必须是**同一对象**，且搬迁前后既有 AST 的 sha256 逐字节不变。"""

    assert legacy_hash.canonical_json is ir_canonical_json
    assert legacy_hash.AST_SCHEMA_VERSION is IR_AST_SCHEMA_VERSION
    assert legacy_hash.HASHED_AST_FIELDS is HASHED_AST_FIELDS
    assert legacy_hash.UNHASHED_AST_FIELDS is UNHASHED_AST_FIELDS
    assert legacy_hash.ORDER_INSENSITIVE_AST_FIELDS is ORDER_INSENSITIVE_AST_FIELDS

    digests = {label: legacy_hash.hash_canonical_ast(ast) for label, ast in world.ast_corpus()}
    expected = dict(PRE_MOVE_AST_DIGESTS)
    assert set(digests) == set(expected), "语料漂移：黄金集/legacy 投影条数与基线不一致"
    assert digests == expected, {
        label: (expected[label], digests[label]) for label in expected if digests[label] != expected[label]
    }


def test_schema_version_is_supported() -> None:
    """③ 版本受支持，且三处常量一致。"""

    assert SUPPORTED_SCHEMA_VERSIONS == ("2.0",)
    assert IR_AST_SCHEMA_VERSION in SUPPORTED_SCHEMA_VERSIONS
    assert legacy_hash.AST_SCHEMA_VERSION in SUPPORTED_SCHEMA_VERSIONS


def test_is_legacy_projection_detects_both_sources() -> None:
    """⑯ legacy 投影的两个来源（origin 前缀 / source_refs.source_key）都要识别，且不误判 compiler。"""

    for ast in world.legacy_projection_asts():
        assert is_legacy_projection(ast) is True
    for ast in world.golden_atomic_asts():
        assert is_legacy_projection(ast) is False

    by_origin = _base_ast()
    by_origin["provenance"] = {"origin": "legacy_backfill"}
    assert is_legacy_projection(by_origin) is True

    # origin 缺失时才回落到 source_key（E1.3/E1.4 投影没有 origin 或 origin=legacy_*）
    by_source_key = _base_ast()
    by_source_key["source_refs"] = [{"source_key": "rule.7", "chunk_index": 0}]
    assert is_legacy_projection(by_source_key) is True
    # origin 不可识别 → 同样回落
    unknown_origin = _base_ast()
    unknown_origin["provenance"] = {"origin": "somewhere"}
    unknown_origin["source_refs"] = [{"source_key": "rule.7", "chunk_index": 0}]
    assert is_legacy_projection(unknown_origin) is True

    compiler = _base_ast()
    compiler["provenance"] = {"origin": "compiler", "task": "e2.3"}
    assert is_legacy_projection(compiler) is False
    # origin 优先：compiler 产物即便误带 source_key 也不得被判成 legacy
    # （否则真正的 error 会被静默降级，且 legacy 专属判据会误报硬契约错误）
    compiler_with_source_key = _base_ast()
    compiler_with_source_key["provenance"] = {"origin": "compiler"}
    compiler_with_source_key["source_refs"] = [{"source_key": "rule.7", "chunk_index": 0}]
    assert is_legacy_projection(compiler_with_source_key) is False
    assert is_legacy_projection({}) is False
    assert is_legacy_projection(None) is False
    assert set(PROVENANCE_ORIGINS) == {
        "compiler",
        "clause_map",
        "legacy_shadow_import",
        "legacy_backfill",
        "human",
        "import",
    }


def test_rule_ir_contains_no_golden_business_identifiers() -> None:
    """⑰ 校验器不含贸易/报销/客户/单据名称等业务字面量（黄金集语料实读）。"""

    identifiers = world.golden_business_identifiers()
    assert len(identifiers) > 100, "守卫语料过小，失去约束力"
    offenders: list[str] = []
    for path in rule_ir_modules():
        text = path.read_text(encoding="utf-8")
        for identifier in identifiers_in_text(text, identifiers):
            offenders.append(f"{path.name}: {identifier}")
    assert offenders == [], f"rule_ir 不得含业务字面量: {offenders}"


def test_rule_ir_string_constants_are_ascii_only() -> None:
    """⑱ 错误消息必须纯 ASCII（业务值只能进 details）。"""

    offenders: list[str] = []
    for path in rule_ir_modules():
        for text in string_constants(path):
            if not text.isascii() or contains_cjk(text):
                offenders.append(f"{path.name}: {text!r}")
    assert offenders == [], f"rule_ir 的字符串常量（错误消息/词表）必须纯 ASCII: {offenders}"


def test_rule_ir_imports_are_stdlib_only() -> None:
    """⑲ rule_ir 是纯库：只 import stdlib（不得 import app.* / sqlalchemy / requests / pytest）。"""

    stdlib = set(sys.stdlib_module_names)
    offenders: list[str] = []
    for path in rule_ir_modules():
        tree = py_ast.parse(path.read_text(encoding="utf-8"))
        for node in py_ast.walk(tree):
            if isinstance(node, py_ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root not in stdlib:
                        offenders.append(f"{path.name}: import {alias.name}")
            elif isinstance(node, py_ast.ImportFrom):
                if node.level == 0:
                    root = (node.module or "").split(".")[0]
                    if root not in stdlib:
                        offenders.append(f"{path.name}: from {node.module} import ...")
                elif node.level > 1:
                    offenders.append(f"{path.name}: 越级相对 import level={node.level}")
    assert offenders == [], f"rule_ir 必须只 import stdlib + 包内相对导入: {offenders}"


def test_canonicalize_ast_is_idempotent_and_hash_preserving() -> None:
    """⑳ canonicalize 幂等、保哈希、不猜类型/不补形状（黄金集 + legacy 投影全量）。"""

    for label, ast in world.ast_corpus():
        canonical = canonicalize_ast(copy.deepcopy(ast))
        assert canonicalize_ast(copy.deepcopy(canonical)) == canonical, label
        assert legacy_hash.hash_canonical_ast(canonical) == legacy_hash.hash_canonical_ast(ast), label
        assert set(canonical) <= set(KNOWN_AST_FIELDS), label
        assert canonical.get("obligation") == ast.get("obligation"), label
        # 不补形状：可定位来源与证据需求原样保留（None 键按 canonical 语义丢弃，
        # evidence_requirements 只允许被**排序**）
        assert ir_canonical_json(canonical.get("source_refs")) == ir_canonical_json(
            ast.get("source_refs")
        ), label
        assert sorted(canonical.get("evidence_requirements") or [], key=ir_canonical_json) == sorted(
            ast.get("evidence_requirements") or [], key=ir_canonical_json
        ), label


def test_canonicalize_ast_folds_alias_drops_empty_and_sorts() -> None:
    """㉑ 折叠输入别名 predicate→operator、丢 None/{}/[]、evidence_requirements 排序。"""

    ast = _base_ast()
    ast["predicate"] = "gt"
    ast.pop("operator")
    ast["object"]["unit"] = None
    ast["condition"] = []
    ast["exceptions"] = [{}]
    ast["intents"] = []
    canonical = canonicalize_ast(ast)
    assert canonical["operator"] == "gt"
    assert "predicate" not in canonical
    assert "unit" not in canonical["object"]
    assert "condition" not in canonical
    assert "exceptions" not in canonical
    assert "intents" not in canonical

    both = _base_ast()
    both["predicate"] = "gt"
    assert canonicalize_ast(both)["operator"] == "le", "canonical 键胜出，别名不覆盖"
    assert "predicate" not in canonicalize_ast(both)

    ast = _base_ast()
    ast["evidence_requirements"] = [
        {"need_id": "need.zeta", "object_type": "alpha_record", "field": "alpha_amount"},
        {"need_id": "need.alpha", "object_type": "beta_record", "field": "beta_amount"},
    ]
    canonical = canonicalize_ast(copy.deepcopy(ast))
    expected_order = sorted(ast["evidence_requirements"], key=ir_canonical_json)
    assert canonical["evidence_requirements"] == expected_order, "证据需求按元素 canonical 形式排序"
    reversed_ast = {**ast, "evidence_requirements": list(reversed(ast["evidence_requirements"]))}
    assert legacy_hash.hash_canonical_ast(reversed_ast) == legacy_hash.hash_canonical_ast(ast)
    assert structural_signature(reversed_ast) == structural_signature(ast)


def test_canonical_json_identity_across_modules() -> None:
    """㉒a 生产侧只有一份 canonical_json（identity，不是等值）。"""

    assert legacy_hash.canonical_json is ir_canonical_json
    assert legacy_hash.canonical_json({"b": 1, "a": None}) == ir_canonical_json({"b": 1, "a": None})


def test_canonical_json_decimal_normalization() -> None:
    """㉒b 十进制规范化：29 位 Decimal 不撞哈希，0.50/1e2/400.0/bool 全部定点。"""

    big_a = "12345678901234567890123456789"  # 29 位，超出 decimal 默认 prec=28
    big_b = "12345678901234567890123456788"
    assert ir_canonical_json(Decimal(big_a)) == f'"{big_a}"'
    assert ir_canonical_json(Decimal(big_b)) == f'"{big_b}"'
    assert ir_canonical_json(Decimal(big_a)) != ir_canonical_json(Decimal(big_b))
    table = (
        (0, '"0"'),
        (0.0, '"0"'),
        (-0.0, '"0"'),
        (Decimal("-0.000"), '"0"'),
        (5.0, '"5"'),
        (0.50, '"0.5"'),
        (1e2, '"100"'),
        (400.0, '"400"'),
        (Decimal("0.05"), '"0.05"'),
        (True, "true"),
        (False, "false"),
        ("text", '"text"'),
        (None, "null"),
        ([], "[]"),
        ({}, "{}"),
    )
    for value, expected in table:
        assert ir_canonical_json(value) == expected, (value, expected)
    assert ir_canonical_json({"x": 400.0}) == ir_canonical_json({"x": 400})


# ============================================================================
# 批次 C2（提交 2）：operator registry + 类型系统
# ============================================================================


def test_vocabulary_matches_golden_schema() -> None:
    """④ 词表与 E0.2 黄金集词表逐一相等；registry 是黄金集算子的超集。"""

    import golden_schema as gs

    from app.rule_ir import (
        AGGREGATES,
        EXECUTION_HINTS,
        GROUP_KINDS,
        OBLIGATIONS,
        OPERATORS,
        QUANTIFIERS,
        TOLERANCE_TYPES,
    )
    from app.rule_ir.operators import OPERATOR_SPECS

    assert OBLIGATIONS == tuple(gs.OBLIGATIONS)
    assert QUANTIFIERS == tuple(gs.QUANTIFIERS)
    assert GROUP_KINDS == tuple(gs.GROUP_KINDS)
    assert EXECUTION_HINTS == tuple(gs.EXECUTION_HINTS)
    assert AGGREGATES == tuple(gs.AGGREGATES)
    assert TOLERANCE_TYPES == tuple(gs.TOLERANCE_TYPES)
    assert set(gs.OPERATORS) <= set(OPERATORS)
    assert gs.SEMANTIC_OPERATOR in OPERATORS
    for operator in gs.OPERATORS:
        assert operator in OPERATOR_SPECS, operator


def test_group_kind_to_logic_matches_models() -> None:
    """⑤ 组合语义映射对 models.GROUP_LOGICS（全单射）。"""

    from app.models.rule_lifecycle import GROUP_LOGICS

    from app.rule_ir import GROUP_KINDS, GROUP_KIND_TO_LOGIC

    assert set(GROUP_KIND_TO_LOGIC) == set(GROUP_KINDS)
    assert set(GROUP_KIND_TO_LOGIC.values()) == set(GROUP_LOGICS)
    assert len(set(GROUP_KIND_TO_LOGIC.values())) == len(GROUP_KIND_TO_LOGIC), "必须是单射"
    assert GROUP_KIND_TO_LOGIC == {"and": "all", "or": "any", "at_least": "at_least"}


def test_operator_registry_is_exact_primitive_aggregate_semantic_product() -> None:
    """⑥ registry == 18 基元 ∪ 30 聚合笛卡尔积 ∪ semantic，无野生项。"""

    from app.rule_ir import AGGREGATES, OPERATORS
    from app.rule_ir.operators import (
        AGGREGATE_COMPARISON_OPERATORS,
        OPERATOR_FAMILIES,
        OPERATOR_SPECS,
        PRIMITIVE_OPERATORS,
        operator_spec,
    )

    product = {
        f"{aggregate}_{comparison}"
        for aggregate in AGGREGATES
        for comparison in ("gt", "ge", "lt", "le", "eq", "ne")
    }
    assert set(AGGREGATE_COMPARISON_OPERATORS) == product
    assert len(AGGREGATE_COMPARISON_OPERATORS) == 30
    assert len(PRIMITIVE_OPERATORS) == 18
    assert set(OPERATORS) == set(PRIMITIVE_OPERATORS) | product | {"semantic"}
    assert len(OPERATORS) == 49
    assert len(set(OPERATORS)) == 49
    assert set(OPERATOR_SPECS) == set(OPERATORS)
    for name, spec in OPERATOR_SPECS.items():
        assert spec.family in OPERATOR_FAMILIES, name
        assert operator_spec(name) is spec, name
    assert operator_spec("not_in_registry_at_all") is None


def test_operator_families_partition_registry() -> None:
    """⑦ 每个算子恰属一族；族成员与算子清单一致。"""

    from app.rule_ir import OPERATORS
    from app.rule_ir.operators import (
        OPERATOR_FAMILIES,
        OPERATOR_SPECS,
        OPERATORS_BY_FAMILY,
        PRIMITIVE_OPERATORS,
    )

    assert set(OPERATORS_BY_FAMILY) == set(OPERATOR_FAMILIES)
    seen: list[str] = []
    for family in OPERATOR_FAMILIES:
        members = tuple(OPERATORS_BY_FAMILY[family])
        assert members, family
        for name in members:
            assert OPERATOR_SPECS[name].family == family, name
        seen.extend(members)
    assert sorted(seen) == sorted(OPERATORS), "每个算子必须恰属一族"
    for family in (
        "ordered_comparison",
        "tolerance_comparison",
        "date_order",
        "equality",
        "membership",
        "existence",
        "completeness",
    ):
        assert set(OPERATORS_BY_FAMILY[family]) <= set(PRIMITIVE_OPERATORS), family


def test_value_types_are_abstract_and_free_of_golden_identifiers() -> None:
    """⑧ 值域词表是值代数（可否排序/等值/集合/带单位币种），不含业务标识符。"""

    from app.rule_ir import TIME_UNITS, VALUE_TYPES

    assert VALUE_TYPES == (
        "money",
        "number",
        "quantity",
        "duration",
        "date",
        "datetime",
        "text",
        "identifier",
        "boolean",
        "signature",
        "entity_ref",
        "collection",
        "count",
    )
    assert len(set(VALUE_TYPES)) == 13
    identifiers = world.golden_business_identifiers()
    offenders = identifiers_in_text(" ".join(VALUE_TYPES + TIME_UNITS), identifiers)
    assert offenders == [], f"值域词表不得包含黄金集业务标识符: {offenders}"
    for unit in TIME_UNITS:
        assert unit.isascii() and unit.isalpha() and unit.islower(), unit


def test_operator_type_matrix_is_fully_defined() -> None:
    """⑨ 类型矩阵全定义：可比较算子必须给出两侧允许值域；聚合算子必须自洽。"""

    from app.rule_ir import AGGREGATES, VALUE_TYPES
    from app.rule_ir.operators import OPERATOR_SPECS

    for name, spec in OPERATOR_SPECS.items():
        if spec.type_checked:
            assert spec.left_types is not None, name
            assert spec.right_types is not None, name
        for side in (spec.left_types, spec.right_types):
            if side is not None:
                assert set(side) <= set(VALUE_TYPES), (name, side)
        if spec.imposes_value_type is not None:
            assert spec.imposes_value_type in VALUE_TYPES, name
        if spec.aggregate is not None:
            assert spec.aggregate in AGGREGATES, name
            assert name.startswith(f"{spec.aggregate}_"), name
        if spec.consumes_tolerance:
            assert spec.type_checked, name


def test_every_operator_is_allowed_for_some_obligation() -> None:
    """⑩ 义务→算子白名单覆盖全部 49 个算子，且约束符合计划 §3。"""

    from app.rule_ir import OBLIGATIONS, OPERATORS, OBLIGATION_ALLOWED_OPERATORS

    allowed: set[str] = set()
    for obligation in OBLIGATIONS:
        operators = OBLIGATION_ALLOWED_OPERATORS.get(obligation, frozenset())
        assert operators <= set(OPERATORS), obligation
        allowed |= set(operators)
    assert allowed == set(OPERATORS), sorted(set(OPERATORS) - allowed)
    assert "semantic" not in OBLIGATION_ALLOWED_OPERATORS["compare"]
    assert {"exists", "absent"} <= OBLIGATION_ALLOWED_OPERATORS["require"]
    assert "semantic" in OBLIGATION_ALLOWED_OPERATORS["require"]
    assert OBLIGATION_ALLOWED_OPERATORS["semantic"] == frozenset({"semantic"})
    assert OBLIGATION_ALLOWED_OPERATORS["prohibit"] == frozenset(
        {"absent", "not_in", "not_contains", "ne", "distinct_from", "semantic"}
    )
    assert "gt" not in OBLIGATION_ALLOWED_OPERATORS["prohibit"]
    assert {"exists", "complete"} <= OBLIGATION_ALLOWED_OPERATORS["complete"]
    assert "count_ge" in OBLIGATION_ALLOWED_OPERATORS["complete"]
    assert "sum_ge" not in OBLIGATION_ALLOWED_OPERATORS["complete"]


def test_structural_signature_is_stable_and_sensitive() -> None:
    """⑪ 签名稳定（同输入同签名）且敏感（结构变→签名变）。"""

    base = _base_ast()
    assert structural_signature(base) == structural_signature(copy.deepcopy(base))
    assert len(structural_signature(base)) == 64
    insensitive = {
        "statement": "changed statement",
        "atomic_id": "atomic.other",
        "provenance": {"origin": "compiler"},
        "candidate_no": 7,
        "source_refs": [{"source_key": "x", "chunk_index": 3}],
        "metadata": {"note": "x"},
    }
    assert structural_signature({**base, **insensitive}) == structural_signature(base)
    sensitive_cases = {
        "object.literal": {**base, "object": {"literal": 12}},
        "object.field": {**base, "object": {"object_type": "beta_record", "field": "other_field"}},
        "subject": {**base, "subject": {"object_type": "alpha_record", "field": "other_field"}},
        "obligation": {**base, "obligation": "require"},
        "operator": {**base, "operator": "lt"},
        "condition": {**base, "condition": [{"text": "cond", "source_refs": [{"source": "s", "block": "b"}]}]},
        "exceptions": {**base, "exceptions": [{"text": "exc", "source_refs": [{"source": "s", "block": "b"}]}]},
        "quantifier": {**base, "quantifier": "all"},
        "at_least_n": {**base, "quantifier": "at_least", "at_least_n": 1},
        "aggregate": {**base, "aggregate": "sum"},
        "currency": {**base, "currency": "CNY"},
        "unit": {**base, "unit": "day"},
        "tolerance": {**base, "tolerance": {"type": "relative", "value": 0.5}},
        "group_kind": {**base, "group_id": "group.alpha", "group_kind": "and"},
    }
    for label, mutated in sensitive_cases.items():
        assert structural_signature(mutated) != structural_signature(base), label


def test_structural_signature_matches_golden_dedup_expectations() -> None:
    """⑫ 黄金集 duplicate 对同签名、conflict/distinct 对不同签名（数据驱动）。"""

    expectations = world.golden_dedup_expectations()
    signatures = {
        str(atomic["atomic_id"]): structural_signature(world.golden_ast(atomic))
        for _, atomic in world.golden_atomics()
    }
    for left, right in expectations["duplicate_pairs"]:
        assert signatures[left] == signatures[right], (left, right)
    for bucket in ("conflict_pairs", "distinct_pairs"):
        for left, right in expectations[bucket]:
            assert signatures[left] != signatures[right], (bucket, left, right)
    expected_groups = sorted(sorted(pair) for pair in expectations["duplicate_pairs"])
    assert sorted(world.golden_duplicate_signature_groups()) == expected_groups


def test_comparable_type_groups_define_the_compatibility_matrix() -> None:
    """⑨b 类型相容矩阵：同型相容、金额~数字 / 日期~时刻同组、金额与签字异类。"""

    from app.rule_ir import (
        COLLECTION_VALUE_TYPES,
        COMPARABLE_TYPE_GROUPS,
        EQUALITY_VALUE_TYPES,
        ORDERABLE_VALUE_TYPES,
        VALUE_TYPES,
        types_compatible,
    )

    assert ORDERABLE_VALUE_TYPES <= set(VALUE_TYPES)
    assert EQUALITY_VALUE_TYPES <= set(VALUE_TYPES)
    assert COLLECTION_VALUE_TYPES <= set(VALUE_TYPES)
    for group in COMPARABLE_TYPE_GROUPS:
        assert group <= set(VALUE_TYPES), group
        assert len(group) >= 2, "可比分组至少要两个成员"
    table = {
        ("money", "money"): True,
        ("money", "number"): True,
        ("number", "money"): True,
        ("date", "datetime"): True,
        ("money", "signature"): False,
        ("signature", "money"): False,
        ("quantity", "duration"): False,
        ("count", "collection"): False,
        ("text", "identifier"): False,
    }
    for (left, right), expected in table.items():
        assert types_compatible(left, right) is expected, (left, right)


def test_operator_type_rules_match_documented_semantics() -> None:
    """⑨c 类型规则的**内容**：日期施加 / 容差币种 / 聚合前缀 / 集合左侧。"""

    from app.rule_ir import COLLECTION_VALUE_TYPES, OPERATORS
    from app.rule_ir.operators import OPERATOR_SPECS

    for name in OPERATORS:
        spec = OPERATOR_SPECS[name]
        if spec.family == "date_order":
            assert spec.imposes_value_type == "date", name
        if spec.family == "aggregate_comparison":
            assert spec.aggregate is not None and name.startswith(f"{spec.aggregate}_"), name
            assert spec.type_checked, name
        if spec.family == "semantic":
            assert not spec.type_checked, name
        if spec.family == "existence":
            assert not spec.type_checked and spec.left_types is None, name
        if spec.family in ("ordered_comparison", "equality", "date_order"):
            assert spec.requires_same_type, name
        if spec.family == "membership":
            assert spec.left_types == frozenset({"text", "collection"}), name
        if spec.family == "completeness":
            assert spec.left_types == COLLECTION_VALUE_TYPES, name
    tolerance = OPERATOR_SPECS["within_tolerance"]
    assert tolerance.consumes_tolerance and tolerance.requires_same_currency and tolerance.type_checked
    ordered = OPERATOR_SPECS["le"]
    assert ordered.consumes_tolerance and not ordered.requires_same_currency
    assert OPERATOR_SPECS["eq"].requires_same_type and not OPERATOR_SPECS["eq"].consumes_tolerance


def test_resolve_side_type_follows_documented_precedence() -> None:
    """㉕ 类型推导顺序：value_type → unit → aggregate → literal → currency → 算子施加。"""

    from app.rule_ir import TIME_UNITS, resolve_side_type
    from app.rule_ir.operators import operator_spec

    declared = resolve_side_type({"object_type": "alpha_record", "value_type": "signature", "unit": "day"})
    assert declared.value_type == "signature" and declared.source == "declared"
    assert resolve_side_type({"unit": TIME_UNITS[0]}).value_type == "duration"
    assert resolve_side_type({"unit": "zzz_unit"}).value_type == "quantity"
    assert resolve_side_type({"aggregate": "count"}).value_type == "count"
    assert resolve_side_type({"aggregate": "sum"}).value_type == "number"
    assert resolve_side_type({"aggregate": "avg"}).value_type == "number"
    assert resolve_side_type({"literal": ["a", "b"]}).value_type == "collection"
    assert resolve_side_type({"literal": True}).value_type == "boolean"
    assert resolve_side_type({"literal": 1.5}).value_type == "number"
    assert resolve_side_type({"literal": 1.5}, currency="CNY").value_type == "money"
    assert resolve_side_type({"literal": "some text"}).value_type == "text"
    assert resolve_side_type({}, currency="CNY").value_type == "money"
    assert resolve_side_type({}, operator=operator_spec("not_later_than")).value_type == "date"
    assert resolve_side_type({}, operator=operator_spec("le")).value_type is None
    assert resolve_side_type({}).value_type is None
    assert resolve_side_type({}).source == "unknown"


# ============================================================================
# 批次 C4（提交 4）：守卫加固——数据驱动 + 有牙齿
# ============================================================================


def test_business_identifier_guard_is_data_driven_and_has_teeth() -> None:
    """㉓ 业务字面量守卫必须真的取自 manifest，且能抓到种进去的字面量。"""

    identifiers = world.golden_business_identifiers()
    rule_case_ids = {str(case["id"]) for case in world.golden_cases()}
    atomic_ids = {str(atomic["atomic_id"]) for _, atomic in world.golden_atomics()}
    need_ids = {
        str(need["need_id"]) for _, atomic in world.golden_atomics() for need in atomic["evidence_requirements"]
    }
    assert rule_case_ids <= identifiers and len(rule_case_ids) == 4
    assert atomic_ids <= identifiers and len(atomic_ids) == 20
    assert need_ids <= identifiers and len(need_ids) >= 20
    assert sum(1 for identifier in identifiers if identifier.isascii()) >= 100
    sample = sorted(atomic_ids)[0]
    planted = identifiers_in_text(f"RULE_IDS = ('{sample}',)", identifiers)
    assert sample in planted, "守卫抓不到种进去的业务标识符（没有牙齿）"
    assert identifiers_in_text("no literals here", identifiers) == []
    assert contains_cjk("纯 ASCII 扫描") and not contains_cjk("ascii only")


def test_cjk_guard_covers_all_modules_and_has_teeth() -> None:
    """㉔ CJK 守卫覆盖全部模块、且常量抽取器与判定函数都有牙齿。"""

    modules = rule_ir_modules()
    assert {path.name for path in modules} >= {
        "__init__.py",
        "canonicalize.py",
        "schema.py",
        "operators.py",
        "validators.py",
    }
    for path in modules:
        assert string_constants(path), f"{path.name} 没有任何字符串常量，守卫失去意义"
    assert contains_cjk("中文字符串")
    assert not contains_cjk("e21_subject_missing")
    constants = string_constants(RULE_IR_DIR / "schema.py")
    assert any(item == "schema_version" for item in constants), "常量抽取器失效"


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(world.run_standalone(globals(), label="RULE-IR-SCHEMA"))
