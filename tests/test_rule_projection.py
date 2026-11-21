# -*- coding: utf-8 -*-
"""Task E2.7 / C3：``RuleSetVersion`` → live ``rules`` 兼容投影测试（不变量⑧）。

覆盖四组：

- **逐列映射**（§Q4）：``PROJECTION_COLUMNS`` 与真实写入列对账、"有意置空"的
  ``check_category is None``、``defects == []``、"不搬运 Finding"、
  ``provenance.projection.source_version_id``；
- **格式适配器**：``legacy_tolerance_view`` 的白名单过滤与丢弃记账、
  ``to_legacy_structure`` 对旧消费者契约（``assertion.source.doc_type`` /
  ``requirement.items``）的 1:1 映射；
- **``rule_no`` 复用与不回撞回填**：投影只**复用** identity 上已分配（经
  ``rule_service.allocate_rule_no``）的流水号，不自己分配、不动 ``next_rule_no``；
- **不可反向守卫**：``detect_projection_drift`` 只报告不回写 + 源码级依赖方向扫描
  （``rule_projection`` 不得 import ``rule_service.update_rule`` / ``delete_rule``，
  ``rule_compiler*`` / ``ontology_resolver`` 不得 import ``app.models.rule``）。

夹具复用 ``tests/rule_lifecycle_world.py``（module 级 ``world`` = 一次 DROP SCHEMA +
``init_db()``）；每个用例自建规则集。**不联网、不依赖真实 LLM。**

运行：``backend/.venv/bin/python -m pytest tests/test_rule_projection.py -q``
（本文件**没有**独立脚本入口：DB 用例依赖 ``world`` 夹具，pytest 之外跑不了；
故按 ``tests/README.md`` 的口径不提供 ``python tests/test_rule_projection.py`` 入口。）
"""

from __future__ import annotations

import ast as py_ast
import sys
import uuid
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.models import Rule, RuleSet
from app.models.rule_lifecycle import RuleIdentity, RuleRevision, RuleSetVersion
from app.services import rule_projection as proj
from app.services import rule_service
from app.services.rule_lifecycle_hash import hash_canonical_ast
from rule_lifecycle_world import (  # noqa: F401  (world / autouse 夹具由 pytest 发现)
    World,
    make_identity,
    make_revision,
    make_run,
    make_version,
    make_version_item,
    new_rule_set,
    session_for,
    world,
)

TEST_DIR = Path(__file__).resolve().parent
BACKEND_DIR = TEST_DIR.parent / "backend"
SERVICES_DIR = BACKEND_DIR / "app" / "services"
RULE_IR_DIR = TEST_DIR / "rule_ir"
if str(RULE_IR_DIR) not in sys.path:  # 黄金集（E3.1 §0-F 对账用）
    sys.path.insert(0, str(RULE_IR_DIR))


# ============================================================================
# 工具
# ============================================================================


@pytest.fixture
def env(world: World) -> SimpleNamespace:
    with session_for(world.tenant_a) as db:
        rule_set = new_rule_set(db, world.tenant_a, prefix="projection")
        db.commit()
        return SimpleNamespace(tenant_id=world.tenant_a, rule_set_id=rule_set.id)


def compare_ast(**overrides) -> dict:
    """一条 Tier A（compare）canonical AST；``legacy_uncompiled=False``。"""

    ast = {
        "schema_version": "2.0",
        "statement": "发票价税合计不得超过合同金额",
        "subject": {"object_type": "alpha_invoice", "field": "alpha_total"},
        "object": {"object_type": "alpha_contract", "field": "alpha_amount"},
        "obligation": "compare",
        "operator": "le",
        "condition": [{"text": "若为国内运输"}],
        "exceptions": [{"text": "经审批的例外"}],
        "tolerance": {"amount_percent": 5, "time_days": 2},
        "evidence_requirements": [],
        "intents": ["信息准确性"],
        "execution_hint": "deterministic",
        "legacy_uncompiled": False,
        "atomic_id": "atomic.alpha_total_limit",
        "metadata": {"confidence": {"value": 0.83}},
    }
    ast.update(overrides)
    return ast


