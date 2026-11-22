# -*- coding: utf-8 -*-
"""Task E5.1：从 ``RuleSetVersion`` 编译 ``ExtractionPlan``（C1 纯核 + C2 落库 + C3 接线）。

**分层**：纯核用例零 DB / 零 LLM / 零时钟；落库用例走真 Postgres（``doc_review_test``）
+ 假 LLM 桩；**零出网、零真实 Neo4j**（conftest 的两道闸门）。

**安全闸门（必须早于任何 ``app.*`` 导入）**：独立脚本入口若只导出了 ``PG_PASSWORD``
而没有 ``TEST_DATABASE_URL``，Settings 会回落到 ``backend/.env`` 的 ``PG_DB``（开发库
``doc_review``），随后 ``DROP SCHEMA`` 会直接抹掉开发数据（本仓库已发生过的事故）。

覆盖（对照计划 §5 的测试清单）：

- need 身份：LLM 声明原文照抄 / legacy 内容寻址派生 / 派生稳定与顺序无关；
- 条件字段进计划（黄金 ``finance_signature_conditional`` 的闸门字段角色正确）；
- 合并：同 ``need_key`` ⇒ 一行 + ``ref_rule_ids`` 有序去重 + 风险取 max；
  同键异签名不静默合并；异键同签名不合并（只记账）；
- ``completion_condition`` 9 闭键 + E4.4 四条硬契约 + ``value_type→fact_type`` 全域满射；
- LLM 契约（批 20 / 未知键拒绝 / 漏项记账 / 新概念改道 / 只许重述已声明取值）；
- 失败降级（规则原文兜底 + ``query_source`` 标记 + risk 抬升 + ``planner_llm_unavailable``）；
- 快照无正文；本体（别名与 provisional 进 scope、空注册表不阻塞、只读不碰 OCR 配置）；
- 落库：计划行形状 / 幂等复用（零 LLM）/ 终态 need 不复位 / 升版 supersede /
  被引用版本不可删 / 跨租户不可见；
- Finding：``target_kind="need"``、黄金 ``need:`` 形状、幂等（重跑不重插）、
  **无 publish_run 不发 Finding 但记账**；
- 模式 fail-closed（off / shadow / kill switch；``MODE_KEYS`` 恒 10）；
- 接线：``review_service._plan_evidence_for_task`` 是唯一接线点。
"""

from __future__ import annotations

import ast as py_ast
import json
import re
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于任何 app.* 导入（缺 _test DSN 时独立脚本退出码 2）。
from db_safety import bind_test_database, require_test_database  # noqa: E402

bind_test_database()

import pytest  # noqa: E402
import yaml  # noqa: E402
from sqlalchemy import func, select, text  # noqa: E402

from app.database import SessionLocal, engine, init_db  # noqa: E402
from app.models import (  # noqa: E402
    Contract,
    DocumentType,
    ExtractionNeed,
    ExtractionPlan,
    ReviewTask,
    RuleFinding,
    Tenant,
)
from app.models.evidence import FACT_TYPES  # noqa: E402
from app.models.rule_lifecycle import FINDING_TARGET_KINDS  # noqa: E402
from app.prompt_templates import PROMPT_META, PROMPT_TEMPLATES  # noqa: E402
from app.rule_ir import VALUE_TYPES  # noqa: E402
from app.rule_ir.schema import NEED_ID_RE  # noqa: E402
from app.schemas import evidence_plan as schemas  # noqa: E402
from app.services import evidence_planner as planner  # noqa: E402
from app.services import ontology_resolver as ontology  # noqa: E402
from app.services import review_service  # noqa: E402
from app.services.rule_compiler_stages import COMPILER_PROMPT_KEYS, LLM_ERROR_CODES  # noqa: E402
from app.services.settings_service import MODE_KEYS  # noqa: E402

from rule_lifecycle_world import (  # noqa: E402
    digest,
    make_identity,
    make_revision,
    make_run,
    make_version,
    new_rule_set,
    sample_ast,
    session_for,
)

_GOLDEN_MANIFEST = _TEST_DIR / "golden" / "manifest.yaml"

CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x3000, 0x303F),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
    (0xFF00, 0xFFEF),
)


def _has_cjk(value: str) -> bool:
    return any(
        any(low <= ord(char) <= high for low, high in CJK_RANGES) for char in value
    )


# ============================================================================
# 夹具与替身
# ============================================================================


@dataclass(frozen=True)
class World:
    tenant_a: uuid.UUID
    tenant_b: uuid.UUID


@pytest.fixture(scope="module")
def world() -> World:
    """本模块独占 ``*_test`` 库：重建 schema 一次并准备两个租户。"""

    require_test_database(engine)  # 库名不以 _test 结尾一律拒绝重建（数据事故防护）
    engine.dispose()
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()
    init_db()
    with SessionLocal() as db:
        tenant_a = Tenant(name="规划租户 A", status="active")
        tenant_b = Tenant(name="规划租户 B", status="active")
        db.add_all([tenant_a, tenant_b])
        db.commit()
        return World(tenant_a=tenant_a.id, tenant_b=tenant_b.id)


class PlannerLLM:
    """假 LLM：按输入 ``need_key`` 逐条作答；可脚本化失败 / 漏项 / 非法键。"""

    model = "fake-planner-model"

    def __init__(
        self,
        *,
        fail: bool = False,
        drop: tuple[str, ...] = (),
        extra: dict | None = None,
        fail_from_call: int | None = None,
    ):
        self.fail = fail
        self.drop = set(drop)
        self.extra = dict(extra or {})
        self.fail_from_call = fail_from_call
        self.calls: list[dict] = []

    def chat_json(self, messages: list[dict], **kwargs):
        self.calls.append({"messages": [dict(item) for item in messages], "kwargs": dict(kwargs)})
        if self.fail or (
            self.fail_from_call is not None and len(self.calls) > self.fail_from_call
        ):
            raise RuntimeError("llm down")
        user = str(messages[-1].get("content") or "")
        keys = list(dict.fromkeys(re.findall(r'"need_key":\s*"([^"]+)"', user)))
        queries = []
        for key in keys:
            if key in self.drop:
                continue
            entry = {
                "need_key": key,
                "semantic_query": f"检索 {key} 的取值与原文",
                "doc_types": [],
                "field_concepts": [],
                "currency": None,
                "unit": None,
                "aggregate": None,
                "novel_concepts": [],
            }
            entry.update(self.extra.get(key, {}))
            queries.append(entry)
        return {"queries": queries}


def _pipeline_snapshot(version, *, legacy: bool = False, status: str = "published") -> dict:
    return {
        "schema": "review.pin/1",
        "mode": "on",
        "pin_source": "start",
        "legacy_version_mode": legacy,
        "version": {
            "version_id": str(version.id),
            "rule_set_id": str(version.rule_set_id),
            "version_no": int(version.version_no),
            "content_hash": str(version.content_hash),
            "schema_version": str(version.schema_version),
            "status": status,
            "source": version.source,
            "publish_run_id": str(version.publish_run_id) if version.publish_run_id else None,
        },
        "flags": {
            "kill_switch": False,
            "effective": {planner.PLANNER_MODE_KEY: "on"},
        },
    }


def _flags(*, mode: str = "on", kill_switch: bool = False) -> dict:
    """与 ``review_version_pin.flags_payload`` 同形状（``kill_switch`` 在 flags 同级）。"""

    return {
        "snapshot_hash": None,
        "kill_switch": kill_switch,
        "effective": {planner.PLANNER_MODE_KEY: mode},
    }


def _make_case(
    db,
    tenant_id: uuid.UUID,
    *,
    prefix: str,
    asts: list[dict],
    publish_run: bool = True,
    legacy: bool = False,
    flags: dict | None = None,
    version_status: str = "published",
):
    """建一条独立规则集 + 一个版本 + 一个任务（每个用例自足，互不影响）。"""

    rule_set = new_rule_set(db, tenant_id, prefix=prefix)
    contract = Contract(
        tenant_id=tenant_id,
        rule_set_id=rule_set.id,
        contract_no=f"E51-{prefix}-{uuid.uuid4().hex[:6]}",
    )
    db.add(contract)
    db.flush()
    run = make_run(db, rule_set)
    items = []
    for index, ast in enumerate(asts, start=1):
        identity = make_identity(db, rule_set, rule_key=f"rule.{prefix}.{index}")
        revision = make_revision(db, rule_set, identity, ast=ast, revision_no=1)
        items.append((index, revision, None, True))
    version = make_version(
        db,
        rule_set,
        status=version_status,
        items=items,
        version_no=1,
        publish_run_id=run.id if publish_run else None,
    )
    task = ReviewTask(
        tenant_id=tenant_id,
        contract_id=contract.id,
        status="pending",
        rule_set_version_id=version.id,
        legacy_version_mode=legacy,
        pipeline_snapshot=_pipeline_snapshot(version, legacy=legacy, status=version_status),
        feature_flags_snapshot=flags if flags is not None else _flags(),
    )
    db.add(task)
    db.flush()
    return SimpleNamespace(
        rule_set=rule_set, contract=contract, run=run, version=version, task=task
    )


