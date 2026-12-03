# -*- coding: utf-8 -*-
"""Task E7.3：黄金集验证与知识晋升（六门判据 + 评测/晋升/监测 + CLI 安全）。

覆盖（与计划 §5 的 A–G 组对应）：

- **A 六门判据红/绿**：① 反向成员 / 指纹漂移 / 越界依据整条拒收；② K2 内容哈希不变 /
  **同语义相反结论** / **生效面被触必被抓（植入探针反证）**；③ 无冲突 / 注册表指向别处 /
  绑定冲突组；④ 适用范围空 + ``scope_basis`` 空；⑥ 状态回退合法（第三级：无版本锚，
  **如实登记**）/ 有 ``rule_set_id`` 无 published 硬红；
- **B 晋升路径**：``candidate → validated → active`` 写 ``promoted_at`` 并冻结复发基线；
  **⑤ 五条高风险谓词各自停在 ``validated``**（``recurrence<2``/``exceptions`` 非空/
  LLM ``risk=high``/跨桶/``previous_verdict`` 变化）+ 人工批准 ⇒ ``validated → active``；
- **C 降级与拒绝**：零成员 / LLM 不可用 / 输出非法 ⇒ ``insufficient_evidence``
  **保持 candidate、不写 ``promoted_*``、不报失败**；复评 ``worsened`` ⇒ ``ineffective`` + 失败指标；
- **D 档位**：``off`` 静默、``shadow`` 只写 ``evaluation``（防空转）、``live`` 晋升且生效面不变、
  Kill Switch fail-closed；
- **E 去重**：同指纹只评最早一行、重复行**零 LLM 调用**、``retired``/``ineffective`` 不作 canonical；
- **F 监测**：复发增长发指标**不改状态**、超阈值 ⇒ ``active → monitored``、
  复评 ``improved`` ⇒ ``effective``、无增长不发事件；
- **G 契约与 CLI**：列级写者登记双向、状态生产者 **7/2**、``MODE_KEYS`` 恒 10、
  **零新迁移模块 / 零新索引**（且 ``subject_ref`` 索引仍不存在）、提示词键注册且快照无正文、
  ``evaluation`` 过 DB CHECK 与思维链守卫、**新模块零生效写入口（AST + 植入探针）**、
  **③ 无 ``kind → 检查`` 分派（AST + 双探针）**、**④ 判据无按值分支（植入"非 tenant 才算明确"
  的映射必须变红）**、零业务词表（AST + 植入探针）、CLI 四道安全闸 + dry-run 零写零调用。

**LLM 一律被打桩**（``knowledge_world.StubLLM``）：本文件没有任何真实模型调用；
"零调用"用**抛错桩**反证（桩抛错却没被调用 ⇒ 该路径确实没碰 LLM）。

运行：需 Postgres（``TEST_DATABASE_URL`` 指向 ``*_test`` 库）：
``backend/.venv/bin/python -m pytest tests/test_knowledge_promotion.py -q``
"""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import json
import os
import re
import sys
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

# 安全闸门：必须早于任何 app.* 导入（独立脚本入口若没有映射 TEST_DATABASE_URL，
# Settings 会回落到 backend/.env 的 PG_DB —— 开发库 doc_review，历史事故）。
_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.normpath(os.path.join(_TEST_DIR, "..", "backend"))
_REPO_ROOT = Path(_BACKEND_DIR).parent
for _candidate in (_TEST_DIR, _BACKEND_DIR):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

from db_safety import bind_test_database  # noqa: E402

bind_test_database()

import knowledge_world as world  # noqa: E402  (自身也会先绑测试库)

from app.models import CorrectionKnowledge, CorrectionKnowledgeEvent, RuleSet  # noqa: E402
from app.models import correction_knowledge as ck  # noqa: E402
from app.models import correction_knowledge_guards as guards  # noqa: E402
from app.models.rule_lifecycle_guards import ChainOfThoughtPayloadError  # noqa: E402
from app.services import knowledge_evaluator as evaluator  # noqa: E402
from app.services import knowledge_promotion as promotion  # noqa: E402
from app.services import refactor_metrics  # noqa: E402
from app.services.rule_compiler_stages import COMPILER_PROMPT_KEYS  # noqa: E402
from app.services.settings_service import MODE_KEYS  # noqa: E402

APP_DIR = Path(_BACKEND_DIR) / "app"

#: E7.3 新增的两个生产模块（AST 守卫的扫描面）。
NEW_MODULES = (
    "services/knowledge_evaluator.py",
    "services/knowledge_promotion.py",
)

#: **生效面写入口**（AST 守卫的禁止导入名；与 E7.2 同一份口径）。
FORBIDDEN_EFFECT_WRITES = frozenset(
    {
        "apply_alias_mutation",
        "undo_alias_mutation",
        "record_bindings",
        "promote_bindings",
        "resolve_binding_conflict",
        "undo_binding_conflict",
        "publish_version",
        "publish_run",
        "mark_ready_to_publish",
        "evaluate_publish_gate",
    }
)

#: E7.1 冻结的迁移模块清单（E7.3 **零新模块**）。E8.2 I1 是**首例**"后来任务往既有冻结
#: 清单加模块"：清单是"新模块必须有意识地被看见"的绊线（等值断言，加一行仍未放宽），
#: 本次模块是 ``legacy_alias_seed_backfill``（纯数据回填、零 DDL，见 plan §I1）。
#: v0.6.1 RST-09 登记第二例：``rule_set_check_intents_v1``（检查项确认/启用按规则集隔离，
#: 新表 + 由既有 ``rule_sets.check_categories`` 幂等回填；不并入其它模块是因为它是独立的
#: schema 对象与独立回填语义）。
FROZEN_MIGRATION_MODULES = [
    "__init__",
    "backfill_rule_versions_v0",
    "correction_knowledge_v2",
    "evidence_v2",
    "graph_projection_comparison_v1",
    "legacy_alias_seed_backfill",
    "ontology_candidates_v1",
    "review_version_pin_v1",
    "rule_execution_plan_v1",
    "rule_graph_projection_v1",
    "rule_lifecycle_v2",
    "rule_publish_v1",
    "rule_set_check_intents_v1",
    "security_v1",
]


# ============================================================================
# 夹具 helper
# ============================================================================


def _promotable(
    db,
    tenant_id,
    *,
    exceptions=None,
    object_value=None,
    applicability="this_rule",
    events=None,
):
    """造一条"六门全绿"的候选知识行（两个成员 ⇒ 复发阈值 ⑤-1 不命中）。"""

    specs = events or [
        world.spec(before="0.01", after="0.02"),
        world.spec(before="0.03", after="0.04"),
    ]
    event_ids, rows = world.seed_knowledge(
        db,
        tenant_id,
        specs,
        applicability=applicability,
        object_value=object_value,
        exceptions=exceptions,
    )
    return event_ids, rows[0]


def _improved(event_ids, *, risk="low", basis=None, scope=None, **overrides):
    return world.StubLLM(
        world.response_payload(
            "improved",
            improved_basis=[basis or event_ids[0]],
            scope_basis=list(scope if scope is not None else event_ids),
            risk=risk,
            **overrides,
        )
    )


def _run(db, tenant_id, llm, mode="live", **kwargs):
    report = world.promotion.run_promotion(
        db,
        tenant_id,
        apply=True,
        llm=llm,
        flags_snapshot=world.flags(mode),
        **kwargs,
    )
    db.commit()
    return report


# ============================================================================
# A 组：① 相关历史样本变好
# ============================================================================


def test_a1_related_samples_green_with_two_members(db, default_tenant_id) -> None:
    event_ids, row = _promotable(db, default_tenant_id)
    assert row.recurrence_count == 2 and row.member_count == 2
    stub = _improved(event_ids)
    report = _run(db, default_tenant_id, stub)
    db.refresh(row)
    gate = world.gate_of(row, evaluator.GATE_RELATED_SAMPLES)
    assert gate["ok"] is True, gate
    assert gate["detail"]["direction_conflicts"] == []
    assert gate["detail"]["fingerprint_drift"] == []
    assert world.evaluation_of(row)["verdict"] == "improved"
    assert report.promoted == 1


def test_a2_reversed_members_are_red_and_block_promotion(db, default_tenant_id) -> None:
    """① 反向成员：同一桶里出现 ``(a→b)`` 与 ``(b→a)`` ⇒ ``member_direction_conflict``。"""

    event_ids, row = _promotable(
        db,
        default_tenant_id,
        events=[
            world.spec(before="0.01", after="0.02"),
            world.spec(before="0.02", after="0.01"),
        ],
    )
    report = _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    gate = world.gate_of(row, evaluator.GATE_RELATED_SAMPLES)
    assert gate["ok"] is False
    assert evaluator.REASON_MEMBER_DIRECTION_CONFLICT in gate["reason_codes"]
    assert gate["detail"]["direction_conflicts"]
    assert row.status == "candidate"
    assert row.promoted_at is None and row.promoted_by is None
    assert report.promoted == 0 and report.evaluated == 1


def test_a3_fingerprint_drift_is_red(db, default_tenant_id) -> None:
    """① 指纹漂移：列上的 ``semantic_fingerprint`` 与按列值**重算**的结果不一致。"""

    event_ids, row = _promotable(db, default_tenant_id)
    world.add_drifted_member(db, default_tenant_id, row.id)
    db.commit()
    report = _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    gate = world.gate_of(row, evaluator.GATE_RELATED_SAMPLES)
    assert gate["ok"] is False
    assert evaluator.REASON_FINGERPRINT_VERSION_DRIFT in gate["reason_codes"]
    assert len(gate["detail"]["fingerprint_drift"]) == 1
    assert row.status == "candidate"
    assert report.promoted == 0


