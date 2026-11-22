# -*- coding: utf-8 -*-
"""Task E5.2：基础证据检索与定向多模态重读（C1 纯核 + C2 落库 + C3 接线与守卫）。

**分层**：纯核用例零 DB / 零 LLM / 零时钟；落库用例走真 Postgres（``doc_review_test``）
+ 假 LLM 桩；**零出网、零真实 Neo4j**（conftest 的两道闸门）。

**安全闸门（必须早于任何 ``app.*`` 导入）**：独立脚本入口若只导出了 ``PG_PASSWORD``
而没有 ``TEST_DATABASE_URL``，Settings 会回落到 ``backend/.env`` 的 PG_DB（开发库
``doc_review``），随后 ``DROP SCHEMA`` 会直接抹掉开发数据（本仓库已发生过的事故）。

覆盖（对照计划 §6 的测试清单）：

- 七层顺序与停止条件（"可接受证据才停"，不是"命中就停"）；
- ① L1 命中**零 LLM**；legacy 投影不检索；冲突/低置信/门没跑 ⇒ 继续升级；
- ② 从既有 span **逐字**派生候选（黄金 USD）；表格 cell join；绝不改写 span.text；
- ③ 模型**只能选行**（幻觉 line_id 被拒）；分数不进 confidence；provider 失败降级不 absent；
- ④ 锚点 ±2 行；⑤ 区域计划/收敛/裁剪/回写（另见 ``test_targeted_vision_reader.py``）；
- ⑥ 长页窗口化不截断；窗口没跑完 ⇒ escalated；
- ④ 值拆分（money/currency 同源等价、币种缺失仍 present）；
- ⑤ ``not_found`` / ``absent`` 机械区分（六条逐条翻假、缺 JSON key、容器页、预算超限）；
- 重读 run 语义（新 run / parent 链 / attempt / 幂等键 ≤64 / ``page_scope``）；
- span ``ordinal_offset`` 防修订级指纹吞并；不写旧列；零 ``CanonicalFact``；
- 开关（off 零触碰 / shadow 只读）与接线唯一性；
- 零业务词表 + 零禁用 import（**植入探针反证守卫有牙齿**）；五个冻结断言。
"""

from __future__ import annotations

import ast
import sys
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于任何 app.* 导入（缺 _test DSN 时独立脚本退出码 2）。
from db_safety import bind_test_database  # noqa: E402

bind_test_database()

import pytest  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from app.models import (  # noqa: E402
    DocumentRevision,
    EvidenceSpan,
    ExtractionNeed,
    FactCandidate,
    OcrRun,
)
from app.models import evidence as ev  # noqa: E402
from app.prompt_templates import PROMPT_META, PROMPT_TEMPLATES  # noqa: E402
from app.services import evidence_ingest_service as ingest  # noqa: E402
from app.services import evidence_planner as planner  # noqa: E402
from app.services import evidence_quality_gate as gate  # noqa: E402
from app.services import evidence_retriever as retriever  # noqa: E402
from app.services import ocr_service  # noqa: E402
from app.services import ocr_task_service  # noqa: E402
from app.services import review_service  # noqa: E402
from app.services import targeted_vision_reader as vision  # noqa: E402
from app.services.rule_compiler_stages import COMPILER_PROMPT_KEYS  # noqa: E402
from app.services.settings_service import MODE_KEYS  # noqa: E402

from evidence_world import (  # noqa: E402
    World,
    utcnow,
    make_candidate,
    make_cell,
    make_document,
    make_need,
    make_page,
    make_plan,
    make_region,
    make_revision,
    make_rule_set,
    make_run,
    make_span,
    make_version,
    session_for,
    world,  # noqa: F401  (module 级夹具由 pytest 发现)
)

MONEY_LINE = "备注：共计美元 USD 1,234.50"

CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x3000, 0x303F),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
    (0xFF00, 0xFFEF),
)


def _has_cjk(value: str) -> bool:
    return any(any(low <= ord(char) <= high for low, high in CJK_RANGES) for char in value)


# ============================================================================
# 桩与夹具
# ============================================================================


class RetrieverLLM:
    """假 LLM：按调用序号脚本化出参；记录消息（零网络）。"""

    model = "fake-retriever-model"

    def __init__(self, *, replies: list | None = None, fail_from: int | None = None):
        self.replies = list(replies or [])
        self.fail_from = fail_from
        self.calls: list[dict] = []

    def chat_json(self, messages=None, **kwargs):
        index = len(self.calls)
        self.calls.append({"messages": messages, "kwargs": dict(kwargs)})
        if self.fail_from is not None and index >= self.fail_from:
            raise RuntimeError("stub llm down")
        if index < len(self.replies):
            return self.replies[index]
        return {"hits": []}


def _flags(*, mode: str = "on", kill_switch: bool = False) -> dict:
    return {
        "snapshot_hash": None,
        "kill_switch": kill_switch,
        "effective": {planner.PLANNER_MODE_KEY: mode},
    }


def _scope(
    *,
    fields=(),
    currency=None,
    unit=None,
    value_type=None,
    query_source="llm",
    canonical=(),
    aliases=(),
    aggregate=None,
) -> dict:
    return {
        "fields": list(fields),
        "doc_types": [],
        "query_source": query_source,
        "currency": currency,
        "unit": unit,
        "aggregate": aggregate,
        "value_type": value_type,
        "roles": ["assertion"],
        "ontology": {
            "digest": "x",
            "canonical": list(canonical),
            "aliases": list(aliases),
            "provisional": [],
            "unresolved": not (canonical or aliases),
        },
    }


def _case(
    db,
    tenant_id: uuid.UUID,
    contract_id: uuid.UUID,
    *,
    tag: str,
    page_count: int = 1,
    lines: dict | None = None,
    file_type: str = "pdf",
    file_path: str | None = None,
    render_kind: str = "text_layer",
    page_quality: dict | None = None,
    image_ref: str | None = None,
    candidates: list | None = None,
    with_quality: bool = True,
    page_texts: dict | None = None,
):
    """建一份"干净"的文档夹具：页 done + run done + 真门 stats（decision=ready）。"""

    document = make_document(
        db,
        tenant_id,
        contract_id,
        file_type=file_type,
        file_path=file_path or f"/tmp/{uuid.uuid4().hex[:8]}.{file_type}",
    )
    revision = make_revision(db, document, page_count=page_count)
    pages = [
        make_page(
            db,
            revision,
            page_no=index + 1,
            render_kind=render_kind,
            image_ref=image_ref,
            ingest_status="done",
            width=600.0 if render_kind in ("raster", "embedded_image") else None,
            height=800.0 if render_kind in ("raster", "embedded_image") else None,
            quality=dict(page_quality or {}),
        )
        for index in range(page_count)
    ]
    run = make_run(db, document, revision, run_kind="native_text", status="done")
    spans = []
    for page_no in sorted((lines or {}).keys()):
        page = pages[int(page_no) - 1]
        for ordinal, body in enumerate((lines or {})[page_no]):
            spans.append(
                make_span(
                    db,
                    revision,
                    page,
                    run=run,
                    ordinal=ordinal,
                    body=body,
                    bbox=(10.0, 20.0 + 10 * ordinal, 180.0, 30.0 + 10 * ordinal),
                )
            )
    if with_quality:
        texts = page_texts
        if texts is None:
            texts = {
                int(page_no): "\n".join((lines or {})[page_no])
                for page_no in sorted((lines or {}).keys())
            }
        result = gate.evaluate_document(
            revision=revision,
            run=run,
            pages=pages,
            spans=spans,
            candidates=list(candidates or []),
            page_texts=texts,
        )
        run.stats = {gate.QUALITY_STATS_KEY: result.as_stats()}
        db.flush()
    version = make_version(db, make_rule_set(db, tenant_id, prefix=f"e52-{tag}"), version_no=1)
    plan = make_plan(db, version)
    return SimpleNamespace(
        tag=tag,
        document=document,
        revision=revision,
        pages=pages,
        run=run,
        spans=spans,
        plan=plan,
    )


def _need_for(db, case, *, need_key="need.t.money", scope=None, risk_level="medium", **kwargs):
    resolved_scope = scope if scope is not None else _scope(fields=["remarks_amount"])
    fact_type = kwargs.pop("fact_type", None)
    if fact_type is None:
        fact_type = planner.fact_type_for(resolved_scope.get("value_type")) or "money"
    return make_need(
        db,
        case.plan,
        need_key=need_key,
        semantic_query=kwargs.pop("semantic_query", "找出该单据备注栏里的金额与币种"),
        object_scope=resolved_scope,
        risk_level=risk_level,
        fact_type=fact_type,
        **kwargs,
    )


def _run_need(
    db,
    *,
    document,
    revision,
    need,
    llm=None,
    mode: str = retriever.MODE_LIVE,
    knobs=None,
    dry_run=None,
    prompts=None,
):
    budget = retriever.budget_for(
        retriever.view_of(need), dict(knobs or retriever.BUDGET_DEFAULTS)
    )
    return retriever.retrieve_for_need(
        db,
        document=document,
        revision=revision,
        need=need,
        budget=budget,
        mode=mode,
        llm=llm,
        prompts=prompts,
        dry_run=dry_run,
    )


def _count(db, model) -> int:
    return int(db.execute(select(func.count(model.id))).scalar_one())


# ============================================================================
# A 纯核：常量 / 值拆分 / 可接受性 / 分类 / 幂等键 / 区域计划
# ============================================================================


def test_a1_seven_layers_and_closed_cost_keys() -> None:
    """① 七层顺序闭集；② ``COST_KEYS`` 闭集且**不货币化**（零单价/供应商价格表）。"""

    assert retriever.LAYERS == (
        "exact",
        "keyword",
        "semantic",
        "anchor",
        "region",
        "page",
        "escalated",
    )
    assert len(retriever.LAYERS) == 7
    for key in (
        "layers",
        "llm_calls",
        "vlm_calls",
        "images",
        "image_pixels",
        "pages_read",
        "rows_scanned",
        "prompt_chars",
        "response_chars",
        "windows_total",
        "windows_done",
        "est_tokens_prompt",
        "est_tokens_response",
        "est_tokens_total",
        "usage_source",
        "duration_ms",
        "escalations",
    ):
        assert key in retriever.COST_KEYS, key
    # 记账里**不许**出现任何"钱"的口径（红线 1：不引入单价 / 供应商价格表）
    for key in retriever.COST_KEYS:
        for banned in ("price", "usd", "cost_", "vendor", "supplier", "rate"):
            assert banned not in key, (key, banned)
    assert retriever.CHARS_PER_TOKEN == 4
    assert retriever.est_tokens(0) == 0
    assert retriever.est_tokens(1) == 1
    assert retriever.est_tokens(4) == 1
    assert retriever.est_tokens(5) == 2
    ledger = retriever.CostLedger()
    ledger.add_llm(prompt_chars=40, response_chars=8)
    ledger.add_vlm(vision.RegionReadResult(found=True, vlm_calls=1, images=1, image_pixels=120))
    stats = ledger.as_stats()
    assert set(stats) == set(retriever.COST_KEYS)
    assert stats["llm_calls"] == 1 and stats["vlm_calls"] == 1
    assert stats["est_tokens_prompt"] == 10 and stats["est_tokens_response"] == 2
    assert stats["est_tokens_total"] == 12
    assert stats["usage_source"] == retriever.USAGE_UNAVAILABLE_FOR_IMAGES
    assert retriever.CostLedger().as_stats()["usage_source"] == retriever.USAGE_MEASURED


def test_a2_need_view_terms_come_from_llm_and_ontology_only() -> None:
    """① 别名/规范字段的**唯二来源**：LLM 声明的 ``fields`` 与本体 ``canonical/aliases``。"""

    view = retriever.view_of(
        {
            "need_key": "need.t.amount",
            "semantic_query": "q",
            "object_scope": _scope(
                fields=["remarks_amount"],
                canonical=["合计金额"],
                aliases=["共计金额", "Total"],
                currency="usd",
                unit=None,
                value_type="money",
                query_source="llm",
            ),
            "fact_type": None,
            "risk_level": "high",
        }
    )
    assert view.terms == (
        "remarks_amount",
        "合计金额",
        "共计金额",
        "Total",
    )
    assert view.primary_field == "remarks_amount"
    assert view.currency == "USD"
    assert view.fact_type == "money"  # value_type → fact_type（E5.1 的全域映射）
    assert view.allows_semantic_recall() is True
    # ``query_source != "llm"`` ⇒ 这条 need **没查过**（E5.1 登记给 E5.4 的读点，E5.2 也认）
    fallback = retriever.view_of(
        {
            "need_key": "need.t.amount",
            "semantic_query": "q",
            "object_scope": _scope(fields=["a"], query_source="rule_text_fallback"),
        }
    )
    assert fallback.allows_semantic_recall() is False
    assert fallback.primary_field == "a"


