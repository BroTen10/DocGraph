# -*- coding: utf-8 -*-
"""Task E2.1 的共享测试底座（零 DB、零网络、零 LLM）。

本文件名不符合 ``pytest.ini`` 的 ``python_files``（``test_*.py`` / ``*_test.py`` /
``acceptance_*.py``），因此**不会被 pytest 收集**；两个测试文件直接
``import rule_ir_world`` 复用同一套夹具，故都可单独运行：

    backend/.venv/bin/python tests/rule_ir/test_schema.py        # 独立脚本，零 DB
    backend/.venv/bin/python tests/rule_ir/test_validators.py    # 独立脚本，零 DB

为什么必须自带独立入口：``tests/conftest.py`` 在缺 ``TEST_DATABASE_URL``（或 DSN
不以 ``_test`` 结尾）时会 ``pytest.exit(2)``，直接 ``python tests/rule_ir/test_x.py``
不会加载 conftest，因此可以零 DB 运行；本模块复制 ``tests/test_golden_manifest.py``
的 ``main()`` + ``_discover`` 模式，保证两种入口行为一致。

语料来源（**不得在测试里另抄一份业务数据**）：

1. **E0.2 黄金集**：``tests/golden/manifest.yaml`` 的 ``expect.atomic_rules``
   （20 条原子规则）——硬验收锚点，经 ``golden_atomic_asts()`` 逐条注入
   ``schema_version="2.0"``（manifest 不写该键，见 E2.1 计划 §7）；
2. **E1.3 影子投影**：直接复用 ``tests/test_rule_shadow_adapter.py`` 的
   Tier A / A′ / B 视图与 ``project_legacy_rule``，保证 legacy 语料不漂移；
3. 其余用例的 AST 由测试文件就地构造（领域中立词：alpha/beta/gamma…）。
"""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
import traceback
from pathlib import Path
from typing import Any, Callable, Mapping

import pytest  # noqa: F401  （供 run_standalone 识别 pytest.skip.Exception）

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parents[1]
_BACKEND_DIR = _REPO_ROOT / "backend"
_TESTS_DIR = _REPO_ROOT / "tests"
_GOLDEN_DIR = _TESTS_DIR / "golden"

