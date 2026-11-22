# -*- coding: utf-8 -*-
"""Task E5.3：Evidence Bundle V2 与不可变 Citation（C1–C3）。

判定的引用从"模糊字段名 + 包含匹配"换成"**引用 fact/span ID**"：

- V2 引用元素是**投影器的产物**：模型只给 ``{fact_id, span_ids?}``，
  ``page`` / ``bbox`` / ``raw`` / ``normalized`` / ``document_revision_id`` 一律由投影器
  从证据表写；模型自报的这些键**不采用**（给错仍取 DB 值并记 ``payload_mismatch``）。
- 五条验证门：① fact/span/修订存在且属于本案；② ``normalized`` 可由 ``raw`` + 转换链重放；
  ③ 数值/日期/聚合 checks 用证据行重算；④ 字段名包含匹配**只能用于召回**（AST 守卫 +
  注入探针反证）；⑤ 开关关闭时旧 bundle 逐字节兼容。
- 开关复用**既有** ``review.evidence_bundle_v2_mode``（``MODE_KEYS`` 恒 10，零新 KNOB）：
  ``off``=V1／``shadow``=V1 权威 + V2 dry-run 只进 summary／``canary|on``=V2。

**安全闸门**：本文件在任何 ``app.*`` 导入之前调用 ``tests/db_safety.bind_test_database()``
（独立脚本入口缺 ``_test`` DSN 时退出码 2）；库内用例一律走 ``evidence_world`` 的
``*_test`` 库（``conftest`` 会 ``DROP SCHEMA`` ⇒ 同一时刻只允许一个 pytest 进程）。
"""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
import re
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.normpath(os.path.join(_TEST_DIR, "..", "backend"))
for _candidate in (_TEST_DIR, _BACKEND_DIR):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于任何 app.* 导入（独立脚本入口缺 _test DSN 时退出码 2）。
from db_safety import bind_test_database  # noqa: E402

bind_test_database()

from app.database import engine  # noqa: E402
from app.models import Document, ReviewResult, Rule  # noqa: E402
from app.models import evidence as ev  # noqa: E402
import app.services.evidence_projection as evidence_projection  # noqa: E402
import app.services.evidence_retriever as evidence_retriever  # noqa: E402
import app.services.review_evidence as review_evidence  # noqa: E402
import app.services.review_judge as judge  # noqa: E402
from evidence_world import (  # noqa: E402
    make_candidate,
    make_canonical,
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
    world,
)

OFF_REFERENCE_PATH = Path(_TEST_DIR) / "fixtures" / "evidence_bundle_v2_off_reference.json"


def sha256_text(text: str) -> str:
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


# ============ 固定夹具（与 tests/test_review_judge.py 同源：01-合规报销 BX-2026-0312） ============

BAOXIAO_FILE = "BX-2026-0312_费用报销单.docx"
BAOXIAO_TEXT = "\n".join(
    [
        "费用报销单",
        "报销单号：BX-2026-0312",
        "所属公司：深圳市远航进出口有限公司",
        "申请人：张伟",
        "报销金额：4,860.00",
        "审批签字：部门负责人 李强",
        "备注：本报销单为端到端测试用模拟单据。",
    ]
)


def baoxiao_doc(**extra) -> Document:
    fields = {
        "报销金额": 4860.0,
        "审批签字": "部门负责人 李强",
        "申请人": "张伟",
        "所属公司": "深圳市远航进出口有限公司",
    }
    fields.update(extra)
    return Document(
        doc_type="报销单",
        file_name=BAOXIAO_FILE,
        extracted_fields=fields,
        ocr_text=BAOXIAO_TEXT,
        ocr_confidence=0.98,
        has_stamp=False,
    )


def rule_0016() -> Rule:
    return Rule(
        rule_set_id=None,
        rule_no=16,
        rule_text="报销金额达到5000元及以上的报销单，应同时具备部门负责人与财务负责人签字审批。",
        doc_type="报销单",
        check_category="信息准确性",
        enabled=True,
        priority=30,
        status="confirmed",
        structure=None,
        scope={"intents": ["信息准确性", "审批层级"], "doc_types": ["报销单"]},
        intents=["信息准确性"],
        tolerance={"time_days": 0, "weight_kg": 0, "amount_percent": 0},
    )


GRAPH_0016 = {
    "nodes": [
        {
            "name": "报销单.报销金额",
            "type": "Field",
            "properties": {"doc_type": "报销单", "field": "报销金额"},
        },
        {
            "name": "报销单.部门负责人签字",
            "type": "Field",
            "properties": {"doc_type": "报销单", "field": "部门负责人签字"},
        },
    ],
    "edges": [
        {
            "source": "报销单.报销金额",
            "target": "报销单.部门负责人签字",
            "type": "COMPARE_TO",
            "properties": {
                "rule_id": "R0016",
                "operator": "不小于",
                "check_category": "信息准确性",
                "rule_text": "报销金额达到5000元及以上的报销单，应同时具备部门负责人与财务负责人签字审批。",
                "condition": None,
                "tolerance_params": {"time_days": 0},
            },
        }
    ],
}

INTENT_0016 = "R0016#报销单.报销金额->报销单.部门负责人签字"


def prelim_unverifiable() -> ReviewResult:
    return ReviewResult(
        rule_text="报销金额达到5000元及以上的报销单，应同时具备部门负责人与财务负责人签字审批。",
        check_category="信息准确性",
        doc_type="报销单",
        result="unverifiable",
        status="open",
        status_history=[],
        source="graph",
        graph_source="报销单.报销金额",
        graph_target="报销单.部门负责人签字",
        issue_desc="报销单.报销金额 或 报销单.部门负责人签字 字段数据缺失",
        detail={
            "rule_id": "R0016",
            "reason": "field_data_missing",
            "operator": "不小于",
        },
    )


class _FakeLLM:
    """``chat_json`` 替身：按调用次序返回 payload（最后一个可重复）。"""

    def __init__(self, payloads):
        if isinstance(payloads, (dict, Exception)):
            payloads = [payloads]
        self.payloads = list(payloads)
        self.calls: list[dict] = []

    def chat_json(self, **kwargs):
        self.calls.append(kwargs)
        idx = min(len(self.calls) - 1, len(self.payloads) - 1)
        payload = self.payloads[idx]
        if isinstance(payload, Exception):
            raise payload
        return payload


def _off_verdict() -> dict:
    return {
        "results": [
            {
                "intent_id": INTENT_0016,
                "rule_id": "R0016",
                "verdict": "pass",
                "condition_met": False,
                "reason": "报销金额 4860.0 元 < 5000 元，触发条件不成立，规则不适用。",
                "confidence": 0.95,
                "checks": [
                    {"op": "lt", "left": {"cite": "报销金额"}, "right": 5000, "ok": True}
                ],
                "citations": [{"doc": BAOXIAO_FILE, "key": "报销金额", "value": 4860.0}],
                "bindings": [],
            }
        ]
    }


def off_path_snapshot() -> dict:
    """跑一遍 ``off`` 档（``db=None`` ⇒ 零 DB、零证据表），把可观测面全部哈希。

    这是 E4.2 先例的同一套办法：**冻结参考 JSON**，任何一处字节变化都必须让守卫变红。
    """

    fake = _FakeLLM(_off_verdict())
    original = judge.get_llm_client
    try:
        judge.get_llm_client = lambda: fake  # type: ignore[assignment]
        result = prelim_unverifiable()
        results = [result]
        report = judge.run_unified_judgement(
            None, None, [baoxiao_doc()], [rule_0016()], results, graph_data=GRAPH_0016
        )
    finally:
        judge.get_llm_client = original  # type: ignore[assignment]
    assert len(fake.calls) == 1, "off 档必须恰好一次判定调用"
    system_prompt = fake.calls[0]["messages"][0]["content"]
    user_prompt = fake.calls[0]["messages"][1]["content"]
    bundle = review_evidence.build_evidence_bundle([baoxiao_doc()])
    payload = review_evidence.bundle_payload(bundle)
    detail = result.detail or {}
    return {
        "bundle_sha256": sha256_text(
            json.dumps(bundle, ensure_ascii=False, sort_keys=True, default=str)
        ),
        "payload_sha256": sha256_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        ),
        "system_prompt_sha256": sha256_text(system_prompt),
        "user_prompt_sha256": sha256_text(user_prompt),
        "detail_keys": sorted(detail.keys()),
        "judge_keys": sorted((detail.get("judge") or {}).keys()),
        "summary": report.as_dict(),
        "result": {
            "result": result.result,
            "source": result.source,
            "status": result.status,
            "severity": result.severity,
            "deviation": result.deviation,
            "issue_desc": result.issue_desc,
        },
        "citations": (detail.get("judge") or {}).get("citations"),
        "citation_resolution": (detail.get("judge") or {}).get("citation_resolution"),
    }



# ============================================================================
# a. C1 纯核与契约（零 DB / 零 LLM）
# ============================================================================

_SNAKE_RE = re.compile(r"^[a-z][a-z0-9_]*$")


def test_a1_citation_key_contract_is_closed() -> None:
    """① 7 必填键 + 审计键 = **键闭集**；``citation_resolution`` 无 ``resolved_via``。"""

    assert review_evidence.CITATION_REQUIRED_KEYS == (
        "fact_id",
        "span_ids",
        "document_revision_id",
        "page",
        "bbox",
        "raw",
        "normalized",
    )
    assert len(review_evidence.CITATION_REQUIRED_KEYS) == 7
    assert set(review_evidence.CITATION_KEYS) == set(review_evidence.CITATION_REQUIRED_KEYS) | set(
        review_evidence.CITATION_AUDIT_KEYS
    )
    assert len(set(review_evidence.CITATION_KEYS)) == len(review_evidence.CITATION_KEYS)
    assert review_evidence.MODEL_CITATION_KEYS == ("fact_id", "span_ids", "rule_field")
    # 模型能给的键必须都在闭集里（其余是投影器的地盘）
    assert set(review_evidence.MODEL_CITATION_KEYS) <= set(review_evidence.CITATION_KEYS)
    assert set(review_evidence.CITATION_RESOLUTION_KEYS) == set(
        review_evidence.CITATION_KEYS
    ) | {"reason", "ok"}
    assert "resolved_via" not in review_evidence.CITATION_RESOLUTION_KEYS
    assert "resolved_via" not in review_evidence.CITATION_KEYS
    assert review_evidence.BUNDLE_SCHEMA_VERSION == "evidence_bundle/2"
    assert review_evidence.CITATION_SCHEMA_VERSION == "2"
    assert review_evidence.MAX_CITATIONS_PER_VERDICT == 20
    assert review_evidence.EVIDENCE_GRADES == ("verbatim", "field_only")


def test_a2_reject_codes_are_snake_case_closed_sets() -> None:
    """拒收码闭集：全部 ``snake_case`` 且不重复（消费方可以据此穷举）。"""

    for code in review_evidence.CITATION_REJECT_CODES:
        assert _SNAKE_RE.match(code), code
    for code in review_evidence.OPERAND_REJECT_CODES:
        assert _SNAKE_RE.match(code), code
    for code in evidence_retriever.REPLAY_REJECT_CODES:
        assert _SNAKE_RE.match(code), code
    assert len(set(review_evidence.CITATION_REJECT_CODES)) == len(
        review_evidence.CITATION_REJECT_CODES
    )
    assert len(set(review_evidence.OPERAND_REJECT_CODES)) == len(
        review_evidence.OPERAND_REJECT_CODES
    )
    # 跨租户与跨合同**共用**同一个码（不给出跨租户存在性预言机）
    assert "fact_not_found" in review_evidence.CITATION_REJECT_CODES