def test_a3_split_value_money_matches_gate_token_source() -> None:
    """④ ``USD 1,234.50`` 拆成 amount/currency；**与门③的 token 同源等价**。"""

    view = retriever.view_of(
        {
            "need_key": "need.t.amount",
            "semantic_query": "q",
            "object_scope": _scope(fields=["remarks_amount"], currency="USD", value_type="money"),
        }
    )
    tokens = gate.extract_key_tokens(MONEY_LINE)
    money = [token for token in tokens if token.form == "money"]
    assert len(money) == 1
    assert money[0].value_key == "money:USD:1234.5"
    split = retriever._split_value(MONEY_LINE, view)
    assert split.value == {"amount": 1234.5, "currency": "USD"}
    assert split.currency == "USD"
    assert split.dropped == ()
    # 比较键等价（门⑤ 不会因为"取整/写法差异"报假冲突）
    assert gate.comparable_value_key(split.value) == gate.comparable_value_key(
        {"amount": 1234.5, "currency": "USD"}
    )


def test_a4_split_value_currency_sign_only_and_other_types() -> None:
    """④ 币种缺失仍 **present** + ``dropped`` 记账；数值/日期/标识符/文本的形态闭集。"""

    money_view = retriever.view_of(
        {
            "need_key": "need.t.amount",
            "semantic_query": "q",
            "object_scope": _scope(fields=["a"], value_type="money"),
        }
    )
    sign_only = retriever._split_value("合计 ¥1,200.00", money_view)
    assert sign_only.value == {"amount": 1200.0, "currency": None}
    assert [dict(item) for item in sign_only.dropped] == [
        {"key": "currency", "reason": "sign_only"}
    ]
    missing = retriever._split_value("本页无金额", money_view)
    assert missing.value is None
    assert [dict(item) for item in missing.dropped] == [
        {"key": "amount", "reason": "no_money_token"}
    ]

    quantity_view = retriever.view_of(
        {
            "need_key": "need.t.weight",
            "semantic_query": "q",
            "object_scope": _scope(fields=["net_weight"], unit="kg", value_type="quantity"),
        }
    )
    assert retriever._split_value("净重 25.4", quantity_view).value == {
        "value": 25.4,
        "unit": "kg",
    }
    date_view = retriever.view_of(
        {
            "need_key": "need.t.date",
            "semantic_query": "q",
            "object_scope": _scope(fields=["issue_date"], value_type="date"),
        }
    )
    assert retriever._split_value("开票日期：2026-01-05", date_view).value == {
        "date": "2026-01-05"
    }
    identifier_view = retriever.view_of(
        {
            "need_key": "need.t.no",
            "semantic_query": "q",
            "object_scope": _scope(fields=["contract_no"], value_type="identifier"),
        }
    )
    assert retriever._split_value("合同号：HT-001", identifier_view).value == {
        # 文本类归一化值走**比较侧**归一化（NFKC：全角冒号→半角）；raw_text 仍然逐字
        "value": "合同号:HT-001"
    }
    text_view = retriever.view_of(
        {
            "need_key": "need.t.remark",
            "semantic_query": "q",
            "object_scope": _scope(fields=["remark"], value_type="text"),
        }
    )
    assert retriever._split_value("备注：以人民币结算。", text_view).value == {
        "text": "备注:以人民币结算。"
    }


def test_a5_acceptance_predicate_rejects_each_of_the_six_reasons() -> None:
    """① 可接受性六条判据逐条翻假（Q2）；全真才返回空表。"""

    base = dict(
        status="present",
        value={"amount": 1.0},
        normalization={},
        origin="local_ocr",
        gate_codes=(),
        gate_ran=True,
    )
    assert retriever.acceptance_reasons(**base) == []
    assert retriever.acceptance_reasons(**{**base, "status": "truncated"}) == [
        "status_not_present"
    ]
    assert retriever.acceptance_reasons(**{**base, "value": None}) == ["value_empty"]
    assert retriever.acceptance_reasons(**{**base, "value": {}}) == ["value_empty"]
    assert retriever.acceptance_reasons(
        **{**base, "normalization": {"flags": [ingest.LOW_CONFIDENCE_FLAG]}}
    ) == ["low_confidence"]
    assert retriever.acceptance_reasons(**{**base, "gate_codes": ("blank_region",)}) == [
        "gate_blocking"
    ]
    assert retriever.acceptance_reasons(**{**base, "origin": "legacy_projection"}) == [
        "legacy_projection"
    ]
    assert retriever.acceptance_reasons(**{**base, "gate_ran": False}) == ["gate_not_ran"]
    assert set(retriever.ACCEPT_REJECT_CODES) == {
        "status_not_present",
        "value_empty",
        "low_confidence",
        "gate_blocking",
        "legacy_projection",
        "gate_not_ran",
    }


def test_a6_classify_outcome_absent_needs_all_six_booleans() -> None:
    """⑤ ``absent`` ⇔ 六条全真 **且** 实际检索过证据（``searched_rows>0``）。"""

    assert retriever.EXHAUSTIVE_KEYS == (
        "quality_stats_present",
        "page_rows_complete",
        "local_cover_complete",
        "page_read_complete",
        "no_runtime_faults",
        "no_residual_flags",
    )
    full = {key: True for key in retriever.EXHAUSTIVE_KEYS}
    proof = retriever.ExhaustiveProof(**full, searched_rows=3, searched_scope=(1,))
    assert proof.exhaustive is True
    assert proof.first_false is None
    assert retriever.classify_outcome(proof, []) == (retriever.STATUS_ABSENT, "exhausted")
    assert retriever.classify_outcome(proof, ["x"]) == (retriever.STATUS_PRESENT, "accepted")
    # 逐条翻假 ⇒ 全 not_found（**绝不 absent**）
    for key in retriever.EXHAUSTIVE_KEYS:
        partial = retriever.ExhaustiveProof(**{**full, key: False}, searched_rows=3)
        assert partial.exhaustive is False
        status, reason = retriever.classify_outcome(partial, [])
        assert status == retriever.STATUS_NOT_FOUND, key
        assert reason == key
    # "没有 JSON key ≠ 票面不存在"：一条证据都没检索过 ⇒ 不许 absent
    assert retriever.classify_outcome(
        retriever.ExhaustiveProof(**full, searched_rows=0), []
    ) == (retriever.STATUS_NOT_FOUND, "searched_nothing")
    # ``query_source != "llm"`` ⇒ 没查过 ⇒ 不许 absent
    assert retriever.classify_outcome(proof, [], allow_absent=False) == (
        retriever.STATUS_NOT_FOUND,
        "query_source_not_llm",
    )
    assert retriever.classify_outcome(None, []) == (
        retriever.STATUS_NOT_FOUND,
        "no_proof",
    )


def test_a7_idempotency_key_is_short_stable_and_per_attempt() -> None:
    """④ 幂等键形态固定、**≤64**、按 attempt 区分。"""

    need = SimpleNamespace(need_key="need.t.amount", id=uuid.uuid4())
    document = SimpleNamespace(id=uuid.uuid4())
    revision = SimpleNamespace(id=uuid.uuid4())
    key = retriever.retarget_idempotency_key(need, document, revision, 1)
    assert key.startswith("rr:")
    assert key.endswith(":a1")
    assert len(key) <= retriever.MAX_IDEMPOTENCY_KEY_CHARS == 64
    assert key == retriever.retarget_idempotency_key(need, document, revision, 1)
    assert key != retriever.retarget_idempotency_key(need, document, revision, 2)
    other = SimpleNamespace(need_key="need.t.other", id=need.id)
    assert key != retriever.retarget_idempotency_key(other, document, revision, 1)


def test_a8_plan_regions_merge_converge_and_account() -> None:
    """⑤ 区域：y 排序 + 间隙合并 + 条数/面积收敛（**收敛必须记账**）。"""

    plan = retriever.plan_regions(
        1,
        [vision.Box(10, 100, 200, 110), vision.Box(10, 111, 200, 121), vision.Box(10, 400, 200, 410)],
        page_width=600.0,
        page_height=800.0,
    )
    assert len(plan.regions) == 2  # 前两块间隙 1 ≤ 0.02×800=16 ⇒ 合并
    assert plan.merges == 1
    assert plan.regions[0].as_list() == [10.0, 100.0, 200.0, 121.0]
    many = [vision.Box(10, 40 * index, 200, 40 * index + 10) for index in range(8)]
    capped = retriever.plan_regions(1, many, page_width=600.0, page_height=800.0)
    assert len(capped.regions) <= retriever.MAX_REGIONS_PER_PAGE
    assert capped.truncated > 0
    assert "regions_truncated" in capped.notes
    big = retriever.plan_regions(
        1,
        [vision.Box(0, 0, 600, 780)],
        anchors=[vision.Box(10, 100, 200, 120)],
        page_width=600.0,
        page_height=800.0,
    )
    assert big.regions[0].area < 600 * 780
    assert "area_converged" in big.notes
    assert big.truncated >= 1
    assert retriever.MERGE_GAP_RATIO == 0.02
    assert retriever.MAX_REGION_AREA_RATIO == 0.35
    assert retriever.REGION_MARGIN_RATIO == 0.015
    assert retriever.MAX_REGIONS_PER_PAGE == 4


def test_a9_quality_stats_are_read_back_through_gate_helpers() -> None:
    """门 helper **单一来源**：反读 stats 后仍调门的 ``reread_pages``/``blocking_codes``。"""

    assert retriever.quality_result_from_stats(None) is None
    assert retriever.quality_result_from_stats({}) is None
    assert retriever.quality_result_from_stats({"quality": "nope"}) is None
    payload = {
        "quality": {
            "gate_ran": True,
            "incomplete_reasons": [],
            "anomalies": [
                {"code": "blank_region", "page": 2, "severity": "warning", "detail": {"basis": "b"}}
            ],
            "conflicts": [
                {
                    "field_key": "total_amount",
                    "page": 1,
                    "pages": [1, 2],
                    "values": ["1", "2"],
                    "candidate_ids": ["a", "b"],
                    "sheet_name": None,
                    "scope": "multi_page",
                }
            ],
            "token_gaps": [
                {
                    "page": 3,
                    "token": "1,234.50",
                    "form": "money",
                    "reason": "missing_in_vlm",
                    "basis": "gate",
                }
            ],
            "metrics": {},
        }
    }
    result = retriever.quality_result_from_stats(payload)
    assert isinstance(result, gate.QualityGateResult)
    assert result.gate_ran is True
    # ``reread_pages()`` 的定义就是"有页归属的异常页 ∪ 冲突页"（门的实现，单一来源）；
    # token_gaps 的页是 E5.2 的**第三个**区域来源（下面单独断言）
    assert result.reread_pages() == [1, 2]
    assert result.blocking_codes() == ["blank_region"]
    assert retriever.gate_blocking_for(result, field_key="total_amount", page_no=9) == [
        "multi_page_value_conflict"
    ]
    assert retriever.gate_blocking_for(result, field_key="other", page_no=2) == ["blank_region"]
    assert retriever.gate_blocking_for(result, field_key="other", page_no=9) == []
    gapped = retriever.quality_result_from_stats(payload)
    assert [gap.as_dict()["page"] for gap in gapped.token_gaps] == [3]
    assert gapped.token_gaps[0].fact_state == "not_found"  # 门③ 只能说"没查到"
    # 未登记码只计数（门的行为，不是第二套实现）
    unregistered = retriever.quality_result_from_stats(
        {"quality": {"gate_ran": True, "incomplete_reasons": [], "unregistered_anomalies": {"x": 2}}}
    )
    assert unregistered.decision == "awaiting_evidence"


def test_a10_budget_knobs_are_clamped_and_high_risk_only_scales() -> None:
    """③ 三个预算 KNOB 区间夹取且**不注册进设置 UI**；``high`` 只放大预算。"""

    assert retriever.MAX_PAGES_PER_NEED_KNOB == "evidence.retrieve_max_pages_per_need"
    assert retriever.MAX_LLM_CALLS_PER_NEED_KNOB == "evidence.retrieve_max_llm_calls_per_need"
    assert retriever.MAX_CALLS_PER_TASK_KNOB == "evidence.retrieve_max_calls_per_task"
    assert retriever.BUDGET_DEFAULTS[retriever.MAX_PAGES_PER_NEED_KNOB] == 5
    assert retriever.BUDGET_DEFAULTS[retriever.MAX_LLM_CALLS_PER_NEED_KNOB] == 6
    assert retriever.BUDGET_DEFAULTS[retriever.MAX_CALLS_PER_TASK_KNOB] == 60
    assert retriever.BUDGET_BOUNDS[retriever.MAX_PAGES_PER_NEED_KNOB] == (1, 200)
    assert retriever.BUDGET_BOUNDS[retriever.MAX_LLM_CALLS_PER_NEED_KNOB] == (0, 64)
    assert retriever.BUDGET_BOUNDS[retriever.MAX_CALLS_PER_TASK_KNOB] == (0, 2000)
    knobs = retriever.load_budget(None, None)
    assert knobs == {
        retriever.MAX_PAGES_PER_NEED_KNOB: 5,
        retriever.MAX_LLM_CALLS_PER_NEED_KNOB: 6,
        retriever.MAX_CALLS_PER_TASK_KNOB: 60,
    }
    assert retriever._clamp_budget(retriever.MAX_PAGES_PER_NEED_KNOB, -3, 5) == 1
    assert retriever._clamp_budget(retriever.MAX_PAGES_PER_NEED_KNOB, 999, 5) == 200
    assert retriever._clamp_budget(retriever.MAX_LLM_CALLS_PER_NEED_KNOB, "x", 6) == 6
    low = retriever.view_of({"need_key": "n", "semantic_query": "q", "object_scope": _scope()})
    high = retriever.view_of(
        {"need_key": "n", "semantic_query": "q", "object_scope": _scope(), "risk_level": "high"}
    )
    assert retriever.budget_for(low, knobs).max_calls == 6
    assert retriever.budget_for(high, knobs).max_calls == 12
    assert retriever.budget_for(high, knobs).max_pages == 10
    # 判据不变：风险等级不参与可接受性
    assert retriever.acceptance_reasons(
        status="present", value={"a": 1}, origin="local_ocr", gate_ran=True
    ) == []


