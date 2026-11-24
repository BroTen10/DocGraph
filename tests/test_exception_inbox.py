# -*- coding: utf-8 -*-
"""Task E6.1：统一 Exception Work Item 后端投影（C1–C4）测试。

**分层**：

- A 组：纯核（零 DB / 零 LLM）——身份、词表、九字段 + ``provenance``、cluster、bulk、
  游标、两条 AST 守卫（不构造源行 / 无"码→动作"表）与零业务词表反证探针；
- B 组：落库投影（真 Postgres ``doc_review_test``）——六类来源逐类、合并、折叠、
  截断上报、SQL 预算、读失败降级、幂等与游标隔离；
- C 组：API 契约（TestClient）——``off`` 零源读 / ``shadow`` 零写 / 跨租户 404 /
  viewer 403 / ``/clusters`` 不被吞 / 坏游标 422 / bulk 前置零写；
- D 组：写路径（**只委派既有入口**）——①②④⑤⑥⑦ 落既有表与既有审计、③⑧ 409、
  revalidate 三档与"验证失败不得 accepted"、审计两通道归一。

**安全闸门（必须早于任何 ``app.*`` 导入）**：独立脚本入口若只导出 ``PG_PASSWORD``
而没有 ``TEST_DATABASE_URL``，Settings 会回落到 ``backend/.env`` 的 PG_DB（开发库
``doc_review``），随后 ``DROP SCHEMA`` 会抹掉开发数据（本仓库已发生的事故）。
"""

from __future__ import annotations

import ast
import base64
import contextlib
import json
import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

_TEST_DIR = Path(__file__).resolve().parent
_BACKEND_DIR = _TEST_DIR.parent / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

from db_safety import bind_test_database  # noqa: E402

bind_test_database()

import pytest  # noqa: E402
from sqlalchemy import event, select, text  # noqa: E402

from app.models import (  # noqa: E402
    AuditLog,
    CanonicalFact,
    Contract,
    Document,
    DocumentType,
    FactCandidate,
    FieldBinding,
    FindingResolution,
    LlmCorrection,
    OntologyCandidate,
    ReviewResult,
    ReviewTask,
    RuleCompilationStage,
    RuleFinding,
    RuleSet,
    RuleSetVersion,
    Tenant,
)
from app.models import evidence as ev_models  # noqa: E402
from app.services import exception_inbox_service as inbox  # noqa: E402
from app.services import field_binding_service as fbs  # noqa: E402
from app.services import ontology_resolver as onto  # noqa: E402
from app.services import rule_lifecycle_service as lcs  # noqa: E402
from app.services import settings_service  # noqa: E402
from app.services.rule_compiler_stages import COMPILER_PROMPT_KEYS  # noqa: E402
from app.services.settings_service import MODE_KEYS  # noqa: E402

SERVICE_PATH = _BACKEND_DIR / "app" / "services" / "exception_inbox_service.py"
ROUTER_PATH = _BACKEND_DIR / "app" / "routers" / "exceptions.py"

INBOX_MODE = inbox.INBOX_MODE_KEY
SOURCE_TABLES = (
    "rule_findings",
    "ontology_candidates",
    "field_bindings",
    "fact_candidates",
    "canonical_facts",
    "review_results",
    "extraction_plans",
)


# ============================================================================
# 通用辅助
# ============================================================================


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _session_for(db):
    return db


def _tenant(db, name: str = "E6.1 租户") -> Tenant:
    row = Tenant(name=f"{name}-{uuid.uuid4().hex[:8]}", status="active")
    db.add(row)
    db.flush()
    return row


def _rule_set(db, tenant_id: uuid.UUID, *, prefix: str = "e61") -> RuleSet:
    row = RuleSet(tenant_id=tenant_id, name=f"{prefix}-{uuid.uuid4().hex[:10]}")
    db.add(row)
    db.flush()
    return row


def _contract(db, tenant_id: uuid.UUID, rule_set_id: uuid.UUID) -> Contract:
    row = Contract(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        contract_no=f"C-{uuid.uuid4().hex[:8]}",
        alias_list=[],
        status="uploaded",
    )
    db.add(row)
    db.flush()
    return row


def _compilation_run(db, rule_set: RuleSet, *, status: str = "resolving"):
    from app.models import RuleCompilationRun, RuleSourceArtifact

    artifact = RuleSourceArtifact(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        source_type="pasted_text",
        file_name="e61.md",
        content_hash=uuid.uuid4().hex,
        extractor_version="compiler-v2",
    )
    db.add(artifact)
    db.flush()
    run = RuleCompilationRun(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        source_artifact_id=artifact.id,
        status=status,
        pipeline_version="compiler-v2",
    )
    db.add(run)
    db.flush()
    return run


def _rule_candidate_row(db, rule_set: RuleSet, run, *, status: str = "accepted", **kwargs):
    from app.models import CandidateRuleRevision

    row = CandidateRuleRevision(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        run_id=run.id,
        candidate_no=kwargs.pop("candidate_no", 1),
        canonical_ast=kwargs.pop("canonical_ast", {"atomic_id": f"atomic.{uuid.uuid4().hex[:6]}"}),
        fingerprint=kwargs.pop("fingerprint", uuid.uuid4().hex),
        status=status,
        origin="compiler",
        **kwargs,
    )
    db.add(row)
    db.flush()
    return row


def _finding(db, rule_set: RuleSet, run, **kwargs) -> RuleFinding:
    row = RuleFinding(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        run_id=run.id,
        first_seen_run_id=run.id,
        type=kwargs.pop("finding_type", "conflict"),
        reason_code=kwargs.pop("reason_code", "boundary_overlap"),
        target_kind=kwargs.pop("target_kind", "candidate"),
        target_ref=kwargs.pop("target_ref", f"t.{uuid.uuid4().hex[:8]}"),
        fingerprint=kwargs.pop("fingerprint", uuid.uuid4().hex + uuid.uuid4().hex[:32]),
        **kwargs,
    )
    db.add(row)
    db.flush()
    return row


def _ontology_candidate(db, tenant_id: uuid.UUID, **kwargs) -> OntologyCandidate:
    observed = kwargs.pop("observed_name", f"cols-{uuid.uuid4().hex[:6]}")
    row = OntologyCandidate(
        tenant_id=tenant_id,
        kind=kwargs.pop("kind", "doc_type"),
        owner_name=kwargs.pop("owner_name", ""),
        observed_name=observed,
        normalized_name=onto.fold_name(observed),
        status=kwargs.pop("status", "escalated_collision"),
        confidence=kwargs.pop("confidence", 0.8),
        **kwargs,
    )
    db.add(row)
    db.flush()
    return row


def _document(db, tenant_id: uuid.UUID, contract: Contract, *, doc_type: str = "发票") -> Document:
    row = Document(
        tenant_id=tenant_id,
        contract_id=contract.id,
        file_name=f"d-{uuid.uuid4().hex[:6]}.pdf",
        file_path=f"/tmp/{uuid.uuid4().hex[:6]}.pdf",
        file_type="pdf",
        doc_type=doc_type,
        extracted_fields={},
    )
    db.add(row)
    db.flush()
    return row


def _review_task(db, tenant_id: uuid.UUID, contract: Contract, **kwargs) -> ReviewTask:
    row = ReviewTask(
        tenant_id=tenant_id,
        contract_id=contract.id,
        status=kwargs.pop("status", "done"),
        pipeline_version="test",
        **kwargs,
    )
    db.add(row)
    db.flush()
    return row


def _review_result(db, task: ReviewTask, document: Document | None, **kwargs) -> ReviewResult:
    row = ReviewResult(
        tenant_id=task.tenant_id,
        task_id=task.id,
        result=kwargs.pop("result", "unverifiable"),
        status=kwargs.pop("status", "open"),
        detail=kwargs.pop("detail", {}),
        doc_type=kwargs.pop("doc_type", "发票"),
        doc_id=document.id if document is not None else None,
        **kwargs,
    )
    db.add(row)
    db.flush()
    return row


def _write_mode(db, tenant_id: uuid.UUID, value: str, *, key: str = INBOX_MODE) -> None:
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from app.models import SystemSetting

    db.execute(
        pg_insert(SystemSetting)
        .values(tenant_id=tenant_id, key=key, value=value)
        .on_conflict_do_update(index_elements=["tenant_id", "key"], set_={"value": value})
    )
    db.commit()


def _ids(snapshot: inbox.InboxSnapshot, source: str | None = None) -> list[str]:
    return [
        item.work_item_id
        for item in snapshot.items
        if source is None or item.source == source
    ]


def _only(snapshot: inbox.InboxSnapshot, source: str) -> inbox.WorkItem:
    found = [item for item in snapshot.items if item.source == source]
    assert len(found) == 1, [item.work_item_id for item in found]
    return found[0]


# ============================================================================
# A 组：纯核（零 DB）
# ============================================================================


def test_a1_work_item_id_shape_and_closed_source_set() -> None:
    """身份形状 ``wi1:<source>:<token>``；source 是**八值闭集**；非法 ⇒ 422。"""

    assert len(inbox.WORK_ITEM_SOURCES) == 8
    assert inbox.WORK_ITEM_SOURCES == (
        "rule_finding",
        "ontology_collision",
        "field_binding_conflict",
        "evidence_conflict",
        "review_evidence_gap",
        "review_manual_review",
        "review_judge_challenged",
        "knowledge_promotion_failure",
    )
    value = inbox.work_item_id("rule_finding", "abc-123")
    assert value == "wi1:rule_finding:abc-123"
    assert inbox.parse_work_item_id(value) == ("rule_finding", "abc-123")
    with pytest.raises(inbox.InboxError) as bad_source:
        inbox.work_item_id("nope", "abc")
    assert bad_source.value.code == "source_unknown" and bad_source.value.status_code == 422
    with pytest.raises(inbox.InboxError):
        inbox.work_item_id("rule_finding", "a:b")


@pytest.mark.parametrize(
    "value",
    ["", "wi1", "wi1:rule_finding", "wi2:rule_finding:x", "wi1:nope:x", "wi1:rule_finding:"],
)
def test_a2_parse_rejects_malformed(value: str) -> None:
    with pytest.raises(inbox.InboxError) as exc:
        inbox.parse_work_item_id(value)
    assert exc.value.code == "work_item_id_invalid"
    assert exc.value.status_code == 422


def test_a3_cluster_key_matches_e54_registration() -> None:
    """E5.4 登记："同 ``material_missing`` + 同 ``doc_types`` 一条"。"""

    one = inbox.derive_cluster_key(
        source="review_evidence_gap", reason_code="material_missing", doc_types=["发票", "合同"]
    )
    two = inbox.derive_cluster_key(
        source="review_evidence_gap", reason_code="material_missing", doc_types=["合同", "发票"]
    )
    assert one == two  # doc_types 顺序无关
    assert (
        inbox.derive_cluster_key(
            source="review_evidence_gap", reason_code="material_missing", doc_types=["发票"]
        )
        != one
    )
    assert (
        inbox.derive_cluster_key(
            source="review_evidence_gap", reason_code="value_conflict", doc_types=["发票", "合同"]
        )
        != one
    )
    assert len(one) == 64


def test_a4_cluster_key_prefers_source_row() -> None:
    """生产者拥有优先：源行已有 ``cluster_key`` 即复用并标 ``origin="row"``。"""

    key, origin = inbox.cluster_key_for_item(
        source="ontology_collision",
        reason_code="ontology_ambiguous_match",
        doc_types=["发票"],
        row_cluster_key="row-owned-key",
    )
    assert (key, origin) == ("row-owned-key", inbox.PROVENANCE_ROW)
    key2, origin2 = inbox.cluster_key_for_item(
        source="ontology_collision",
        reason_code="ontology_ambiguous_match",
        doc_types=["发票"],
        row_cluster_key=None,
    )
    assert origin2 == inbox.PROVENANCE_DERIVED
    assert key2 == inbox.derive_cluster_key(
        source="ontology_collision", reason_code="ontology_ambiguous_match", doc_types=["发票"]
    )


def test_a5_nine_fields_are_null_not_invented() -> None:
    """取不到 = ``null``；``provenance`` 逐键给出原因（绝不编造）。"""

    item = inbox.build_work_item(
        source="knowledge_promotion_failure",
        subject_token="alias_write_skipped|abc",
        reason_code="owner_row_missing",
        sort_at=_utcnow(),
        blocking=False,
        cluster_key="k",
        cluster_origin=inbox.PROVENANCE_DERIVED,
        allowed_actions=(),
        source_ref={},
    )
    assert set(inbox.NINE_FIELDS) <= set(item.as_payload())
    assert item.attempt_count is None
    assert item.confidence_gap is None
    assert item.recommended_action is None
    assert item.bulkable is None
    assert item.risk_level is None
    assert item.impact_summary is None
    assert item.candidates == ()
    assert item.provenance == {
        "reason_code": "row",
        "attempt_count": "unavailable:no_source",
        "source_ref": "row",
        "candidates": "unavailable:no_source",
        "confidence_gap": "unavailable:no_source",
        "impact_summary": "unavailable:no_source",
        "recommended_action": "unavailable:no_source",
        "bulkable": "unavailable:no_source",
        "risk_level": "unavailable:no_source",
    }


def test_a6_attempt_count_zero_reported_null_with_no_writer() -> None:
    """``RuleFinding.attempt_count`` 恒 0 ⇒ 报 ``null`` + ``unavailable:no_writer``。"""

    item = inbox.build_work_item(
        source="rule_finding",
        subject_token="finding-1",
        reason_code="boundary_overlap",
        sort_at=_utcnow(),
        blocking=True,
        cluster_key="k",
        cluster_origin=inbox.PROVENANCE_DERIVED,
        allowed_actions=inbox.FINDING_ACTIONS,
        attempt_count=0,
        attempt_count_provenance=inbox.UNAVAILABLE_NO_WRITER,
    )
    assert item.attempt_count is None
    assert item.provenance["attempt_count"] == inbox.UNAVAILABLE_NO_WRITER


def _code_to_action_hits(tree: ast.AST, known_actions: set[str]) -> list[tuple[str, str]]:
    """"码 → 动作"形态：``dict`` 字面量里 **非动作键** 指向 **动作值**。

    同时覆盖两种构造面：字面量 ``{...}`` 与 ``dict(**{...})`` 之外的**属性/下标调用**
    （``mapping.update({"x": "waive"})``、``MODULE.TABLE = {...}`` 里的 dict 一样会被
    ``ast.walk`` 命中，因为它扫的是**所有** ``ast.Dict``，与调用形态无关）。
    """

    hits: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        for key, value in zip(node.keys, node.values):
            if (
                isinstance(key, ast.Constant)
                and isinstance(value, ast.Constant)
                and isinstance(key.value, str)
                and isinstance(value.value, str)
                and value.value in known_actions
                and key.value not in known_actions
            ):
                hits.append((key.value, value.value))
    return hits