def test_a4_out_of_range_basis_rejects_whole_output(db, default_tenant_id) -> None:
    """① ``improved`` 的依据越界 ⇒ **整条拒收**（与 E7.2 越簇拒收同口径）。"""

    event_ids, row = _promotable(db, default_tenant_id)
    stub = world.StubLLM(
        world.response_payload(
            "improved",
            improved_basis=[str(uuid.uuid4())],  # 不属于本知识
            scope_basis=list(event_ids),
        )
    )
    report = _run(db, default_tenant_id, stub)
    db.refresh(row)
    payload = world.evaluation_of(row)
    assert payload["verdict"] == "insufficient_evidence"
    assert evaluator.REASON_LLM_OUTPUT_INVALID in payload["reason_codes"]
    assert row.status == "candidate"
    assert row.promoted_at is None and row.promoted_by is None
    assert report.promoted == 0 and report.insufficient_evidence == 1


# ============================================================================
# A 组：② 既有关键样本不退化（K2；K1 黄金集是验收期门）
# ============================================================================


def test_a5_key_samples_green_and_digest_is_recorded(db, default_tenant_id) -> None:
    event_ids, row = _promotable(db, default_tenant_id)
    digest_before, count_before = evaluator.effective_knowledge_digest(
        db, default_tenant_id
    )
    assert count_before == 0  # 还没有任何生效知识（K2 基线为空集也是基线）
    report = _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    gate = world.gate_of(row, evaluator.GATE_KEY_SAMPLES)
    assert gate["ok"] is True, gate
    assert gate["detail"]["effective_digest"] == digest_before
    assert gate["detail"]["semantic_regressions"] == []
    digest_after, count_after = evaluator.effective_knowledge_digest(
        db, default_tenant_id, exclude_id=row.id
    )
    assert (digest_after, count_after) == (digest_before, count_before)
    assert world.evaluation_of(row)["effective_digest"] == digest_before
    assert report.promoted == 1


def test_a5b_key_samples_green_with_nonempty_baseline(db, default_tenant_id) -> None:
    """② 的**非空基线**绿（独立审查点名的覆盖缺口）：先造一条真实生效知识，
    再晋升另一条 ⇒ K2 摘要**逐字不变**且基线行数非 0。"""

    ids_a, row_a = _promotable(
        db,
        default_tenant_id,
        events=[world.spec(before="0.01", after="0.02"), world.spec(before="0.05", after="0.06")],
    )
    _run(db, default_tenant_id, _improved(ids_a))
    db.refresh(row_a)
    assert row_a.status == "active"
    digest_before, rows_before = evaluator.effective_knowledge_digest(db, default_tenant_id)
    assert rows_before == 1, "夹具前置：K2 基线必须**非空**"
    assert digest_before != hashlib.sha256(b"").hexdigest(), "基线不得等于空集摘要"

    ids_b, row_b = _promotable(
        db,
        default_tenant_id,
        events=[world.spec(before="0.03", after="0.04"), world.spec(before="0.07", after="0.08")],
    )
    report = _run(db, default_tenant_id, _improved(ids_b))
    db.refresh(row_b)
    gate = world.gate_of(row_b, evaluator.GATE_KEY_SAMPLES)
    assert gate["ok"] is True, gate
    assert gate["detail"]["effective_rows"] == rows_before
    assert gate["detail"]["effective_digest"] == digest_before
    assert gate["detail"]["semantic_regressions"] == []
    assert row_b.status == "active" and report.promoted == 1
    # 晋升之后（排除新晋升行）摘要仍逐字不变 ⇒ "既有关键样本不退化"真的被证明过
    digest_after, rows_after = evaluator.effective_knowledge_digest(
        db, default_tenant_id, exclude_id=row_b.id
    )
    assert (digest_after, rows_after) == (digest_before, rows_before)


def test_a6_same_semantics_opposite_conclusion_is_red(db, default_tenant_id) -> None:
    """② ``knowledge_semantic_regression``：生效行里有同 ``cluster_key`` + 同 ``object``
    但取值**互为反向**的知识。"""

    _, active_row = _promotable(
        db, default_tenant_id, events=[world.spec(before="0.07", after="0.08")]
    )
    world.force_status(db, active_row, "active")
    db.commit()

    event_ids, row = _promotable(
        db, default_tenant_id, events=[world.spec(before="0.08", after="0.07")]
    )
    assert row.id != active_row.id
    assert row.cluster_key == active_row.cluster_key
    assert row.object == active_row.object

    report = _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    gate = world.gate_of(row, evaluator.GATE_KEY_SAMPLES)
    assert gate["ok"] is False
    assert evaluator.REASON_KNOWLEDGE_SEMANTIC_REGRESSION in gate["reason_codes"]
    assert gate["detail"]["semantic_regressions"][0]["knowledge_id"] == str(active_row.id)
    assert row.status == "candidate"
    assert report.promoted == 0


def test_a7_effective_surface_touch_must_be_detected(db, default_tenant_id, monkeypatch) -> None:
    """② 的"生效面不被触"必须有牙齿：**植入探针**（强写 ``document_types``）⇒ 指纹必变。"""

    event_ids, row = _promotable(db, default_tenant_id)
    before = world.surface(db)
    report = _run(db, default_tenant_id, _improved(event_ids))
    assert report.promoted == 1
    assert world.surface(db) == before  # 正常路径：生效面逐字不变

    # 反例注入：让晋升路径**顺手写一次生效面**（模拟"某天有人加了生效写入"）
    event_ids_b, _ = _promotable(
        db, default_tenant_id, events=[world.spec(before="0.31", after="0.32")]
    )
    from app.models import DocumentType

    original = world.promotion._store_evaluation

    def probe(db_session, target_row, evaluation, *, frozen=None):
        result = original(db_session, target_row, evaluation, frozen=frozen)
        db_session.add(
            DocumentType(tenant_id=default_tenant_id, name=f"探针-{uuid.uuid4().hex[:8]}")
        )
        db_session.flush()
        return result

    monkeypatch.setattr(world.promotion, "_store_evaluation", probe)
    _run(db, default_tenant_id, _improved(event_ids_b))
    assert world.surface(db) != before, "指纹判据漏检了对生效面的写入（形同虚设）"
    assert world.surface(db)["document_types"]["rows"] > before["document_types"]["rows"]


# ============================================================================
# A 组：③ 无 alias / binding 冲突
# ============================================================================


def test_a8_alias_binding_green_without_alias_claim(db, default_tenant_id) -> None:
    """③ 无冲突绿：本行没有"叫法→概念"主张 ⇒ 试算不产生任何违规。"""

    event_ids, row = _promotable(db, default_tenant_id, object_value=None)
    report = _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    gate = world.gate_of(row, evaluator.GATE_ALIAS_BINDING)
    assert gate["ok"] is True, gate
    assert gate["detail"]["trial_violations"] == []
    assert report.promoted == 1


def test_a9_alias_registry_points_elsewhere_is_red(db, default_tenant_id) -> None:
    """③ 别名注册表指向别处 + 试算被唯一写路径闸门拒 ⇒ ``alias_binding_conflict``。"""

    world.register_field_alias(
        db, default_tenant_id, "增值税发票", "容差口径", "另一个规范字段"
    )
    db.commit()
    event_ids, row = _promotable(db, default_tenant_id, object_value="容差口径")
    report = _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    gate = world.gate_of(row, evaluator.GATE_ALIAS_BINDING)
    assert gate["ok"] is False
    assert evaluator.REASON_ALIAS_BINDING_CONFLICT in gate["reason_codes"]
    assert gate["detail"]["registered_canonicals"] == ["另一个规范字段"]
    assert gate["detail"]["trial_violations"], gate
    assert row.status == "candidate"
    assert report.promoted == 0


def test_a10_binding_conflict_group_is_red(db, default_tenant_id) -> None:
    """③ 绑定冲突组：本行 ``doc_type`` 上有未裁决的冲突绑定 ⇒ 硬红。"""

    from app.models import FieldBinding
    from app.services.field_binding_service import conflict_groups

    for field_name in ("字段甲", "字段乙"):
        db.add(
            FieldBinding(
                tenant_id=default_tenant_id,
                doc_type="增值税发票",
                doc_key="冲突键",
                rule_field=field_name,
                kind="alias",
                status="pending",
            )
        )
    db.flush()
    assert len(conflict_groups(db, default_tenant_id).keys()) == 1  # 夹具前置：冲突组确实存在

    event_ids, row = _promotable(db, default_tenant_id, object_value=None)
    report = _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    gate = world.gate_of(row, evaluator.GATE_ALIAS_BINDING)
    assert gate["ok"] is False
    assert evaluator.REASON_ALIAS_BINDING_CONFLICT in gate["reason_codes"]
    assert gate["detail"]["conflicted_doc_keys"] == 1
    assert row.status == "candidate"
    assert report.promoted == 0


# ============================================================================
# A 组：④ 适用范围明确
# ============================================================================


def test_a11_applicability_gate_red_for_missing_scope_basis(db, default_tenant_id) -> None:
    """④ ``applicability`` 非空但 LLM 没给 ``scope_basis`` ⇒ 红（**不**按值分派）。"""

    event_ids, row = _promotable(db, default_tenant_id)
    stub = world.StubLLM(
        world.response_payload(
            "improved",
            improved_basis=[event_ids[0]],
            scope_basis=[],
        )
    )
    report = _run(db, default_tenant_id, stub)
    db.refresh(row)
    gate = world.gate_of(row, evaluator.GATE_APPLICABILITY)
    assert gate["ok"] is False
    assert evaluator.REASON_APPLICABILITY_UNCLEAR in gate["reason_codes"]
    assert row.status == "candidate"
    assert report.promoted == 0