# ============================================================================
# B 落库：① L1 / ② L2 / ③ L3 / ④ L4 / ⑥ L6
# ============================================================================


def test_b1_l1_hit_uses_existing_candidate_with_zero_llm(world: World) -> None:
    """① L1 命中即停：零 LLM、零新 run、零新候选（"先检索已有证据"）。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="l1", lines={1: [MONEY_LINE]})
        candidate = make_candidate(
            db,
            case.document,
            case.revision,
            case.run,
            field_key="remarks_amount",
            body=MONEY_LINE,
            normalized_value={"amount": 1234.5, "currency": "USD"},
            page_no=1,
        )
        need = _need_for(db, case, scope=_scope(fields=["remarks_amount"], currency="USD", value_type="money"))
        db.flush()
        llm = RetrieverLLM()
        before_runs = _count(db, OcrRun)
        before_candidates = _count(db, FactCandidate)
        outcome = _run_need(db, document=case.document, revision=case.revision, need=need, llm=llm)
        db.flush()
        assert outcome.status == retriever.STATUS_PRESENT
        assert outcome.layer == retriever.LAYER_EXACT
        assert [item.field_key for item in outcome.accepted] == ["remarks_amount"]
        assert llm.calls == []  # ① **零 LLM**
        assert _count(db, OcrRun) == before_runs
        assert _count(db, FactCandidate) == before_candidates
        assert outcome.run_id is None
        assert candidate.id is not None
    finally:
        db.close()


def test_b2_l1_rejections_continue_upgrading_and_legacy_is_not_searched(world: World) -> None:
    """① legacy 投影不检索；低置信 / 门阻塞 / 没跑门 ⇒ **继续升级**（不当作找到）。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="l1b", lines={1: ["无关文本"]})
        make_candidate(
            db,
            case.document,
            case.revision,
            case.run,
            field_key="remarks_amount",
            body="legacy 值",
            normalized_value={"amount": 1.0},
            page_no=1,
            origin="legacy_projection",
        )
        make_candidate(
            db,
            case.document,
            case.revision,
            case.run,
            field_key="remarks_amount",
            body="低置信值 USD 2.00",
            normalized_value={"amount": 2.0, "currency": "USD"},
            page_no=1,
            normalization={"flags": [ingest.LOW_CONFIDENCE_FLAG]},
        )
        need = _need_for(db, case, scope=_scope(fields=["remarks_amount"], currency="USD", value_type="money"))
        db.flush()
        outcome = _run_need(db, document=case.document, revision=case.revision, need=need, llm=RetrieverLLM())
        db.flush()
        assert outcome.status != retriever.STATUS_PRESENT
        assert outcome.legacy_skipped == 1
        # 低置信命中被拒 ⇒ 继续升级（走到后面的层），而不是"找到了"
        assert any(note.startswith("l1_reject:") for note in outcome.notes)
        # 门没跑（缺 stats.quality）⇒ 全部不可接受 ⇒ 绝不 present
        case2 = _case(db, world.tenant_a, world.contract_a, tag="l1c", lines={1: [MONEY_LINE]}, with_quality=False)
        make_candidate(
            db,
            case2.document,
            case2.revision,
            case2.run,
            field_key="remarks_amount",
            body=MONEY_LINE,
            normalized_value={"amount": 1234.5, "currency": "USD"},
            page_no=1,
        )
        need2 = _need_for(
            db, case2, need_key="need.t.money2", scope=_scope(fields=["remarks_amount"], currency="USD", value_type="money")
        )
        db.flush()
        outcome2 = _run_need(
            db, document=case2.document, revision=case2.revision, need=need2, llm=RetrieverLLM()
        )
        db.flush()
        assert outcome2.status != retriever.STATUS_PRESENT
        assert any(note == "l1_reject:gate_not_ran" for note in outcome2.notes)
    finally:
        db.close()


def test_b3_l2_derives_candidates_verbatim_from_existing_spans(world: World) -> None:
    """② 从既有 span **逐字**派生候选（黄金 USD 形态）+ 表格 cell join。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="l2", lines={1: [MONEY_LINE, "无关键信息"]})
        span = case.spans[0]
        region = make_region(db, case.revision, case.pages[0], run=case.run, row_count=1, col_count=2)
        make_cell(db, region, row_index=0, col_index=0, body="合计金额（CNY）")
        make_cell(db, region, row_index=0, col_index=1, body="909,300.00")
        need = _need_for(db, case, scope=_scope(fields=["remarks_amount"], currency="USD", value_type="money"))
        db.flush()
        outcome = _run_need(db, document=case.document, revision=case.revision, need=need, llm=RetrieverLLM())
        db.flush()
        assert outcome.status == retriever.STATUS_PRESENT
        assert outcome.layer == retriever.LAYER_KEYWORD
        item = outcome.accepted[0]
        assert item.raw_text == MONEY_LINE  # 逐字（一个字节都没改写）
        assert item.normalized_value == {"amount": 1234.5, "currency": "USD"}
        assert str(span.id) in item.source_span_ids
        rows = db.execute(
            select(FactCandidate).where(FactCandidate.ocr_run_id == outcome.run_id)
        ).scalars().all()
        assert [row.origin for row in rows] == ["local_ocr"]
        assert rows[0].confidence is None  # 绝不编造置信度
        assert rows[0].raw_text == MONEY_LINE
        db.refresh(span)
        assert span.text == MONEY_LINE  # 既有 span **未被改写**
        # 表格行参与检索（cell join 形态）
        table_need = _need_for(
            db,
            case,
            need_key="need.t.ledger",
            scope=_scope(fields=["合计金额"], currency="CNY", value_type="money"),
        )
        db.flush()
        table_outcome = _run_need(
            db, document=case.document, revision=case.revision, need=table_need, llm=RetrieverLLM()
        )
        db.flush()
        assert table_outcome.status == retriever.STATUS_PRESENT
        ledger = [item for item in table_outcome.accepted if "909,300.00" in item.raw_text]
        assert ledger and ledger[0].raw_text == "合计金额（CNY） | 909,300.00"
        assert ledger[0].normalized_value == {"amount": 909300.0, "currency": "CNY"}
        # 回归钉：上一跑留下的定向重读 run **不得**被当成质量基线（它没有 stats.quality）
        assert retriever.base_run(db, case.revision).run_kind == "native_text"
        assert retriever.quality_run(db, case.revision).id == case.run.id
        runs = retriever.runs_of_revision(db, case.revision)
        assert {row.run_kind for row in runs} == {"native_text", "targeted_reread"}
        assert retriever.base_run(db, case.revision).id == case.run.id
        assert retriever.quality_run(db, case.revision).id == case.run.id
    finally:
        db.close()


def test_b4_golden_usd_shape_satisfies_two_present_and_one_not_found(world: World) -> None:
    """② 同一形态同时满足黄金 ``present``×2 与 ``not_found``×1（E5.5 的形态要求）。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="usd", lines={1: [MONEY_LINE]})
        amount_need = _need_for(
            db,
            case,
            need_key="need.invoice.usd_amount",
            scope=_scope(fields=["remarks_amount"], currency="USD", value_type="money"),
        )
        currency_need = _need_for(
            db,
            case,
            need_key="need.invoice.usd_currency",
            scope=_scope(fields=["remarks_currency"], currency="USD", value_type="text"),
        )
        db.flush()
        amount_outcome = _run_need(
            db, document=case.document, revision=case.revision, need=amount_need, llm=RetrieverLLM()
        )
        currency_outcome = _run_need(
            db, document=case.document, revision=case.revision, need=currency_need, llm=RetrieverLLM()
        )
        db.flush()
        assert amount_outcome.status == retriever.STATUS_PRESENT
        amount_item = amount_outcome.accepted[0]
        assert amount_item.raw_text == MONEY_LINE
        assert amount_item.normalized_value == {"amount": 1234.5, "currency": "USD"}
        assert amount_item.currency == "USD"
        assert amount_item.fact_type == "money"
        assert amount_item.page_no == 1
        assert currency_outcome.status == retriever.STATUS_PRESENT
        currency_item = currency_outcome.accepted[0]
        assert currency_item.raw_text == MONEY_LINE  # 同一原文
        assert currency_item.normalized_value == {"currency": "USD"}
        assert currency_item.fact_type == "text"
        # 第三条黄金期望（``not_found``）：同一形态在"没查过"的文档上 ⇒ not_found（**永不 absent**）
        legacy_case = _case(
            db, world.tenant_a, world.contract_a, tag="usd-legacy", lines={1: [MONEY_LINE]}, with_quality=False
        )
        legacy_need = _need_for(
            db,
            legacy_case,
            need_key="need.invoice.usd_amount",
            scope=_scope(fields=["remarks_amount"], currency="USD", value_type="money"),
        )
        db.flush()
        legacy_outcome = _run_need(
            db,
            document=legacy_case.document,
            revision=legacy_case.revision,
            need=legacy_need,
            llm=RetrieverLLM(replies=[{"hits": []}, {"hits": []}]),
        )
        db.flush()
        assert legacy_outcome.status == retriever.STATUS_NOT_FOUND
        assert legacy_outcome.status != retriever.STATUS_ABSENT
        assert legacy_outcome.accepted == ()
    finally:
        db.close()