for _candidate in (str(_BACKEND_DIR), str(_TESTS_DIR), str(_GOLDEN_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

GOLDEN_SCHEMA_VERSION = "2.0"

#: ``structural_signature`` 覆盖的顶层键（E2.1 计划 §5）——与生产实现解耦的**测试侧**清单，
#: 用来验证"statement/atomic_id/source_refs/provenance 不影响、object.literal 影响"。
SIGNATURE_FIELDS: tuple[str, ...] = (
    "subject",
    "object",
    "obligation",
    "operator",
    "condition",
    "exceptions",
    "quantifier",
    "at_least_n",
    "aggregate",
    "currency",
    "unit",
    "tolerance",
    "group_kind",
)


# ============================================================================
# 黄金集
# ============================================================================


def golden_manifest() -> dict[str, Any]:
    """加载 E0.2 manifest（唯一预期真相源）。"""

    import golden_schema as gs

    return gs.load_manifest()


def golden_cases() -> list[dict[str, Any]]:
    return [case for case in golden_manifest()["cases"] if case.get("expect", {}).get("atomic_rules")]


def golden_atomics() -> list[tuple[str, dict[str, Any]]]:
    """``(case_id, atomic)`` 列表（按 manifest 顺序）。"""

    out: list[tuple[str, dict[str, Any]]] = []
    for case in golden_cases():
        for atomic in case["expect"]["atomic_rules"]:
            out.append((str(case["id"]), copy.deepcopy(atomic)))
    return out


def golden_atomic_asts() -> list[dict[str, Any]]:
    """黄金集 20 条 atomic rule 的 AST（只注入 ``schema_version``）。"""

    return [golden_ast(atomic) for _, atomic in golden_atomics()]


def golden_ast(atomic: Mapping[str, Any]) -> dict[str, Any]:
    """把 manifest 里的 atomic rule 变成可校验 AST（**只**注入 schema_version）。"""

    ast = copy.deepcopy(dict(atomic))
    ast["schema_version"] = GOLDEN_SCHEMA_VERSION
    # manifest 里显式的 null 在 AST 里等价于"没有该键"（canonicalize 会丢空）。
    return {key: value for key, value in ast.items() if value is not None}


def golden_dedup_expectations() -> dict[str, list[list[str]]]:
    """按 (duplicate, conflict, distinct) 聚合金合集声明的 atomic_id 对。"""

    out: dict[str, list[list[str]]] = {"duplicate_pairs": [], "conflict_pairs": [], "distinct_pairs": []}
    for case in golden_cases():
        dedup = case["expect"].get("dedup_conflict") or {}
        for key in out:
            for pair in dedup.get(key) or []:
                out[key].append([str(pair[0]), str(pair[1])])
    return out


def golden_business_identifiers() -> set[str]:
    """黄金集里的**业务标识符**（case/source/atomic/group/need id 与 object_type/field/literal 值）。

    这是"校验器不含业务字面量"守卫的语料：``backend/app/rule_ir/*.py`` 里出现任何一个都算违规。
    过滤规则（都是**值**而非词表的一部分，且不构成领域字面量）：

    - 纯数字字面量（``400`` / ``30`` 这类阈值是规则的**值**，不是词汇）；
    - 领域中立结构词表里的值（算子 / 义务 / 量词 / 聚合 / 单位这类**本来就该在代码里**的常量，
      见 E2.1 计划 §3 的 ``TIME_UNITS`` 与 registry）。

    保留 id、``object_type``、``field``、字符串 ``literal``——这些才是"贸易/报销/单据"业务词。
    """

    import golden_schema as gs

    structural_vocabulary = (
        set(gs.OBLIGATIONS)
        | set(gs.QUANTIFIERS)
        | set(gs.GROUP_KINDS)
        | set(gs.EXECUTION_HINTS)
        | set(gs.AGGREGATES)
        | set(gs.TOLERANCE_TYPES)
        | set(gs.OPERATORS)
        | {gs.SEMANTIC_OPERATOR}
    )
    identifiers: set[str] = set()
    for case in golden_manifest()["cases"]:
        identifiers.add(str(case["id"]))
        for source in case["sources"]:
            identifiers.add(str(source["id"]))
        for atomic in (case.get("expect") or {}).get("atomic_rules") or []:
            identifiers.add(str(atomic["atomic_id"]))
            if atomic.get("group_id"):
                identifiers.add(str(atomic["group_id"]))
            for need in atomic.get("evidence_requirements") or []:
                identifiers.add(str(need["need_id"]))
            for side_key in ("subject", "object"):
                side = atomic.get(side_key) or {}
                for field_key in ("object_type", "doc_type", "field"):
                    if side.get(field_key):
                        identifiers.add(str(side[field_key]))
                literal = side.get("literal")
                if isinstance(literal, list):
                    identifiers.update(str(item) for item in literal)
                elif isinstance(literal, str):
                    identifiers.add(literal)
    return {
        identifier
        for identifier in identifiers
        if identifier
        and not identifier.isdigit()
        and identifier not in structural_vocabulary
    }


def golden_duplicate_signature_groups() -> list[list[str]]:
    """黄金集里**结构签名相同**的 atomic 分组（测试侧用 canonical JSON 复算，不依赖生产实现）。"""

    groups: dict[str, list[str]] = {}
    for _, atomic in golden_atomics():
        payload = {
            key: atomic.get(key)
            for key in SIGNATURE_FIELDS
            if atomic.get(key) is not None
        }
        signature = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        groups.setdefault(signature, []).append(str(atomic["atomic_id"]))
    return [sorted(ids) for ids in groups.values() if len(ids) > 1]


# ============================================================================
# E1.3 影子投影（legacy 语料，复用既有视图工厂，避免语料漂移）
# ============================================================================

_SHADOW_VIEWS_MODULE = "docgraph_e13_shadow_adapter_views"


def _shadow_adapter_views() -> Any:
    """按**唯一模块名**加载 ``tests/test_rule_shadow_adapter.py``（不参与 pytest 收集命名）。"""

    module = sys.modules.get(_SHADOW_VIEWS_MODULE)
    if module is None:
        spec = importlib.util.spec_from_file_location(
            _SHADOW_VIEWS_MODULE, _TESTS_DIR / "test_rule_shadow_adapter.py"
        )
        if spec is None or spec.loader is None:  # pragma: no cover - 环境损坏
            raise RuntimeError("无法加载 E1.3 影子适配器测试视图")
        module = importlib.util.module_from_spec(spec)
        sys.modules[_SHADOW_VIEWS_MODULE] = module
        spec.loader.exec_module(module)
    return module


def legacy_projections() -> list[Any]:
    """Tier A / A′ / B 三条旧规则的 ``LegacyRuleProjection``（E1.3 投影）。"""

    views = _shadow_adapter_views()
    from app.services.rule_shadow_adapter import project_legacy_rule

    artifact_id = views.ARTIFACT_ID
    run_id = views.RUN_ID
    return [
        project_legacy_rule(factory(), artifact_id=artifact_id, run_id=run_id)
        for factory in (views._tier_a_view, views._tier_a_prime_view, views._tier_b_view)
    ]


def legacy_projection_asts() -> list[dict[str, Any]]:
    return [copy.deepcopy(projection.canonical_ast) for projection in legacy_projections()]


def legacy_tier_ids() -> list[str]:
    return [
        str(ast.get("metadata", {}).get("legacy_schema", {}).get("tier"))
        for ast in legacy_projection_asts()
    ]


# ============================================================================
# AST 语料（哈希不变性取证 / 组合夹具）
# ============================================================================


def ast_corpus() -> list[tuple[str, dict[str, Any]]]:
    """``(label, ast)``：黄金集 20 条 + E1.3 三条 legacy 投影。"""

    corpus: list[tuple[str, dict[str, Any]]] = []
    for case_id, atomic in golden_atomics():
        corpus.append((f"{case_id}#{atomic['atomic_id']}", golden_ast(atomic)))
    for tier, ast in zip(legacy_tier_ids(), legacy_projection_asts()):
        corpus.append((f"legacy_projection#{tier}", ast))
    return corpus


# ============================================================================
# 领域中立 AST 夹具（两个测试文件共用，避免再抄一份）
# ============================================================================


def neutral_ast(**overrides: Any) -> dict[str, Any]:
    """一份结构完整、**不含任何业务字面量**的可校验 AST。

    词表全部取结构常量（``object_type`` / ``field`` / ``need_id`` 用 alpha/beta 这类占位词），
    两侧显式声明 ``value_type``，因此它既能当"绿"基线（0 error），也能安全地做篡改实验。
    """

    ast: dict[str, Any] = {
        "schema_version": GOLDEN_SCHEMA_VERSION,
        "statement": "alpha must not exceed beta",
        "subject": {"object_type": "alpha_record", "field": "alpha_amount", "value_type": "number"},
        "object": {"object_type": "beta_record", "field": "beta_amount", "value_type": "number"},
        "obligation": "compare",
        "operator": "le",
        "condition": [],
        "exceptions": [],
        "quantifier": "one",
        "unit": "kg",
        "evidence_requirements": [
            {"need_id": "need.alpha_amount", "object_type": "alpha_record", "field": "alpha_amount"},
            {"need_id": "need.beta_amount", "object_type": "beta_record", "field": "beta_amount"},
        ],
        "execution_hint": "deterministic",
        "atomic_id": "atomic.alpha_limit",
        "source_refs": [{"source": "src.alpha", "block": "b1", "text_sha256": "a" * 64}],
    }
    ast.update(overrides)
    return ast


# ============================================================================
# 独立脚本入口（照抄 tests/test_golden_manifest.py 的 main() + _discover 模式）
# ============================================================================


def run_standalone(namespace: Mapping[str, Any], *, label: str = "RULE-IR") -> int:
    functions: list[Callable[[], None]] = [
        value
        for name, value in sorted(namespace.items())
        if name.startswith("test_") and callable(value)
    ]
    failures: list[str] = []
    passed = skipped = 0
    for function in functions:
        name = function.__name__
        try:
            function()
        except pytest.skip.Exception as exc:  # type: ignore[attr-defined]
            skipped += 1
            print(f"[SKIP] {name} -> {exc}")
        except Exception as exc:  # noqa: BLE001 - 独立脚本需要打印全部失败
            failures.append(name)
            print(f"[FAIL] {name} -> {exc}")
            traceback.print_exc()
        else:
            passed += 1
            print(f"[PASS] {name}")
    print(f"[{label}] passed={passed} skipped={skipped} failed={len(failures)}")
    if failures:
        print("失败用例: " + ", ".join(failures))
    return 1 if failures else 0