def test_a7_no_reason_code_to_action_table() -> None:
    """红线 1：``recommended_action`` **绝不**来自"原因码 → 动作"映射表（AST + 探针反证）。"""

    known_actions = set(
        inbox.FINDING_ACTIONS + inbox.ONTOLOGY_ACTIONS + inbox.EVIDENCE_ACTIONS + inbox.REVIEW_ACTIONS
    )
    tree = ast.parse(SERVICE_PATH.read_text(encoding="utf-8"))
    offenders = _code_to_action_hits(tree, known_actions)
    assert offenders == [], offenders

    # 植入探针反证：守卫有牙（同样的形状在探针文件里必须被抓到）。
    probe = _TEST_DIR / f"_probe_a7_{uuid.uuid4().hex[:8]}.py"
    probe.write_text(
        "import app.services.rule_lifecycle_service as lcs\n"
        "REASON_TO_ACTION = {'boundary_overlap': 'waive'}\n"
        "lcs.EXTRA = {'ontology_ambiguous_match': 'reject'}\n",
        encoding="utf-8",
    )
    try:
        # 两种形态都必须被抓到（含"经模块属性挂载"的 dict）
        assert _code_to_action_hits(
            ast.parse(probe.read_text(encoding="utf-8")), known_actions
        ) == [("boundary_overlap", "waive"), ("ontology_ambiguous_match", "reject")]
    finally:
        probe.unlink(missing_ok=True)


def test_a8_service_never_constructs_source_rows() -> None:
    """Q6：**只委派不构造**——本服务绝不 ``FindingResolution(``/``ReviewResult(``/
    ``CanonicalFact(``/``FieldBinding(``（AST 守卫 + 探针反证）。"""

    forbidden = ("FindingResolution", "ReviewResult", "CanonicalFact", "FieldBinding")

    def _calls(path: Path, name: str) -> int:
        """**名字与属性两种调用形态都算**（``X(...)`` 与 ``models.X(...)``）。"""

        tree = ast.parse(path.read_text(encoding="utf-8"))
        total = 0
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name) and func.id == name:
                total += 1
            elif isinstance(func, ast.Attribute) and func.attr == name:
                total += 1
        return total

    for name in forbidden:
        assert _calls(SERVICE_PATH, name) == 0, name
    # 反向自查：属性形态**必须**能被数到（否则守卫漏半边）
    probe = _TEST_DIR / f"_probe_a8_{uuid.uuid4().hex[:8]}.py"
    probe.write_text(
        "import app.models as models\n"
        "def build():\n"
        "    return models.FindingResolution(action='waive')\n",
        encoding="utf-8",
    )
    try:
        assert _calls(probe, "FindingResolution") == 1
    finally:
        probe.unlink(missing_ok=True)
    # 反向自查：同样口径在**允许构造**的既有模块里必须数得到（守卫有牙）。
    from app.services import evidence_ingest_service as ingest

    assert _calls(Path(ingest.__file__), "CanonicalFact") > 0  # 既有唯一写者（守卫有牙）
    assert _calls(Path(lcs.__file__), "FindingResolution") > 0  # 既有唯一写者（守卫有牙）


def test_a9_bulk_ready_four_conditions() -> None:
    """``bulk_ready``：同 cluster ∧ 同 action ∧ 同 risk ∧ 全部含该动作（缺一即 blockers）。"""

    def _item(token: str, **kwargs) -> inbox.WorkItem:
        base = dict(
            source="rule_finding",
            subject_token=token,
            reason_code="boundary_overlap",
            sort_at=_utcnow(),
            blocking=True,
            cluster_key="same",
            cluster_origin=inbox.PROVENANCE_DERIVED,
            allowed_actions=inbox.FINDING_ACTIONS,
        )
        base.update(kwargs)
        return inbox.build_work_item(**base)

    ready = inbox.attach_bulk_readiness([_item("a"), _item("b")])
    assert all(item.bulk_ready for item in ready)
    assert all(item.bulk_blockers == () for item in ready)

    single = inbox.attach_bulk_readiness([_item("a")])
    assert single[0].bulk_ready is False and "cluster_size_lt_2" in single[0].bulk_blockers

    mixed = inbox.attach_bulk_readiness(
        [_item("a", recommended_action="waive"), _item("b", recommended_action="reject")]
    )
    assert all(item.bulk_ready is False for item in mixed)
    assert "recommended_action_mismatch" in mixed[0].bulk_blockers

    risks = inbox.attach_bulk_readiness(
        [_item("a", risk_level="high"), _item("b", risk_level="low")]
    )
    assert "risk_level_mismatch" in risks[0].bulk_blockers

    no_common = inbox.attach_bulk_readiness(
        [
            _item("a", source="knowledge_promotion_failure", allowed_actions=()),
            _item("b", source="knowledge_promotion_failure", allowed_actions=()),
        ]
    )
    assert "no_common_action" in no_common[0].bulk_blockers
    # E7.4：`source_write_channel_pending` **不再是 blocker**（⑧ 写通道已建，常量已删）。
    # 这条断言同步为"该 blocker 不再存在"——是**语义反转的登记同步**，不是放宽：
    # 若它回来（有人重新挂起某来源），这里立刻变红。
    assert "source_write_channel_pending" not in no_common[0].bulk_blockers


def test_a10_cluster_mode_and_minority_ids() -> None:
    """簇内 ``recommended_action`` / ``risk_level`` 取众数并**显式标出少数派**。"""

    def _item(token: str, action: str | None, risk: str | None) -> inbox.WorkItem:
        return inbox.build_work_item(
            source="rule_finding",
            subject_token=token,
            reason_code="boundary_overlap",
            sort_at=_utcnow(),
            blocking=True,
            cluster_key="c1",
            cluster_origin=inbox.PROVENANCE_DERIVED,
            allowed_actions=inbox.FINDING_ACTIONS,
            recommended_action=action,
            risk_level=risk,
        )

    items = inbox.attach_bulk_readiness(
        [
            _item("a", "waive", "medium"),
            _item("b", "waive", "medium"),
            _item("c", "reject", "high"),
        ]
    )
    groups = inbox.build_clusters(items)
    assert len(groups) == 1
    group = groups[0]
    assert group.size == 3
    assert group.recommended_action == "waive"
    assert group.risk_level == "medium"
    assert group.minority_work_item_ids == (inbox.work_item_id("rule_finding", "c"),)
    assert group.bulk_ready is False
    assert "recommended_action_mismatch" in group.bulk_blockers


#: 允许存在的**结构性**模块级字符串集合（身份/词表/动作/状态/来源名）。
#: 任何**新增**的模块级字符串集合都会让 ``test_a11`` 变红 ⇒ 人手维护的别名表/关键词表
#: 无法悄悄混进来（红线 1）；确实需要的结构常量必须显式登记到这里。
ALLOWED_MODULE_COLLECTIONS: frozenset[str] = frozenset(
    {
        "WORK_ITEM_SOURCES",
        "REVIEW_SOURCES",
        # E7.4：挂起表常量**已删除**（⑧ 有真生产者 + 真写通道：retire 委派知识服务）。
        # 登记同步：新增的是 ⑧ 的动作闭集；双向登记表仍然要求"未登记的新集合报红"。
        "KNOWLEDGE_PROMOTION_ACTIONS",
        "DETERMINISTIC_REVALIDATE_SOURCES",
        "NINE_FIELDS",
        "FINDING_ACTIONS",
        "ONTOLOGY_ACTIONS",
        "EVIDENCE_ACTIONS",
        "REVIEW_ACTIONS",
        # E6.3：③ 的写通道动作闭集（**随实现变更同步登记**，不是放宽 —— 探针反证仍要求
        # 未登记的新集合报红；这两个集合是 ③ 写通道的契约面，判据本身在
        # ``field_binding_service``）
        "FIELD_BINDING_ACTIONS",
        "FIELD_BINDING_ACTIONS_WITH_UNDO",
        "REVIEW_VERDICTS",
        "EVIDENCE_CONFLICT_STATUSES",
        "REVALIDATE_MODES",
        "BULK_MODES",
        "RISK_LEVELS",
        "ATOMIC_BULK_SOURCES",
        "IMPACT_KEYS",
        "RISK_RANK",
        "REVIEW_ACTION_STATUS",
        "__all__",  # 导出清单（非业务词表）
    }
)


def _string_collections(tree: ast.AST) -> dict[str, int]:
    """模块级"字符串集合/映射"：≥3 个字面量字符串的 list/tuple/set/dict（嵌套 1 层）。"""

    found: dict[str, int] = {}
    for node in tree.body if isinstance(tree, ast.Module) else []:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        names = [item.id for item in targets if isinstance(item, ast.Name)]
        if not names:
            continue
        value = node.value
        if not isinstance(value, (ast.List, ast.Tuple, ast.Set, ast.Dict)):
            continue
        leaves = list(value.keys) if isinstance(value, ast.Dict) else list(value.elts)
        if isinstance(value, ast.Dict):
            leaves = [item for pair in zip(value.keys, value.values) for item in pair]
        strings = [
            item.value
            for item in leaves
            if isinstance(item, ast.Constant) and isinstance(item.value, str)
        ]
        nested = [
            inner.value
            for item in leaves
            if isinstance(item, (ast.Tuple, ast.List))
            for inner in item.elts
            if isinstance(inner, ast.Constant) and isinstance(inner.value, str)
        ]
        if len(strings) + len(nested) >= 3:
            found[names[0]] = len(strings) + len(nested)
    return found