def test_b5_semantic_recall_can_only_select_offered_lines(world: World) -> None:
    """③ 模型**只能选行**：幻觉 line_id 被拒；分数不进 confidence；provider 失败 ⇒ escalated。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="l3", lines={1: ["第一行无关", MONEY_LINE]})
        need = _need_for(
            db,
            case,
            scope=_scope(fields=["remarks_amount"], value_type="money"),
        )
        db.flush()
        llm = RetrieverLLM(
            replies=[
                {"hits": [{"line_id": "p1l1", "field_key": "remarks_amount", "score": 0.99}]},
                {"hits": [{"line_id": "p1l1", "field_key": "remarks_amount"}]},
            ]
        )
        # 第一跑：模型带了闭集外的键（score）⇒ 该 hit 被丢弃并记账；随后 ⑥ 兜底选中同一行
        outcome = _run_need(db, document=case.document, revision=case.revision, need=need, llm=llm)
        db.flush()
        assert outcome.status == retriever.STATUS_PRESENT
        assert "semantic:hit_unknown_keys" in outcome.notes
        assert outcome.accepted[0].raw_text == MONEY_LINE
        rows = db.execute(
            select(FactCandidate).where(FactCandidate.ocr_run_id == outcome.run_id)
        ).scalars().all()
        assert rows and all(row.confidence is None for row in rows)
        assert rows[-1].normalization.get("layer") in (
            retriever.LAYER_PAGE,
            retriever.LAYER_SEMANTIC,
        )
        # 幻觉 line_id ⇒ 计数但不进证据
        case2 = _case(db, world.tenant_a, world.contract_a, tag="l3b", lines={1: ["第一行无关"]})
        need2 = _need_for(
            db, case2, need_key="need.t.halluc", scope=_scope(fields=["remarks_amount"], value_type="money")
        )
        db.flush()
        outcome2 = _run_need(
            db,
            document=case2.document,
            revision=case2.revision,
            need=need2,
            llm=RetrieverLLM(replies=[{"hits": [{"line_id": "p9l9"}]}]),
        )
        db.flush()
        assert "semantic:unknown_line_ids=1" in outcome2.notes
        assert outcome2.accepted == ()
        # provider 失败 ⇒ escalated(provider_failure)，**绝不** absent
        case3 = _case(db, world.tenant_a, world.contract_a, tag="l3c", lines={1: ["第一行无关"]})
        need3 = _need_for(
            db, case3, need_key="need.t.down", scope=_scope(fields=["remarks_amount"], value_type="money")
        )
        db.flush()
        outcome3 = _run_need(
            db,
            document=case3.document,
            revision=case3.revision,
            need=need3,
            llm=RetrieverLLM(fail_from=0),
        )
        db.flush()
        assert outcome3.status == retriever.STATUS_ESCALATED
        assert outcome3.reason == "provider_failure"
        assert outcome3.status != retriever.STATUS_ABSENT
        assert outcome3.layer == retriever.LAYER_ESCALATED
    finally:
        db.close()


def test_b6_anchor_neighbourhood_reads_two_lines_around_the_hit(world: World) -> None:
    """④ 锚点邻域：命中行的同页 ±2 行（零 LLM）。"""

    db = session_for(world.tenant_a)
    try:
        lines = [
            "表头",
            "说明行",
            "备注金额：remarks_amount",  # 锚点（② 命中声明字段名，但本行没有值）
            "USD 12.00",  # 邻行一：值行（无关键词 ⇒ ② 抓不到）
            "其他说明",
            "更远的行 USD 99.00",  # 超出 ±2 行邻域
            "结尾",
        ]
        case = _case(db, world.tenant_a, world.contract_a, tag="l4", lines={1: lines})
        need = _need_for(db, case, scope=_scope(fields=["remarks_amount"], value_type="money"))
        db.flush()
        outcome = _run_need(db, document=case.document, revision=case.revision, need=need, llm=RetrieverLLM())
        db.flush()
        assert outcome.status == retriever.STATUS_PRESENT
        assert outcome.layer == retriever.LAYER_ANCHOR
        assert retriever.LAYER_ANCHOR in outcome.cost.layers
        item = outcome.accepted[0]
        assert item.raw_text == "USD 12.00"  # 逐字（邻行的原文）
        assert item.normalized_value == {"amount": 12.0, "currency": "USD"}
        assert item.normalization["anchor_line_id"] == "p1l2"
        assert item.normalization["anchor_text"] == "备注金额：remarks_amount"
        assert retriever.ANCHOR_NEIGHBOUR_LINES == 2
        # 邻域是 ±2 行：第 6 行（距锚点 3 行）不进证据
        assert all("99.00" not in row.raw_text for row in outcome.items)
    finally:
        db.close()


def test_b7_long_page_is_windowed_not_truncated(world: World) -> None:
    """⑥ 长页窗口化：>4000 字 ⇒ 多窗口且跑完；窗口没跑完 ⇒ escalated。"""

    db = session_for(world.tenant_a)
    try:
        long_line = "备注 " + "说明占位文字 " * 700 + " 尾部 USD 7,777.00"
        assert len(long_line) > ocr_service.PROMPT_WINDOW_LIMIT
        case = _case(db, world.tenant_a, world.contract_a, tag="l6", lines={1: [long_line]})
        # 不声明币种 ⇒ ② 的形态匹配不命中（否则停在 keyword，验不到 ⑥ 的窗口化）
        need = _need_for(
            db, case, scope=_scope(fields=["remarks_amount"], value_type="money")
        )
        db.flush()
        # ③ 语义召回把两个窗口都跑完（都不命中）⇒ 才轮到 ⑥ 逐页全量读
        llm = RetrieverLLM(
            replies=[{"hits": []}, {"hits": []}, {"hits": [{"line_id": "p1l0"}]}]
        )
        outcome = _run_need(db, document=case.document, revision=case.revision, need=need, llm=llm)
        db.flush()
        assert outcome.status == retriever.STATUS_PRESENT
        assert outcome.layer == retriever.LAYER_PAGE
        assert outcome.coverage.windows_total >= 2  # 分页而不是截断
        assert outcome.coverage.windows_done == outcome.coverage.windows_total
        assert 1 in outcome.coverage.read_pages
        assert outcome.accepted[0].raw_text == long_line  # 逐字（没有 4000 字截断）
        # 窗口偏移记进了 normalization（可回溯"这一行是在哪个窗口里被选中的"）
        window = outcome.accepted[0].normalization["window"]
        assert isinstance(window, list) and len(window) == 2
        assert 0 <= window[0] < window[1] <= len(long_line)

        # 窗口没跑完（第 2 次调用失败）⇒ escalated(window_incomplete)，绝不 not_found/absent
        case2 = _case(db, world.tenant_a, world.contract_a, tag="l6b", lines={1: [long_line]})
        need2 = _need_for(
            db, case2, need_key="need.t.win", scope=_scope(fields=["remarks_amount"], value_type="money")
        )
        db.flush()
        outcome2 = _run_need(
            db,
            document=case2.document,
            revision=case2.revision,
            need=need2,
            llm=RetrieverLLM(fail_from=3),  # ③ 两窗之后，⑥ 的第 2 个窗口失败
        )
        db.flush()
        assert outcome2.status == retriever.STATUS_ESCALATED
        assert "window_incomplete" in outcome2.escalations  # 覆盖**后果**码
        assert outcome2.status != retriever.STATUS_ABSENT
        assert outcome2.coverage.windows_done < outcome2.coverage.windows_total
        assert 1 not in outcome2.coverage.read_pages  # 没跑完的页不许记成"读过了"
    finally:
        db.close()


# ============================================================================
# C 预算 / 穷尽 / 重读语义（新 run + 新候选 + span 偏移）
# ============================================================================


def test_c1_budget_exhausted_escalates_never_degrades_to_not_found(world: World) -> None:
    """③ 超预算 ⇒ ``escalated(budget_exhausted)``，**绝不降级成"没找到"**。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="budget", lines={1: ["无关文本"]})
        need = _need_for(db, case, scope=_scope(fields=["remarks_amount"], value_type="money"))
        db.flush()
        knobs = dict(retriever.BUDGET_DEFAULTS)
        knobs[retriever.MAX_LLM_CALLS_PER_NEED_KNOB] = 0
        outcome = _run_need(
            db,
            document=case.document,
            revision=case.revision,
            need=need,
            llm=RetrieverLLM(replies=[{"hits": []}]),
            knobs=knobs,
        )
        db.flush()
        assert outcome.status == retriever.STATUS_ESCALATED
        assert outcome.reason == "budget_exhausted"
        assert "budget_exhausted" in outcome.escalations
        assert outcome.status not in (retriever.STATUS_NOT_FOUND, retriever.STATUS_ABSENT)
        # 升级且零新证据也要写 run（权威账本在 ocr_runs.stats；Q2b）
        assert outcome.run_id is not None
        run = db.execute(select(OcrRun).where(OcrRun.id == outcome.run_id)).scalar_one()
        ledger = run.stats[retriever.RETRIEVAL_STATS_KEY]
        assert ledger["status"] == retriever.STATUS_ESCALATED
        assert ledger["reason"] == "budget_exhausted"
        assert run.status == "partial"
        # 逐次升级记录：{from,to,reason_code,cost}（不是去重码表）
        log = ledger["escalation_log"]
        assert log and {"from", "to", "reason_code", "cost"} <= set(log[0])
        assert log[0]["reason_code"] in retriever.ESCALATION_REASONS
        assert log[0]["to"] == retriever.LAYER_ESCALATED
        assert set(log[0]["cost"]) == set(retriever.COST_KEYS) - {
            "layers",
            "pages_read",
            "escalations",
            "usage_source",
        }
        # 页预算不足（两页只允许读一页）⇒ 同样 escalated
        case2 = _case(
            db, world.tenant_a, world.contract_a, tag="budget2", page_count=2, lines={1: ["甲"], 2: ["乙"]}
        )
        need2 = _need_for(
            db, case2, need_key="need.t.pages", scope=_scope(fields=["remarks_amount"], value_type="money")
        )
        db.flush()
        knobs2 = dict(retriever.BUDGET_DEFAULTS)
        knobs2[retriever.MAX_PAGES_PER_NEED_KNOB] = 1
        outcome2 = _run_need(
            db,
            document=case2.document,
            revision=case2.revision,
            need=need2,
            llm=RetrieverLLM(replies=[{"hits": []}]),
            knobs=knobs2,
        )
        db.flush()
        assert outcome2.status == retriever.STATUS_ESCALATED
        assert outcome2.reason == "budget_exhausted"
    finally:
        db.close()