def bind_version(
    db, rule_set: RuleSet, *, entries: list[tuple[dict, int]], publish_run_id=None, version_no=None
):
    """建 identity（``rule_no`` 走**既有** allocate 路径）+ 修订 + ``draft`` 版本成员。

    这正是发布服务（C4）在发布事务里做的事的**最小等价物**：投影只消费它们的产物。
    """

    version = make_version(
        db,
        rule_set,
        status="draft",
        publish_run_id=publish_run_id,
        **({"version_no": version_no} if version_no is not None else {}),
    )
    from app.models.rule_lifecycle import RuleIdentity as _Identity
    from app.services.rule_lifecycle_hash import hash_canonical_ast as _hash

    for ast, enabled in entries:
        rule_key = f"v2.{ast['atomic_id']}"
        identity = db.execute(
            select(_Identity).where(
                _Identity.tenant_id == rule_set.tenant_id,
                _Identity.rule_set_id == rule_set.id,
                _Identity.rule_key == rule_key,
            )
        ).scalar_one_or_none()
        if identity is None:
            # 身份首次出现：``rule_no`` 走**既有** allocate 路径（发布服务的等价物）
            rule_no = rule_service.allocate_rule_no(db, rule_set.tenant_id, rule_set.id)
            identity = make_identity(db, rule_set, rule_key=rule_key, rule_no=rule_no)
        content_hash = _hash(ast)
        revision = db.execute(
            select(RuleRevision).where(
                RuleRevision.tenant_id == rule_set.tenant_id,
                RuleRevision.rule_identity_id == identity.id,
                RuleRevision.content_hash == content_hash,
            )
        ).scalars().first()
        if revision is None:
            revision = make_revision(db, rule_set, identity, ast=ast, content_hash=content_hash)
        make_version_item(
            db,
            rule_set,
            version,
            rule_revision_id=revision.id,
            ordinal=len(version_items(db, version)) + 1,
            enabled=enabled,
        )
    db.flush()
    return version


def version_items(db, version: RuleSetVersion):
    from app.models.rule_lifecycle import RuleSetVersionItem

    return list(
        db.execute(
            select(RuleSetVersionItem)
            .where(RuleSetVersionItem.rule_set_version_id == version.id)
            .order_by(RuleSetVersionItem.ordinal.asc())
        )
        .scalars()
        .all()
    )


def live_rules(db, rule_set_id: uuid.UUID) -> list[Rule]:
    return list(
        db.execute(
            select(Rule).where(Rule.rule_set_id == rule_set_id).order_by(Rule.rule_no.asc())
        )
        .scalars()
        .all()
    )


# ============================================================================
# ① 逐列映射（纯函数 + 落库）
# ============================================================================


def test_projection_column_map_matches_written_columns() -> None:
    """映射表与真实写入列**机械对账**：少写一列/多写一列都会红。"""

    declared = {name for name, _ in proj.PROJECTION_COLUMNS}
    written = set(proj.ProjectionRow.__dataclass_fields__) - {"execution_route", "dropped_tolerance_keys"}
    assert declared == written
    # 身份列不进"内容漂移"比较，但必须在映射表里如实登记
    for column in ("rule_no", "tenant_id", "rule_set_id", "id"):
        assert column not in written or column == "rule_no"


def test_projection_row_maps_every_declared_column() -> None:
    ast = compare_ast()
    version = RuleSetVersion(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        rule_set_id=uuid.uuid4(),
        version_no=7,
        content_hash="f" * 64,
        status="draft",
    )
    row = proj.build_projection_row(
        ast,
        rule_no=12,
        rule_key="v2.atomic.alpha_total_limit",
        revision_id=uuid.uuid4(),
        version=version,
        enabled=True,
    )
    columns = row.columns()

    assert columns["rule_no"] == 12
    assert columns["rule_text"] == "发票价税合计不得超过合同金额"
    assert columns["doc_type"] == "alpha_invoice"  # subject.object_type ⇒ doc_type（1:1 直映）
    assert columns["check_category"] is None  # **有意置空**（E3.1 删分派）
    assert columns["scenario"] is None  # 新行不猜
    assert columns["tolerance"] == {"amount_percent": 5, "time_days": 2}
    assert columns["enabled"] is True
    assert columns["status"] == "confirmed"
    assert columns["priority"] == 100
    assert columns["confidence"] == 0.83
    assert columns["defects"] == []  # **不搬运 Finding**
    assert columns["scope"] == {"doc_types": ["alpha_invoice"]}
    assert columns["intents"] == ["信息准确性"]
    assert columns["structure"]["assertion"]["source"] == {
        "doc_type": "alpha_invoice",
        "field": "alpha_total",
    }
    assert columns["structure"]["assertion"]["target"] == {
        "doc_type": "alpha_contract",
        "field": "alpha_amount",
    }
    # E3.1 增强（§0-F 修复）：canonical `le` 必须**查表归一**成旧引擎认识的拼写
    assert columns["structure"]["assertion"]["operator"] == "不大于"
    assert columns["structure"]["assertion"]["tolerance"] == 5
    assert columns["structure"]["condition"] == [{"text": "若为国内运输"}]
    assert columns["structure"]["exceptions"] == [{"text": "经审批的例外"}]
    # 投影标记：版本 + 修订 + 内容哈希 + 执行路由
    assert columns["provenance"]["source_type"] == proj.PROJECTION_SOURCE_TYPE
    assert columns["provenance"]["source_version_id"] == str(version.id)
    assert columns["provenance"]["content_hash"] == "f" * 64
    assert columns["provenance"]["source_version_no"] == 7
    marker = columns["provenance"][proj.PROJECTION_KEY]
    assert marker["execution_route"] == "planner.deterministic.v1"
    # 登记契约里的 ``provenance->'projection'->>'...'`` 三个身份键与顶层**同值**
    assert marker["source_version_id"] == columns["provenance"]["source_version_id"]
    assert marker["source_revision_id"] == columns["provenance"]["source_revision_id"]
    assert marker["content_hash"] == columns["provenance"]["content_hash"]
    assert row.execution_route == "planner.deterministic.v1"