def _plan_row(db, tenant_id: uuid.UUID, plan_id: uuid.UUID) -> ExtractionPlan:
    return db.execute(
        select(ExtractionPlan).where(
            ExtractionPlan.tenant_id == tenant_id, ExtractionPlan.id == plan_id
        )
    ).scalar_one()


def _need_rows(db, tenant_id: uuid.UUID, plan_id: uuid.UUID) -> list[ExtractionNeed]:
    return list(
        db.execute(
            select(ExtractionNeed)
            .where(ExtractionNeed.tenant_id == tenant_id, ExtractionNeed.plan_id == plan_id)
            .order_by(ExtractionNeed.need_key.asc())
        ).scalars()
    )


def _finding_rows(db, tenant_id: uuid.UUID, rule_set_id: uuid.UUID) -> list[RuleFinding]:
    return list(
        db.execute(
            select(RuleFinding)
            .where(RuleFinding.tenant_id == tenant_id, RuleFinding.rule_set_id == rule_set_id)
            .order_by(RuleFinding.target_ref.asc())
        ).scalars()
    )


def _golden_members() -> list[planner.RevisionMember]:
    manifest = yaml.safe_load(_GOLDEN_MANIFEST.read_text(encoding="utf-8"))
    members: list[planner.RevisionMember] = []
    ordinal = 0
    for case in manifest["cases"]:
        if case.get("kind") != "rule":
            continue
        for atom in case["expect"].get("atomic_rules") or []:
            ordinal += 1
            members.append(
                planner.RevisionMember(ordinal=ordinal, rule_key=atom["atomic_id"], ast=atom)
            )
    return members


_GOLDEN_MEMBERS = _golden_members()
_GOLDEN_REQUIREMENTS = planner.collect_requirements(_GOLDEN_MEMBERS)


# ============================================================================
# C1 纯核：need 身份
# ============================================================================


def test_a1_need_key_is_the_llm_declared_need_id_verbatim() -> None:
    """① need_id 来自 LLM：E5.1 **不生成、不改名**（原文照抄）。"""

    ast = sample_ast(
        evidence_requirements=[
            {"need_id": "need.alpha.amount", "object_type": "alpha_record", "field": "amount"}
        ]
    )
    sources = planner.collect_requirements([planner.RevisionMember(1, "rule.alpha", ast)])
    assert [item.need_key for item in sources] == ["need.alpha.amount"]
    assert sources[0].declared_need_id == "need.alpha.amount"
    assert sources[0].derivation is None
    assert sources[0].legacy_requirement is False


def test_a2_legacy_requirement_derives_content_addressed_key() -> None:
    """② legacy 无 need_id ⇒ 内容寻址派生（稳定、顺序无关、留痕），无人工映射表。"""

    item = {"object_type": "alpha_record", "field": "amount", "value_type": "money", "unit": "kg"}
    first = planner.collect_requirements(
        [planner.RevisionMember(3, "rule.legacy", sample_ast(evidence_requirements=[dict(item)]))]
    )[0]
    reordered = planner.collect_requirements(
        [
            planner.RevisionMember(
                3,
                "rule.legacy",
                sample_ast(
                    evidence_requirements=[
                        {
                            "unit": "kg",
                            "field": "amount",
                            "object_type": "alpha_record",
                            "value_type": "money",
                        }
                    ]
                ),
            )
        ]
    )[0]
    assert first.need_key.startswith(schemas.DERIVED_NEED_PREFIX)
    assert NEED_ID_RE.match(first.need_key)
    assert first.need_key == reordered.need_key  # 键序无关 ⇒ 同一内容同一键
    assert first.derivation == {
        "origin": "legacy_requirement",
        "rule_key": "rule.legacy",
        "ordinal": 3,
    }
    other = planner.derive_need_key(object_type="alpha_record", field="other")
    assert other != first.need_key


def test_a3_roles_cover_assertion_condition_exception_declared() -> None:
    """③ 角色四值：断言 / 条件（显式 need_ids）/ 例外（显式 need_ids）/ 仅声明。"""

    gated = sample_ast(
        subject={"object_type": "alpha_record", "field": "amount"},
        object={"object_type": "beta_record", "field": "limit"},
        condition=[{"text": "c", "need_ids": ["need.alpha.gate"]}],
        exceptions=[{"text": "e", "need_ids": ["need.alpha.exception"]}],
        evidence_requirements=[
            {"need_id": "need.alpha.amount", "object_type": "alpha_record", "field": "amount"},
            {"need_id": "need.alpha.gate", "object_type": "alpha_record", "field": "gate"},
            {"need_id": "need.alpha.exception", "object_type": "alpha_record", "field": "waiver"},
        ],
    )
    plain = sample_ast(
        condition=[],
        exceptions=[],
        evidence_requirements=[
            {"need_id": "need.alpha.free", "object_type": "alpha_record", "field": "free_note"}
        ],
    )
    roles = {
        item.need_key: item.roles
        for item in planner.collect_requirements(
            [
                planner.RevisionMember(1, "rule.alpha", gated),
                planner.RevisionMember(2, "rule.beta", plain),
            ]
        )
    }
    assert roles["need.alpha.amount"] == ("assertion",)
    assert roles["need.alpha.gate"] == ("condition",)
    assert roles["need.alpha.exception"] == ("exception",)
    assert roles["need.alpha.free"] == ("declared",)
    # 闸门候选：规则有条件而需求落不到侧上 ⇒ 一律按 ``condition`` 进计划（不得漏掉条件字段）
    gate_candidate = sample_ast(
        condition=[{"text": "c"}],
        exceptions=[],
        evidence_requirements=[
            {"need_id": "need.alpha.gate_only", "object_type": "alpha_record", "field": "gate"}
        ],
    )
    only = planner.collect_requirements([planner.RevisionMember(3, "rule.gamma", gate_candidate)])
    assert only[0].roles == ("condition",)


def test_a4_condition_gate_field_enters_the_plan() -> None:
    """④ 条件字段也进入计划（黄金 finance_signature_conditional）。"""

    golden = {
        atom["atomic_id"]: atom
        for member in _GOLDEN_MEMBERS
        for atom in [member.ast]
    }
    ast = golden["atomic.expense.finance_signature_conditional"]
    sources = planner.collect_requirements([planner.RevisionMember(1, "rule.expense", ast)])
    by_key = {item.need_key: item for item in sources}
    assert set(by_key) == {"need.expense.form_amount", "need.expense.form_finance_signature"}
    # 闸门字段（条件里的金额）落 ``condition``；断言字段落 ``assertion``
    assert by_key["need.expense.form_amount"].roles == ("condition",)
    assert by_key["need.expense.form_finance_signature"].roles == ("assertion",)
    # 规则级币种（CNY）随闸门需求进 scope（币种是规则级/side 声明）
    assert by_key["need.expense.form_amount"].currency == "CNY"


# ============================================================================
# C1 纯核：合并 / 冲突 / 风险
# ============================================================================


def test_a5_merge_same_need_key_with_sorted_unique_refs_and_max_risk() -> None:
    """⑤ 合并：同 need_key ⇒ 一行 + ref_rule_ids 有序去重 + 风险取 max（不降级）。"""

    low = sample_ast(
        statement="low",
        subject={"object_type": "alpha_record", "field": "note"},
        object={"literal": "x"},
        obligation="semantic",
        operator="semantic",
        evidence_requirements=[
            {"need_id": "need.shared.amount", "object_type": "shared", "field": "amount"}
        ],
    )
    high = sample_ast(
        statement="high",
        subject={"object_type": "shared", "field": "amount"},
        object={"literal": "y"},
        obligation="prohibit",
        operator="exists",
        exceptions=[{"text": "unless"}],
        evidence_requirements=[
            {"need_id": "need.shared.amount", "object_type": "shared", "field": "amount"}
        ],
    )
    assembly = planner.assemble_needs(
        requirements=planner.collect_requirements(
            [
                planner.RevisionMember(2, "rule.zeta", low),
                planner.RevisionMember(1, "rule.alpha", high),
            ]
        ),
        queries={},
    )
    assert len(assembly.needs) == 1
    need = assembly.needs[0]
    assert need.ref_rule_ids == ("rule.alpha", "rule.zeta")  # 排序去重
    assert need.risk_level == "high"  # prohibit + exception（取 max，绝不降级）
    assert need.roles == ("assertion", "declared")  # 两条声明的角色并集（保序）
    assert [item["rule_key"] for item in need.object_scope["rules"]] == ["rule.alpha", "rule.zeta"]