def test_c2_absent_needs_six_booleans_and_zero_canonical_facts(world: World) -> None:
    """⑤ 穷尽后允许 ``absent``（裁决），但 **E5.2 零 ``CanonicalFact``**（运行期证据）。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="absent", lines={1: ["无关文本"]})
        need = _need_for(db, case, scope=_scope(fields=["remarks_amount"], value_type="money"))
        db.flush()
        before_canonical = _count(db, ev.CanonicalFact)
        llm = RetrieverLLM(replies=[{"hits": []}])
        outcome = _run_need(db, document=case.document, revision=case.revision, need=need, llm=llm)
        db.flush()
        assert outcome.proof is not None
        assert outcome.proof.searched_rows > 0
        # 单页文本页：L2 扫过 + L6 读完 ⇒ 覆盖键为真；门跑过；无残留
        assert outcome.proof.page_rows_complete is True
        assert outcome.proof.local_cover_complete is True
        assert outcome.proof.page_read_complete is True
        assert outcome.status == retriever.STATUS_ABSENT
        assert outcome.reason == "exhausted"
        assert _count(db, ev.CanonicalFact) == before_canonical
    finally:
        db.close()


def test_c3_each_false_condition_turns_absent_into_not_found(world: World) -> None:
    """⑤ 六条逐条翻假 ⇒ 全 ``not_found``；容器页（``page_count==0``）阻断穷尽。"""

    db = session_for(world.tenant_a)
    try:
        base_scope = _scope(fields=["remarks_amount"], value_type="money")
        # ① 缺 stats.quality
        no_quality = _case(db, world.tenant_a, world.contract_a, tag="nf1", lines={1: ["甲"]}, with_quality=False)
        need1 = _need_for(db, no_quality, need_key="need.nf1", scope=base_scope)
        db.flush()
        out1 = _run_need(
            db, document=no_quality.document, revision=no_quality.revision, need=need1, llm=RetrieverLLM()
        )
        db.flush()
        assert out1.status == retriever.STATUS_NOT_FOUND
        assert out1.proof.quality_stats_present is False
        # ② 容器页：page_count == 0 ⇒ 页行不齐 ⇒ 不穷尽
        container = _case(db, world.tenant_a, world.contract_a, tag="nf2", page_count=0, lines={})
        need2 = _need_for(db, container, need_key="need.nf2", scope=base_scope)
        db.flush()
        out2 = _run_need(
            db, document=container.document, revision=container.revision, need=need2, llm=RetrieverLLM()
        )
        db.flush()
        assert out2.status == retriever.STATUS_NOT_FOUND
        assert out2.proof.page_rows_complete is False
        # ③ 残留：truncated 候选 ⇒ 不穷尽
        residual = _case(db, world.tenant_a, world.contract_a, tag="nf3", lines={1: ["甲"]})
        make_candidate(
            db,
            residual.document,
            residual.revision,
            residual.run,
            field_key="remarks_amount",
            body="截断值",
            status="truncated",
            page_no=1,
        )
        need3 = _need_for(db, residual, need_key="need.nf3", scope=base_scope)
        db.flush()
        out3 = _run_need(
            db, document=residual.document, revision=residual.revision, need=need3, llm=RetrieverLLM()
        )
        db.flush()
        # 该槽有残留（truncated）⇒ **escalated(illegible_unrecoverable)**（六值码的生产者）
        assert out3.status == retriever.STATUS_ESCALATED
        assert out3.reason == "illegible_unrecoverable"
        assert out3.status != retriever.STATUS_ABSENT
        assert out3.proof is None  # 没到"穷尽裁决"这一步
        # ⑥ 文本页没有任何本地行 ⇒ ③ 不穷尽（"没查过"）
        empty_page = _case(db, world.tenant_a, world.contract_a, tag="nf4", lines={})
        need4 = _need_for(db, empty_page, need_key="need.nf4", scope=base_scope)
        db.flush()
        out4 = _run_need(
            db, document=empty_page.document, revision=empty_page.revision, need=need4, llm=RetrieverLLM()
        )
        db.flush()
        assert out4.status == retriever.STATUS_NOT_FOUND
        assert out4.proof.local_cover_complete is False
    finally:
        db.close()


def test_c4_reread_appends_new_run_candidates_and_offset_spans(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """① 重读**追加不覆盖**：新 run、旧 run 行不变、候选增加、**span ordinal 偏移生效**。"""

    db = session_for(world.tenant_a)
    try:
        upload = tmp_path / "uploads"
        upload.mkdir()
        monkeypatch.setattr(ingest, "evidence_upload_root", lambda: upload)
        from PIL import Image

        image_rel = "page-1.png"
        Image.new("RGB", (600, 800), "white").save(upload / image_rel)
        case = _case(
            db,
            world.tenant_a,
            world.contract_a,
            tag="reread",
            lines={1: ["模糊文本"]},
            render_kind="raster",
            image_ref=image_rel,
            page_quality={"unit": "image_pixels"},
        )
        span = make_span(
            db,
            case.revision,
            case.pages[0],
            run=case.run,
            ordinal=1,
            body="更模糊的一行",
            bbox=(10.0, 40.0, 200.0, 60.0),
            confidence=0.2,
        )
        need = _need_for(
            db,
            case,
            scope=_scope(fields=["remarks_amount"], currency="USD", value_type="money"),
        )
        db.flush()
        old_run_id = case.run.id
        old_rows = list(
            db.execute(
                select(FactCandidate).where(FactCandidate.ocr_run_id == old_run_id)
            ).scalars()
        )
        old_span_ids = {row.id for row in case.spans} | {span.id}
        before_spans = _count(db, EvidenceSpan)
        vlm = RetrieverLLM(
            replies=[
                {"hits": []},
                {"found": True, "text": "备注：共计美元 USD 1,234.50", "bbox_hint": [1, 1, 40, 12]},
            ]
        )
        outcome = _run_need(db, document=case.document, revision=case.revision, need=need, llm=vlm)
        db.flush()
        assert outcome.status == retriever.STATUS_PRESENT
        assert outcome.layer == retriever.LAYER_REGION
        assert outcome.run_id is not None and outcome.run_id != old_run_id
        run = db.execute(select(OcrRun).where(OcrRun.id == outcome.run_id)).scalar_one()
        assert run.run_kind == "targeted_reread"
        assert run.parent_run_id == old_run_id  # 无同 need 的 targeted ⇒ 挂基线 run
        assert run.attempt == 1
        assert run.page_scope == [1]
        assert isinstance(run.stats.get(retriever.RETRIEVAL_STATS_KEY), dict)
        new_candidates = list(
            db.execute(
                select(FactCandidate).where(FactCandidate.ocr_run_id == run.id)
            ).scalars()
        )
        assert new_candidates, "重读必须产生新候选"
        assert all(row.confidence is None for row in new_candidates)
        assert new_candidates[-1].origin == "vision_reread"
        # 旧 run 的行一个都没变
        still = list(
            db.execute(
                select(FactCandidate).where(FactCandidate.ocr_run_id == old_run_id)
            ).scalars()
        )
        assert [row.id for row in still] == [row.id for row in old_rows]
        # span ordinal 偏移生效（修订级指纹不会吞掉新 run 的 span）
        new_spans = list(
            db.execute(
                select(EvidenceSpan).where(
                    EvidenceSpan.revision_id == case.revision.id,
                    EvidenceSpan.ocr_run_id == run.id,
                )
            ).scalars()
        )
        assert _count(db, EvidenceSpan) == before_spans + len(new_spans)
        assert new_spans and all(int(item.ordinal) >= 2 for item in new_spans)
        assert {item.id for item in case.spans} | {span.id} == old_span_ids
        assert new_spans[0].bbox_source == "vlm_estimate"
        assert new_spans[0].text == "备注：共计美元 USD 1,234.50"
        assert new_spans[0].span_fingerprint not in {
            item.span_fingerprint for item in [*case.spans, span]
        }
        # 候选挂上了新 span（citation 可用）
        assert new_candidates[-1].source_span_ids == [str(new_spans[0].id)]
        # ``bbox_hint`` 线性映射回页坐标：落在裁剪框内、非退化（精确算式在 V 组用例里钉住）
        box = (
            new_spans[0].bbox_left,
            new_spans[0].bbox_top,
            new_spans[0].bbox_right,
            new_spans[0].bbox_bottom,
        )
        assert all(value is not None for value in box)
        assert 7.0 <= box[0] < box[2] <= 203.0
        assert 39.0 <= box[1] < box[3] <= 61.0
    finally:
        db.close()


def test_c5_run_semantics_replay_attempt_parent_and_no_hint_means_null_bbox(
    world: World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """④ 重读 run 语义：幂等重放命中、attempt 自算、parent 链；无 hint ⇒ bbox 全 NULL。"""

    db = session_for(world.tenant_a)
    try:
        upload = tmp_path / "uploads2"
        upload.mkdir()
        monkeypatch.setattr(ingest, "evidence_upload_root", lambda: upload)
        from PIL import Image

        Image.new("RGB", (600, 800), "white").save(upload / "p1.png")
        case = _case(
            db,
            world.tenant_a,
            world.contract_a,
            tag="runs",
            lines={1: ["模糊"]},
            render_kind="raster",
            image_ref="p1.png",
            page_quality={"unit": "image_pixels"},
        )
        need = _need_for(
            db, case, scope=_scope(fields=["remarks_amount"], currency="USD", value_type="money")
        )
        db.flush()
        first = retriever.open_targeted_run(
            db,
            document=case.document,
            revision=case.revision,
            need=need,
            attempt=1,
            parent_run_id=None,
            page_scope=[1],
        )
        db.flush()
        assert first.attempt == 1
        assert first.parent_run_id == case.run.id  # 显式传基线 run（不吃 claim_run 的默认）
        assert first.idempotency_key == retriever.retarget_idempotency_key(
            need, case.document, case.revision, 1
        )
        assert len(first.idempotency_key) <= 64
        # attempt **自己算**：同 (need, doc, revision) 已有 1 次 ⇒ 下次是 2
        assert retriever._next_attempt(db, need=need, document=case.document, revision=case.revision) == 2
        assert (
            retriever._parent_run_id(db, need=need, document=case.document, revision=case.revision)
            == first.id
        )
        # 幂等键重放：同 attempt 再开一次 ⇒ 命中既有行（零新行）
        before = _count(db, OcrRun)
        replay = retriever.open_targeted_run(
            db,
            document=case.document,
            revision=case.revision,
            need=need,
            attempt=1,
            parent_run_id=None,
            page_scope=[1],
        )
        db.flush()
        assert replay.id == first.id
        assert _count(db, OcrRun) == before
        # attempt=2 ⇒ 新行，parent 指向同 need 的上次 targeted（parent 链）
        second = retriever.open_targeted_run(
            db,
            document=case.document,
            revision=case.revision,
            need=need,
            attempt=2,
            parent_run_id=first.id,
            page_scope=[1],
        )
        db.flush()
        assert second.id != first.id and second.attempt == 2
        assert second.parent_run_id == first.id
        assert retriever._next_attempt(db, need=need, document=case.document, revision=case.revision) == 3
        # 无 hint 的区域转写 ⇒ bbox 全 NULL（**不伪造定位**）且 span ordinal 偏移
        created = retriever.persist_region_spans(
            db,
            revision=case.revision,
            pages_by_no={1: case.pages[0]},
            run=second,
            evidence=[
                retriever.RegionEvidence(
                    page_no=1, field_key="remarks_amount", text="USD 6,000.00", bbox=None
                )
            ],
        )
        db.flush()
        span = created[1][0]
        assert span.text == "USD 6,000.00"
        assert (span.bbox_left, span.bbox_top, span.bbox_right, span.bbox_bottom) == (
            None,
            None,
            None,
            None,
        )
        assert span.bbox_source is None
        assert int(span.ordinal) == 1  # 该页已有 ordinal=0 的行 ⇒ 新 span 从 1 开始
        later = retriever.persist_region_spans(
            db,
            revision=case.revision,
            pages_by_no={1: case.pages[0]},
            run=second,
            evidence=[
                retriever.RegionEvidence(
                    page_no=1, field_key="remarks_amount", text="USD 6,000.00", bbox=None
                )
            ],
        )
        db.flush()
        assert int(later[1][0].ordinal) == 2  # 同页再次追加 ⇒ 偏移生效（不被指纹吞掉）
        assert later[1][0].span_fingerprint != span.span_fingerprint
    finally:
        db.close()


# ============================================================================
# D 开关 / 接线 / 守卫（含植入探针反证）
# ============================================================================


def test_d1_off_mode_touches_nothing_not_even_the_session() -> None:
    """⑪ ``off`` ⇒ 一次 DB 都不碰（**零读零写零 LLM**）。"""

    class Exploding:
        def __getattr__(self, name):
            raise AssertionError(f"off 档不许碰 session（属性 {name} 被访问）")

    task = SimpleNamespace(id=uuid.uuid4(), feature_flags_snapshot=_flags(mode="off"))
    assert (
        retriever.retrieve_for_task(
            Exploding(), tenant_id=uuid.uuid4(), task=task, documents=[]
        )
        is None
    )
    assert retriever.resolve_retriever_mode(_flags(mode="off")) == retriever.MODE_OFF
    assert retriever.resolve_retriever_mode({}) == retriever.MODE_OFF
    assert retriever.resolve_retriever_mode(_flags(mode="on", kill_switch=True)) == retriever.MODE_OFF
    assert retriever.resolve_retriever_mode(_flags(mode="shadow")) == retriever.MODE_SHADOW
    assert retriever.resolve_retriever_mode(_flags(mode="canary")) == retriever.MODE_LIVE
    assert retriever.RETRIEVER_MODE_KEY == planner.PLANNER_MODE_KEY == "review.evidence_plan_v2_mode"


def test_d2_shadow_is_read_only_dry_run(world: World) -> None:
    """⑪ ``shadow`` 只读：零 run / 零候选 / 零 LLM / 零 VLM，只把计划并入 ``plan.stats``。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="shadow", lines={1: [MONEY_LINE]})
        need = _need_for(
            db,
            case,
            scope=_scope(fields=["remarks_amount"], currency="USD", value_type="money", canonical=["共计美元"]),
        )
        db.flush()
        before_runs = _count(db, OcrRun)
        before_candidates = _count(db, FactCandidate)
        before_spans = _count(db, EvidenceSpan)
        llm = RetrieverLLM()
        outcome = _run_need(
            db,
            document=case.document,
            revision=case.revision,
            need=need,
            llm=llm,
            mode=retriever.MODE_SHADOW,
        )
        db.flush()
        assert llm.calls == []
        assert outcome.dry_run is True
        # 只读层（①②④）可以给出**只读结论**；关键在于零写、零 LLM、零 absent
        assert outcome.status == retriever.STATUS_PRESENT
        assert outcome.status != retriever.STATUS_ABSENT
        assert outcome.run_id is None
        assert outcome.cost.llm_calls == 0 and outcome.cost.vlm_calls == 0
        assert _count(db, OcrRun) == before_runs
        assert _count(db, FactCandidate) == before_candidates
        assert _count(db, EvidenceSpan) == before_spans

        # 未命中的 need：shadow 一律 ``dry_run`` / not_found（**绝不** absent）
        other_need = _need_for(
            db,
            case,
            need_key="need.t.shadow_miss",
            scope=_scope(fields=["no_such_field"], value_type="money"),
        )
        db.flush()
        miss = _run_need(
            db,
            document=case.document,
            revision=case.revision,
            need=other_need,
            llm=RetrieverLLM(),
            mode=retriever.MODE_SHADOW,
        )
        db.flush()
        assert miss.status == retriever.STATUS_NOT_FOUND
        assert miss.reason == "dry_run"
        assert miss.run_id is None
        assert any(note.startswith("dry_run:") for note in miss.notes)
        assert _count(db, OcrRun) == before_runs

        # 任务级：shadow 也不写 run，只把账并入 plan.stats
        task = SimpleNamespace(
            id=uuid.uuid4(),
            feature_flags_snapshot=_flags(mode="shadow"),
            pipeline_snapshot=None,
        )
        plan_result = SimpleNamespace(plan_id=case.plan.id)
        task_outcome = retriever.retrieve_for_task(
            db,
            tenant_id=world.tenant_a,
            task=task,
            documents=[case.document],
            plan_result=plan_result,
            llm=RetrieverLLM(),
        )
        db.flush()
        assert task_outcome is not None and task_outcome.mode == retriever.MODE_SHADOW
        assert task_outcome.run_ids == ()
        assert _count(db, OcrRun) == before_runs
        db.refresh(case.plan)
        stats = case.plan.stats or {}
        assert stats[retriever.RETRIEVAL_STATS_KEY]["shadow"] is True
        assert stats[retriever.RETRIEVAL_STATS_KEY]["cost"]["llm_calls"] == 0
    finally:
        db.close()


def test_d3_live_never_writes_legacy_columns_and_never_projects(world: World) -> None:
    """② 绝不写旧列：**SQL 捕获**（真牙）+ 行快照 + AST 守卫三重取证。

    ``projection.project_document`` 打桩是**没有牙**的（检索器根本不 import 它 ⇒ 永不触发）；
    真正的守卫是：① 模块级不 import 投影模块（``test_d5`` 的 AST 断言）；② 运行期
    **一条 UPDATE documents 都不发**（本用例的 SQL 捕获）；③ 旧列值逐字不变。
    """

    from sqlalchemy import event

    from app.database import engine as _engine

    statements: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(str(statement))

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="legacy", lines={1: [MONEY_LINE]})
        case.document.extracted_fields = {"keep": "me"}
        case.document.ocr_text = "旧正文"
        case.document.ocr_layout = {"version": 1}
        db.flush()
        need = _need_for(
            db, case, scope=_scope(fields=["remarks_amount"], currency="USD", value_type="money")
        )
        db.flush()
        event.listen(_engine, "before_cursor_execute", _capture)
        try:
            task = SimpleNamespace(
                id=uuid.uuid4(),
                feature_flags_snapshot=_flags(mode="on"),
                pipeline_snapshot=None,
            )
            outcome = retriever.retrieve_for_task(
                db,
                tenant_id=world.tenant_a,
                task=task,
                documents=[case.document],
                plan_result=SimpleNamespace(plan_id=case.plan.id),
                llm=RetrieverLLM(),
            )
            db.flush()
        finally:
            event.remove(_engine, "before_cursor_execute", _capture)
        assert outcome is not None and outcome.needs[0].status == retriever.STATUS_PRESENT
        lowered = [statement.strip().lower() for statement in statements]
        # 捕获本身有牙：本次运行确实发过 UPDATE（ocr_runs / extraction_plans 的账）
        assert any(statement.startswith("update") for statement in lowered)
        # 但**没有一条**碰 documents（更没有碰旧列）
        assert [s for s in lowered if s.startswith("update documents")] == []
        for token in ev.LEGACY_PROJECTION_FORBIDDEN_NAMES:
            assert [s for s in lowered if token in s] == [], token
        db.refresh(case.document)
        assert case.document.extracted_fields == {"keep": "me"}
        assert case.document.ocr_text == "旧正文"
        assert case.document.ocr_layout == {"version": 1}
    finally:
        db.close()