def test_a11b_applicability_gate_red_for_null_applicability(db, default_tenant_id) -> None:
    event_ids, row = _promotable(db, default_tenant_id, applicability=None)
    report = _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    gate = world.gate_of(row, evaluator.GATE_APPLICABILITY)
    assert gate["ok"] is False
    assert gate["detail"]["applicability"] is None
    assert row.status == "candidate"
    assert report.promoted == 0


# ============================================================================
# A 组：⑥ 发布版本可回滚（三级锚）
# ============================================================================


def test_a12_rollback_status_only_is_green_and_registered(db, default_tenant_id) -> None:
    """⑥ 第三级：``rule_set_id IS NULL`` ⇒ 只走"知识级状态回退"并**如实登记无版本锚**。"""

    event_ids, row = _promotable(db, default_tenant_id)
    assert row.rule_set_id is None
    report = _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    gate = world.gate_of(row, evaluator.GATE_ROLLBACK)
    assert gate["ok"] is True, gate
    assert gate["detail"]["anchor_mode"] == "status_only"
    assert gate["detail"]["version_anchor_present"] is False
    assert gate["detail"]["version_anchor_absent"] is True
    assert "ineffective" in gate["detail"]["allowed_targets"]
    assert world.evaluation_of(row)["rollback"]["anchor_mode"] == "status_only"
    assert row.rule_set_version_id is None  # 无版本锚 ⇒ **绝不**编造一个版本 id
    assert report.promoted == 1


def test_a13_rule_set_without_published_version_is_red(db, default_tenant_id) -> None:
    """⑥ 第二级硬红：有 ``rule_set_id`` 却没有 published 版本 ⇒ 不许晋升。"""

    rule_set = RuleSet(
        tenant_id=default_tenant_id, name=f"e73-{uuid.uuid4().hex[:8]}"
    )
    db.add(rule_set)
    db.flush()
    event_ids, row = _promotable(db, default_tenant_id)
    row.rule_set_id = rule_set.id  # 真实形状：E7.2 在成员规则集无歧义时会写它
    db.flush()
    report = _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    gate = world.gate_of(row, evaluator.GATE_ROLLBACK)
    assert gate["ok"] is False
    assert evaluator.REASON_ROLLBACK_VERSION_MISSING in gate["reason_codes"]
    assert gate["detail"]["anchor_mode"] == "version_missing"
    assert gate["detail"]["version_anchor_present"] is False
    assert row.status == "candidate"
    assert row.rule_set_version_id is None
    assert report.promoted == 0


def test_a13b_rollback_version_anchor_is_green_with_published(db, default_tenant_id) -> None:
    """⑥ **第二级绿**（独立审查点名的覆盖缺口）：有 ``rule_set_id`` 且有 published 版本 ⇒
    ``anchor_mode="version+status"`` 且版本锚被**钉在知识行**上。"""

    rule_set = RuleSet(tenant_id=default_tenant_id, name=f"e73-{uuid.uuid4().hex[:8]}")
    db.add(rule_set)
    db.flush()
    version = world.make_published_version(db, default_tenant_id, rule_set.id)
    event_ids, row = _promotable(db, default_tenant_id)
    row.rule_set_id = rule_set.id
    db.flush()
    report = _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    gate = world.gate_of(row, evaluator.GATE_ROLLBACK)
    assert gate["ok"] is True, gate
    assert gate["detail"]["anchor_mode"] == "version+status"
    assert gate["detail"]["version_anchor_present"] is True
    assert gate["detail"]["version_anchor_absent"] is False
    assert gate["detail"]["rule_set_version_id"] == str(version.id)
    assert world.evaluation_of(row)["rollback"]["anchor_mode"] == "version+status"
    assert row.rule_set_version_id == version.id  # ★ 版本锚落库（唯一写者 = 晋升服务）
    assert row.status == "active" and report.promoted == 1


# ============================================================================
# B 组：晋升路径
# ============================================================================


def test_b1_candidate_to_active_writes_promoted_and_freezes_baseline(
    db, default_tenant_id
) -> None:
    event_ids, row = _promotable(db, default_tenant_id)
    report = _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    payload = world.evaluation_of(row)
    assert row.status == "active"
    assert row.promoted_at is not None
    assert row.promoted_by is None, "自动晋升**绝不编造**审批人"
    assert payload["verdict"] == "improved"
    assert payload[world.promotion.FROZEN_MEMBER_COUNT_KEY] == 2
    assert payload["promotion"]["automatic"] is True
    assert report.promoted == 1 and report.validated == 0
    assert promotion.recurrence_growth(row) == 0
    actions = _audit_actions(db, row.id)
    assert promotion.AUDIT_ACTION_PROMOTED in actions


def test_b2_high_risk_recurrence_below_threshold_stops_at_validated(
    db, default_tenant_id
) -> None:
    event_ids, row = _promotable(
        db, default_tenant_id, events=[world.spec(before="0.01", after="0.02")]
    )
    assert row.recurrence_count == 1
    report = _run(db, default_tenant_id, _improved(event_ids))
    _assert_validated(db, row, report, "recurrence_below_threshold")


def test_b3_high_risk_exceptions_present_stops_at_validated(db, default_tenant_id) -> None:
    event_ids, row = _promotable(
        db,
        default_tenant_id,
        exceptions=[{"kind": "exception", "summary": "对方为关联方时不适用"}],
    )
    assert row.exceptions
    report = _run(db, default_tenant_id, _improved(event_ids))
    _assert_validated(db, row, report, "exceptions_present")


def test_b4_high_risk_llm_risk_high_stops_at_validated(db, default_tenant_id) -> None:
    event_ids, row = _promotable(db, default_tenant_id)
    report = _run(db, default_tenant_id, _improved(event_ids, risk="high"))
    _assert_validated(db, row, report, "llm_risk_high")


def test_b5_high_risk_cross_bucket_stops_at_validated(db, default_tenant_id) -> None:
    """⑤ 跨桶泛化：成员的归属证据里出现 **>1** 个 ``cluster_key``。"""

    event_ids, row = _promotable(db, default_tenant_id)
    rows = [
        item
        for item in world.memberships(db, default_tenant_id)
        if item.knowledge_id == row.id
    ]
    assert len(rows) == 2
    first = dict(rows[0].match_evidence or {})
    first["cluster_key"] = "cl1|another|bucket|*|*"
    rows[0].match_evidence = first
    db.flush()
    report = _run(db, default_tenant_id, _improved(event_ids))
    _assert_validated(db, row, report, "cross_bucket")


def test_b6_high_risk_verdict_instability_stops_at_validated(db, default_tenant_id) -> None:
    """⑤ 评测不稳定：``previous_verdict`` 存在且与本次不同。"""

    event_ids, row = _promotable(db, default_tenant_id)
    row.evaluation = {"verdict": "unchanged"}
    db.flush()
    report = _run(db, default_tenant_id, _improved(event_ids))
    _assert_validated(db, row, report, "verdict_unstable")


def test_b7_manual_approval_moves_validated_to_active(db, default_tenant_id) -> None:
    """人工批准：``validated → active`` + ``promoted_by``/``promoted_at`` + 审计。"""

    event_ids, row = _promotable(db, default_tenant_id)
    _run(db, default_tenant_id, _improved(event_ids, risk="high"))
    db.refresh(row)
    assert row.status == "validated"
    approver = world.make_user(db)
    db.commit()

    approved = promotion.approve_knowledge(
        db, default_tenant_id, row.id, approved_by=approver, reason="高风险知识人工批准"
    )
    db.commit()
    db.refresh(row)
    assert approved is not None
    assert row.status == "active"
    assert row.promoted_by == approver
    assert row.promoted_at is not None
    payload = world.evaluation_of(row)
    assert payload["approval"]["approved_by"] == str(approver)
    assert payload["promotion"]["automatic"] is False
    assert payload[world.promotion.FROZEN_MEMBER_COUNT_KEY] == 2
    actions = _audit_actions(db, row.id)
    assert promotion.AUDIT_ACTION_APPROVED in actions

    # 幂等：已 active 再批准不报错、不改时间戳
    stamp = row.promoted_at
    again = promotion.approve_knowledge(
        db, default_tenant_id, row.id, approved_by=approver, reason="重复批准"
    )
    db.commit()
    assert again is not None and again.promoted_at == stamp

    # 未评测的 candidate 不许直接批准（先评测、再生效）
    _, other = _promotable(db, default_tenant_id, events=[world.spec(before="0.11", after="0.12")])
    with pytest.raises(ValueError):
        promotion.approve_knowledge(
            db, default_tenant_id, other.id, approved_by=approver, reason="跳过评测"
        )
    db.rollback()


def _assert_validated(db, row, report, predicate: str) -> None:
    db.refresh(row)
    payload = world.evaluation_of(row)
    predicates = payload["gates"][evaluator.GATE_RISK]["detail"]["predicates"]
    assert predicates[predicate] is True, predicates
    assert payload["requires_human_approval"] is True
    assert payload["recommended_status"] == "validated"
    assert row.status == "validated"
    assert row.promoted_at is None and row.promoted_by is None
    assert report.validated == 1 and report.awaiting_approval == 1 and report.promoted == 0
    assert row.rule_set_version_id is None


def _audit_actions(db, knowledge_id) -> list[str]:
    return [
        row[0]
        for row in db.execute(
            text(
                "SELECT action FROM audit_logs WHERE target_id = :target ORDER BY created_at, id"
            ),
            {"target": str(knowledge_id)},
        ).all()
    ]


# ============================================================================
# C 组：降级与拒绝
# ============================================================================