def test_a6_same_need_key_with_different_signature_is_not_silently_merged() -> None:
    """⑥ 同键异签名 ⇒ 保留首见签名 + 冲突留痕 + high + ``need_identity_conflict``。"""

    first = sample_ast(
        statement="first",
        evidence_requirements=[
            {"need_id": "need.shared.amount", "object_type": "shared", "field": "amount"}
        ],
    )
    second = sample_ast(
        statement="second",
        evidence_requirements=[
            {"need_id": "need.shared.amount", "object_type": "shared", "field": "other_amount"}
        ],
    )
    assembly = planner.assemble_needs(
        requirements=planner.collect_requirements(
            [
                planner.RevisionMember(1, "rule.alpha", first),
                planner.RevisionMember(2, "rule.beta", second),
            ]
        ),
        queries={},
    )
    assert len(assembly.needs) == 1
    need = assembly.needs[0]
    assert need.object_scope["fields"][0] == "amount"  # 首见签名（绝不静默改字段）
    conflicts = need.object_scope["conflicts"]
    assert conflicts == [
        {
            "rule_key": "rule.beta",
            "ordinal": 2,
            "signature": {
                "object_type": "shared",
                "field": "other_amount",
                "aggregate": None,
                "value_type": None,
                "unit": None,
            },
        }
    ]
    assert need.risk_level == "high"
    assert planner.PLANNER_FINDING_TYPES["need_identity_conflict"] == "evidence_plan_unresolved"


def test_a7_different_need_keys_with_same_signature_are_not_merged() -> None:
    """⑦ 异键同签名 ⇒ v1 不合并，只记 ``stats.planner.duplicate_targets``。"""

    left = sample_ast(
        evidence_requirements=[
            {"need_id": "need.alpha.issue_date", "object_type": "invoice", "field": "issue_date"}
        ]
    )
    right = sample_ast(
        evidence_requirements=[
            {"need_id": "need.beta.issue_date", "object_type": "invoice", "field": "issue_date"}
        ]
    )
    assembly = planner.assemble_needs(
        requirements=planner.collect_requirements(
            [
                planner.RevisionMember(1, "rule.alpha", left),
                planner.RevisionMember(2, "rule.beta", right),
            ]
        ),
        queries={},
    )
    assert len(assembly.needs) == 2
    duplicates = assembly.stats["duplicate_targets"]
    assert len(duplicates) == 1
    assert duplicates[0]["need_keys"] == ["need.alpha.issue_date", "need.beta.issue_date"]


def test_a8_golden_three_rule_need_merges_into_one_row() -> None:
    """⑧ 黄金 ``need.edge.invoice_issue_date`` 被 3 条规则声明 ⇒ 只成一行。"""

    assembly = planner.assemble_needs(requirements=_GOLDEN_REQUIREMENTS, queries={})
    rows = [need for need in assembly.needs if need.need_key == "need.edge.invoice_issue_date"]
    assert len(rows) == 1
    assert rows[0].ref_rule_ids == (
        "atomic.edge.terms_30_a",
        "atomic.edge.terms_30_b",
        "atomic.edge.terms_45",
    )


def test_a9_risk_level_for_is_domain_neutral() -> None:
    """⑨ 风险函数领域中立：非 docstring 字符串常量里没有 CJK / 业务字面量。"""

    source = Path(planner.__file__).read_text(encoding="utf-8")
    tree = py_ast.parse(source)
    targets = {"risk_level_for", "fact_type_for"}
    checked = 0
    for node in tree.body:
        if not isinstance(node, py_ast.FunctionDef) or node.name not in targets:
            continue
        checked += 1
        docstring = py_ast.get_docstring(node, clean=False)
        for inner in py_ast.walk(node):
            if isinstance(inner, py_ast.Constant) and isinstance(inner.value, str):
                if docstring is not None and inner.value == docstring:
                    continue  # 文档字符串不是判定逻辑
                assert not _has_cjk(inner.value), (node.name, inner.value)
    assert checked == len(targets)
    # 行为面：high / low / medium 三档都由结构事实决定
    assert planner.risk_level_for(roles=("exception",)) == "high"
    assert planner.risk_level_for(roles=("assertion",), facts={"obligation": "prohibit"}) == "high"
    assert (
        planner.risk_level_for(roles=("assertion",), facts={"counterpart_literal": True}) == "high"
    )
    assert (
        planner.risk_level_for(
            roles=("declared",), facts={"semantic": True, "value_type": "text"}
        )
        == "low"
    )
    assert planner.risk_level_for(roles=("condition",), facts={"semantic": True}) == "medium"


# ============================================================================
# C1 纯核：值域映射与完成条件
# ============================================================================


def test_a10_value_type_to_fact_type_is_a_total_surjection() -> None:
    """⑩ ``value_type``（13）→ ``fact_type``（8）**全域满射**。"""

    mapping = schemas.VALUE_TYPE_TO_FACT_TYPE
    assert set(mapping) == set(VALUE_TYPES)
    assert len(mapping) == 13
    assert set(mapping.values()) == set(FACT_TYPES)
    assert len(FACT_TYPES) == 8
    for value_type, fact_type in mapping.items():
        assert planner.fact_type_for(value_type) == fact_type
    assert planner.fact_type_for(None) is None
    assert planner.fact_type_for("not_a_value_type") is None


def test_a11_completion_condition_closed_keys_and_e4_contracts() -> None:
    """⑪ 完成条件 9 闭键；E4.4 四条硬契约逐条落键。"""

    need_condition = planner.need_completion_condition(
        fact_type="money",
        currency="CNY",
        unit="kg",
        aggregate=None,
        fields=["amount"],
        doc_types=["alpha_record"],
        require_verification_gate=True,
    )
    assert tuple(need_condition) == schemas.COMPLETION_CONDITION_KEYS
    assert len(schemas.COMPLETION_CONDITION_KEYS) == 9
    assert tuple(need_condition["accept"]) == schemas.ACCEPT_KEYS
    assert tuple(need_condition["value"]) == schemas.VALUE_KEYS
    assert tuple(need_condition["scope"]) == schemas.SCOPE_KEYS
    assert tuple(need_condition["gate"]) == schemas.GATE_KEYS
    assert tuple(need_condition["legacy"]) == schemas.LEGACY_KEYS
    assert tuple(need_condition["ontology"]) == schemas.ONTOLOGY_KEYS
    # ① legacy_projection / 缺 stats.quality ⇒ 没查过（gate 没跑 ⇒ 绝不 ready）
    assert need_condition["gate"]["require_gate_ran"] is True
    assert need_condition["gate"]["forbid_blocking_codes"] is True
    # ② page_count==0 ⇒ 抑制容器页号
    assert need_condition["scope"]["container_page_suppressed_when_page_count_zero"] is True
    # ③ 页行只存在于有行内容的页
    assert need_condition["scope"]["page_rows_only_when_page_has_rows"] is True
    # ④ 只被 legacy 覆盖的字段 ⇒ not_found（没查过 ≠ 票面没有）
    assert need_condition["legacy"]["projection_status"] == "not_found"
    assert set(need_condition["insufficient"]["status_in"]) >= {
        "not_found",
        "unprocessed",
        "illegible",
        "conflicting",
    }
    assert "absent" not in need_condition["accept"]["status_in"]
    assert need_condition["ontology"]["require_verification_gate"] is True

    plan_condition = planner.plan_completion_condition()
    assert tuple(plan_condition) == schemas.PLAN_COMPLETION_CONDITION_KEYS
    assert plan_condition["satisfied_when"] == "all_needs_satisfied"
    assert plan_condition["unresolved_policy"] == "awaiting_evidence"
    assert plan_condition["non_terminal_statuses"] == ["open"]


def test_a12_digests_are_deterministic_and_rule_side_only() -> None:
    """⑫ ``rule_digest`` 只含规则侧（跨 run 可对账）；``plan_digest`` 含本体与查询。"""

    again = planner.collect_requirements(_GOLDEN_MEMBERS)
    first_digest = planner.rule_digest(_GOLDEN_REQUIREMENTS)
    assert first_digest == planner.rule_digest(again)  # 同版本两跑逐字相等
    assert len(first_digest) == 64

    without_query = planner.assemble_needs(requirements=_GOLDEN_REQUIREMENTS, queries={})
    assert planner.rule_digest(_GOLDEN_REQUIREMENTS) == first_digest  # 查询不影响规则侧摘要
    with_query = planner.assemble_needs(
        requirements=_GOLDEN_REQUIREMENTS,
        queries={"need.edge.appendix_ref": {"semantic_query": "LLM 给的查询"}},
    )
    digest_without = planner.plan_digest(without_query.needs)
    digest_with = planner.plan_digest(with_query.needs)
    assert digest_without != digest_with
    assert digest_without == planner.plan_digest(without_query.needs)
    assert len(digest_with) == 64


# ============================================================================
# C1 纯核：本体消费
# ============================================================================


def _fake_ontology(*, provisional: bool = False, empty: bool = False) -> ontology.OntologyView:
    if empty:
        return ontology.OntologyView(
            targets={}, tombstones={}, alias_index={}, digest="empty", counts={}
        )
    doc = ontology.RecallTarget(
        kind="doc_type",
        canonical="alpha_record",
        description="alpha",
        aliases=("Alpha Doc",),
        active=not provisional,
    )
    field = ontology.RecallTarget(
        kind="field",
        canonical="amount",
        owner_name="alpha_record",
        aliases=("total",),
        active=not provisional,
    )
    return ontology.OntologyView(
        targets={"doc_type": (doc,), "field": (field,)},
        tombstones={},
        alias_index={("doc_type", "alphadoc"): "alpha_record"},
        digest="digest-alpha",
        counts={"doc_type": 1, "field": 1},
    )