def test_a3_converter_registry_covers_every_producer() -> None:
    """每个写 ``normalization.converter`` 的生产者都必须在注册表里（"每码有生产者"）。"""

    producers: set[str] = set()
    files = (
        "app/services/evidence_retriever.py",
        "app/services/evidence_ingest_service.py",
        "app/services/evidence_backfill.py",
    )
    # 两种生产者写法都扫：``{"converter": X}`` 与 ``normalization["converter"] = X``
    pattern = re.compile(
        r'"converter"\s*:\s*(f?"[^"]*"|[A-Za-z_][\w.]*)'
        r'|\["converter"\]\s*=\s*(f?"[^"]*"|[A-Za-z_][\w.]*)'
    )
    for name in files:
        text = (Path(_BACKEND_DIR) / name).read_text(encoding="utf-8")
        for match in pattern.finditer(text):
            match = SimpleNamespace(group=lambda index, _m=match: _m.group(index))
            literal = (match.group(1) or match.group(2) or "").strip()
            if literal.startswith("self."):
                # 回显字段（``ReplayResult.as_stats`` 的 ``"converter": self.converter``）
                # 不是生产者，跳过
                continue
            if literal.startswith('f"'):
                # f-string 形态（``f"{RETRIEVER_VERSION}/split"``）：按常量还原
                assert "RETRIEVER_VERSION" in literal, literal
                producers.add(f"{evidence_retriever.RETRIEVER_VERSION}/split")
                continue
            if literal.startswith('"') and literal.endswith('"'):
                producers.add(literal.strip('"'))
                continue
            if literal == "LEGACY_PROJECTION":
                import app.services.evidence_backfill as backfill

                producers.add(backfill.LEGACY_PROJECTION)
                continue
            if literal == "LEGACY_OVERRIDE_CONVERTER":
                import app.services.evidence_backfill as backfill

                producers.add(backfill.LEGACY_OVERRIDE_CONVERTER)
                continue
            raise AssertionError(f"未识别的 converter 生产者写法: {literal}")
    assert producers, "扫描面必须真的看到生产者的字面量"
    assert producers == {
        "llm_field_extract",
        "quality_gate",
        "human_correction",
        "legacy_projection",
        "legacy_filename_override",
        f"{evidence_retriever.RETRIEVER_VERSION}/split",
    }, producers
    assert producers <= set(evidence_retriever.REPLAY_CONVERTERS)


def test_a4_replay_is_same_source_as_split_value() -> None:
    """``replay_normalized`` 与检索器 ``_split_value`` **同源等价**（不写第二套正则）。"""

    cases = (
        # (raw, fact_type, currency, unit)
        ("共计美元 USD 1,234.50", "money", "USD", None),
        ("CNY 120,000.00", "money", "CNY", None),
        ("2026-04-25", "date", None, None),
        ("预计 30.00 日内送达", "duration", None, "日"),
        ("合同编号 HT-2026-0001 号", "identifier", None, None),
        ("备注：以实际到货为准", "text", None, None),
    )
    for raw, fact_type, currency, unit in cases:
        view = evidence_retriever.NeedView(
            need_key="t",
            semantic_query="",
            fact_type=fact_type,
            currency=currency,
            unit=unit,
        )
        split = evidence_retriever._split_value(raw, view)
        assert split.value is not None, (raw, split)
        result = evidence_retriever.replay_normalized(
            raw,
            split.value,
            fact_type=fact_type,
            currency=currency,
            unit=unit,
            normalization={"converter": f"{evidence_retriever.RETRIEVER_VERSION}/split",
                           "replayable": True},
        )
        assert result.ok, (raw, result)
        assert result.basis == "split"
        assert result.replayed == split.value
        # 篡改 ⇒ normalized_mismatch
        tampered = {"amount": 9999.0, "currency": "USD"} if fact_type == "money" else "伪造值"
        bad = evidence_retriever.replay_normalized(
            raw,
            tampered,
            fact_type=fact_type,
            currency=currency,
            unit=unit,
            normalization={"converter": f"{evidence_retriever.RETRIEVER_VERSION}/split",
                           "replayable": True},
        )
        assert bad.ok is False and bad.reason == "normalized_mismatch", (raw, bad)


def test_a5_unregistered_or_unreplayable_is_rejected() -> None:
    """缺 ``converter`` / 未登记 / ``replayable:false`` / normalized NULL ⇒ ``not_replayable``。"""

    for normalization in (
        {},
        {"converter": "hand_written_v9"},
        {"converter": "legacy_filename_override", "replayable": True},
        {"converter": "legacy_projection", "replayable": False},
    ):
        result = evidence_retriever.replay_normalized(
            "CNY 120,000.00", {"amount": 120000.0}, fact_type="money", normalization=normalization
        )
        assert result.ok is False and result.reason == "not_replayable", (normalization, result)
    null_value = evidence_retriever.replay_normalized(
        "CNY 120,000.00",
        None,
        fact_type="money",
        normalization={"converter": "llm_field_extract", "replayable": True},
    )
    assert null_value.ok is False and null_value.reason == "not_replayable"
    # 人工修正：**人类权威**（如实记 basis=human，不假装机器能重算人的判断）
    human = evidence_retriever.replay_normalized(
        "报销金额 4,860.00",
        4860.0,
        fact_type="number",
        normalization={"converter": "human_correction", "replayable": True},
    )
    assert human.ok is True and human.basis == "human"


def test_a6_declared_strategy_still_has_teeth() -> None:
    """生产者声明式归一（LLM 抽字段 / 存量投影）：声明的值必须**能从原文推出来**。"""

    normalization = {"converter": "llm_field_extract", "replayable": True}
    good = evidence_retriever.replay_normalized(
        "报销金额：4,860.00",
        {"amount": 4860.0, "currency": None},
        fact_type="money",
        normalization=normalization,
    )
    assert good.ok is True and good.basis == "declared_number", good
    text = evidence_retriever.replay_normalized(
        "所属公司：深圳市远航进出口有限公司",
        "深圳市远航进出口有限公司",
        normalization={"converter": "legacy_projection", "replayable": True},
    )
    assert text.ok is True and text.basis == "declared_text", text
    for wrong in (9999.0, "上海远航物流有限公司"):
        bad = evidence_retriever.replay_normalized(
            "报销金额：4,860.00", wrong, fact_type="number", normalization=normalization
        )
        assert bad.ok is False and bad.reason == "normalized_mismatch", (wrong, bad)


def test_a7_bundle_mode_fail_closed_and_four_states() -> None:
    """开关就是**既有** mode 键；四态；缺 db/租户/合同 ⇒ 强制 off；Kill Switch ⇒ off。"""

    assert review_evidence.BUNDLE_MODE_KEY in __import__(
        "app.services.settings_service", fromlist=["MODE_KEYS"]
    ).MODE_KEYS
    assert review_evidence.BUNDLE_MODES == ("off", "shadow", "canary", "on")
    flags = lambda mode: {"flags": {"effective": {review_evidence.BUNDLE_MODE_KEY: mode}}}  # noqa: E731
    db, tenant, contract = object(), uuid.uuid4(), uuid.uuid4()
    for declared in ("off", "shadow", "canary", "on"):
        assert (
            review_evidence.resolve_bundle_mode(
                flags(declared), db=db, tenant_id=tenant, contract_id=contract
            )
            == declared
        )
    # fail-closed：空快照 / 缺键 / 非法值
    for snapshot in (None, {}, {"flags": {"effective": {}}}, flags("turbo")):
        assert (
            review_evidence.resolve_bundle_mode(
                snapshot, db=db, tenant_id=tenant, contract_id=contract
            )
            == "off"
        )
    # Kill Switch 优先
    kill = {"flags": {"kill_switch": True, "effective": {review_evidence.BUNDLE_MODE_KEY: "on"}}}
    assert (
        review_evidence.resolve_bundle_mode(
            kill, db=db, tenant_id=tenant, contract_id=contract
        )
        == "off"
    )
    # db / tenant / 合同任一缺失 ⇒ 强制 off（保住全部 db-less 既有用例）
    assert review_evidence.resolve_bundle_mode(flags("on"), db=None, tenant_id=tenant, contract_id=contract) == "off"
    assert review_evidence.resolve_bundle_mode(flags("on"), db=db, tenant_id=None, contract_id=contract) == "off"
    assert review_evidence.resolve_bundle_mode(flags("on"), db=db, tenant_id=tenant, contract_id=None) == "off"
    assert review_evidence.mode_is_v2("canary") and review_evidence.mode_is_v2("on")
    assert not review_evidence.mode_is_v2("shadow") and not review_evidence.mode_is_v2("off")
    assert review_evidence.mode_is_shadow("shadow") and not review_evidence.mode_is_shadow("on")


def test_a8_v2_does_not_import_graph_review_service() -> None:
    """R3：V2 **不 import ``graph_review_service``**（甩掉手写角色/否定词表）。"""

    path = Path(_BACKEND_DIR) / "app" / "services" / "review_evidence.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    v2_names = set(review_evidence.V2_BUNDLE_FUNCTIONS) | set(
        review_evidence.V2_VERDICT_FUNCTIONS
    ) | {"replay_of_fact", "_load_documents_scope", "_same_payload", "_v2_fact_value",
         "_v2_fact_operand", "_v2_cite_values", "_v2_aggregate", "_v2_field_facts",
         "_v2_canonical_error", "_verify_citation_spans"}
    module_imports: list[str] = []
    for node in tree.body:  # **模块级**语句（函数内的延迟 import 不算模块依赖）
        if isinstance(node, ast.Import):
            module_imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            module_imports.append(node.module)
    assert not [name for name in module_imports if "graph_review_service" in name], module_imports
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name not in v2_names:
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.ImportFrom) and inner.module and "graph_review_service" in inner.module:
                offenders.append(node.name)
            elif isinstance(inner, ast.Import) and any(
                "graph_review_service" in alias.name for alias in inner.names
            ):
                offenders.append(node.name)
    assert offenders == [], offenders
    # 反向自查：V1 的派生事实函数**确实**还在 import 它（说明扫描面看得见）
    assert "graph_review_service" in path.read_text(encoding="utf-8")
    assert "graph_review_service" not in str(review_evidence.V2_BUNDLE_FUNCTIONS)



# ============================================================================
# DB 夹具：真实证据行（10 张证据表；库名以 ``_test`` 结尾由 conftest/db_safety 保证）
# ============================================================================

RAW_USD = "共计美元 USD 1,234.50"
SPLIT_CONVERTER = f"{evidence_retriever.RETRIEVER_VERSION}/split"
AUTO = object()

#: 冻结断言（本 Task 一个都不许改）
FROZEN_MODE_KEYS = 10
FROZEN_EVIDENCE_TABLES = 10
FROZEN_MAPPED_COLUMNS = 177

#: V1 审计链函数的 AST 哈希（取自 HEAD ``d2014e6``；本 Task 必须一个字节都不碰）
V1_AST_SHA256 = {
    "_doc_facts": "1e5e1c0007b4d0ac4a8429a9329294c95772647523fe329d47b9e35b9086a7d2",
    "build_evidence_bundle": "ed38a645a0589098c9896987dc6fe9f6c9637925927a1e97885129de5ae05ae2",
    "candidate_keys": "602096f7c36b3643319d3b3dbdf88875771c64caa7709c5c25a49f486c2da51f",
    "resolve_citation": "fc07a3648ecad3d752499bbacb8b91d578343d94f2acd7f2750d480cfcb2ce82",
    "resolve_operand": "7b7188042f01315a3c2b06c512e0b7cc1ce6e5d9602f86b2408b4c715efc1b7c",
    "evaluate_check": "2fbd635490b58093cd5e125da5a681a02acc3f1d318ea181f408355e5798ab9b",
}


@pytest.fixture(autouse=True)
def _guards_registered():
    from app.models import evidence as guards

    guards.register_evidence_guards()
    yield
    guards.register_evidence_guards()


def flags_for(mode: str) -> dict:
    return {"flags": {"effective": {review_evidence.BUNDLE_MODE_KEY: mode}}}


def split_of(raw, *, fact_type="money", currency="USD", unit=None):
    view = evidence_retriever.NeedView(
        need_key="t", semantic_query="", fact_type=fact_type, currency=currency, unit=unit
    )
    return evidence_retriever._split_value(raw, view).value


def build_case(
    db,
    world,
    *,
    tenant_id=None,
    contract_id=None,
    file_name="发票-甲.pdf",
    doc_type="增值税发票",
    raw=RAW_USD,
    field_key="价税合计",
    fact_type="money",
    currency="USD",
    unit=None,
    page_no=1,
    page_count=1,
    page_kind="page",
    sheet_name=None,
    bbox=(10.0, 20.0, 110.0, 36.0),
    status="present",
    origin="vision_reread",
    converter=SPLIT_CONVERTER,
    replayable=True,
    normalized=AUTO,
    with_span=True,
    revision_no=1,
    candidate_extra=None,
    legacy_fields=None,
):
    """建一份"本案文档 + 当前修订 + 页 + run + span + 候选"的完整证据链。"""

    tenant_id = world.tenant_a if tenant_id is None else tenant_id
    contract_id = world.contract_a if contract_id is None else contract_id
    document = make_document(
        db, tenant_id, contract_id, file_name=file_name, doc_type=doc_type,
        **({"extracted_fields": legacy_fields} if legacy_fields is not None else {}),
    )
    revision = make_revision(db, document, revision_no=revision_no, page_count=page_count)
    page = make_page(
        db,
        revision,
        page_no=page_no,
        page_kind=page_kind,
        sheet_name=sheet_name,
        render_kind="raster" if page_kind == "page" else "text_layer",
        image_ref="/tmp/x.png" if page_kind == "page" else None,
    )
    run = make_run(db, document, revision)
    span = (
        make_span(db, revision, page, run=run, body=raw, bbox=bbox)
        if with_span
        else None
    )
    value = split_of(raw, fact_type=fact_type, currency=currency, unit=unit) if normalized is AUTO else normalized
    candidate_kwargs = dict(
        field_key=field_key,
        page_no=page_no,
        body=raw,
        normalized_value=value,
        status=status,
        origin=origin,
        fact_type=fact_type,
        currency=currency,
        unit=unit,
        source_span_ids=[str(span.id)] if span is not None else [],
        normalization={"converter": converter, "replayable": replayable},
        confidence=0.9,
    )
    candidate_kwargs.update(candidate_extra or {})
    candidate = make_candidate(db, document, revision, run, **candidate_kwargs)
    return SimpleNamespace(
        document=document,
        revision=revision,
        page=page,
        run=run,
        span=span,
        candidate=candidate,
        tenant_id=tenant_id,
        contract_id=contract_id,
    )