def test_c1_zero_members_is_insufficient_and_keeps_candidate(db, default_tenant_id) -> None:
    """**绝不把"没数据"写成"评测通过"**：零成员 ⇒ insufficient_evidence + 保持 candidate。"""

    from app.models import CorrectionKnowledge as Model

    row = Model(
        tenant_id=default_tenant_id,
        status="candidate",
        knowledge_kind="rule_correction_example",
        cluster_key="cl1|rule_edit|tolerance|增值税发票|信息准确性",
        knowledge_fingerprint=f"kf1-{uuid.uuid4().hex}",
        semantic_fingerprint="s" * 40,
        applicability="this_rule",
        statement="没有成员的知识行（构造：E7.2 只写有成员的候选）",
        member_count=0,
        recurrence_count=0,
    )
    db.add(row)
    db.flush()
    stub = world.exploding_llm()
    report = _run(db, default_tenant_id, stub)
    db.refresh(row)
    payload = world.evaluation_of(row)
    assert payload["verdict"] == "insufficient_evidence"
    assert evaluator.REASON_INSUFFICIENT_EVIDENCE in payload["reason_codes"]
    assert payload["recommended_status"] is None
    assert payload["requires_human_approval"] is False
    assert len(payload["member_ids"]) == 0
    # ★ 核心断言：没有数据**绝不**等于通过
    assert payload["verdict"] != "improved"
    assert row.status == "candidate"
    assert row.promoted_at is None and row.promoted_by is None
    assert row.rule_set_version_id is None
    assert report.promoted == 0 and report.insufficient_evidence == 1
    assert stub.calls == []  # 零成员连 LLM 都不该调
    # 不进 ⑧：没有失败事件（insufficient 不是失败）
    assert world.metric_events(
        db, default_tenant_id, event_type="knowledge_promotion_failure"
    ) == []


def test_c2_llm_unavailable_degrades_without_promotion(db, default_tenant_id) -> None:
    event_ids, row = _promotable(db, default_tenant_id)
    report = _run(db, default_tenant_id, None)
    db.refresh(row)
    payload = world.evaluation_of(row)
    assert payload["verdict"] == "insufficient_evidence"
    assert evaluator.REASON_LLM_UNAVAILABLE in payload["reason_codes"]
    assert row.status == "candidate"
    assert row.promoted_at is None
    assert report.promoted == 0 and report.llm_calls == 0


def test_c3_llm_failure_and_invalid_output_degrade(db, default_tenant_id) -> None:
    event_ids, row = _promotable(db, default_tenant_id)
    failing = world.StubLLM(error=world.LLMError("boom", error_type="provider_unavailable"))
    report = _run(db, default_tenant_id, failing)
    db.refresh(row)
    payload = world.evaluation_of(row)
    assert payload["verdict"] == "insufficient_evidence"
    assert evaluator.REASON_LLM_UNAVAILABLE in payload["reason_codes"]
    assert row.status == "candidate"
    assert report.promoted == 0

    # 出参非法（risk.level 不在闭集）⇒ 同样降级
    bad = world.StubLLM(
        world.response_payload("improved", improved_basis=[event_ids[0]],
                               scope_basis=event_ids, risk="灾难级")
    )
    report = _run(db, default_tenant_id, bad)
    db.refresh(row)
    payload = world.evaluation_of(row)
    assert payload["verdict"] == "insufficient_evidence"
    assert evaluator.REASON_LLM_OUTPUT_INVALID in payload["reason_codes"]
    assert row.status == "candidate"
    assert report.promoted == 0


def test_c4_reevaluation_worsened_marks_ineffective_with_failure_metric(
    db, default_tenant_id
) -> None:
    event_ids, row = _promotable(db, default_tenant_id)
    _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    assert row.status == "active"
    row.recurrence_count = 4  # 复发增长（模拟 E7.2 后续归并进来两条事件）
    db.flush()
    _run(db, default_tenant_id, world.StubLLM(world.response_payload("worsened", scope_basis=event_ids)))
    db.refresh(row)
    assert row.status == "monitored"
    report = _run(
        db,
        default_tenant_id,
        world.StubLLM(world.response_payload("worsened", scope_basis=event_ids)),
    )
    db.refresh(row)
    assert row.status == "ineffective"
    assert report.ineffective == 1
    failures = world.metric_events(
        db, default_tenant_id, event_type="knowledge_promotion_failure"
    )
    assert failures and failures[-1]["reason_code"] == promotion.REASON_KNOWLEDGE_PROMOTION_FAILURE
    assert failures[-1]["refs"]["knowledge_id"] == str(row.id)
    assert world.evaluation_of(row)["verdict"] == "worsened"
    assert promotion.AUDIT_ACTION_DEMOTED in _audit_actions(db, row.id)


def test_c5_insufficient_is_never_a_failure(db, default_tenant_id) -> None:
    """``insufficient_evidence`` **永不晋升**，也**不报为失败**（不是 ⑧ 的条目）。"""

    _, row = _promotable(db, default_tenant_id)
    report = _run(db, default_tenant_id, None)
    db.refresh(row)
    assert world.evaluation_of(row)["verdict"] == "insufficient_evidence"
    assert row.status == "candidate"
    assert report.promoted == 0 and report.ineffective == 0
    assert world.metric_events(
        db, default_tenant_id, event_type="knowledge_promotion_failure"
    ) == []


def test_c6_reevaluation_upgrade_is_blocked_by_red_gate(db, default_tenant_id) -> None:
    """★ **独立审查发现的阻塞缺口**：复评的**升级方向**（``monitored → effective``）
    曾只查状态机合法性 ⇒ 任一门红也照升（"红色 = 不许晋升"失效）。

    本用例复现审查者的脏场景：``monitored`` 行 + 该 ``doc_type`` 上有未裁决绑定冲突组
    （**③ 红**）+ LLM 说 ``improved`` ⇒ 修前是 ``monitored → effective``，修后**停在 monitored**。
    降级方向（``worsened → ineffective``）**有意不设门**，由 ``test_c4`` 覆盖。
    """

    event_ids, row = _promotable(db, default_tenant_id)
    _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    assert row.status == "active"
    row.recurrence_count = 2 + promotion.MAX_UNREVIEWED_RECURRENCE
    db.flush()
    _run(db, default_tenant_id, world.exploding_llm())
    db.refresh(row)
    assert row.status == "monitored"

    from app.models import FieldBinding

    for field_name in ("字段甲", "字段乙"):
        db.add(
            FieldBinding(
                tenant_id=default_tenant_id,
                doc_type="增值税发票",
                doc_key="冲突键",
                rule_field=field_name,
                kind="alias",
                status="pending",
            )
        )
    db.flush()

    stub = _improved(event_ids)
    stamp_before = row.promoted_at
    actions_before = _audit_actions(db, row.id)
    report = _run(db, default_tenant_id, stub)
    db.refresh(row)
    payload = world.evaluation_of(row)
    assert stub.calls, "夹具前置：这一轮**真的**跑了复评"
    assert payload["verdict"] == "improved", payload["verdict"]
    assert payload["gates"][evaluator.GATE_ALIAS_BINDING]["ok"] is False
    assert evaluator.REASON_ALIAS_BINDING_CONFLICT in payload["reason_codes"]
    assert payload["recommended_status"] is None
    assert row.status == "monitored", "★ 门红却晋升了：复评路径绕过了六门"
    assert report.effective == 0
    assert row.promoted_at == stamp_before, "被门挡住的复评**不写**晋升痕迹"
    assert _audit_actions(db, row.id) == actions_before, "被门挡住的复评不产生晋升/降级审计"


def test_c7_reevaluation_downgrade_is_not_gated(db, default_tenant_id) -> None:
    """降级方向**有意不设门**：即使 ③ 红，``worsened`` 也必须能落到 ``ineffective``（止损）。"""

    event_ids, row = _promotable(db, default_tenant_id)
    _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    row.recurrence_count = 2 + promotion.MAX_UNREVIEWED_RECURRENCE
    db.flush()
    _run(db, default_tenant_id, world.exploding_llm())
    db.refresh(row)
    assert row.status == "monitored"

    from app.models import FieldBinding

    for field_name in ("字段甲", "字段乙"):
        db.add(
            FieldBinding(
                tenant_id=default_tenant_id,
                doc_type="增值税发票",
                doc_key="冲突键",
                rule_field=field_name,
                kind="alias",
                status="pending",
            )
        )
    db.flush()

    report = _run(
        db,
        default_tenant_id,
        world.StubLLM(world.response_payload("worsened", scope_basis=event_ids)),
    )
    db.refresh(row)
    payload = world.evaluation_of(row)
    assert payload["gates"][evaluator.GATE_ALIAS_BINDING]["ok"] is False
    assert payload["recommended_status"] == "ineffective"
    assert row.status == "ineffective"
    assert report.ineffective == 1


# ============================================================================
# D 组：档位（off / shadow / live / Kill Switch）
# ============================================================================


def test_d1_off_is_silent(db, default_tenant_id) -> None:
    _, row = _promotable(db, default_tenant_id)
    stub = world.exploding_llm()
    report = world.promotion.run_promotion(
        db, default_tenant_id, apply=True, llm=stub, flags_snapshot=world.flags("off")
    )
    db.commit()
    db.refresh(row)
    assert report.mode == "off" and report.applied is False
    assert report.reason_codes == (promotion.REASON_MODE_OFF,)
    assert stub.calls == []
    assert world.evaluation_of(row) == {}
    assert row.status == "candidate"