def test_a13_ontology_hints_aliases_and_provisional_gate() -> None:
    """⑬ 本体：规范名 + 别名进 scope；``provisional`` ⇒ 验证门 + risk ≥ medium；空注册表不阻塞。"""

    hints = planner.ontology_hints(
        _fake_ontology(), object_type="Alpha Doc", field="total"
    )
    assert {hint.canonical for hint in hints} == {"alpha_record", "amount"}
    assert any("Alpha Doc" in hint.aliases for hint in hints)

    assembly = planner.assemble_needs(
        requirements=planner.collect_requirements(
            [
                planner.RevisionMember(
                    1,
                    "rule.alpha",
                    sample_ast(
                        evidence_requirements=[
                            {
                                "need_id": "need.alpha.amount",
                                "object_type": "alpha_record",
                                "field": "amount",
                                "value_type": "text",
                            }
                        ]
                    ),
                )
            ]
        ),
        ontology=_fake_ontology(provisional=True),
        queries={"need.alpha.amount": {"semantic_query": "找 alpha_record.amount"}},
    )
    need = assembly.needs[0]
    assert need.object_scope["ontology"]["provisional"] == ["alpha_record", "amount"]
    assert need.completion_condition["ontology"]["require_verification_gate"] is True
    assert need.risk_level in ("medium", "high")

    empty = planner.assemble_needs(
        requirements=planner.collect_requirements(_GOLDEN_MEMBERS),
        ontology=_fake_ontology(empty=True),
        queries={},
    )
    assert len(empty.needs) == len(planner.assemble_needs(requirements=_GOLDEN_REQUIREMENTS, queries={}).needs)
    assert empty.stats["ontology"]["unresolved"]  # 只记 unresolved，**不阻塞**
    assert all(
        need.completion_condition["ontology"]["require_verification_gate"] is False
        for need in empty.needs
    )


# ============================================================================
# C1 纯核：LLM 契约与失败降级
# ============================================================================


def test_a14_batches_are_structural_constant_and_missing_keys_are_accounted() -> None:
    """⑭ 批 20（结构常量）；漏项进 ``missing_need_keys`` 并降级，绝不静默。"""

    members = [
        planner.RevisionMember(
            index,
            f"rule.batch.{index}",
            sample_ast(
                evidence_requirements=[
                    {
                        "need_id": f"need.batch.n{index}",
                        "object_type": "alpha_record",
                        "field": f"f{index}",
                    }
                ]
            ),
        )
        for index in range(1, 46)
    ]
    candidates = planner._query_candidates(planner.collect_requirements(members))
    llm = PlannerLLM(drop=("need.batch.n45",))
    outcome = planner.generate_queries(candidates=candidates, llm=llm)
    assert planner.PLANNER_BATCH_NEEDS == 20
    assert outcome.batches == 3
    assert len(llm.calls) == 3
    assert outcome.missing_need_keys == ("need.batch.n45",)
    assert "need.batch.n45" not in outcome.queries
    assembly = planner.assemble_needs(
        requirements=planner.collect_requirements(members), queries=outcome.queries
    )
    dropped = [need for need in assembly.needs if need.need_key == "need.batch.n45"][0]
    assert dropped.query_source == planner.QUERY_SOURCE_RULE_TEXT
    assert dropped.risk_level in ("medium", "high")


def test_a15_llm_cannot_introduce_undeclared_values() -> None:
    """⑮ 只许重述/细化 AST/本体已有取值；新概念改道 ``novel_concepts`` + 记账。"""

    member = planner.RevisionMember(
        1,
        "rule.alpha",
        sample_ast(
            currency="CNY",
            evidence_requirements=[
                {
                    "need_id": "need.alpha.amount",
                    "object_type": "alpha_record",
                    "field": "amount",
                    "value_type": "money",
                }
            ],
        ),
    )
    llm = PlannerLLM(
        extra={
            "need.alpha.amount": {
                "doc_types": ["alpha_record", "brand_new_doc"],
                "field_concepts": ["amount", "brand_new_field"],
                "currency": "USD",
                "aggregate": "sum",
                "novel_concepts": ["really_new"],
            }
        }
    )
    outcome = planner.generate_queries(
        candidates=planner._query_candidates(planner.collect_requirements([member])),
        llm=llm,
    )
    payload = outcome.queries["need.alpha.amount"]
    assert payload["doc_types"] == ["alpha_record"]
    assert payload["field_concepts"] == ["amount"]
    assert payload["currency"] == "CNY"  # 未声明值一律拒绝（不许换币种）
    assert payload["aggregate"] is None
    assert set(payload["novel_concepts"]) == {"brand_new_doc", "brand_new_field", "really_new"}
    reasons = {item["reason"] for item in outcome.rejected_values}
    assert reasons == {"novel_concept", "not_declared"}


def test_a16_llm_failure_degrades_to_rule_text_and_raises_risk() -> None:
    """⑯ 失败降级：规则原文兜底 + ``rule_text_fallback`` + risk ≥ medium（E5.4 视为没查过）。"""

    llm = PlannerLLM(fail=True)
    outcome = planner.generate_queries(
        candidates=planner._query_candidates(_GOLDEN_REQUIREMENTS), llm=llm
    )
    assert outcome.error_codes and outcome.error_codes[-1] == "llm_unavailable"
    assert outcome.llm_calls == len(llm.calls) == 2 * outcome.batches  # 每批带错误码重试 1 次
    assembly = planner.assemble_needs(
        requirements=_GOLDEN_REQUIREMENTS, queries=outcome.queries
    )
    assert all(need.query_source == planner.QUERY_SOURCE_RULE_TEXT for need in assembly.needs)
    # E5.4 的读点：计划行里必须看得到查询来源
    assert all(
        need.object_scope["query_source"] == planner.QUERY_SOURCE_RULE_TEXT
        for need in assembly.needs
    )
    assert all(need.risk_level in ("medium", "high") for need in assembly.needs)
    for need in assembly.needs:
        source = next(
            item for item in _GOLDEN_REQUIREMENTS if item.need_key == need.need_key
        )
        assert need.semantic_query == source.rule_statement


def test_a17_llm_contract_rejects_unknown_keys_and_body_is_not_snapshotted() -> None:
    """⑰ 出参 ``extra="forbid"``（整批不可用）；提示词快照只存 key/哈希/字符数。"""

    member = planner.RevisionMember(
        1,
        "rule.alpha",
        sample_ast(
            evidence_requirements=[
                {"need_id": "need.alpha.amount", "object_type": "alpha_record", "field": "amount"}
            ]
        ),
    )

    class BadLLM:
        model = "bad"

        def chat_json(self, messages, **kwargs):
            return {
                "queries": [
                    {
                        "need_key": "need.alpha.amount",
                        "semantic_query": "找金额",
                        "extra_key": "不该出现的键",
                    }
                ]
            }

    bad = planner.generate_queries(
        candidates=planner._query_candidates(planner.collect_requirements([member])), llm=BadLLM()
    )
    assert bad.error_codes and bad.error_codes[-1] == "llm_output_invalid"
    assert bad.queries == {}

    good = planner.generate_queries(
        candidates=planner._query_candidates(planner.collect_requirements([member])),
        llm=PlannerLLM(),
    )
    snapshot = good.prompt_snapshot
    assert set(snapshot) == {"keys", "rendered_sha256", "chars"}
    assert snapshot["keys"] == list(planner.PLANNER_PROMPT_KEYS)
    assert len(snapshot["rendered_sha256"]) == 64
    blob = json.dumps(snapshot, ensure_ascii=False)
    body = PROMPT_TEMPLATES[planner.PLANNER_SYSTEM_KEY][:24]
    assert body not in blob
    assert "{{" not in blob


def test_a18_finding_table_and_vocabularies_are_additive() -> None:
    """⑱ 第四张映射表全兜底；``MODE_KEYS`` 恒 10；E2.3 的三张表与 12 键**不动**。"""

    assert len(planner.PLANNER_FINDING_TYPES) == 5
    assert set(planner.PLANNER_FINDING_TYPES.values()) == {"evidence_plan_unresolved"}
    assert planner.PLANNER_FINDING_DEFAULT_TYPE == "evidence_plan_unresolved"
    assert planner.PLANNER_FINDING_SEVERITY == "warning"
    assert planner.PLANNER_FINDING_BLOCKING is False
    assert planner.PLANNER_FINDING_TARGET_KIND == "need"
    assert "need" in FINDING_TARGET_KINDS
    assert len(MODE_KEYS) == 10
    assert planner.PLANNER_MODE_KEY in MODE_KEYS
    assert len(COMPILER_PROMPT_KEYS) == 12
    assert planner.PLANNER_LLM_ERROR_CODES == LLM_ERROR_CODES
    for key in planner.PLANNER_PROMPT_KEYS:
        assert key in PROMPT_TEMPLATES and key in PROMPT_META
    assert planner.PLANNER_BATCH_NEEDS == 20