def load_evidence(db, world, cases, *, tenant_id=None, contract_id=None):
    return review_evidence.load_case_evidence(
        db,
        tenant_id=world.tenant_a if tenant_id is None else tenant_id,
        contract_id=world.contract_a if contract_id is None else contract_id,
        documents=[case.document for case in cases],
    )


def citation_of(evidence, case, **model_cite):
    citation, code = review_evidence.project_citation(
        evidence, {"fact_id": str(case.candidate.id), **model_cite}
    )
    assert code == "", code
    return citation


# ============================================================================
# b. 验证门①（存在性 / 案件归属 / 不可变引用）与"不伪造是结构性的"
# ============================================================================


def test_b1_this_case_fact_passes_and_shape_is_closed(world) -> None:
    """本案 fact 通过；引用元素是 **7 必填键 + 审计键的闭集**，值与 DB 一致。"""

    db = session_for(world.tenant_a)
    try:
        case = build_case(db, world)
        db.commit()
        evidence = load_evidence(db, world, [case])
        assert evidence.bundle["schema_version"] == "evidence_bundle/2"
        assert evidence.bundle["contract_id"] == str(world.contract_a)
        assert evidence.bundle["stats"]["facts"] == 1
        citation = citation_of(evidence, case)
        assert set(citation) == set(review_evidence.CITATION_KEYS)
        for key in review_evidence.CITATION_REQUIRED_KEYS:
            assert key in citation
        assert citation["page"] == 1
        assert citation["bbox"] == [10.0, 20.0, 110.0, 36.0]
        assert citation["bbox_source"] == "rapidocr"
        assert citation["raw"] == RAW_USD
        assert citation["normalized"] == {"amount": 1234.5, "currency": "USD"}
        assert citation["document_revision_id"] == str(case.revision.id)
        assert citation["span_ids"] == [str(case.span.id)]
        assert citation["evidence_grade"] == "verbatim"
        assert citation["schema_version"] == "2"
        assert citation["payload_mismatch"] is None
        outcome = review_evidence.resolve_citation_v2(evidence, citation)
        assert outcome["ok"] is True, outcome
        assert set(outcome) == set(review_evidence.CITATION_RESOLUTION_KEYS)
        assert "resolved_via" not in outcome
    finally:
        db.close()


def test_b2_model_reported_values_are_ignored_and_recorded(world) -> None:
    """⑧① 模型自报 ``page``/``bbox``/``raw``/``normalized``/修订 ⇒ 仍取 DB 值 + ``payload_mismatch``。"""

    db = session_for(world.tenant_a)
    try:
        case = build_case(db, world)
        db.commit()
        evidence = load_evidence(db, world, [case])
        forged_revision = str(uuid.uuid4())
        citation, code = review_evidence.project_citation(
            evidence,
            {
                "fact_id": str(case.candidate.id),
                "page": 99,
                "bbox": [0.0, 0.0, 0.0, 0.0],
                "raw": "伪造原文",
                "normalized": {"amount": 1.0, "currency": "CNY"},
                "document_revision_id": forged_revision,
                "field_key": "伪造字段",
                "evidence_grade": "field_only",
            },
        )
        assert code == ""
        assert citation["page"] == 1
        assert citation["bbox"] == [10.0, 20.0, 110.0, 36.0]
        assert citation["raw"] == RAW_USD
        assert citation["normalized"] == {"amount": 1234.5, "currency": "USD"}
        assert citation["document_revision_id"] == str(case.revision.id)
        assert citation["field_key"] == "价税合计"
        assert citation["evidence_grade"] == "verbatim"
        assert {item["key"] for item in citation["payload_mismatch"]} == {
            "page",
            "bbox",
            "raw",
            "normalized",
            "document_revision_id",
            "field_key",
            "evidence_grade",
        }
        # 记录归记录：**引用本身仍然有效**（因为用的是 DB 值）
        assert review_evidence.resolve_citation_v2(evidence, citation)["ok"] is True
        # 模型给了不存在的 span ⇒ 丢弃并记账（绝不采用）
        extra, code2 = review_evidence.project_citation(
            evidence,
            {"fact_id": str(case.candidate.id), "span_ids": [str(uuid.uuid4())]},
        )
        assert code2 == ""
        assert extra["span_ids"] == [str(case.span.id)]
        assert any(item["key"] == "span_ids" for item in extra["payload_mismatch"])
    finally:
        db.close()


def test_b3_container_page_and_null_bbox_are_never_fabricated(world) -> None:
    """⑧② 容器页 ⇒ ``page: null`` + ``page_suppressed``；bbox 不全 ⇒ ``null`` + ``bbox_source: null``。"""

    db = session_for(world.tenant_a)
    try:
        sheet = build_case(
            db, world, file_name="台账.xlsx", page_kind="sheet", sheet_name="Sheet1",
            doc_type="台账", bbox=None,
        )
        zero_pages = build_case(
            db, world, file_name="无页模型.docx", page_count=0, bbox=None,
            field_key="所属公司", raw="所属公司：深圳市远航进出口有限公司",
            fact_type="text", currency=None,
        )
        db.commit()
        evidence = load_evidence(db, world, [sheet, zero_pages])
        sheet_citation = citation_of(evidence, sheet)
        assert sheet_citation["page"] is None
        assert sheet_citation["page_suppressed"] == review_evidence.PAGE_SUPPRESSED_CONTAINER
        assert sheet_citation["bbox"] is None
        assert sheet_citation["bbox_source"] is None
        zero_citation = citation_of(evidence, zero_pages)
        assert zero_citation["page"] is None
        assert zero_citation["page_suppressed"] == review_evidence.PAGE_SUPPRESSED_CONTAINER
        # 容器页不因此变成"不可引用"：事实本身仍然可用（只是页号被抑制）
        assert review_evidence.resolve_citation_v2(evidence, sheet_citation)["ok"] is True
        # bbox 的来源只可能是 span 行：**绝不用页尺寸推**
        assert sheet_citation["bbox_source"] is None
    finally:
        db.close()


def test_b4_cross_tenant_and_cross_contract_are_indistinguishable(world) -> None:
    """⑧③ 跨租户与跨合同**共用** ``fact_not_found``：不给出存在性预言机。"""

    db = session_for()  # 未绑定租户：本用例要同时造两个租户的证据行
    try:
        from app.models import Contract

        # 同租户的**另一份合同**（跨合同与跨租户必须给出同一个码）
        contract_a2 = Contract(
            tenant_id=world.tenant_a,
            rule_set_id=world.rule_set_a,
            contract_no=f"C-A2-{uuid.uuid4().hex[:8]}",
        )
        db.add(contract_a2)
        db.flush()
        mine = build_case(db, world, file_name="本案.pdf")
        other_tenant = build_case(
            db, world, tenant_id=world.tenant_b, contract_id=world.contract_b,
            file_name="他租户.pdf",
        )
        other_contract = build_case(
            db, world, tenant_id=world.tenant_a, contract_id=contract_a2.id,
            file_name="他合同.pdf",
        )
        db.commit()
        evidence = load_evidence(db, world, [mine])
        assert str(other_tenant.candidate.id) not in evidence.facts
        assert str(other_contract.candidate.id) not in evidence.facts
        foreign = [
            review_evidence.resolve_citation_v2(
                evidence, {"fact_id": str(other.candidate.id)}
            )
            for other in (other_tenant, other_contract)
        ]
        for outcome in foreign:
            assert outcome["ok"] is False
            assert outcome["reason"] == "fact_not_found"
        # 两个拒收结果**形状完全相同**（只有 fact_id 是调用方自己给的）
        assert set(foreign[0]) == set(foreign[1])
        assert foreign[0]["reason"] == foreign[1]["reason"]
        # 连"用别的租户的字段名来引用"也只得到同一个码
        ghost = review_evidence.resolve_citation_v2(
            evidence, {"fact_id": str(other_tenant.candidate.id), "field_key": "价税合计"}
        )
        assert ghost["reason"] == "fact_not_found"
        # 反向自查：本案 fact 是能过的（否则"全都拒收"毫无意义）
        assert review_evidence.resolve_citation_v2(
            evidence, citation_of(evidence, mine)
        )["ok"] is True
    finally:
        db.close()


def test_b5_revision_mismatch_and_stale_candidates(world) -> None:
    """修订不符被拒；**非当前修订的候选不进引用面**（禁止混修订）。"""

    db = session_for(world.tenant_a)
    try:
        case = build_case(db, world, file_name="多修订.pdf")
        # 同一文档的第二修订（当前修订 = MAX(revision_no)）
        revision2 = make_revision(db, case.document, revision_no=2, page_count=1)
        page2 = make_page(db, revision2, page_no=1, render_kind="raster", image_ref="/tmp/y.png")
        run2 = make_run(db, case.document, revision2)
        span2 = make_span(db, revision2, page2, run=run2, body=RAW_USD, bbox=(1.0, 2.0, 3.0, 4.0))
        fresh = make_candidate(
            db, case.document, revision2, run2,
            field_key="价税合计", page_no=1, body=RAW_USD,
            normalized_value={"amount": 1234.5, "currency": "USD"},
            fact_type="money", currency="USD", origin="vision_reread",
            source_span_ids=[str(span2.id)],
            normalization={"converter": SPLIT_CONVERTER, "replayable": True},
        )
        db.commit()
        evidence = load_evidence(db, world, [case])
        assert evidence.stale_facts == 1
        assert str(case.candidate.id) not in evidence.facts  # 旧修订候选不可引用
        assert str(fresh.id) in evidence.facts
        assert evidence.scope.revision_of(str(case.document.id)) == str(revision2.id)
        # 篡改修订 ⇒ revision_mismatch
        tampered = citation_of(evidence, SimpleNamespace(candidate=fresh))
        tampered["document_revision_id"] = str(uuid.uuid4())
        assert (
            review_evidence.resolve_citation_v2(evidence, tampered)["reason"]
            == "revision_mismatch"
        )
        # 把旧修订候选硬塞进索引（对抗性探针）：仍因修订不符被拒
        import dataclasses

        injected = dataclasses.replace(
            evidence, facts={**evidence.facts, str(case.candidate.id): case.candidate}
        )
        stale_citation = citation_of(injected, case)
        assert (
            review_evidence.resolve_citation_v2(injected, stale_citation)["reason"]
            == "revision_mismatch"
        )
    finally:
        db.close()


def test_b6_status_legacy_canonical_and_forged_spans(world) -> None:
    """逐条拒收码：``fact_not_present`` / ``legacy_only`` / ``not_selected_by_canonical`` /
    ``span_not_found``（``source_span_ids`` 无 FK ⇒ 必须自证）。"""

    db = session_for(world.tenant_a)
    try:
        good = build_case(db, world, file_name="正常.pdf")
        truncated = build_case(db, world, file_name="截断.pdf", status="truncated")
        legacy = build_case(
            db, world, file_name="存量.pdf", origin="legacy_projection",
            converter="legacy_projection",
        )
        forged_spans = build_case(
            db, world, file_name="坏 span.pdf",
            candidate_extra={"source_span_ids": [str(uuid.uuid4())]},
        )
        field_only = build_case(
            db, world, file_name="无 span.pdf", with_span=False, bbox=None,
            field_key="所属公司", raw="所属公司：深圳市远航进出口有限公司",
            fact_type="text", currency=None,
        )
        db.commit()
        evidence = load_evidence(db, world, [good, truncated, legacy, forged_spans, field_only])
        assert (
            review_evidence.resolve_citation_v2(
                evidence, citation_of(evidence, truncated)
            )["reason"]
            == "fact_not_present"
        )
        legacy_citation = citation_of(evidence, legacy)
        assert (
            review_evidence.resolve_citation_v2(evidence, legacy_citation)["reason"]
            == "legacy_only"
        )
        # legacy **可重放但不可引用**（E4.4 契约）：重放自己是通过的
        assert review_evidence.replay_of_fact(legacy.candidate).ok is True
        # 伪造 span id（既不在 source_span_ids，也没有行）
        forged = citation_of(evidence, good)
        forged["span_ids"] = [str(uuid.uuid4())]
        assert (
            review_evidence.resolve_citation_v2(evidence, forged)["reason"] == "span_not_found"
        )
        # source_span_ids 里写着、但**表里没有那一行**（无 FK ⇒ 自证）
        declared_but_missing = citation_of(evidence, forged_spans)
        assert declared_but_missing["span_ids"] == []
        declared_but_missing["span_ids"] = list(forged_spans.candidate.source_span_ids)
        assert (
            review_evidence.resolve_citation_v2(evidence, declared_but_missing)["reason"]
            == "span_not_found"
        )
        # 无 span 的事实 = field_only（仍可引用，但不能单独支撑 fail）
        assert citation_of(evidence, field_only)["evidence_grade"] == "field_only"
    finally:
        db.close()