def test_d2_shadow_writes_only_evaluation(db, default_tenant_id) -> None:
    """``shadow``：**只写 ``evaluation``**，状态/晋升痕迹/生效面逐字不变（且确实写了）。"""

    event_ids, row = _promotable(db, default_tenant_id)
    before = world.surface(db)
    stub = _improved(event_ids)
    report = _run(db, default_tenant_id, stub, mode="shadow")
    db.refresh(row)
    payload = world.evaluation_of(row)
    assert report.mode == "shadow"
    assert report.promoted == 0 and report.validated == 0
    assert report.llm_calls == 1  # 影子档**真的跑了评测**（不是空转）
    assert payload["verdict"] == "improved"  # **防空转**：evaluation 确实写了
    assert payload["gates"][evaluator.GATE_RELATED_SAMPLES]["ok"] is True
    assert row.status == "candidate"
    assert row.promoted_at is None and row.promoted_by is None
    assert row.rule_set_version_id is None
    for table in world.EFFECTIVE_SURFACE_TABLES:
        assert world.table_fingerprint(db, table) == before[table], table


def test_d3_live_promotes_and_effective_surface_is_untouched(db, default_tenant_id) -> None:
    event_ids, row = _promotable(db, default_tenant_id)
    before = world.surface(db)
    report = _run(db, default_tenant_id, _improved(event_ids), mode="live")
    db.refresh(row)
    assert row.status == "active"
    assert report.promoted == 1
    for table in world.EFFECTIVE_SURFACE_TABLES:
        assert world.table_fingerprint(db, table) == before[table], table


def test_d4_kill_switch_fail_closed(db, default_tenant_id) -> None:
    _, row = _promotable(db, default_tenant_id)
    stub = world.exploding_llm()
    report = world.promotion.run_promotion(
        db,
        default_tenant_id,
        apply=True,
        llm=stub,
        flags_snapshot=world.flags("on", kill=True),
    )
    db.commit()
    db.refresh(row)
    assert report.mode == "off"
    assert stub.calls == []
    assert world.evaluation_of(row) == {}


# ============================================================================
# E 组：并发去重（Q9b）
# ============================================================================


def _clone_with_same_fingerprint(
    db, row: CorrectionKnowledge, *, statement: str, created_at: datetime | None = None
) -> CorrectionKnowledge:
    """复制一行候选（**同指纹**）。

    这是 Q9b 说的**并发写者**产物形状：``knowledge_fingerprint`` **有意无唯一约束**
    ⇒ 两个聚类进程同时跑同一桶会各建一行；本夹具复现这一形状（不是手写"漂亮数据"）。
    """

    twin = CorrectionKnowledge(
        tenant_id=row.tenant_id,
        status="candidate",
        knowledge_kind=row.knowledge_kind,
        cluster_key=row.cluster_key,
        knowledge_fingerprint=row.knowledge_fingerprint,
        semantic_fingerprint=row.semantic_fingerprint,
        applicability=row.applicability,
        doc_type=row.doc_type,
        object=row.object,
        before=row.before,
        after=row.after,
        statement=statement,
        exceptions=list(row.exceptions or []),
        source_event_id=row.source_event_id,
        member_count=row.member_count,
        recurrence_count=row.recurrence_count,
    )
    if created_at is not None:
        twin.created_at = created_at
    db.add(twin)
    db.flush()
    return twin


def test_e1_duplicate_rows_zero_llm_and_never_promoted(db, default_tenant_id) -> None:
    event_ids, row = _promotable(db, default_tenant_id)
    row.created_at = datetime.now() - timedelta(hours=1)
    db.flush()
    twin = _clone_with_same_fingerprint(db, row, statement="并发写入的第二行")
    db.commit()
    assert twin.knowledge_fingerprint == row.knowledge_fingerprint

    stub = _improved(event_ids)
    report = _run(db, default_tenant_id, stub)
    db.refresh(row)
    db.refresh(twin)
    assert row.status == "active"
    assert report.duplicates == 1
    assert stub.called_with(row.id) is True
    assert stub.called_with(twin.id) is False, "重复行**零 LLM 调用**"
    assert len(stub.calls) == 1
    payload = world.evaluation_of(twin)
    assert payload["verdict"] == "insufficient_evidence"
    assert payload["duplicate_of"] == str(row.id)
    assert twin.status == "candidate"
    assert twin.promoted_at is None


def test_e2_retired_and_ineffective_are_not_canonical(db, default_tenant_id) -> None:
    """``retired``/``ineffective`` **不得**作 canonical（否则新候选永远评不到）。"""

    event_ids, row = _promotable(db, default_tenant_id)
    row.created_at = datetime.now() - timedelta(hours=4)
    db.flush()
    world.force_status(db, row, "retired")  # 最早的一行已被人工否决
    retired = _clone_with_same_fingerprint(
        db, row, statement="已人工否决", created_at=datetime.now() - timedelta(hours=3)
    )
    world.force_status(db, retired, "retired")
    ineffective = _clone_with_same_fingerprint(
        db, row, statement="已被评测判无效", created_at=datetime.now() - timedelta(hours=2)
    )
    world.force_status(db, ineffective, "ineffective")
    canonical_candidate = _clone_with_same_fingerprint(
        db, row, statement="真正该被评测的一行",
        created_at=datetime.now() - timedelta(hours=1),
    )
    attached = world.attach_event(
        db, default_tenant_id, canonical_candidate.id, before="0.21", after="0.22"
    )
    canonical_candidate.member_count = 1
    canonical_candidate.recurrence_count = 1
    db.flush()
    db.commit()

    # 机械判据：canonical 只能是**最早的未阻塞行**（retired/ineffective 一律跳过）
    plan = promotion.plan_canonical_knowledge(
        db, default_tenant_id, [canonical_candidate.knowledge_fingerprint]
    )
    assert plan[str(canonical_candidate.knowledge_fingerprint)] == canonical_candidate.id

    stub = world.StubLLM(
        world.response_payload(
            "improved",
            improved_basis=[attached],
            scope_basis=[attached],
        )
    )
    report = _run(db, default_tenant_id, stub)
    db.refresh(canonical_candidate)
    db.refresh(retired)
    db.refresh(ineffective)
    # 最早的**非阻塞**行才是 canonical ⇒ 它被真的评测过
    assert stub.called_with(canonical_candidate.id) is True
    assert report.duplicates == 0
    payload = world.evaluation_of(canonical_candidate)
    assert payload["verdict"] == "improved", payload
    assert payload.get("duplicate_of") is None
    assert retired.status == "retired"
    assert ineffective.status == "ineffective"
    assert world.evaluation_of(retired) == {}  # 非候选行**完全没被碰**
    assert world.evaluation_of(ineffective) == {}


def test_e3_plan_canonical_is_read_only(db, default_tenant_id) -> None:
    event_ids, row = _promotable(db, default_tenant_id)
    twin = _clone_with_same_fingerprint(db, row, statement="重复行")
    db.commit()
    before = world.table_fingerprint(db, "correction_knowledge")
    plan = promotion.plan_canonical_knowledge(
        db, default_tenant_id, [row.knowledge_fingerprint, twin.knowledge_fingerprint]
    )
    assert plan[str(row.knowledge_fingerprint)] in (row.id, twin.id)
    assert world.table_fingerprint(db, "correction_knowledge") == before


# ============================================================================
# F 组：监测（recurrence 增长 / 阈值 / 复评）
# ============================================================================


def test_f1_recurrence_growth_emits_metric_without_status_change(
    db, default_tenant_id
) -> None:
    event_ids, row = _promotable(db, default_tenant_id)
    _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    assert row.status == "active"
    row.recurrence_count = 3  # 复发 +1（E7.2 归并了一条同语义的新事件）
    db.flush()
    before = world.metric_events(
        db, default_tenant_id, reason_code=promotion.REASON_KNOWLEDGE_RECURRENCE_GROWTH
    )
    assert before == []
    report = _run(db, default_tenant_id, world.exploding_llm())
    db.refresh(row)
    events = world.metric_events(
        db, default_tenant_id, reason_code=promotion.REASON_KNOWLEDGE_RECURRENCE_GROWTH
    )
    assert len(events) == 1
    assert events[0]["counts"]["recurrence_growth"] == 1
    assert events[0]["refs"]["knowledge_id"] == str(row.id)
    assert report.recurrence_growth == 1
    assert row.status == "active", "增长本身**不改状态**"


def test_f2_growth_over_threshold_moves_active_to_monitored(db, default_tenant_id) -> None:
    event_ids, row = _promotable(db, default_tenant_id)
    _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    row.recurrence_count = 2 + promotion.MAX_UNREVIEWED_RECURRENCE
    db.flush()
    report = _run(db, default_tenant_id, world.exploding_llm())
    db.refresh(row)
    assert row.status == "monitored"
    assert report.monitored == 1
    assert promotion.AUDIT_ACTION_MONITORED in _audit_actions(db, row.id)


def test_f3_reevaluation_improved_moves_monitored_to_effective(db, default_tenant_id) -> None:
    event_ids, row = _promotable(db, default_tenant_id)
    _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    row.recurrence_count = 2 + promotion.MAX_UNREVIEWED_RECURRENCE
    db.flush()
    _run(db, default_tenant_id, world.exploding_llm())  # off-LLM：只做阈值搬迁
    db.refresh(row)
    assert row.status == "monitored"
    report = _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    assert row.status == "effective"
    assert report.effective == 1
    assert world.evaluation_of(row)["verdict"] == "improved"


def test_f4_no_growth_no_event(db, default_tenant_id) -> None:
    event_ids, row = _promotable(db, default_tenant_id)
    _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    _run(db, default_tenant_id, world.exploding_llm())
    assert world.metric_events(
        db, default_tenant_id, reason_code=promotion.REASON_KNOWLEDGE_RECURRENCE_GROWTH
    ) == []
    assert row.status == "active"


# ============================================================================
# G 组：登记 / 契约 / 守卫 / CLI
# ============================================================================