def test_projection_row_preserves_existing_scenario_and_priority() -> None:
    existing = Rule(rule_no=1, scenario="trade", priority=42)
    row = proj.build_projection_row(
        compare_ast(),
        rule_no=1,
        rule_key="v2.x",
        revision_id=uuid.uuid4(),
        version=RuleSetVersion(
            id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            rule_set_id=uuid.uuid4(),
            version_no=1,
            content_hash="0" * 64,
            status="draft",
        ),
        existing=existing,
    )
    assert row.scenario == "trade"  # 复用既有行，不猜、不重置
    assert row.priority == 42
    assert row.provenance[proj.PROJECTION_KEY]["scenario_preserved"] is True


def test_legacy_tolerance_view_filters_and_accounts() -> None:
    legacy = proj.legacy_tolerance_view(
        {"tolerance": {"amount_percent": 5, "time_days": 0, "unknown_key": 1, "null_key": None}}
    )
    assert legacy.tolerance == {"amount_percent": 5, "time_days": 0}
    assert legacy.dropped_keys == ("null_key", "unknown_key")
    assert legacy.canonical_unmapped is False

    # canonical 形状（type/value）：**判不了值域归属**（E2.1 登记）⇒ 不编造键，只记账
    canonical = proj.legacy_tolerance_view({"tolerance": {"type": "relative", "value": 0.05}})
    assert canonical.tolerance == {}
    assert canonical.dropped_keys == ("type", "value")
    assert canonical.canonical_unmapped is True

    assert proj.legacy_tolerance_view(None).tolerance == {}
    assert proj.legacy_tolerance_view({"tolerance": "not-a-mapping"}).tolerance == {}


def test_to_legacy_structure_maps_requirement_and_returns_none() -> None:
    require_ast = compare_ast(
        obligation="require",
        operator=None,
        evidence_requirements=[
            {"need_id": "n1", "object_type": "alpha_form", "field": "alpha_sign"},
            {"need_id": "n2", "object_type": "alpha_form", "field": "alpha_seal", "must": "present"},
        ],
    )
    structure = proj.to_legacy_structure(require_ast)
    assert "assertion" not in structure
    assert [item["doc_type"] for item in structure["requirement"]["items"]] == [
        "alpha_form",
        "alpha_form",
    ]
    assert structure["requirement"]["items"][1]["must"] == "present"

    # 什么都映射不出来 ⇒ None（旧链路走 rule_text 兼容路径，绝不伪造空结构）
    assert proj.to_legacy_structure({"obligation": "semantic"}) is None
    assert proj.to_legacy_structure(None) is None
    assert proj.to_legacy_structure({"obligation": "require"}) is None


def test_execution_route_mapping_is_total_for_the_vocabulary() -> None:
    from app.rule_ir.schema import EXECUTION_HINTS

    assert set(proj.ROUTE_BY_HINT) == set(EXECUTION_HINTS)
    for hint in EXECUTION_HINTS:
        assert proj.execution_route_of({"execution_hint": hint}) == proj.ROUTE_BY_HINT[hint]
    # 非法/缺失不猜、不回落
    assert proj.execution_route_of({"execution_hint": "guess"}) is None
    assert proj.execution_route_of({}) is None


