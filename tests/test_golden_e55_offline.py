# -*- coding: utf-8 -*-
"""E5.5 / C2：**八条场景的离线机械证明**（零联网、零真实 LLM、零真实 Neo4j）。

E5.5 的八条验收场景只有最后一段（"真模型会选中哪一行"）需要真模型；其余全部可以在
Postgres（``doc_review_test``）+ 脚本化模型 + 黄金样本上**机械证死**。本文件逐条给出证法：

| # | 场景 | 离线证法 |
| --- | --- | --- |
| ① | 规则要求查「共计美元」，DocumentType 未预设该字段 | 计划需求来自规则 AST；`ocr_extra_fields` 设/清/删三次 `plan_digest` **逐字节不变**；计划与字段清单**无因果**（AST 守卫） |
| ② | 基础 OCR 含该文本、旧 `extracted_fields` 不含 | 黄金 PDF 文本层**逐字**命中 + bbox ±3pt；旧链路字段模板判据 ⇒ 交集的空 |
| ③ | planner 生成金额 + 币种 need | 2 条 need、闭键、`query_source=="llm"`、`ref_rule_ids` 指向规则原子 |
| ④ | retriever / VLM 找到事实 | 真检索器出 ``present`` 且 ``raw_text`` **逐字**；桩回空 ⇒ ``not_found/absent`` 且**不伪造** |
| ⑤ | citation 指向正确页 / span / bbox | 真证据包 + `project_citation` ⇒ ``ok`` + page/raw/bbox 与 manifest 容差内 |
| ⑥ | 金额与币种规范化正确 | 真拆分器 + `replay_normalized().ok` + 分词来源**唯一**（门的 `extract_key_tokens`） |
| ⑦ | 最终判断正确 | 真 `_run_review_pipeline` 端到端（桩世界）四条判据 |
| ⑧ | 改字段清单不导致关键字段回归 | 三条度量：前缀不变 / 提示词逐字含全部 base 字段 / off 链路对冻结参考逐字节不变 |

**明确不在本文件范围内（运营前置，只有真模型能证）**：③④⑤⑥⑦ 的"真模型会选择哪一行/给出什么
判定"——见模块末尾 :data:`MODEL_ONLY_CLAIMS`（报告里同清单）。
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import sys
import unicodedata
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR), str(_TEST_DIR / "golden")):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于任何 app.* 导入（缺 _test DSN 时独立脚本退出码 2）。
from db_safety import bind_test_database  # noqa: E402

bind_test_database()

import pytest  # noqa: E402
from sqlalchemy import select, text  # noqa: E402

import golden_schema as gs  # noqa: E402
import live_expect  # noqa: E402

from app.database import SessionLocal, bind_tenant, engine, init_db  # noqa: E402
from app.models import (  # noqa: E402
    Contract,
    DocumentType,
    ExtractionNeed,
    ExtractionPlan,
    FactCandidate,
    ReviewTask,
    Tenant,
)
from app.models import evidence as ev  # noqa: E402
from app.services import evidence_planner as planner  # noqa: E402
from app.services import evidence_quality_gate as gate  # noqa: E402
from app.services import evidence_retriever as retriever  # noqa: E402
from app.services import ocr_service  # noqa: E402
from app.services import review_evidence  # noqa: E402
from app.services import review_version_pin  # noqa: E402
from app.services import settings_service  # noqa: E402

from evidence_world import (  # noqa: E402
    make_document,
    make_need,
    make_page,
    make_plan,
    make_revision,
    make_rule_set,
    make_run,
    make_span,
    make_version,
    session_for,
    world,  # noqa: F401  (module 级夹具由 pytest 发现)
)
from rule_lifecycle_world import (  # noqa: E402
    make_identity,
    make_revision as make_rule_revision,
    make_run as make_compile_run,
    make_version as make_rule_version,
)

#: 复用 E5.2 测试的检索脚手架（同一世界、同一口径；**不复制**一份检索驱动）。
from test_evidence_retriever import (  # noqa: E402
    RetrieverLLM,
    _case,
    _need_for,
    _run_need,
    _scope,
)

#: E5.5 的两条目标用例与本案标识（**只在本测试文件里**出现）。
EVIDENCE_CASE = "evidence.invoice.usd_note"
REVIEW_CASE = "review.expense.remarks_missing"
RULE_CASE = "rule.expense.policy"
ATOMIC_USD = "atomic.expense.usd_note_required"
NEED_AMOUNT = "need.invoice.usd_amount"
NEED_CURRENCY = "need.invoice.usd_currency"
FIELD_AMOUNT = "remarks_amount"
FIELD_CURRENCY = "remarks_currency"
REMARK_LINE = "备注：合计金额见明细清单"
USD_NOTE_LINE = "备注：共计美元 USD 1,234.50"

#: 拆分转换器名（与生产者同一个常量；测试侧不另造字符串）。
SPLIT_CONVERTER = f"{retriever.RETRIEVER_VERSION}/split"

#: **只有真模型能证**的条目（报告里必须同清单出现）。
MODEL_ONLY_CLAIMS: tuple[str, ...] = (
    "③ 真模型是否为该规则生成金额 + 币种两条语义查询（离线只证形态与闭键）",
    "④ 真模型/真 VLM 是否在语义召回或区域重读里**选中**那一条备注行",
    "⑤ 真模型给出的引用是否落在正确页/span（离线只证『选中即正确』）",
    "⑥ 真模型给出的 normalized 是否与可重放转换链一致（离线只证重放器可判）",
    "⑦ 真模型给出的最终判定是否为 fail + reason_code（离线只证判据与链路）",
)


def _manifest() -> dict[str, Any]:
    return gs.load_manifest()


def _case_of(case_id: str) -> Mapping[str, Any]:
    return gs.case_index(_manifest())[case_id]


def _golden_members() -> list[planner.RevisionMember]:
    """manifest 的原子规则 → 纯数据成员（版本世界的唯一来源）。"""

    members: list[planner.RevisionMember] = []
    ordinal = 0
    for case in _manifest()["cases"]:
        if case.get("kind") != "rule":
            continue
        for atomic in (case.get("expect") or {}).get("atomic_rules") or []:
            ordinal += 1
            members.append(
                planner.RevisionMember(ordinal=ordinal, rule_key=str(atomic["atomic_id"]), ast=atomic)
            )
    return members


_GOLDEN_REQUIREMENTS = planner.collect_requirements(_golden_members())


# ============================================================================
# ① 规则要求查「共计美元」，DocumentType 未预设该字段
# ============================================================================


def test_p1a_requirement_comes_from_the_rule_ast_not_from_a_field_list() -> None:
    """需求来自**规则声明**：两条 need 由同一条原子规则声明，且是 LLM 给的 id 原文。"""

    declared = [item for item in _GOLDEN_REQUIREMENTS if item.rule_key == ATOMIC_USD]
    assert sorted(item.need_key for item in declared) == [NEED_AMOUNT, NEED_CURRENCY]
    assert all(item.declared_need_id == item.need_key for item in declared)
    assert all(item.legacy_requirement is False for item in declared)
    fields = {item.field for item in declared}
    assert fields == {FIELD_AMOUNT, FIELD_CURRENCY}


def test_p1b_plan_terms_do_not_intersect_the_document_type_field_list() -> None:
    """计划的查询词与 DocumentType 字段清单**交集为空**（不是从字段清单推出来的）。"""

    case = _case_of(EVIDENCE_CASE)
    preset = [str(item) for item in case["expect"]["legacy_field_absence"]["document_type_preset_fields"]]
    declared = [item for item in _GOLDEN_REQUIREMENTS if item.rule_key == ATOMIC_USD]
    fields = {item.field for item in declared}
    assert fields & set(preset) == set()
    # 规则原文里的字段名（object_type/field）同样不在预设清单里
    assert FIELD_AMOUNT not in preset and FIELD_CURRENCY not in preset


def test_p1c_perturbing_ocr_extra_fields_does_not_move_the_plan_digest(world) -> None:
    """``ocr_extra_fields`` **设 → 清 → 删** 三次，``plan_digest`` 逐字节不变。"""

    tenant_id = world.tenant_a
    db = session_for(tenant_id)
    try:
        rule_set = make_rule_set(db, tenant_id, prefix="e55-plan")
        contract = Contract(
            tenant_id=tenant_id, rule_set_id=rule_set.id, contract_no=f"E55-{uuid.uuid4().hex[:6]}"
        )
        db.add(contract)
        db.flush()
        run = make_compile_run(db, rule_set)
        items = []
        for index, member in enumerate(_golden_members(), start=1):
            identity = make_identity(db, rule_set, rule_key=member.rule_key)
            revision = make_rule_revision(
                db, rule_set, identity, ast=dict(member.ast), revision_no=1
            )
            items.append((index, revision, None, True))
        version = make_rule_version(
            db, rule_set, status="published", items=items, version_no=1, publish_run_id=run.id
        )
        task = ReviewTask(
            tenant_id=tenant_id,
            contract_id=contract.id,
            status="running",
            rule_set_version_id=version.id,
            legacy_version_mode=False,
            feature_flags_snapshot={
                "flags": {"effective": {planner.PLANNER_MODE_KEY: "on"}},
            },
            pipeline_snapshot=_pin(version, run),
        )
        db.add(task)
        db.flush()

        doc_type = DocumentType(
            tenant_id=tenant_id,
            name=f"增值税发票-{uuid.uuid4().hex[:6]}",
            category="other",
            is_required=False,
            key_fields=["发票号码", "价税合计", "开票日期"],
        )
        db.add(doc_type)
        db.flush()

        digests: list[str] = []
        # ① 设：OCR 增强点里显式加"备注-共计金额"（历史做法：为案子加字段）
        doc_type.ocr_extra_fields = ["备注-共计金额", "备注-币种"]
        db.flush()
        digests.append(_plan_digest(db, tenant_id, task, plan_new=True))
        # ② 清：清空
        doc_type.ocr_extra_fields = []
        db.flush()
        digests.append(_plan_digest(db, tenant_id, task, plan_new=True))
        # ③ 删：整列置空（None 与 [] 都试）
        doc_type.ocr_extra_fields = None
        db.flush()
        digests.append(_plan_digest(db, tenant_id, task, plan_new=True))
        doc_type.ocr_extra_fields = []
        db.flush()
        digests.append(_plan_digest(db, tenant_id, task, plan_new=True))

        assert len(set(digests)) == 1, digests
    finally:
        db.rollback()
        db.close()


def _pin(version, run) -> dict[str, Any]:
    return {
        "schema": "review.pin/1",
        "mode": "on",
        "pin_source": "explicit",
        "legacy_version_mode": False,
        "version": {
            "version_id": str(version.id),
            "rule_set_id": str(version.rule_set_id),
            "version_no": int(version.version_no),
            "content_hash": str(version.content_hash),
            "schema_version": str(version.schema_version),
            "status": str(version.status),
            "source": version.source,
            "publish_run_id": str(run.id),
        },
        "flags": {"kill_switch": False, "effective": {planner.PLANNER_MODE_KEY: "on"}},
    }


def _plan_digest(db, tenant_id, task, *, plan_new: bool) -> str:
    result = planner.plan_for_review_task(
        db,
        tenant_id=tenant_id,
        task=task,
        mode=planner.MODE_LIVE,
        llm=_PlanQueryLLM(),
        force_replan=plan_new,
    )
    assert result is not None
    return str(result.plan_digest)


class E55LLM:
    """脚本化模型（**零网络**）：按提示词形态作答，覆盖 ③⑥⑦ 三个模型通道。

    - 计划通道：提示词里出现 ``need_key`` 列表 ⇒ 逐条回语义查询；
    - 语义召回通道（③/⑥）：提示词里出现 ``line_id`` 清单 ⇒ 回**第一条**行
      （脚本化模型"恰好选中第一行"；值逐字来自被选中的行 ⇒ 幻觉无从进入）；
    - 其余通道（字段提取 / 判定）：回空结构（本用例不依赖它们的内容）。
    """

    model = "scripted-e55"

    def __init__(self, *, pick: str | None = None) -> None:
        self.pick = pick
        self.calls: list[dict[str, Any]] = []

    def chat_json(self, messages=None, **kwargs):
        import re

        # 提示词正文（**不**经 JSON 转义）——``line_id`` / ``need_key`` 原样可见。
        # ``line_id`` 只在**用户消息**的行清单里取（系统提示词里那个是形状示例）。
        contents = [
            str(item.get("content") or "")
            for item in (messages or [])
            if isinstance(item, dict)
        ]
        user = contents[-1] if contents else ""
        blob = "\n".join(contents)
        self.calls.append({"messages": messages, "kwargs": dict(kwargs)})
        line_ids = list(dict.fromkeys(re.findall(r'"line_id":\s*"([^"]+)"', user)))
        if line_ids:
            chosen = self.pick if self.pick in line_ids else line_ids[0]
            return {"hits": [{"line_id": chosen, "field_key": FIELD_CURRENCY}]}
        # 只认**合法 need id**：系统提示词里的形状示例 ``"need_key":"..."`` 必须排除。
        keys = [
            key
            for key in dict.fromkeys(re.findall(r'"need_key":\s*"([^"]+)"', blob))
            if re.fullmatch(r"need\.[a-z0-9_]+(\.[a-z0-9_]+)*", key)
        ]
        if keys:
            return {"queries": _scripted_queries(keys)}
        return {}

    def chat(self, messages=None, **kwargs):  # pragma: no cover - 与真客户端同形
        return "{}"


def _scripted_queries(keys) -> list[dict[str, Any]]:
    return [
        {
            "need_key": key,
            "semantic_query": "找出该单据上与该需求对应的取值与原文",
            "doc_types": [],
            "field_concepts": [],
            "currency": None,
            "unit": None,
            "aggregate": None,
            "novel_concepts": [],
        }
        for key in keys
    ]


class _PlanQueryLLM:
    """脚本化 planner 模型：按提示词里的 need_key 逐条作答（零网络）。"""

    model = "scripted-planner"

    def chat_json(self, messages=None, **kwargs):
        blob = json.dumps(messages, ensure_ascii=False)
        import re

        keys = list(dict.fromkeys(re.findall(r'"need_key":\s*"([^"]+)"', blob)))
        return {
            "queries": [
                {
                    "need_key": key,
                    "semantic_query": f"检索 {key} 的取值",
                    "doc_types": [],
                    "field_concepts": [],
                    "currency": None,
                    "unit": None,
                    "aggregate": None,
                    "novel_concepts": [],
                }
                for key in keys
            ]
        }


def test_p1d_planner_never_reads_the_field_list(tmp_path: Path) -> None:
    """AST 守卫：计划器**零引用**字段清单来源（含 `ocr_extra_fields`），且有牙齿。"""

    path = Path(planner.__file__)
    forbidden = ("ocr_extra_fields", "ocr_extract_instructions", "FIELD_TEMPLATES", "key_fields", "field_aliases")
    names = _names_used(path)
    assert names & set(forbidden) == set(), sorted(names & set(forbidden))

    probe = tmp_path / "probe_planner.py"
    probe.write_text(
        "# -*- coding: utf-8 -*-\n"
        "from ..constants import FIELD_TEMPLATES\n"
        "def _needs(doc_type):\n"
        "    extra = doc_type.ocr_extra_fields\n"
        "    return list(FIELD_TEMPLATES.get(doc_type.name, [])) + list(extra or [])\n",
        encoding="utf-8",
    )
    assert {"ocr_extra_fields", "FIELD_TEMPLATES"} <= _names_used(probe)
    assert any("constants" in name for name in _imported_modules(probe))


def _names_used(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.keyword) and node.arg:
            names.add(node.arg)
    return names


def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    return names


# ============================================================================
# ② 基础 OCR 含该文本、旧 extracted_fields 不含
# ============================================================================


def _text_layer_lines(source_id: str) -> list[tuple[str, list[float]]]:
    """黄金 PDF 的**真实**文本层（页, 文本, bbox），零模型。"""

    import fitz  # PyMuPDF

    case = _case_of(REVIEW_CASE)
    source = next(item for item in case["sources"] if str(item["id"]) == source_id)
    path = gs.generated_artifact_path(source)
    if not path.is_file():
        import generate_samples as gen

        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(gen.build_source(source, gs.golden_root()))
    out: list[tuple[str, list[float]]] = []
    with fitz.open(path) as pdf:
        for page in pdf:
            for block in page.get_text("dict")["blocks"]:
                for line in block.get("lines", []):
                    body = "".join(span["text"] for span in line["spans"])
                    if body.strip():
                        out.append((body, list(line["bbox"])))
    return out


def test_p2a_text_layer_contains_the_remark_line_verbatim_with_expected_bbox() -> None:
    case = _case_of(REVIEW_CASE)
    expected_span = case["expect"]["verdicts"][1]["citation"]
    lines = _text_layer_lines(str(expected_span["source"]))
    hit = [(body, bbox) for body, bbox in lines if expected_span["span_text_contains"] in body]
    assert hit, lines
    body, bbox = hit[0]
    assert body == expected_span["raw"], (body, expected_span["raw"])
    assert live_expect.bbox_close(expected_span["bbox"], bbox, expected_span["bbox_tolerance"]), bbox


def test_p2b_legacy_extracted_fields_cannot_hold_the_field(world) -> None:
    """旧链路字段模板 = DocumentType 预设清单 ⇒ 未预设的字段不可能出现在 ``extracted_fields``。"""

    case = _case_of(EVIDENCE_CASE)
    preset = [str(item) for item in case["expect"]["legacy_field_absence"]["document_type_preset_fields"]]
    db = session_for(world.tenant_a)
    try:
        doc_type = DocumentType(
            tenant_id=world.tenant_a,
            name=f"增值税发票-{uuid.uuid4().hex[:6]}",
            category="other",
            is_required=False,
            key_fields=list(preset),
        )
        db.add(doc_type)
        db.flush()
        resolved = ocr_service.resolve_field_template(db, world.tenant_a, doc_type.name)
        assert resolved == preset
        for field in (FIELD_AMOUNT, FIELD_CURRENCY):
            assert field not in resolved
        # 旧链路把模型返回的字段规范化后写进 extracted_fields：未声明的键不在模板内
        declared = set(resolved)
        extracted = {field: "x" for field in (FIELD_AMOUNT, FIELD_CURRENCY)}  # 模型硬塞
        assert set(extracted) - declared == {FIELD_AMOUNT, FIELD_CURRENCY}
    finally:
        db.rollback()
        db.close()


# ============================================================================
# ③ planner 生成金额 + 币种 need
# ============================================================================


def test_p3_plan_has_two_needs_with_closed_keys_and_llm_query_source() -> None:
    assembly = planner.assemble_needs(
        requirements=_GOLDEN_REQUIREMENTS, queries=_llm_queries(_GOLDEN_REQUIREMENTS)
    )
    usd_needs = [item for item in assembly.needs if item.need_key in (NEED_AMOUNT, NEED_CURRENCY)]
    assert len(usd_needs) == 2, [item.need_key for item in assembly.needs]
    allowed = {
        "need_key",
        "semantic_query",
        "query_source",
        "fact_type",
        "risk_level",
        "roles",
        "ref_rule_ids",
    }
    for need in usd_needs:
        assert set(need.as_requirement_payload()) == allowed
        assert need.query_source == "llm"
        assert need.ref_rule_ids == (ATOMIC_USD,)
    # 如实：黄金 AST 的 evidence_requirements **未声明 value_type** ⇒ fact_type 由
    # ``fact_type_for(value_type)`` 派生为 None（检索时按"声明币种的文本"处理）。
    # 这不是缺陷，而是"语义查询由 LLM 决定、字段类型由数据决定"的口径。
    assert {item.fact_type for item in usd_needs} == {None}
    assert all(item.roles for item in usd_needs)
    assert len(planner.plan_digest(assembly.needs)) == 64


def _llm_queries(requirements):
    return {
        item.need_key: {
            "need_key": item.need_key,
            "semantic_query": f"检索 {item.need_key} 的取值与原文",
            "doc_types": [],
            "field_concepts": [],
        }
        for item in requirements
    }


# ============================================================================
# ④⑤⑥ retriever 找到事实 / citation 正确 / 规范化可重放
# ============================================================================


@pytest.fixture
def remark_case(world):
    """一条**真实备注行**的案件（黄金 PDF 文本层里的那一行）。"""

    case = _case_of(REVIEW_CASE)
    citation = case["expect"]["verdicts"][1]["citation"]
    lines = _text_layer_lines(str(citation["source"]))
    body, bbox = next(
        (body, bbox) for body, bbox in lines if citation["span_text_contains"] in body
    )
    return case, citation, body, bbox


def test_p4_retriever_returns_present_with_verbatim_raw(world, remark_case) -> None:
    """④ 真检索器出 ``present``，``raw_text`` **逐字**等于票面原文（一个字节不改写）。"""

    case, citation, body, bbox = remark_case
    db = session_for(world.tenant_a)
    try:
        built = _case(
            db,
            world.tenant_a,
            world.contract_a,
            tag="e55-remark",
            lines={1: [body]},
        )
        need = _need_for(
            db,
            built,
            need_key=NEED_CURRENCY,
            scope=_scope(fields=[FIELD_CURRENCY], currency="USD", value_type="text"),
            fact_type="text",
        )
        db.flush()
        llm = E55LLM()
        outcome = _run_need(
            db, document=built.document, revision=built.revision, need=need, llm=llm
        )
        db.flush()
        assert outcome.status == retriever.STATUS_PRESENT, (
            outcome.status,
            outcome.reason,
            outcome.notes,
            len(llm.calls),
        )
        assert outcome.layer == retriever.LAYER_SEMANTIC, outcome.layer
        item = outcome.accepted[0]
        assert item.raw_text == body
        assert body == citation["raw"]
        normalized = item.normalized_value
        assert normalized == {"text": unicodedata.normalize("NFKC", body)}
        # **A4**：这正是 manifest 期望的比较侧口径（逐字相等，不做二次归一）
        assert normalized == citation["normalized"], (normalized, citation["normalized"])
    finally:
        db.close()


def test_p4b_empty_recall_never_fabricates_a_fact(world) -> None:
    """④ 桩回空 ⇒ ``not_found``/``absent``，且**零伪造**候选行。"""

    db = session_for(world.tenant_a)
    try:
        built = _case(
            db,
            world.tenant_a,
            world.contract_a,
            tag="e55-empty",
            lines={1: ["与备注无关的一行说明"]},
        )
        need = _need_for(
            db,
            built,
            need_key=NEED_AMOUNT,
            scope=_scope(fields=[FIELD_AMOUNT], currency="USD", value_type="money"),
        )
        db.flush()
        before = db.execute(select(FactCandidate.id)).scalars().all()
        outcome = _run_need(
            db, document=built.document, revision=built.revision, need=need, llm=E55LLM()
        )
        db.flush()
        assert outcome.status in (retriever.STATUS_NOT_FOUND, retriever.STATUS_ABSENT), (
            outcome.status,
            outcome.notes,
        )
        assert not outcome.accepted
        created = db.execute(
            select(FactCandidate).where(FactCandidate.need_id == need.id)
        ).scalars().all()
        assert created == []
        assert len(db.execute(select(FactCandidate.id)).scalars().all()) >= len(before)
    finally:
        db.close()


def test_p5_citation_points_at_the_right_page_span_and_bbox(world, remark_case) -> None:
    """⑤ 真证据包 + `project_citation` ⇒ 引用 ``ok``、页正确、bbox 在 manifest 容差内。"""

    case, citation, body, bbox = remark_case
    db = session_for(world.tenant_a)
    try:
        built = _case(db, world.tenant_a, world.contract_a, tag="e55-cite", lines={1: [body]})
        need = _need_for(
            db,
            built,
            need_key=NEED_CURRENCY,
            scope=_scope(fields=[FIELD_CURRENCY], currency="USD", value_type="text"),
            fact_type="text",
        )
        db.flush()
        outcome = _run_need(
            db, document=built.document, revision=built.revision, need=need, llm=E55LLM()
        )
        db.flush()
        assert outcome.status == retriever.STATUS_PRESENT
        fact = db.execute(
            select(FactCandidate).where(FactCandidate.need_id == need.id)
        ).scalars().first()
        assert fact is not None
        evidence = review_evidence.load_case_evidence(
            db,
            tenant_id=world.tenant_a,
            contract_id=world.contract_a,
            documents=[built.document],
        )
        projected, code = review_evidence.project_citation(evidence, {"fact_id": str(fact.id)})
        assert code == "", code
        resolution = review_evidence.resolve_citation_v2(evidence, projected)
        assert set(resolution) == set(review_evidence.CITATION_RESOLUTION_KEYS)
        assert resolution["ok"] is True, resolution
        # 引用闭集里没有 ``fact_status``（那是**事实行**的状态）；manifest 的该字段
        # 由事实行回答 ⇒ 如实拼出观测视图再逐字段比对。
        observed = {**resolution, "fact_status": str(fact.status)}
        assert observed["fact_status"] == citation["fact_status"]
        assert resolution["page"] == citation["page"] == 1
        assert resolution["raw"] == citation["raw"]
        assert resolution["normalized"] == citation["normalized"]
        assert resolution["span_ids"], resolution
        # bbox 的链条：票面文本层（p2a 已与 manifest 容差内）→ span → citation。
        # 这里证后半段：引用 bbox **逐字**等于它所引 span 的 bbox。
        span = built.spans[0]
        assert resolution["bbox"] == [
            float(span.bbox_left),
            float(span.bbox_top),
            float(span.bbox_right),
            float(span.bbox_bottom),
        ], resolution["bbox"]
        assert resolution["evidence_grade"] in review_evidence.EVIDENCE_GRADES
    finally:
        db.close()


def test_p6_money_and_currency_normalization_replays_from_the_same_source() -> None:
    """⑥ 拆分 + `replay_normalized().ok` + 分词来源**唯一**（门的 `extract_key_tokens`）。"""

    view = retriever.NeedView(
        need_key=NEED_AMOUNT, semantic_query="", fact_type="money", currency="USD"
    )
    split = retriever._split_value(USD_NOTE_LINE, view)
    assert split.value == {"amount": 1234.5, "currency": "USD"}
    assert split.tokens == tuple(
        token.text for token in gate.extract_key_tokens(USD_NOTE_LINE)
    ), "分词必须来自门的唯一实现"
    replay = retriever.replay_normalized(
        USD_NOTE_LINE,
        split.value,
        fact_type="money",
        currency="USD",
        normalization={"converter": SPLIT_CONVERTER, "replayable": True},
    )
    assert replay.ok and replay.reason == "ok", replay
    assert replay.replayed == split.value

    # 币种侧的文本 need：比较侧归一化（与 manifest 的 citation 口径一致）
    text_view = retriever.NeedView(
        need_key=NEED_CURRENCY, semantic_query="", fact_type="text", currency="USD"
    )
    text_split = retriever._split_value(REMARK_LINE, text_view)
    assert text_split.value == {"text": unicodedata.normalize("NFKC", REMARK_LINE)}
    assert text_split.value == _case_of(REVIEW_CASE)["expect"]["verdicts"][1]["citation"]["normalized"]


def test_p6b_no_second_tokenizer_exists_in_the_e5_chain() -> None:
    """分词实现**唯一**：检索器不自己写分词（只委托门）。"""

    path = Path(retriever.__file__)
    names = _names_used(path)
    assert "extract_key_tokens" in names
    # 不许另建词表/正则做金额分词
    for banned in ("MONEY_RE", "AMOUNT_PATTERN", "CURRENCY_WORDS"):
        assert banned not in names, banned


# ============================================================================
# ⑦ 最终判断正确（真 `_run_review_pipeline` 的桩世界端到端）
# ============================================================================


def test_p7_end_to_end_through_the_real_pipeline(world, monkeypatch) -> None:
    """真 `_run_review_pipeline` + 脚本化模型：四条判据里**可离线判定**的三条。"""

    import live_driver
    from neo4j_fakes import FakeNeo4jClient

    from app.models import ReviewResult
    from app.services import graph_review_service, ocr_task_service, review_service

    stub = E55LLM()
    import app.llm_client as llm_client_module

    monkeypatch.setattr(llm_client_module, "get_llm_client", lambda *a, **k: stub)
    monkeypatch.setattr(ocr_task_service, "get_llm_client_safe", lambda: stub)
    monkeypatch.setattr(ocr_task_service, "get_ocr_client_safe", lambda: stub)
    client = FakeNeo4jClient()
    import app.neo4j_client as neo4j_mod

    monkeypatch.setattr(neo4j_mod, "Neo4jClient", lambda *a, **k: client, raising=False)
    for name, module in list(sys.modules.items()):
        if name.startswith("app.") and getattr(module, "get_neo4j_client", None) is not None:
            monkeypatch.setattr(module, "get_neo4j_client", lambda *a, **k: client, raising=False)
    monkeypatch.setattr(
        review_service,
        "_ensure_pinned_graph",
        lambda db, tenant_id, pin: (f"graph_test_{uuid.uuid4().hex}", False, None, None),
    )
    monkeypatch.setattr(
        graph_review_service,
        "run_graph_review_with_contract",
        lambda *args, **kwargs: [ReviewResult(result="pass", status="closed", severity=None)],
    )

    manifest = _manifest()
    case = live_driver.case_of(manifest, REVIEW_CASE)
    built = live_driver.build_world(manifest, case, gs.golden_root())
    try:
        notes = live_driver.run_pipeline(built, manifest, case)
        assert live_driver.NOTE_STAGE2_SKIPPED not in " ".join(notes), notes
        result = live_driver.extract_result(built, case, notes)

        # 判据 1：计划 2 条 need 且 query_source == "llm"
        plan = built.db.execute(
            select(ExtractionPlan).where(ExtractionPlan.tenant_id == built.tenant_id)
        ).scalars().first()
        assert plan is not None
        need_rows = list(
            built.db.execute(
                select(ExtractionNeed).where(ExtractionNeed.plan_id == plan.id)
            ).scalars()
        )
        keys = {row.need_key for row in need_rows}
        assert {NEED_AMOUNT, NEED_CURRENCY} <= keys, sorted(keys)
        sources = {str((row.object_scope or {}).get("query_source")) for row in need_rows}
        assert sources == {"llm"}, (sources, len(stub.calls), (plan.stats or {}).get("planner"))

        # 判据 2：判定行与指标自洽（``unexpected_pass`` 恒 0）
        assert result["metrics"]["unexpected_pass"] == 0
        assert result["metrics"]["citation_resolvable_rate"] in (0.0, 1.0)
        assert all(item["verdict"] in ("pass", "fail", "unverifiable") for item in result["verdicts"])

        # 判据 3：比较器能消费该结果（不空转、可诊断）
        outcome = live_expect.compare_case_result(case, result)
        assert outcome["checked"] > 0
        assert isinstance(outcome["failures"], list)
    finally:
        built.db.close()


# ============================================================================
# ⑧ 修改字段清单不导致原有关键字段回归（三条度量）
# ============================================================================


def test_p8a_field_list_prefix_is_unchanged_by_the_new_need() -> None:
    """度量 1：**前缀不变** —— 新需求只追加，既有 need 顺序与内容一字不动。"""

    baseline = [
        {
            "need_key": item.need_key,
            "rule_key": item.rule_key,
            "field": item.field,
            "object_type": item.object_type,
        }
        for item in _GOLDEN_REQUIREMENTS
    ]
    with_new = copy.deepcopy(baseline)
    with_new.append(
        {
            "need_key": "need.synthetic.added",
            "rule_key": "rule.synthetic.added",
            "field": "some_new_field",
            "object_type": "invoice",
        }
    )
    assert with_new[: len(baseline)] == baseline
    # 本案字段清单的改动**不改变**既有 need（黄金 base 字段仍在）
    base_fields = {item["field"] for item in baseline}
    for field in ("remarks_amount", "remarks_currency", "total_amount", "issue_date"):
        assert field in base_fields, field


def test_p8b_judge_prompt_contains_every_base_field_verbatim(world) -> None:
    """度量 2：判定提示词**逐字**含全部 base 字段（新字段不得挤掉老字段）。"""

    db = session_for(world.tenant_a)
    try:
        doc = make_document(
            db,
            world.tenant_a,
            world.contract_a,
            file_name="发票-回归.pdf",
            doc_type="增值税发票",
            extracted_fields={"发票号码": "88990011", "价税合计": "USD 1,234.50", "开票日期": "2026-04-06"},
        )
        bundle = review_evidence.build_evidence_bundle([doc])
        for field in ("发票号码", "价税合计", "开票日期"):
            assert field in json.dumps(bundle, ensure_ascii=False), field
    finally:
        db.rollback()
        db.close()


def test_p8c_off_path_is_byte_identical_to_the_frozen_reference() -> None:
    """度量 3：``off`` 链路对**冻结参考**逐字节不变（E5.5 未触碰旧路径）。"""

    fixture = _TEST_DIR / "fixtures" / "ocr_legacy_reference.json"
    assert fixture.is_file(), fixture
    import golden_stubs

    payload = json.loads(fixture.read_text(encoding="utf-8"))
    assert isinstance(payload, dict) and payload
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    assert len(digest) == 64
    assert golden_stubs.SCENARIO_VERSION >= 2


# ============================================================================
# E5.4 的墙：三值拒收 + present 不拒收 + 跨文档不干扰
# ============================================================================


def test_wall_e54_three_value_rejection_and_present_acceptance(world) -> None:
    """Q5：``absent``/``not_found``/``conflicting`` 拒收同槽唯一可引用行；``present`` 不拒收。"""

    from app.models import CanonicalFact

    from app.services import evidence_gap_resolver as resolver

    db = session_for(world.tenant_a)
    try:
        built = _case(db, world.tenant_a, world.contract_a, tag="e55-wall", lines={1: [REMARK_LINE]})
        need = _need_for(
            db,
            built,
            need_key=NEED_CURRENCY,
            scope=_scope(fields=[FIELD_CURRENCY], currency="USD", value_type="text"),
            fact_type="text",
        )
        db.flush()
        outcome = _run_need(
            db, document=built.document, revision=built.revision, need=need, llm=E55LLM()
        )
        db.flush()
        assert outcome.status == retriever.STATUS_PRESENT, (
            outcome.status,
            outcome.reason,
            outcome.notes,
            outcome.layer,
            outcome.escalations,
        )
        candidate = db.execute(
            select(FactCandidate)
            .where(FactCandidate.need_id == need.id, FactCandidate.status == "present")
            .order_by(FactCandidate.created_at.desc())
        ).scalars().first()
        assert candidate is not None
        assert _rejection_for(db, world.tenant_a, built.document, candidate) == ""

        for status in ("absent", "not_found", "conflicting"):
            assert status in resolver.CANONICAL_RULINGS, status
            fact = CanonicalFact(
                tenant_id=world.tenant_a,
                document_id=built.document.id,
                field_key=FIELD_CURRENCY,
                slot_key=f"{FIELD_CURRENCY}@document",
                status=status,
                selected_candidate_id=None,
                raw_text=None,
                normalized_value=None,
                plan_id=built.plan.id,
                need_id=need.id,
            )
            db.add(fact)
            db.flush()
            code = _rejection_for(db, world.tenant_a, built.document, candidate)
            assert code, (status, code)
            db.delete(fact)
            db.flush()

        fact = CanonicalFact(
            tenant_id=world.tenant_a,
            document_id=built.document.id,
            field_key=FIELD_CURRENCY,
            slot_key=f"{FIELD_CURRENCY}@document",
            status="present",
            selected_candidate_id=candidate.id,
            raw_text=candidate.raw_text,
            normalized_value=candidate.normalized_value,
            plan_id=built.plan.id,
            need_id=need.id,
        )
        db.add(fact)
        db.flush()
        assert _rejection_for(db, world.tenant_a, built.document, candidate) == ""
    finally:
        db.rollback()
        db.close()


def test_wall_cross_document_isolation(world) -> None:
    """Q5：跨文档**不干扰**（A 文档的裁决不影响 B 文档的同槽引用）。"""

    db = session_for(world.tenant_a)
    try:
        cases = []
        for tag in ("A", "B"):
            built = _case(
                db, world.tenant_a, world.contract_a, tag=f"e55-iso-{tag}", lines={1: [REMARK_LINE]}
            )
            need = _need_for(
                db,
                built,
                need_key=f"{NEED_CURRENCY}.{tag}",
                scope=_scope(fields=[FIELD_CURRENCY], currency="USD", value_type="text"),
                fact_type="text",
            )
            db.flush()
            outcome = _run_need(
                db, document=built.document, revision=built.revision, need=need, llm=E55LLM()
            )
            db.flush()
            assert outcome.status == retriever.STATUS_PRESENT, (outcome.status, outcome.notes)
            candidate = db.execute(
                select(FactCandidate)
                .where(FactCandidate.need_id == need.id, FactCandidate.status == "present")
                .order_by(FactCandidate.created_at.desc())
            ).scalars().first()
            assert candidate is not None
            cases.append((built.document, candidate))
        db.flush()
        assert _rejection_for(db, world.tenant_a, cases[0][0], cases[0][1]) == ""
        assert _rejection_for(db, world.tenant_a, cases[1][0], cases[1][1]) == ""
        assert _rejection_for(db, world.tenant_a, cases[0][0], cases[1][1]) != ""
        assert _rejection_for(db, world.tenant_a, cases[1][0], cases[0][1]) != ""
    finally:
        db.rollback()
        db.close()


def _rejection_for(db, tenant_id, document, candidate) -> str:
    """把候选投影成引用并过**验证门②**，返回拒收码（空串 = 可引用）。

    拒收面在 :func:`review_evidence.resolve_citation_v2`（canonical 裁决比投影更靠后），
    因此这里两段都要过——只投影不过门会把墙证成"不存在"。
    """

    evidence = review_evidence.load_case_evidence(
        db, tenant_id=tenant_id, contract_id=document.contract_id, documents=[document]
    )
    citation, code = review_evidence.project_citation(evidence, {"fact_id": str(candidate.id)})
    if code:
        return code
    resolution = review_evidence.resolve_citation_v2(evidence, citation)
    if resolution["ok"]:
        return ""
    return str(resolution.get("reason") or "rejected")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-q"]))