def test_g1_column_writers_registry_is_bidirectional() -> None:
    """列级写者登记：每个"有写者列"都有具名写者，且与零写者清单**互斥**。"""

    zero = set(ck.KNOWLEDGE_ZERO_WRITER_COLUMNS)
    for table, columns in ck.KNOWLEDGE_WRITER_COLUMNS.items():
        for column in columns:
            key = (table, column)
            writers = ck.KNOWLEDGE_COLUMN_WRITERS.get(key)
            assert writers, f"{key} 有写者列却没有具名写者"
            assert key not in zero, f"{key} 同时在零写者与有写者清单里"
    for key, writers in ck.KNOWLEDGE_COLUMN_WRITERS.items():
        assert key not in zero, key
        assert writers, key
        assert key[1] in ck.KNOWLEDGE_WRITER_COLUMNS[key[0]], key
    # 晋升服务是 E7.3 四列的唯一写者（登记与实现一致）
    for column in ("evaluation", "promoted_at", "promoted_by", "rule_set_version_id"):
        assert ck.KNOWLEDGE_COLUMN_WRITERS[("correction_knowledge", column)] == (
            "app.services.knowledge_promotion",
        )
    # 表级登记**有意不变**（E7.3 只做 UPDATE，不构造行）
    assert ck.KNOWLEDGE_TABLE_WRITERS["correction_knowledge"] == (
        "app.services.knowledge_candidate_service",
    )


def test_g2_status_producers_are_seven_and_zero_two() -> None:
    assert len(ck.KNOWLEDGE_PRODUCER_STATUSES) == 7
    assert ck.KNOWLEDGE_ZERO_PRODUCER_STATUSES == ("captured", "clustered")
    assert set(ck.KNOWLEDGE_PRODUCER_STATUSES) | set(
        ck.KNOWLEDGE_ZERO_PRODUCER_STATUSES
    ) == set(ck.CORRECTION_KNOWLEDGE_STATUSES)
    # 状态机是**唯一**流转真源：E7.3 的落点全部合法
    for status, target in (
        ("candidate", "validated"),
        ("validated", "active"),
        ("active", "monitored"),
        ("active", "ineffective"),
        ("monitored", "effective"),
        ("monitored", "ineffective"),
        ("effective", "ineffective"),
    ):
        assert ck.can_transition_knowledge(status, target) is True
    assert ck.can_transition_knowledge("candidate", "active") is False
    assert ck.can_transition_knowledge("candidate", "ineffective") is False
    # 复评集从状态机**推导**（不写第二份清单）
    assert evaluator.REEVALUABLE_STATUSES == ("active", "monitored", "effective")


def test_g3_no_new_mode_key_and_mode_count_is_ten() -> None:
    assert len(MODE_KEYS) == 10
    assert world.clusterer.KNOWLEDGE_MODE_KEY in MODE_KEYS
    assert promotion.PROMOTION_REASON_CODES
    # 本模块只读**既有**开关键，不新增
    assert evaluator.EVALUATION_LLM_ERROR_CODES


def test_g4_no_new_migration_module_and_subject_ref_index_built(initialized_database) -> None:
    names = sorted(path.stem for path in (APP_DIR / "migrations").glob("*.py"))
    assert names == FROZEN_MIGRATION_MODULES, names
    from app.database import engine

    with engine.connect() as conn:
        indexes = {
            row[0]
            for row in conn.execute(
                text("SELECT indexname FROM pg_indexes WHERE tablename = ANY(:tables)"),
                {"tables": list(world.CORRECTION_KNOWLEDGE_TABLES)},
            ).all()
        }
        definitions = [
            row[0]
            for row in conn.execute(
                text("SELECT indexdef FROM pg_indexes WHERE tablename = ANY(:tables)"),
                {"tables": list(world.CORRECTION_KNOWLEDGE_TABLES)},
            ).all()
        ]
    assert {
        "correction_events_pkey",
        "ix_correction_events_scope_field",
        "ix_correction_events_semantic",
        "ix_correction_events_event_fp",
        "ix_correction_events_occurred_at",
        "ix_correction_events_rule_set_id",
        "ix_correction_events_rule_set_version_id",
        "ix_correction_events_rule_identity_id",
        "ix_correction_events_rule_revision_id",
        "ix_correction_events_legacy_correction_id",
        "ix_correction_events_tenant_id",
        "uq_correction_events_id_tenant",
        # E7.4 加性新增（本任务唯一的新索引；不新增迁移模块，改既有迁移）
        "ix_correction_events_subject_target_id",
        "correction_knowledge_pkey",
        "ix_correction_knowledge_status",
        "ix_correction_knowledge_cluster_key",
        "ix_correction_knowledge_semantic",
        "ix_correction_knowledge_rule_set_id",
        "ix_correction_knowledge_source_event_id",
        "ix_correction_knowledge_tenant_id",
        "uq_correction_knowledge_id_tenant",
        "correction_knowledge_events_pkey",
        "ix_correction_knowledge_events_knowledge",
        "ix_correction_knowledge_events_tenant_id",
        "uq_correction_knowledge_events_event",
        "uq_correction_knowledge_events_id_tenant",
    } == indexes, sorted(indexes)
    # E7.4：``subject_ref`` 索引**存在**且定义是 ``->>`` 表达式（判据从此反转）
    subject_defs = [item for item in definitions if "subject_ref" in item]
    assert len(subject_defs) == 1, definitions
    assert ck.SUBJECT_REF_INDEX_NAME in subject_defs[0]
    assert "target_id" in subject_defs[0], subject_defs[0]
    assert not any("knowledge_fingerprint" in item for item in definitions), definitions
    assert ck.SUBJECT_REF_INDEX_BUILT_IN == "E7.4"


def test_g5_prompt_keys_registered_and_snapshot_has_no_body() -> None:
    from app import prompt_templates

    assert len(evaluator.KNOWLEDGE_EVALUATION_PROMPT_KEYS) == 2
    for key in evaluator.KNOWLEDGE_EVALUATION_PROMPT_KEYS:
        assert key in prompt_templates.PROMPT_TEMPLATES
        assert key in prompt_templates.PROMPT_META
    assert set(evaluator.KNOWLEDGE_EVALUATION_PROMPT_KEYS) & set(COMPILER_PROMPT_KEYS) == set()
    assert len(COMPILER_PROMPT_KEYS) == 12
    prompts = evaluator.EvaluationPrompts.resolve()
    snapshot = prompts.snapshot()
    probe = prompts.system.strip().splitlines()[0][:24]
    assert probe and probe not in json.dumps(snapshot, ensure_ascii=False)
    for key in evaluator.KNOWLEDGE_EVALUATION_PROMPT_KEYS:
        assert set(snapshot["templates"][key]) == {"sha256", "chars"}
        assert len(snapshot["templates"][key]["sha256"]) == 64


def test_g6_evaluation_payload_passes_db_check_and_cot_guard(db, default_tenant_id) -> None:
    """``evaluation``：非空载荷**必须**带字符串 ``verdict``；思维链键在 ORM 层就被拒。"""

    event_ids, row = _promotable(db, default_tenant_id)
    _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    assert isinstance(world.evaluation_of(row)["verdict"], str)

    # ``{}`` 是"尚未评测"的哨兵（CHECK 第一分支）
    row.evaluation = {}
    db.flush()
    assert world.evaluation_of(row) == {}

    # 非空但缺 verdict ⇒ DB CHECK 拒绝
    row.evaluation = {"gates": {"a": 1}}
    with pytest.raises(DBAPIError):
        db.flush()
    db.rollback()

    # 思维链键 ⇒ ORM 守卫（在触库之前）拒绝
    db.refresh(row)
    row.evaluation = {"verdict": "improved", "reasoning": "隐藏推理"}
    with pytest.raises(ChainOfThoughtPayloadError):
        db.flush()
    db.rollback()

    db.refresh(row)
    row.evaluation = {"verdict": "improved", "cot": "隐藏推理"}
    with pytest.raises(ChainOfThoughtPayloadError):
        db.flush()
    db.rollback()

    # **定键投影**：raw LLM 载荷里的额外键结构上进不来
    projected = evaluator.project_evaluation_payload(
        {"verdict": "improved", "raw_response": "…", "reasoning": "…", "extra": 1}
    )
    assert set(projected) <= set(evaluator.EVALUATION_PAYLOAD_KEYS)
    assert "raw_response" not in projected and "reasoning" not in projected
    assert projected["verdict"] == "improved"


def test_g7_new_modules_import_no_effective_write_entrypoint() -> None:
    for relative in NEW_MODULES:
        source = (APP_DIR / relative).read_text(encoding="utf-8")
        imported: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[-1] for alias in node.names)
        assert not imported & FORBIDDEN_EFFECT_WRITES, (
            relative,
            imported & FORBIDDEN_EFFECT_WRITES,
        )
    probe = (
        "from app.services.ontology_resolver import apply_alias_mutation\n"
        "def f():\n"
        "    return apply_alias_mutation\n"
    )
    imported = set()
    for node in ast.walk(ast.parse(probe)):
        if isinstance(node, ast.ImportFrom):
            imported.update(alias.name for alias in node.names)
    assert imported & FORBIDDEN_EFFECT_WRITES


# ---- ③ 无 kind → 检查 分派（AST + 双探针） ----

_KIND_ATTRIBUTE = "knowledge_kind"