# ============================================================================
# §0-F 回归：`to_legacy_structure` 的算子归一 + 喂**真** `_dispatch_compare`
# ============================================================================


def date_compare_ast(operator: str = "le", **overrides) -> dict:
    """日期值域（``value_type=date``）的 compare AST（旧侧无值域细化 ⇒ 必须走日期表）。"""

    ast = compare_ast(
        operator=operator,
        subject={"object_type": "alpha_invoice", "field": "alpha_issue_date", "value_type": "date"},
        object={"object_type": "alpha_contract", "field": "alpha_due_date", "value_type": "date"},
        tolerance={"time_days": 3},
    )
    ast.update(overrides)
    return ast


def dispatch_through_legacy_structure(ast: dict):
    """照**旧写入侧**的口径把结构喂给真 ``_dispatch_compare``（``graph_builder_service`` 同形）。

    旧链路取 ``structure.assertion.{operator,source,target,tolerance,aggregate}`` 与
    ``rules.tolerance``（= 投影的 tolerance 列 = ``legacy_tolerance_view``）。
    """

    from app.services.graph_review_service import _dispatch_compare

    view = proj.legacy_tolerance_view(ast)
    structure = proj.to_legacy_structure(ast, tolerance=view)
    assertion = (structure or {}).get("assertion") or {}
    source = assertion.get("source") or {}
    target = assertion.get("target") or {}
    return _dispatch_compare(
        operator=assertion["operator"],
        src_doc_type=source.get("doc_type"),
        src_field=source.get("field"),
        tgt_doc_type=target.get("doc_type"),
        tgt_field=target.get("field"),
        docs=[],
        tolerance=float(assertion.get("tolerance") or 0),
        tolerance_params=dict(view.tolerance),
        aggregate=assertion.get("aggregate"),
    )


def test_legacy_structure_numeric_operator_is_dispatchable() -> None:
    """数值域：``le`` ⇒ ``不大于``；产物喂真 ``_dispatch_compare`` 不再是 unsupported。"""

    result, _issue, detail = dispatch_through_legacy_structure(compare_ast())
    assert detail.get("reason") != "unsupported_operator", detail
    assert result in ("pass", "fail", "unverifiable")


def test_legacy_structure_date_operator_is_dispatchable() -> None:
    """日期域：``le`` ⇒ ``时间不晚于``（**不是** ``不大于``）；``lt/gt/ge`` 同理。"""

    expected = {"le": "时间不晚于", "lt": "时间早于", "gt": "时间晚于", "ge": "时间不早于"}
    for canonical, legacy in expected.items():
        ast = date_compare_ast(canonical)
        assert proj.legacy_operator_of(ast)[0] == legacy
        result, _issue, detail = dispatch_through_legacy_structure(ast)
        assert detail.get("reason") != "unsupported_operator", (canonical, detail)
        assert result in ("pass", "fail", "unverifiable")
    # 数值域同一算子不得走日期表（值域分治是可判定的）
    assert proj.legacy_operator_of(compare_ast(operator="le"))[0] == "不大于"
    assert proj.legacy_operator_of(compare_ast(operator="ge"))[0] == "不小于"


def test_legacy_structure_normalization_matches_compiler_alias_for_golden_set() -> None:
    """对账：投影的算子归一结果与计划里的 ``legacy.operator_alias`` **逐条相同**。"""

    import rule_ir_world as irw

    from app.services.rule_execution_compiler import compile_execution_plan

    checked = 0
    for atomic in [*irw.golden_atomic_asts(), date_compare_ast("le")]:
        plan = compile_execution_plan(atomic)
        alias = plan.legacy.get("operator_alias")
        projected = proj.legacy_operator_of(atomic)
        if isinstance(alias, Mapping) and alias.get("legacy"):
            assert projected[0] == alias["legacy"], atomic.get("atomic_id")
            assert projected[1] is None
            checked += 1
        else:
            # 计划没有别名（非 compare / 未登记算子）⇒ 投影原样保留并记为未归一
            assert projected[0] == (atomic.get("operator") or None)
            assert projected[1] == (atomic.get("operator") or None)
    assert checked >= 4, checked  # 黄金集里的 compare 规则都必须被对账到