def test_b7_canonical_selection_gate(world) -> None:
    """active canonical 选中的不是这一条 ⇒ ``not_selected_by_canonical``（含 absent/conflicting）。"""

    db = session_for(world.tenant_a)
    try:
        picked = build_case(db, world, file_name="选中.pdf")
        other = build_case(db, world, file_name="未选中.pdf", field_key="价税合计")
        absent = build_case(db, world, file_name="缺席.pdf")
        conflicting = build_case(db, world, file_name="冲突.pdf")
        make_canonical(db, picked.document, field_key="价税合计", selected=picked.candidate)
        make_canonical(db, other.document, field_key="价税合计", selected=picked.candidate)
        make_canonical(db, absent.document, field_key="价税合计", status="absent", selected=None)
        make_canonical(
            db, conflicting.document, field_key="价税合计", status="conflicting", selected=None
        )
        db.commit()
        evidence = load_evidence(db, world, [picked, other, absent, conflicting])
        resolved = review_evidence.resolve_citation_v2(evidence, citation_of(evidence, picked))
        assert resolved["ok"] is True
        assert resolved["canonical_fact_id"] == str(
            evidence.canonicals[f"{picked.document.id}@价税合计@document"].id
        )
        for case in (other, absent, conflicting):
            outcome = review_evidence.resolve_citation_v2(
                evidence, citation_of(evidence, case)
            )
            assert outcome["reason"] == "not_selected_by_canonical", (case.document.file_name, outcome)
    finally:
        db.close()


def test_b8_v2_never_reads_legacy_columns(world) -> None:
    """⑧ V2 读路径**绝不碰旧投影列**：把属性访问 patch 成 raise 仍然全绿。"""

    db = session_for(world.tenant_a)
    try:
        case = build_case(db, world, file_name="旧列陷阱.pdf")
        db.commit()
        trap = _LegacyColumnTrap(case.document)
        evidence = review_evidence.load_case_evidence(
            db,
            tenant_id=world.tenant_a,
            contract_id=world.contract_a,
            documents=[trap],
        )
        citation = citation_of(evidence, case)
        assert citation["raw"] == RAW_USD
        assert review_evidence.resolve_citation_v2(evidence, citation)["ok"] is True
        # 整条 V2 判定链路（含提示词包、投影、校验、重算）也走同一个陷阱
        report, result, _fake = run_judge(
            db,
            world,
            SimpleNamespace(document=trap, candidate=case.candidate),
            mode="on",
            verdict=v2_verdict(str(case.candidate.id)),
        )
        assert report.verified == 1 and report.v2_mode == "on", report.as_dict()
        assert (result.detail or {})["judge"]["citation_contract_version"] == 2
    finally:
        db.close()


class _LegacyColumnTrap:
    """把旧投影列的属性访问变成断言失败（自证读路径没用它们）。"""

    BLOCKED = ("extracted_fields", "ocr_text", "ocr_layout", "ocr_confidence", "has_stamp")

    def __init__(self, document):
        object.__setattr__(self, "_document", document)
        object.__setattr__(self, "_hits", [])

    def __getattr__(self, name):
        if name in _LegacyColumnTrap.BLOCKED:
            raise AssertionError(f"V2 读路径碰了旧列: {name}")
        return getattr(object.__getattribute__(self, "_document"), name)



# ============================================================================
# c. 验证门②（重放）与 shadow 档零副作用
# ============================================================================


def test_b9_shadow_survives_evidence_index_failure(world) -> None:
    """B1 回归：证据索引加载失败 ⇒ **无条件退回旧链路**（shadow 也不例外），判定照常发生。"""

    db = session_for(world.tenant_a)
    try:
        case = build_case(
            db, world, file_name="B1.pdf", legacy_fields={"价税合计": 1234.5}
        )
        db.commit()
        verdict = {
            "intent_id": INTENT_0016,
            "rule_id": "R0016",
            "verdict": "pass",
            "condition_met": True,
            "reason": "价税合计 1234.5 美元。",
            "confidence": 0.95,
            "checks": [{"op": "gt", "left": {"cite": "价税合计"}, "right": 1000, "ok": True}],
            "citations": [{"doc": "B1.pdf", "key": "价税合计", "value": 1234.5}],
        }
        # 基准：完全不加载证据面（off）
        reference_report, reference_result, _ = run_judge(
            db, world, case, mode="off", verdict=verdict
        )
        assert reference_report.verified == 1
        reference_snapshot = _row_snapshot(reference_result)

        def _boom(*args, **kwargs):  # pragma: no cover - 被调用即模拟索引损坏
            raise RuntimeError("证据索引损坏（用例注入）")

        for declared in ("shadow", "on", "canary"):
            original = judge.load_case_evidence
            judge.load_case_evidence = _boom  # type: ignore[assignment]
            try:
                report, result, fake = run_judge(db, world, case, mode=declared, verdict=verdict)
            finally:
                judge.load_case_evidence = original  # type: ignore[assignment]
            # ① 不抛异常（异常若冒到调用方，整段 LLM 判定会被静默跳过）
            # ② 无条件退回旧链路
            assert report.v2_mode == "off", (declared, report.v2_mode)
            assert report.v2_shadow.get("error") == "evidence_load_failed"
            assert report.citation_contract_version == 1
            # ③ **LLM 判定照常发生**（这是 B1 的要害：不能变成静默跳过）
            assert report.verified == 1 and report.escalated == 0, report.as_dict()
            assert len(fake.calls) == 1
            assert _row_snapshot(result) == reference_snapshot
    finally:
        db.close()


def test_c1_human_correction_passes_with_human_basis(world) -> None:
    """人工修正是**人类权威**：引用通过，重放如实记 ``basis=human``。"""

    db = session_for(world.tenant_a)
    try:
        case = build_case(
            db, world, file_name="人工修正.pdf", origin="human_correction",
            converter="human_correction", raw="报销金额 4,860.00", field_key="报销金额",
            fact_type="number", currency=None, normalized=4860.0,
        )
        db.commit()
        evidence = load_evidence(db, world, [case])
        replay = review_evidence.replay_of_fact(case.candidate)
        assert replay.ok is True and replay.basis == "human"
        assert review_evidence.resolve_citation_v2(
            evidence, citation_of(evidence, case)
        )["ok"] is True
    finally:
        db.close()


def test_c2_tampered_normalized_is_rejected(world) -> None:
    """门②有牙齿：DB 里的 normalized 重放不出 ⇒ ``normalized_mismatch``；引用被篡改 ⇒ ``citation_tampered``。"""

    db = session_for(world.tenant_a)
    try:
        bad = build_case(
            db, world, file_name="归一化造假.pdf",
            normalized={"amount": 9999.0, "currency": "USD"},
        )
        good = build_case(db, world, file_name="正常2.pdf")
        db.commit()
        evidence = load_evidence(db, world, [bad, good])
        outcome = review_evidence.resolve_citation_v2(evidence, citation_of(evidence, bad))
        assert outcome["ok"] is False and outcome["reason"] == "normalized_mismatch", outcome
        tampered = citation_of(evidence, good)
        tampered["normalized"] = {"amount": 1.0, "currency": "USD"}
        tampered_outcome = review_evidence.resolve_citation_v2(evidence, tampered)
        assert tampered_outcome["reason"] == "citation_tampered"
        assert tampered_outcome["key"] == "normalized"
        # raw / page 同样不可篡改
        for key, value in (("raw", "伪造"), ("page", 7)):
            probe = citation_of(evidence, good)
            probe[key] = value
            assert review_evidence.resolve_citation_v2(evidence, probe)["reason"] == "citation_tampered"
    finally:
        db.close()


def test_c3_usd_replay_is_same_source_as_split(world) -> None:
    """``USD 1,234.50`` 的引用 ``normalized`` 与 ``_split_value`` **同源等价**（DB 路径）。"""

    db = session_for(world.tenant_a)
    try:
        case = build_case(db, world, file_name="美元发票.pdf")
        db.commit()
        evidence = load_evidence(db, world, [case])
        citation = citation_of(evidence, case)
        split = split_of(RAW_USD, fact_type="money", currency="USD")
        assert citation["normalized"] == split == {"amount": 1234.5, "currency": "USD"}
        assert citation["evidence_grade"] == "verbatim"
        assert review_evidence.resolve_citation_v2(evidence, citation)["ok"] is True
    finally:
        db.close()


def test_c4_shadow_mode_does_not_touch_any_result_row(world) -> None:
    """⑧ ``shadow`` 档：``ReviewResult`` 与 ``off`` 档**逐字节相同**，只有 summary 多计数。"""

    db = session_for(world.tenant_a)
    try:
        case_off = build_case(
            db, world, file_name="影子甲.pdf", legacy_fields={"价税合计": 1234.5}
        )
        case_shadow = build_case(
            db, world, file_name="影子甲.pdf", legacy_fields={"价税合计": 1234.5}
        )
        db.commit()
        verdict = {
            "intent_id": INTENT_0016,
            "rule_id": "R0016",
            "verdict": "pass",
            "condition_met": True,
            "reason": "价税合计 1234.5 美元，条件成立且引用有效。",
            "confidence": 0.95,
            "checks": [{"op": "gt", "left": {"cite": "价税合计"}, "right": 1000, "ok": True}],
            "citations": [{"doc": "影子甲.pdf", "key": "价税合计", "value": 1234.5}],
        }
        report_off, result_off, _ = run_judge(db, world, case_off, mode="off", verdict=verdict)
        report_shadow, result_shadow, _ = run_judge(
            db, world, case_shadow, mode="shadow", verdict=verdict
        )
        assert report_off.v2_mode == "off" and report_off.v2_shadow == {}
        assert report_off.citation_contract_version == 1
        assert report_shadow.v2_mode == "shadow"
        assert report_shadow.v2_shadow, "影子档必须留下差异指标"
        assert report_shadow.v2_shadow.get("projected", 0) >= 1, report_shadow.v2_shadow
        assert report_shadow.v2_shadow.get("facts", 0) >= 1
        assert report_shadow.citation_contract_version == 1, "影子档不得声称 V2 契约"
        assert _row_snapshot(result_off) == _row_snapshot(result_shadow)
        detail = result_shadow.detail or {}
        assert "citation_contract_version" not in (detail.get("judge") or {})
    finally:
        db.close()