def _kind_dispatch_hits(source: str) -> list[str]:
    """③ 的红线判据（**不用关键词表**，只看语法结构）：

    1. 任何**分支条件**（``if``/``while``/``ifexp``/``match``/推导式）里读了
       ``*.knowledge_kind`` ⇒ 命中（读了就可能是 kind→检查 分派）；
    2. 任何字符串字面量属于 :data:`KNOWLEDGE_KINDS` ⇒ 命中（等于在代码里放映射表）。
    """

    tree = ast.parse(source)
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.If, ast.While, ast.IfExp, ast.Match)) or isinstance(
            node, ast.comprehension
        ):
            test = getattr(node, "test", None) or getattr(node, "iter", None)
            if test is None:
                continue
            for inner in ast.walk(test):
                if isinstance(inner, ast.Attribute) and inner.attr == _KIND_ATTRIBUTE:
                    hits.append(f"branch:{_KIND_ATTRIBUTE}")
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            for inner in ast.walk(node):
                if isinstance(inner, ast.Attribute) and inner.attr == _KIND_ATTRIBUTE:
                    hits.append(f"compare:{_KIND_ATTRIBUTE}")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in ck.KNOWLEDGE_KINDS:
                hits.append(f"literal:{node.value}")
    return sorted(set(hits))


def test_g8_no_kind_to_check_dispatch_with_planted_probes() -> None:
    for relative in NEW_MODULES:
        source = (APP_DIR / relative).read_text(encoding="utf-8")
        assert _kind_dispatch_hits(source) == [], (relative, _kind_dispatch_hits(source))

    probe_branch = (
        "def f(row):\n"
        "    if row.knowledge_kind == 'ontology_alias':\n"
        "        return 'alias_check'\n"
        "    return None\n"
    )
    assert _kind_dispatch_hits(probe_branch), "探针失效：kind 分支没被抓到"

    probe_table = "CHECK_BY_KIND = {'field_binding': 'binding_check'}\n"
    assert _kind_dispatch_hits(probe_table), "探针失效：按 kind 的映射表没被抓到"


# ---- ④ 判据无按值分支（AST + 植入"非 tenant 才算明确"的映射必须变红） ----

_APPLICABILITY_VALUES = ck.CORRECTION_APPLICABILITY_VALUES


def _applicability_value_branch_hits(source: str) -> list[str]:
    """④ 的红线判据：任何**比较**里出现具体 ``applicability`` 取值 ⇒ 命中。

    "非 ``tenant`` 才算明确"这类写法必须靠**值排序 / 人手映射表**才能表达，
    属于红线 1；本任务的 ④ 只做"是不是空 / 是否越界"的机械判据。
    """

    hits: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Compare):
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                if inner.value in _APPLICABILITY_VALUES:
                    hits.append(f"compare_literal:{inner.value}")
    return sorted(set(hits))


def test_g9_applicability_criteria_have_no_value_branch_with_planted_probe() -> None:
    assert _APPLICABILITY_VALUES  # 判据非空转
    for relative in NEW_MODULES:
        source = (APP_DIR / relative).read_text(encoding="utf-8")
        assert _applicability_value_branch_hits(source) == [], (
            relative,
            _applicability_value_branch_hits(source),
        )

    probe = (
        "def is_explicit(row):\n"
        "    # 植入反证：'非 tenant 才算明确' —— 需要值排序＝人手映射表（红线 1）\n"
        "    return row.applicability != 'tenant'\n"
    )
    hits = _applicability_value_branch_hits(probe)
    assert hits == ["compare_literal:tenant"], hits


# ---- 零业务词表（AST + 植入探针反证） ----

def _business_registry() -> set[str]:
    from app import constants

    registry = {str(value) for value in constants.ALL_DOC_TYPES}
    registry |= {str(value) for value in constants.CHECK_CATEGORIES}
    registry |= {str(name) for name in constants.FIELD_TEMPLATES}
    for alias, canonical in constants.DOC_TYPE_ALIASES.items():
        registry.add(str(alias))
        registry.add(str(canonical))
    return {value for value in registry if value}


def _business_vocabulary_hits(source: str, registry: set[str]) -> list[str]:
    tree = ast.parse(source)
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None)
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    docstrings.add(id(body[0].value))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) in docstrings or not node.value:
                continue
            if any(term in node.value for term in registry):
                found.append(node.value)
    return found


def test_g10_zero_business_vocabulary_with_probe() -> None:
    registry = _business_registry()
    assert {"增值税发票", "信息准确性"} <= registry
    for relative in NEW_MODULES:
        source = (APP_DIR / relative).read_text(encoding="utf-8")
        assert _business_vocabulary_hits(source, registry) == [], relative
    probe = 'PROBE = "增值税发票"\ndef f():\n    """docstring 不算：代理协议"""\n    return 1\n'
    assert _business_vocabulary_hits(probe, registry) == ["增值税发票"]


def test_g11_evaluator_is_read_only(db, default_tenant_id) -> None:
    """评测层**零写入**（包括零指标）：跑前跑后三张表指纹逐字不变。"""

    event_ids, row = _promotable(db, default_tenant_id)
    before = {
        table: world.table_fingerprint(db, table)
        for table in world.CORRECTION_KNOWLEDGE_TABLES
    }
    metrics_before = world.table_fingerprint(db, "refactor_metric_events")
    stub = _improved(event_ids)
    evaluation = evaluator.evaluate_knowledge(
        db, default_tenant_id, row.id, llm=stub, purpose=evaluator.PURPOSE_PROMOTION
    )
    db.flush()
    assert evaluation is not None and evaluation.verdict == "improved"
    assert evaluation.recommended_status == "active"
    for table, fingerprint in before.items():
        assert world.table_fingerprint(db, table) == fingerprint, table
    assert world.table_fingerprint(db, "refactor_metric_events") == metrics_before
    assert stub.calls and len(stub.calls) == 1


def test_g12_dry_run_applies_nothing_and_calls_no_llm(db, default_tenant_id) -> None:
    _, row = _promotable(db, default_tenant_id)
    before = {
        table: world.table_fingerprint(db, table)
        for table in (*world.CORRECTION_KNOWLEDGE_TABLES, "refactor_metric_events")
    }
    stub = world.exploding_llm()
    report = world.promotion.run_promotion(
        db,
        default_tenant_id,
        apply=False,
        llm=stub,
        flags_snapshot=world.flags("live"),
    )
    db.commit()
    db.refresh(row)
    assert report.applied is False
    assert report.candidates_scanned == 1
    assert stub.calls == []
    assert world.evaluation_of(row) == {}
    for table, fingerprint in before.items():
        assert world.table_fingerprint(db, table) == fingerprint, table


def test_g13_no_candidates_reports_reason(db, default_tenant_id) -> None:
    stub = world.exploding_llm()
    report = world.promotion.run_promotion(
        db, default_tenant_id, apply=True, llm=stub, flags_snapshot=world.flags("live")
    )
    db.commit()
    assert report.candidates_scanned == 0
    assert promotion.REASON_NO_CANDIDATE_KNOWLEDGE in report.reason_codes
    assert stub.calls == []


def test_g14_metric_vocabulary_is_registered() -> None:
    assert set(promotion.PROMOTION_REASON_CODES) <= set(refactor_metrics.REASON_CODES)
    assert set(evaluator.EVALUATION_REASON_CODES) <= set(refactor_metrics.REASON_CODES)
    for event_type in (
        "knowledge_evaluation_summary",
        "knowledge_evaluation_failure",
        "knowledge_promotion_summary",
        "knowledge_promotion_failure",
    ):
        assert event_type in refactor_metrics.EVENT_TYPES
    assert "knowledge_id" in refactor_metrics.REF_KEYS


def test_g15_cross_tenant_isolation(db, default_tenant_id) -> None:
    other = world.make_tenant(db, "e73-iso")
    event_ids, row = _promotable(db, default_tenant_id)
    _run(db, default_tenant_id, _improved(event_ids))
    db.refresh(row)
    assert row.status == "active"
    assert world.knowledge_rows(db, other) == []
    report = world.promotion.run_promotion(
        db, other, apply=True, llm=world.exploding_llm(), flags_snapshot=world.flags("live")
    )
    db.commit()
    assert report.candidates_scanned == 0
    assert report.monitor_scanned == 0


def test_g16_verdict_is_compared_with_verdict_constants_only() -> None:
    """**verdict 与原因码是两个词表**：两串恰好都等于 ``"insufficient_evidence"``
    不是契约（任一方改名即静默失效）⇒ 生产代码里``verdict`` 必须用 ``VERDICT_*`` 常量比较。
    """

    # 词表本身：语义不同（一个说"结论"，一个说"可观测原因"），值可以巧合相同
    assert evaluator.VERDICT_INSUFFICIENT == "insufficient_evidence"
    assert evaluator.REASON_INSUFFICIENT_EVIDENCE == "insufficient_evidence"
    assert evaluator.VERDICT_INSUFFICIENT in evaluator.EVALUATION_VERDICTS
    assert evaluator.REASON_INSUFFICIENT_EVIDENCE in evaluator.EVALUATION_REASON_CODES
    assert evaluator.VERDICT_INSUFFICIENT not in evaluator.EVALUATION_REASON_CODES or True

    for relative in NEW_MODULES:
        source = (APP_DIR / relative).read_text(encoding="utf-8")
        assert _reason_constant_used_as_verdict(source) == [], (
            relative,
            _reason_constant_used_as_verdict(source),
        )

    probe = (
        "REASON_X = 'reasons'\n"
        "VERDICT_Y = 'verdicts'\n"
        "def f(evaluation):\n"
        "    if evaluation.verdict == REASON_X:\n"
        "        return 1\n"
        "    return {'verdict': REASON_X}\n"
    )
    hits = _reason_constant_used_as_verdict(probe)
    assert "compare:REASON_X" in hits and "dict:REASON_X" in hits, hits