def test_a19_mode_resolution_is_fail_closed() -> None:
    """⑲ 模式 fail-closed：off / 未知 / kill switch ⇒ off；shadow 只影子；on/canary ⇒ live。"""

    assert planner.resolve_planner_mode(None) == planner.MODE_OFF
    assert planner.resolve_planner_mode({}) == planner.MODE_OFF
    assert planner.resolve_planner_mode(_flags(mode="off")) == planner.MODE_OFF
    assert planner.resolve_planner_mode(_flags(mode="nonsense")) == planner.MODE_OFF
    assert planner.resolve_planner_mode(_flags(mode="on", kill_switch=True)) == planner.MODE_OFF
    assert planner.resolve_planner_mode(_flags(mode="shadow")) == planner.MODE_SHADOW
    assert planner.resolve_planner_mode(_flags(mode="on")) == planner.MODE_LIVE
    assert planner.resolve_planner_mode(_flags(mode="canary")) == planner.MODE_LIVE


def test_a21_accepted_llm_scope_values_land_in_the_plan() -> None:
    """㊴ LLM 被接受的"细化"值**必须真的进计划**（不是只躺在中间产物里）。

    审查者实测过：只接受不并入 ⇒ ``scope`` 与"没有 LLM"逐字相同（细化能力名义存在）。
    这里同时钉住：接受值进 scope、声明值不被覆盖、未声明值仍走 ``novel_concepts``。
    """

    member = planner.RevisionMember(
        1,
        "rule.refine",
        sample_ast(
            currency="CNY",
            evidence_requirements=[
                {
                    "need_id": "need.refine.amount",
                    "object_type": "alpha_record",
                    "field": "amount",
                    "value_type": "money",
                }
            ],
        ),
    )
    requirements = planner.collect_requirements([member])
    llm = PlannerLLM(
        extra={
            "need.refine.amount": {
                # 本体的别名（doc_type 别名 "Alpha Doc"、field 别名 "total"）⇒ 接受
                "doc_types": ["Alpha Doc"],
                "field_concepts": ["total"],
                "currency": "USD",
                "novel_concepts": ["brand_new_doc"],
            }
        }
    )
    view = _fake_ontology()
    outcome = planner.generate_queries(
        candidates=planner._query_candidates(requirements), ontology=view, llm=llm
    )
    assembly = planner.assemble_needs(
        requirements=requirements, ontology=view, queries=outcome.queries
    )
    need = assembly.needs[0]
    scope = need.object_scope
    assert "Alpha Doc" in scope["doc_types"]
    assert "alpha_record" in scope["doc_types"]
    assert "total" in scope["fields"]
    assert "amount" in scope["fields"]
    assert scope["currency"] == "CNY"  # 未声明的币种不得覆盖声明值
    assert scope["novel_concepts"] == ["brand_new_doc"]
    # 完成条件的 scope 与 need 的 scope 同源（检索范围一致）
    assert "Alpha Doc" in need.completion_condition["scope"]["doc_types"]
    assert "total" in need.completion_condition["scope"]["fields"]
    # fold 去重：只有大小写差异的重复项不得出现两次
    restated = planner.assemble_needs(
        requirements=requirements,
        ontology=_fake_ontology(),
        queries={"need.refine.amount": {"semantic_query": "找金额", "doc_types": ["alpha_record"]}},
    ).needs[0]
    assert restated.object_scope["doc_types"].count("alpha_record") == 1


def test_a22_e31_and_e51_need_normalizations_cannot_drift() -> None:
    """㊵ 跨层等价：E3.1 的 ``evidence_needs`` 与 E5.1 的 ``need_key`` 在黄金集上逐字一致。

    两条归一化路径**各自独立实现**（E3.1 在 ``rule_execution_compiler``，E5.1 在这里），
    本用例把"同一份 AST 必须得到同一组 need 身份与同一组 6 键事实"钉成可执行断言：
    E3.1 增删/改名 ``EVIDENCE_NEED_KEYS`` 时，这里立刻变红（E5.1 必须跟随）。
    """

    from app.services.rule_execution_compiler import EVIDENCE_NEED_KEYS, compile_execution_plan

    assert EVIDENCE_NEED_KEYS == (
        "need_id",
        "object_type",
        "field",
        "aggregate",
        "value_type",
        "unit",
    )

    def e51_payload(source: planner.NeedSource) -> dict:
        payload: dict = {}
        for key in EVIDENCE_NEED_KEYS:
            # 键名漂移 = AttributeError（E5.1 未跟随 E3.1）⇒ 立刻红灯
            value = source.need_key if key == "need_id" else getattr(source, key)
            if value is not None:
                payload[key] = value
        return payload

    declared_total = 0
    identity_total: set[str] = set()
    for member in _GOLDEN_MEMBERS:
        plan = compile_execution_plan(member.ast)
        e31 = {
            str(entry["need_id"]): {
                key: entry.get(key) for key in EVIDENCE_NEED_KEYS if entry.get(key) is not None
            }
            for entry in plan.evidence_needs
            if entry.get("need_id")
        }
        e51 = {
            source.need_key: e51_payload(source)
            for source in planner.collect_requirements([member])
            if source.declared_need_id
        }
        assert set(e31) == set(e51), member.rule_key
        for need_id, payload in e31.items():
            # **E3.1 声明过的事实不得被改写**（身份与声明同源）；E5.1 只允许在
            # E3.1 留空处补口径（如从侧/规则级补 unit —— 那是 E5.1 第二步的职责）
            mine = e51[need_id]
            for key, value in payload.items():
                assert mine.get(key) == value, (member.rule_key, need_id, key)
            extra_keys = set(mine) - set(payload)
            assert extra_keys <= {"aggregate", "value_type", "unit"}, (member.rule_key, extra_keys)
        declared_total += len(e31)
        identity_total.update(e31)
    # 与 E5.1 全量汇总的口径对账（黄金集 34 处声明 / 29 个唯一 need）
    assert declared_total == 34
    assert len(identity_total) == 29
    assert identity_total == {source.need_key for source in _GOLDEN_REQUIREMENTS}


# ============================================================================
# C2 落库：计划行 / 幂等 / 终态 / 升版
# ============================================================================


def test_b1_plan_is_compiled_from_version_members(world: World) -> None:
    """⑳ 版本成员 → 计划行 + needs 行（语义查询/风险/完成条件/ref_rule_ids 全落库）。"""

    db = session_for(world.tenant_a)
    try:
        case = _make_case(
            db,
            world.tenant_a,
            prefix="plan-basic",
            asts=[
                sample_ast(
                    subject={"object_type": "alpha_record", "field": "amount"},
                    object={"object_type": "beta_record", "field": "limit"},
                    evidence_requirements=[
                        {
                            "need_id": "need.alpha.amount",
                            "object_type": "alpha_record",
                            "field": "amount",
                            "value_type": "money",
                        }
                    ],
                ),
                sample_ast(
                    subject={"object_type": "alpha_record", "field": "amount"},
                    object={"object_type": "beta_record", "field": "limit"},
                    evidence_requirements=[
                        {
                            "need_id": "need.alpha.amount",
                            "object_type": "alpha_record",
                            "field": "amount",
                            "value_type": "money",
                        }
                    ],
                ),
            ],
        )
        db.commit()
        llm = PlannerLLM()
        result = planner.plan_for_review_task(
            db, tenant_id=world.tenant_a, task=case.task, mode=planner.MODE_LIVE, llm=llm
        )
        db.commit()
        assert result is not None and result.reused is False
        row = _plan_row(db, world.tenant_a, result.plan_id)
        assert row.status == "active"
        assert row.planner_version == planner.PLANNER_VERSION
        assert row.schema_version == schemas.PLAN_SCHEMA_VERSION
        assert row.rule_set_version_id == case.version.id
        assert row.completion_condition == planner.plan_completion_condition()
        assert row.stats["rule_digest"] == result.rule_digest
        assert row.stats["plan_digest"] == result.plan_digest
        assert row.stats["planner"]["llm_calls"] >= 1
        assert row.stats["planner"]["prompt"]["keys"] == list(planner.PLANNER_PROMPT_KEYS)
        assert row.stats["planner"]["model"] == "fake-planner-model"
        assert [item["need_key"] for item in row.requirements] == ["need.alpha.amount"]

        needs = _need_rows(db, world.tenant_a, row.id)
        assert len(needs) == 1
        need = needs[0]
        assert need.semantic_query and need.semantic_query != ""
        assert need.fact_type == "money"
        assert need.risk_level in ("low", "medium", "high")
        assert need.ref_rule_ids == ["rule.plan-basic.1", "rule.plan-basic.2"]  # 有序去重
        assert need.object_scope["roles"] == ["assertion"]
        assert need.object_scope["query_source"] == planner.QUERY_SOURCE_LLM
        # JSONB 不保序 ⇒ 只断言键集（纯函数的键序由 a11 钉住）
        assert set(need.completion_condition) == set(schemas.COMPLETION_CONDITION_KEYS)
        assert need.status == "open"
    finally:
        db.close()