def _row_snapshot(row: ReviewResult) -> str:
    return json.dumps(
        {
            "result": row.result,
            "source": row.source,
            "status": row.status,
            "severity": row.severity,
            "deviation": row.deviation,
            "issue_desc": row.issue_desc,
            "detail": row.detail,
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )


# ============================================================================
# d. 验证门③：checks 用**证据行**重算（canonical 优先 / 显式选取 / 不采信模型）
# ============================================================================


def test_d1_canonical_value_wins_and_is_recorded(world) -> None:
    """active ``CanonicalFact(present)`` 优先；``source``/``canonical_fact_id`` 写进 checks。"""

    db = session_for(world.tenant_a)
    try:
        case = build_case(db, world, file_name="canonical优先.pdf")
        canonical = make_canonical(
            db, case.document, field_key="价税合计", selected=case.candidate,
            normalized_value={"amount": 9999.0, "currency": "USD"},
        )
        db.commit()
        evidence = load_evidence(db, world, [case])
        value, err, meta = review_evidence.resolve_operand_v2(
            evidence, {"cite": "价税合计"}
        )
        assert err is None and value == {"amount": 9999.0, "currency": "USD"}
        assert meta["source"] == "canonical" and meta["canonical_fact_id"] == str(canonical.id)
        # 用 5000 做门槛：只有取 canonical 值（9999）才会得到 True
        outcome = review_evidence.evaluate_check_v2(
            evidence, {"op": "gt", "left": {"cite": "价税合计"}, "right": 5000, "ok": True}
        )
        assert outcome["ok"] is True, outcome
        assert outcome["left_meta"]["source"] == "canonical"
        # 走完整判定：checks 落进 detail，带来源
        verdict = {
            "intent_id": INTENT_0016, "rule_id": "R0016", "verdict": "pass",
            "condition_met": True, "reason": "canonical 取值 9999 美元。", "confidence": 0.95,
            "checks": [{"op": "gt", "left": {"cite": "价税合计"}, "right": 5000, "ok": True}],
            "citations": [{"fact_id": str(case.candidate.id)}],
        }
        report, result, _ = run_judge(db, world, case, mode="on", verdict=verdict)
        assert report.verified == 1, report.as_dict()
        checks = (result.detail or {})["judge"]["checks"]
        assert checks[0]["source"] == "canonical"
        assert checks[0]["canonical_fact_id"] == str(canonical.id)
    finally:
        db.close()


def test_d2_absent_or_conflicting_canonical_requires_explicit_selection(world) -> None:
    """``absent`` ⇒ ``operand_status_not_present``；``conflicting`` ⇒ ``operand_conflicting``。

    E5.3 **不判 absent**（"票面没有"属 E5.4）：这里只如实成码 + 要求显式选取。
    """

    db = session_for(world.tenant_a)
    try:
        absent = build_case(db, world, file_name="canonical缺席.pdf")
        conflicting = build_case(db, world, file_name="canonical冲突.pdf")
        make_canonical(db, absent.document, field_key="价税合计", status="absent", selected=None)
        make_canonical(
            db, conflicting.document, field_key="价税合计", status="conflicting", selected=None
        )
        db.commit()
        evidence = load_evidence(db, world, [absent, conflicting])
        value, err, _meta = review_evidence.resolve_operand_v2(evidence, {"cite": "价税合计"})
        assert value is None and err.startswith("operand_status_not_present"), err
        value2, err2, _meta2 = review_evidence.resolve_operand_v2(
            evidence, {"cite": "价税合计", "doc_id": str(conflicting.document.id)}
        )
        assert value2 is None and err2.startswith("operand_conflicting"), err2
        # 显式给 fact_id 仍然可以取值（模型"显式选取"是允许的）
        value3, err3, meta3 = review_evidence.resolve_operand_v2(
            evidence, {"fact_id": str(conflicting.candidate.id)}
        )
        assert err3 is None and value3 == {"amount": 1234.5, "currency": "USD"}
        assert meta3["fact_id"] == str(conflicting.candidate.id)
    finally:
        db.close()


def test_d3_recompute_mismatch_and_model_normalized_ignored(world) -> None:
    """模型 ``ok=true`` 但 DB 算出 false ⇒ ``check_recompute_mismatch``；模型自报的 normalized 不参与计算。"""

    db = session_for(world.tenant_a)
    try:
        case = build_case(db, world, file_name="重算.pdf")
        db.commit()
        evidence = load_evidence(db, world, [case])
        fact_id = str(case.candidate.id)
        wrong = review_evidence.evaluate_check_v2(
            evidence,
            {"op": "gt", "left": {"fact_id": fact_id}, "right": 999999, "ok": True},
        )
        assert wrong["ok"] is False and wrong["reason"] == "check_recompute_mismatch", wrong
        # 模型在 check 里塞了"自己算出来的值"：忽略（按 DB 值算 ⇒ 通过）
        lying = review_evidence.evaluate_check_v2(
            evidence,
            {
                "op": "gt",
                "left": {"fact_id": fact_id, "normalized": {"amount": 999999.0}, "value": 999999.0},
                "right": 1000,
                "ok": True,
            },
        )
        assert lying["ok"] is True, lying
        verdict = {
            "intent_id": INTENT_0016, "rule_id": "R0016", "verdict": "fail",
            "condition_met": True, "reason": "金额不足。", "confidence": 0.9,
            "checks": [{"op": "gt", "left": {"fact_id": fact_id}, "right": 999999, "ok": True}],
            "citations": [{"fact_id": fact_id}],
        }
        report, result, _ = run_judge(db, world, case, mode="on", verdict=verdict)
        assert report.verified == 0 and report.escalated == 1, report.as_dict()
        assert report.recompute_errors >= 1
        assert (result.detail or {}).get("manual_review_required") is True
        assert "check_recompute_mismatch" in str((result.detail or {}).get("judge_errors"))
    finally:
        db.close()


def test_d4_aggregate_and_multivalue_conflict(world) -> None:
    """多单聚合与 canonical 一致；同单据多值未声明聚合 ⇒ ``operand_conflicting``（要求显式选取）。"""

    db = session_for(world.tenant_a)
    try:
        first = build_case(db, world, file_name="发票A.pdf")
        second = build_case(db, world, file_name="发票B.pdf", raw="合计 USD 2,000.00")
        multi = build_case(db, world, file_name="同单多值.pdf")
        # 同一份单据上的第二个不同取值（多页多值并存的形态）
        make_candidate(
            db, multi.document, multi.revision, multi.run,
            field_key="价税合计", page_no=2, body="合计 USD 2,000.00",
            normalized_value={"amount": 2000.0, "currency": "USD"},
            fact_type="money", currency="USD", origin="vision_reread",
            source_span_ids=[], normalization={"converter": SPLIT_CONVERTER, "replayable": True},
        )
        db.commit()
        clean = load_evidence(db, world, [first, second])
        total, err, meta = review_evidence.resolve_operand_v2(
            clean, {"cite": "价税合计", "aggregate": "sum"}
        )
        assert err is None, err
        assert abs(float(total) - 3234.5) < 1e-6, total  # 1234.5 + 2000.0
        assert meta["source"] == "aggregate" and len(meta["fact_ids"]) == 2
        count, err2, _ = review_evidence.resolve_operand_v2(
            clean, {"cite": "价税合计", "aggregate": "count"}
        )
        assert err2 is None and count == 2
        # 同一份单据上多个**不同**取值 ⇒ ``operand_conflicting``（要求显式选取，Python 不猜）
        ambiguous = load_evidence(db, world, [multi])
        value, conflict, _meta = review_evidence.resolve_operand_v2(
            ambiguous, {"cite": "价税合计"}
        )
        assert value is None and conflict.startswith("operand_conflicting"), conflict
        picked, err3, meta3 = review_evidence.resolve_operand_v2(
            ambiguous, {"cite": "价税合计", "index": 1}
        )
        assert err3 is None and picked == {"amount": 2000.0, "currency": "USD"}, (picked, err3)
        assert meta3["fact_id"]
    finally:
        db.close()


def test_d5_absent_operator_forbidden_and_exists_never_derives_absence(world) -> None:
    """``absent`` 在 V2 **不判**；``exists`` 也不从"非 present/legacy"推"不存在"。"""

    db = session_for(world.tenant_a)
    try:
        truncated = build_case(db, world, file_name="截断-重算.pdf", status="truncated")
        db.commit()
        evidence = load_evidence(db, world, [truncated])
        forbidden = review_evidence.evaluate_check_v2(
            evidence, {"op": "absent", "left": {"cite": "价税合计"}, "ok": True}
        )
        assert forbidden["ok"] is False
        assert forbidden["reason"] == "check_op_absent_forbidden"
        exists = review_evidence.evaluate_check_v2(
            evidence, {"op": "exists", "left": {"cite": "价税合计"}, "ok": False}
        )
        assert exists["ok"] is False
        assert exists["reason"].startswith("operand_status_not_present"), exists
        # 完全没有该字段时，exists 才允许判"不存在"（与 V1 同口径）
        missing = review_evidence.evaluate_check_v2(
            evidence, {"op": "exists", "left": {"cite": "根本不存在的字段"}, "ok": False}
        )
        assert missing["ok"] is True and missing["computed"] is False, missing
    finally:
        db.close()


def test_d6_pure_scalar_check_is_untrustworthy(world) -> None:
    """门③是**结构性**的：纯标量 check（一条证据行都没读）一律拒收。"""

    db = session_for(world.tenant_a)
    try:
        case = build_case(db, world, file_name="d6.pdf")
        db.commit()
        evidence = load_evidence(db, world, [case])
        fact_id = str(case.candidate.id)
        # ① 左侧纯标量（审查者的反证）⇒ 直接拒收
        scalar = review_evidence.evaluate_check_v2(
            evidence, {"op": "gt", "left": 999999, "right": 1, "ok": True}
        )
        assert scalar["ok"] is False
        assert scalar["reason"] == review_evidence.CHECK_LEFT_NOT_EVIDENCE, scalar
        # ② 两侧都"形状像证据"但**一个证据行都没读到**（date_diff 的两个端点都是字面量）⇒ 拒收
        hollow = review_evidence.evaluate_check_v2(
            evidence,
            {
                "op": "gt",
                "left": {"date_diff": {"from": "2026-01-01", "to": "2026-02-01"}},
                "right": 1,
                "ok": True,
            },
        )
        assert hollow["ok"] is False
        assert hollow["reason"] == review_evidence.CHECK_NOT_EVIDENCE_BACKED, hollow
        # ③ 走验证门：合法引用 + 纯标量 check ⇒ 整条判定不可信（不能靠引用把 check 洗白）
        verdict = v2_verdict(
            fact_id,
            checks=[{"op": "gt", "left": 999999, "right": 1, "ok": True}],
        )
        verification = judge.verify_verdict_v2(evidence, {"rule_id": "R0016"}, verdict)
        assert verification.ok is False
        assert any(
            error.endswith(review_evidence.CHECK_LEFT_NOT_EVIDENCE)
            for error in verification.errors
        ), verification.errors
        # ④ 门槛字面量在**右侧**仍然合法（这是 V2 提示词明确要求的写法）
        good = v2_verdict(fact_id)
        assert judge.verify_verdict_v2(evidence, {"rule_id": "R0016"}, good).ok is True
        # ⑤ 闭集自证
        for code in review_evidence.CHECK_REJECT_CODES:
            assert _SNAKE_RE.match(code), code
    finally:
        db.close()


def test_d7_canonical_matching_uses_field_equivalence_and_slot_scope(world) -> None:
    """门③的 canonical 面：字段名等价（单位/括号）要取到；页级裁决**可见**（不静默回落）。"""

    db = session_for(world.tenant_a)
    try:
        # ① canonical 的字段名带单位后缀，规则侧 cite 不带 ⇒ 仍必须取到 canonical
        suffixed = build_case(db, world, file_name="d7a.pdf", field_key="价税合计（元）")
        canonical = make_canonical(
            db, suffixed.document, field_key="价税合计（元）", selected=suffixed.candidate,
            normalized_value={"amount": 7777.0, "currency": "USD"},
        )
        # ② 页级裁决（slot 带 page:N）：操作数没有声明页 ⇒ 显式报错，不静默回落候选
        page_scoped = build_case(db, world, file_name="d7b.pdf")
        make_canonical(
            db, page_scoped.document, field_key="价税合计",
            slot_key="价税合计@page:1", selected=page_scoped.candidate,
            normalized_value={"amount": 6666.0, "currency": "USD"},
        )
        # ③ 页级裁决 + 事实正好在该页 ⇒ 引用门按作用域精确匹配（可见、可归属）
        db.commit()
        evidence = load_evidence(db, world, [suffixed, page_scoped])
        value, err, meta = review_evidence.resolve_operand_v2(
            evidence, {"cite": "价税合计", "doc_id": str(suffixed.document.id)}
        )
        assert err is None, err
        assert value == {"amount": 7777.0, "currency": "USD"}, value
        assert meta["source"] == "canonical" and meta["canonical_fact_id"] == str(canonical.id)
        scoped_value, scoped_err, _meta = review_evidence.resolve_operand_v2(
            evidence, {"cite": "价税合计", "doc_id": str(page_scoped.document.id)}
        )
        assert scoped_value is None
        assert scoped_err.startswith("operand_canonical_scope_ambiguous"), scoped_err
        # ④ 引用门：页级裁决落在该事实的页上 ⇒ 精确匹配，canonical_fact_id 写进引用
        citation = citation_of(evidence, page_scoped)
        assert citation["canonical_fact_id"] == str(
            evidence.canonicals[f"{page_scoped.document.id}@价税合计@page:1"].id
        )
        assert review_evidence.resolve_citation_v2(evidence, citation)["ok"] is True
        # ⑤ 反向：页级裁决选的是**别人** ⇒ 拒收（不因为"作用域对得上"就放过）
        other = build_case(db, world, file_name="d7c.pdf", page_no=1)
        make_canonical(
            db, other.document, field_key="价税合计", slot_key="价税合计@page:1",
            selected=None, status="conflicting",
        )
        db.commit()
        evidence2 = load_evidence(db, world, [other])
        rejected = review_evidence.resolve_citation_v2(evidence2, citation_of(evidence2, other))
        assert rejected["reason"] == "not_selected_by_canonical", rejected
        # ⑥ 等价字段的 canonical 也参与引用门（后缀差异不得让裁决"看不见"）
        assert review_evidence._parse_slot_key("价税合计@page:2:sheet:S1") == ("价税合计", 2, "S1")
        assert review_evidence._field_names_equivalent("价税合计（元）", "价税合计") is True
        assert review_evidence._field_names_equivalent("价税合计", "价税合计小写") is False
    finally:
        db.close()


# ============================================================================
# V2 端到端判定（真库 + 假 LLM）
# ============================================================================


def run_judge(db, world, case, *, mode, verdict, prelim=None, contract_id=None):
    """跑一遍 ``run_unified_judgement``（假 LLM），返回 ``(report, result, fake)``。"""

    fake = _FakeLLM({"results": [verdict]})
    original = judge.get_llm_client
    try:
        judge.get_llm_client = lambda: fake  # type: ignore[assignment]
        result = prelim if prelim is not None else prelim_unverifiable()
        results = [result]
        report = judge.run_unified_judgement(
            db,
            world.tenant_a,
            [case.document],
            [rule_0016()],
            results,
            graph_data=GRAPH_0016,
            contract=SimpleNamespace(id=world.contract_a if contract_id is None else contract_id),
            flags_snapshot=flags_for(mode),
        )
    finally:
        judge.get_llm_client = original  # type: ignore[assignment]
    return report, result, fake


def v2_verdict(fact_id, *, verdict="pass", checks=None, citations=None, confidence=0.95):
    return {
        "intent_id": INTENT_0016,
        "rule_id": "R0016",
        "verdict": verdict,
        "condition_met": True,
        "reason": "价税合计 1234.5 美元，引用与重算一致。",
        "confidence": confidence,
        "checks": checks
        if checks is not None
        else [{"op": "gt", "left": {"fact_id": fact_id}, "right": 1000, "ok": True}],
        "citations": citations if citations is not None else [{"fact_id": fact_id}],
    }


def test_e1_full_v2_path_with_resolve_citation_disabled(world) -> None:
    """⑧⑥ 门④契约面：把 ``resolve_citation`` patch 成 raise，**V2 全链路仍然全绿**。"""

    db = session_for(world.tenant_a)
    try:
        case = build_case(db, world, file_name="e1.pdf")
        db.commit()

        def _boom(*args, **kwargs):  # pragma: no cover - 被调用即失败
            raise AssertionError("V2 路径调用了 resolve_citation（字段名消解）")

        original_evidence = review_evidence.resolve_citation
        original_judge = judge.resolve_citation
        review_evidence.resolve_citation = _boom  # type: ignore[assignment]
        judge.resolve_citation = _boom  # type: ignore[assignment]
        try:
            report, result, fake = run_judge(
                db, world, case, mode="on",
                verdict=v2_verdict(str(case.candidate.id)),
            )
        finally:
            review_evidence.resolve_citation = original_evidence  # type: ignore[assignment]
            judge.resolve_citation = original_judge  # type: ignore[assignment]
        assert report.v2_mode == "on" and report.verified == 1, report.as_dict()
        assert report.citation_contract_version == 2
        detail = result.detail or {}
        cited = detail["judge"]["citations"][0]
        assert set(cited) == set(review_evidence.CITATION_KEYS)
        assert cited["fact_id"] == str(case.candidate.id)
        assert cited["page"] == 1 and cited["evidence_grade"] == "verbatim"
        assert set(detail["judge"]["citation_resolution"][0]) <= set(
            review_evidence.CITATION_RESOLUTION_KEYS
        )
        assert "resolved_via" not in detail["judge"]["citation_resolution"][0]
        # 提示词确实换成了 V2 键（off 档字节不变的证明在 f 段）
        system_prompt = fake.calls[0]["messages"][0]["content"]
        assert "fact_id" in system_prompt and "span_ids" in system_prompt
        assert "payload_mismatch" in system_prompt
    finally:
        db.close()


def test_e2_rejection_flow_retries_then_escalates(world) -> None:
    """引用被拒 ⇒ 带原因重试 → 仍不过 ⇒ 交人工（失败语义＝拒收 citation，不写 Finding）。"""

    db = session_for(world.tenant_a)
    try:
        case = build_case(db, world, file_name="e2.pdf")
        db.commit()
        ghost = v2_verdict(str(uuid.uuid4()))
        fake = _FakeLLM([{"results": [ghost]}])
        original = judge.get_llm_client
        try:
            judge.get_llm_client = lambda: fake  # type: ignore[assignment]
            result = prelim_unverifiable()
            report = judge.run_unified_judgement(
                db, world.tenant_a, [case.document], [rule_0016()], [result],
                graph_data=GRAPH_0016,
                contract=SimpleNamespace(id=world.contract_a),
                flags_snapshot=flags_for("on"),
            )
        finally:
            judge.get_llm_client = original  # type: ignore[assignment]
        assert len(fake.calls) == judge.JUDGE_MAX_RETRIES + 1
        assert report.verified == 0 and report.escalated == 1, report.as_dict()
        assert report.citation_errors >= 1
        assert (result.detail or {}).get("manual_review_required") is True
        assert "fact_not_found" in str((result.detail or {}).get("judge_errors"))
        rejected = (result.detail or {}).get("judge_rejected") or {}
        assert rejected.get("citations") == [{"fact_id": ghost["citations"][0]["fact_id"]}]
    finally:
        db.close()


def test_e3_fail_requires_at_least_one_verbatim_citation(world) -> None:
    """``fail`` 必须至少一条 ``verbatim`` 引用（只有"记下来的字段值"不足以支撑"不符合"）。"""

    db = session_for(world.tenant_a)
    try:
        field_only = build_case(
            db, world, file_name="e3.pdf", with_span=False, bbox=None,
            field_key="所属公司", raw="所属公司：深圳市远航进出口有限公司",
            fact_type="text", currency=None,
        )
        db.commit()
        evidence = load_evidence(db, world, [field_only])
        verdict = v2_verdict(
            str(field_only.candidate.id),
            verdict="fail",
            checks=[{"op": "eq", "left": {"fact_id": str(field_only.candidate.id)},
                     "right": "别的公司", "ok": False}],
        )
        verification = judge.verify_verdict_v2(evidence, {"rule_id": "R0016"}, verdict)
        assert verification.ok is False
        assert "fail_without_verbatim_citation" in verification.errors, verification.errors
        # 有 verbatim 引用 + 一条失败 check ⇒ 通过
        good = build_case(db, world, file_name="e3b.pdf")
        db.commit()
        evidence2 = load_evidence(db, world, [good])
        verdict2 = v2_verdict(
            str(good.candidate.id),
            verdict="fail",
            checks=[{"op": "gt", "left": {"fact_id": str(good.candidate.id)},
                     "right": 999999, "ok": False}],
        )
        verification2 = judge.verify_verdict_v2(evidence2, {"rule_id": "R0016"}, verdict2)
        assert verification2.ok is True, verification2.errors
        assert verification2.citations[0]["evidence_grade"] == "verbatim"
    finally:
        db.close()


def test_e4_citation_truncation_is_not_silent(world) -> None:
    """超 ``MAX_CITATIONS_PER_VERDICT`` ⇒ 丢 grade 最低者并**记账**；被砍条的拒收原因**不丢**。"""

    db = session_for(world.tenant_a)
    try:
        case = build_case(db, world, file_name="e4.pdf")
        db.commit()
        evidence = load_evidence(db, world, [case])
        limit = review_evidence.MAX_CITATIONS_PER_VERDICT
        fact_id = str(case.candidate.id)
        checks = [{"op": "gt", "left": {"fact_id": fact_id}, "right": 1000, "ok": True}]

        # ① 21 条合法引用 ⇒ 截断 1 条、被砍条无错
        ok_verdict = v2_verdict(
            fact_id, checks=checks, citations=[{"fact_id": fact_id} for _ in range(limit + 1)]
        )
        ok_result = judge.verify_verdict_v2(evidence, {"rule_id": "R0016"}, ok_verdict)
        assert ok_result.ok is True, ok_result.errors
        assert ok_result.truncated == 1 and ok_result.truncated_invalid == 0
        assert len(ok_result.citations) == limit

        # ② 20 条合法 + 1 条伪造 ⇒ 伪造条的拒收原因**必须**留下（先收集错误再截断）
        bad_verdict = v2_verdict(
            fact_id,
            checks=checks,
            citations=[{"fact_id": fact_id} for _ in range(limit)]
            + [{"fact_id": str(uuid.uuid4())}],
        )
        bad_result = judge.verify_verdict_v2(evidence, {"rule_id": "R0016"}, bad_verdict)
        assert bad_result.ok is False
        assert "citation_invalid:fact_not_found" in bad_result.errors, bad_result.errors
        assert bad_result.truncated == 1 and bad_result.truncated_invalid == 1
        assert len(bad_result.citations) == limit

        # ③ 走完整判定：每**次**验证都记账（含被拒收后重试的那几次），坏条数同样留痕
        report, _result, _fake = run_judge(db, world, case, mode="on", verdict=bad_verdict)
        attempts = judge.JUDGE_MAX_RETRIES + 1
        assert report.citations_truncated == attempts, report.as_dict()
        assert report.citations_truncated_invalid == attempts, report.as_dict()
        assert report.retried == judge.JUDGE_MAX_RETRIES
        assert report.verified == 0 and report.citation_errors >= 1
        assert report.as_dict()["citations_truncated_invalid"] == attempts
    finally:
        db.close()


#: V2 入口（``off`` 档**一个都不许被调用**；patch 成 raise 后 off 仍逐字节相同）
V2_ENTRANCES = (
    "build_evidence_bundle_v2",
    "bundle_payload_v2",
    "load_case_evidence",
    "project_citation",
    "resolve_citation_v2",
    "resolve_operand_v2",
    "evaluate_check_v2",
    "recall_facts_v2",
    "replay_of_fact",
)


def _assert_off_snapshot(snapshot: dict) -> None:
    reference = json.loads(OFF_REFERENCE_PATH.read_text(encoding="utf-8"))
    for key, expected in reference.items():
        if key.startswith("_") or key == "summary":
            continue
        assert snapshot[key] == expected, f"{key} 与冻结参考不一致"
    # E5.3 新增的 4 个 summary 键：off 档必须是"什么都没发生"的取值
    assert set(reference["summary"]) <= set(snapshot["summary"])
    for key, value in reference["summary"].items():
        assert snapshot["summary"][key] == value, key
    assert snapshot["summary"]["v2_mode"] == "off"
    assert snapshot["summary"]["v2_shadow"] == {}
    assert snapshot["summary"]["citations_truncated"] == 0
    assert snapshot["summary"]["citations_truncated_invalid"] == 0
    assert snapshot["summary"]["citation_contract_version"] == 1
    assert set(snapshot) == set(reference) - {"_note"}


def test_f1_off_path_is_byte_identical_to_frozen_reference() -> None:
    """① 冻结 reference：bundle/payload/提示词 sha256 + detail/judge 键集 + 结果行逐字节相同。"""

    _assert_off_snapshot(off_path_snapshot())


def test_f2_off_path_survives_all_v2_entrances_raising() -> None:
    """② 把 V2 入口全 patch 成 raise：``off`` 档仍逐字节相同（V2 根本没被走到）。"""

    patched = 0
    originals: list[tuple[Any, str, Any]] = []
    for module in (review_evidence, judge, evidence_retriever):
        for name in V2_ENTRANCES + ("verify_verdict_v2",):
            if not hasattr(module, name):
                continue
            originals.append((module, name, getattr(module, name)))

            def _boom(*args, __name=name, **kwargs):  # pragma: no cover - 被调用即失败
                raise AssertionError(f"off 档调用了 V2 入口: {__name}")

            setattr(module, name, _boom)
            patched += 1
    # 反向自查：patch 真的生效了（否则"全绿"毫无意义）
    assert patched >= 6, patched
    try:
        for module, name, _original in originals:
            with pytest.raises(AssertionError):
                getattr(module, name)()
        _assert_off_snapshot(off_path_snapshot())
    finally:
        for module, name, original in originals:
            setattr(module, name, original)


def test_f3_off_sql_never_touches_evidence_tables(world) -> None:
    """③ SQL 监听：``off`` 档**不出现**证据表名；V2 档**必须**出现（监听器有牙）。"""

    db = session_for(world.tenant_a)
    try:
        case = build_case(
            db, world, file_name="f3.pdf", legacy_fields={"价税合计": 1234.5}
        )
        db.commit()
        v1_verdict = {
            "intent_id": INTENT_0016,
            "rule_id": "R0016",
            "verdict": "pass",
            "condition_met": True,
            "reason": "价税合计 1234.5 美元。",
            "confidence": 0.95,
            "checks": [{"op": "gt", "left": {"cite": "价税合计"}, "right": 1000, "ok": True}],
            "citations": [{"doc": "f3.pdf", "key": "价税合计", "value": 1234.5}],
        }
        _off_report, off_statements = _run_with_sql_capture(db, world, case, "off", v1_verdict)
        _v2_report, v2_statements = _run_with_sql_capture(
            db, world, case, "on", v2_verdict(str(case.candidate.id))
        )
        pattern = re.compile(r"\b(" + "|".join(ev.EVIDENCE_TABLES) + r")\b")
        offenders = sorted(
            {match.group(1) for statement in off_statements for match in pattern.finditer(statement)}
        )
        assert offenders == [], offenders
        touched = {
            match.group(1) for statement in v2_statements for match in pattern.finditer(statement)
        }
        assert touched, "V2 档必须真的读到证据表（否则监听器没牙）"
        assert "fact_candidates" in touched
    finally:
        db.close()


def _run_with_sql_capture(db, world, case, mode, verdict):
    statements: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        report, _result, _fake = run_judge(db, world, case, mode=mode, verdict=verdict)
    finally:
        event.remove(engine, "before_cursor_execute", _capture)
    return report, statements


def test_f5_revision_lookup_is_batched(world) -> None:
    """修 6：当前修订**一次批量**取全（不再逐文档 N+1）。"""

    db = session_for(world.tenant_a)
    try:
        cases = [
            build_case(db, world, file_name=f"f5-{index}.pdf") for index in range(3)
        ]
        db.commit()
        statements: list[str] = []

        def _capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(engine, "before_cursor_execute", _capture)
        try:
            evidence = load_evidence(db, world, cases)
        finally:
            event.remove(engine, "before_cursor_execute", _capture)
        revision_queries = [s for s in statements if "document_revisions" in s]
        assert len(revision_queries) == 1, revision_queries
        assert len(evidence.revisions) == 3
        assert set(evidence.scope.revision_ids.values()) == {
            str(case.revision.id) for case in cases
        }
    finally:
        db.close()


def test_f4_v1_audit_chain_ast_is_frozen() -> None:
    """④ 冻结 V1 六个函数的 AST 哈希（本 Task 一个字节都没改）。"""

    tree = ast.parse(
        (Path(_BACKEND_DIR) / "app" / "services" / "review_evidence.py").read_text(
            encoding="utf-8"
        )
    )
    seen: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in V1_AST_SHA256:
            seen[node.name] = hashlib.sha256(
                ast.dump(node, annotate_fields=True, include_attributes=False).encode()
            ).hexdigest()
    assert set(seen) == set(V1_AST_SHA256), sorted(seen)
    for name, digest in V1_AST_SHA256.items():
        assert seen[name] == digest, f"{name} 的 AST 变了（V1 审计链必须冻结）"
    assert set(review_evidence.V1_FROZEN_FUNCTIONS) == set(V1_AST_SHA256)


# ============================================================================
# e/g. 门④的 AST 面与留痕面 / 报告指标 / 冻结断言 / 黄金形态
# ============================================================================


#: 字段名派生（taint）来源：归一/去单位限定的调用 + ``field_key`` 的读写
_TAINT_CALLS = ("normalize_field_name", "strip_unit_qualifier")
_TAINT_KEYS = ("field_key",)


def _is_field_name_derived(expr: ast.AST, tainted: set[str]) -> bool:
    """表达式是否**派生自字段名**（含**局部别名**形态：``_t = normalize_field_name(a)``）。

    只看"字面形态"会漏掉别名——而仓库自己的 ``recall_facts_v2`` 正是别名形态。
    """

    if isinstance(expr, ast.Call):
        func = expr.func
        name = (
            func.id
            if isinstance(func, ast.Name)
            else (func.attr if isinstance(func, ast.Attribute) else "")
        )
        if name in _TAINT_CALLS:
            return True
        if (
            name == "get"
            and expr.args
            and isinstance(expr.args[0], ast.Constant)
            and expr.args[0].value in _TAINT_KEYS
        ):
            return True
        return any(_is_field_name_derived(arg, tainted) for arg in expr.args) or any(
            keyword.value is not None and _is_field_name_derived(keyword.value, tainted)
            for keyword in expr.keywords
        )
    if isinstance(expr, ast.Attribute):
        return expr.attr in _TAINT_KEYS or _is_field_name_derived(expr.value, tainted)
    if isinstance(expr, ast.Subscript):
        if isinstance(expr.slice, ast.Constant) and expr.slice.value in _TAINT_KEYS:
            return True
        return _is_field_name_derived(expr.value, tainted)
    if isinstance(expr, ast.Name):
        return expr.id in tainted
    if isinstance(expr, ast.JoinedStr):
        return any(
            _is_field_name_derived(value.value, tainted)
            for value in expr.values
            if isinstance(value, ast.FormattedValue)
        )
    if isinstance(expr, ast.BinOp):
        return _is_field_name_derived(expr.left, tainted) or _is_field_name_derived(
            expr.right, tainted
        )
    if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
        return any(_is_field_name_derived(item, tainted) for item in expr.elts)
    return False


def _containment_functions(source: str) -> set[str]:
    """含"派生自字段名的 **包含比较**（``in``/``not in``）"的函数名（数据流口径）。

    函数内先做**赋值溯源**（``_t = normalize_field_name(x)`` ⇒ ``_t`` 带污点，定点迭代到收敛），
    再找任一操作数带污点的 ``In``/``NotIn`` 比较。字面形态与别名形态一视同仁。
    """

    tree = ast.parse(source)
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        tainted: set[str] = set()
        changed = True
        while changed:  # 定点迭代（赋值可能出现在使用之后）
            changed = False
            for inner in ast.walk(node):
                targets: list[str] = []
                value: ast.AST | None = None
                if isinstance(inner, ast.Assign):
                    targets = [t.id for t in inner.targets if isinstance(t, ast.Name)]
                    value = inner.value
                elif isinstance(inner, ast.AnnAssign) and isinstance(inner.target, ast.Name):
                    targets = [inner.target.id]
                    value = inner.value
                elif isinstance(inner, ast.For) and isinstance(inner.target, ast.Name):
                    targets = [inner.target.id]
                    value = inner.iter
                if value is None or not targets:
                    continue
                if _is_field_name_derived(value, tainted):
                    for name in targets:
                        if name not in tainted:
                            tainted.add(name)
                            changed = True
        for inner in ast.walk(node):
            if not isinstance(inner, ast.Compare):
                continue
            if not any(isinstance(op, (ast.In, ast.NotIn)) for op in inner.ops):
                continue
            operands = [inner.left, *inner.comparators]
            if any(_is_field_name_derived(operand, tainted) for operand in operands):
                found.add(node.name)
                break
    return found


def test_e5_containment_matching_is_confined_to_recall() -> None:
    """⑧⑥ 门④ AST 面（数据流）：包含比较**只允许**出现在召回函数；两种注入都必须变红。"""

    path = Path(_BACKEND_DIR) / "app" / "services" / "review_evidence.py"
    source = path.read_text(encoding="utf-8")
    found = _containment_functions(source)
    # 正向对照①：旧链路的污染点（直接形态）
    assert "resolve_citation" in found, "守卫看不见旧链路的包含匹配 ⇒ 形同虚设"
    # 正向对照②：**别名形态**（仓库自己的召回函数就是这么写的）
    assert "recall_facts_v2" in found, "守卫看不见别名形态 ⇒ 与审查者的反证一致地失效"
    assert found <= set(review_evidence.RECALL_ALLOWED_FUNCTIONS), sorted(
        found - set(review_evidence.RECALL_ALLOWED_FUNCTIONS)
    )
    # V2 判定面（引用/校验/重算/字段名等价）一个都不许有
    v2_scan = (
        set(review_evidence.V2_VERDICT_FUNCTIONS)
        | set(review_evidence.V2_BUNDLE_FUNCTIONS)
        | {
            "_v2_field_facts", "_v2_cite_values", "_v2_aggregate", "_v2_fact_value",
            "_v2_fact_operand", "_v2_canonical_error", "_verify_citation_spans",
            "_citation_body_v2", "_project_fact_v2", "_spans_of_fact", "_page_of_fact",
            "_bbox_of_spans", "_evidence_grade", "_same_payload", "_operand_scalar",
            "_field_names_equivalent", "_parse_slot_key", "_canonical_rows_for",
            "_canonical_for_fact", "_canonical_for_cite", "_slot_matches_fact",
            "_load_documents_scope", "_current_revisions", "replay_of_fact",
        }
    )
    # 召回函数在允许清单里（``recall_facts_v2`` 本身就在 V2_VERDICT_FUNCTIONS 元组里，
    # 因为它是"V2 判定面的召回入口"）⇒ 越界判定要把它排除
    offenders = (found & v2_scan) - set(review_evidence.RECALL_ALLOWED_FUNCTIONS)
    assert offenders == set(), sorted(offenders)
    assert "recall_facts_v2" in review_evidence.RECALL_ALLOWED_FUNCTIONS
    # **注入探针反证（两种形态都要变红）**：
    needle = "def resolve_citation_v2(evidence: CaseEvidence, citation: Any) -> dict:\n"
    assert needle in source
    probes = {
        "直接形态": '    if normalize_field_name("a") in normalize_field_name("ab"):\n'
        '        return {"ok": False, "reason": "probe"}\n',
        "别名形态": '    _probe = normalize_field_name("a")\n'
        '    if _probe in normalize_field_name("ab"):\n'
        '        return {"ok": False, "reason": "probe"}\n',
        "别名比较双方": '    _left = normalize_field_name("a")\n'
        '    _right = normalize_field_name("ab")\n'
        '    if _left in _right:\n'
        '        return {"ok": False, "reason": "probe"}\n',
    }
    for label, injection in probes.items():
        injected = source.replace(needle, needle + injection, 1)
        assert injected != source
        offenders = _containment_functions(injected) - set(
            review_evidence.RECALL_ALLOWED_FUNCTIONS
        )
        assert offenders == {"resolve_citation_v2"}, (label, sorted(offenders))
    # 字段名等价助手同样在扫描面内：别名注入必须变红
    needle2 = "def _v2_field_facts(evidence: CaseEvidence, cite: str) -> list[Any]:\n"
    assert needle2 in source
    injected2 = source.replace(
        needle2,
        needle2
        + '    _k = normalize_field_name("a")\n'
        + '    if _k in normalize_field_name("ab"):\n'
        + "        return []\n",
        1,
    )
    assert "resolve_citation_v2" not in (
        _containment_functions(injected2) - set(review_evidence.RECALL_ALLOWED_FUNCTIONS)
    )
    assert "_v2_field_facts" in (
        _containment_functions(injected2) - set(review_evidence.RECALL_ALLOWED_FUNCTIONS)
    )


def _function_names_with_token(
    path: Path, tokens: tuple[str, ...], *, attribute_tokens: tuple[str, ...] = ()
) -> set[str]:
    """函数名集合：函数体内出现这些标识符/属性/**字符串常量**（docstring 除外）。"""

    tree = ast.parse(path.read_text(encoding="utf-8"))
    skip_docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    skip_docstrings.add(id(body[0].value))
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for inner in ast.walk(node):
            hit = None
            if isinstance(inner, ast.Attribute):
                hit = inner.attr
            elif isinstance(inner, ast.Name):
                hit = inner.id
            elif isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                if id(inner) not in skip_docstrings:
                    hit = inner.value
            if not hit:
                continue
            if any(token in hit for token in tokens) or (
                isinstance(inner, ast.Attribute) and hit in attribute_tokens
            ):
                found.add(node.name)
                break
    return found


def test_e6_legacy_columns_confined_to_declared_v1_functions() -> None:
    """⑧ 旧列名只出现在声明的 V1 函数里；**V2 函数零命中**（含 ``has_stamp`` 属性形态）。"""

    path = Path(_BACKEND_DIR) / "app" / "services" / "review_evidence.py"
    tokens = ev.LEGACY_PROJECTION_FORBIDDEN_NAMES  # extracted_fields / ocr_text / ocr_layout / ocr_confidence
    assert tokens == ("extracted_fields", "ocr_text", "ocr_layout", "ocr_confidence")
    found = _function_names_with_token(path, tokens, attribute_tokens=("has_stamp",))
    # ``_BundleDoc.__init__`` 是 V1 的表达式求值 shim（它把包内字段挂成 extracted_fields）
    allowed = {"_doc_facts", "build_evidence_bundle", "_layout_lines", "__init__"}
    assert found == allowed, sorted(found - allowed) + sorted(allowed - found)
    v2_names = (
        set(review_evidence.V2_BUNDLE_FUNCTIONS)
        | set(review_evidence.V2_VERDICT_FUNCTIONS)
        | {"replay_of_fact", "_load_documents_scope", "_same_payload", "_project_fact_v2",
           "_page_of_fact", "_bbox_of_spans", "_evidence_grade", "_spans_of_fact",
           "_v2_fact_value", "_v2_fact_operand", "_v2_cite_values", "_v2_aggregate",
           "_v2_field_facts", "_v2_canonical_error", "_verify_citation_spans",
           "_operand_scalar"}
    )
    assert v2_names & found == set(), sorted(v2_names & found)


def test_e7_v2_rejects_check_absent_and_has_no_canonical_writes() -> None:
    """R6 零 ``CanonicalFact`` 写：V2 模块没有构造调用；``absent`` 不判不写。"""

    path = Path(_BACKEND_DIR) / "app" / "services" / "review_evidence.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    v2_names = set(review_evidence.V2_BUNDLE_FUNCTIONS) | set(
        review_evidence.V2_VERDICT_FUNCTIONS
    ) | {
        "_load_documents_scope", "_v2_fact_value", "_v2_fact_operand", "_v2_cite_values",
        "_v2_aggregate", "_v2_field_facts", "_v2_canonical_error", "_verify_citation_spans",
        "replay_of_fact", "_citation_body_v2", "_project_fact_v2",
    }
    constructions: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if node.name not in v2_names:
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name):
                if inner.func.id == "CanonicalFact":
                    constructions.append(node.name)
    assert constructions == [], constructions
    assert "CanonicalFact" in path.read_text(encoding="utf-8")  # 只读索引里确实引用它
    assert review_evidence.CHECK_OP_FORBIDDEN_IN_V2 == "absent"