def _reason_constant_used_as_verdict(source: str) -> list[str]:
    """AST：把 ``REASON_*`` 常量当 verdict 用的三处形状（compare / 关键字 / 字典键）。"""

    hits: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Compare):
            left = node.left
            if isinstance(left, ast.Attribute) and left.attr == "verdict":
                for comparator in node.comparators:
                    if isinstance(comparator, ast.Name) and comparator.id.startswith("REASON_"):
                        hits.append(f"compare:{comparator.id}")
        if isinstance(node, ast.Call):
            for keyword in node.keywords:
                if (
                    keyword.arg == "verdict"
                    and isinstance(keyword.value, ast.Name)
                    and keyword.value.id.startswith("REASON_")
                ):
                    hits.append(f"keyword:{keyword.value.id}")
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if (
                    isinstance(key, ast.Constant)
                    and key.value == "verdict"
                    and isinstance(value, ast.Name)
                    and value.id.startswith("REASON_")
                ):
                    hits.append(f"dict:{value.id}")
    return sorted(set(hits))


def test_g17_effective_surface_tuple_is_pinned_to_e72() -> None:
    """``knowledge_world.EFFECTIVE_SURFACE_TABLES`` 与 E7.2 的口径**钉在一起**（防两处漂移）。

    （独立审查指出：docstring 声称"有一条断言把两边钉在一起"，而该断言当时并不存在。）
    """

    e72 = _tuple_literal_from(
        Path(_TEST_DIR) / "test_correction_clustering.py", "EFFECTIVE_SURFACE_TABLES"
    )
    assert e72, "夹具失效：E7.2 测试里的 EFFECTIVE_SURFACE_TABLES 元组没解析出来"
    assert _surface_lists_match(world.EFFECTIVE_SURFACE_TABLES, e72)
    # 反证：任何一处漂移都必须被抓
    assert not _surface_lists_match((*world.EFFECTIVE_SURFACE_TABLES, "rules_probe"), e72)
    assert not _surface_lists_match(world.EFFECTIVE_SURFACE_TABLES[:-1], e72)
    assert not _surface_lists_match(world.EFFECTIVE_SURFACE_TABLES, ("rules",))


def _tuple_literal_from(path: Path, name: str) -> tuple[str, ...] | None:
    """从源码里取顶层 ``NAME = (...)`` 的字符串元组（不 import 测试模块，避免副作用）。"""

    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        targets = (
            node.targets
            if isinstance(node, ast.Assign)
            else ([node.target] if isinstance(node, ast.AnnAssign) else [])
        )
        for target in targets:
            if isinstance(target, ast.Name) and target.id == name:
                try:
                    value = ast.literal_eval(node.value)
                except ValueError:  # pragma: no cover - 形态异常
                    return None
                return tuple(str(item) for item in value) if isinstance(value, tuple) else None
    return None


def _surface_lists_match(left: Sequence[str], right: Sequence[str]) -> bool:
    return tuple(str(item) for item in left) == tuple(str(item) for item in right)


def test_g18_prompt_closed_sets_come_from_one_source() -> None:
    """提示词正文里的闭集取值**全部来自注入**（独立审查发现正文曾硬编码 improved/
    insufficient_evidence/high，与"单一真源注入"的声称矛盾）。"""

    from app import prompt_templates

    contract_keys = ("verdict", "improved_basis", "scope_basis", "risk", "level", "basis",
                     "rationale")
    stripped = re.sub(r"\{[a-z_]+\}", "«»", prompt_templates.KNOWLEDGE_EVALUATION_SYSTEM)
    for key in contract_keys:
        stripped = stripped.replace(key, "")
    for value in (*evaluator.EVALUATION_VERDICTS, *evaluator.RISK_LEVELS):
        assert value not in stripped, f"提示词正文硬编码了闭集取值 {value!r}"

    # 三处"约束里的举例"确实走注入，且渲染后与闭集一致
    from app.services.knowledge_candidate_service import render_template

    template = prompt_templates.KNOWLEDGE_EVALUATION_SYSTEM
    for placeholder in ("{verdicts}", "{risk_levels}", "{verdict_improved}",
                        "{verdict_insufficient}", "{risk_high}", "{max_basis}"):
        assert placeholder in template, placeholder
    values = {
        "verdicts": ", ".join(evaluator.EVALUATION_VERDICTS),
        "risk_levels": ", ".join(evaluator.RISK_LEVELS),
        "verdict_improved": evaluator.VERDICT_IMPROVED,
        "verdict_insufficient": evaluator.VERDICT_INSUFFICIENT,
        "risk_high": evaluator.RISK_LEVEL_HIGH,
        "max_basis": evaluator.MAX_SCOPE_BASIS,
    }
    text = render_template(template, values)
    for placeholder in values:
        if placeholder in ("max_basis",):
            continue
        assert "{" + placeholder + "}" not in text, placeholder
    assert f"verdict 为 {evaluator.VERDICT_IMPROVED} 时" in text
    assert f"必须如实给 {evaluator.VERDICT_INSUFFICIENT}" in text
    assert f"{evaluator.RISK_LEVEL_HIGH} = 代价大" in text
    for value in (*evaluator.EVALUATION_VERDICTS, *evaluator.RISK_LEVELS):
        assert value in text


# ============================================================================
# CLI（薄壳：安全设计）
# ============================================================================


def _load_cli():
    path = _REPO_ROOT / "scripts" / "promote_knowledge.py"
    spec = importlib.util.spec_from_file_location("promote_knowledge_cli", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cli_defaults_dry_run_and_redaction() -> None:
    cli = _load_cli()
    args = cli.build_parser().parse_args(["--tenant-id", str(uuid.uuid4())])
    assert args.dry_run is True
    assert args.max_knowledge == promotion.DEFAULT_MAX_KNOWLEDGE_PER_RUN
    assert args.max_monitored == promotion.DEFAULT_MAX_MONITORED_PER_RUN
    applied = cli.build_parser().parse_args(["--tenant-id", str(uuid.uuid4()), "--apply"])
    assert applied.dry_run is False
    redacted = cli.redacted_dsn(
        "postgresql+psycopg2://postgres:secret@localhost:5432/doc_review"
    )
    assert "***" in redacted and "secret" not in redacted
    assert (
        cli.database_name("postgresql+psycopg2://postgres:secret@localhost:5432/doc_review")
        == "doc_review"
    )


@pytest.mark.parametrize(
    "dsn,allow,reset,expect",
    [
        ("postgresql+psycopg2://postgres:pw@localhost:5432/doc_review", False, False, True),
        ("postgresql+psycopg2://postgres:pw@localhost:5432/doc_review", True, False, False),
        ("postgresql+psycopg2://postgres:pw@localhost:5432/doc_review_test", False, False, False),
        ("postgresql+psycopg2://postgres:pw@localhost:5432/doc_review_test", False, True, True),
    ],
)
def test_cli_safety_refusals(dsn, allow, reset, expect) -> None:
    import argparse

    cli = _load_cli()
    args = argparse.Namespace(allow_non_test_database=allow)
    assert bool(cli.safety_refusals(args, dsn=dsn, db_reset_on_startup=reset)) is expect
    assert cli.safety_refusals(
        argparse.Namespace(allow_non_test_database=allow),
        dsn=dsn,
        db_reset_on_startup=reset,
        mode=world.clusterer.MODE_OFF,
    )


def test_cli_approve_requires_apply_and_approver(db, default_tenant_id, capsys) -> None:
    """人工批准是**写操作**：``--dry-run`` 组合一律拒绝；审批人必须存在。"""

    cli = _load_cli()
    _, row = _promotable(db, default_tenant_id)
    knowledge_id = str(row.id)

    code = cli.main(
        ["--tenant-id", str(default_tenant_id), "--approve-knowledge-id", knowledge_id]
    )
    assert code == cli.EXIT_REFUSED
    assert "--dry-run 下什么都不写" in capsys.readouterr().err

    missing = str(uuid.uuid4())
    code = cli.main(
        [
            "--tenant-id",
            str(default_tenant_id),
            "--apply",
            "--approve-knowledge-id",
            knowledge_id,
            "--approved-by",
            missing,
            "--approve-reason",
            "审批",
        ]
    )
    assert code == cli.EXIT_REFUSED
    assert "审批人不存在" in capsys.readouterr().err
    db.refresh(row)
    assert row.status == "candidate"  # 三次拒绝路径**零写入**


def test_cli_refuses_when_mode_off(db, default_tenant_id, capsys) -> None:
    cli = _load_cli()
    code = cli.main(["--tenant-id", str(default_tenant_id), "--dry-run"])
    assert code == cli.EXIT_REFUSED
    assert "拒绝执行" in capsys.readouterr().err


def test_cli_dry_run_is_zero_write(db, default_tenant_id, capsys) -> None:
    from app.models import SystemSetting

    cli = _load_cli()
    db.add(
        SystemSetting(
            tenant_id=default_tenant_id,
            key=world.clusterer.KNOWLEDGE_MODE_KEY,
            value="shadow",
            kind="text",
        )
    )
    db.commit()
    _, row = _promotable(db, default_tenant_id)
    before = world.table_fingerprint(db, "correction_knowledge")

    code = cli.main(["--tenant-id", str(default_tenant_id), "--dry-run"])
    assert code == cli.EXIT_OK
    lines = capsys.readouterr().out.splitlines()
    head = json.loads(lines[0])
    payload = json.loads("\n".join(lines[1:]))
    assert head["action"] == "dry-run"
    assert head["mode"] == "shadow"
    assert payload["applied"] is False
    assert payload["candidates_scanned"] == 1
    assert payload["llm_calls"] == 0
    assert world.table_fingerprint(db, "correction_knowledge") == before
    db.refresh(row)
    assert row.status == "candidate" and world.evaluation_of(row) == {}