def test_unregistered_operator_is_preserved_and_recorded_in_provenance() -> None:
    """查不到别名 ⇒ **原样保留**（绝不静默改写、绝不抛），并记进 provenance。"""

    ast = compare_ast(operator="count_ge")
    structure = proj.to_legacy_structure(ast)
    assert structure["assertion"]["operator"] == "count_ge"
    assert proj.legacy_operator_of(ast) == ("count_ge", "count_ge")
    row = proj.build_projection_row(
        ast,
        rule_no=1,
        rule_key="v2.x",
        revision_id=uuid.uuid4(),
        version=RuleSetVersion(
            id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            rule_set_id=uuid.uuid4(),
            version_no=1,
            content_hash="0" * 64,
            status="draft",
        ),
    )
    marker = row.provenance[proj.PROJECTION_KEY]
    assert marker["operator_unnormalized"] == "count_ge"
    # 归一成功时该键为 None（可机械区分"改写过"与"没改写"）
    ok_row = proj.build_projection_row(
        compare_ast(),
        rule_no=2,
        rule_key="v2.y",
        revision_id=uuid.uuid4(),
        version=RuleSetVersion(
            id=uuid.uuid4(),
            tenant_id=uuid.uuid4(),
            rule_set_id=uuid.uuid4(),
            version_no=1,
            content_hash="0" * 64,
            status="draft",
        ),
    )
    assert ok_row.provenance[proj.PROJECTION_KEY]["operator_unnormalized"] is None


def test_all_projected_compare_operators_are_known_to_the_legacy_engine() -> None:
    """黄金集 + 日期域全量：投影出的 ``assertion.operator`` 全在旧引擎的 9 个分支里。"""

    import inspect

    import rule_ir_world as irw

    from app.services import graph_review_service as grs

    source = inspect.getsource(grs._dispatch_compare)
    seen: set[str] = set()
    for atomic in [*irw.golden_atomic_asts(), date_compare_ast("le"), date_compare_ast("ge")]:
        structure = proj.to_legacy_structure(atomic)
        assertion = (structure or {}).get("assertion")
        if not assertion:
            continue
        operator = assertion["operator"]
        seen.add(operator)
        assert f'op == "{operator}"' in source, (atomic.get("atomic_id"), operator)
    assert "不大于" in seen and "时间不晚于" in seen


# ============================================================================
# ② 落库：投影是唯一写侧，只 INSERT/UPDATE rules
# ============================================================================