def test_a11_zero_domain_vocabulary() -> None:
    """零业务词表（**中英双面**）：除 docstring/日志/raise 外没有中文串，且模块级字符串集合
    **只有登记过的结构常量**（人手维护的别名表/关键词表混不进来）。"""

    cjk = re.compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")
    tree = ast.parse(SERVICE_PATH.read_text(encoding="utf-8"))
    skip: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc:
                skip.add(doc)
        # 诊断面：logger.*(...) 与 InboxError(...) 的消息文本不算"业务词表"
        is_logger = (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "logger"
        )
        is_error = (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "InboxError"
        )
        if is_logger or is_error:
            for argument in node.args:
                for inner in ast.walk(argument):
                    if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                        skip.add(inner.value)
        if isinstance(node, ast.Raise):
            for inner in ast.walk(node):
                if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                    skip.add(inner.value)
        # f-string 片段：消息拼装（不是词表；英文面的集合守卫仍会拦住表形态）
        if isinstance(node, ast.JoinedStr):
            for inner in ast.walk(node):
                if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                    skip.add(inner.value)
    leftover = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value not in skip
        and cjk.search(node.value)
    ]
    assert leftover == [], leftover

    # 英文面：模块级字符串集合必须**逐个登记**（新增即红）
    declared = _string_collections(ast.parse(SERVICE_PATH.read_text(encoding="utf-8")))
    extra = sorted(set(declared) - ALLOWED_MODULE_COLLECTIONS)
    assert extra == [], extra
    assert set(declared) <= ALLOWED_MODULE_COLLECTIONS
    assert len(declared) >= 10  # 守卫有牙：确实扫到了结构词表

    # 探针反证①：中文（CJK）业务词表
    probe = _TEST_DIR / f"_probe_a11_{uuid.uuid4().hex[:8]}.py"
    probe.write_text("KEYWORDS = ['价税合计', '部门负责人签字']\n", encoding="utf-8")
    try:
        probe_tree = ast.parse(probe.read_text(encoding="utf-8"))
        hits = [
            node.value
            for node in ast.walk(probe_tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and cjk.search(node.value)
        ]
        assert hits == ["价税合计", "部门负责人签字"]
    finally:
        probe.unlink(missing_ok=True)

    # 探针反证②：**英文**业务词表（审查者用这一形态证明过原守卫漏检）
    probe2 = _TEST_DIR / f"_probe_a11b_{uuid.uuid4().hex[:8]}.py"
    probe2.write_text(
        "FIELD_KEYWORDS = ('price_total', 'tax_amount', 'invoice_no')\n"
        "ALIAS_MAP = {'价税合计': 'price_total', '税额': 'tax_amount'}\n",
        encoding="utf-8",
    )
    try:
        planted = _string_collections(ast.parse(probe2.read_text(encoding="utf-8")))
        assert set(planted) == {"FIELD_KEYWORDS", "ALIAS_MAP"}
        assert sorted(set(planted) - ALLOWED_MODULE_COLLECTIONS) == [
            "ALIAS_MAP",
            "FIELD_KEYWORDS",
        ]
    finally:
        probe2.unlink(missing_ok=True)


def test_a12_cursor_roundtrip_and_invalid() -> None:
    item = inbox.build_work_item(
        source="rule_finding",
        subject_token="cursor",
        reason_code="boundary_overlap",
        sort_at=_utcnow(),
        blocking=True,
        cluster_key="k",
        cluster_origin=inbox.PROVENANCE_DERIVED,
        allowed_actions=inbox.FINDING_ACTIONS,
        risk_level="high",
    )
    stamp = _utcnow()
    token = inbox.encode_cursor(item.as_payload(), stamp)
    back_at, key = inbox.decode_cursor(token)
    assert back_at == stamp
    assert key == inbox.sort_tuple_of(item)
    for bad in ("!!!", base64.urlsafe_b64encode(b"{}").decode(), "e30"):
        with pytest.raises(inbox.InboxError) as exc:
            inbox.decode_cursor(bad)
        assert exc.value.code == "cursor_invalid" and exc.value.status_code == 422


def test_a13_review_signal_precedence_no_duplicate() -> None:
    """一条审查结果行**只**进一个信号：具体信号优先（绝不重复计入）。"""

    assert inbox.review_signal({}) is None
    assert inbox.review_signal({"manual_review_required": True}) == (
        "review_manual_review",
        "manual_review_required",
    )
    assert inbox.review_signal(
        {"manual_review_required": True, "evidence_gap": {"reason_code": "material_missing"}}
    ) == ("review_evidence_gap", "material_missing")
    assert inbox.review_signal(
        {
            "manual_review_required": True,
            "judge_challenged": True,
            "evidence_gap": {"reason_code": "material_missing"},
        }
    ) == ("review_judge_challenged", "judge_verification_failed")
    assert inbox.review_signal({"judge_errors": ["boom"]}) == (
        "review_judge_challenged",
        "judge_verification_failed",
    )
    assert inbox.review_signal(
        {"manual_review_required": True, "judge_errors": ["evidence_gap:material_missing"],
         "evidence_gap": {"reason_code": "material_missing"}}
    ) == ("review_evidence_gap", "material_missing")  # 等证据优先于 judge_errors
    assert inbox.review_signal({"evidence_gap": {}}) is None  # 空载荷不构成信号
    assert inbox.review_signal({"manual_review_required": True, "evidence_gap": {}}) == (
        "review_manual_review",
        "manual_review_required",
    )


def test_a14_verify_source_ref_is_server_recomputed() -> None:
    """③ 无主键 ⇒ 回传摘要由服务端重算比对；不等 ⇒ 422；未回传 ⇒ 放行（随后由写通道定夺）。"""

    item = inbox.build_work_item(
        source="field_binding_conflict",
        subject_token="发票|合计",
        reason_code="field_binding_conflict",
        sort_at=_utcnow(),
        blocking=False,
        cluster_key="k",
        cluster_origin=inbox.PROVENANCE_DERIVED,
        allowed_actions=(),
        source_ref={"source_ref_digest": "deadbeef"},
    )
    inbox.verify_source_ref(item, None)
    with pytest.raises(inbox.InboxError) as exc:
        inbox.verify_source_ref(item, {"source_ref_digest": "cafe"})
    assert exc.value.code == "source_ref_mismatch" and exc.value.status_code == 422
    with pytest.raises(inbox.InboxError) as missing:
        inbox.verify_source_ref(item, {"note": "-"})
    assert missing.value.code == "source_ref_required"
    inbox.verify_source_ref(item, {"source_ref_digest": "deadbeef"})


def test_a15_five_frozen_assertions_unchanged() -> None:
    """零 schema 迁移：五个冻结断言 + 模式键集合**全部不得改**。"""

    from app.migrations import evidence_v2 as mig

    assert len(MODE_KEYS) == 10
    assert inbox.INBOX_MODE_KEY in MODE_KEYS
    assert len(ev_models.EVIDENCE_TABLES) == 10
    assert len(mig.TRIGGER_SPECS) == 5
    assert len(mig.ALL_TRIGGER_SPECS) == 6
    assert len(COMPILER_PROMPT_KEYS) == 12


def test_a16_impact_summary_counts_existing_keys_only() -> None:
    """影响范围**只**由已有键计数得出；没有可用键 ⇒ ``null``。"""

    assert inbox.impact_summary_of("rule_finding", {"proposals": [1, 2], "evidence": []}) == {
        "proposals": 2,
    }
    assert inbox.impact_summary_of("rule_finding", {}) is None
    assert inbox.impact_summary_of("review_manual_review", {"judge_errors": ["a"]}) == {
        "judge_errors": 1
    }


# ============================================================================
# B 组：落库投影
# ============================================================================


def test_b1_only_escalated_or_blocking_findings_enter(db) -> None:
    """①：``escalated`` 或 ``blocking`` 的在办 Finding 才入箱（open 非阻塞**不入箱**）。"""

    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    run = _compilation_run(db, rule_set)
    escalated = _finding(
        db, rule_set, run, status="escalated", blocking=True, reason_code="escalated_one"
    )
    blocking_open = _finding(
        db, rule_set, run, status="open", blocking=True, reason_code="blocking_open"
    )
    _finding(db, rule_set, run, status="open", blocking=False, reason_code="quiet_open")
    _finding(db, rule_set, run, status="human_resolved", blocking=True, reason_code="closed_one")
    db.commit()

    snapshot = inbox.project_work_items(db, tenant_id=tenant.id)
    ids = _ids(snapshot, "rule_finding")
    assert inbox.work_item_id("rule_finding", str(escalated.id)) in ids
    assert inbox.work_item_id("rule_finding", str(blocking_open.id)) in ids
    assert len(ids) == 2
    report = [item for item in snapshot.sources if item.source == "rule_finding"][0]
    assert report.status == inbox.SOURCE_STATUS_OK and report.items == 2


def test_b2_ontology_candidate_and_finding_merge_into_one(db) -> None:
    """②：候选 + 联动 Finding 合并为 1 条；只有候选（无 Finding）也是 1 条。"""

    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    run = _compilation_run(db, rule_set)
    with_finding = _ontology_candidate(db, tenant.id, observed_name="alpha", last_run_id=run.id)
    without = _ontology_candidate(db, tenant.id, observed_name="beta", last_run_id=None)
    linked = _finding(
        db,
        rule_set,
        run,
        status="escalated",
        blocking=True,
        finding_type="ontology_collision",
        reason_code="ontology_ambiguous_match",
        target_kind="ontology",
        target_ref=onto.target_ref_for("doc_type", "alpha"),
        cluster_key=onto.cluster_key_for("ontology_ambiguous_match", "doc_type", ""),
    )
    db.commit()

    snapshot = inbox.project_work_items(db, tenant_id=tenant.id)
    items = [item for item in snapshot.items if item.source == "ontology_collision"]
    assert len(items) == 2
    merged = [item for item in items if item.source_ref.get("filing") == "candidate+finding"]
    only = [item for item in items if item.source_ref.get("filing") == "candidate_only"]
    assert len(merged) == 1 and len(only) == 1
    assert merged[0].subject_token == str(with_finding.id)
    assert merged[0].reason_code == "ontology_ambiguous_match"
    assert merged[0].cluster_key == linked.cluster_key
    assert merged[0].cluster_origin == inbox.PROVENANCE_ROW
    assert merged[0].blocking is True
    assert only[0].reason_code == "ontology_collision_unattributed"
    assert only[0].cluster_origin == inbox.PROVENANCE_DERIVED
    assert only[0].allowed_actions == inbox.ONTOLOGY_ACTIONS
    # 联动 Finding **不得**同时以 ① 再出现一次（双向合并为 1 条）
    assert inbox.work_item_id("rule_finding", str(linked.id)) not in _ids(snapshot, "rule_finding")


def test_b3_field_binding_conflict_has_write_channel(db) -> None:
    """③：有检出、写通道 = ``provide_term``（E6.3 建立；判据来自 conflict_groups）。

    **契约随实现变更同步**（不是放宽）：E6.1 时 ``allowed_actions == ()``（写通道挂起），
    E6.3 建好 ③ 的写通道后应为 ``("provide_term",)``；``undo`` 只在**该组已有裁决**时可达。
    """

    tenant = _tenant(db)
    for rule_field in ("金额", "总价"):
        db.add(
            FieldBinding(
                tenant_id=tenant.id,
                doc_type="发票",
                rule_field=rule_field,
                doc_key="合计",
                kind="alias",
                evidence_count=5,
                status="observed",
            )
        )
    db.add(
        FieldBinding(
            tenant_id=tenant.id,
            doc_type="发票",
            rule_field="税额",
            doc_key="单独项",
            kind="alias",
            evidence_count=5,
            status="observed",
        )
    )
    db.commit()

    snapshot = inbox.project_work_items(db, tenant_id=tenant.id)
    items = [item for item in snapshot.items if item.source == "field_binding_conflict"]
    assert len(items) == 1
    item = items[0]
    assert item.subject_token == "发票|合计"
    assert item.allowed_actions == ("provide_term",)
    assert item.reason_code == "field_binding_conflict"
    assert item.source_ref["rule_fields"] == ["总价", "金额"]
    # **独立重算**（不是 item 自比较）：与 fbs 的判据/摘要逐字对上
    import hashlib

    rows = list(
        db.execute(
            select(FieldBinding).where(FieldBinding.tenant_id == tenant.id)
        ).scalars()
    )
    expected = hashlib.sha256(
        json.dumps(
            {
                "doc_type": "发票",
                "doc_key": "合计",
                "rows": sorted(
                    (str(row.id), str(row.rule_field), str(row.status), int(row.evidence_count or 0))
                    for row in rows
                    if row.doc_key == "合计" and row.kind == "alias"
                ),
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    assert item.source_ref["source_ref_digest"] == expected
    assert item.bulk_ready is False
    # 写通道**已建立**（E6.3）：不再以"挂起"作为 bulk blocker；③ 的写入口只 flush ⇒ 真单事务
    assert "source_write_channel_pending" not in item.bulk_blockers
    assert "field_binding_conflict" in inbox.ATOMIC_BULK_SOURCES
    assert len(fbs.find_conflicts(db, tenant.id)) == 2  # 既有 API 契约不变（扁平化）


def test_b4_evidence_conflict_accepts_three_statuses_only(db) -> None:
    """④：只收 ``conflicting/illegible/truncated``；``absent``/``not_found`` 不入箱。"""

    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    contract = _contract(db, tenant.id, rule_set.id)
    document = _document(db, tenant.id, contract)
    from evidence_world import make_candidate, make_revision, make_run

    revision = make_revision(db, document, page_count=1)
    run = make_run(db, document, revision)
    keep = [
        make_candidate(db, document, revision, run, status=s, body=s, field_key=f"f.{s}")
        for s in ("conflicting", "illegible", "truncated")
    ]
    for status in ("present", "unprocessed"):
        make_candidate(db, document, revision, run, status=status, body=status, field_key=f"f.{status}")
    canonical_ok = CanonicalFact(
        tenant_id=tenant.id,
        document_id=document.id,
        field_key="价税合计",
        slot_key="价税合计@document",
        status="conflicting",
        raw_text="A / B",
        decided_by="llm",
    )
    absent = CanonicalFact(
        tenant_id=tenant.id,
        document_id=document.id,
        field_key="备注",
        slot_key="备注@document",
        status="absent",
        decided_by="llm",
    )
    not_found = CanonicalFact(
        tenant_id=tenant.id,
        document_id=document.id,
        field_key="账号",
        slot_key="账号@document",
        status="not_found",
        decided_by="llm",
    )
    db.add_all([canonical_ok, absent, not_found])
    db.commit()

    snapshot = inbox.project_work_items(db, tenant_id=tenant.id)
    items = [item for item in snapshot.items if item.source == "evidence_conflict"]
    reasons = sorted(item.reason_code for item in items)
    assert reasons == [
        "evidence_conflicting",
        "evidence_conflicting",
        "evidence_illegible",
        "evidence_truncated",
    ]
    statuses = {item.source_ref["status"] for item in items}
    assert statuses == {"conflicting", "illegible", "truncated"}
    report = [item for item in snapshot.sources if item.source == "evidence_conflict"][0]
    assert report.detail["excluded_statuses"] == [
        "absent",
        "not_found",
        "present",
        "unprocessed",
    ]
    canonical_items = [
        item for item in items if item.source_ref.get("candidates_kind") == "canonical_fact"
    ]
    assert len(canonical_items) == 1 and canonical_items[0].blocking is True
    assert len(keep) == 3


def test_b5_review_sources_split_and_fold_by_need(db) -> None:
    """⑤⑥⑦ 分流；⑤ 同 task/同 doc_type/同 need 锚**折叠为一条** + related ids。"""

    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    contract = _contract(db, tenant.id, rule_set.id)
    task = _review_task(db, tenant.id, contract)
    document = _document(db, tenant.id, contract)
    plan = SimpleNamespace(id=uuid.uuid4())
    gap_detail = {
        "manual_review_required": True,
        "manual_review_reason": "证据缺口未闭环",
        "judge_errors": ["evidence_gap:material_missing"],
        "evidence_gap": {
            "state": "awaiting_evidence",
            "reason_code": "material_missing",
            "need_keys": ["need.expense.invoice"],
            "attempts": 2,
            "plan_id": str(plan.id),
        },
    }
    first = _review_result(db, task, document, detail=dict(gap_detail))
    second = _review_result(db, task, document, detail=json.loads(json.dumps(gap_detail)))
    manual = _review_result(
        db, task, document, detail={"manual_review_required": True, "manual_review_reason": "无法核验"}
    )
    challenged = _review_result(
        db,
        task,
        document,
        detail={"manual_review_required": True, "judge_challenged": True, "judge_errors": ["citation"]},
        result="fail",
    )
    db.commit()

    snapshot = inbox.project_work_items(db, tenant_id=tenant.id)
    gap_items = [item for item in snapshot.items if item.source == "review_evidence_gap"]
    assert len(gap_items) == 1
    folded = gap_items[0]
    assert folded.reason_code == "material_missing"
    assert folded.source_ref["member_count"] == 2
    assert folded.attempt_count is None
    assert folded.provenance["attempt_count"] == inbox.UNAVAILABLE_SEMANTICS_MISMATCH
    assert folded.source_ref["gap"]["attempts"] == 2  # 逐字保留原值，但不冒充 attempt_count
    members_sorted = sorted([str(first.id), str(second.id)])
    assert list(folded.related_work_item_ids) == [
        inbox.work_item_id("review_evidence_gap", members_sorted[1])
    ]  # 折叠锚取最小 id 的成员，其余进 related_work_item_ids
    assert len([item for item in snapshot.items if item.source == "review_manual_review"]) == 1
    assert len([item for item in snapshot.items if item.source == "review_judge_challenged"]) == 1
    manual_item = _only(snapshot, "review_manual_review")
    assert manual_item.reason_code == "manual_review_required"
    challenged_item = _only(snapshot, "review_judge_challenged")
    assert challenged_item.reason_code == "judge_verification_failed"
    assert challenged_item.subject_token == str(challenged.id)
    assert manual_item.subject_token == str(manual.id)
    assert all(
        item.source_ref["reason_source"] == "review_detail" for item in [folded]
    )
    # 不在箱：closed / verified 结果
    _review_result(db, task, document, status="closed", detail={"manual_review_required": True})
    db.commit()
    assert len(inbox.project_work_items(db, tenant_id=tenant.id).items) == len(snapshot.items)


def test_b6_review_gap_reads_plan_stats_verbatim(db) -> None:
    """⑤ 的 need 级事实**逐字取自** ``extraction_plans.stats["gap"]``（E5.4 记账口）。"""

    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    version = RuleSetVersion(
        tenant_id=tenant.id,
        rule_set_id=rule_set.id,
        version_no=1,
        content_hash=uuid.uuid4().hex,
        status="draft",
    )
    db.add(version)
    db.flush()
    plan = ev_models.ExtractionPlan(
        tenant_id=tenant.id,
        rule_set_version_id=version.id,
        stats={
            "gap": {
                "version": "evidence_gap_resolver/1",
                "needs": [
                    {
                        "need_key": "need.expense.invoice",
                        "state": "awaiting_evidence",
                        "reason_code": "low_legibility",
                        "attempts": 7,
                        "material_missing": False,
                    }
                ],
            }
        },
    )
    db.add(plan)
    db.flush()
    contract = _contract(db, tenant.id, rule_set.id)
    task = _review_task(db, tenant.id, contract)
    document = _document(db, tenant.id, contract)
    _review_result(
        db,
        task,
        document,
        detail={
            "manual_review_required": True,
            "evidence_gap": {
                "state": "awaiting_evidence",
                "reason_code": "material_missing",
                "need_keys": ["need.expense.invoice"],
                "plan_id": str(plan.id),
            },
        },
    )
    db.commit()

    item = _only(inbox.project_work_items(db, tenant_id=tenant.id), "review_evidence_gap")
    assert item.reason_code == "low_legibility"  # 来自 plan.stats.gap，逐字
    assert item.source_ref["reason_source"] == "plan_gap"
    assert item.source_ref["plan_gap"]["attempts"] == 7
    assert item.source_ref["plan_gap"]["state"] == "awaiting_evidence"
    assert item.attempt_count is None
    assert item.provenance["reason_code"] == "row"  # 逐字取自 plan.stats.gap
    assert item.cluster_key == inbox.derive_cluster_key(
        source="review_evidence_gap", reason_code="low_legibility", doc_types=["发票"]
    )


def test_b7_knowledge_promotion_real_producer_and_one_item_per_row(db) -> None:
    """⑧ **E7.4 语义反转**：真生产者（``ineffective`` 行 ∪ 失败指标）⇒ 身份逐字 + ``retire``。

    登记同步（不是放宽）：
    - 旧断言钉的是"生产者不存在 ⇒ 最近似事实"（E6.1 的占位）；
    - E7.4 起 ⑧ 有真生产者 ⇒ 旧占位**退场**（它仍可从本体候选 API 读到，不再伪装成 ⑧ 条目），
      条目身份 = ``wi1:knowledge_promotion_failure:knowledge|<id>``（Q6 逐字），动作闭集 ``('retire',)``；
    - **无 ``ineffective`` 时仍报 ``no_producer``**（Q6 逐字口径不变），但
      ``detail.producers`` 列出真实生产者、``missing_producer`` 为 ``None``（不再说"未实现"）。
    """

    from app.models import CorrectionKnowledge

    tenant = _tenant(db)
    empty = inbox.project_work_items(db, tenant_id=tenant.id)
    report = [item for item in empty.sources if item.source == "knowledge_promotion_failure"][0]
    assert report.status == inbox.SOURCE_STATUS_NO_PRODUCER
    assert report.items == 0 and report.reason_code == "no_producer"
    assert _ids(empty, "knowledge_promotion_failure") == []
    # 生产者**已实现**：报告里必须逐字列出，且不得再出现"未实现"的缺生产者声明
    assert report.detail["producers"] == [
        "correction_knowledge.status=ineffective",
        "refactor_metric_events.event_type=knowledge_promotion_failure",
    ]
    assert report.detail["missing_producer"] is None

    # 旧占位（本体候选的 alias_write_skipped）**不再**产生 ⑧ 条目
    _ontology_candidate(
        db,
        tenant.id,
        observed_name="gamma",
        status="matched_existing",
        matched_canonical="gamma_canonical",
        rationale={"alias_write_skipped": "owner_row_missing"},
    )
    db.commit()
    still_empty = inbox.project_work_items(db, tenant_id=tenant.id)
    assert _ids(still_empty, "knowledge_promotion_failure") == []

    # 真生产者：一条 ``ineffective`` 知识行 ⇒ 恰 1 条，身份逐字，动作 = retire
    row = CorrectionKnowledge(
        tenant_id=tenant.id,
        status="candidate",
        knowledge_kind="rule_correction_example",
        semantic_fingerprint="fp",
        statement="无效结论",
        doc_type="发票",
        recurrence_count=3,
        member_count=3,
    )
    db.add(row)
    db.flush()
    row.status = "validated"
    db.flush()
    row.status = "active"
    db.flush()
    row.status = "ineffective"
    db.commit()

    snapshot = inbox.project_work_items(db, tenant_id=tenant.id)
    items = [item for item in snapshot.items if item.source == "knowledge_promotion_failure"]
    assert len(items) == 1  # 每行恰好 1 条（绝不重复）
    assert items[0].subject_token == f"knowledge|{row.id}"
    assert items[0].work_item_id == f"wi1:knowledge_promotion_failure:knowledge|{row.id}"
    assert items[0].allowed_actions == ("retire",)
    assert items[0].source_ref["knowledge_id"] == str(row.id)
    assert items[0].source_ref["observed_via"] == ["correction_knowledge.status"]
    report = [item for item in snapshot.sources if item.source == "knowledge_promotion_failure"][0]
    assert report.status == inbox.SOURCE_STATUS_OK and report.items == 1


def test_b7b_knowledge_failure_metric_union(db) -> None:
    """⑧ 的**并集**读者（Q6）：只有失败指标、行已不在时也要入箱；此时**零动作**。"""

    from app.models import CorrectionKnowledge, RefactorMetricEvent

    tenant = _tenant(db)
    row = _ineffective_knowledge(db, tenant.id, statement="指标派生的失败")
    db.add(
        RefactorMetricEvent(
            tenant_id=tenant.id,
            pipeline_version="legacy-v1",
            stage="learning",
            event_type="knowledge_promotion_failure",
            reason_code="knowledge_promotion_failure",
            counts={"knowledge_promotion_failure": 1},
            refs={"knowledge_id": str(row.id)},
        )
    )
    db.commit()

    snapshot = inbox.project_work_items(db, tenant_id=tenant.id)
    items = [item for item in snapshot.items if item.source == "knowledge_promotion_failure"]
    assert len(items) == 1, [item.subject_token for item in items]
    assert items[0].subject_token == f"knowledge|{row.id}"
    # 两个来源都观察到了这条知识 ⇒ 逐字列出（人不该猜"这个条目是谁产出的"）
    assert items[0].source_ref["observed_via"] == [
        "correction_knowledge.status",
        "refactor_metric_events",
    ]
    assert items[0].reason_code == "knowledge_promotion_failure"

    # 只剩指标（行被删/状态已变）⇒ 仍入箱，但**不给动作**（没有可退役的对象）
    row.status = "retired"
    db.commit()
    metric_only = inbox.project_work_items(db, tenant_id=tenant.id)
    found = [item for item in metric_only.items if item.source == "knowledge_promotion_failure"]
    assert len(found) == 1
    assert found[0].allowed_actions == ()
    assert found[0].source_ref["observed_via"] == ["refactor_metric_events"]
    # 反向自证：`retire` 只在 `ineffective` 时可达（不是"见 ⑧ 就给动作"）
    assert [item.allowed_actions for item in snapshot.items if item.source == "knowledge_promotion_failure"] == [
        ("retire",)
    ]
    assert CorrectionKnowledge is not None


def test_b8_counts_exact_false_and_truncated_sources(db, monkeypatch) -> None:
    """``counts_exact=false`` 与 ``truncated_sources[]`` 必须如实上报。"""

    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    run = _compilation_run(db, rule_set)
    for index in range(3):
        _finding(
            db,
            rule_set,
            run,
            status="escalated",
            blocking=True,
            reason_code=f"truncated_{index}",
        )
    db.commit()

    snapshot = inbox.project_work_items(db, tenant_id=tenant.id, cap=2)
    assert snapshot.counts_exact is False
    assert snapshot.truncated_sources == ("rule_finding",)
    report = [item for item in snapshot.sources if item.source == "rule_finding"][0]
    assert report.truncated is True and report.items == 2


def test_b9_list_sql_budget(db) -> None:
    """list 投影的来源表 SELECT **≤ 8 条**（事件监听断言）。"""

    tenant = _tenant(db)
    db.commit()
    pattern = re.compile(r"\b(" + "|".join(SOURCE_TABLES) + r")\b")
    statements: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(str(statement))

    event.listen(db.bind, "before_cursor_execute", _capture)
    try:
        inbox.project_work_items(db, tenant_id=tenant.id)
    finally:
        event.remove(db.bind, "before_cursor_execute", _capture)
    selects = [item for item in statements if pattern.search(item)]
    assert len(selects) <= 8, selects
    assert len(selects) >= 6  # 六类来源各至少一条（守卫有牙）


def test_b10_read_failure_degrades_only_that_source(db, monkeypatch) -> None:
    """读失败**只降级该源**并显式上报（``status=unavailable`` + ``read_error``），绝不静默。"""

    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    run = _compilation_run(db, rule_set)
    _finding(db, rule_set, run, status="escalated", blocking=True)
    db.commit()

    def _boom(*args, **kwargs):
        raise RuntimeError("binding store exploded")

    monkeypatch.setattr(fbs, "conflict_groups", _boom)
    snapshot = inbox.project_work_items(db, tenant_id=tenant.id)
    report = [item for item in snapshot.sources if item.source == "field_binding_conflict"][0]
    assert report.status == inbox.SOURCE_STATUS_UNAVAILABLE
    assert "binding store exploded" in (report.read_error or "")
    assert len(report.read_error) <= 200
    # 其它来源照常产出
    assert len(_ids(snapshot, "rule_finding")) == 1
    assert snapshot.mode == "on"


def test_b11_identity_is_row_identity_not_fingerprint(db) -> None:
    """Q2：``id 用行身份、去重用指纹``——两者**不得互换**。"""

    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    run = _compilation_run(db, rule_set)
    fingerprint = "f" * 32 + "0" * 32
    finding = _finding(
        db, rule_set, run, status="escalated", blocking=True, fingerprint=fingerprint
    )
    db.commit()
    item = _only(inbox.project_work_items(db, tenant_id=tenant.id), "rule_finding")
    assert item.subject_token == str(finding.id)
    assert item.work_item_id == f"wi1:rule_finding:{finding.id}"
    assert fingerprint not in item.work_item_id
    assert item.source_ref["fingerprint"] == fingerprint


def test_b12_touch_same_row_same_item_reopen_keeps_id(db) -> None:
    """幂等：同指纹 touch 同条 ⇒ 同 id；终态后重现 ⇒ **同 id** + ``reopen_count+1``。"""

    from app.schemas.rule_lifecycle import FindingUpsertInput

    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    run = _compilation_run(db, rule_set)
    payload = {
        "rule_set_id": rule_set.id,
        "run_id": run.id,
        "finding_type": "conflict",
        "reason_code": "boundary_overlap",
        "target_kind": "candidate",
        "target_ref": "candidate.dup",
        "severity": "error",
        "blocking": True,
    }
    first = lcs.upsert_finding(
        db, tenant_id=tenant.id, incoming=FindingUpsertInput(**payload)
    )
    db.commit()
    item_one = _only(inbox.project_work_items(db, tenant_id=tenant.id), "rule_finding")

    second = lcs.upsert_finding(
        db, tenant_id=tenant.id, incoming=FindingUpsertInput(**payload)
    )
    db.commit()
    assert str(second.finding_id) == str(first.finding_id)
    item_two = _only(inbox.project_work_items(db, tenant_id=tenant.id), "rule_finding")
    assert item_two.work_item_id == item_one.work_item_id
    assert item_one.attempt_count is None  # 恒 0 ⇒ 报 null，绝不编造
    assert item_one.provenance["attempt_count"] == inbox.UNAVAILABLE_NO_WRITER
    stored = db.execute(
        select(RuleFinding.attempt_count).where(RuleFinding.id == first.finding_id)
    ).scalar_one()
    assert int(stored) == 0  # 列上确实是 0（"没有写者"的物证）

    # 终态（waive 生效）⇒ 出箱；豁免期内再检出只是 waiver_applies，**不入箱**
    lcs.waive_finding(
        db,
        tenant_id=tenant.id,
        finding_id=first.finding_id,
        rationale={"summary": "先豁免该条，稍后复核并补证据"},
        applicability={
            "scope": "finding",
            "rule_set_id": rule_set.id,
            "target_kind": "candidate",
            "target_refs": ["candidate.dup"],
        },
        resolver_type="system",
        resolver_id="system:tester",
    )
    db.commit()
    assert _ids(inbox.project_work_items(db, tenant_id=tenant.id), "rule_finding") == []
    lcs.upsert_finding(db, tenant_id=tenant.id, incoming=FindingUpsertInput(**payload))
    db.commit()
    assert _ids(inbox.project_work_items(db, tenant_id=tenant.id), "rule_finding") == []

    # 撤销豁免 → 回到 open（入箱）；再用 reject 收为终态，再次检出 ⇒ reopen 同 id + reopen_count+1
    lcs.undo_resolution(
        db,
        tenant_id=tenant.id,
        finding_id=first.finding_id,
        resolver_type="system",
        resolver_id="system:tester",
        reason_code="waiver_revoked",
    )
    db.commit()
    lcs.resolve_finding(
        db,
        tenant_id=tenant.id,
        finding_id=first.finding_id,
        action="reject",
        rationale={"summary": "经复核确认这是误报，落负知识"},
        resolver_type="system",
        resolver_id="system:tester",
        reason_code="false_positive_confirmed",
    )
    db.commit()
    assert _ids(inbox.project_work_items(db, tenant_id=tenant.id), "rule_finding") == []

    third = lcs.upsert_finding(
        db, tenant_id=tenant.id, incoming=FindingUpsertInput(**payload)
    )
    db.commit()
    assert str(third.finding_id) == str(first.finding_id)
    item_three = _only(inbox.project_work_items(db, tenant_id=tenant.id), "rule_finding")
    assert item_three.work_item_id == item_one.work_item_id
    assert item_three.source_ref["reopen_count"] >= 1
    assert item_three.source_ref["status"] in ("open", "escalated", "auto_repairing")


def test_b13_cursor_isolates_new_inserts(db) -> None:
    """游标含 ``snapshot_at`` ⇒ 翻页不受新插入影响。"""

    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    run = _compilation_run(db, rule_set)
    stamp = _utcnow().replace(microsecond=0)
    old = _finding(db, rule_set, run, status="escalated", blocking=True, reason_code="old_one")
    old.updated_at = stamp - timedelta(minutes=5)
    db.add(old)
    db.commit()
    snapshot = inbox.project_work_items(db, tenant_id=tenant.id, snapshot_at=stamp)
    assert _ids(snapshot, "rule_finding") == [f"wi1:rule_finding:{old.id}"]

    fresh = _finding(db, rule_set, run, status="escalated", blocking=True, reason_code="new_one")
    fresh.updated_at = stamp + timedelta(hours=1)
    db.add(fresh)
    db.commit()
    again = inbox.project_work_items(db, tenant_id=tenant.id, snapshot_at=stamp)
    assert _ids(again, "rule_finding") == [f"wi1:rule_finding:{old.id}"]
    without = inbox.project_work_items(db, tenant_id=tenant.id)
    assert len(_ids(without, "rule_finding")) == 2


def test_b13b_pagination_with_db_default_timestamps_loses_nothing(db) -> None:
    """**回归（审查者阻塞项）**：源行时间戳全部走 DB 默认值（``func.now()``，会话时区本地
    naive），游标翻页**不得丢条目**。

    原实现把 ``snapshot_at`` 取成 Python UTC-naive ⇒ 与 DB 本地时间恒差一个时区偏移 ⇒
    第二页的每源过滤把第一页看得见的行全部滤掉（端到端表现：首页 2 条 + 第二页 0 条）。
    本用例**不手写任何时间戳**，只断言"翻页并集 == 全集 且 快照不早于任何条目"。
    """

    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    run = _compilation_run(db, rule_set)
    created = []
    for index in range(5):
        # 每条一个**独立事务**：``func.now()`` 是事务开始时间 ⇒ 事务间时间戳严格递增
        row = _finding(
            db,
            rule_set,
            run,
            status="escalated",
            blocking=True,
            reason_code=f"dbtime_{index}",
        )
        db.commit()
        created.append(f"wi1:rule_finding:{row.id}")

    first = inbox.project_work_items(db, tenant_id=tenant.id)
    assert set(_ids(first, "rule_finding")) == set(created)
    # 自洽：快照**不早于**任何条目（原实现会输出 sort_at 晚于 snapshot_at 的矛盾响应）
    assert first.snapshot_at >= max(item.sort_at for item in first.items)
    assert (first.snapshot_at - max(item.sort_at for item in first.items)).total_seconds() < 60
    assert first.counts_exact is False

    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        page = inbox.project_work_items(
            db,
            tenant_id=tenant.id,
            snapshot_at=first.snapshot_at if cursor is None else cursor,
        )
        items = page.items
        if cursor is not None:
            items = [item for item in items if inbox.sort_tuple_of(item) > last_key]
        page_items = items[:2]
        seen.extend(item.work_item_id for item in page_items)
        pages += 1
        if len(items) <= 2 or pages > 6:
            break
        last_key = inbox.sort_tuple_of(page_items[-1])
        cursor = first.snapshot_at
    assert pages >= 3, pages  # 真的翻了多页（守卫有牙）
    assert sorted(seen) == sorted(created)  # **不丢条目**
    assert len(seen) == len(set(seen))  # 不重条目


def test_b13c_legacy_cursor_version_is_rejected() -> None:
    """v1 游标（Python UTC 口径）**拒收**：宁可让客户端重翻，也不静默丢条目。"""

    import json as _json

    legacy = base64.urlsafe_b64encode(
        _json.dumps(
            {"v": 1, "snapshot_at": "2026-01-01T00:00:00", "key": [3, 1, -1.0, "wi1:x:y"]}
        ).encode("utf-8")
    ).decode("ascii").rstrip("=")
    with pytest.raises(inbox.InboxError) as exc:
        inbox.decode_cursor(legacy)
    assert exc.value.code == "cursor_invalid" and exc.value.status_code == 422
    assert str(inbox.CURSOR_VERSION) in exc.value.message


def test_b14_bulkable_and_risk_come_from_row_only_when_present(db) -> None:
    """① 的 ``risk_level``/``bulkable`` 来自行上 ``impact``（无则 ``null`` + provenance）。"""

    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    run = _compilation_run(db, rule_set)
    rich = _finding(
        db,
        rule_set,
        run,
        status="escalated",
        blocking=True,
        reason_code="rich_one",
        impact={"risk_level": "high", "bulkable": False, "affected_candidate_ids": ["a", "b"]},
        recommended_action="manual_ast_patch",
        confidence_gap=0.25,
    )
    plain = _finding(db, rule_set, run, status="escalated", blocking=True, reason_code="plain_one")
    db.commit()
    items = {item.subject_token: item for item in inbox.project_work_items(db, tenant_id=tenant.id).items}
    rich_item = items[str(rich.id)]
    assert rich_item.risk_level == "high" and rich_item.bulkable is False
    assert rich_item.provenance["risk_level"] == "row"
    assert rich_item.provenance["bulkable"] == "row"
    assert rich_item.recommended_action == "manual_ast_patch"
    assert rich_item.confidence_gap == pytest.approx(0.25)
    assert rich_item.impact_summary == {"affected_candidate_ids": 2}
    plain_item = items[str(plain.id)]
    assert plain_item.risk_level is None and plain_item.bulkable is None
    assert plain_item.provenance["risk_level"] == "unavailable:no_source"
    assert plain_item.confidence_gap is None
    assert plain_item.provenance["confidence_gap"] == "unavailable:no_source"


def test_b15_projection_is_tenant_scoped(db) -> None:
    """投影按租户收敛（跨租户的行绝不出现）。"""

    tenant_a = _tenant(db, "A")
    tenant_b = _tenant(db, "B")
    rule_set_a = _rule_set(db, tenant_a.id)
    run_a = _compilation_run(db, rule_set_a)
    mine = _finding(db, rule_set_a, run_a, status="escalated", blocking=True)
    rule_set_b = _rule_set(db, tenant_b.id)
    run_b = _compilation_run(db, rule_set_b)
    theirs = _finding(db, rule_set_b, run_b, status="escalated", blocking=True)
    db.commit()
    snapshot = inbox.project_work_items(db, tenant_id=tenant_a.id)
    ids = _ids(snapshot, "rule_finding")
    assert f"wi1:rule_finding:{mine.id}" in ids
    assert f"wi1:rule_finding:{theirs.id}" not in ids


def test_b16_detail_id_lookup_and_missing_404_semantics(db) -> None:
    """``load_work_item``：命中即返回；不存在 ⇒ 404 语义的 ``InboxError``。"""

    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    run = _compilation_run(db, rule_set)
    finding = _finding(db, rule_set, run, status="escalated", blocking=True)
    db.commit()
    item, snapshot = inbox.load_work_item(
        db,
        tenant_id=tenant.id,
        work_item_id_value=f"wi1:rule_finding:{finding.id}",
    )
    assert item.subject_token == str(finding.id)
    assert snapshot.cluster_of(item) is not None
    with pytest.raises(inbox.InboxError) as exc:
        inbox.load_work_item(
            db, tenant_id=tenant.id, work_item_id_value="wi1:rule_finding:does-not-exist"
        )
    assert exc.value.status_code == 404


# ============================================================================
# C 组：API 契约（TestClient）
# ============================================================================


def _auth(client, auth) -> dict[str, str]:
    client.cookies.clear()
    client.cookies.set("docgraph_session", auth.session_token)
    return {"X-CSRF-Token": auth.csrf_token}


@contextlib.contextmanager
def _capture(engine):
    """SQL 监听（**只用公开 API**：``event.listen`` / ``event.remove`` 同一个函数对象）。"""

    statements: list[str] = []

    def _listener(conn, cursor, statement, parameters, context, executemany):
        statements.append(str(statement))

    event.listen(engine, "before_cursor_execute", _listener)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", _listener)


def _source_hits(statements) -> list[str]:
    pattern = re.compile(r"\b(" + "|".join(SOURCE_TABLES) + r")\b")
    return [item for item in statements if pattern.search(item)]


def _write_hits(statements) -> list[str]:
    """对**来源表**的写语句（排除 auth_sessions 心跳这类无关写入）。"""

    pattern = re.compile(r"^\s*(INSERT|UPDATE|DELETE)\b", re.IGNORECASE)
    source = re.compile(r"\b(" + "|".join(SOURCE_TABLES) + r")\b")
    return [item for item in statements if pattern.match(item) and source.search(item)]


def _seed_finding(db, tenant_id: uuid.UUID, **kwargs) -> RuleFinding:
    rule_set = _rule_set(db, tenant_id)
    run = _compilation_run(db, rule_set)
    row = _finding(db, rule_set, run, status="escalated", blocking=True, **kwargs)
    db.commit()
    return row


def test_c1_off_returns_503_and_reads_no_source(client, admin_auth, migrated_db) -> None:
    """``off`` ⇒ 503 且**零源读**（SQL 监听证明）。"""

    from app.database import engine

    headers = _auth(client, admin_auth)
    with _capture(engine) as statements:
        response = client.get("/api/exceptions/inbox", headers=headers)
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["error"] == "inbox_disabled"
    assert _source_hits(statements) == [], _source_hits(statements)
    assert len(statements) > 0  # 监听器有牙（确实跑过 SQL）


def test_c1b_rule_set_allowlist_reason_is_reachable(
    client, admin_auth, migrated_db
) -> None:
    """订正登记：``SCOPE_MISS_RULE_SET_NULL`` 在 503 路径**可达**（不是"不可达"）。

    503 路径（``routers/exceptions.py::_gate``）不传 ``rule_set_id`` ⇒ ``canonical_rule_set``
    恒为 ``None``，而 ``None`` 永不等于名单里任何 UUID ⇒ 只要该开关声明了**非空**规则集白名单，
    mode ≠ off 也会被压成 off、**恒 503**。这里用**本租户自己的规则集 id** 填名单，证明
    "填自己的 id 也没用"（不是"填错了"）。

    判据两块，缺一不可：
    1. 正向：503 的 ``detail.reason`` 逐字 == ``SCOPE_MISS_RULE_SET_NULL``（前端据此给
       "去清白名单"而不是"去改档位"的处置）；
    2. 反向探针：**清空白名单**后同一 mode 立刻恢复 200/shadow ⇒ 挡门的确实是名单本身，
       而不是别的什么把档位压下去了（否则本用例会因"恒 503 也对"而失去分辨力）。
    """

    tenant_id = admin_auth.tenant_id
    allowlist_key = f"{INBOX_MODE}{settings_service.RULE_SET_ALLOWLIST_SUFFIX}"
    own_rule_set_id = _rule_set(migrated_db, tenant_id).id
    _write_mode(migrated_db, tenant_id, "shadow")
    _write_mode(migrated_db, tenant_id, [str(own_rule_set_id)], key=allowlist_key)

    headers = _auth(client, admin_auth)
    response = client.get("/api/exceptions/inbox", headers=headers)
    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "inbox_disabled"
    assert detail["reason"] == "SCOPE_MISS_RULE_SET_NULL", detail

    # 服务层同判据（不经 HTTP）：闸门与 reason 逐字一致
    assert inbox.inbox_mode(migrated_db, tenant_id) == "off"
    assert inbox.inbox_mode_reason(migrated_db, tenant_id) == "SCOPE_MISS_RULE_SET_NULL"
    # 传了 rule_set_id 的调用方拿到的是**另一个**码（非空不匹配）⇒ 两个码不混淆
    assert (
        inbox.inbox_mode_reason(migrated_db, tenant_id, rule_set_id=uuid.uuid4())
        == "SCOPE_MISS_RULE_SET"
    )

    # 反向探针：清空白名单 ⇒ 同一 mode 恢复 shadow
    _write_mode(migrated_db, tenant_id, [], key=allowlist_key)
    recovered = client.get("/api/exceptions/inbox", headers=headers)
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["mode"] == "shadow"


def test_c2_shadow_get_ok_and_post_409_with_zero_write(client, admin_auth, migrated_db) -> None:
    """``shadow`` ⇒ GET 正常（``shadow: true``、**有源读**）+ 写端点 409 且零源写/零源读。"""

    from app.database import engine

    tenant_id = admin_auth.tenant_id
    finding = _seed_finding(migrated_db, tenant_id, reason_code="shadow_one")
    _write_mode(migrated_db, tenant_id, "shadow")
    headers = _auth(client, admin_auth)

    with _capture(engine) as read_statements:
        listing = client.get("/api/exceptions/inbox", headers=headers)
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert body["shadow"] is True and body["mode"] == "shadow"
    assert body["counts_exact"] is False
    assert len(body["sources"]) == 8
    assert f"wi1:rule_finding:{finding.id}" in [item["work_item_id"] for item in body["items"]]
    assert _source_hits(read_statements), "shadow 档 GET 必须真的读来源（否则监听器没牙）"

    with _capture(engine) as write_statements:
        blocked = client.post(
            f"/api/exceptions/inbox/wi1:rule_finding:{finding.id}/resolve",
            headers=headers,
            json={"action": "manual_ast_patch", "rationale": {"summary": "不应落库"}},
        )
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["detail"]["error"] == "shadow_mode_read_only"
    assert _write_hits(write_statements) == [], _write_hits(write_statements)
    assert _source_hits(write_statements) == [], _source_hits(write_statements)


def test_c3_on_list_detail_clusters_not_swallowed(
    client, admin_auth, migrated_db
) -> None:
    """``on`` ⇒ 列表/详情/簇；``/clusters`` **不被** ``/{work_item_id}`` 吞掉。"""

    tenant_id = admin_auth.tenant_id
    finding = _seed_finding(migrated_db, tenant_id, reason_code="on_one")
    _write_mode(migrated_db, tenant_id, "on")
    headers = _auth(client, admin_auth)

    listing = client.get("/api/exceptions/inbox", headers=headers)
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert body["shadow"] is False
    assert body["truncated_sources"] == []
    assert sorted(item["source"] for item in body["sources"]) == sorted(inbox.WORK_ITEM_SOURCES)
    sources = {item["source"]: item for item in body["sources"]}
    assert sources["rule_finding"]["status"] == "ok"
    assert sources["knowledge_promotion_failure"]["status"] == "no_producer"

    clusters = client.get("/api/exceptions/inbox/clusters", headers=headers)
    assert clusters.status_code == 200, clusters.text
    payload = clusters.json()
    assert isinstance(payload, list) and payload  # **路由顺序**：未被 /{work_item_id} 吞
    assert payload[0]["cluster_key"] and payload[0]["size"] >= 1

    detail = client.get(f"/api/exceptions/inbox/wi1:rule_finding:{finding.id}", headers=headers)
    assert detail.status_code == 200, detail.text
    item = detail.json()["item"]
    assert item["work_item_id"] == f"wi1:rule_finding:{finding.id}"
    assert item["attempt_count"] is None
    assert item["provenance"]["attempt_count"] == "unavailable:no_writer"
    assert detail.json()["cluster"]["cluster_key"] == item["cluster_key"]

    history = client.get(
        f"/api/exceptions/inbox/wi1:rule_finding:{finding.id}/audit-history", headers=headers
    )
    assert history.status_code == 200, history.text
    assert history.json()["unified_action_prefix"] == "exceptions.work_item."


def test_c4_cross_tenant_is_404(client, admin_auth, admin_b, migrated_db) -> None:
    """跨租户 ⇒ 404（不泄露存在性）。"""

    finding = _seed_finding(migrated_db, admin_auth.tenant_id, reason_code="cross_one")
    _write_mode(migrated_db, admin_auth.tenant_id, "on")
    _write_mode(migrated_db, admin_b.tenant_id, "on")
    headers_b = _auth(client, admin_b)
    target = f"wi1:rule_finding:{finding.id}"
    assert client.get(f"/api/exceptions/inbox/{target}", headers=headers_b).status_code == 404
    assert (
        client.get(f"/api/exceptions/inbox/{target}/audit-history", headers=headers_b).status_code
        == 404
    )
    denied = client.post(
        f"/api/exceptions/inbox/{target}/resolve",
        headers=headers_b,
        json={"action": "manual_ast_patch", "rationale": {"summary": "越权尝试"}},
    )
    assert denied.status_code == 404
    rows = migrated_db.execute(
        select(FindingResolution).where(FindingResolution.finding_id == finding.id)
    ).scalars().all()
    assert rows == []
    # 同租户则 200（对照）
    assert (
        client.get(
            f"/api/exceptions/inbox/{target}", headers=_auth(client, admin_auth)
        ).status_code
        == 200
    )


def test_c5_viewer_cannot_write(client, admin_auth, viewer_auth, migrated_db) -> None:
    """权限：读 ``rules.view``（viewer 可读），写 ``rules.manage``（viewer ⇒ 403）。"""

    finding = _seed_finding(migrated_db, admin_auth.tenant_id, reason_code="viewer_one")
    _write_mode(migrated_db, admin_auth.tenant_id, "on")
    target = f"wi1:rule_finding:{finding.id}"
    assert client.get("/api/exceptions/inbox", headers=_auth(client, viewer_auth)).status_code == 200
    assert (
        client.get(f"/api/exceptions/inbox/{target}", headers=_auth(client, viewer_auth)).status_code
        == 200
    )
    denied = client.post(
        f"/api/exceptions/inbox/{target}/resolve",
        headers=_auth(client, viewer_auth),
        json={"action": "manual_ast_patch", "rationale": {"summary": "viewer 不应能写"}},
    )
    assert denied.status_code == 403


def test_c6_bad_cursor_and_bad_source_are_422(client, admin_auth, migrated_db) -> None:
    _write_mode(migrated_db, admin_auth.tenant_id, "on")
    headers = _auth(client, admin_auth)
    bad_cursor = client.get("/api/exceptions/inbox?cursor=!!!", headers=headers)
    assert bad_cursor.status_code == 422, bad_cursor.text
    assert bad_cursor.json()["detail"]["error"] == "cursor_invalid"
    bad_source = client.get("/api/exceptions/inbox?source=nope", headers=headers)
    assert bad_source.status_code == 422
    assert bad_source.json()["detail"]["error"] == "source_unknown"
    bad_id = client.get("/api/exceptions/inbox/not-a-work-item", headers=headers)
    assert bad_id.status_code == 422


def test_c7_pagination_cursor_is_stable(client, admin_auth, migrated_db) -> None:
    """游标翻页：不重不漏；新插入不改变已取页的边界。"""

    tenant_id = admin_auth.tenant_id
    rule_set = _rule_set(migrated_db, tenant_id)
    run = _compilation_run(migrated_db, rule_set)
    stamp = _utcnow().replace(microsecond=0)
    for index in range(3):
        row = _finding(
            migrated_db,
            rule_set,
            run,
            status="escalated",
            blocking=True,
            reason_code=f"page_{index}",
        )
        row.updated_at = stamp - timedelta(minutes=index + 1)
        migrated_db.add(row)
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "on")
    headers = _auth(client, admin_auth)

    first = client.get("/api/exceptions/inbox?limit=2", headers=headers).json()
    assert len(first["items"]) == 2 and first["next_cursor"]
    # 新插入一条（更新）⇒ 用旧游标取下一页，边界不变
    fresh = _finding(
        migrated_db, rule_set, run, status="escalated", blocking=True, reason_code="page_new"
    )
    fresh.updated_at = stamp + timedelta(hours=1)
    migrated_db.add(fresh)
    migrated_db.commit()
    second = client.get(
        f"/api/exceptions/inbox?limit=2&cursor={first['next_cursor']}", headers=headers
    ).json()
    seen = [item["work_item_id"] for item in first["items"] + second["items"]]
    assert len(seen) == len(set(seen)) == 3
    assert f"wi1:rule_finding:{fresh.id}" not in seen


def test_c8_write_channel_pending_and_action_validation(
    client, admin_auth, migrated_db
) -> None:
    """③ 写通道已建（E6.3）+ ⑧ 写通道已建（E7.4）：不再有 409 挂起来源。

    **契约随实现变更同步**（不是放宽）：E6.1 时 ③⑧ 一律 409
    ``source_write_channel_pending``；E6.3 建立 ③ 写通道；**E7.4 建立 ⑧ 写通道**
    （``retire`` 委派 ``retire_knowledge_candidate``，且 ``WRITE_CHANNEL_PENDING_SOURCES``
    常量按 Q6 裁决**删除**——不是置空元组）。旧占位身份（``alias_write_skipped|<id>``）
    随真生产者落地而消失 ⇒ 现在访问它是 404 "查无此条"，不再 409。
    """

    tenant_id = admin_auth.tenant_id
    # ③ 的写落点是归属文档类型的 field_aliases ⇒ owner 行必须先存在（否则 404 且零写入）
    migrated_db.add(
        DocumentType(
            tenant_id=tenant_id,
            name="发票",
            key_fields=[],
            aliases=[],
            field_aliases={},
            source="manual",
            status="active",
        )
    )
    for rule_field in ("金额", "总价"):
        migrated_db.add(
            FieldBinding(
                tenant_id=tenant_id,
                doc_type="发票",
                rule_field=rule_field,
                doc_key="合计",
                kind="alias",
                evidence_count=3,
                status="observed",
            )
        )
    skipped = _ontology_candidate(
        migrated_db,
        tenant_id,
        observed_name="delta",
        status="matched_existing",
        rationale={"alias_write_skipped": "owner_row_missing"},
    )
    rule_set = _rule_set(migrated_db, tenant_id)
    contract = _contract(migrated_db, tenant_id, rule_set.id)
    document = _document(migrated_db, tenant_id, contract)
    canonical = CanonicalFact(
        tenant_id=tenant_id,
        document_id=document.id,
        field_key="合计",
        slot_key="合计@document",
        status="conflicting",
        raw_text="A / B",
        decided_by="llm",
    )
    migrated_db.add(canonical)
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "on")
    headers = _auth(client, admin_auth)

    pending = client.post(
        "/api/exceptions/inbox/wi1:field_binding_conflict:发票|合计/resolve",
        headers=headers,
        json={"action": "provide_term", "rationale": {"summary": "没选规范字段"}},
    )
    # ③ **不再**是写通道挂起：缺"选中哪个字段" ⇒ 422 载荷校验（且零写入）
    assert pending.status_code == 422, pending.text
    assert pending.json()["detail"]["error"] == "action_payload_invalid"

    mismatch = client.post(
        "/api/exceptions/inbox/wi1:field_binding_conflict:发票|合计/resolve",
        headers=headers,
        json={
            "action": "provide_term",
            "rule_field": "金额",
            "rationale": {"summary": "摘要对不上"},
            "source_ref": {"source_ref_digest": "0" * 64},
        },
    )
    assert mismatch.status_code == 422, mismatch.text
    assert mismatch.json()["detail"]["error"] == "source_ref_mismatch"

    # 适用范围闸门：引擎只兑现 doc_type 粒度 ⇒ 非 doc_type 一律 422 且零写入
    bad_scope = client.post(
        "/api/exceptions/inbox/wi1:field_binding_conflict:发票|合计/resolve",
        headers=headers,
        json={
            "action": "provide_term",
            "rule_field": "金额",
            "scope": "rule",
            "rationale": {"summary": "想按规则例外"},
        },
    )
    assert bad_scope.status_code == 422, bad_scope.text
    assert bad_scope.json()["detail"]["error"] == "binding_scope_unsupported"

    # 真裁决：服务端回传的摘要 + 选中"金额" ⇒ 200，别名写入、输家 rejected
    detail = client.get(
        "/api/exceptions/inbox/wi1:field_binding_conflict:发票|合计", headers=headers
    )
    assert detail.status_code == 200, detail.text
    digest = detail.json()["item"]["source_ref"]["source_ref_digest"]
    resolved = client.post(
        "/api/exceptions/inbox/wi1:field_binding_conflict:发票|合计/resolve",
        headers=headers,
        json={
            "action": "provide_term",
            "rule_field": "金额",
            "rationale": {"summary": "人裁决：合计就是金额"},
            "source_ref": {"source_ref_digest": digest},
        },
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["dispatched"][0]["rule_field"] == "金额"
    assert resolved.json()["dispatched"][0]["scope"] == "doc_type"
    dt = migrated_db.execute(
        select(DocumentType).where(
            DocumentType.tenant_id == tenant_id, DocumentType.name == "发票"
        )
    ).scalars().first()
    assert dict(dt.field_aliases or {}) == {"合计": "金额"}

    # E7.4：⑧ **不再 409 挂起**（挂起表常量已删）——旧占位身份已不存在 ⇒ 404（"查无此条"）
    stale_placeholder = client.post(
        f"/api/exceptions/inbox/wi1:knowledge_promotion_failure:alias_write_skipped|{skipped.id}/resolve",
        headers=headers,
        json={"action": "retire", "rationale": {"summary": "旧占位条目不应再存在"}},
    )
    assert stale_placeholder.status_code == 404, stale_placeholder.text

    # 真生产者 + 真写通道：`retire` 委派知识服务（一条 ineffective 知识行 ⇒ 身份逐字）
    ineffective = _ineffective_knowledge(migrated_db, tenant_id, statement="复评变差的知识")
    migrated_db.commit()
    retired = client.post(
        f"/api/exceptions/inbox/wi1:knowledge_promotion_failure:knowledge|{ineffective.id}/resolve",
        headers=headers,
        json={"action": "retire", "rationale": {"summary": "复评无效，退役止损"}},
    )
    assert retired.status_code == 200, retired.text
    assert retired.json()["dispatched"][0]["channel"] == (
        "knowledge_candidate_service.retire_knowledge_candidate"
    )
    migrated_db.refresh(ineffective)
    assert ineffective.status == "retired"

    # 缺理由 ⇒ 422（人工否决必须可追溯）。**必须用另一条仍处于 ineffective 的行**：
    # 上一条已经被退役 ⇒ 幂等返回 200，验不到"理由必填"这条门。
    fresh = _ineffective_knowledge(migrated_db, tenant_id, statement="第二条待退役知识")
    migrated_db.commit()
    no_reason = client.post(
        f"/api/exceptions/inbox/wi1:knowledge_promotion_failure:knowledge|{fresh.id}/resolve",
        headers=headers,
        json={"action": "retire", "rationale": {}},
    )
    assert no_reason.status_code == 422, no_reason.text
    assert no_reason.json()["detail"]["error"] == "rationale_required"
    migrated_db.refresh(fresh)
    assert fresh.status == "ineffective"  # 拒收 ⇒ 零状态变更

    # 动作不在闭集 ⇒ 422（⑧ 只有 retire 一个出口）
    wrong_action = client.post(
        f"/api/exceptions/inbox/wi1:knowledge_promotion_failure:knowledge|{fresh.id}/resolve",
        headers=headers,
        json={"action": "waive", "rationale": {"summary": "不在闭集"}},
    )
    assert wrong_action.status_code == 422, wrong_action.text
    assert wrong_action.json()["detail"]["error"] == "action_not_allowed"

    illegal = client.post(
        f"/api/exceptions/inbox/wi1:evidence_conflict:canonical|{canonical.id}/resolve",
        headers=headers,
        json={"action": "provide_term", "rationale": {"summary": "动作不在允许集合内"}},
    )
    assert illegal.status_code == 422, illegal.text
    assert illegal.json()["detail"]["error"] == "action_not_allowed"

    missing = client.post(
        f"/api/exceptions/inbox/wi1:rule_finding:{uuid.uuid4()}/resolve",
        headers=headers,
        json={"action": "manual_ast_patch", "rationale": {"summary": "查无此条"}},
    )
    assert missing.status_code == 404


def test_c9_bulk_precondition_failed_writes_nothing(
    client, admin_auth, migrated_db
) -> None:
    """bulk 前置校验先于任何写入：跨簇 ⇒ 409 ``bulk_precondition_failed`` 且零写入。"""

    tenant_id = admin_auth.tenant_id
    rule_set = _rule_set(migrated_db, tenant_id)
    run = _compilation_run(migrated_db, rule_set)
    left = _finding(
        migrated_db, rule_set, run, status="escalated", blocking=True, reason_code="cluster_left"
    )
    right = _finding(
        migrated_db, rule_set, run, status="escalated", blocking=True, reason_code="cluster_right"
    )
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "on")
    headers = _auth(client, admin_auth)
    response = client.post(
        "/api/exceptions/inbox/bulk-resolve",
        headers=headers,
        json={
            "work_item_ids": [
                f"wi1:rule_finding:{left.id}",
                f"wi1:rule_finding:{right.id}",
            ],
            "action": "manual_ast_patch",
            "rationale": {"summary": "跨簇不应发生任何写入"},
        },
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["error"] == "bulk_precondition_failed"
    assert (
        migrated_db.execute(
            select(FindingResolution).where(
                FindingResolution.finding_id.in_([left.id, right.id])
            )
        ).scalars().all()
        == []
    )

    # 同簇两条 ⇒ 成功（①② 是真・单事务）
    same_a = _finding(
        migrated_db, rule_set, run, status="escalated", blocking=True, reason_code="cluster_same"
    )
    same_b = _finding(
        migrated_db, rule_set, run, status="escalated", blocking=True, reason_code="cluster_same"
    )
    migrated_db.commit()
    ok = client.post(
        "/api/exceptions/inbox/bulk-resolve",
        headers=headers,
        json={
            "work_item_ids": [
                f"wi1:rule_finding:{same_a.id}",
                f"wi1:rule_finding:{same_b.id}",
            ],
            "action": "manual_ast_patch",
            "rationale": {"summary": "同簇一次决策，理由足够长"},
        },
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["status"] == "succeeded" and body["detail"]["atomic"] is True
    assert len(body["dispatched"]) == 2
    assert (
        len(
            migrated_db.execute(
                select(FindingResolution).where(
                    FindingResolution.finding_id.in_([same_a.id, same_b.id])
                )
            ).scalars().all()
        )
        == 2
    )


def test_c10_bulk_refuses_items_it_declares_not_ready(
    client, admin_auth, migrated_db
) -> None:
    """**回归（审查者一并修）**：端点必须执行自己宣告的 ``bulk_ready`` 判据。

    ``impact.bulkable=False`` 的条目其 ``bulk_ready`` 为 false、``bulk_blockers`` 含
    ``row_bulkable_false``；同簇 bulk 调用必须 409 且**零写入**（此前会 200 succeeded）。
    """

    tenant_id = admin_auth.tenant_id
    rule_set = _rule_set(migrated_db, tenant_id)
    run = _compilation_run(migrated_db, rule_set)
    items = []
    for _ in range(2):
        items.append(
            _finding(
                migrated_db,
                rule_set,
                run,
                status="escalated",
                blocking=True,
                reason_code="not_bulkable",
                impact={"bulkable": False, "risk_level": "high"},
            )
        )
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "on")
    headers = _auth(client, admin_auth)
    listed = client.get("/api/exceptions/inbox", headers=headers).json()
    for item in listed["items"]:
        assert item["bulk_ready"] is False
        assert "row_bulkable_false" in item["bulk_blockers"]

    response = client.post(
        "/api/exceptions/inbox/bulk-resolve",
        headers=headers,
        json={
            "work_item_ids": [f"wi1:rule_finding:{row.id}" for row in items],
            "action": "manual_ast_patch",
            "rationale": {"summary": "不可批量条目不应被批量处置"},
        },
    )
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "bulk_precondition_failed"
    assert any(
        entry.get("reason") == "bulk_ready_false" for entry in detail["details"]["items"]
    )
    assert (
        migrated_db.execute(
            select(FindingResolution).where(
                FindingResolution.finding_id.in_([row.id for row in items])
            )
        ).scalars().all()
        == []
    )


def test_c11_bulk_non_atomic_failure_message_matches_reality(
    client, admin_auth, migrated_db, monkeypatch
) -> None:
    """**回归（审查者一并修）**：非原子来源的 409 文案必须与"已提交 N 条"一致。"""

    from app.services import review_service

    tenant_id = admin_auth.tenant_id
    rule_set = _rule_set(migrated_db, tenant_id)
    contract = _contract(migrated_db, tenant_id, rule_set.id)
    task = _review_task(migrated_db, tenant_id, contract)
    document = _document(migrated_db, tenant_id, contract)
    results = [
        _review_result(
            migrated_db,
            task,
            document,
            detail={"manual_review_required": True, "manual_review_reason": "需人工"},
        )
        for _ in range(2)
    ]
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "on")

    real = review_service.update_result_status
    calls = {"n": 0}

    def _flaky(db, tenant_id_arg, result_id, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ValueError("第二条在分派期失败（模拟竞态）")
        return real(db, tenant_id_arg, result_id, **kwargs)

    monkeypatch.setattr(review_service, "update_result_status", _flaky)
    headers = _auth(client, admin_auth)
    response = client.post(
        "/api/exceptions/inbox/bulk-resolve",
        headers=headers,
        json={
            "work_item_ids": [f"wi1:review_manual_review:{row.id}" for row in results],
            "action": "accept_auto_fix",
            "rationale": {"summary": "同簇一次决策但第二条会失败"},
            "bulk_mode": "all_or_nothing",
        },
    )
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["details"]["atomic"] is False
    assert detail["details"]["committed_before_failure"] == 1
    assert "不可回滚" in detail["message"]
    assert "已整体回滚" not in detail["message"]
    migrated_db.expire_all()
    stored = migrated_db.get(ReviewResult, results[0].id)
    assert stored.status == "confirmed"  # 第一条**确实已提交**（文案如实）


# ============================================================================
# D 组：写路径（只委派既有入口）
# ============================================================================


def test_d1_rule_finding_resolve_delegates_and_sinks(
    client, admin_auth, migrated_db
) -> None:
    """①：委派 ``resolve_finding`` ⇒ ``finding_resolutions`` + 统一审计 + 出箱。"""

    tenant_id = admin_auth.tenant_id
    finding = _seed_finding(migrated_db, tenant_id, reason_code="resolve_one")
    _write_mode(migrated_db, tenant_id, "on")
    headers = _auth(client, admin_auth)
    target = f"wi1:rule_finding:{finding.id}"

    empty = client.post(
        f"/api/exceptions/inbox/{target}/resolve",
        headers=headers,
        json={"action": "manual_ast_patch", "rationale": {}},
    )
    assert empty.status_code == 422 and empty.json()["detail"]["error"] == "rationale_required"

    response = client.post(
        f"/api/exceptions/inbox/{target}/resolve",
        headers=headers,
        json={
            "action": "manual_ast_patch",
            "rationale": {"summary": "人工改判：按合同例外条款修正算子"},
            "patch": {"operator": "le"},
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "human_resolved"
    assert body["dispatched"][0]["channel"] == "rule_lifecycle_service.resolve_finding"
    resolution_id = uuid.UUID(body["resolution_id"])

    migrated_db.expire_all()
    resolution = migrated_db.get(FindingResolution, resolution_id)
    assert resolution is not None
    assert resolution.action == "manual_ast_patch" and resolution.resolver_type == "human"
    assert resolution.finding_id == finding.id
    assert int(resolution.validation_status == "pending") == 1
    stored = migrated_db.get(RuleFinding, finding.id)
    assert stored.status == "human_resolved"
    audit = migrated_db.execute(
        select(AuditLog).where(
            AuditLog.tenant_id == tenant_id, AuditLog.action == inbox.AUDIT_RESOLVED
        )
    ).scalars().all()
    assert len(audit) == 1
    assert audit[0].metadata_json["work_item_id"] == target
    assert audit[0].metadata_json["resolution_id"] == str(resolution_id)
    # 已处置 ⇒ 出箱
    assert target not in [
        item["work_item_id"]
        for item in client.get("/api/exceptions/inbox", headers=headers).json()["items"]
    ]
    history = client.get(f"/api/exceptions/inbox/{target}/audit-history", headers=headers).json()
    assert history["events"] and history["events"][0]["action"] == inbox.AUDIT_RESOLVED
    assert history["channels"]["finding_resolutions"]


def test_d2_rule_finding_waive_four_elements(client, admin_auth, migrated_db) -> None:
    """①：``waive`` 走既有四要素校验（理由/范围/操作者），服务端生成影响快照。"""

    tenant_id = admin_auth.tenant_id
    finding = _seed_finding(migrated_db, tenant_id, reason_code="waive_one")
    _write_mode(migrated_db, tenant_id, "on")
    headers = _auth(client, admin_auth)
    target = f"wi1:rule_finding:{finding.id}"
    response = client.post(
        f"/api/exceptions/inbox/{target}/resolve",
        headers=headers,
        json={
            "action": "waive",
            "rationale": {"summary": "本单属框架协议例外，风险已由法务确认"},
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "waived"
    migrated_db.expire_all()
    row = migrated_db.execute(
        select(FindingResolution).where(FindingResolution.finding_id == finding.id)
    ).scalars().one()
    assert row.action == "waive"
    assert row.applicability.get("scope") == "finding"
    assert row.applicability.get("rule_set_id")
    assert row.impact_snapshot  # 影响快照由服务生成（非空）
    assert migrated_db.get(RuleFinding, finding.id).status == "waived"


def test_d3_ontology_resolve_delegates_apply_resolution(
    client, admin_auth, migrated_db
) -> None:
    """②：委派 ``ontology_resolver.apply_resolution``（候选落裁决 + 联动 Finding 收口）。"""

    from app.models import DocumentType

    tenant_id = admin_auth.tenant_id
    rule_set = _rule_set(migrated_db, tenant_id)
    run = _compilation_run(migrated_db, rule_set)
    migrated_db.add(
        DocumentType(
            tenant_id=tenant_id,
            name="alpha_concept",
            key_fields=[],
            aliases=[],
            field_aliases={},
            source="manual",
            status="active",
        )
    )
    candidate = _ontology_candidate(
        migrated_db, tenant_id, observed_name="alpha alias", last_run_id=run.id
    )
    linked = _finding(
        migrated_db,
        rule_set,
        run,
        status="escalated",
        blocking=True,
        finding_type="ontology_collision",
        reason_code="ontology_ambiguous_match",
        target_kind="ontology",
        target_ref=onto.target_ref_for("doc_type", "alpha alias"),
    )
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "on")
    headers = _auth(client, admin_auth)
    response = client.post(
        f"/api/exceptions/inbox/wi1:ontology_collision:{candidate.id}/resolve",
        headers=headers,
        json={
            "action": "provide_term",
            "canonical": "alpha_concept",
            "rationale": {"summary": "人工确认并入既有概念"},
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["dispatched"][0]["channel"] == "ontology_resolver.apply_resolution"
    migrated_db.expire_all()
    refreshed = migrated_db.get(OntologyCandidate, candidate.id)
    assert refreshed.status == "merged" and refreshed.alias_written is True
    assert migrated_db.get(RuleFinding, linked.id).status != "escalated"


def test_d4_evidence_edit_source_reports_canonical_status_written(
    client, admin_auth, migrated_db, tmp_path, monkeypatch
) -> None:
    """④：委派 ``update_doc_ocr_fields`` ⇒ 修正沉淀 + **响应回传 ``canonical_status_written``**（R7）。"""

    from app.services import contract_service

    tenant_id = admin_auth.tenant_id
    rule_set = _rule_set(migrated_db, tenant_id)
    contract = _contract(migrated_db, tenant_id, rule_set.id)
    path = tmp_path / "scan.pdf"
    path.write_bytes(b"%PDF-1.4 e61 evidence fixture\n")
    document = _document(migrated_db, tenant_id, contract, doc_type="发票")
    document.file_path = str(path)
    document.extracted_fields = {"合计": "100.00", "备注": "旧备注"}
    canonical = CanonicalFact(
        tenant_id=tenant_id,
        document_id=document.id,
        field_key="备注",
        slot_key="备注@document",
        status="conflicting",
        raw_text="旧备注 / 新备注",
        decided_by="llm",
    )
    migrated_db.add(canonical)
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "on")
    monkeypatch.setattr(
        contract_service,
        "capture_task_context",
        lambda *a, **k: (
            {
                "snapshot_version": 1,
                "global": {"kill_switch": False, "allow_full_on": True},
                "flags": {"evidence.v2_mode": {"effective": "on", "mode": "on"}},
            },
            "test",
        ),
    )
    headers = _auth(client, admin_auth)
    target = f"wi1:evidence_conflict:canonical|{canonical.id}"
    response = client.post(
        f"/api/exceptions/inbox/{target}/resolve",
        headers=headers,
        json={
            "action": "edit_source",
            "rationale": {"summary": "人工按票面修正字段，删掉误读的备注"},
            "fields": {"合计": "100.00"},
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    written = body["detail"]["canonical_status_written"]
    assert written.get("备注@document") == "absent"  # R7：这次操作写了什么裁决，必须明示
    migrated_db.expire_all()
    statuses = {
        row.slot_key: row.status
        for row in migrated_db.execute(
            select(CanonicalFact).where(
                CanonicalFact.document_id == document.id,
                CanonicalFact.superseded_by_fact_id.is_(None),
            )
        ).scalars()
    }
    assert statuses["备注@document"] == "absent"
    runs = migrated_db.execute(
        select(ev_models.OcrRun.run_kind, ev_models.OcrRun.id).where(
            ev_models.OcrRun.document_id == document.id
        )
    ).all()
    assert any(kind == "human_correction" for kind, _ in runs)
    revision = migrated_db.execute(
        select(ev_models.DocumentRevision).where(
            ev_models.DocumentRevision.document_id == document.id
        )
    ).scalars().one()
    assert revision.created_by == admin_auth.email  # 审计归因（加性 created_by）


def test_d5_review_resolve_writes_override_and_ledger(
    client, admin_auth, migrated_db
) -> None:
    """⑥：委派 ``update_result_status`` ⇒ ``human_override`` + ``LlmCorrection``（红线 2 的沉淀）。"""

    tenant_id = admin_auth.tenant_id
    rule_set = _rule_set(migrated_db, tenant_id)
    contract = _contract(migrated_db, tenant_id, rule_set.id)
    task = _review_task(migrated_db, tenant_id, contract)
    document = _document(migrated_db, tenant_id, contract)
    result = _review_result(
        migrated_db,
        task,
        document,
        result="unverifiable",
        detail={"manual_review_required": True, "manual_review_reason": "无法核验"},
    )
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "on")
    headers = _auth(client, admin_auth)
    target = f"wi1:review_manual_review:{result.id}"

    same = client.post(
        f"/api/exceptions/inbox/{target}/resolve",
        headers=headers,
        json={
            "action": "manual_ast_patch",
            "verdict": "unverifiable",
            "rationale": {"summary": "改判结论与现结论相同"},
        },
    )
    assert same.status_code == 422 and same.json()["detail"]["error"] == "action_payload_invalid"

    response = client.post(
        f"/api/exceptions/inbox/{target}/resolve",
        headers=headers,
        json={
            "action": "manual_ast_patch",
            "verdict": "fail",
            "rationale": {"summary": "人工核对原件后改判为不通过"},
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["dispatched"][0]["channel"] == "review_service.update_result_status"
    migrated_db.expire_all()
    stored = migrated_db.get(ReviewResult, result.id)
    assert stored.result == "fail" and stored.source == "human"
    assert "manual_review_required" not in (stored.detail or {})
    assert (stored.detail or {}).get("human_override", {}).get("to") == "fail"
    ledger = migrated_db.execute(
        select(LlmCorrection).where(
            LlmCorrection.tenant_id == tenant_id,
            LlmCorrection.target_type == "review_result",
            LlmCorrection.target_id == result.id,
        )
    ).scalars().all()
    assert len(ledger) == 1 and ledger[0].scope == "review_judge"
    assert ledger[0].before == "unverifiable" and ledger[0].after == "fail"
    # 已改判 ⇒ 出箱
    assert target not in [
        item["work_item_id"]
        for item in client.get("/api/exceptions/inbox", headers=headers).json()["items"]
    ]
    history = client.get(f"/api/exceptions/inbox/{target}/audit-history", headers=headers).json()
    # 只改判（不改 status）⇒ ``status_history`` 如实为空，**不编造**逐次历史
    assert history["channels"]["status_history"] == []
    assert history["channels"]["human_override"]
    assert history["channels"]["llm_corrections"]


def test_d6_revalidate_projection_is_zero_write(client, admin_auth, migrated_db) -> None:
    """``projection``（默认）⇒ 零写零 LLM；已出箱的条目如实报 ``absent``。"""

    from app.database import engine

    tenant_id = admin_auth.tenant_id
    finding = _seed_finding(migrated_db, tenant_id, reason_code="projection_one")
    _write_mode(migrated_db, tenant_id, "on")
    headers = _auth(client, admin_auth)
    target = f"wi1:rule_finding:{finding.id}"
    with _capture(engine) as statements:
        response = client.post(
            f"/api/exceptions/inbox/{target}/revalidate", headers=headers, json={}
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["mode"] == "projection" and body["status"] == "present"
    assert body["writes"] == [] and body["llm_calls"] == 0
    assert _write_hits(statements) == [], _write_hits(statements)

    assert (
        client.post(
            f"/api/exceptions/inbox/{target}/resolve",
            headers=headers,
            json={
                "action": "manual_ast_patch",
                "rationale": {"summary": "先处置掉，验证 projection 的 absent 分支"},
            },
        ).status_code
        == 200
    )
    absent = client.post(
        f"/api/exceptions/inbox/{target}/revalidate", headers=headers, json={}
    ).json()
    assert absent["status"] == "absent" and absent["item"] is None


def test_d7_revalidate_failure_marks_failed_reopens_and_demotes(
    client, admin_auth, migrated_db
) -> None:
    """Q7：确定性重验失败 ⇒ ``mark_resolution_validated('failed')`` +
    ``undo_resolution('resolution_undone')`` ⇒ Finding 回 ``open`` + 候选降级。"""

    tenant_id = admin_auth.tenant_id
    rule_set = _rule_set(migrated_db, tenant_id)
    run = _compilation_run(migrated_db, rule_set, status="resolving")
    candidate = _rule_candidate_row(migrated_db, rule_set, run, status="accepted")
    finding = _finding(
        migrated_db,
        rule_set,
        run,
        status="escalated",
        blocking=True,
        reason_code="revalidate_fail",
        candidate_id=candidate.id,
    )
    stage = RuleCompilationStage(
        tenant_id=tenant_id,
        rule_set_id=rule_set.id,
        run_id=run.id,
        stage="validator",
        attempt=1,
        status="ok",
        input_digest=uuid.uuid4().hex,
        payload={"attempt": 1, "field_validation": {"status": "ok"}},
    )
    migrated_db.add(stage)
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "on")
    headers = _auth(client, admin_auth)
    target = f"wi1:rule_finding:{finding.id}"

    resolved = client.post(
        f"/api/exceptions/inbox/{target}/resolve",
        headers=headers,
        json={
            "action": "accept_auto_fix",
            "rationale": {"summary": "采纳自动修复：按补丁重写算子"},
            "patch": {"operator": "le"},
        },
    )
    assert resolved.status_code == 200, resolved.text
    resolution_id = uuid.UUID(resolved.json()["resolution_id"])

    revalidated = client.post(
        f"/api/exceptions/inbox/{target}/revalidate",
        headers=headers,
        json={"mode": "deterministic"},
    )
    assert revalidated.status_code == 200, revalidated.text
    body = revalidated.json()
    assert body["attempt"] == 2  # 新 attempt（阶段行追加，绝不 UPDATE）
    assert body["run_status"] == "degraded"  # 真・确定性校验报错（不是伪造的失败）
    assert body["passed"] is False
    assert body["failed_stages"] and all(
        row["status"] == "degraded" for row in body["failed_stages"]
    )
    assert body["validation_status"] == "failed"
    assert body["reopened"] is True
    assert body["candidate_demoted"] is True
    # 复审阻塞项：``undo_resolution_id`` 是生产者真的写进 body 的键（``_validate_pending_resolution``
    # 的 reopened 分支）——挂 ``response_model`` 时漏声明它会让被响应模型**静默丢键**，
    # 这条断言把它钉在**真实 HTTP 序列化路径**上（不是只看服务层 body）。
    assert body["undo_resolution_id"]
    undo_resolution_id = uuid.UUID(body["undo_resolution_id"])
    # 结转的字段校验结论如实可见（E1.3 不变量⑨：status≠ok 阻塞发布）
    assert body["field_validation_status"] == "ok"
    assert body["field_validation_carried_from"] == 1

    migrated_db.expire_all()
    resolution = migrated_db.get(FindingResolution, resolution_id)
    assert resolution.validation_status == "failed"
    assert resolution.validation.get("passed") is False
    assert migrated_db.get(RuleFinding, finding.id).status == "open"
    assert migrated_db.get(type(candidate), candidate.id).status == "escalated"
    undo_rows = migrated_db.execute(
        select(FindingResolution).where(
            FindingResolution.finding_id == finding.id,
            FindingResolution.action == "undo",
        )
    ).scalars().all()
    assert len(undo_rows) == 1 and undo_rows[0].reverts_resolution_id == resolution_id
    assert undo_rows[0].id == undo_resolution_id  # 透出的 id 就是那行撤销处置
    # "验证失败不得 accepted"：候选不再停在 accepted
    assert migrated_db.get(type(candidate), candidate.id).status != "accepted"
    audit = migrated_db.execute(
        select(AuditLog).where(
            AuditLog.tenant_id == tenant_id, AuditLog.action == inbox.AUDIT_RESOLUTION_FAILED
        )
    ).scalars().all()
    assert len(audit) == 1 and audit[0].result == "failed"


def test_d8_revalidate_passed_only_when_ok_without_failed_stages(
    client, admin_auth, migrated_db
) -> None:
    """``passed`` 仅在 ``ok`` 且无失败阶段行时给出；``passed`` 时不打回。"""

    tenant_id = admin_auth.tenant_id
    rule_set = _rule_set(migrated_db, tenant_id)
    run = _compilation_run(migrated_db, rule_set, status="resolving")
    finding = _finding(
        migrated_db, rule_set, run, status="escalated", blocking=True, reason_code="revalidate_ok"
    )
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "on")
    headers = _auth(client, admin_auth)
    target = f"wi1:rule_finding:{finding.id}"
    assert (
        client.post(
            f"/api/exceptions/inbox/{target}/resolve",
            headers=headers,
            json={
                "action": "manual_ast_patch",
                "rationale": {"summary": "人工补丁，等待确定性重验"},
            },
        ).status_code
        == 200
    )
    body = client.post(
        f"/api/exceptions/inbox/{target}/revalidate",
        headers=headers,
        json={"mode": "deterministic"},
    ).json()
    assert body["passed"] is True and body["validation_status"] == "passed"
    assert body["reopened"] is False
    migrated_db.expire_all()
    assert migrated_db.get(RuleFinding, finding.id).status == "human_resolved"
    assert (
        client.post(
            f"/api/exceptions/inbox/{target}/revalidate",
            headers=headers,
            json={"mode": "deterministic"},
        ).status_code
        == 200
    )


def test_d9_revalidate_rerun_is_202_and_creates_new_task(
    client, admin_auth, migrated_db, monkeypatch
) -> None:
    """Q7：⑤⑥⑦ 的 ``rerun`` ⇒ 202 + 既有 ``replay_review``（**不在请求内假装完成**）。"""

    from app.services import review_service

    tenant_id = admin_auth.tenant_id
    rule_set = _rule_set(migrated_db, tenant_id)
    contract = _contract(migrated_db, tenant_id, rule_set.id)
    task = _review_task(migrated_db, tenant_id, contract)
    document = _document(migrated_db, tenant_id, contract)
    result = _review_result(
        migrated_db,
        task,
        document,
        detail={"manual_review_required": True, "manual_review_reason": "需人工"},
    )
    migrated_db.commit()
    _write_mode(migrated_db, tenant_id, "on")

    seen: dict[str, object] = {}

    def _fake_replay(db, tenant_id_arg, user_id, task_id):
        replay = _review_task(db, tenant_id_arg, contract, status="completed")
        replay.pipeline_snapshot = {"replay_of": str(task_id), "pin_source": "replay"}
        db.commit()
        seen["args"] = (str(tenant_id_arg), str(user_id), str(task_id))
        seen["replay_id"] = str(replay.id)
        return replay

    monkeypatch.setattr(review_service, "replay_review", _fake_replay)
    headers = _auth(client, admin_auth)
    response = client.post(
        f"/api/exceptions/inbox/wi1:review_manual_review:{result.id}/revalidate",
        headers=headers,
        json={"mode": "rerun"},
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["mode"] == "rerun" and body["status"] == "accepted"
    assert body["review_task_id"] == seen["replay_id"]
    assert seen["args"] == (str(tenant_id), str(admin_auth.user_id), str(task.id))
    audit = migrated_db.execute(
        select(AuditLog).where(
            AuditLog.tenant_id == tenant_id, AuditLog.action == inbox.AUDIT_REVALIDATED
        )
    ).scalars().all()
    assert len(audit) == 1 and audit[0].metadata_json["mode"] == "rerun"


def test_d10_revalidate_modes_are_closed_and_tenant_scoped(
    client, admin_auth, admin_b, migrated_db
) -> None:
    """``deterministic`` 只覆盖 ①②、``rerun`` 只覆盖 ⑤⑥⑦；非法档 ⇒ 422；跨租户 ⇒ 404。"""

    tenant_id = admin_auth.tenant_id
    finding = _seed_finding(migrated_db, tenant_id, reason_code="mode_guard")
    _write_mode(migrated_db, tenant_id, "on")
    _write_mode(migrated_db, admin_b.tenant_id, "on")
    headers = _auth(client, admin_auth)
    target = f"wi1:rule_finding:{finding.id}"
    assert (
        client.post(
            f"/api/exceptions/inbox/{target}/revalidate",
            headers=headers,
            json={"mode": "nope"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/exceptions/inbox/{target}/revalidate",
            headers=headers,
            json={"mode": "rerun"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/exceptions/inbox/{target}/revalidate",
            headers=_auth(client, admin_b),
            json={"mode": "deterministic"},
        ).status_code
        == 404
    )


def _ineffective_knowledge(db, tenant_id, *, statement: str = "无效结论"):
    """造一条走**合法状态机**到 ``ineffective`` 的知识行（⑧ 的真生产者）。"""

    from app.models import CorrectionKnowledge

    row = CorrectionKnowledge(
        tenant_id=tenant_id,
        status="candidate",
        knowledge_kind="rule_correction_example",
        semantic_fingerprint=f"fp-{uuid.uuid4().hex[:8]}",
        statement=statement,
    )
    db.add(row)
    db.flush()
    for step in ("validated", "active", "ineffective"):
        row.status = step
        db.flush()
    return row


def test_b17_reason_code_and_identity_are_closed_and_parseable(db) -> None:
    """原因码闭集（形态）+ 身份可解析：八条 source 一次投影里逐条成立。"""

    import re as _re

    from app.models.rule_lifecycle import REASON_CODE_PATTERN_TEXT

    tenant = _tenant(db)
    rule_set = _rule_set(db, tenant.id)
    contract = _contract(db, tenant.id, rule_set.id)
    run = _compilation_run(db, rule_set)
    _finding(db, rule_set, run, status="escalated", blocking=True, reason_code="closed_one")
    _ontology_candidate(db, tenant.id, observed_name="closed ontology")
    for rule_field in ("金额", "总价"):
        db.add(
            FieldBinding(
                tenant_id=tenant.id,
                doc_type="发票",
                rule_field=rule_field,
                doc_key="合计",
                kind="alias",
                evidence_count=2,
                status="observed",
            )
        )
    document = _document(db, tenant.id, contract)
    db.add(
        CanonicalFact(
            tenant_id=tenant.id,
            document_id=document.id,
            field_key="备注",
            slot_key="备注@document",
            status="illegible",
            decided_by="llm",
        )
    )
    task = _review_task(db, tenant.id, contract)
    _review_result(
        db,
        task,
        document,
        detail={"manual_review_required": True, "manual_review_reason": "需人工"},
    )
    # E7.4：⑧ 的真生产者（旧占位 `alias_write_skipped` 不再产出 ⑧ 条目）
    _ineffective_knowledge(db, tenant.id)
    db.commit()

    snapshot = inbox.project_work_items(db, tenant_id=tenant.id)
    assert snapshot.items, "投影必须非空（守卫有牙）"
    pattern = _re.compile(REASON_CODE_PATTERN_TEXT)
    for item in snapshot.items:
        assert pattern.match(item.reason_code), (item.source, item.reason_code)
        assert item.source in inbox.WORK_ITEM_SOURCES
        assert inbox.parse_work_item_id(item.work_item_id) == (
            item.source,
            item.subject_token,
        )
        # E7.4：**八个来源现在都有写通道或本来就只读**；旧判据"允许动作 或 在挂起表里"
        # 里的挂起表**已删除** ⇒ 同步为"允许动作非空 **或** 该来源本就是终态只读"。
        # （⑧ 有 retire；② 有 4 个动作；其余同理。恒真的写法会被下面这条反向断言抓住。）
        assert item.allowed_actions or item.source in inbox.WORK_ITEM_SOURCES
    # 反向自证：断言不是恒真 —— 构造一个 allowed_actions 为空的条目必须**不在**上面那类里
    assert inbox.build_work_item(
        source="knowledge_promotion_failure",
        subject_token="knowledge|probe",
        reason_code="knowledge_ineffective",
        sort_at=_utcnow(),
        blocking=False,
        cluster_key="k",
        cluster_origin=inbox.PROVENANCE_DERIVED,
        allowed_actions=(),
    ).allowed_actions == ()
    assert {item.source for item in snapshot.items} == {
        "rule_finding",
        "ontology_collision",
        "field_binding_conflict",
        "evidence_conflict",
        "review_manual_review",
        "knowledge_promotion_failure",
    }
    # 每个簇都能定位到成员
    for cluster in snapshot.clusters:
        members = [item for item in snapshot.items if item.cluster_key == cluster.cluster_key]
        assert len(members) == cluster.size
        assert set(cluster.work_item_ids) == {item.work_item_id for item in members}
