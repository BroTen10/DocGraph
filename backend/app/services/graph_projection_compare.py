# -*- coding: utf-8 -*-
"""Task E3.4：双图 shadow 对比与切换门禁（C1–C4 的服务侧）。

**一句话**：把"新图谱（版本图）"与"旧图谱（legacy 图）"在同一批事实下比一遍，把每一条
差异**结构化落库**；切换门禁机械读取这个结论——**没有 passed 结论就不许把
``graph.projection_v2_mode`` 打到 canary/on**。

## 门禁拆两条并列（R1 裁决，最重要）

- **(A) V2 覆盖 100%（永不扣除）**：分母 = 黄金集 ``kind: rule`` case 的
  ``expect.atomic_rules[].atomic_id`` 全集（键空间 ``v2.<atomic_id>``）。任何关键规则在
  版本的**计划行 / 投影产物 / 已写图**里缺失 ⇒ **直接阻断**（``rule_coverage_incomplete``）。
  这是"证明没漏规则"的**唯一实质门**。
- **(B) legacy 兼容扣除后 100%**：``legacy_expressible=false`` 的规则**只在 legacy 子分母**
  里扣除（``legacy_denominator = 分母 - 扣除数``；黄金集今天 20 - 15 = 5，5/5 pass）。

> **边界（必须明写，不得藏）**：E3.4 只能证明"**V2 图不漏规则 + 例外显式记账**"，**不能
> 证明"不少审"**——旧引擎对同一批规则是否给出同样结论，要等 **E5** 的计划驱动判定。
> Tier B（review 黄金集的 ``expect.verdicts``）在 E5 之前无法机械复算，因此显式登记
> ``cases_skipped[{reason_code: "golden_review_live_gated"}]``，**不伪造通过**（R2）。

## 豁免清单是数据，且双重对账（Q3）

``legacy_expressible_false[]`` 写在 ``tests/golden/manifest.yaml`` 的 ``projection_gate``
块里，由 ``scripts/update_projection_gate.py`` **按实测产出**（不得手写）。门禁侧做
**双向**对账，任一方向有漂移都 blocking：

- census 有而 manifest 无 ⇒ ``exemption_missing_in_manifest``（有例外被藏起来了）；
- manifest 有而 census 已可表达 ⇒ ``exemption_stale``（豁免过期，分母被少扣了）。

## fail-closed（Q4）

``unexplained_diff_total > 0`` ⇒ **blocked**。LLM 解释**默认关闭**（不是为了省 Token，
而是机械可复算优先）：开启时必须过**机械引用门**（``evidence_refs`` 全部能在库/图里解析）
才记 ``verified=True``，否则**保持 unexplained**——**绝不冒充有解释**（与 E2.5 的
``undecided`` 同口径）。

## 零写图（对比服务不可写 V2 图）

本模块**不调用任何** ``write_*`` / ``clear_*`` / ``delete_*``：它只 ``get_graph_data`` 与
``get_*_relationships`` 读；``allow_v2_write`` 一次都不出现。Neo4j 不可达 ⇒ 报告
``insufficient_data``（``read_failed``），**不抛 500**。

## 报告 schema（``graph_projection_compare/1``）

见 :func:`compose_report` 的返回结构；``report_hash = sha256(canonical_json(报告去掉
generated_at / report_hash))``，因此同输入重跑同哈希（可复算、可对账）。
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models.graph_projection_comparison import (
    COMPARE_SCHEMA_VERSION,
    COMPARISON_STATUSES,
    MAX_STORED_DIFFS,
    GraphProjectionComparison,
)
from ..models.rule_lifecycle import RuleSetVersion
from ..rule_ir.canonicalize import canonical_json
from . import rule_execution_compiler as compiler
from . import rule_graph_projector as projector
from . import versioned_graph_service as vgs

logger = logging.getLogger(__name__)

#: 门禁三态（真源在模型模块；这里再导出给服务/路由/测试共用）。
GATE_PASSED, GATE_BLOCKED, GATE_INSUFFICIENT = COMPARISON_STATUSES

#: 本任务 id（进报告，便于"这份结论是谁产的"）。
COMPARE_TASK_ID = "E3.4"

#: 关键规则分母的来源与键格式（Q3b：写进 manifest 的 ``projection_gate`` 块）。
DENOMINATOR_SOURCE = "manifest.kind_rule.atomic_rules.atomic_id"
DENOMINATOR_KEY_FORMAT = "v2.{atomic_id}"

#: **运行时**分母来源：被问版本自身的 plan rows（Lead 裁决 2026-11-22：切换门禁必须问
#: "**这个版本**有没有漏规则"，不能拿规范黄金集去挡真实租户版本）。
VERSION_DENOMINATOR_SOURCE = "version_plan_rows.atomic_id"

#: 门禁的两种**分母作用域**（同一套合取，输入来源不同）：
#:
#: - ``golden_manifest``：CI / manifest 门禁（``scripts/update_projection_gate.py --check``
#:   与黄金集用例）。分母 = 黄金集 20 条 ``atomic_id``；豁免清单与 semantic 声明取自
#:   ``manifest.projection_gate``；**双重对账**在这一档生效（``exemption_missing_in_manifest``
#:   / ``exemption_stale``）。它证明"**规范规则集**不被漏掉"。
#: - ``version_plan_rows``：**运行时**切换门禁（端点路径，``manifest=None``）。分母 = 被问
#:   版本自身 plan rows 的 ``atomic_id`` 全集；豁免/semantic 声明由该版本 census 自证。
#:   它证明"**这个版本**的计划事实逐条进了图 + 例外显式记账"。
GATE_SCOPE_GOLDEN = "golden_manifest"
GATE_SCOPE_VERSION = "version_plan_rows"
GATE_SCOPES: tuple[str, ...] = (GATE_SCOPE_GOLDEN, GATE_SCOPE_VERSION)

#: 运行时作用域下"例外原因码不在闭集"的阻断码（自证口径的"显式记账"门）。
REASON_EXEMPTION_REASON_UNKNOWN = "exemption_reason_unknown"

#: ``explain.verification`` 词表（``verified=True`` 的**来源**必须可区分）。
VERIFICATION_CLOSED_REASON = "mechanical_closed_reason"
#: 计划书 Q4 的字面量：LLM 解释**过了机械引用门**才记这个值。
VERIFICATION_LLM = "llm_verified"
VERIFICATION_MECHANICAL_REFS = "mechanical_reference_gate"
VERIFICATION_CONFIRMED = "confirmed_by_resolution_decision"
VERIFICATION_UNRESOLVED = "unresolved"

#: LLM 解释可引用的**事实种类**（闭集；未知 kind 一律拒绝 ⇒ 保持 unexplained）。
EXPLAIN_REF_KINDS: tuple[str, ...] = (
    "plan_hash",
    "graph_edge",
    "skipped_reason",
    "rule_key",
)

#: Tier B 在 E5 之前无法机械复算（R2）：显式登记，不伪造通过。
VERDICT_TIER_A = "tier_a_edge_driven_synthetic"
VERDICT_TIER_B = "tier_b_golden_review_verdicts"
REASON_GOLDEN_REVIEW_LIVE_GATED = "golden_review_live_gated"

#: 场景数据源（``<相对仓库根的 .py 路径>:<变量名>``）——**数据**，由 manifest 声明；
#: 运行器是通用的（不写死任何业务分支，红线 1/5）。
DEFAULT_SCENARIO_SOURCE = "tests/minimal_test_set.py:SCENARIOS"

# ---------------------------------------------------------------------------
# 阻断理由码（``gate.reason_codes``）
# ---------------------------------------------------------------------------
REASON_RULE_COVERAGE_INCOMPLETE = "rule_coverage_incomplete"
REASON_LEGACY_COVERAGE_INCOMPLETE = "legacy_coverage_incomplete"
REASON_NODE_COVERAGE_INCOMPLETE = "node_coverage_incomplete"
REASON_PLAN_ROWS_MISSING = "plan_rows_missing"
REASON_PLAN_SET_HASH_MISMATCH = "plan_set_hash_mismatch"
REASON_NON_EXECUTABLE_PRESENT = "non_executable_plan_present"
REASON_UNDECLARED_SEMANTIC = "undeclared_semantic_plan"
REASON_EXEMPTION_MISSING = "exemption_missing_in_manifest"
REASON_EXEMPTION_STALE = "exemption_stale"
REASON_UNEXPLAINED_DIFF = "unexplained_diff"
REASON_DIFFS_TRUNCATED = "diffs_truncated"
REASON_LEGACY_DRIFT = "legacy_drift"
REASON_VERDICT_CASES_INSUFFICIENT = "verdict_cases_insufficient"
REASON_VERSION_GRAPH_FALLBACK = "version_graph_fallback"

# ---------------------------------------------------------------------------
# ``insufficient_data`` 专用码（**不是** blocked：缺输入就没结论，门禁一律不放行）
# ---------------------------------------------------------------------------
REASON_NO_PUBLISHED_VERSION = "no_published_version"
REASON_LEGACY_GRAPH_MISSING = "legacy_graph_missing"
REASON_PROJECTION_NOT_READY = "projection_not_ready"
REASON_READ_FAILED = "read_failed"
REASON_MANIFEST_UNAVAILABLE = "manifest_unavailable"
REASON_NO_VERDICT_COMPARISON_INPUT = "no_verdict_comparison_input"

#: 阻断码白名单（报告里的 ``gate.reason_codes`` 只能来自它）。
BLOCKING_REASON_CODES: frozenset[str] = frozenset(
    {
        REASON_RULE_COVERAGE_INCOMPLETE,
        REASON_LEGACY_COVERAGE_INCOMPLETE,
        REASON_NODE_COVERAGE_INCOMPLETE,
        REASON_PLAN_ROWS_MISSING,
        REASON_PLAN_SET_HASH_MISMATCH,
        REASON_NON_EXECUTABLE_PRESENT,
        REASON_UNDECLARED_SEMANTIC,
        REASON_EXEMPTION_MISSING,
        REASON_EXEMPTION_REASON_UNKNOWN,
        REASON_EXEMPTION_STALE,
        REASON_UNEXPLAINED_DIFF,
        REASON_DIFFS_TRUNCATED,
        REASON_LEGACY_DRIFT,
        REASON_VERDICT_CASES_INSUFFICIENT,
        REASON_VERSION_GRAPH_FALLBACK,
    }
)

#: ``insufficient_data`` 码白名单。
INSUFFICIENT_REASON_CODES: frozenset[str] = frozenset(
    {
        REASON_NO_PUBLISHED_VERSION,
        REASON_LEGACY_GRAPH_MISSING,
        REASON_PROJECTION_NOT_READY,
        REASON_READ_FAILED,
        REASON_MANIFEST_UNAVAILABLE,
        REASON_NO_VERDICT_COMPARISON_INPUT,
    }
)

#: "有解释"的机械判据：原因码必须落在**闭集**里（Q4）。
EXPLAIN_REASON_CODES: frozenset[str] = frozenset(
    set(compiler.LEGACY_REASON_CODES)
    | set(BLOCKING_REASON_CODES)
    | set(INSUFFICIENT_REASON_CODES)
    | {
        "legacy_not_expressible",
        "operator_alias_missing",
        "legacy_graph_empty",
        "low_confidence_edge",
        "low_confidence_node",
        "orphan_edge",
        "rule_coverage_gap",
        "plan_row_missing",
        "projection_edge_missing",
        "declared_in_manifest",
        "read_only_field",
        "non_executable_declared",
        "semantic_rule_present",
        "verdict_rule_text_missing",
    }
)

#: 台账**只标注不阻断**（R7）：本码保留给 E8.3 的聚合口径，**刻意不在**
#: :data:`BLOCKING_REASON_CODES` 里（否则运维会把"台账没写 projected"误读成阻断）。
REASON_LEDGER_MISMATCH = "ledger_mismatch"

#: diff 分级（只有 ``blocking`` 进 ``unexplained`` 判据）。
SEVERITY_BLOCKING = "blocking"
SEVERITY_ADVISORY = "advisory"

#: diff 分类（报告里 ``diffs[].diff_class`` 的词表）。
DIFF_CLASSES: tuple[str, ...] = (
    "rule_coverage",
    "exemption",
    "node_coverage",
    "plan_gap",
    "semantic",
    "verdict",
    "legacy_graph",
    "legacy_drift",
    "ledger",
    "version_graph",
)

#: 节点覆盖的四个 kind（metric ②口径）。
NODE_COVERAGE_KINDS: tuple[str, ...] = ("subject", "object", "field", "condition", "exception")

#: 旧图四类执行边（metric ⑥"空转换"判据）。
LEGACY_EXECUTION_EDGE_TYPES: tuple[str, ...] = (
    "REQUIRED",
    "MUST_STAMP",
    "MUST_EXIST",
    "COMPARE_TO",
)

#: 人工确认的动作词表（**复用** E1.2 Resolution 的既有词表，不新增枚举）。
def _confirmation_actions() -> tuple[str, ...]:
    from ..schemas.rule_lifecycle import RESOLUTION_DECISION_ACTIONS

    return tuple(RESOLUTION_DECISION_ACTIONS)


#: manifest 里 ``projection_gate`` 块必须有的键（缺一个就 ``manifest_unavailable``）。
PROJECTION_GATE_KEYS: tuple[str, ...] = (
    "schema_version",
    "owner_task",
    "denominator",
    "verdict_comparison",
    "legacy_expressible_false",
    "semantic_expected",
    "non_executable_expected",
    "tolerances",
)

#: 不得被本任务占用的 5 个 hash 键名（否则会污染 ``generate_samples.py --update-manifest``）。
FORBIDDEN_GATE_KEY_NAMES: frozenset[str] = frozenset(
    {"artifact_sha256", "content_sha256", "params_sha256", "text_sha256", "artifact_env"}
)


#: manifest ``projection_gate`` 块的 schema 版本（键形状变化时 +1）。
PROJECTION_GATE_SCHEMA_VERSION = "1"

#: Tier A 场景数据源键（写进 ``verdict_comparison.scenario_source``）。
SCENARIO_SOURCE_KEY = "scenario_source"


def build_gate_block(
    manifest: Mapping[str, Any] | None,
    census: Mapping[str, Any] | None,
    *,
    min_cases: int | None = None,
    scenario_source: str = DEFAULT_SCENARIO_SOURCE,
    census_source: str | None = None,
) -> dict[str, Any]:
    """按**实测 census** 产出 ``projection_gate`` 块（``scripts/update_projection_gate.py`` 的唯一写方）。

    豁免清单 ``legacy_expressible_false`` **只能**来自 census（不得手写）；顺序按
    ``atomic_id`` 稳定排序，保证"同实测 ⇒ 同 YAML ⇒ 同摘要"。
    """

    denominator = golden_denominator(manifest)
    rules = [item for item in _sequence(_mapping(census).get("plans")) if isinstance(item, Mapping)]
    incompatible = [
        {
            "atomic_id": str(item.get("atomic_id") or atomic_id_of_rule_key(item.get("rule_key"))),
            "rule_key": str(item.get("rule_key") or ""),
            "reason": str(item.get("reason") or "legacy_not_expressible"),
        }
        for item in _sequence(_mapping(census).get("legacy_incompatible"))
        if isinstance(item, Mapping)
    ]
    semantic = [
        {
            "atomic_id": str(item.get("atomic_id") or atomic_id_of_rule_key(item.get("rule_key"))),
            "reason": str(item.get("reason") or "semantic_plan_not_expressible"),
        }
        for item in rules
        if "semantic" in str(item.get("planner") or "")
        or "semantic" in str(item.get("status") or "")
    ]
    non_executable = [
        {
            "atomic_id": str(item.get("atomic_id") or atomic_id_of_rule_key(item.get("rule_key"))),
            "reason": "non_executable",
        }
        for item in rules
        if str(item.get("status") or "") == "non_executable"
    ]
    cases_total = len(golden_rule_cases(manifest))
    return {
        "schema_version": PROJECTION_GATE_SCHEMA_VERSION,
        "owner_task": COMPARE_TASK_ID,
        "denominator": {
            "source": DENOMINATOR_SOURCE,
            "key_format": DENOMINATOR_KEY_FORMAT,
            "total": len(denominator),
            "cases_total": cases_total,
        },
        "verdict_comparison": {
            "required": True,
            "min_cases": len(denominator) and (min_cases if min_cases is not None else 8) or 0,
            "tier": VERDICT_TIER_A,
            SCENARIO_SOURCE_KEY: scenario_source,
            "tier_b": {
                "tier": VERDICT_TIER_B,
                "status": "deferred_to_E5",
                "reason_code": REASON_GOLDEN_REVIEW_LIVE_GATED,
            },
        },
        "legacy_expressible_false": sorted(incompatible, key=lambda item: item["atomic_id"]),
        "semantic_expected": sorted(semantic, key=lambda item: item["atomic_id"]),
        "non_executable_expected": sorted(non_executable, key=lambda item: item["atomic_id"]),
        "tolerances": {},
        "generated_by": "scripts/update_projection_gate.py",
        "census_source": str(
            census_source or _mapping(census).get("source") or "unknown"
        ),
    }


def render_gate_block_yaml(block: Mapping[str, Any], indent: int = 0) -> str:
    """``projection_gate`` 块 → YAML 文本（键序固定；用于脚本打印与写入）。"""

    import yaml

    class _Dumper(yaml.SafeDumper):
        pass

    def _repr_dict(dumper, data):  # noqa: ANN001 - PyYAML 回调签名
        return dumper.represent_mapping("tag:yaml.org,2002:map", data)

    _Dumper.add_representer(dict, _repr_dict)
    body = yaml.dump(
        {"projection_gate": dict(block)},
        Dumper=_Dumper,
        allow_unicode=True,
        default_flow_style=False,
        sort_keys=False,
        width=120,
    )
    prefix = " " * indent
    if indent <= 0:
        return body
    return "".join(
        (prefix + line if line.strip() else line) for line in body.splitlines(keepends=True)
    )


# ============================================================================
# 小工具
# ============================================================================


def _text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _sequence(value: Any) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def rule_key_for_atomic(atomic_id: Any) -> str:
    """``atomic_id`` → 版本的规则身份键（发布侧口径：``v2.<atomic_id>``，只此一处）。"""

    return f"v2.{_text(atomic_id) or ''}"


def atomic_id_of_rule_key(rule_key: Any) -> str:
    """``v2.<atomic_id>`` → ``atomic_id``（反向；``v2.candidate.<uuid>`` 原样返回）。"""

    key = _text(rule_key) or ""
    for prefix in ("v2.", "V2."):
        if key.startswith(prefix):
            return key[len(prefix) :]
    return key


def _digest(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


#: 运行时作用域**不用**的块键（分母/豁免/声明在运行时由版本自证）。
RUNTIME_IGNORED_BLOCK_KEYS: frozenset[str] = frozenset(
    {
        "denominator",
        "legacy_expressible_false",
        "semantic_expected",
        "non_executable_expected",
        "census_source",
    }
)


def manifest_digest(block: Mapping[str, Any]) -> str:
    """``projection_gate`` 块**全量**摘要（CI / 黄金集作用域；Q8 陈旧判据）。"""

    return _digest(dict(block or {}))


def runtime_gate_config_digest(block: Mapping[str, Any]) -> str:
    """运行时作用域**实际消费**的那部分块：摘要变化 ⇒ 旧结论陈旧 ⇒ 门禁拒绝。

    只取 ``schema_version`` / ``owner_task`` / ``verdict_comparison``（含 ``min_cases`` /
    ``tier`` / ``scenario_source``）/ ``tolerances`` 等配置项——分母与豁免清单在运行时
    由版本自证，把它们算进摘要会让"改一条黄金集规则 ⇒ 所有租户结论全陈旧"。
    """

    payload = {
        key: value
        for key, value in dict(block or {}).items()
        if key not in RUNTIME_IGNORED_BLOCK_KEYS
    }
    return _digest(payload)


def expected_gate_digest(block: Mapping[str, Any] | None, scope: str | None) -> str:
    """按**已存结论的作用域**给出应当匹配的摘要（无 scope 的旧行按全量口径）。"""

    if block is None:
        return ""
    if scope == GATE_SCOPE_VERSION:
        return runtime_gate_config_digest(block)
    return manifest_digest(block)


def repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def default_manifest_path() -> Path:
    return repo_root() / "tests" / "golden" / "manifest.yaml"


def load_manifest(path: Path | str | None = None) -> dict[str, Any] | None:
    """读黄金集 manifest（失败返回 ``None`` ⇒ 报告 ``manifest_unavailable``，绝不抛）。"""

    target = Path(path) if path is not None else default_manifest_path()
    try:
        import yaml  # 局部导入：本模块的纯函数路径不依赖 yaml

        payload = yaml.safe_load(target.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - 读不到/解析不了都算"清单不可用"
        logger.warning("黄金集 manifest 读取失败: %s", target, exc_info=True)
        return None
    return payload if isinstance(payload, Mapping) else None


def projection_gate_block(manifest: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """取 manifest 的 ``projection_gate`` 块（结构不合法一律 ``None``）。"""

    if not isinstance(manifest, Mapping):
        return None
    block = manifest.get("projection_gate")
    if not isinstance(block, Mapping):
        return None
    if any(key not in block for key in PROJECTION_GATE_KEYS):
        return None
    if FORBIDDEN_GATE_KEY_NAMES & set(block):
        return None
    return dict(block)


def golden_rule_cases(manifest: Mapping[str, Any] | None) -> list[Mapping[str, Any]]:
    """``kind: rule`` 的 case（按 id 升序，与 manifest 顺序无关）。"""

    cases = _sequence(_mapping(manifest).get("cases"))
    rules = [
        case
        for case in cases
        if isinstance(case, Mapping) and str(case.get("kind")) == "rule"
    ]
    return sorted(rules, key=lambda case: str(case.get("id")))


def golden_atomic_rules(
    manifest: Mapping[str, Any] | None,
) -> list[tuple[str, Mapping[str, Any]]]:
    """``[(case_id, atomic_rule_ast)]``（分母与实测的唯一来源）。"""

    out: list[tuple[str, Mapping[str, Any]]] = []
    for case in golden_rule_cases(manifest):
        expect = _mapping(case.get("expect"))
        for atomic in _sequence(expect.get("atomic_rules")):
            if isinstance(atomic, Mapping) and _text(atomic.get("atomic_id")):
                out.append((str(case.get("id")), atomic))
    return out


def golden_denominator(manifest: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """关键规则分母（Q3：键空间 ``v2.<atomic_id>``；不含 evidence/review case）。"""

    out: list[dict[str, Any]] = []
    for case_id, atomic in golden_atomic_rules(manifest):
        atomic_id = str(atomic.get("atomic_id"))
        out.append(
            {
                "atomic_id": atomic_id,
                "rule_key": rule_key_for_atomic(atomic_id),
                "case_id": case_id,
            }
        )
    return sorted(out, key=lambda item: item["rule_key"])


def golden_census(manifest: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """黄金集 → census（**纯函数**：零 DB / 零网络 / 零 LLM）。

    这是"实测产出"的来源，也是 ``scripts/update_projection_gate.py`` 与 L1 用例的输入：
    每条原子规则过一遍 :func:`compile_execution_plan`，取它的 ``legacy`` 兼容视图。
    """

    if not isinstance(manifest, Mapping):
        return None
    plans: list[dict[str, Any]] = []
    statuses: dict[str, int] = {}
    planners: dict[str, int] = {}
    primitives: dict[str, int] = {}
    plan_objects: list[Any] = []
    for _case_id, atomic in golden_atomic_rules(manifest):
        plan = compiler.compile_execution_plan(atomic)
        plan_objects.append(plan)
        atomic_id = str(atomic.get("atomic_id"))
        rule_key = rule_key_for_atomic(atomic_id)
        legacy = _mapping(plan.legacy)
        skipped = _sequence(legacy.get("skipped"))
        first_reason = next(
            (
                str(item.get("reason"))
                for item in skipped
                if isinstance(item, Mapping) and item.get("reason")
            ),
            None,
        )
        expressible = bool(legacy.get("legacy_expressible"))
        statuses[plan.status] = statuses.get(plan.status, 0) + 1
        planners[plan.planner] = planners.get(plan.planner, 0) + 1
        for name, count in (plan.primitive_histogram() or {}).items():
            primitives[name] = primitives.get(name, 0) + int(count)
        plans.append(
            {
                "rule_key": rule_key,
                "atomic_id": atomic_id,
                "plan_hash": plan.plan_hash,
                "status": plan.status,
                "planner": plan.planner,
                "legacy_expressible": expressible,
                "reason": None if expressible else (first_reason or "legacy_not_expressible"),
                "compat_edge_total": len(_sequence(legacy.get("legacy_edges"))),
                "conditions_total": len(_sequence(plan.conditions)),
                "exceptions_total": len(_sequence(plan.exceptions)),
                "subject_expected": _subject_expected(plan, compiler),
                "object_expected": _object_expected(plan, compiler),
                "field_expected": _field_expected(plan, compiler),
            }
        )
    incompatible = [
        {
            "rule_key": item["rule_key"],
            "atomic_id": item["atomic_id"],
            "plan_hash": item["plan_hash"],
            "reason": item["reason"],
        }
        for item in plans
        if not item["legacy_expressible"]
    ]
    return {
        "source": "golden_manifest_pure_compiler",
        "plan_total": len(plans),
        "plans": plans,
        "legacy_incompatible": incompatible,
        "legacy_incompatible_total": len(incompatible),
        "compat_edge_total": sum(int(item["compat_edge_total"]) for item in plans),
        "status_counts": {key: statuses[key] for key in sorted(statuses)},
        "planner_counts": {key: planners[key] for key in sorted(planners)},
        "primitive_counts": {key: primitives[key] for key in sorted(primitives)},
        "plan_set_hash": compiler.plan_set_hash(plan_objects) if plan_objects else None,
        "plan_set_hash_stored": None,
        "plan_set_hash_matches": None,
    }


def _plan_nodes(plan: Any) -> list[Mapping[str, Any]]:
    """计划树 → 全部节点（含根）。"""

    root = getattr(plan, "root", None)
    if root is None:
        return []
    out: list[Mapping[str, Any]] = []

    def walk(node: Any) -> None:
        payload = node.as_dict() if hasattr(node, "as_dict") else node
        if not isinstance(payload, Mapping):
            return
        out.append(payload)
        for child in _sequence(payload.get("children")):
            walk(child)

    walk(root)
    return out


def _side_field(side: Any) -> str | None:
    return _text(_mapping(side).get("field"))


def _subject_expected(plan: Any, module: Any = compiler) -> int:
    """计划事实里"**会被投影成 HAS_SUBJECT 边**"的节点数（与投影器同判据：``args.subject`` 非空）。"""

    count = 0
    for node in _plan_nodes(plan):
        args = _mapping(node.get("args"))
        if _mapping(args.get("subject")):
            count += 1
    return count


def _object_expected(plan: Any, module: Any = compiler) -> int:
    """计划事实里"**会被投影成 HAS_OBJECT 边**"的节点数（``args.object`` 非空或带 literal）。"""

    count = 0
    for node in _plan_nodes(plan):
        args = _mapping(node.get("args"))
        if _mapping(args.get("object")) or args.get("literal") is not None:
            count += 1
    return count


def _field_expected(plan: Any, module: Any = compiler) -> int:
    fields: set[str] = set()
    for node in _plan_nodes(plan):
        args = _mapping(node.get("args"))
        for relation in ("subject", "object"):
            name = _side_field(args.get(relation))
            if name:
                fields.add(name)
    return len(fields)


def census_for_version(
    db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID
) -> dict[str, Any]:
    """版本的 plan-census（**搬运** E3.2 的口径，不重算），归一化成对比服务内部形状。"""

    payload = vgs.plan_census_for_version(db, tenant_id=tenant_id, version_id=version_id)
    rows = payload.get("census", {}).get("plans")
    # ``plan_census_for_version`` 的 ``census`` 是发布侧载荷；逐规则事实另取一次行级视图
    from .rule_publish_service import plan_rows_for_version

    plan_rows = plan_rows_for_version(db, tenant_id=tenant_id, version_id=version_id)
    plans: list[dict[str, Any]] = []
    for row in plan_rows:
        compat = row.compat if isinstance(row.compat, Mapping) else {}
        skipped = _sequence(compat.get("skipped"))
        first_reason = next(
            (
                str(item.get("reason"))
                for item in skipped
                if isinstance(item, Mapping) and item.get("reason")
            ),
            None,
        )
        body = row.plan if isinstance(row.plan, Mapping) else {}
        expressible = bool(compat.get("legacy_expressible"))
        plans.append(
            {
                "rule_key": str(row.rule_key),
                "atomic_id": _text(row.atomic_id),
                "plan_hash": str(row.plan_hash or ""),
                "status": str(row.status or ""),
                "planner": str(row.planner or ""),
                "legacy_expressible": expressible,
                "reason": None if expressible else (first_reason or "legacy_not_expressible"),
                "compat_edge_total": len(_sequence(compat.get("legacy_edges"))),
                "conditions_total": len(_sequence(body.get("conditions"))),
                "exceptions_total": len(_sequence(body.get("exceptions"))),
                "subject_expected": _count_sides(body, "subject"),
                "object_expected": _count_sides(body, "object"),
                "field_expected": _count_fields(body),
            }
        )
    incompatible = list(payload.get("legacy_incompatible") or [])
    for item in incompatible:
        item.setdefault("atomic_id", atomic_id_of_rule_key(item.get("rule_key")))
    return {
        "source": "version_plan_rows",
        "plan_total": int(payload.get("plan_total") or 0),
        "plans": plans,
        "legacy_incompatible": incompatible,
        "legacy_incompatible_total": len(incompatible),
        "compat_edge_total": int(payload.get("compat_edge_total") or 0),
        "status_counts": _counts(plans, "status"),
        "planner_counts": _counts(plans, "planner"),
        "primitive_counts": dict(_mapping(_mapping(payload.get("census")).get("primitive_counts"))),
        "plan_set_hash": payload.get("plan_set_hash_recomputed"),
        "plan_set_hash_stored": payload.get("plan_set_hash_stored"),
        "plan_set_hash_matches": bool(payload.get("plan_set_hash_matches")),
        "census_payload": payload.get("census"),
        "census_plan_rows": rows,
    }


def _counts(plans: Sequence[Mapping[str, Any]], key: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for item in plans:
        value = str(item.get(key) or "")
        if value:
            out[value] = out.get(value, 0) + 1
    return {name: out[name] for name in sorted(out)}


def _walk_body(node: Any) -> list[Mapping[str, Any]]:
    if not isinstance(node, Mapping):
        return []
    out: list[Mapping[str, Any]] = [node]
    for child in _sequence(node.get("children")):
        out.extend(_walk_body(child))
    return out


def _count_sides(body: Mapping[str, Any], relation: str) -> int:
    """与 :func:`_subject_expected` / :func:`_object_expected` **同一判据**（行侧/对象侧）。"""

    count = 0
    for node in _walk_body(body.get("root")):
        args = _mapping(node.get("args"))
        if _mapping(args.get(relation)):
            count += 1
        elif relation == "object" and args.get("literal") is not None:
            count += 1
    return count


def _count_fields(body: Mapping[str, Any]) -> int:
    fields: set[str] = set()
    for node in _walk_body(body.get("root")):
        args = _mapping(node.get("args"))
        for relation in ("subject", "object"):
            name = _text(_mapping(args.get(relation)).get("field"))
            if name:
                fields.add(name)
    return len(fields)


# ============================================================================
# 核心：纯函数报告组装（L1 可测；零 DB / 零网络）
# ============================================================================


def _diff(
    *,
    diff_class: str,
    severity: str,
    reason_code: str,
    rule_key: str | None = None,
    atomic_id: str | None = None,
    detail: Mapping[str, Any] | None = None,
    evidence: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """一条差异（``diff_id`` 是**内容**的函数 ⇒ 重跑稳定，可被人工确认引用）。"""

    identity = {
        "diff_class": diff_class,
        "rule_key": rule_key or "",
        "atomic_id": atomic_id or "",
        "reason_code": reason_code,
        "detail": dict(detail or {}),
    }
    return {
        "diff_id": _digest(identity)[:32],
        "diff_class": diff_class,
        "rule_key": rule_key,
        "rule_code": None,
        "atomic_id": atomic_id,
        "severity": severity,
        "reason_code": reason_code,
        "detail": dict(detail or {}),
        "evidence": dict(evidence or {}),
        "confirmation": None,
        "explain": {
            "reason_code": reason_code,
            "source": "mechanical",
            "verified": reason_code in EXPLAIN_REASON_CODES,
            "verified_by_reason": (
                VERIFICATION_CLOSED_REASON
                if reason_code in EXPLAIN_REASON_CODES
                else VERIFICATION_UNRESOLVED
            ),
            "verification": (
                VERIFICATION_CLOSED_REASON
                if reason_code in EXPLAIN_REASON_CODES
                else VERIFICATION_UNRESOLVED
            ),
        },
    }


def _sort_diffs(diffs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        (dict(item) for item in diffs),
        key=lambda item: (
            str(item.get("diff_class")),
            str(item.get("rule_key") or ""),
            str(item.get("reason_code")),
            str(item.get("diff_id")),
        ),
    )


def _cap_diffs(
    diffs: Sequence[Mapping[str, Any]], limit: int = MAX_STORED_DIFFS
) -> tuple[list[dict[str, Any]], bool, int]:
    ordered = _sort_diffs(diffs)
    total = len(ordered)
    if total <= limit:
        return ordered, False, 0
    # R4：**绝不静默截断**——保留前 limit 条并显式标注（且 gate 不得 passed）
    return ordered[:limit], True, total


def compose_report(
    *,
    tenant_id: Any,
    rule_set_id: Any,
    version_id: Any,
    served_version_id: Any = None,
    manifest: Mapping[str, Any] | None = None,
    census: Mapping[str, Any] | None = None,
    projection: Any = None,
    v2_graph: Mapping[str, Any] | None = None,
    legacy_graph: Mapping[str, Any] | None = None,
    legacy_graph_id: str | None = None,
    legacy_rule_codes: Sequence[str] | None = None,
    verdicts: Mapping[str, Any] | None = None,
    legacy_drift: Mapping[str, Any] | None = None,
    ledger: Mapping[str, Any] | None = None,
    intent_binding: Mapping[str, Any] | None = None,
    confirmations: Sequence[Mapping[str, Any]] = (),
    llm_explain: Callable[..., Any] | None = None,
    projector_version: str = projector.PROJECTOR_VERSION,
    generated_at: str | None = None,
    insufficient_reason: str | None = None,
    denominator: Sequence[Mapping[str, Any]] | None = None,
    denominator_scope: str = GATE_SCOPE_GOLDEN,
) -> dict[str, Any]:
    """组装 ``graph_projection_compare/1`` 报告（纯函数）。

    ``insufficient_reason`` 给定时**直接**产出 ``insufficient_data`` 报告（缺输入时用），
    绝不把它降级成 passed；其余分支一律走完整判据。

    **分母作用域**（``denominator_scope``，Lead 裁决 2026-11-22）：

    - :data:`GATE_SCOPE_GOLDEN`（默认，CI / manifest 门禁）：分母 = 黄金集
      ``atomic_id`` 全集；豁免清单与 semantic / non_executable 声明取自
      ``manifest.projection_gate``，并做**双向对账**（blocking）。
    - :data:`GATE_SCOPE_VERSION`（**运行时**切换门禁）：分母 = 被问版本自身 plan rows 的
      ``atomic_id`` 全集（``denominator`` 显式给定时即用它）；豁免与 semantic 声明由该版本
      census **自证**——"显式记账"的机械判据变成"每个 ``legacy_expressible=false`` 的
      计划行的原因码必须落在编译器闭集里"，而不是拿规范黄金集的清单去挡真实租户版本。
    """

    stamp = generated_at or _utcnow().isoformat()
    block = projection_gate_block(manifest)
    scope = denominator_scope if denominator_scope in GATE_SCOPES else GATE_SCOPE_GOLDEN
    warnings: list[str] = []

    if insufficient_reason is not None:
        report = _empty_report(
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            version_id=version_id,
            served_version_id=served_version_id,
            block=block,
            status=GATE_INSUFFICIENT,
            reason_code=(
                insufficient_reason
                if insufficient_reason in INSUFFICIENT_REASON_CODES
                else REASON_READ_FAILED
            ),
            projector_version=projector_version,
            legacy_graph_id=legacy_graph_id,
            generated_at=stamp,
        )
        report["warnings"] = [insufficient_reason]
        return _seal(report)

    if block is None:
        report = _empty_report(
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            version_id=version_id,
            served_version_id=served_version_id,
            block=None,
            status=GATE_INSUFFICIENT,
            reason_code=REASON_MANIFEST_UNAVAILABLE,
            projector_version=projector_version,
            legacy_graph_id=legacy_graph_id,
            generated_at=stamp,
        )
        report["warnings"] = [REASON_MANIFEST_UNAVAILABLE]
        return _seal(report)

    digest = expected_gate_digest(block, scope)
    if denominator is None:
        denominator = golden_denominator(manifest)
    denominator = [dict(item) for item in denominator]
    denominator_keys = {item["rule_key"] for item in denominator}
    atomic_by_key = {item["rule_key"]: item.get("atomic_id") for item in denominator}

    census_payload = _mapping(census)
    plans = [item for item in _sequence(census_payload.get("plans")) if isinstance(item, Mapping)]
    plan_by_key = {str(item.get("rule_key")): dict(item) for item in plans}
    census_incompatible = [
        dict(item)
        for item in _sequence(census_payload.get("legacy_incompatible"))
        if isinstance(item, Mapping)
    ]

    diffs: list[dict[str, Any]] = []

    # ---------------- ① 规则覆盖（永不扣除）+ 豁免双向对账（Q3） ----------------
    coverage, coverage_diffs = _rule_coverage(
        denominator=denominator,
        plan_by_key=plan_by_key,
        projection=projection,
        v2_graph=v2_graph,
        denominator_scope=scope,
    )
    diffs.extend(coverage_diffs)

    exemption, exemption_diffs = _reconcile_exemptions(
        block=block,
        census_incompatible=census_incompatible,
        denominator_keys=denominator_keys,
        atomic_by_key=atomic_by_key,
        scope=scope,
    )
    diffs.extend(exemption_diffs)

    deducted_ids = set(exemption["deducted_atomic_ids"])
    deducted_total = len(deducted_ids)
    legacy_denominator = max(0, len(denominator) - deducted_total)
    legacy_present = sum(
        1
        for item in denominator
        if item["atomic_id"] not in deducted_ids
        and coverage["present_in_version_keys"] is not None
        and item["rule_key"] in coverage["present_in_version_keys"]
        and coverage["present_in_legacy_keys"] is not None
        and item["rule_key"] in coverage["present_in_legacy_keys"]
    )
    legacy_compat = {
        "denominator_total": legacy_denominator,
        "deducted_total": deducted_total,
        "present_total": legacy_present,
        "ratio": _ratio(legacy_present, legacy_denominator),
        "status": _ratio_status(legacy_present, legacy_denominator),
        "deducted_atomic_ids": sorted(deducted_ids),
        "note": (
            "legacy 子分母 = 关键规则分母 - legacy 不可表达豁免（Q3）；本项**不能**证明"
            "'不少审'（见 E5）"
        ),
    }
    if legacy_compat["status"] == "incomplete":
        diffs.append(
            _diff(
                diff_class="rule_coverage",
                severity=SEVERITY_BLOCKING,
                reason_code=REASON_LEGACY_COVERAGE_INCOMPLETE,
                detail={
                    "present": legacy_present,
                    "denominator": legacy_denominator,
                },
            )
        )

    # ---------------- ② 节点覆盖（按计划事实派生） ----------------
    node_coverage, node_diffs = _node_coverage(
        plans=plans, denominator_keys=denominator_keys, projection=projection, v2_graph=v2_graph
    )
    diffs.extend(node_diffs)

    # ---------------- ③ 计划事实（搬运） ----------------
    plan_rows_total = int(census_payload.get("plan_total") or 0)
    members_total = len(denominator)
    plans_metric = {
        "plan_rows_total": plan_rows_total,
        "members_total": members_total,
        "status_counts": dict(_mapping(census_payload.get("status_counts"))),
        "planner_counts": dict(_mapping(census_payload.get("planner_counts"))),
        "primitive_counts": dict(_mapping(census_payload.get("primitive_counts"))),
        "compat_edge_total": int(census_payload.get("compat_edge_total") or 0),
        "plan_set_hash_recomputed": census_payload.get("plan_set_hash"),
        "plan_set_hash_stored": census_payload.get("plan_set_hash_stored"),
        "plan_set_hash_matches": census_payload.get("plan_set_hash_matches"),
        "source": census_payload.get("source"),
    }
    if census_payload.get("plan_set_hash_matches") is None:
        warnings.append("plan_set_hash_not_stored")
    elif census_payload.get("plan_set_hash_matches") is False:
        diffs.append(
            _diff(
                diff_class="plan_gap",
                severity=SEVERITY_BLOCKING,
                reason_code=REASON_PLAN_SET_HASH_MISMATCH,
                detail={
                    "stored": census_payload.get("plan_set_hash_stored"),
                    "recomputed": census_payload.get("plan_set_hash"),
                },
            )
        )

    # ---------------- ④ 无计划 / semantic / non_executable ----------------
    plan_gaps, gap_diffs = _plan_gaps(
        denominator=denominator,
        plan_by_key=plan_by_key,
        block=block,
        plans=plans,
        scope=scope,
    )
    if scope == GATE_SCOPE_VERSION:
        # 运行时作用域：semantic / 降级 semantic 的规则**显式逐条记账**（advisory，不阻断；
        # "不少审" 由 E5 计划驱动判定负责），但仍必须出现在报告里
        for key in plan_gaps["semantic_rule_keys"]:
            diffs.append(
                _diff(
                    diff_class="semantic",
                    severity=SEVERITY_ADVISORY,
                    reason_code="semantic_rule_present",
                    rule_key=key,
                    atomic_id=atomic_id_of_rule_key(key),
                    detail={"status": plan_by_key.get(key, {}).get("status"), "scope": scope},
                )
            )
    diffs.extend(gap_diffs)
    if plan_gaps["plan_rows_missing_total"]:
        diffs.append(
            _diff(
                diff_class="plan_gap",
                severity=SEVERITY_BLOCKING,
                reason_code=REASON_PLAN_ROWS_MISSING,
                detail={"rule_keys": plan_gaps["plan_rows_missing"][:20]},
            )
        )
    if plan_gaps["non_executable_total"]:
        diffs.append(
            _diff(
                diff_class="plan_gap",
                severity=SEVERITY_BLOCKING,
                reason_code=REASON_NON_EXECUTABLE_PRESENT,
                detail={"rule_keys": plan_gaps["non_executable_keys"][:20]},
            )
        )
    if plan_gaps["undeclared_semantic"]:
        diffs.append(
            _diff(
                diff_class="semantic",
                severity=SEVERITY_BLOCKING,
                reason_code=REASON_UNDECLARED_SEMANTIC,
                detail={"rule_keys": plan_gaps["undeclared_semantic"][:20]},
            )
        )

    # ---------------- ⑤ 判定差异（Tier A） ----------------
    verdict_diffs, verdict_metric = _verdict_metric(
        verdicts=verdicts, block=block, numerator_keys=plan_by_key
    )
    diffs.extend(verdict_diffs)
    if verdict_metric["cases_compared"] > 0 and not verdict_metric["pairs_compared"]:
        warnings.append(REASON_VERDICT_NO_RULE_PAIRS)

    # ---------------- ⑥ 旧图：空转换 / 低置信 / 孤儿边 ----------------
    legacy_metric, legacy_diffs = _legacy_graph_metric(
        legacy_graph=legacy_graph,
        legacy_rule_codes=legacy_rule_codes,
        census_incompatible=census_incompatible,
    )
    diffs.extend(legacy_diffs)

    # ---------------- ⑦ 版本图回退（Q9） ----------------
    if served_version_id is not None and str(served_version_id) != str(version_id):
        diffs.append(
            _diff(
                diff_class="version_graph",
                severity=SEVERITY_BLOCKING,
                reason_code=REASON_VERSION_GRAPH_FALLBACK,
                detail={
                    "asked_version_id": str(version_id),
                    "served_version_id": str(served_version_id),
                },
            )
        )

    # ---------------- ⑧ E1.4 legacy 漂移 ----------------
    drift_metric = {
        "drifted": bool(_mapping(legacy_drift).get("drifted", False)),
        "published_version_id": _mapping(legacy_drift).get("published_version_id"),
        "missing_rule_nos": list(_sequence(_mapping(legacy_drift).get("missing_rule_nos"))),
        "extra_rule_nos": list(_sequence(_mapping(legacy_drift).get("extra_rule_nos"))),
    }
    if drift_metric["drifted"]:
        diffs.append(
            _diff(
                diff_class="legacy_drift",
                severity=SEVERITY_BLOCKING,
                reason_code=REASON_LEGACY_DRIFT,
                detail={
                    "missing_rule_nos": drift_metric["missing_rule_nos"][:20],
                    "extra_rule_nos": drift_metric["extra_rule_nos"][:20],
                },
            )
        )

    # ---------------- ⑨ 台账（R7：**只如实标注，不阻断、不 heal**） ----------------
    ledger_metric = {
        "declared": bool(_mapping(ledger).get("declared", True)),
        "status": _mapping(ledger).get("status"),
        "projected_verified": bool(_mapping(ledger).get("projected_verified", False)),
        "graph_status": _mapping(ledger).get("graph_status"),
        "note": "按 pipeline_snapshot.runtime.graph.status 如实标注；E3.4 不 heal 台账（R7）",
    }
    if ledger_metric["projected_verified"] is False:
        warnings.append("ledger_not_projected_verified")

    # ---------------- ⑩ intent↔prelim（R8：仅报告，不阻断） ----------------
    binding_metric = {
        "total": int(_mapping(intent_binding).get("total") or 0) or None,
        "bound": int(_mapping(intent_binding).get("bound") or 0) or None,
        "ratio": _mapping(intent_binding).get("ratio"),
        "blocking": False,
        "note": "与投影无因果，**仅报告**（R8）",
    }

    # ---------------- 确认与解释 ----------------
    confirmation_rows = _normalize_confirmations(confirmations)
    confirmed_ids = {
        str(item["diff_id"]) for item in confirmation_rows if item.get("diff_id")
    }
    resolver = build_explain_resolver(
        plan_by_key=plan_by_key,
        census_incompatible=census_incompatible,
        v2_graph=v2_graph,
        legacy_graph=legacy_graph,
    )
    for item in diffs:
        diff_id = str(item["diff_id"])
        if diff_id in confirmed_ids:
            item["confirmation"] = next(
                row for row in confirmation_rows if str(row.get("diff_id")) == diff_id
            )
        _apply_llm_explain(item, llm_explain, resolver)
        if item["confirmation"] is not None:
            item["explain"] = {
                **dict(item.get("explain") or {}),
                "verified": True,
                "verified_by_reason": VERIFICATION_CONFIRMED,
                "verification": VERIFICATION_CONFIRMED,
            }
        elif not bool(_mapping(item.get("explain")).get("verified")):
            item["explain"] = {
                **dict(item.get("explain") or {}),
                "verified": False,
                "verified_by_reason": VERIFICATION_UNRESOLVED,
                "verification": VERIFICATION_UNRESOLVED,
            }

    capped, truncated, truncated_total = _cap_diffs(diffs)
    if truncated:
        capped.append(
            _diff(
                diff_class="plan_gap",
                severity=SEVERITY_BLOCKING,
                reason_code=REASON_DIFFS_TRUNCATED,
                detail={"limit": MAX_STORED_DIFFS, "total": truncated_total},
            )
        )

    blocking_total = sum(
        1 for item in capped if str(item.get("severity")) == SEVERITY_BLOCKING
    )
    unexplained = [
        item
        for item in capped
        if str(item.get("severity")) == SEVERITY_BLOCKING
        and not bool(_mapping(item.get("explain")).get("verified"))
    ]
    if unexplained:
        capped.append(
            _diff(
                diff_class="verdict",
                severity=SEVERITY_BLOCKING,
                reason_code=REASON_UNEXPLAINED_DIFF,
                detail={"unexplained_total": len(unexplained)},
            )
        )

    # ---------------- gate_decision 合取 ----------------
    reason_codes: list[str] = []
    if coverage["metric"]["status"] == "incomplete" or coverage["metric"]["graph_missing_total"]:
        reason_codes.append(REASON_RULE_COVERAGE_INCOMPLETE)
    if legacy_compat["status"] == "incomplete":
        reason_codes.append(REASON_LEGACY_COVERAGE_INCOMPLETE)
    for kind in NODE_COVERAGE_KINDS:
        if node_coverage[kind]["status"] == "incomplete":
            reason_codes.append(REASON_NODE_COVERAGE_INCOMPLETE)
            break
    if plan_gaps["plan_rows_missing_total"]:
        reason_codes.append(REASON_PLAN_ROWS_MISSING)
    if census_payload.get("plan_set_hash_matches") is False:
        reason_codes.append(REASON_PLAN_SET_HASH_MISMATCH)
    if plan_gaps["non_executable_total"]:
        reason_codes.append(REASON_NON_EXECUTABLE_PRESENT)
    if plan_gaps["undeclared_semantic"]:
        reason_codes.append(REASON_UNDECLARED_SEMANTIC)
    if exemption["missing_in_manifest"]:
        reason_codes.append(REASON_EXEMPTION_MISSING)
    if exemption["stale"]:
        reason_codes.append(REASON_EXEMPTION_STALE)
    if exemption["reason_unknown"]:
        reason_codes.append(REASON_EXEMPTION_REASON_UNKNOWN)
    if unexplained:
        reason_codes.append(REASON_UNEXPLAINED_DIFF)
    if truncated:
        reason_codes.append(REASON_DIFFS_TRUNCATED)
    if drift_metric["drifted"]:
        reason_codes.append(REASON_LEGACY_DRIFT)
    if verdict_metric["cases_compared"] < int(
        _mapping(block.get("verdict_comparison")).get("min_cases") or 0
    ):
        reason_codes.append(REASON_VERDICT_CASES_INSUFFICIENT)
    if any(item["reason_code"] == REASON_VERSION_GRAPH_FALLBACK for item in capped):
        reason_codes.append(REASON_VERSION_GRAPH_FALLBACK)

    reason_codes = sorted(set(reason_codes))
    status = GATE_BLOCKED if reason_codes else GATE_PASSED

    report = {
        "schema_version": COMPARE_SCHEMA_VERSION,
        "task": COMPARE_TASK_ID,
        "generated_at": stamp,
        "tenant_id": str(tenant_id),
        "rule_set_id": str(rule_set_id),
        "version_id": str(version_id),
        "served_version_id": str(served_version_id) if served_version_id else None,
        "projector_version": projector_version,
        "graph_id": _mapping(v2_graph).get("graph_id")
        or (getattr(projection, "graph_id", None) if projection is not None else None),
        "legacy_graph_id": legacy_graph_id,
        "manifest_digest": digest,
        "manifest_path": str(default_manifest_path()),
        "gate": {
            "status": status,
            "reason_code": reason_codes[0] if reason_codes else None,
            "reason_codes": reason_codes,
            "blocking_diff_total": blocking_total,
            "unexplained_diff_total": len(unexplained),
            "denominator_total": len(denominator),
            "denominator_scope": scope,
            "deducted_total": deducted_total,
            "legacy_denominator_total": legacy_denominator,
            "boundary": _boundary_text(scope),
        },
        "metrics": {
            "rule_coverage": coverage["metric"],
            "legacy_compat": legacy_compat,
            "exemptions": exemption,
            "node_coverage": node_coverage,
            "plans": plans_metric,
            "plan_gaps": plan_gaps,
            "verdict_diffs": verdict_metric,
            "legacy_graph": legacy_metric,
            "intent_binding": binding_metric,
            "legacy_drift": drift_metric,
            "ledger": ledger_metric,
        },
        "diffs": capped,
        "confirmations": confirmation_rows,
        "warnings": sorted(set(warnings)),
        "truncated": truncated,
        "truncated_total": truncated_total,
    }
    return _seal(report)


def _boundary_text(scope: str) -> str:
    """门禁边界（**如实写明分母作用域与合取的真实强度**；不得藏）。"""

    common = (
        "E3.4 只证明『V2 图不漏规则 + 例外显式记账』，**不证明『不少审』**"
        "（真正的不少审判定待 E5 的计划驱动判定；Tier B 未复算）。"
        " Tier A 合取 `cases_compared >= min_cases` 计的是**跑过的场景数**；"
        "真正比对过的规则对数是 `pairs_compared`——它为 0 时该合取**不构成**"
        "『两图判定一致』的证据（已记 advisory diff 与 warning，不阻断）。"
    )
    if scope == GATE_SCOPE_VERSION:
        return (
            "分母 = **被问版本自身的 plan rows**（`version_plan_rows.atomic_id`）："
            "本门禁证明『该版本的计划事实**逐条进了图** + 例外显式记账』；"
            "因为分母是**自证口径**（来自版本自身），它**不能**证明『该版本覆盖了全部应有规则』；"
            "规范规则集的覆盖由 CI 侧黄金集门禁"
            "（`scripts/update_projection_gate.py --check` + 黄金集用例）证明。" + common
        )
    return (
        "分母 = **黄金集关键规则**（`manifest.kind_rule.atomic_rules.atomic_id`，Q3）："
        "本门禁证明『规范规则集不被漏掉』；它**不**作用于运行时租户路径"
        "（运行时用 `version_plan_rows` 作用域）。" + common
    )


def _seal(report: dict[str, Any]) -> dict[str, Any]:
    payload = {key: value for key, value in report.items() if key not in ("generated_at", "report_hash")}
    report["report_hash"] = _digest(payload)
    return report


def _empty_report(
    *,
    tenant_id: Any,
    rule_set_id: Any,
    version_id: Any,
    served_version_id: Any,
    block: Mapping[str, Any] | None,
    status: str,
    reason_code: str,
    projector_version: str,
    legacy_graph_id: str | None,
    generated_at: str,
) -> dict[str, Any]:
    return {
        "schema_version": COMPARE_SCHEMA_VERSION,
        "task": COMPARE_TASK_ID,
        "generated_at": generated_at,
        "tenant_id": str(tenant_id),
        "rule_set_id": str(rule_set_id),
        "version_id": str(version_id),
        "served_version_id": str(served_version_id) if served_version_id else None,
        "projector_version": projector_version,
        "graph_id": None,
        "legacy_graph_id": legacy_graph_id,
        "manifest_digest": manifest_digest(block) if block is not None else "",
        "manifest_path": str(default_manifest_path()),
        "gate": {
            "status": status,
            "reason_code": reason_code,
            "reason_codes": [reason_code],
            "blocking_diff_total": 0,
            "unexplained_diff_total": 0,
            "denominator_total": 0,
            "deducted_total": 0,
            "legacy_denominator_total": 0,
            "boundary": (
                "缺输入 ⇒ insufficient_data（**不放行**）；E3.4 不证明『不少审』（待 E5）；"
                "分母 = 黄金集关键规则（Q3）"
            ),
        },
        "metrics": {},
        "diffs": [],
        "confirmations": [],
        "warnings": [],
        "truncated": False,
        "truncated_total": 0,
    }


def _ratio(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return round(numerator / denominator, 4)


def _ratio_status(numerator: int, denominator: int) -> str:
    if denominator <= 0:
        return "not_applicable"
    return "complete" if numerator >= denominator else "incomplete"


# ---------------------------------------------------------------------------
# ① 规则覆盖
# ---------------------------------------------------------------------------


def _projection_rule_keys(projection: Any, v2_graph: Mapping[str, Any] | None) -> set[str] | None:
    """图里出现过 ``rule_id`` 的规则键（优先读**已写图**，退投影产物）。"""

    if isinstance(v2_graph, Mapping) and v2_graph:
        keys: set[str] = set()
        for row in _sequence(v2_graph.get("edges")):
            props = _mapping(_mapping(row).get("properties"))
            key = _text(props.get("rule_id"))
            if key:
                keys.add(key)
        for row in _sequence(v2_graph.get("nodes")):
            props = _mapping(_mapping(row).get("properties"))
            key = _text(props.get("rule_id"))
            if key:
                keys.add(key)
        return keys
    if projection is not None:
        return {str(key) for key in getattr(projection, "rule_ids", ())}
    return None


def _legacy_expr_rule_keys(
    projection: Any, v2_graph: Mapping[str, Any] | None = None
) -> set[str] | None:
    """**真的有 legacy 兼容边**的规则键（``layer=compat``）——优先读已写图，退投影产物。"""

    if isinstance(v2_graph, Mapping) and v2_graph:
        keys: set[str] = set()
        for row in _sequence(v2_graph.get("edges")):
            props = _mapping(_mapping(row).get("properties"))
            if str(props.get("layer")) != projector.LAYER_COMPAT:
                continue
            key = _text(props.get("rule_id"))
            if key:
                keys.add(key)
        return keys
    if projection is None:
        return None
    edges = getattr(projection, "edges", ()) or ()
    return {
        str(_mapping(edge.attributes).get("rule_id"))
        for edge in edges
        if str(_mapping(edge.attributes).get("layer")) == projector.LAYER_COMPAT
        and _mapping(edge.attributes).get("rule_id")
    }


def _rule_coverage(
    *,
    denominator: Sequence[Mapping[str, Any]],
    plan_by_key: Mapping[str, Mapping[str, Any]],
    projection: Any,
    v2_graph: Mapping[str, Any] | None,
    denominator_scope: str = GATE_SCOPE_GOLDEN,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    diffs: list[dict[str, Any]] = []
    present_in_version: set[str] = set()
    missing: list[str] = []
    for item in denominator:
        key = str(item["rule_key"])
        row = plan_by_key.get(key)
        if row is not None and str(row.get("status") or ""):
            present_in_version.add(key)
        else:
            missing.append(key)
            diffs.append(
                _diff(
                    diff_class="rule_coverage",
                    severity=SEVERITY_BLOCKING,
                    reason_code=REASON_RULE_COVERAGE_INCOMPLETE,
                    rule_key=key,
                    atomic_id=item["atomic_id"],
                    detail={"case_id": item["case_id"], "present_in_plan_rows": False},
                )
            )
    graph_keys = _projection_rule_keys(projection, v2_graph)
    present_in_graph: set[str] | None = None
    graph_missing: list[str] = []
    if graph_keys is not None:
        present_in_graph = {str(item["rule_key"]) for item in denominator} & graph_keys
        for item in denominator:
            key = str(item["rule_key"])
            if key in present_in_version and key not in present_in_graph:
                graph_missing.append(key)
                diffs.append(
                    _diff(
                        diff_class="rule_coverage",
                        severity=SEVERITY_BLOCKING,
                        reason_code=REASON_RULE_COVERAGE_INCOMPLETE,
                        rule_key=key,
                        atomic_id=item["atomic_id"],
                        detail={"present_in_plan_rows": True, "present_in_graph": False},
                    )
                )
    legacy_keys = _legacy_expr_rule_keys(projection, v2_graph)
    total = len(denominator)
    present = len(present_in_version)
    metric = {
        "denominator_total": total,
        "present_in_version": present,
        "present_in_plan_rows": sum(1 for item in denominator if str(item["rule_key"]) in plan_by_key),
        "present_in_graph": (len(present_in_graph) if present_in_graph is not None else None),
        "present_in_legacy_edges": (len(legacy_keys) if legacy_keys is not None else None),
        "ratio": _ratio(present, total),
        "status": _ratio_status(present, total),
        "missing_rule_keys": sorted(missing)[:50],
        "denominator_scope": denominator_scope,
        # "计划行在、图里缺"同样必须阻断（图侧缺失也进同一道门）
        "graph_missing_rule_keys": sorted(graph_missing)[:50],
        "graph_missing_total": len(graph_missing),
        "deduction_policy": "none（本项**永不扣除**：R1 的实质门）",
    }
    return (
        {
            "metric": metric,
            "present_in_version_keys": present_in_version,
            "present_in_legacy_keys": legacy_keys,
        },
        diffs,
    )


# ---------------------------------------------------------------------------
# 豁免双向对账
# ---------------------------------------------------------------------------


def _reconcile_exemptions(
    *,
    block: Mapping[str, Any],
    census_incompatible: Sequence[Mapping[str, Any]],
    denominator_keys: set[str],
    atomic_by_key: Mapping[str, str],
    scope: str = GATE_SCOPE_GOLDEN,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """豁免记账。

    - ``golden_manifest`` 作用域：manifest 声明 vs 实测 census 的**双向对账**（都 blocking）。
    - ``version_plan_rows`` 作用域：**自证记账**——分母来自版本自身，因此没有"外部清单"
      可对账；机械判据变成"每条 ``legacy_expressible=false`` 的计划行必须带**闭集内**的
      原因码"（``exemption_reason_unknown`` blocking），防止编译器悄悄丢规则而不留理由。
    """

    diffs: list[dict[str, Any]] = []
    if scope == GATE_SCOPE_VERSION:
        reason_unknown: list[dict[str, Any]] = []
        deducted: list[str] = []
        for item in census_incompatible:
            atomic_id = str(
                _text(item.get("atomic_id")) or atomic_id_of_rule_key(item.get("rule_key"))
            )
            key = str(item.get("rule_key") or rule_key_for_atomic(atomic_id))
            reason = _text(item.get("reason"))
            if key not in denominator_keys:
                continue
            deducted.append(atomic_id)
            if reason not in compiler.LEGACY_SKIP_REASONS:
                reason_unknown.append(
                    {"atomic_id": atomic_id, "rule_key": key, "reason": reason}
                )
                diffs.append(
                    _diff(
                        diff_class="exemption",
                        severity=SEVERITY_BLOCKING,
                        reason_code=REASON_EXEMPTION_REASON_UNKNOWN,
                        rule_key=key,
                        atomic_id=atomic_id,
                        detail={"reason": reason, "scope": scope},
                    )
                )
        return (
            {
                "declared_total": len(deducted),
                "deducted_atomic_ids": sorted(set(deducted)),
                "missing_in_manifest": [],
                "stale": [],
                "reason_unknown": reason_unknown,
                "declared_source": "version_census_legacy_expressible_false",
                "census_incompatible_total": len(census_incompatible),
                "key_format": DENOMINATOR_KEY_FORMAT,
                "scope": scope,
            },
            diffs,
        )
    declared = [
        item
        for item in _sequence(block.get("legacy_expressible_false"))
        if isinstance(item, Mapping)
    ]
    declared_ids = {str(item.get("atomic_id")) for item in declared if item.get("atomic_id")}
    # 只对在分母里的例外做门禁对账（分母外的例外进 warnings，不阻断）
    census_ids: set[str] = set()
    for item in census_incompatible:
        atomic_id = _text(item.get("atomic_id")) or atomic_id_of_rule_key(item.get("rule_key"))
        if atomic_id:
            census_ids.add(atomic_id)

    missing_in_manifest: list[dict[str, Any]] = []
    for item in census_incompatible:
        atomic_id = _text(item.get("atomic_id")) or atomic_id_of_rule_key(item.get("rule_key"))
        key = str(item.get("rule_key") or rule_key_for_atomic(atomic_id))
        if key not in denominator_keys or atomic_id in declared_ids:
            continue
        missing_in_manifest.append(
            {"atomic_id": atomic_id, "rule_key": key, "reason": item.get("reason")}
        )
        diffs.append(
            _diff(
                diff_class="exemption",
                severity=SEVERITY_BLOCKING,
                reason_code=REASON_EXEMPTION_MISSING,
                rule_key=key,
                atomic_id=atomic_id,
                detail={"reason": item.get("reason")},
            )
        )

    stale: list[dict[str, Any]] = []
    for item in declared:
        atomic_id = str(item.get("atomic_id"))
        key = rule_key_for_atomic(atomic_id)
        if key not in denominator_keys:
            continue
        if atomic_id not in census_ids:
            stale.append({"atomic_id": atomic_id, "rule_key": key, "declared_reason": item.get("reason")})
            diffs.append(
                _diff(
                    diff_class="exemption",
                    severity=SEVERITY_BLOCKING,
                    reason_code=REASON_EXEMPTION_STALE,
                    rule_key=key,
                    atomic_id=atomic_id,
                    detail={"declared_reason": item.get("reason")},
                )
            )

    declared_in_denominator = {
        str(item.get("atomic_id"))
        for item in declared
        if rule_key_for_atomic(item.get("atomic_id")) in denominator_keys
    }
    return (
        {
            "declared_total": len(declared),
            # JSON 可序列化：派生集合一律落**排序列表**（报告要能被 canonical_json 哈希）
            "deducted_atomic_ids": sorted(declared_in_denominator),
            "missing_in_manifest": missing_in_manifest,
            "stale": stale,
            "reason_unknown": [],
            "declared_source": "manifest.projection_gate.legacy_expressible_false",
            "census_incompatible_total": len(census_incompatible),
            "key_format": DENOMINATOR_KEY_FORMAT,
            "scope": scope,
        },
        diffs,
    )


# ---------------------------------------------------------------------------
# ② 节点覆盖
# ---------------------------------------------------------------------------


def _coverage_from_graph(
    *, v2_graph: Mapping[str, Any] | None, projection: Any, rule_keys: set[str]
) -> dict[str, set[tuple[str, ...]]]:
    """``{kind: {(rule_key, 边起点, 边终点)}}``——从**已写图**（优先）或投影产物收集覆盖事实。

    - ``subject`` / ``object`` / ``condition`` / ``exception``：按**边身份**计数（同一条规则
      的两条 ``HAS_OBJECT`` 边是两个事实，不能按终点去重）；
    - ``field``：按 ``(规则, 字段节点名)`` 去重（字段覆盖是"名字出现过"）。
    """

    out: dict[str, set[tuple[str, ...]]] = {kind: set() for kind in NODE_COVERAGE_KINDS}

    def _add(rule_key: str, rel_type: str, source: str, target: str) -> None:
        if rel_type == "HAS_SUBJECT":
            out["subject"].add((rule_key, source, target))
        elif rel_type == "HAS_OBJECT":
            out["object"].add((rule_key, source, target))
        elif rel_type == "HAS_CONDITION":
            out["condition"].add((rule_key, source, target))
        elif rel_type == "HAS_EXCEPTION":
            out["exception"].add((rule_key, source, target))
        if rel_type in ("HAS_SUBJECT", "HAS_OBJECT") and not target.startswith(
            (projector.DOCTYPE_NODE_PREFIX, projector.LITERAL_NODE_PREFIX)
        ):
            out["field"].add((rule_key, target))

    if isinstance(v2_graph, Mapping) and v2_graph:
        for row in _sequence(v2_graph.get("edges")):
            item = _mapping(row)
            props = _mapping(item.get("properties"))
            if str(props.get("layer")) != projector.LAYER_PLAN:
                continue
            rule_key = _text(props.get("rule_id"))
            if not rule_key or rule_key not in rule_keys:
                continue
            _add(
                rule_key,
                str(item.get("type") or ""),
                str(item.get("source") or ""),
                str(item.get("target") or ""),
            )
        return out
    if projection is None:
        return out
    for edge in getattr(projection, "edges", ()) or ():
        attrs = _mapping(edge.attributes)
        if str(attrs.get("layer")) != projector.LAYER_PLAN:
            continue
        rule_key = _text(attrs.get("rule_id"))
        if not rule_key or rule_key not in rule_keys:
            continue
        _add(rule_key, str(edge.type), str(edge.source), str(edge.target))
    return out


def _node_coverage(
    *,
    plans: Sequence[Mapping[str, Any]],
    denominator_keys: set[str],
    projection: Any,
    v2_graph: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    covered = _coverage_from_graph(
        v2_graph=v2_graph, projection=projection, rule_keys=denominator_keys
    )
    expected = {kind: 0 for kind in NODE_COVERAGE_KINDS}
    for row in plans:
        if str(row.get("rule_key")) not in denominator_keys:
            continue
        expected["subject"] += int(row.get("subject_expected") or 0)
        expected["object"] += int(row.get("object_expected") or 0)
        expected["field"] += int(row.get("field_expected") or 0)
        expected["condition"] += int(row.get("conditions_total") or 0)
        expected["exception"] += int(row.get("exceptions_total") or 0)

    diffs: list[dict[str, Any]] = []
    metric: dict[str, Any] = {}
    for kind in NODE_COVERAGE_KINDS:
        expected_total = expected[kind]
        covered_total = len(covered[kind])
        status = (
            "not_applicable"
            if expected_total == 0
            else ("complete" if covered_total >= expected_total else "incomplete")
        )
        metric[kind] = {
            "expected": expected_total,
            "covered": covered_total,
            "ratio": _ratio(covered_total, expected_total),
            "status": status,
        }
        if status == "incomplete":
            diffs.append(
                _diff(
                    diff_class="node_coverage",
                    severity=SEVERITY_BLOCKING,
                    reason_code=REASON_NODE_COVERAGE_INCOMPLETE,
                    detail={
                        "kind": kind,
                        "expected": expected_total,
                        "covered": covered_total,
                    },
                )
            )
    return metric, diffs


# ---------------------------------------------------------------------------
# ④ 计划缺口 / semantic
# ---------------------------------------------------------------------------


def _plan_gaps(
    *,
    denominator: Sequence[Mapping[str, Any]],
    plan_by_key: Mapping[str, Mapping[str, Any]],
    block: Mapping[str, Any],
    plans: Sequence[Mapping[str, Any]],
    scope: str = GATE_SCOPE_GOLDEN,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """计划缺口 / semantic / non_executable。

    声明来源按作用域：``golden_manifest`` 取自 manifest 块；``version_plan_rows``
    由**该版本 census 自证**（semantic 逐条 advisory 记账；non_executable 仍然阻断——
    已发布版本里存在不可执行计划就是漏规则）。
    """

    if scope == GATE_SCOPE_VERSION:
        declared_semantic = {
            str(item.get("atomic_id") or atomic_id_of_rule_key(item.get("rule_key")))
            for item in plans
            if "semantic" in str(item.get("planner") or "")
            or "semantic" in str(item.get("status") or "")
        }
        declared_non_exec: set[str] = set()
    else:
        declared_semantic = {
            str(item.get("atomic_id"))
            for item in _sequence(block.get("semantic_expected"))
            if isinstance(item, Mapping) and item.get("atomic_id")
        }
        declared_non_exec = {
            str(item.get("atomic_id"))
            for item in _sequence(block.get("non_executable_expected"))
            if isinstance(item, Mapping) and item.get("atomic_id")
        }
    missing: list[str] = []
    semantic_keys: list[str] = []
    undeclared: list[str] = []
    non_exec: list[str] = []
    downgraded: list[str] = []
    for item in denominator:
        key = str(item["rule_key"])
        atomic_id = str(item["atomic_id"])
        row = plan_by_key.get(key)
        if row is None:
            missing.append(key)
            continue
        status = str(row.get("status") or "")
        planner = str(row.get("planner") or "")
        if status == "non_executable" and atomic_id not in declared_non_exec:
            non_exec.append(key)
        if status == "downgraded_semantic":
            downgraded.append(key)
        if "semantic" in planner or "semantic" in status:
            semantic_keys.append(key)
            if atomic_id not in declared_semantic:
                undeclared.append(key)
    total_semantic = sum(
        1
        for row in plans
        if "semantic" in str(row.get("planner") or "") or "semantic" in str(row.get("status") or "")
    )
    total_non_exec = sum(1 for row in plans if str(row.get("status") or "") == "non_executable")
    return (
        {
            "plan_rows_missing": sorted(missing),
            "plan_rows_missing_total": len(missing),
            "semantic_total": total_semantic,
            "semantic_rule_keys": sorted(semantic_keys),
            "undeclared_semantic": sorted(undeclared),
            "non_executable_total": total_non_exec,
            "non_executable_keys": sorted(non_exec),
            "hybrid_downgraded_total": len(downgraded),
            "hybrid_downgraded_keys": sorted(downgraded),
            "declared_semantic_total": len(declared_semantic),
            "declared_non_executable_total": len(declared_non_exec),
            "declaration_source": (
                "version_census" if scope == GATE_SCOPE_VERSION else "manifest.projection_gate"
            ),
            "scope": scope,
        },
        [],
    )


# ---------------------------------------------------------------------------
# ⑤ 判定差异（Tier A）
# ---------------------------------------------------------------------------


def _verdict_metric(
    *,
    verdicts: Mapping[str, Any] | None,
    block: Mapping[str, Any],
    numerator_keys: Mapping[str, Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    config = _mapping(block.get("verdict_comparison"))
    required = bool(config.get("required", True))
    min_cases = int(config.get("min_cases") or 0)
    payload = _mapping(verdicts)
    diffs: list[dict[str, Any]] = []
    if not payload:
        return diffs, {
            "required": required,
            "tier": config.get("tier") or VERDICT_TIER_A,
            "cases_compared": 0,
            "diff_total": 0,
            "diffs": [],
            "cases_skipped": [
                {"reason_code": REASON_GOLDEN_REVIEW_LIVE_GATED, "owner_task": "E5"},
                {"reason_code": REASON_NO_VERDICT_COMPARISON_INPUT, "owner_task": "E3.4"},
            ],
        }
    compared = int(payload.get("cases_compared") or 0)
    pairs = int(payload.get("pairs_compared") or 0)
    items = [dict(item) for item in _sequence(payload.get("diffs")) if isinstance(item, Mapping)]
    for item in items:
        rule_ref = _text(item.get("rule_ref"))
        key = _text(item.get("rule_key")) or (rule_ref if rule_ref in numerator_keys else None)
        diffs.append(
            _diff(
                diff_class="verdict",
                severity=SEVERITY_BLOCKING
                if str(item.get("severity") or SEVERITY_BLOCKING) == SEVERITY_BLOCKING
                else SEVERITY_ADVISORY,
                reason_code=str(item.get("reason_code") or "verdict_diff"),
                rule_key=key,
                detail={**item, "tier": config.get("tier") or VERDICT_TIER_A},
                evidence=dict(_mapping(item.get("evidence"))),
            )
        )
    if compared > 0 and pairs == 0:
        # **如实标注合取的真实强度**：跑过场景 ≠ 比对过规则。这里不阻断（运行时"0 对"
        # 是"该版本的规则与这批合成文档无关"的正常状态，阻断会让门禁对任何租户恒不可通过）；
        # 由 advisory diff + warning + boundary 明写它不构成"判定一致"的证据。
        diffs.append(
            _diff(
                diff_class="verdict",
                severity=SEVERITY_ADVISORY,
                reason_code=REASON_VERDICT_NO_RULE_PAIRS,
                detail={"cases_compared": compared, "pairs_compared": 0},
            )
        )
    return diffs, {
        "required": required,
        "tier": payload.get("tier") or config.get("tier") or VERDICT_TIER_A,
        "keyspace_note": payload.get("keyspace_note") or KEYSPACE_NOTE,
        "cases_compared": compared,
        "pairs_compared": pairs,
        "cases_total": int(payload.get("cases_total") or 0),
        "min_cases": min_cases,
        "diff_total": len(items),
        "diffs": items[:50],
        "cases_skipped": [
            dict(item)
            for item in _sequence(payload.get("cases_skipped"))
            if isinstance(item, Mapping)
        ]
        + [{"reason_code": REASON_GOLDEN_REVIEW_LIVE_GATED, "owner_task": "E5"}],
    }


# ---------------------------------------------------------------------------
# ⑥ 旧图：空转换 / 低置信 / 孤儿边
# ---------------------------------------------------------------------------


def _legacy_graph_metric(
    *,
    legacy_graph: Mapping[str, Any] | None,
    legacy_rule_codes: Sequence[str] | None,
    census_incompatible: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    diffs: list[dict[str, Any]] = []
    skipped_blocking = [
        {"rule_key": item.get("rule_key"), "reason": item.get("reason")}
        for item in census_incompatible
    ]
    if not isinstance(legacy_graph, Mapping) or not legacy_graph:
        return (
            {
                "graph_id": None,
                "node_total": 0,
                "edge_total": 0,
                "edge_type_counts": {},
                "empty_conversion_total": None,
                "empty_conversion_ratio": None,
                "low_confidence_edge_total": 0,
                "low_confidence_node_total": 0,
                "orphan_edge_total": 0,
                "v2_legacy_skipped": skipped_blocking,
                "v2_legacy_skipped_total": len(skipped_blocking),
                "available": False,
            },
            diffs,
        )
    nodes = [_mapping(row) for row in _sequence(legacy_graph.get("nodes"))]
    edges = [_mapping(row) for row in _sequence(legacy_graph.get("edges"))]
    node_names = {str(row.get("name")) for row in nodes}
    type_counts: dict[str, int] = {}
    per_rule: dict[str, int] = {}
    low_edges = 0
    orphan = 0
    for row in edges:
        rel_type = str(row.get("type") or "")
        type_counts[rel_type] = type_counts.get(rel_type, 0) + 1
        props = _mapping(row.get("properties"))
        rule_code = _text(props.get("rule_id"))
        if rule_code and rel_type in LEGACY_EXECUTION_EDGE_TYPES:
            per_rule[rule_code] = per_rule.get(rule_code, 0) + 1
        if props.get("low_confidence") is True:
            low_edges += 1
        if str(row.get("source")) not in node_names or str(row.get("target")) not in node_names:
            orphan += 1
    low_nodes = sum(
        1 for row in nodes if _mapping(row.get("properties")).get("low_confidence") is True
    )
    codes = [str(item) for item in (legacy_rule_codes or ())]
    empty = [code for code in codes if per_rule.get(code, 0) <= 0]
    for code in empty:
        diffs.append(
            _diff(
                diff_class="legacy_graph",
                severity=SEVERITY_ADVISORY,
                reason_code="legacy_graph_empty",
                rule_key=None,
                detail={"rule_code": code, "execution_edge_types": list(LEGACY_EXECUTION_EDGE_TYPES)},
            )
        )
    for index in range(orphan):
        diffs.append(
            _diff(
                diff_class="legacy_graph",
                severity=SEVERITY_ADVISORY,
                reason_code="orphan_edge",
                detail={"index": index},
            )
        )
    return (
        {
            "graph_id": legacy_graph.get("graph_id"),
            "node_total": len(nodes),
            "edge_total": len(edges),
            "edge_type_counts": {key: type_counts[key] for key in sorted(type_counts)},
            "edge_per_rule": {key: per_rule[key] for key in sorted(per_rule)},
            "rules_total": len(codes),
            "empty_conversion_total": len(empty),
            "empty_conversion_ratio": _ratio(len(empty), len(codes)) if codes else None,
            "empty_conversion_rule_codes": sorted(empty)[:50],
            "low_confidence_edge_total": low_edges,
            "low_confidence_node_total": low_nodes,
            "orphan_edge_total": orphan,
            "v2_legacy_skipped": skipped_blocking,
            "v2_legacy_skipped_total": len(skipped_blocking),
            "available": True,
        },
        diffs,
    )


# ---------------------------------------------------------------------------
# 人工确认与 LLM 解释（fail-closed）
# ---------------------------------------------------------------------------


def _normalize_confirmations(
    confirmations: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    actions = set(_confirmation_actions())
    out: list[dict[str, Any]] = []
    for item in confirmations or ():
        if not isinstance(item, Mapping):
            continue
        diff_id = _text(item.get("diff_id"))
        decision = _text(item.get("decision"))
        if not diff_id or decision not in actions:
            continue
        out.append(
            {
                "diff_id": diff_id,
                "decision": decision,
                "reason_code": _text(item.get("reason_code")) or "manual_review",
                "rationale": str(item.get("rationale") or "")[:1000],
                "actor": _text(item.get("actor")),
                "at": _text(item.get("at")) or _utcnow().isoformat(),
                "evidence_refs": [
                    dict(ref)
                    for ref in _sequence(item.get("evidence_refs"))
                    if isinstance(ref, Mapping)
                ],
            }
        )
    return sorted(out, key=lambda row: (row["diff_id"], row["decision"]))


def build_explain_resolver(
    *,
    plan_by_key: Mapping[str, Mapping[str, Any]] = None,
    census_incompatible: Sequence[Mapping[str, Any]] = (),
    v2_graph: Mapping[str, Any] | None = None,
    legacy_graph: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """可解析事实的索引（机械引用门的**判据**；不含任何"看起来像"的宽松匹配）。"""

    plan_hashes: set[str] = set()
    skip_reasons: set[str] = set()
    rule_keys: set[str] = set()
    for key, row in dict(plan_by_key or {}).items():
        rule_keys.add(str(key))
        value = _text(_mapping(row).get("plan_hash"))
        if value:
            plan_hashes.add(value)
        reason = _text(_mapping(row).get("reason"))
        if reason:
            skip_reasons.add(reason)
    for item in census_incompatible or ():
        reason = _text(_mapping(item).get("reason"))
        if reason:
            skip_reasons.add(reason)
        key = _text(_mapping(item).get("rule_key"))
        if key:
            rule_keys.add(key)
    edges: dict[str, list[dict[str, Any]]] = {}
    for name, graph in (("v2", v2_graph), ("legacy", legacy_graph)):
        bucket: list[dict[str, Any]] = []
        for row in _sequence(_mapping(graph).get("edges")):
            item = _mapping(row)
            props = _mapping(item.get("properties"))
            bucket.append(
                {
                    "id": _text(item.get("id")),
                    "source": _text(item.get("source")),
                    "target": _text(item.get("target")),
                    "type": _text(item.get("type")),
                    "rule_id": _text(props.get("rule_id")),
                    "graph_id": _text(_mapping(graph).get("graph_id")),
                    "side": name,
                }
            )
        edges[name] = bucket
    return {
        "plan_hashes": plan_hashes,
        "skip_reasons": skip_reasons,
        "rule_keys": rule_keys,
        "edges": edges,
    }


def _explain_ref_resolvable(ref: Mapping[str, Any], resolver: Mapping[str, Any]) -> bool:
    """**逐条解析**一个引用；解析不到一律 False（绝不"非空即通过"）。"""

    kind = _text(ref.get("kind")) or _text(ref.get("ref_kind"))
    if kind not in EXPLAIN_REF_KINDS:
        return False
    if kind == "plan_hash":
        value = _text(ref.get("value")) or _text(ref.get("plan_hash"))
        return bool(value) and value in set(resolver.get("plan_hashes") or ())
    if kind == "skipped_reason":
        value = _text(ref.get("reason")) or _text(ref.get("value"))
        return bool(value) and value in set(resolver.get("skip_reasons") or ())
    if kind == "rule_key":
        value = _text(ref.get("rule_key")) or _text(ref.get("value"))
        return bool(value) and value in set(resolver.get("rule_keys") or ())
    # graph_edge：必须能在**该图**里解析到（按 id，或按 source/target/type[/rule_id]）
    side = _text(ref.get("side")) or _text(ref.get("graph"))
    graph_id = _text(ref.get("graph_id"))
    candidates: list[dict[str, Any]] = []
    edges = _mapping(resolver.get("edges"))
    for name in (side,) if side in ("v2", "legacy") else ("v2", "legacy"):
        candidates.extend(
            row for row in _sequence(edges.get(name)) if isinstance(row, Mapping)
        )
    if graph_id:
        candidates = [row for row in candidates if _text(row.get("graph_id")) == graph_id]
    if not candidates:
        return False
    edge_id = _text(ref.get("id"))
    if edge_id:
        return any(_text(row.get("id")) == edge_id for row in candidates)
    source = _text(ref.get("source"))
    target = _text(ref.get("target"))
    rel_type = _text(ref.get("type")) or _text(ref.get("rel_type"))
    rule_id = _text(ref.get("rule_id"))
    if not (source and target and rel_type):
        return False
    return any(
        _text(row.get("source")) == source
        and _text(row.get("target")) == target
        and _text(row.get("type")) == rel_type
        and (rule_id is None or _text(row.get("rule_id")) == rule_id)
        for row in candidates
    )


def explain_refs_resolvable(
    refs: Sequence[Mapping[str, Any]], resolver: Mapping[str, Any]
) -> bool:
    """**全部门**引用都要解析得到（空引用集 = 不过门）。"""

    if not refs:
        return False
    return all(_explain_ref_resolvable(ref, resolver) for ref in refs)


def _apply_llm_explain(
    item: dict[str, Any],
    llm_explain: Callable[..., Any] | None,
    resolver: Mapping[str, Any],
) -> None:
    """LLM 解释**默认关闭**；开启时必须过机械引用门，否则保持 unexplained（Q4）。

    机械引用门 = ``evidence_refs`` **逐条**能在库/图里解析（``plan_hash`` 存在于该版本的
    计划行；``graph_edge`` 能在该图里按 id 或 source/target/type 命中；``skipped_reason``
    存在于该版本 census；``rule_key`` 属于该版本）。**解析不到 ⇒ 保持 unexplained**。
    """

    if llm_explain is None:
        return
    try:
        suggestion = llm_explain(dict(item))
    except Exception:  # noqa: BLE001 - 解释失败绝不冒泡，也绝不冒充成功
        logger.warning("LLM 解释调用失败（保持 unexplained）: %s", item.get("diff_id"))
        return
    payload = _mapping(suggestion)
    reason_code = _text(payload.get("reason_code"))
    refs = [ref for ref in _sequence(payload.get("evidence_refs")) if isinstance(ref, Mapping)]
    if reason_code not in EXPLAIN_REASON_CODES:
        return
    if not explain_refs_resolvable(refs, resolver):
        return
    item["explain"] = {
        "reason_code": reason_code,
        "source": "llm",
        "verified": True,
        "verified_by_reason": VERIFICATION_LLM,
        "verification": VERIFICATION_LLM,
        "evidence_refs": [dict(ref) for ref in refs],
        "model_note": str(payload.get("note") or "")[:500],
    }


# ============================================================================
# ⑤ Tier A：同一批合成文档 + 同一批**边驱动检查**分别跑两图（零 LLM / 零 OCR）
# ============================================================================

#: 键空间说明（两图的 ``rule_id`` **不可比**：旧 ``R%04d`` vs V2 ``v2.<atomic_id>``）。
KEYSPACE_NOTE = (
    "两图 rule_id 键空间不可比（旧 R%04d vs V2 v2.<atomic_id>）；对齐键取 "
    "rule_text（两侧都来自同一条规则的原文），差异逐条落 diffs 并标注 keyspace"
)
#: 单侧出现的规则（V2 侧 15 条例外天然只在一边有边）⇒ advisory，不阻断。
REASON_VERDICT_SINGLE_SIDED = "verdict_rule_single_sided"
REASON_VERDICT_RESULT_MISMATCH = "verdict_result_mismatch"
REASON_VERDICT_REASON_MISMATCH = "verdict_reason_mismatch"
#: ``ReviewResult.rule_text`` 为空（图谱边没带规则原文）⇒ advisory，**不静默丢弃**。
REASON_VERDICT_TEXT_MISSING = "verdict_rule_text_missing"
#: Tier A 跑过场景但**一对规则都没比过**（该版本的规则与这批合成文档无关）⇒ advisory；
#: 此时 ``cases_compared >= min_cases`` **不构成**"判定一致"的证据（boundary 已明写）。
REASON_VERDICT_NO_RULE_PAIRS = "verdict_no_rule_pairs"


def load_verdict_scenarios(
    source: str | None = None, *, root: Path | str | None = None
) -> tuple[list[Mapping[str, Any]] | None, str | None]:
    """按 ``<path>:<name>`` 载入场景数据（**数据驱动**；不写死任何业务分支）。

    返回 ``(scenarios, reason_code)``：载不到时 ``(None, "scenario_source_missing")``。
    """

    spec = _text(source) or DEFAULT_SCENARIO_SOURCE
    if ":" not in spec:
        return None, "scenario_source_missing"
    rel, _, name = spec.rpartition(":")
    base = Path(root) if root is not None else repo_root()
    path = (base / rel).resolve()
    try:
        import importlib.util

        module_spec = importlib.util.spec_from_file_location(
            "_e34_verdict_scenarios", path
        )
        if module_spec is None or module_spec.loader is None:
            return None, "scenario_source_missing"
        module = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(module)
        scenarios = getattr(module, name, None)
    except Exception:  # noqa: BLE001 - 数据源不可用 ⇒ 显式登记，不伪造
        logger.warning("Tier A 场景数据源不可用: %s", path, exc_info=True)
        return None, "scenario_source_missing"
    if not isinstance(scenarios, (list, tuple)) or not scenarios:
        return None, "scenario_source_missing"
    return [item for item in scenarios if isinstance(item, Mapping)], None


def _verdict_rows(results: Sequence[Any]) -> list[dict[str, Any]]:
    """``ReviewResult[]`` → 可比行（``rule_text`` 对齐；``rule_id`` 原样保留作证据）。"""

    rows: list[dict[str, Any]] = []
    for item in results:
        detail = getattr(item, "detail", None)
        detail = detail if isinstance(detail, Mapping) else {}
        rows.append(
            {
                "rule_ref": _text(detail.get("rule_id")) or _text(getattr(item, "rule_id", None)),
                "rule_text": _text(getattr(item, "rule_text", None)) or "",
                "result": str(getattr(item, "result", "") or ""),
                "reason_code": _text(detail.get("reason")) or "",
                "check_category": _text(getattr(item, "check_category", None)),
            }
        )
    return rows


def compare_verdicts(
    *,
    db: Session,
    tenant_id: uuid.UUID,
    contract: Any,
    scenarios: Sequence[Mapping[str, Any]],
    v2_graph_id: str,
    legacy_graph_id: str | None,
    client: Any,
    docs_factory: Any = None,
) -> dict[str, Any]:
    """两图各跑一遍同样的 8 个合成场景，按 ``(rule_text, result, reason)`` 比对。

    **零 LLM / 零 OCR**：文档由 ``extracted_fields`` 直接构造（``ocr_status=done``），
    判定全部走 ``graph_review_service`` 的边驱动检查。
    """

    from ..models.contract import Contract
    from ..models.document import Document
    from . import graph_review_service

    diffs: list[dict[str, Any]] = []
    cases_skipped: list[dict[str, Any]] = []
    cases_compared = 0
    pairs_compared = 0
    if not legacy_graph_id:
        return {
            "tier": VERDICT_TIER_A,
            "cases_total": len(scenarios),
            "cases_compared": 0,
            "pairs_compared": 0,
            "diffs": [],
            "cases_skipped": [
                {"reason_code": REASON_LEGACY_GRAPH_MISSING, "cases": len(scenarios)}
            ],
            "keyspace_note": KEYSPACE_NOTE,
        }
    for index, scenario in enumerate(scenarios):
        scenario_id = str(scenario.get("id") or f"scenario-{index}")
        docs_spec = [item for item in _sequence(scenario.get("docs")) if isinstance(item, Mapping)]
        contract_obj = Contract(
            tenant_id=tenant_id,
            rule_set_id=getattr(contract, "rule_set_id", None),
            contract_no=f"E34-{scenario_id}",
            alias_list=[],
            status="uploaded",
            note="E3.4 Tier A 合成场景",
        )
        contract_obj.id = uuid.uuid4()
        docs: list[Any] = []
        for position, spec in enumerate(docs_spec):
            doc = Document(
                tenant_id=tenant_id,
                contract_id=contract_obj.id,
                file_name=f"{scenario_id}_{position}_{spec.get('doc_type')}.pdf",
                file_path=f"synthetic://{scenario_id}/{position}",
                file_type="pdf",
                doc_type=str(spec.get("doc_type") or ""),
                is_required=False,
                ocr_status="done",
                ocr_confidence=1.0,
                extracted_fields=dict(_mapping(spec.get("fields"))),
                has_stamp=spec.get("has_stamp"),
            )
            doc.id = uuid.uuid4()
            docs.append(doc)
        try:
            v2_results = graph_review_service.run_graph_review_with_contract(
                db, tenant_id, contract_obj, docs, client, graph_id=v2_graph_id
            )
            legacy_results = graph_review_service.run_graph_review_with_contract(
                db, tenant_id, contract_obj, docs, client, graph_id=legacy_graph_id
            )
        except Exception:  # noqa: BLE001 - 单场景失败不伪造通过，显式登记
            logger.warning("Tier A 场景 %s 执行失败", scenario_id, exc_info=True)
            cases_skipped.append(
                {"reason_code": REASON_READ_FAILED, "scenario_id": scenario_id}
            )
            continue
        cases_compared += 1
        v2_rows = _verdict_rows(v2_results)
        legacy_rows = _verdict_rows(legacy_results)
        # **多重集比对**（不是 dict 索引）：同一 rule_text 的第二条规则也要参与比对，
        # 否则会静默漏判（E5 扩大场景源后必然踩到）。空 rule_text **不丢弃**，记 advisory。
        def _sorted_rows(rows: Sequence[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
            grouped: dict[str, list[dict[str, Any]]] = {}
            for row in rows:
                text = str(row.get("rule_text") or "")
                if not text:
                    diffs.append(
                        _diff(
                            diff_class="verdict",
                            severity=SEVERITY_ADVISORY,
                            reason_code=REASON_VERDICT_TEXT_MISSING,
                            rule_key=row.get("rule_ref"),
                            detail={
                                "scenario_id": scenario_id,
                                "side": "v2" if rows is v2_rows else "legacy",
                                "result": row.get("result"),
                            },
                        )
                    )
                    continue
                grouped.setdefault(text, []).append(dict(row))
            for items in grouped.values():
                items.sort(
                    key=lambda item: (
                        str(item.get("rule_ref") or ""),
                        str(item.get("result") or ""),
                        str(item.get("reason_code") or ""),
                    )
                )
            return grouped

        v2_by_text = _sorted_rows(v2_rows)
        legacy_by_text = _sorted_rows(legacy_rows)
        for text in sorted(set(v2_by_text) | set(legacy_by_text)):
            lefts = v2_by_text.get(text, [])
            rights = legacy_by_text.get(text, [])
            for position in range(max(len(lefts), len(rights))):
                left = lefts[position] if position < len(lefts) else None
                right = rights[position] if position < len(rights) else None
                if left is None or right is None:
                    diffs.append(
                        _diff(
                            diff_class="verdict",
                            severity=SEVERITY_ADVISORY,
                            reason_code=REASON_VERDICT_SINGLE_SIDED,
                            rule_key=(left or right or {}).get("rule_ref"),
                            detail={
                                "scenario_id": scenario_id,
                                "rule_text": text,
                                "ordinal": position,
                                "side": "v2" if right is None else "legacy",
                                "result": (left or right or {}).get("result"),
                            },
                        )
                    )
                    continue
                pairs_compared += 1
                if left["result"] != right["result"]:
                    diffs.append(
                        _diff(
                            diff_class="verdict",
                            severity=SEVERITY_BLOCKING,
                            reason_code=REASON_VERDICT_RESULT_MISMATCH,
                            rule_key=left.get("rule_ref"),
                            atomic_id=atomic_id_of_rule_key(left.get("rule_ref")),
                            detail={
                                "scenario_id": scenario_id,
                                "rule_text": text,
                                "ordinal": position,
                                "v2": left,
                                "legacy": right,
                            },
                            evidence={
                                "v2_rule_ref": left["rule_ref"],
                                "legacy_rule_ref": right["rule_ref"],
                            },
                        )
                    )
                elif left["reason_code"] != right["reason_code"]:
                    diffs.append(
                        _diff(
                            diff_class="verdict",
                            severity=SEVERITY_ADVISORY,
                            reason_code=REASON_VERDICT_REASON_MISMATCH,
                            rule_key=left.get("rule_ref"),
                            detail={
                                "scenario_id": scenario_id,
                                "rule_text": text,
                                "ordinal": position,
                                "v2_reason": left["reason_code"],
                                "legacy_reason": right["reason_code"],
                            },
                        )
                    )
    return {
        "tier": VERDICT_TIER_A,
        "cases_total": len(scenarios),
        "cases_compared": cases_compared,
        # **实际比对过的规则对数**（``cases_compared`` 只是"跑过的场景数"）
        "pairs_compared": pairs_compared,
        "diffs": diffs,
        "cases_skipped": cases_skipped,
        "keyspace_note": KEYSPACE_NOTE,
    }


# ============================================================================
# 编排：读侧 + 落库（真 PG / 假 Neo4j；零写图）
# ============================================================================


def read_graph_rows_safe(
    client: Any, *, graph_id: str, tenant_id: uuid.UUID
) -> tuple[dict[str, Any] | None, str | None]:
    """读图（**只读**）；失败返回 ``(None, reason)``，绝不抛。"""

    try:
        data = vgs.read_graph_rows(client, graph_id=graph_id, tenant_id=tenant_id)
    except Exception:  # noqa: BLE001 - Neo4j 不可达 ⇒ insufficient_data，不抛 500
        logger.warning("读图失败（按 insufficient_data 处理）: graph_id=%s", graph_id, exc_info=True)
        return None, REASON_READ_FAILED
    return (data if isinstance(data, Mapping) else None), None


def run_comparison(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    version_id: uuid.UUID | None = None,
    client: Any = None,
    project: bool = False,
    confirmations: Sequence[Mapping[str, Any]] | None = None,
    llm_explain: Callable[..., Any] | None = None,
    manifest: Mapping[str, Any] | None = None,
    manifest_path: Path | str | None = None,
    verdicts: Mapping[str, Any] | None = None,
    legacy_rule_codes: Sequence[str] | None = None,
    projector_version: str = projector.PROJECTOR_VERSION,
    denominator_scope: str = GATE_SCOPE_VERSION,
) -> dict[str, Any]:
    """读事实 → 对比 → 返回报告（**不落库**；对比服务零写图）。

    ``project=False``（默认）时**不投影**，只读已有台账行与图；缺投影 ⇒
    ``insufficient_data``（``projection_not_ready``）。E3.2 的前置序由门禁侧机器化
    （未先 publish / 未投影 ⇒ 拒绝切换）。

    **分母作用域默认 :data:`GATE_SCOPE_VERSION`**（运行时口径，Lead 裁决 2026-11-22）：
    端点/服务读路径问的是"**这个版本**有没有漏规则"；黄金集口径只在 CI 侧
    （``scripts/update_projection_gate.py --check`` 与黄金集用例）使用。

    ``confirmations=None`` 时**合并**该版本已落库结论里的确认（按稳定 ``diff_id``），
    使"经确认"可复用、重跑不丢。
    """

    tenant_id = uuid.UUID(str(tenant_id))
    rule_set_id = uuid.UUID(str(rule_set_id))

    version: RuleSetVersion | None = None
    if version_id is not None:
        version = db.execute(
            select(RuleSetVersion).where(
                RuleSetVersion.tenant_id == tenant_id,
                RuleSetVersion.id == uuid.UUID(str(version_id)),
            )
        ).scalars().first()
    else:
        version = vgs.active_published_version(
            db, tenant_id=tenant_id, rule_set_id=rule_set_id
        )
    if version is None:
        return compose_report(
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            version_id=version_id or rule_set_id,
            manifest=manifest if manifest is not None else load_manifest(manifest_path),
            insufficient_reason=REASON_NO_PUBLISHED_VERSION,
            projector_version=projector_version,
        )

    block_manifest = manifest if manifest is not None else load_manifest(manifest_path)
    resolution = vgs.resolve_version_graph(
        db,
        tenant_id=tenant_id,
        version_id=version.id,
        rule_set_id=rule_set_id,
        projector_version=projector_version,
    )
    if resolution.graph_id is None:
        return compose_report(
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            version_id=version.id,
            served_version_id=resolution.served_version_id,
            manifest=block_manifest,
            insufficient_reason=resolution.reason_code or REASON_PROJECTION_NOT_READY,
            projector_version=projector_version,
        )
    row = vgs.get_projection_row(
        db, tenant_id=tenant_id, version_id=version.id, projector_version=projector_version
    )
    if row is None or str(row.status) != "projected":
        return compose_report(
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            version_id=version.id,
            served_version_id=resolution.served_version_id,
            manifest=block_manifest,
            insufficient_reason=REASON_PROJECTION_NOT_READY,
            projector_version=projector_version,
        )

    if client is None:
        from ..neo4j_client import get_neo4j_client

        client = get_neo4j_client()

    v2_graph, read_reason = read_graph_rows_safe(
        client, graph_id=str(resolution.graph_id), tenant_id=tenant_id
    )
    if v2_graph is None:
        return compose_report(
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            version_id=version.id,
            served_version_id=resolution.served_version_id,
            manifest=block_manifest,
            insufficient_reason=read_reason or REASON_READ_FAILED,
            projector_version=projector_version,
        )

    legacy_graph_id: str | None = None
    legacy_graph: Mapping[str, Any] | None = None
    try:
        legacy_graph_id = vgs._legacy_graph_id(  # noqa: SLF001 - 与读侧同一口径（快照最近一条）
            db, tenant_id=tenant_id, rule_set_id=rule_set_id
        )[0]
    except Exception:  # noqa: BLE001 - 没有 legacy 图不是致命错误
        legacy_graph_id = None
    if legacy_graph_id:
        legacy_graph, _reason = read_graph_rows_safe(
            client, graph_id=legacy_graph_id, tenant_id=tenant_id
        )

    census = census_for_version(db, tenant_id=tenant_id, version_id=version.id)
    # 运行时分母 = 被问版本自身 plan rows 的 atomic_id 全集（自证口径）
    runtime_denominator = [
        {
            "atomic_id": row.get("atomic_id"),
            "rule_key": str(row.get("rule_key")),
            "case_id": None,
        }
        for row in _sequence(census.get("plans"))
        if isinstance(row, Mapping) and _text(row.get("rule_key"))
    ]
    if confirmations is None:
        prior = latest_comparison(
            db, tenant_id=tenant_id, version_id=version.id, projector_version=projector_version
        )
        confirmations = (
            _sequence(_mapping(prior.report).get("confirmations")) if prior is not None else []
        )
    ledger = _ledger_payload(db, tenant_id=tenant_id, version_id=version.id)
    drift = _legacy_drift(db, tenant_id=tenant_id, rule_set_id=rule_set_id)
    projection = None
    try:
        projection = vgs.expected_projection_for_version(
            db, tenant_id=tenant_id, version_id=version.id, projector_version=projector_version
        ).projection
    except Exception:  # noqa: BLE001 - 期望侧不可用时退化为"只信已写图"
        logger.warning("期望投影重放失败（只用已写图）: version=%s", version.id, exc_info=True)

    # Tier A（metric ⑤）：同一批合成文档 + 同一批边驱动检查，两图各跑一次
    if verdicts is None:
        block = projection_gate_block(block_manifest)
        config = _mapping(_mapping(block).get("verdict_comparison"))
        scenarios, scenario_reason = load_verdict_scenarios(config.get("scenario_source"))
        if scenarios is None:
            verdicts = {
                "tier": VERDICT_TIER_A,
                "cases_total": 0,
                "cases_compared": 0,
                "diffs": [],
                "cases_skipped": [{"reason_code": scenario_reason or "scenario_source_missing"}],
                "keyspace_note": KEYSPACE_NOTE,
            }
        else:
            contract = _legacy_contract(db, tenant_id=tenant_id, rule_set_id=rule_set_id)
            verdicts = compare_verdicts(
                db=db,
                tenant_id=tenant_id,
                contract=contract,
                scenarios=scenarios,
                v2_graph_id=str(resolution.graph_id),
                legacy_graph_id=legacy_graph_id,
                client=client,
            )

    return compose_report(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        version_id=version.id,
        served_version_id=resolution.served_version_id or version.id,
        denominator=runtime_denominator if denominator_scope == GATE_SCOPE_VERSION else None,
        denominator_scope=denominator_scope,
        manifest=block_manifest,
        census=census,
        projection=projection,
        v2_graph=v2_graph,
        legacy_graph=legacy_graph,
        legacy_graph_id=legacy_graph_id,
        legacy_rule_codes=legacy_rule_codes,
        verdicts=verdicts,
        legacy_drift=drift,
        ledger=ledger,
        confirmations=confirmations,
        llm_explain=llm_explain,
        projector_version=projector_version,
    )


def _legacy_contract(db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID) -> Any:
    """Tier A 的合同上下文（**临时对象**：只为让判定链路拿到规则集/租户，不落库）。"""

    from types import SimpleNamespace

    return SimpleNamespace(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        contract_no="E34-TIER-A",
        id=uuid.uuid4(),
    )


def _ledger_payload(
    db: Session, *, tenant_id: uuid.UUID, version_id: uuid.UUID
) -> dict[str, Any]:
    """台账事实（R7：按 ``pipeline_snapshot.runtime.graph.status`` 口径**只标注**）。"""

    row = vgs.get_projection_row(db, tenant_id=tenant_id, version_id=version_id)
    if row is None:
        return {"declared": False, "status": None, "projected_verified": False, "graph_status": None}
    return {
        "declared": True,
        "status": str(row.status),
        "graph_status": str(row.status),
        "projected_verified": str(row.status) == "projected",
        "attempt": int(row.attempt),
        "compat_edge_count": int(row.compat_edge_count),
    }


def _legacy_drift(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID
) -> dict[str, Any] | None:
    try:
        from .rule_version_backfill import evaluate_legacy_drift

        report = evaluate_legacy_drift(db, tenant_id=tenant_id, rule_set_id=rule_set_id)
    except Exception:  # noqa: BLE001 - E1.4 数据不可用 ⇒ 不阻断（null 语义）
        logger.warning("legacy 漂移报告不可用: rule_set=%s", rule_set_id, exc_info=True)
        return None
    return {
        "drifted": bool(report.drifted),
        "published_version_id": (
            str(report.published_version_id) if report.published_version_id else None
        ),
        "missing_rule_nos": list(report.missing_rule_nos),
        "extra_rule_nos": list(report.extra_rule_nos),
    }


# ============================================================================
# 落库（第 16 张表；upsert 单行）与门禁判据
# ============================================================================


def persist_comparison(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    version_id: uuid.UUID,
    report: Mapping[str, Any],
    actor: str | None = None,
    commit: bool = True,
) -> GraphProjectionComparison:
    """把报告 upsert 进 ``graph_projection_comparisons``（**就地更新**，不新建行）。"""

    row = db.execute(
        select(GraphProjectionComparison).where(
            GraphProjectionComparison.tenant_id == tenant_id,
            GraphProjectionComparison.rule_set_version_id == version_id,
            GraphProjectionComparison.projector_version
            == str(report.get("projector_version") or projector.PROJECTOR_VERSION),
        )
    ).scalars().first()
    gate = _mapping(report.get("gate"))
    values = {
        "rule_set_id": rule_set_id,
        "projector_version": str(
            report.get("projector_version") or projector.PROJECTOR_VERSION
        ),
        "schema_version": str(report.get("schema_version") or COMPARE_SCHEMA_VERSION),
        "graph_id": str(report.get("graph_id") or ""),
        "legacy_graph_id": report.get("legacy_graph_id"),
        "gate_status": str(gate.get("status") or GATE_INSUFFICIENT),
        "reason_code": _text(gate.get("reason_code")),
        "manifest_digest": str(report.get("manifest_digest") or ""),
        "report_hash": str(report.get("report_hash") or ""),
        "denominator_total": int(gate.get("denominator_total") or 0),
        "deducted_total": int(gate.get("deducted_total") or 0),
        "diff_total": len(_sequence(report.get("diffs"))),
        "blocking_diff_total": int(gate.get("blocking_diff_total") or 0),
        "unexplained_diff_total": int(gate.get("unexplained_diff_total") or 0),
        "truncated": bool(report.get("truncated")),
        "truncated_total": int(report.get("truncated_total") or 0),
        "report": dict(report),
        "actor": actor,
    }
    if row is None:
        row = GraphProjectionComparison(
            tenant_id=tenant_id, rule_set_version_id=version_id, **values
        )
        db.add(row)
    else:
        for key, value in values.items():
            setattr(row, key, value)
    db.flush()
    from . import audit_service

    audit_service.record(
        db,
        tenant_id,
        None,
        "graph.projection_compare",
        target_type="graph_projection_comparison",
        target_id=row.id,
        result="success" if values["gate_status"] == GATE_PASSED else values["gate_status"],
        metadata={
            "version_id": str(version_id),
            "graph_id": values["graph_id"],
            "gate_status": values["gate_status"],
            "reason_code": values["reason_code"],
            "report_hash": values["report_hash"],
            "manifest_digest": values["manifest_digest"],
            "diff_total": values["diff_total"],
            "truncated": values["truncated"],
        },
    )
    if commit:
        db.commit()
    return row


def latest_comparison(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    version_id: uuid.UUID,
    projector_version: str = projector.PROJECTOR_VERSION,
) -> GraphProjectionComparison | None:
    return db.execute(
        select(GraphProjectionComparison)
        .where(
            GraphProjectionComparison.tenant_id == tenant_id,
            GraphProjectionComparison.rule_set_version_id == version_id,
            GraphProjectionComparison.projector_version == projector_version,
        )
        .limit(1)
    ).scalars().first()


def _gate_allows(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    manifest: Mapping[str, Any] | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """门禁判据：范围内每个规则集的 active published 版本都有 ``passed`` 且摘要匹配。"""

    block = projection_gate_block(
        manifest if manifest is not None else load_manifest()
    )
    if block is None:
        return False, REASON_MANIFEST_UNAVAILABLE, {"scope": str(rule_set_id)}
    version = vgs.active_published_version(db, tenant_id=tenant_id, rule_set_id=rule_set_id)
    detail: dict[str, Any] = {
        "rule_set_id": str(rule_set_id),
        "manifest_digest": manifest_digest(block),
        "expected_manifest_digest": manifest_digest(block),
    }
    if version is None:
        # E3.2 前置序机器化：没有 active published 版本 ⇒ 没有可投影的事实 ⇒ 拒绝
        return False, REASON_NO_PUBLISHED_VERSION, detail
    detail["version_id"] = str(version.id)
    row = latest_comparison(db, tenant_id=tenant_id, version_id=version.id)
    if row is None:
        return False, REASON_PROJECTION_NOT_READY, detail
    detail["comparison_id"] = str(row.id)
    detail["gate_status"] = str(row.gate_status)
    detail["report_hash"] = str(row.report_hash)
    detail["report_manifest_digest"] = str(row.manifest_digest)
    # 运维要看到"为什么"：把已落库结论的 reason_codes / 边界 / 阻断计数一并透出
    stored = _mapping(row.report)
    stored_gate = _mapping(stored.get("gate"))
    detail["report_reason_codes"] = list(_sequence(stored_gate.get("reason_codes")))
    detail["report_reason_code"] = _text(stored_gate.get("reason_code"))
    detail["report_blocking_diff_total"] = int(stored_gate.get("blocking_diff_total") or 0)
    detail["report_unexplained_diff_total"] = int(stored_gate.get("unexplained_diff_total") or 0)
    report_scope = _text(stored_gate.get("denominator_scope"))
    detail["report_denominator_scope"] = report_scope
    digest = expected_gate_digest(block, report_scope)
    detail["expected_gate_digest"] = digest
    detail["gate_digest_scope"] = report_scope or GATE_SCOPE_GOLDEN
    if str(row.manifest_digest) != digest:
        # 陈旧判据（**作用域感知**）：黄金集作用域比全量块摘要；运行时作用域比
        # ``runtime_gate_config_digest``（min_cases / tier / scenario_source / tolerances 等），
        # 即"改一条黄金集规则不会让所有租户结论全陈旧，但改门禁配置一定让旧结论失效"。
        return False, "manifest_digest_stale", detail
    if str(row.gate_status) != GATE_PASSED:
        return False, str(row.gate_status), detail
    if int(row.unexplained_diff_total) > 0:
        return False, REASON_UNEXPLAINED_DIFF, detail
    if bool(row.truncated):
        return False, REASON_DIFFS_TRUNCATED, detail
    return True, "passed", detail


def assert_projection_switch_allowed(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule_set_ids: Iterable[uuid.UUID] | None = None,
    manifest: Mapping[str, Any] | None = None,
) -> tuple[bool, str | None, dict[str, Any]]:
    """第二道独立闸门（Q8）：**与 ``pipeline.allow_full_on`` 并列，缺一不可**。

    ``rule_set_ids`` 为空 ⇒ 按"本租户全部规则集"范围判定（Q8："范围内每个规则集"）。
    返回 ``(allowed, reason_code, detail)``；**不抛异常**（调用方落
    ``RejectedSetting(reason="switch_gate_blocked")`` 并返回 400 + rejected 明细）。
    """

    try:
        explicit = rule_set_ids is not None
        if explicit:
            scope = [uuid.UUID(str(item)) for item in rule_set_ids]
        else:
            from ..models import RuleSet

            # 默认范围**收紧**：只纳入"有 active published 版本"的规则集；只有 draft 的
            # 规则集不进范围（Lead 裁决：否则一个还没发布的规则集就能把整租户挡死）。
            scope = list(
                db.execute(
                    select(RuleSet.id)
                    .join(
                        RuleSetVersion,
                        (RuleSetVersion.rule_set_id == RuleSet.id)
                        & (RuleSetVersion.tenant_id == RuleSet.tenant_id),
                    )
                    .where(
                        RuleSet.tenant_id == tenant_id,
                        RuleSetVersion.status == "published",
                    )
                    .distinct()
                )
                .scalars()
                .all()
            )
        if not scope:
            if explicit:
                # 显式点名却无 active published 版本 ⇒ E3.2 前置序门槛（拒绝）
                return False, REASON_NO_PUBLISHED_VERSION, {
                    "scope": "explicit",
                    "scope_total": 0,
                }
            # 缺省范围里一个"参与中"的规则集都没有 ⇒ 没有可被本门禁保护的切换对象
            return True, None, {"scope": "default", "scope_total": 0, "participating": 0}
        failures: list[dict[str, Any]] = []
        for rule_set_id in scope:
            allowed, reason, detail = _gate_allows(
                db, tenant_id=tenant_id, rule_set_id=rule_set_id, manifest=manifest
            )
            if not allowed:
                failures.append({"reason_code": reason, **detail})
        if failures:
            return False, str(failures[0]["reason_code"]), {
                "scope_total": len(scope),
                "scope": "explicit" if explicit else "default",
                "failures": failures[:20],
            }
        return True, None, {
            "scope_total": len(scope),
            "scope": "explicit" if explicit else "default",
        }
    except Exception:  # noqa: BLE001 - 门禁自身失败 ⇒ fail-closed（拒绝）
        logger.warning("投影切换门禁判定失败（fail-closed）", exc_info=True)
        return False, REASON_READ_FAILED, {"scope_total": 0, "error": "gate_evaluation_failed"}


def apply_confirmations(
    report: Mapping[str, Any], confirmations: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """人工确认 → 复算门禁（**不重读图**；确认只解除 ``unexplained`` 这一项合取）。

    硬闸门（规则覆盖 / 豁免对账 / ``plan_set_hash`` / non_executable / 未声明 semantic /
    截断 / 漂移 / 版本回退）**不可能**被人工确认解除——它们不在 ``diffs`` 的可确认面里，
    而是由 `compose_report` 的合取直接给出。这里只重算
    ``unexplained_diff_total`` 与 ``gate.reason_codes`` 里的 ``unexplained_diff``。
    """

    merged = _normalize_confirmations(
        list(_sequence(report.get("confirmations"))) + list(confirmations)
    )
    unique: dict[tuple[str, str], dict[str, Any]] = {}
    for row in merged:
        unique[(str(row["diff_id"]), str(row["decision"]))] = row
    confirmation_rows = sorted(unique.values(), key=lambda row: (row["diff_id"], row["decision"]))
    by_id = {str(row["diff_id"]): row for row in confirmation_rows}

    updated = {key: value for key, value in report.items() if key != "report_hash"}
    gate = dict(_mapping(updated.get("gate")))
    diffs: list[dict[str, Any]] = []
    unexplained = 0
    for item in _sequence(updated.get("diffs")):
        row = dict(item) if isinstance(item, Mapping) else {}
        diff_id = str(row.get("diff_id"))
        if diff_id in by_id:
            row["confirmation"] = by_id[diff_id]
            row["explain"] = {
                **dict(_mapping(row.get("explain"))),
                "verified": True,
                "verified_by_reason": VERIFICATION_CONFIRMED,
                "verification": VERIFICATION_CONFIRMED,
            }
        if str(row.get("severity")) == SEVERITY_BLOCKING and not bool(
            _mapping(row.get("explain")).get("verified")
        ):
            unexplained += 1
        diffs.append(row)
    diffs = [item for item in diffs if str(item.get("reason_code")) != REASON_UNEXPLAINED_DIFF]
    if unexplained:
        diffs.append(
            _diff(
                diff_class="verdict",
                severity=SEVERITY_BLOCKING,
                reason_code=REASON_UNEXPLAINED_DIFF,
                detail={"unexplained_total": unexplained},
            )
        )
    updated["diffs"] = diffs
    updated["confirmations"] = confirmation_rows
    gate["unexplained_diff_total"] = unexplained
    reason_codes = [code for code in _sequence(gate.get("reason_codes")) if code != REASON_UNEXPLAINED_DIFF]
    if unexplained:
        reason_codes = sorted({*reason_codes, REASON_UNEXPLAINED_DIFF})
    if gate.get("status") == GATE_INSUFFICIENT:
        pass  # 缺输入仍是缺输入，确认不能把它变成"有结论"
    else:
        gate["status"] = GATE_BLOCKED if reason_codes else GATE_PASSED
    gate["reason_codes"] = reason_codes
    gate["reason_code"] = reason_codes[0] if reason_codes else None
    updated["gate"] = gate
    return _seal(updated)


def report_summary(report: Mapping[str, Any]) -> dict[str, Any]:

    gate = _mapping(report.get("gate"))
    return {
        "schema_version": report.get("schema_version"),
        "version_id": report.get("version_id"),
        "served_version_id": report.get("served_version_id"),
        "graph_id": report.get("graph_id"),
        "legacy_graph_id": report.get("legacy_graph_id"),
        "manifest_digest": report.get("manifest_digest"),
        "report_hash": report.get("report_hash"),
        "generated_at": report.get("generated_at"),
        "gate_status": gate.get("status"),
        "reason_code": gate.get("reason_code"),
        "reason_codes": list(_sequence(gate.get("reason_codes"))),
        "denominator_total": int(gate.get("denominator_total") or 0),
        "deducted_total": int(gate.get("deducted_total") or 0),
        "legacy_denominator_total": int(gate.get("legacy_denominator_total") or 0),
        "blocking_diff_total": int(gate.get("blocking_diff_total") or 0),
        "unexplained_diff_total": int(gate.get("unexplained_diff_total") or 0),
        "truncated": bool(report.get("truncated")),
        "truncated_total": int(report.get("truncated_total") or 0),
        "metrics": dict(_mapping(report.get("metrics"))),
        "boundary": gate.get("boundary"),
    }


__all__ = [
    "BLOCKING_REASON_CODES",
    "COMPARE_SCHEMA_VERSION",
    "COMPARE_TASK_ID",
    "DENOMINATOR_KEY_FORMAT",
    "DENOMINATOR_SOURCE",
    "DIFF_CLASSES",
    "EXPLAIN_REASON_CODES",
    "EXPLAIN_REF_KINDS",
    "FORBIDDEN_GATE_KEY_NAMES",
    "GATE_BLOCKED",
    "GATE_INSUFFICIENT",
    "GATE_PASSED",
    "GATE_SCOPES",
    "GATE_SCOPE_GOLDEN",
    "GATE_SCOPE_VERSION",
    "INSUFFICIENT_REASON_CODES",
    "KEYSPACE_NOTE",
    "LEGACY_EXECUTION_EDGE_TYPES",
    "MAX_STORED_DIFFS",
    "NODE_COVERAGE_KINDS",
    "PROJECTION_GATE_KEYS",
    "PROJECTION_GATE_SCHEMA_VERSION",
    "REASON_DIFFS_TRUNCATED",
    "REASON_EXEMPTION_MISSING",
    "REASON_EXEMPTION_REASON_UNKNOWN",
    "REASON_EXEMPTION_STALE",
    "REASON_GOLDEN_REVIEW_LIVE_GATED",
    "REASON_LEDGER_MISMATCH",
    "REASON_LEGACY_COVERAGE_INCOMPLETE",
    "REASON_LEGACY_DRIFT",
    "REASON_LEGACY_GRAPH_MISSING",
    "REASON_MANIFEST_UNAVAILABLE",
    "REASON_NODE_COVERAGE_INCOMPLETE",
    "REASON_NON_EXECUTABLE_PRESENT",
    "REASON_NO_PUBLISHED_VERSION",
    "REASON_NO_VERDICT_COMPARISON_INPUT",
    "REASON_PLAN_ROWS_MISSING",
    "REASON_PLAN_SET_HASH_MISMATCH",
    "REASON_PROJECTION_NOT_READY",
    "REASON_READ_FAILED",
    "REASON_RULE_COVERAGE_INCOMPLETE",
    "REASON_UNDECLARED_SEMANTIC",
    "REASON_UNEXPLAINED_DIFF",
    "REASON_VERDICT_CASES_INSUFFICIENT",
    "REASON_VERDICT_NO_RULE_PAIRS",
    "REASON_VERDICT_REASON_MISMATCH",
    "REASON_VERDICT_RESULT_MISMATCH",
    "REASON_VERDICT_SINGLE_SIDED",
    "REASON_VERDICT_TEXT_MISSING",
    "REASON_VERSION_GRAPH_FALLBACK",
    "RUNTIME_IGNORED_BLOCK_KEYS",
    "SCENARIO_SOURCE_KEY",
    "SEVERITY_ADVISORY",
    "SEVERITY_BLOCKING",
    "VERDICT_TIER_A",
    "VERDICT_TIER_B",
    "VERIFICATION_CLOSED_REASON",
    "VERIFICATION_CONFIRMED",
    "VERIFICATION_LLM",
    "VERIFICATION_MECHANICAL_REFS",
    "VERIFICATION_UNRESOLVED",
    "VERSION_DENOMINATOR_SOURCE",
    "apply_confirmations",
    "assert_projection_switch_allowed",
    "atomic_id_of_rule_key",
    "build_gate_block",
    "census_for_version",
    "compare_verdicts",
    "compose_report",
    "default_manifest_path",
    "expected_gate_digest",
    "explain_refs_resolvable",
    "golden_atomic_rules",
    "golden_census",
    "golden_denominator",
    "golden_rule_cases",
    "latest_comparison",
    "load_manifest",
    "load_verdict_scenarios",
    "manifest_digest",
    "persist_comparison",
    "projection_gate_block",
    "read_graph_rows_safe",
    "render_gate_block_yaml",
    "report_summary",
    "rule_key_for_atomic",
    "run_comparison",
    "runtime_gate_config_digest",
]