def test_e8_legacy_only_and_deterministic_fail_survive_rejection(world) -> None:
    """``legacy_projection`` **fail 不可成立**；V2 门拒收时**保留确定性 pass/fail** 并标复核。"""

    db = session_for(world.tenant_a)
    try:
        legacy = build_case(
            db, world, file_name="存量fail.pdf", origin="legacy_projection",
            converter="legacy_projection",
        )
        db.commit()
        evidence = load_evidence(db, world, [legacy])
        verdict = v2_verdict(
            str(legacy.candidate.id),
            verdict="fail",
            checks=[{"op": "gt", "left": {"cite": "价税合计"}, "right": 999999, "ok": False}],
        )
        verification = judge.verify_verdict_v2(evidence, {"rule_id": "R0016"}, verdict)
        assert verification.ok is False
        assert any("legacy_only" in error for error in verification.errors), verification.errors
        assert "fail_without_verbatim_citation" in verification.errors, verification.errors
        # 确定性结论（graph fail）在 LLM 验证失败时**不降级**：保留 fail + 标需人工复核
        prelim = prelim_unverifiable()
        prelim.result = "fail"
        prelim.source = "graph"
        ghost = v2_verdict(str(uuid.uuid4()))
        fake = _FakeLLM([{"results": [ghost]}])
        original = judge.get_llm_client
        try:
            judge.get_llm_client = lambda: fake  # type: ignore[assignment]
            report = judge.run_unified_judgement(
                db, world.tenant_a, [legacy.document], [rule_0016()], [prelim],
                graph_data=GRAPH_0016,
                contract=SimpleNamespace(id=world.contract_a),
                flags_snapshot=flags_for("on"),
            )
        finally:
            judge.get_llm_client = original  # type: ignore[assignment]
        assert report.escalated == 1 and report.verified == 0
        assert prelim.result == "fail", prelim.result
        assert (prelim.detail or {}).get("manual_review_required") is True
        assert (prelim.detail or {}).get("judge_challenged") is True
    finally:
        db.close()