def test_d4_wiring_is_a_single_hook_between_stage1_and_stage2(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """③ 接线唯一：阶段1 之后、阶段2 之前一个 hook；失败只降级（审查不被打断）。"""

    source = Path(review_service.__file__).read_text(encoding="utf-8")
    assert source.count("_retrieve_evidence_for_task(db, tenant_id, task, docs, plan_result)") == 1
    # E5.1 的接线点仍是唯一且**短语未变**（既有断言 test_c1 依赖这个子串）
    assert source.count("_plan_evidence_for_task(db, tenant_id, task)") == 1
    tree = ast.parse(source)
    pipeline = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_run_review_pipeline"
    )
    calls = [
        node
        for node in ast.walk(pipeline)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_retrieve_evidence_for_task"
    ]
    assert len(calls) == 1
    stage1 = next(
        node
        for node in ast.walk(pipeline)
        if isinstance(node, ast.For)
        and any(
            isinstance(inner, ast.Call)
            and isinstance(inner.func, ast.Name)
            and inner.func.id == "ocr_stage_for_doc"
            for inner in ast.walk(node)
        )
    )
    assert calls[0].lineno > stage1.lineno

    calls_seen: list[dict] = []

    def fake_retrieve(db, *, tenant_id, task, documents, plan_result=None, mode=None, **kwargs):
        calls_seen.append(
            {"mode": mode, "docs": len(documents), "plan": plan_result, "llm": kwargs.get("llm")}
        )
        return SimpleNamespace(mode=mode or "live", run_ids=())

    client_calls: list[str] = []
    sentinel = object()

    def fake_client():
        client_calls.append("called")
        return sentinel

    monkeypatch.setattr(ocr_task_service, "get_llm_client_safe", fake_client)
    monkeypatch.setattr(retriever, "retrieve_for_task", fake_retrieve)
    db = session_for(world.tenant_a)
    try:
        off_task = SimpleNamespace(id=uuid.uuid4(), feature_flags_snapshot=_flags(mode="off"))
        review_service._retrieve_evidence_for_task(db, world.tenant_a, off_task, [], None)
        assert calls_seen[-1]["mode"] == retriever.MODE_OFF
        assert calls_seen[-1]["llm"] is None
        assert client_calls == []  # off 档连 client 都不取（零副作用）

        on_task = SimpleNamespace(id=uuid.uuid4(), feature_flags_snapshot=_flags(mode="on"))
        review_service._retrieve_evidence_for_task(db, world.tenant_a, on_task, [], None)
        assert calls_seen[-1]["llm"] is sentinel  # **注入** client（③⑤⑥ 才可达）
        assert client_calls == ["called"]

        # 取不到 client ⇒ llm=None（如实降级，不冒充供应商故障）
        monkeypatch.setattr(ocr_task_service, "get_llm_client_safe", lambda: None)
        review_service._retrieve_evidence_for_task(db, world.tenant_a, on_task, [], None)
        assert calls_seen[-1]["llm"] is None

        def boom(*args, **kwargs):
            raise RuntimeError("retriever down")

        monkeypatch.setattr(retriever, "retrieve_for_task", boom)
        assert review_service._retrieve_evidence_for_task(db, world.tenant_a, on_task, [], None) is None
    finally:
        db.close()


def test_d5_guards_zero_business_vocabulary_and_zero_banned_imports() -> None:
    """⑦ 零业务词表 + 零禁用 import + 零旧列名 + 零 ``CanonicalFact``（**植入探针反证**）。"""

    retriever_path = Path(retriever.__file__)
    reader_path = Path(vision.__file__)
    for path in (retriever_path, reader_path):
        # 判定函数里的字符串常量不得出现 CJK（业务词表零命中）；模块级"表"同样零命中
        assert _cjk_literals(path) == [], path.name
        # 禁用 import：旧写路径 / 历史硬编码模块
        banned = {
            "evidence_projection",
            "ocr_task_service",
            "review_service",
            "contract_service",
            "database",
            "graph_review_service",
            "doc_normalizer",
            "file_classifier",
            "seed_rules",
        }
        offenders = [
            name
            for name in _imported_modules(path)
            if any(bad in name for bad in banned)
        ]
        assert offenders == [], (path.name, offenders)
        # 旧投影列名零命中
        assert _names_used(path) & set(ev.LEGACY_PROJECTION_FORBIDDEN_NAMES) == set()
        # 旧写函数零命中
        assert "project_document" not in _names_used(path)
    # ``CanonicalFact``：E5.2 **零**（AST 证据：连读都不读 ⇒ 运行期计数不变由 C2 用例取证）
    assert "CanonicalFact" not in _names_used(retriever_path)
    assert "CanonicalFact" not in _names_used(reader_path)
    # 单一来源：窗口切分只有 ocr_service 一份实现
    assert retriever.iter_prompt_windows is ocr_service.iter_prompt_windows
    assert retriever.PROMPT_WINDOW_LIMIT == ocr_service.PROMPT_WINDOW_LIMIT
    assert retriever.gate is gate
    assert retriever.UNIT_PDF_POINTS == ingest.PageMaterial(page_no=1).unit
    assert retriever.UNIT_PDF_POINTS == ocr_service.UNIT_PDF_POINTS
    assert retriever.UNIT_IMAGE_PIXELS == ocr_service.UNIT_IMAGE_PIXELS
    assert retriever.UNIT_NONE == ocr_service.UNIT_NONE
    assert retriever.DEFAULT_PAGE_DPI == ocr_service.PDF_RENDER_DPI

    # ---- 植入探针反证：守卫真的看得见违规写法 ----
    probe = _TEST_DIR / "_e52_guard_probe.py"
    probe.write_text(
        "# -*- coding: utf-8 -*-\n"
        "import logging\n"
        "from .evidence_projection import project_document\n"
        "logger = logging.getLogger(__name__)\n"
        "LAYER_WORDS = ('共计美元', '价税合计')\n"
        "class Ledger:\n"
        "    TABLE = {'currency': '美元'}\n"
        "def _split_value(raw, view):\n"
        "    if raw == '共计美元':\n"
        "        return {'amount': 1.0}\n"
        "    logger.warning('区域重读失败')\n"
        "    raise ValueError('非法取值：共计美元')\n"
        "def crop_page_image(document, fact):\n"
        "    document.ocr_text = '中文词表'\n"
        "    row = CanonicalFact(field_key='x')\n"
        "    project_document(document)\n"
        "    return row\n",
        encoding="utf-8",
    )
    try:
        # 词表藏进**任意**函数（白名单之外）也必须被抓；类属性表同样要抓
        assert "共计美元" in _cjk_literals(probe)
        assert "价税合计" in _cjk_literals(probe)
        assert "美元" in _cjk_literals(probe)
        flagged = _cjk_literals(probe)
        assert {"共计美元", "价税合计", "美元", "中文词表"} <= set(flagged)
        # 诊断信息（logger / raise 消息）不是词表
        assert "区域重读失败" not in flagged
        assert "非法取值：共计美元" not in flagged
        assert _cjk_literals(retriever_path) == []
        assert _cjk_literals(reader_path) == []
        assert any("evidence_projection" in name for name in _imported_modules(probe))
        assert "ocr_text" in _names_used(probe)
        assert "CanonicalFact" in _names_used(probe)
        assert "project_document" in _names_used(probe)
    finally:
        probe.unlink(missing_ok=True)


def test_d6_frozen_assertions_and_new_prompt_keys() -> None:
    """五个冻结断言**全部不得改**；新增提示词键 4 个且 **COMPILER_PROMPT_KEYS 仍 12**。"""

    from app.models import evidence as models

    assert len(MODE_KEYS) == 10
    assert retriever.RETRIEVER_MODE_KEY in MODE_KEYS
    assert len(models.EVIDENCE_TABLES) == 10
    assert len(models.EVIDENCE_APPEND_ONLY_TABLES) == 5
    assert len(models.EVIDENCE_MUTABLE_TABLES) == 5
    assert len(models.EVIDENCE_IMMUTABLE_MODELS) == 5
    assert len(COMPILER_PROMPT_KEYS) == 12
    for key in (
        "evidence_retriever.recall.system",
        "evidence_retriever.recall.user",
        "evidence_retriever.region.system",
        "evidence_retriever.region.user",
    ):
        assert key in PROMPT_TEMPLATES and key in PROMPT_META, key
    assert retriever.RECALL_PROMPT_KEYS == (
        "evidence_retriever.recall.system",
        "evidence_retriever.recall.user",
    )
    assert vision.REGION_PROMPT_KEYS == (
        "evidence_retriever.region.system",
        "evidence_retriever.region.user",
    )
    # 提示词里的占位符都在 ``_render`` 的取值表里（缺了只会渲染成空串，但不得少注册）
    assert "{lines}" in PROMPT_TEMPLATES[retriever.RECALL_USER_KEY]
    assert "{semantic_query}" in PROMPT_TEMPLATES[retriever.RECALL_USER_KEY]
    assert "{need_key}" in PROMPT_TEMPLATES[vision.REGION_USER_KEY]


def test_d6b_cross_tenant_documents_are_skipped(world: World) -> None:
    """防御：调用方传了别的租户的文档 ⇒ 直接跳过（绝不跨租户写证据行）。"""

    db = session_for(world.tenant_a)
    try:
        own = _case(db, world.tenant_a, world.contract_a, tag="own-tenant", lines={1: [MONEY_LINE]})
        need = _need_for(
            db,
            own,
            scope=_scope(fields=["remarks_amount"], currency="USD", value_type="money"),
        )
        db.flush()
        before = _count(db, OcrRun)
        # 别的租户的文档（只作为"被传错的对象"出现；跳过判据必须在碰它之前生效）
        foreign = SimpleNamespace(
            id=uuid.uuid4(), tenant_id=world.tenant_b, file_path=None, file_name="foreign.pdf"
        )
        task = SimpleNamespace(
            id=uuid.uuid4(), feature_flags_snapshot=_flags(mode="on"), pipeline_snapshot=None
        )
        outcome = retriever.retrieve_for_task(
            db,
            tenant_id=world.tenant_a,
            task=task,
            documents=[foreign, own.document],
            plan_result=SimpleNamespace(plan_id=own.plan.id),
            llm=RetrieverLLM(),
        )
        db.flush()
        assert outcome is not None
        assert outcome.needs  # 本租户的文档确实被检索了
        assert all(item.document_id == own.document.id for item in outcome.needs)
        assert need.id is not None
        runs = list(
            db.execute(select(OcrRun).where(OcrRun.tenant_id == world.tenant_b)).scalars()
        )
        assert runs == []
        assert _count(db, OcrRun) > before  # 本租户的 run 照常
    finally:
        db.close()


def test_d7_non_llm_query_source_is_treated_as_never_searched(world: World) -> None:
    """⑪ ``query_source != "llm"`` ⇒ ③⑥ 不跑且**不得 absent**（E5.1 登记的读点）。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="fallback", lines={1: ["无关文本"]})
        need = _need_for(
            db,
            case,
            scope=_scope(
                fields=["remarks_amount"], value_type="money", query_source="rule_text_fallback"
            ),
        )
        db.flush()
        llm = RetrieverLLM(replies=[{"hits": [{"line_id": "p1l0"}]}])
        outcome = _run_need(db, document=case.document, revision=case.revision, need=need, llm=llm)
        db.flush()
        assert llm.calls == []  # 规则原文兜底的查询**不允许**进语义层
        assert any(note.endswith("query_source_not_llm") for note in outcome.notes)
        assert outcome.status == retriever.STATUS_NOT_FOUND
        assert outcome.status != retriever.STATUS_ABSENT
    finally:
        db.close()


# ============================================================================
# E 组：独立审查 6 项阻塞 + 7 项一并修的回归（每条都有独立探针形态）
# ============================================================================


def test_e1_legacy_field_hit_never_absent_and_counts_are_field_scoped(world: World) -> None:
    """② legacy 投影：**字段级**命中 ⇒ 永不 absent；全修订计数与字段级计数分开。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="e1", lines={1: ["无关文本"]})
        make_candidate(
            db,
            case.document,
            case.revision,
            case.run,
            field_key="unrelated_field",  # 别的字段的 legacy 行：不算本 need 的检索面
            body="legacy 别的字段",
            normalized_value={"value": 1},
            page_no=1,
            origin="legacy_projection",
        )
        make_candidate(
            db,
            case.document,
            case.revision,
            case.run,
            field_key="remarks_amount",  # 本 need 的 legacy 行：字段级命中
            body="legacy 本字段",
            normalized_value={"amount": 1.0},
            page_no=1,
            origin="legacy_projection",
        )
        need = _need_for(
            db, case, scope=_scope(fields=["remarks_amount"], currency="USD", value_type="money")
        )
        db.flush()
        outcome = _run_need(
            db,
            document=case.document,
            revision=case.revision,
            need=need,
            llm=RetrieverLLM(replies=[{"hits": []}, {"hits": []}]),
        )
        db.flush()
        assert outcome.status == retriever.STATUS_NOT_FOUND
        assert outcome.reason == "legacy_projection_only"
        assert outcome.status != retriever.STATUS_ABSENT
        assert outcome.legacy_skipped == 2  # 全修订 legacy 行（如实记账）
        assert outcome.legacy_field_hits == 1  # 只有本 need 的字段算数
        assert outcome.proof is None  # 没走到"穷尽裁决"
    finally:
        db.close()