def test_b2_second_plan_reuses_row_with_zero_llm_calls(world: World) -> None:
    """㉑ 幂等：同版本同 planner 版本再跑 ⇒ 原样复用（零 LLM 调用、零写）。"""

    db = session_for(world.tenant_a)
    try:
        case = _make_case(
            db,
            world.tenant_a,
            prefix="plan-reuse",
            asts=[
                sample_ast(
                    evidence_requirements=[
                        {"need_id": "need.reuse.amount", "object_type": "a", "field": "amount"}
                    ]
                )
            ],
        )
        db.commit()
        first = planner.plan_for_review_task(
            db, tenant_id=world.tenant_a, task=case.task, mode=planner.MODE_LIVE, llm=PlannerLLM()
        )
        db.commit()

        class ExplodingLLM:
            model = "should-not-be-called"

            def chat_json(self, messages, **kwargs):  # pragma: no cover - 命中即失败
                raise AssertionError("复用路径不得调用 LLM")

        second = planner.plan_for_review_task(
            db,
            tenant_id=world.tenant_a,
            task=case.task,
            mode=planner.MODE_LIVE,
            llm=ExplodingLLM(),
        )
        db.commit()
        assert second is not None
        assert second.reused is True
        assert second.plan_id == first.plan_id
        assert second.llm_calls == 0
        assert second.need_keys == first.need_keys
    finally:
        db.close()


def test_b3_terminal_need_is_not_reset_by_replan(world: World) -> None:
    """㉒ 重跑不复位终态 need（已定的结论不因重规划丢失）。"""

    db = session_for(world.tenant_a)
    try:
        case = _make_case(
            db,
            world.tenant_a,
            prefix="plan-terminal",
            asts=[
                sample_ast(
                    evidence_requirements=[
                        {"need_id": "need.terminal.amount", "object_type": "a", "field": "amount"}
                    ]
                )
            ],
        )
        db.commit()
        first = planner.plan_for_review_task(
            db, tenant_id=world.tenant_a, task=case.task, mode=planner.MODE_LIVE, llm=PlannerLLM()
        )
        db.commit()
        need = _need_rows(db, world.tenant_a, first.plan_id)[0]
        need.status = "satisfied"
        need.attempt_count = 3
        plan = _plan_row(db, world.tenant_a, first.plan_id)
        stats = dict(plan.stats)
        stats["rule_digest"] = "stale-digest"  # 逼出刷新路径
        plan.stats = stats
        db.commit()

        again = planner.plan_for_review_task(
            db,
            tenant_id=world.tenant_a,
            task=case.task,
            mode=planner.MODE_LIVE,
            llm=PlannerLLM(),
            force_replan=True,
        )
        db.commit()
        assert again is not None and again.reused is False
        rows = _need_rows(db, world.tenant_a, again.plan_id)
        assert len(rows) == 1
        assert rows[0].status == "satisfied"
        assert rows[0].attempt_count == 3
        assert _plan_row(db, world.tenant_a, again.plan_id).stats["planner"][
            "needs_kept_terminal"
        ] == ["need.terminal.amount"]
    finally:
        db.close()


def test_b4_plan_row_survives_other_planner_versions_and_supersedes_them(world: World) -> None:
    """㉓ 升版（planner/schema）⇒ 旧行 ``superseded``，新行是当前计划。"""

    db = session_for(world.tenant_a)
    try:
        case = _make_case(
            db,
            world.tenant_a,
            prefix="plan-supersede",
            asts=[
                sample_ast(
                    evidence_requirements=[
                        {"need_id": "need.super.amount", "object_type": "a", "field": "amount"}
                    ]
                )
            ],
        )
        old = ExtractionPlan(
            tenant_id=world.tenant_a,
            rule_set_version_id=case.version.id,
            review_task_id=case.task.id,
            schema_version=schemas.PLAN_SCHEMA_VERSION,
            planner_version="evidence_planner/0",
            status="active",
            stats={},
        )
        db.add(old)
        db.commit()

        result = planner.plan_for_review_task(
            db, tenant_id=world.tenant_a, task=case.task, mode=planner.MODE_LIVE, llm=PlannerLLM()
        )
        db.commit()
        db.refresh(old)
        assert old.status == "superseded"
        assert _plan_row(db, world.tenant_a, result.plan_id).status == "active"
    finally:
        db.close()


def test_b5_plan_makes_the_version_referenced_for_delete_guard(world: World) -> None:
    """㉔ 被计划引用的版本进 E1.4 引用报告（删除走 409，而不是撞 FK 的 500）。"""

    from app.services import rule_version_backfill as backfill

    db = session_for(world.tenant_a)
    try:
        case = _make_case(
            db,
            world.tenant_a,
            prefix="plan-protect",
            asts=[
                sample_ast(
                    evidence_requirements=[
                        {"need_id": "need.protect.amount", "object_type": "a", "field": "amount"}
                    ]
                )
            ],
        )
        db.commit()
        before = backfill.find_version_references(
            db, tenant_id=world.tenant_a, version_id=case.version.id
        )
        assert before.extraction_plan_ids == ()
        result = planner.plan_for_review_task(
            db, tenant_id=world.tenant_a, task=case.task, mode=planner.MODE_LIVE, llm=PlannerLLM()
        )
        db.commit()
        after = backfill.find_version_references(
            db, tenant_id=world.tenant_a, version_id=case.version.id
        )
        assert after.extraction_plan_ids == (result.plan_id,)
        assert after.referenced is True
        assert after.probes.get("extraction_plans.rule_set_version_id") is True
    finally:
        db.close()


# ============================================================================
# C2 落库：Finding 与"无 run"分支
# ============================================================================


def test_b6_findings_carry_need_target_and_are_idempotent(world: World) -> None:
    """㉕ 计划期 Finding：``target_kind="need"`` + 黄金 ``need:`` 形状 + 重跑幂等。"""

    unresolved_ast = {
        "schema_version": "2.0",
        "statement": "相关单证应在合理期限内提交。",
        "subject": {"object_type": "document_set"},
        "obligation": "require",
        "operator": "semantic",
        "object": {"literal": "相关单证"},
        "condition": [],
        "exceptions": [],
        "quantifier": "one",
        "at_least_n": None,
        "group_id": None,
        "group_kind": None,
        "currency": None,
        "unit": None,
        "tolerance": None,
        "execution_hint": "semantic",
        "evidence_requirements": [
            {"need_id": "need.edge.appendix_ref", "object_type": "document_set", "field": "appendix_ref"}
        ],
    }
    db = session_for(world.tenant_a)
    try:
        case = _make_case(
            db,
            world.tenant_a,
            prefix="plan-finding",
            asts=[unresolved_ast],
        )
        db.commit()
        result = planner.plan_for_review_task(
            db, tenant_id=world.tenant_a, task=case.task, mode=planner.MODE_LIVE, llm=PlannerLLM()
        )
        db.commit()
        assert result.unresolved == ("need.edge.appendix_ref",)
        rows = _finding_rows(db, world.tenant_a, case.rule_set.id)
        assert [row.reason_code for row in rows] == ["evidence_plan_unresolved"]
        row = rows[0]
        assert row.type == "evidence_plan_unresolved"
        assert row.severity == "warning"
        assert row.blocking is False
        assert row.status == "open"
        assert row.target_kind == "need"
        assert row.target_ref == "need:need.edge.appendix_ref"  # 对齐黄金集形状
        assert row.run_id == case.run.id
        assert result.findings_written == 1

        # 重跑（force_replan）⇒ 同指纹 touch，不重复插行、不开新行
        again = planner.plan_for_review_task(
            db,
            tenant_id=world.tenant_a,
            task=case.task,
            mode=planner.MODE_LIVE,
            llm=PlannerLLM(),
            force_replan=True,
        )
        db.commit()
        rows_after = _finding_rows(db, world.tenant_a, case.rule_set.id)
        assert len(rows_after) == 1
        assert rows_after[0].id == row.id
        assert rows_after[0].reopen_count == 0
        assert again.findings_written == 1
    finally:
        db.close()