def test_g5_v2_keeps_alias_sedimentation(world) -> None:
    """红线 2 的学习环在 V2 不断：引用里带的 ``rule_field`` 等价仍要沉淀成绑定数据。"""

    db = session_for(world.tenant_a)
    try:
        case = build_case(db, world, file_name="g5.pdf")
        db.commit()
        verdict = v2_verdict(str(case.candidate.id))
        verdict["citations"] = [
            {"fact_id": str(case.candidate.id), "rule_field": "报销金额"}
        ]
        report, result, _ = run_judge(db, world, case, mode="on", verdict=verdict)
        assert report.verified == 1, report.as_dict()
        # 引用元素照旧是闭集（rule_field 是模型唯一被采纳的"命名"键）
        cited = (result.detail or {})["judge"]["citations"][0]
        assert cited["rule_field"] == "报销金额"
        assert cited["field_key"] == "价税合计"
        assert report.bindings_recorded >= 1, report.as_dict()
        rows = db.execute(
            select(ev.FactCandidate.field_key).where(
                ev.FactCandidate.document_id == case.document.id
            )
        ).scalars().all()
        assert rows == ["价税合计"]
        from app.models import FieldBinding

        bindings = db.execute(select(FieldBinding)).scalars().all()
        assert any(
            str(row.rule_field) == "报销金额" and str(row.doc_key) == "价税合计"
            for row in bindings
        ), [(row.rule_field, row.doc_key) for row in bindings]
    finally:
        db.close()