def test_e2_need_without_declared_scope_is_never_absent(world: World) -> None:
    """② 没有任何可对账的检索面（``fields==[]`` 且无本体名）⇒ ``not_found``，绝不 absent。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="e2", lines={1: ["无关文本"]})
        need = make_need(
            db,
            case.plan,
            need_key="need.e2.noscope",
            semantic_query="找点什么（没有声明字段）",
            object_scope=_scope(fields=[], currency=None, value_type="money"),
            fact_type="money",
        )
        db.flush()
        assert retriever.view_of(need).terms == ()
        outcome = _run_need(
            db,
            document=case.document,
            revision=case.revision,
            need=need,
            llm=RetrieverLLM(replies=[{"hits": []}, {"hits": []}]),
        )
        db.flush()
        assert outcome.status == retriever.STATUS_NOT_FOUND
        assert outcome.reason == "no_declared_scope"
        assert outcome.status != retriever.STATUS_ABSENT
    finally:
        db.close()


def test_e3_gate_conflict_escalates_with_conflict_unresolved(world: World) -> None:
    """③ 层穷尽后该槽有门冲突 ⇒ ``escalated(conflict_unresolved)``（六值码的生产者）。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="e3", lines={1: ["无关文本"]})
        # 真门：同一字段两页异值 ⇒ 门⑤ 报 multi_page_value_conflict
        case2 = _case(
            db, world.tenant_a, world.contract_a, tag="e3b", page_count=2, lines={1: ["甲"], 2: ["乙"]}
        )
        make_candidate(
            db,
            case2.document,
            case2.revision,
            case2.run,
            field_key="remarks_amount",
            body="USD 1.00",
            normalized_value={"amount": 1.0, "currency": "USD"},
            page_no=1,
        )
        make_candidate(
            db,
            case2.document,
            case2.revision,
            case2.run,
            field_key="remarks_amount",
            body="USD 2.00",
            normalized_value={"amount": 2.0, "currency": "USD"},
            page_no=2,
        )
        db.flush()
        result = gate.evaluate_document(
            revision=case2.revision,
            run=case2.run,
            pages=case2.pages,
            spans=case2.spans,
            candidates=list(
                db.execute(
                    select(FactCandidate).where(FactCandidate.ocr_run_id == case2.run.id)
                ).scalars()
            ),
            page_texts={1: "甲", 2: "乙"},
        )
        conflict_pairs = [(item.field_key, item.values) for item in result.conflicts]
        case2.run.stats = {gate.QUALITY_STATS_KEY: result.as_stats()}
        db.flush()
        need = _need_for(
            db,
            case2,
            need_key="need.e3.conflict",
            scope=_scope(fields=["no_such_field"], value_type="money"),
        )
        db.flush()
        outcome = _run_need(
            db,
            document=case2.document,
            revision=case2.revision,
            need=need,
            llm=RetrieverLLM(replies=[{"hits": []}, {"hits": []}]),
        )
        db.flush()
        assert conflict_pairs == [("remarks_amount", ("USD 1.00", "USD 2.00"))], conflict_pairs
        # 冲突在**别的字段**上 ⇒ 不赖到这条 need 头上
        assert outcome.status != retriever.STATUS_ESCALATED or outcome.reason != "conflict_unresolved"
        # 同一份文档、换成**冲突字段**的 need ⇒ 必须升级（不是"票面没有"）
        conflict_need = _need_for(
            db,
            case2,
            need_key="need.e3.conflict2",
            scope=_scope(fields=["remarks_amount"], value_type="money"),
        )
        db.flush()
        conflict_outcome = _run_need(
            db,
            document=case2.document,
            revision=case2.revision,
            need=conflict_need,
            llm=RetrieverLLM(replies=[{"hits": []}, {"hits": []}]),
        )
        db.flush()
        assert conflict_outcome.status == retriever.STATUS_ESCALATED
        assert conflict_outcome.reason == "conflict_unresolved"
    finally:
        db.close()


def test_e4_illegible_residue_escalates_with_illegible_unrecoverable(world: World) -> None:
    """③ 该槽有 ``illegible``/``unprocessed`` 残留 ⇒ ``escalated(illegible_unrecoverable)``。"""

    db = session_for(world.tenant_a)
    try:
        for status in ("illegible", "unprocessed"):
            case = _case(db, world.tenant_a, world.contract_a, tag=f"e4-{status}", lines={1: ["无关文本"]})
            make_candidate(
                db,
                case.document,
                case.revision,
                case.run,
                field_key="remarks_amount",
                body="看不清",
                status=status,
                page_no=1,
            )
            need = _need_for(
                db,
                case,
                need_key=f"need.e4.{status}",
                scope=_scope(fields=["remarks_amount"], value_type="money"),
            )
            db.flush()
            outcome = _run_need(
                db,
                document=case.document,
                revision=case.revision,
                need=need,
                llm=RetrieverLLM(replies=[{"hits": []}, {"hits": []}]),
            )
            db.flush()
            assert outcome.status == retriever.STATUS_ESCALATED, status
            assert outcome.reason == "illegible_unrecoverable", status
            assert outcome.status != retriever.STATUS_ABSENT
    finally:
        db.close()


def test_e5_every_escalation_reason_has_a_producer(world: World) -> None:
    """③ ``ESCALATION_REASONS`` **每个码都有真实生产者**（否则就是装饰）。"""

    db = session_for(world.tenant_a)
    try:
        produced: dict[str, str] = {}

        # budget_exhausted
        case = _case(db, world.tenant_a, world.contract_a, tag="e5-budget", lines={1: ["甲"]})
        knobs = dict(retriever.BUDGET_DEFAULTS)
        knobs[retriever.MAX_LLM_CALLS_PER_NEED_KNOB] = 0
        outcome = _run_need(
            db,
            document=case.document,
            revision=case.revision,
            need=_need_for(db, case, need_key="need.e5.a", scope=_scope(fields=["a"], value_type="money")),
            llm=RetrieverLLM(replies=[{"hits": []}]),
            knobs=knobs,
        )
        produced["budget_exhausted"] = outcome.reason

        # provider_failure
        case = _case(db, world.tenant_a, world.contract_a, tag="e5-provider", lines={1: ["甲"]})
        outcome = _run_need(
            db,
            document=case.document,
            revision=case.revision,
            need=_need_for(db, case, need_key="need.e5.b", scope=_scope(fields=["a"], value_type="money")),
            llm=RetrieverLLM(fail_from=0),
        )
        produced["provider_failure"] = outcome.reason

        # window_incomplete（窗口跑不完：⑥ 第 2 窗失败）
        long_line = "备注 " + "说明占位文字 " * 700 + " 尾部 USD 7,777.00"
        case = _case(db, world.tenant_a, world.contract_a, tag="e5-window", lines={1: [long_line]})
        outcome = _run_need(
            db,
            document=case.document,
            revision=case.revision,
            need=_need_for(db, case, need_key="need.e5.c", scope=_scope(fields=["a"], value_type="money")),
            llm=RetrieverLLM(fail_from=3),
        )
        assert "window_incomplete" in outcome.escalations
        produced["window_incomplete"] = "in-escalations"

        # geometry_unavailable（图页却定位不到）
        case = _case(
            db,
            world.tenant_a,
            world.contract_a,
            tag="e5-geometry",
            lines={1: ["模糊"]},
            render_kind="raster",
            image_ref="../escape.png",
            page_quality={"unit": "image_pixels"},
        )
        make_span(
            db,
            case.revision,
            case.pages[0],
            run=case.run,
            ordinal=1,
            body="更模糊",
            bbox=(10.0, 40.0, 200.0, 60.0),
            confidence=0.2,
        )
        outcome = _run_need(
            db,
            document=case.document,
            revision=case.revision,
            need=_need_for(db, case, need_key="need.e5.d", scope=_scope(fields=["a"], value_type="money")),
            llm=RetrieverLLM(replies=[{"hits": []}]),
        )
        produced["geometry_unavailable"] = outcome.reason

        # conflict_unresolved
        case = _case(
            db, world.tenant_a, world.contract_a, tag="e5-conflict", page_count=2, lines={1: ["甲"], 2: ["乙"]}
        )
        for page_no, value in ((1, "USD 1.00"), (2, "USD 2.00")):
            make_candidate(
                db,
                case.document,
                case.revision,
                case.run,
                field_key="remarks_amount",
                body=value,
                normalized_value={"amount": float(value.split()[1]), "currency": "USD"},
                page_no=page_no,
            )
        db.flush()
        result = gate.evaluate_document(
            revision=case.revision,
            run=case.run,
            pages=case.pages,
            spans=case.spans,
            candidates=list(
                db.execute(select(FactCandidate).where(FactCandidate.ocr_run_id == case.run.id)).scalars()
            ),
            page_texts={1: "甲", 2: "乙"},
        )
        case.run.stats = {gate.QUALITY_STATS_KEY: result.as_stats()}
        db.flush()
        outcome = _run_need(
            db,
            document=case.document,
            revision=case.revision,
            need=_need_for(
                db, case, need_key="need.e5.e", scope=_scope(fields=["remarks_amount"], value_type="money")
            ),
            llm=RetrieverLLM(replies=[{"hits": []}, {"hits": []}]),
        )
        produced["conflict_unresolved"] = outcome.reason

        # illegible_unrecoverable
        case = _case(db, world.tenant_a, world.contract_a, tag="e5-illegible", lines={1: ["甲"]})
        make_candidate(
            db,
            case.document,
            case.revision,
            case.run,
            field_key="remarks_amount",
            body="看不清",
            status="illegible",
            page_no=1,
        )
        outcome = _run_need(
            db,
            document=case.document,
            revision=case.revision,
            need=_need_for(
                db, case, need_key="need.e5.f", scope=_scope(fields=["remarks_amount"], value_type="money")
            ),
            llm=RetrieverLLM(replies=[{"hits": []}, {"hits": []}]),
        )
        produced["illegible_unrecoverable"] = outcome.reason

        assert set(produced) == set(retriever.ESCALATION_REASONS), produced
        assert produced["budget_exhausted"] == "budget_exhausted"
        assert produced["provider_failure"] == "provider_failure"
        assert produced["geometry_unavailable"] == "geometry_unavailable"
        assert produced["conflict_unresolved"] == "conflict_unresolved"
        assert produced["illegible_unrecoverable"] == "illegible_unrecoverable"
    finally:
        db.close()