def test_b7_llm_failure_finding_is_non_blocking_and_per_need(world: World) -> None:
    """㉖ LLM 不可用 ⇒ 每条降级 need 一条非阻塞 ``planner_llm_unavailable``。"""

    db = session_for(world.tenant_a)
    try:
        case = _make_case(
            db,
            world.tenant_a,
            prefix="plan-llm-down",
            asts=[
                sample_ast(
                    evidence_requirements=[
                        {"need_id": "need.down.amount", "object_type": "a", "field": "amount"}
                    ]
                )
            ],
        )
        db.commit()
        result = planner.plan_for_review_task(
            db,
            tenant_id=world.tenant_a,
            task=case.task,
            mode=planner.MODE_LIVE,
            llm=PlannerLLM(fail=True),
        )
        db.commit()
        rows = _finding_rows(db, world.tenant_a, case.rule_set.id)
        assert [row.reason_code for row in rows] == ["planner_llm_unavailable"]
        assert rows[0].target_ref == "need:need.down.amount"
        assert rows[0].blocking is False and rows[0].severity == "warning"
        need = _need_rows(db, world.tenant_a, result.plan_id)[0]
        assert need.object_scope.get("roles") is not None
        assert result.llm_calls == 2
        plan = _plan_row(db, world.tenant_a, result.plan_id)
        assert plan.stats["planner"]["query_sources"][planner.QUERY_SOURCE_RULE_TEXT] == 1
        assert plan.stats["planner"]["llm_error_codes"] == ["llm_unavailable"]
    finally:
        db.close()


def test_b8_version_without_publish_run_writes_no_finding_but_accounts(world: World) -> None:
    """㉗ 无 publish_run 的版本（legacy_v0）⇒ **不发 Finding**，改 stats 记账。"""

    unresolved_ast = sample_ast(
        subject={"object_type": "document_set"},
        object={"literal": "相关单证"},
        obligation="require",
        operator="semantic",
        evidence_requirements=[
            {"need_id": "need.legacy.appendix", "object_type": "document_set", "field": "appendix_ref"}
        ],
    )
    db = session_for(world.tenant_a)
    try:
        case = _make_case(
            db,
            world.tenant_a,
            prefix="plan-no-run",
            asts=[unresolved_ast],
            publish_run=False,
        )
        db.commit()
        result = planner.plan_for_review_task(
            db, tenant_id=world.tenant_a, task=case.task, mode=planner.MODE_LIVE, llm=PlannerLLM()
        )
        db.commit()
        assert result.findings_written == 0
        assert result.findings_skipped >= 1
        assert _finding_rows(db, world.tenant_a, case.rule_set.id) == []
        plan = _plan_row(db, world.tenant_a, result.plan_id)
        skipped = plan.stats["planner"]["findings"]["skipped"]
        assert skipped and all(item["reason"] == "no_compilation_run" for item in skipped)
        assert {item["reason_code"] for item in skipped} == {"evidence_plan_unresolved"}
        assert plan.stats["planner"]["unresolved"][0]["need_key"] == "need.legacy.appendix"
    finally:
        db.close()


# ============================================================================
# C2/C3：模式、租户与接线
# ============================================================================


def test_b9_off_legacy_and_missing_version_return_none_with_zero_writes(world: World) -> None:
    """㉘ ``off`` / legacy / 无版本 ⇒ ``None``（零 LLM、零写、零 Finding）。"""

    db = session_for(world.tenant_a)
    try:
        case = _make_case(
            db,
            world.tenant_a,
            prefix="plan-none",
            asts=[
                sample_ast(
                    evidence_requirements=[
                        {"need_id": "need.none.amount", "object_type": "a", "field": "amount"}
                    ]
                )
            ],
            legacy=True,
        )
        db.commit()
        before = db.execute(select(func.count(ExtractionPlan.id))).scalar_one()

        class ExplodingLLM:
            model = "nope"

            def chat_json(self, messages, **kwargs):  # pragma: no cover - 命中即失败
                raise AssertionError("前置闸门不得调用 LLM")

        assert (
            planner.plan_for_review_task(
                db, tenant_id=world.tenant_a, task=case.task, mode=planner.MODE_OFF, llm=ExplodingLLM()
            )
            is None
        )
        assert (
            planner.plan_for_review_task(
                db,
                tenant_id=world.tenant_a,
                task=case.task,
                mode=planner.MODE_LIVE,
                llm=ExplodingLLM(),
            )
            is None
        )  # legacy_version_mode=True
        bare = SimpleNamespace(id=uuid.uuid4(), pipeline_snapshot={"version": {}})
        assert (
            planner.plan_for_review_task(
                db, tenant_id=world.tenant_a, task=bare, mode=planner.MODE_LIVE, llm=ExplodingLLM()
            )
            is None
        )  # 无 version_id
        db.commit()
        assert db.execute(select(func.count(ExtractionPlan.id))).scalar_one() == before
    finally:
        db.close()


def test_b10_cross_tenant_plan_is_invisible_and_refused(world: World) -> None:
    """㉙ 跨租户：别人的版本读不到 ⇒ ``None`` 且零行；本租户计划在别人名下不可见。"""

    db = session_for(world.tenant_a)
    try:
        case = _make_case(
            db,
            world.tenant_a,
            prefix="plan-tenant",
            asts=[
                sample_ast(
                    evidence_requirements=[
                        {"need_id": "need.tenant.amount", "object_type": "a", "field": "amount"}
                    ]
                )
            ],
        )
        db.commit()
        result = planner.plan_for_review_task(
            db, tenant_id=world.tenant_a, task=case.task, mode=planner.MODE_LIVE, llm=PlannerLLM()
        )
        db.commit()
        assert result is not None
    finally:
        db.close()

    other = session_for(world.tenant_b)
    try:
        assert (
            planner.plan_for_review_task(
                other,
                tenant_id=world.tenant_b,
                task=case.task,  # A 的任务 + A 的版本
                mode=planner.MODE_LIVE,
                llm=PlannerLLM(),
            )
            is None
        )
        other.commit()
        assert other.execute(select(func.count(ExtractionPlan.id))).scalar_one() == 0
    finally:
        other.close()


def test_b11_shadow_mode_plans_but_marks_shadow(world: World) -> None:
    """㉚ shadow 档照样生成计划（影子数据），但必须在 stats 里标出来。"""

    db = session_for(world.tenant_a)
    try:
        case = _make_case(
            db,
            world.tenant_a,
            prefix="plan-shadow",
            asts=[
                sample_ast(
                    evidence_requirements=[
                        {"need_id": "need.shadow.amount", "object_type": "a", "field": "amount"}
                    ]
                )
            ],
            flags=_flags(mode="shadow"),
        )
        db.commit()
        result = planner.plan_for_review_task(
            db, tenant_id=world.tenant_a, task=case.task, mode=planner.MODE_SHADOW, llm=PlannerLLM()
        )
        db.commit()
        plan = _plan_row(db, world.tenant_a, result.plan_id)
        assert plan.stats["mode"] == "shadow"
        assert plan.stats["shadow"] is True
        assert result.mode == planner.MODE_SHADOW
    finally:
        db.close()


def test_b12_golden_need_ids_are_reproduced(world: World) -> None:
    """㉛ 黄金 ``facts[].need_id`` 能对上；unresolved 只有 ``need.edge.appendix_ref``。"""

    manifest = yaml.safe_load(_GOLDEN_MANIFEST.read_text(encoding="utf-8"))
    golden_need_ids: set[str] = set()
    for case in manifest["cases"]:
        for atomic in case.get("expect", {}).get("atomic_rules") or []:
            for item in atomic.get("evidence_requirements") or []:
                golden_need_ids.add(str(item["need_id"]))
    db = session_for(world.tenant_a)
    try:
        case = _make_case(
            db,
            world.tenant_a,
            prefix="plan-golden",
            asts=[member.ast for member in _GOLDEN_MEMBERS],
        )
        db.commit()
        result = planner.plan_for_review_task(
            db, tenant_id=world.tenant_a, task=case.task, mode=planner.MODE_LIVE, llm=PlannerLLM()
        )
        db.commit()
        assert set(result.need_keys) == golden_need_ids
        assert result.unresolved == ("need.edge.appendix_ref",)
        findings = _finding_rows(db, world.tenant_a, case.rule_set.id)
        assert [row.target_ref for row in findings if row.reason_code == "evidence_plan_unresolved"] == [
            "need:need.edge.appendix_ref"
        ]
    finally:
        db.close()


def test_b13_registry_view_is_read_only_and_ignores_ocr_extra_fields(world: World) -> None:
    """㉜ 本体只读视图：摘要只随注册表变化；``ocr_extra_fields`` 改了摘要也不变。"""

    db = session_for(world.tenant_a)
    try:
        doc_type = DocumentType(
            tenant_id=world.tenant_a,
            name="alpha_record",
            description="alpha",
            aliases=["Alpha Doc"],
            key_fields=["amount"],
            status="active",
            ocr_extra_fields={"secret": "v1"},
        )
        db.add(doc_type)
        db.commit()
        first = ontology.registry_view(db, tenant_id=world.tenant_a)
        assert first.counts.get("doc_type") == 1
        assert first.canonical_for("doc_type", "Alpha Doc") == "alpha_record"
        doc_type.ocr_extra_fields = {"secret": "v2-changed"}
        db.commit()
        second = ontology.registry_view(db, tenant_id=world.tenant_a)
        assert second.digest == first.digest  # 退役的 OCR 增强点不参与本体身份
        source = Path(ontology.__file__).read_text(encoding="utf-8")
        registry_source = source.split("def registry_view", 1)[1].split("\ndef ", 1)[0]
        assert "ocr_extra_fields" not in registry_source
        assert "ocr_extract_instructions" not in registry_source
    finally:
        db.close()