def test_g1_report_metrics_and_v2_detail_contract(world) -> None:
    """报告指标键齐全；``citation_contract_version==2`` 在 ``detail["judge"]`` 里（无新顶层键）。"""

    reference = json.loads(OFF_REFERENCE_PATH.read_text(encoding="utf-8"))
    db = session_for(world.tenant_a)
    try:
        case = build_case(db, world, file_name="g1.pdf")
        db.commit()
        report, result, _ = run_judge(
            db, world, case, mode="on", verdict=v2_verdict(str(case.candidate.id))
        )
        metrics = report.as_dict()
        assert set(reference["summary"]) <= set(metrics)
        assert {
            "v2_mode",
            "v2_shadow",
            "citations_truncated",
            "citations_truncated_invalid",
            "citation_contract_version",
        } <= set(metrics)
        assert metrics["citation_contract_version"] == 2
        assert metrics["v2_mode"] == "on"
        detail = result.detail or {}
        # **不新增顶层 detail 键**（与 off 参考的键集完全相同）
        assert sorted(detail) == reference["detail_keys"]
        judge_detail = detail["judge"]
        assert judge_detail["citation_contract_version"] == 2
        assert "citations_truncated" not in judge_detail
        assert set(judge_detail) == set(reference["judge_keys"]) | {
            "citation_contract_version",
            "checks",
            "citations",
            "citation_resolution",
        }
    finally:
        db.close()


def test_g2_golden_citation_required_shape_is_satisfiable(world) -> None:
    """黄金 ``citation_required`` 形态可满足（本轮只取证形态，真模型端到端属 E5.5）。"""

    golden_dir = Path(_TEST_DIR) / "golden"
    if str(golden_dir) not in sys.path:
        sys.path.insert(0, str(golden_dir))
    import golden_schema as gs  # noqa: PLC0415

    manifest = gs.load_manifest()
    required = [
        case
        for case in manifest["cases"]
        if case["kind"] == "review" and "citation_required" in (case.get("tags") or [])
    ]
    assert required, "黄金集里必须有 citation_required 用例"
    db = session_for(world.tenant_a)
    try:
        # 用黄金集自己声明的 ``span_text_contains`` 造证据（形态对齐，不是硬编码字面量）
        expectations = [
            verdict.get("citation") or {}
            for golden_case in required
            for verdict in golden_case["expect"]["verdicts"]
            if verdict["verdict"] == "fail"
        ]
        assert expectations, "citation_required 用例必须有 fail 判定"
        span_text_required = str(expectations[0]["span_text_contains"]).strip()
        case_row = build_case(
            db, world, file_name="黄金形态.pdf", page_no=2, page_count=2,
            field_key="备注", raw=span_text_required, fact_type="text", currency=None,
        )
        db.commit()
        evidence = load_evidence(db, world, [case_row])
        citation = citation_of(evidence, case_row)
        fact_entry = next(
            fact
            for doc in evidence.bundle["docs"]
            for fact in doc["facts"]
            if fact["fact_id"] == str(case_row.candidate.id)
        )
        span_text = evidence.spans[citation["span_ids"][0]].text
        for golden_case in required:
            golden_expectations = [
                verdict.get("citation") or {}
                for verdict in golden_case["expect"]["verdicts"]
                if verdict["verdict"] == "fail"
            ]
            assert golden_expectations, golden_case["id"]
            for expectation in golden_expectations:
                assert isinstance(citation["page"], int) and citation["page"] >= expectation["page"]
                assert str(expectation["span_text_contains"]).strip() in span_text
                assert str(citation["raw"]).strip()
                assert fact_entry["status"] in gs.FACT_STATUSES
                if expectation.get("bbox"):
                    left, top, right, bottom = citation["bbox"]
                    assert left < right and top < bottom
        assert citation["page"] == 2 and citation["bbox"] == [10.0, 20.0, 110.0, 36.0]
        assert span_text_required in span_text
    finally:
        db.close()


def _evidence_row_counts(db) -> dict:
    from sqlalchemy import func, select as _select

    counts = {}
    for model in ev.EVIDENCE_MODELS:
        table = getattr(model, "__tablename__", None)
        if table is None:  # pragma: no cover - 词表与模型一一对应
            continue
        counts[table] = int(
            db.execute(_select(func.count()).select_from(model)).scalar() or 0
        )
    return counts


def test_g4_v2_run_writes_no_evidence_rows(world) -> None:
    """R6/Q8 运行期双证：一次完整 V2 判定**零证据写入**（``absent`` 永不写、canonical 只读）。"""

    db = session_for(world.tenant_a)
    try:
        case = build_case(db, world, file_name="g4.pdf")
        db.commit()
        before = _evidence_row_counts(db)
        verdict = v2_verdict(
            str(case.candidate.id),
            checks=[
                {"op": "gt", "left": {"fact_id": str(case.candidate.id)}, "right": 1000, "ok": True},
                {"op": "exists", "left": {"cite": "价税合计"}, "ok": True},
            ],
        )
        report, _result, _fake = run_judge(db, world, case, mode="on", verdict=verdict)
        assert report.verified == 1, report.as_dict()
        db.commit()
        after = _evidence_row_counts(db)
        assert after == before, {
            table: (before[table], after[table])
            for table in before
            if before[table] != after.get(table)
        }
        assert len(before) == FROZEN_EVIDENCE_TABLES
    finally:
        db.close()


def test_g3_frozen_contracts_untouched() -> None:
    """五个冻结断言 + 无新 ``mapped_column``（本 Task 零 schema 迁移）。"""

    from app.migrations.evidence_v2 import ALL_TRIGGER_SPECS, TRIGGER_SPECS
    from app.services.rule_compiler_stages import COMPILER_PROMPT_KEYS
    from app.services.settings_service import MODE_KEYS

    assert len(MODE_KEYS) == FROZEN_MODE_KEYS
    assert review_evidence.BUNDLE_MODE_KEY in MODE_KEYS
    assert len(ev.EVIDENCE_TABLES) == FROZEN_EVIDENCE_TABLES
    assert len(TRIGGER_SPECS) == 5
    assert len(ALL_TRIGGER_SPECS) == 6
    assert len(COMPILER_PROMPT_KEYS) == 12
    model_source = (Path(_BACKEND_DIR) / "app" / "models" / "evidence.py").read_text(
        encoding="utf-8"
    )
    assert len(re.findall(r"mapped_column\(", model_source)) == FROZEN_MAPPED_COLUMNS
    # 零新 mode 键：V2 复用既有键
    assert review_evidence.BUNDLE_MODE_KEY == "review.evidence_bundle_v2_mode"
    # 新提示词键（V2 专用；off 档不读它）
    from app.prompt_templates import PROMPT_META, PROMPT_TEMPLATES

    assert judge.JUDGE_SYSTEM_V2_KEY in PROMPT_TEMPLATES
    assert judge.JUDGE_SYSTEM_V2_KEY in PROMPT_META
    assert judge.JUDGE_SYSTEM_V1_KEY in PROMPT_TEMPLATES


if __name__ == "__main__":  # 打印当前快照并与冻结参考比对（**绝不覆写参考**）
    snapshot = off_path_snapshot()
    reference = json.loads(OFF_REFERENCE_PATH.read_text(encoding="utf-8"))
    print(json.dumps(snapshot, ensure_ascii=False, indent=2, sort_keys=True))
    print()
    for key, expected in reference.items():
        if key.startswith("_") or key == "summary":
            continue
        print(f"{key}: {'SAME' if snapshot.get(key) == expected else 'DIFF'}")
    old_keys = {k: v for k, v in snapshot["summary"].items() if k in reference["summary"]}
    print("summary(old keys):", "SAME" if old_keys == reference["summary"] else "DIFF")