def test_e6_newer_failed_base_run_without_quality_blocks_exhaustive(world: World) -> None:
    """③ R2：更新的基线 run 没跑门（或失败）⇒ **不穷尽**、不 absent（陈旧质量不得掩蔽）。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="e6", lines={1: ["无关文本"]})
        # 更新的基线 run（另一个事务 ⇒ created_at 更晚）：failed 且**没有** stats.quality
        make_run(
            db,
            case.document,
            case.revision,
            run_kind="scanned_ocr",
            status="failed",
            # 相对**基线 run 的时间**取更晚（DB 时钟与 Python 时钟不同源，不能混用）
            created_at=case.run.created_at + timedelta(seconds=5),
        )
        db.flush()
        need = _need_for(db, case, scope=_scope(fields=["remarks_amount"], value_type="money"))
        db.flush()
        assert retriever.quality_run(db, case.revision) is None
        assert retriever.base_run(db, case.revision).run_kind == "scanned_ocr"
        outcome = _run_need(
            db,
            document=case.document,
            revision=case.revision,
            need=need,
            llm=RetrieverLLM(replies=[{"hits": []}, {"hits": []}]),
        )
        db.flush()
        assert outcome.status == retriever.STATUS_NOT_FOUND
        assert outcome.reason != "exhausted"
        assert outcome.status != retriever.STATUS_ABSENT
        assert outcome.proof is not None
        assert outcome.proof.quality_stats_present is False
        assert outcome.proof.no_runtime_faults is False  # 失败的基线 run 可见
        assert outcome.proof.exhaustive is False
    finally:
        db.close()


def test_e7_missing_client_is_recorded_honestly_not_as_provider_failure(world: World) -> None:
    """③ 未接线 ⇒ ``client_unavailable``（独立原因码），**绝不复用** ``provider_failure``。"""

    db = session_for(world.tenant_a)
    try:
        # (a) 确定性层无命中 ⇒ not_found + client_unavailable（**不是** provider_failure）
        case = _case(db, world.tenant_a, world.contract_a, tag="e7", lines={1: ["无关文本"]})
        need = _need_for(
            db, case, scope=_scope(fields=["no_such_field"], value_type="money")
        )
        db.flush()
        outcome = _run_need(
            db, document=case.document, revision=case.revision, need=need, llm=None
        )
        db.flush()
        assert outcome.cost.llm_calls == 0 and outcome.cost.vlm_calls == 0
        assert "provider_failure" not in outcome.escalations
        assert outcome.status == retriever.STATUS_NOT_FOUND
        assert outcome.reason == "client_unavailable"
        assert "client_unavailable" in outcome.coverage.faults
        assert "client_unavailable" in outcome.notes
        assert "semantic:client_unavailable" in outcome.notes
        assert outcome.status != retriever.STATUS_ABSENT
        assert "client_unavailable" in retriever.RETRIEVER_ERROR_CODES
        assert outcome.proof is None  # 没走到"穷尽裁决"
        # (b) 确定性层命中（币种形态）时照样 present —— 没 client 只是 ③⑤⑥ 没跑
        hit_case = _case(db, world.tenant_a, world.contract_a, tag="e7b", lines={1: [MONEY_LINE]})
        hit_outcome = _run_need(
            db,
            document=hit_case.document,
            revision=hit_case.revision,
            need=_need_for(
                db,
                hit_case,
                need_key="need.e7.hit",
                scope=_scope(fields=["no_such_field"], currency="USD", value_type="money"),
            ),
            llm=None,
        )
        db.flush()
        assert hit_outcome.status == retriever.STATUS_PRESENT
        assert hit_outcome.layer == retriever.LAYER_KEYWORD
    finally:
        db.close()


def test_e8_line_cap_truncation_blocks_absent_and_read_marking(world: World) -> None:
    """③ ``>MAX_RECALL_LINES`` 行截断 ⇒ 不许当"读过"，更不许 absent。"""

    db = session_for(world.tenant_a)
    try:
        lines = [f"第{index:04d}行 无关内容" for index in range(retriever.MAX_RECALL_LINES + 50)]
        lines.append(MONEY_LINE)  # 值在安全阀之外（从未进入语义层）
        case = _case(db, world.tenant_a, world.contract_a, tag="e8", lines={1: lines})
        need = _need_for(db, case, scope=_scope(fields=["no_such_field"], value_type="money"))
        db.flush()
        outcome = _run_need(
            db,
            document=case.document,
            revision=case.revision,
            need=need,
            llm=RetrieverLLM(replies=[{"hits": []}, {"hits": []}, {"hits": []}]),
        )
        db.flush()
        assert retriever.MAX_RECALL_LINES == 200
        assert "page:lines_truncated" in outcome.notes
        assert "lines_truncated" in outcome.coverage.faults
        assert 1 not in outcome.coverage.read_pages  # 尾部没进语义层 ⇒ 不算读过
        assert outcome.status != retriever.STATUS_ABSENT
        if outcome.proof is not None:
            assert outcome.proof.exhaustive is False
            assert outcome.proof.no_runtime_faults is False
    finally:
        db.close()


def test_e9_escalation_log_records_each_escalation_with_cost(world: World) -> None:
    """③ 逐次升级记录 ``{from,to,reason_code,cost}``（≥2 次升级可归因）。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="e9", page_count=2, lines={1: ["甲"], 2: ["乙"]})
        make_span(
            db,
            case.revision,
            case.pages[1],
            run=case.run,
            ordinal=5,
            body="低置信行",
            bbox=(10.0, 40.0, 200.0, 60.0),
            confidence=0.2,
        )
        knobs = dict(retriever.BUDGET_DEFAULTS)
        knobs[retriever.MAX_LLM_CALLS_PER_NEED_KNOB] = 0
        need = _need_for(db, case, scope=_scope(fields=["a"], value_type="money"))
        db.flush()
        outcome = _run_need(
            db,
            document=case.document,
            revision=case.revision,
            need=need,
            llm=RetrieverLLM(replies=[{"hits": []}]),
            knobs=knobs,
        )
        db.flush()
        log = outcome.cost.escalation_log
        assert len(log) >= 2, log  # ≥2 次升级各记一条（不再只有去重码表）
        assert [item["reason_code"] for item in log].count("budget_exhausted") >= 1
        assert all(item["to"] == retriever.LAYER_ESCALATED for item in log)
        assert all(set(item["cost"]) for item in log)
        assert len({(item["from"], item["reason_code"]) for item in log}) >= 1
        assert outcome.run_id is not None
        run = db.execute(select(OcrRun).where(OcrRun.id == outcome.run_id)).scalar_one()
        assert len(run.stats[retriever.RETRIEVAL_STATS_KEY]["escalation_log"]) == len(log)
    finally:
        db.close()


def test_e10_run_ordering_is_time_order_not_uuid_order(world: World) -> None:
    """③ 同事务多条 targeted ⇒ 按 ``attempt`` 才是真时间序（父指针不许指错）。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="e10", lines={1: [MONEY_LINE]})
        need = _need_for(db, case, scope=_scope(fields=["remarks_amount"], value_type="money"))
        db.flush()
        runs = [
            retriever.open_targeted_run(
                db,
                document=case.document,
                revision=case.revision,
                need=need,
                attempt=attempt,
                parent_run_id=case.run.id,
                page_scope=[1],
            )
            for attempt in (1, 2, 3)
        ]
        db.flush()
        # 同事务 ⇒ created_at 完全相同；随机 uuid 排序会给出 [3,1,2] 这类错序
        assert len({run.created_at for run in runs}) == 1, "本用例要的就是同打平场景"
        assert [run.attempt for run in retriever._targeted_runs(db, document=case.document)] == [3, 2, 1]
        assert [run.attempt for run in retriever.runs_of_revision(db, case.revision)][:3] == [3, 2, 1]
        assert (
            retriever._parent_run_id(db, need=need, document=case.document, revision=case.revision)
            == runs[2].id
        )
        assert retriever._next_attempt(db, need=need, document=case.document, revision=case.revision) == 4
    finally:
        db.close()


def test_e11_two_candidate_writers_share_fingerprint_and_validation(world: World) -> None:
    """⑪ 两条候选写路径：指纹同源 + 入参校验同口径（不许漂移）。"""

    db = session_for(world.tenant_a)
    try:
        case = _case(db, world.tenant_a, world.contract_a, tag="e11", lines={1: [MONEY_LINE]})
        need = _need_for(
            db, case, scope=_scope(fields=["remarks_amount"], currency="USD", value_type="money")
        )
        db.flush()
        run_a = make_run(db, case.document, case.revision, run_kind="targeted_reread", status="done")
        run_b = make_run(db, case.document, case.revision, run_kind="targeted_reread", status="done")
        db.flush()
        via_ingest = ingest.persist_candidates(
            db,
            document=case.document,
            revision=case.revision,
            run=run_a,
            fields_by_page={1: {"remarks_amount": MONEY_LINE}},
            normalized_by_page={1: {"remarks_amount": {"amount": 1234.5, "currency": "USD"}}},
            fact_type_by_key={"remarks_amount": "money"},
            origin="llm_field_extract",
        )
        via_retriever = retriever.persist_evidence_items(
            db,
            document=case.document,
            revision=case.revision,
            run=run_b,
            items=[
                retriever.EvidenceItem(
                    field_key="remarks_amount",
                    raw_text=MONEY_LINE,
                    normalized_value={"amount": 1234.5, "currency": "USD"},
                    fact_type="money",
                    currency="USD",
                    page_no=1,
                    origin="llm_field_extract",
                )
            ],
        )
        db.flush()
        assert len(via_ingest) == 1 and len(via_retriever) == 1
        assert via_ingest[0].candidate_fingerprint == via_retriever[0].candidate_fingerprint
        # 入参校验同口径
        with pytest.raises(ValueError):
            retriever.persist_evidence_items(
                db,
                document=case.document,
                revision=case.revision,
                run=run_b,
                items=[
                    retriever.EvidenceItem(
                        field_key="x", raw_text="x", normalized_value={"text": "x"},
                        page_no=1, origin="not_an_origin",
                    )
                ],
            )
        with pytest.raises(ValueError):
            retriever.persist_evidence_items(
                db,
                document=case.document,
                revision=case.revision,
                run=run_b,
                items=[
                    retriever.EvidenceItem(
                        field_key="x", raw_text="x", normalized_value={"text": "x"},
                        page_no=1, origin="local_ocr", fact_type="not_a_type",
                    )
                ],
            )
    finally:
        db.close()


def test_e12_real_pdf_region_reread_produces_region_evidence(
    world: World, tmp_path: Path
) -> None:
    """① 真 PDF 经 ⑤ ⇒ 真的出区域证据（``targeted_reread`` + ``bbox_source=vlm_estimate``）。"""

    import fitz

    db = session_for(world.tenant_a)
    try:
        pdf_path = tmp_path / "reread.pdf"
        document = fitz.open()
        page = document.new_page(width=300.0, height=400.0)
        page.insert_text((30, 100), "label row")
        document.save(str(pdf_path))
        document.close()
        case = _case(
            db,
            world.tenant_a,
            world.contract_a,
            tag="e12",
            lines={1: ["模糊行"]},
            file_path=str(pdf_path),
        )
        make_span(
            db,
            case.revision,
            case.pages[0],
            run=case.run,
            ordinal=1,
            body="看不清的一行",
            bbox=(20.0, 80.0, 200.0, 110.0),
            confidence=0.2,
        )
        need = _need_for(
            db,
            case,
            need_key="need.e12.pdf",
            scope=_scope(fields=["remarks_amount"], currency="USD", value_type="money"),
        )
        db.flush()
        vlm = RetrieverLLM(
            replies=[
                {"hits": []},
                {"found": True, "text": MONEY_LINE, "bbox_hint": [2, 2, 60, 14]},
            ]
        )
        outcome = _run_need(db, document=case.document, revision=case.revision, need=need, llm=vlm)
        db.flush()
        assert outcome.status == retriever.STATUS_PRESENT, outcome.notes
        assert outcome.layer == retriever.LAYER_REGION
        assert outcome.cost.vlm_calls == 1 and outcome.cost.images == 1
        assert outcome.cost.image_pixels > 0
        run = db.execute(select(OcrRun).where(OcrRun.id == outcome.run_id)).scalar_one()
        assert run.run_kind == "targeted_reread"
        spans = list(
            db.execute(select(EvidenceSpan).where(EvidenceSpan.ocr_run_id == run.id)).scalars()
        )
        assert spans and spans[0].text == MONEY_LINE
        assert spans[0].bbox_source == "vlm_estimate"
        assert spans[0].bbox_left is not None and spans[0].bbox_right > spans[0].bbox_left
        assert run.config["dpi"] == vision.REGION_DPI
        candidates = list(
            db.execute(select(FactCandidate).where(FactCandidate.ocr_run_id == run.id)).scalars()
        )
        assert candidates and candidates[-1].origin == "vision_reread"
        assert candidates[-1].normalized_value == {"amount": 1234.5, "currency": "USD"}
        assert candidates[-1].source_span_ids == [str(spans[0].id)]
    finally:
        db.close()


# ============================================================================
# 守卫辅助（AST）
# ============================================================================


def _docstrings(tree: ast.AST) -> set[str]:
    values: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc:
                values.add(doc)
    return values


def _diagnostic_literals(node: ast.AST) -> set[int]:
    """``logger.*(...)`` 与 ``raise ...`` 里的字符串是诊断信息（指纹），不是"判定词表"。"""

    skip: set[int] = set()
    for inner in ast.walk(node):
        if (
            isinstance(inner, ast.Call)
            and isinstance(inner.func, ast.Attribute)
            and isinstance(inner.func.value, ast.Name)
            and inner.func.value.id == "logger"
        ):
            for argument in inner.args:
                if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                    skip.add(id(argument))
        if isinstance(inner, ast.Raise):
            for argument in ast.walk(inner):
                if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                    skip.add(id(argument))
    return skip


def _cjk_literals(path: Path) -> list[str]:
    """业务词表守卫：**全部函数/类体** + 模块级字符串表里的 CJK 字面量。

    只排除文档字符串与诊断信息（logger / raise 消息）；不再按"判定函数白名单"取子集——
    白名单之外藏一张词表同样是违规（守卫必须扫全）。
    """

    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = _docstrings(tree)
    skipped = _diagnostic_literals(tree)
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in docstrings or id(node) in skipped:
                continue
            if _has_cjk(node.value):
                out.append(node.value)
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        values = node.value
        elements: list[ast.expr] = []
        if isinstance(values, (ast.Tuple, ast.List, ast.Set)):
            elements = list(values.elts)
        elif isinstance(values, ast.Dict):
            elements = [*values.keys, *values.values]
        for element in elements:
            if isinstance(element, ast.Constant) and isinstance(element.value, str):
                if _has_cjk(element.value):
                    out.append(element.value)
    return out


def _imported_modules(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
    return names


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