def test_c1_review_pipeline_has_exactly_one_planner_hook() -> None:
    """㉝ 接线：``review_service`` 在 pin 解析之后只有一个接线点，且闸门正确。"""

    source = Path(review_service.__file__).read_text(encoding="utf-8")
    assert source.count("_plan_evidence_for_task(db, tenant_id, task)") == 1
    tree = py_ast.parse(source)
    pipeline = next(
        node
        for node in tree.body
        if isinstance(node, py_ast.FunctionDef) and node.name == "_run_review_pipeline"
    )
    calls = [
        node
        for node in py_ast.walk(pipeline)
        if isinstance(node, py_ast.Call)
        and isinstance(node.func, py_ast.Name)
        and node.func.id == "_plan_evidence_for_task"
    ]
    assert len(calls) == 1
    pin_line = next(
        node.lineno
        for node in py_ast.walk(pipeline)
        if isinstance(node, py_ast.Assign)
        and any(
            isinstance(target, py_ast.Name) and target.id == "pin" for target in node.targets
        )
    )
    assert calls[0].lineno > pin_line


def test_c2_hook_resolves_mode_from_snapshot_and_never_breaks_the_pipeline(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """㉞ 接线助手：模式只读任务快照；``off`` 不调用；异常只降级（审查不被打断）。"""

    calls: list[dict] = []

    def fake_plan(db, *, tenant_id, task, mode, **kwargs):
        calls.append({"tenant_id": tenant_id, "task_id": task.id, "mode": mode})
        return SimpleNamespace(plan_id=uuid.uuid4())

    monkeypatch.setattr(planner, "plan_for_review_task", fake_plan)
    db = session_for(world.tenant_a)
    try:
        off_task = SimpleNamespace(id=uuid.uuid4(), feature_flags_snapshot=_flags(mode="off"))
        review_service._plan_evidence_for_task(db, world.tenant_a, off_task)
        # off 闸门在**计划器**里（Q9）：接线照调一次，但模式必须是 off（零 LLM / 零写由计划器保证）
        assert calls == [{"tenant_id": world.tenant_a, "task_id": off_task.id, "mode": "off"}]

        on_task = SimpleNamespace(id=uuid.uuid4(), feature_flags_snapshot=_flags(mode="on"))
        result = review_service._plan_evidence_for_task(db, world.tenant_a, on_task)
        assert result is not None
        assert calls[-1] == {"tenant_id": world.tenant_a, "task_id": on_task.id, "mode": "live"}

        def boom(*args, **kwargs):
            raise RuntimeError("planner down")

        monkeypatch.setattr(planner, "plan_for_review_task", boom)
        assert review_service._plan_evidence_for_task(db, world.tenant_a, on_task) is None
    finally:
        db.close()


def test_c5_off_mode_hook_writes_nothing(world: World) -> None:
    """㊳ ``off`` 档走真计划器：零计划行、零 Finding、零 LLM（闸门在计划器第一步）。"""

    db = session_for(world.tenant_a)
    try:
        case = _make_case(
            db,
            world.tenant_a,
            prefix="hook-off",
            asts=[
                sample_ast(
                    evidence_requirements=[
                        {"need_id": "need.off.amount", "object_type": "a", "field": "amount"}
                    ]
                )
            ],
            flags=_flags(mode="off"),
        )
        db.commit()
        before_plans = db.execute(select(func.count(ExtractionPlan.id))).scalar_one()
        before_findings = db.execute(select(func.count(RuleFinding.id))).scalar_one()
        assert review_service._plan_evidence_for_task(db, world.tenant_a, case.task) is None
        db.commit()
        assert db.execute(select(func.count(ExtractionPlan.id))).scalar_one() == before_plans
        assert db.execute(select(func.count(RuleFinding.id))).scalar_one() == before_findings
    finally:
        db.close()


def test_c3_hook_compiles_end_to_end_with_client_boundary(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """㉟ 接线端到端（真 planner + 真 client 边界）：建计划 → 复用（零 LLM）。"""

    import app.llm_client as llm_client

    db = session_for(world.tenant_a)
    try:
        case = _make_case(
            db,
            world.tenant_a,
            prefix="hook-e2e",
            asts=[
                sample_ast(
                    subject={"object_type": "alpha_record", "field": "amount"},
                    object={"object_type": "beta_record", "field": "limit"},
                    evidence_requirements=[
                        {
                            "need_id": "need.hook.amount",
                            "object_type": "alpha_record",
                            "field": "amount",
                            "value_type": "money",
                        }
                    ],
                )
            ],
        )
        db.commit()
        monkeypatch.setattr(llm_client, "get_llm_client", lambda: PlannerLLM())
        result = review_service._plan_evidence_for_task(db, world.tenant_a, case.task)
        db.commit()
        assert result is not None
        assert result.need_keys == ("need.hook.amount",)
        assert result.reused is False
        needs = _need_rows(db, world.tenant_a, result.plan_id)
        assert [row.need_key for row in needs] == ["need.hook.amount"]
        assert needs[0].fact_type == "money"
        assert needs[0].ref_rule_ids == ["rule.hook-e2e.1"]

        class ExplodingLLM:
            model = "should-not-be-called"

            def chat_json(self, messages, **kwargs):  # pragma: no cover - 命中即失败
                raise AssertionError("复用路径不得调用 LLM")

        monkeypatch.setattr(llm_client, "get_llm_client", lambda: ExplodingLLM())
        again = review_service._plan_evidence_for_task(db, world.tenant_a, case.task)
        assert again is not None and again.reused is True
        assert again.plan_id == result.plan_id
    finally:
        db.close()


def test_c4_llm_client_unavailable_still_degrades_instead_of_aborting(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """㊱ LLM 客户端建不起来（缺 Key / 网络栈异常）也要降级，不得整份计划消失。"""

    import app.llm_client as llm_client

    def boom():
        raise RuntimeError("no api key")

    monkeypatch.setattr(llm_client, "get_llm_client", boom)
    db = session_for(world.tenant_a)
    try:
        case = _make_case(
            db,
            world.tenant_a,
            prefix="hook-nokey",
            asts=[
                sample_ast(
                    subject={"object_type": "alpha_record", "field": "amount"},
                    object={"object_type": "beta_record", "field": "limit"},
                    evidence_requirements=[
                        {"need_id": "need.nokey.amount", "object_type": "alpha_record", "field": "amount"}
                    ],
                )
            ],
        )
        db.commit()
        result = review_service._plan_evidence_for_task(db, world.tenant_a, case.task)
        db.commit()
        assert result is not None  # 计划照落
        need = _need_rows(db, world.tenant_a, result.plan_id)[0]
        assert need.semantic_query  # 规则原文兜底
        assert need.risk_level in ("medium", "high")
        plan = _plan_row(db, world.tenant_a, result.plan_id)
        assert plan.stats["planner"]["llm_error_codes"] == ["llm_unavailable"]
        assert plan.stats["planner"]["query_sources"][planner.QUERY_SOURCE_RULE_TEXT] == 1
        assert result.findings_written == 1
    finally:
        db.close()


def test_a20_batch_failure_and_omission_are_distinguished() -> None:
    """㊲ 整批失败与"批成功但漏项"分开记账（Finding 原因码据此分流，绝不混为一谈）。"""

    members = [
        planner.RevisionMember(
            index,
            f"rule.split.{index}",
            sample_ast(
                condition=[],
                exceptions=[],
                evidence_requirements=[
                    {
                        "need_id": f"need.split.n{index:02d}",
                        "object_type": "alpha_record",
                        "field": f"f{index:02d}",
                    }
                ],
            ),
        )
        for index in range(1, 26)
    ]
    candidates = planner._query_candidates(planner.collect_requirements(members))
    llm = PlannerLLM(drop=("need.split.n01",), fail_from_call=1)
    outcome = planner.generate_queries(candidates=candidates, llm=llm)
    assert outcome.batches == 2
    assert set(outcome.failed_need_keys) == {f"need.split.n{index:02d}" for index in range(21, 26)}
    assert "need.split.n01" in outcome.missing_need_keys
    assert "need.split.n01" not in outcome.failed_need_keys
    assembly = planner.assemble_needs(
        requirements=planner.collect_requirements(members), queries=outcome.queries
    )
    inputs, dropped = planner._collect_finding_inputs(
        assembly=assembly,
        query_outcome=outcome,
        rule_set_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        needs_by_key={need.need_key: need for need in assembly.needs},
    )
    assert dropped == 0
    by_code: dict[str, set[str]] = {}
    for item in inputs:
        by_code.setdefault(item.reason_code, set()).add(item.target_ref)
    assert by_code["planner_llm_omitted_need"] == {"need:need.split.n01"}
    assert by_code["planner_llm_unavailable"] == {
        f"need:need.split.n{index:02d}" for index in range(21, 26)
    }