def test_project_version_writes_mapped_columns_and_is_idempotent(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = db.get(RuleSet, env.rule_set_id)
        run = make_run(db, rule_set)
        version = bind_version(
            db, rule_set, entries=[(compare_ast(), True)], publish_run_id=run.id
        )
        db.commit()

        first = proj.project_version(db, tenant_id=env.tenant_id, version_id=version.id)
        assert (first.created, first.updated, first.disabled) == (1, 0, 0)
        db.commit()

        rows = live_rules(db, rule_set.id)
        assert len(rows) == 1
        row = rows[0]
        assert row.check_category is None
        assert row.defects == []
        assert row.status == "confirmed"
        assert row.provenance[proj.PROJECTION_KEY]["source_version_id"] == str(version.id)
        assert row.provenance["source_revision_id"]
        assert row.confirmed_at is not None

        # 幂等：同版本重复投影零变化（不新增、不改内容）
        before = {
            column.name: getattr(row, column.name) for column in Rule.__table__.columns
        }
        second = proj.project_version(db, tenant_id=env.tenant_id, version_id=version.id)
        assert (second.created, second.updated, second.disabled) == (0, 0, 0)
        assert second.unchanged == 1
        db.flush()
        for column, value in before.items():
            if column == "updated_at":
                continue
            assert getattr(row, column) == value, column
        db.rollback()


def test_project_version_reuses_identity_rule_no_and_leaves_counter_alone(
    env: SimpleNamespace,
) -> None:
    """``rule_no`` 只**复用** identity 上的值（分配归发布服务走既有 allocate 路径）。"""

    with session_for(env.tenant_id) as db:
        rule_set = db.get(RuleSet, env.rule_set_id)
        version = bind_version(
            db,
            rule_set,
            entries=[
                (compare_ast(), True),
                (compare_ast(atomic_id="atomic.second", statement="第二条"), True),
            ],
        )
        db.commit()
        # 分配流水号是**发布服务**（C4）在建 identity 时做的；投影一次都不该再动计数器
        before_counter = int(rule_set.next_rule_no or 1)
        identities = (
            db.execute(
                select(RuleIdentity)
                .where(RuleIdentity.rule_set_id == rule_set.id)
                .order_by(RuleIdentity.rule_no.asc())
            )
            .scalars()
            .all()
        )
        expected = [int(item.rule_no) for item in identities]
        assert expected == sorted(expected) and len(set(expected)) == 2

        result = proj.project_version(db, tenant_id=env.tenant_id, version_id=version.id)
        assert result.created == 2
        assert [row.rule_no for row in live_rules(db, rule_set.id)] == expected
        # 投影**不动**计数器（再分配一个必须拿到新号，不会撞已投影的行）
        assert int(rule_set.next_rule_no) == before_counter
        fresh = rule_service.allocate_rule_no(db, env.tenant_id, rule_set.id)
        assert fresh > max(expected)
        db.rollback()


def test_projection_never_collides_with_backfill_rule_no(env: SimpleNamespace) -> None:
    """先有存量规则与 E1.4 回填 identity，再发布投影 ⇒ ``rule_no`` 不撞、不回退。"""

    from app.models.rule import Rule as RuleModel

    with session_for(env.tenant_id) as db:
        rule_set = db.get(RuleSet, env.rule_set_id)
        # 存量规则：正常走既有 allocate 路径（与旧导入链路一致）
        legacy_no = rule_service.allocate_rule_no(db, env.tenant_id, rule_set.id)
        db.add(
            RuleModel(
                tenant_id=env.tenant_id,
                rule_set_id=rule_set.id,
                rule_no=legacy_no,
                rule_text="存量规则",
                status="confirmed",
                enabled=True,
                tolerance={},
                defects=[],
                intents=[],
                provenance={"source_type": "text", "chunk_index": 0},
            )
        )
        db.flush()
        # E1.4 回填：同 rule_no 建 legacy identity（回填只复用 live 行的流水号）
        make_identity(db, rule_set, rule_key=f"legacy.rule.{legacy_no}", rule_no=legacy_no)
        db.flush()

        version = bind_version(db, rule_set, entries=[(compare_ast(), True)])
        db.commit()
        result = proj.project_version(db, tenant_id=env.tenant_id, version_id=version.id)
        assert result.created == 1

        numbers = [row.rule_no for row in live_rules(db, rule_set.id)]
        assert numbers == [legacy_no, legacy_no + 1]
        assert len(set(numbers)) == len(numbers)  # uq_rules_rule_set_rule_no 未被破坏
        identity_numbers = [
            int(item.rule_no)
            for item in db.execute(
                select(RuleIdentity).where(RuleIdentity.rule_set_id == rule_set.id)
            )
            .scalars()
            .all()
        ]
        assert len(identity_numbers) == len(set(identity_numbers))
        db.rollback()


def test_project_version_disables_rules_absent_from_new_version(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = db.get(RuleSet, env.rule_set_id)
        v1 = bind_version(
            db,
            rule_set,
            entries=[
                (compare_ast(), True),
                (compare_ast(atomic_id="atomic.second", statement="第二条"), True),
            ],
        )
        proj.project_version(db, tenant_id=env.tenant_id, version_id=v1.id)
        db.commit()
        assert len(live_rules(db, rule_set.id)) == 2

        # 第二版只留第一条
        v2 = bind_version(db, rule_set, entries=[(compare_ast(), True)], version_no=2)
        # 复用同一 identity/修订（内容未变）⇒ 追加一个成员即可
        db.flush()
        db.commit()
        result = proj.project_version(db, tenant_id=env.tenant_id, version_id=v2.id)
        rows = {row.rule_no: row for row in live_rules(db, rule_set.id)}
        assert result.disabled == 1
        disabled = [row for row in rows.values() if not row.enabled]
        assert len(disabled) == 1
        assert disabled[0].provenance[proj.PROJECTION_KEY]["disabled_by_version_id"] == str(v2.id)
        # 行不删除：它是审计事实
        assert len(rows) == 2
        db.rollback()


def test_project_version_never_touches_legacy_imported_rows(env: SimpleNamespace) -> None:
    """旧导入链路写的行（无投影标记）不归本投影管（"触即迁"，不做批量停用）。"""

    with session_for(env.tenant_id) as db:
        rule_set = db.get(RuleSet, env.rule_set_id)
        legacy_no = rule_service.allocate_rule_no(db, env.tenant_id, rule_set.id)
        db.add(
            Rule(
                tenant_id=env.tenant_id,
                rule_set_id=rule_set.id,
                rule_no=legacy_no,
                rule_text="旧链路手工行",
                status="confirmed",
                enabled=True,
                tolerance={},
                defects=[],
                intents=[],
                provenance={"source_type": "text", "chunk_index": 3},
            )
        )
        db.flush()
        version = bind_version(db, rule_set, entries=[(compare_ast(), True)])
        db.commit()
        result = proj.project_version(db, tenant_id=env.tenant_id, version_id=version.id)
        assert result.disabled == 0
        legacy_row = [
            row for row in live_rules(db, rule_set.id) if row.rule_no == legacy_no
        ][0]
        assert legacy_row.enabled is True
        assert legacy_row.provenance == {"source_type": "text", "chunk_index": 3}
        db.rollback()


# ============================================================================
# ③ 漂移检测：只报告，绝不回写
# ============================================================================


def test_detect_projection_drift_is_clean_after_projection(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = db.get(RuleSet, env.rule_set_id)
        version = bind_version(db, rule_set, entries=[(compare_ast(), True)])
        db.commit()
        proj.project_version(db, tenant_id=env.tenant_id, version_id=version.id)
        db.commit()
        report = proj.detect_projection_drift(
            db, tenant_id=env.tenant_id, version_id=version.id
        )
        assert report.ok, report.entries
        assert report.checked == 1
        db.rollback()


def test_detect_projection_drift_reports_without_writing_back(env: SimpleNamespace) -> None:
    """有人手改了 live 行 ⇒ 报告 ``field_drift``；报告调用**不改任何行**。"""

    with session_for(env.tenant_id) as db:
        rule_set = db.get(RuleSet, env.rule_set_id)
        version = bind_version(db, rule_set, entries=[(compare_ast(), True)])
        db.commit()
        proj.project_version(db, tenant_id=env.tenant_id, version_id=version.id)
        db.commit()

        row = live_rules(db, rule_set.id)[0]
        row.rule_text = "被人手改过的文本"
        row.check_category = "金额一致性"  # 投影"有意置空"的列被写回值
        row.defects = [{"type": "contradiction", "severity": "error"}]
        row.tolerance = {"amount_percent": 99}
        db.flush()
        before = {column.name: getattr(row, column.name) for column in Rule.__table__.columns}

        report = proj.detect_projection_drift(db, tenant_id=env.tenant_id, version_id=version.id)
        assert report.ok is False
        assert proj.DRIFT_FIELD in report.kinds
        drifting = {column for entry in report.entries for column in entry.columns}
        assert {"rule_text", "check_category", "defects", "tolerance"} <= drifting

        # **只报告**：调用后逐列字节相等
        db.flush()
        for column, value in before.items():
            assert getattr(row, column) == value, column
        db.rollback()


def test_detect_projection_drift_reports_missing_and_orphan(env: SimpleNamespace) -> None:
    with session_for(env.tenant_id) as db:
        rule_set = db.get(RuleSet, env.rule_set_id)
        version = bind_version(db, rule_set, entries=[(compare_ast(), True)])
        db.commit()
        # 还没投影 ⇒ missing_rule
        report = proj.detect_projection_drift(
            db, tenant_id=env.tenant_id, version_id=version.id
        )
        assert report.kinds == (proj.DRIFT_MISSING_RULE,)

        proj.project_version(db, tenant_id=env.tenant_id, version_id=version.id)
        db.flush()
        # 版本成员没了、行还挂着本版本标记 ⇒ orphan_rule
        from app.models.rule_lifecycle import RuleSetVersionItem

        item = db.execute(
            select(RuleSetVersionItem).where(
                RuleSetVersionItem.rule_set_version_id == version.id
            )
        ).scalars().one()
        db.delete(item)
        db.flush()
        orphan = proj.detect_projection_drift(
            db, tenant_id=env.tenant_id, version_id=version.id
        )
        assert proj.DRIFT_ORPHAN in orphan.kinds

        # 版本不存在 ⇒ 只报告，不抛
        absent = proj.detect_projection_drift(
            db, tenant_id=env.tenant_id, version_id=uuid.uuid4()
        )
        assert absent.kinds == (proj.DRIFT_VERSION_MISSING,)
        db.rollback()


# ============================================================================
# ④ 依赖方向守卫（**有牙齿**：可对任意源码路径运行）
# ============================================================================


#: ``rule_projection`` 不得出现的反向写入口（引用即违规）。
PROJECTION_FORBIDDEN_REFERENCES = (
    "update_rule",
    "delete_rule",
    "rule_service",
    "commit",
)

#: 这些模块必须与 ``app.models.rule`` 保持零依赖（编译器/本体层不认 live 表）。
LIVE_TABLE_FREE_MODULES = (
    "rule_compiler.py",
    "rule_compiler_stages.py",
    "rule_compiler_prompts.py",
    "ontology_resolver.py",
)


def projection_dependency_violations(path: Path) -> list[str]:
    """扫描一个源码文件，返回违规清单（空 = 通过）。

    **刻意做成"接收路径"的函数**：取证时可以把 ``rule_projection.py`` 复制到 ``/tmp``、
    注入一行 ``from . import rule_service``，同一个函数必须报违规 —— 守卫有牙齿的证明。
    """

    source = Path(path).read_text(encoding="utf-8")
    tree = py_ast.parse(source)
    violations: list[str] = []
    for node in py_ast.walk(tree):
        if isinstance(node, py_ast.Import):
            for alias in node.names:
                if alias.name.endswith("rule_service"):
                    violations.append(f"import {alias.name}")
        elif isinstance(node, py_ast.ImportFrom):
            module = node.module or ""
            if module.endswith("rule_service"):
                violations.append(f"from {module} import ...")
            for alias in node.names:
                # ``from . import rule_service``（相对导入的模块名在 alias 上）
                if alias.name in ("update_rule", "delete_rule"):
                    violations.append(f"from {module} import {alias.name}")
                elif alias.name == "rule_service":
                    violations.append(f"from {module} import rule_service")
        elif isinstance(node, py_ast.Attribute) and node.attr in ("update_rule", "delete_rule"):
            violations.append(f".{node.attr}")
        elif isinstance(node, py_ast.Name) and node.id == "rule_service":
            violations.append("name rule_service")
        elif isinstance(node, py_ast.Attribute) and node.attr == "commit":
            violations.append(".commit")
    return sorted(set(violations))


def live_table_dependency_violations(path: Path) -> list[str]:
    """扫描一个源码文件，返回对 ``app.models.rule``（live ``rules`` 表）的 import。"""

    tree = py_ast.parse(Path(path).read_text(encoding="utf-8"))
    violations: list[str] = []
    for node in py_ast.walk(tree):
        if isinstance(node, py_ast.ImportFrom):
            module = node.module or ""
            if module in ("..models.rule", ".models.rule", "app.models.rule"):
                violations.append(f"from {module} import ...")
            elif module.endswith("models") or module.endswith("models.rule"):
                for alias in node.names:
                    if alias.name == "Rule":
                        violations.append(f"from {module} import Rule")
        elif isinstance(node, py_ast.Import):
            for alias in node.names:
                if alias.name.endswith("models.rule"):
                    violations.append(f"import {alias.name}")
    return sorted(set(violations))


def test_projection_module_has_no_reverse_write_path() -> None:
    """不变量⑧的**依赖方向**守卫：投影侧不存在"从 live 表反向改事实"的代码路径。"""

    violations = projection_dependency_violations(SERVICES_DIR / "rule_projection.py")
    assert violations == [], violations


def test_dependency_guard_has_teeth_on_an_injected_copy(tmp_path: Path) -> None:
    """守卫有牙齿：在副本里注入 ``from . import rule_service`` ⇒ 必须报违规。"""

    source = (SERVICES_DIR / "rule_projection.py").read_text(encoding="utf-8")
    assert projection_dependency_violations(SERVICES_DIR / "rule_projection.py") == []
    dirty = tmp_path / "rule_projection_dirty.py"
    dirty.write_text("from . import rule_service\n" + source, encoding="utf-8")
    hits = projection_dependency_violations(dirty)
    assert hits, "注入反向依赖后守卫必须报违规"
    assert any("rule_service" in item for item in hits)


def test_compiler_and_ontology_layers_stay_free_of_the_live_rule_table() -> None:
    """``rule_compiler*.py`` / ``ontology_resolver.py`` 不得 import ``app.models.rule``。"""

    for name in LIVE_TABLE_FREE_MODULES:
        violations = live_table_dependency_violations(SERVICES_DIR / name)
        assert violations == [], f"{name}: {violations}"
