# -*- coding: utf-8 -*-
"""E1.1 生命周期测试的共享底座：schema 夹具、World 与建行 helper。

Task E1.1 的测试分两个文件（对应计划 §8 / 提交 C1+C2 与 C3）：

- ``tests/test_rule_lifecycle_models.py``：模型 / 租户 / 复合外键 / ORM 守卫 /
  思维链策略 / 哈希 / 指纹 / reopen 计划器；
- ``tests/test_rule_lifecycle_migration.py``：迁移幂等、结构快照等价、触发器边界、
  维护逃生口、约束强制。

本文件名不符合 ``pytest.ini`` 的 ``python_files``，因此不会被 pytest 收集
（与 ``tests/refactor_metrics_world.py`` 同一模式）；两个测试文件直接
``from rule_lifecycle_world import ...`` 复用同一套建 schema 逻辑，故都可单独运行。

**夹具策略**：``world`` 是 module 级夹具（一次 DROP SCHEMA + ``init_db()``，把几十秒的
建表/迁移开销摊薄）。因此本模块**不使用** conftest 的 ``two_tenants``/``migrated_db``
（它们会 DROP SCHEMA，与 module 级夹具冲突）；跨租户用例直接用 ``world.tenant_a/tenant_b``，
每个用例自建独立规则集，互不影响。
"""

from __future__ import annotations

import hashlib
import os
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

import pytest
from sqlalchemy import select, text

_TEST_DIR = os.path.dirname(os.path.abspath(__file__))
_BACKEND_DIR = os.path.normpath(os.path.join(_TEST_DIR, "..", "backend"))
for _candidate in (_TEST_DIR, _BACKEND_DIR):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于任何 app.* 导入——独立脚本入口若只导出了 PG_PASSWORD 而没有
# DATABASE_URL，Settings 会回落到 backend/.env 的 PG_DB（本地开发库），随后的
# DROP SCHEMA 会直接抹掉开发数据（真实事故）。
from db_safety import bind_test_database, require_test_database  # noqa: E402

bind_test_database()

from app.database import SessionLocal, bind_tenant, engine, init_db  # noqa: E402
from app.models import (  # noqa: E402
    CandidateRuleRevision,
    FindingResolution,
    RuleCompilationRun,
    RuleCompilationStage,
    RuleFinding,
    RuleGroupRevision,
    RuleGroupRevisionItem,
    RuleIdentity,
    RuleRevision,
    RuleSet,
    RuleSetVersion,
    RuleSetVersionItem,
    RuleSourceArtifact,
    Tenant,
)
from app.models import rule_lifecycle_guards as guards  # noqa: E402
from app.services.rule_lifecycle_hash import hash_canonical_ast  # noqa: E402


@dataclass(frozen=True)
class World:
    tenant_a: uuid.UUID
    tenant_b: uuid.UUID
    rule_set_a: uuid.UUID
    rule_set_b: uuid.UUID


@pytest.fixture(scope="module")
def world() -> World:
    """本模块独占 *_test 库：重建 schema 一次并准备两租户 + 各一个规则集。"""

    require_test_database(engine)  # 库名不以 _test 结尾一律拒绝重建（数据事故防护）
    engine.dispose()
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()
    init_db()

    with SessionLocal() as db:
        tenant_a = Tenant(name="生命周期租户 A", status="active")
        tenant_b = Tenant(name="生命周期租户 B", status="active")
        db.add_all([tenant_a, tenant_b])
        db.flush()

        rule_set_a = RuleSet(tenant_id=tenant_a.id, name=f"lifecycle-a-{uuid.uuid4().hex[:8]}")
        rule_set_b = RuleSet(tenant_id=tenant_b.id, name=f"lifecycle-b-{uuid.uuid4().hex[:8]}")
        db.add_all([rule_set_a, rule_set_b])
        db.commit()
        return World(
            tenant_a=tenant_a.id,
            tenant_b=tenant_b.id,
            rule_set_a=rule_set_a.id,
            rule_set_b=rule_set_b.id,
        )


@pytest.fixture(autouse=True)
def _guards_registered():
    """每个用例前后都保证 ORM 守卫在岗（有用例会临时 event.remove 验证 DB 触发器）。"""

    guards.register_rule_lifecycle_guards()
    yield
    guards.register_rule_lifecycle_guards()


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def digest(*parts: object) -> str:
    return hashlib.sha256("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()


def session_for(tenant_id: uuid.UUID | None = None):
    """新会话；给定租户时绑定租户（ORM 查询自动加租户条件）。"""

    db = SessionLocal()
    if tenant_id is not None:
        bind_tenant(db, tenant_id)
    return db


def new_rule_set(db, tenant_id: uuid.UUID, *, prefix: str = "lc") -> RuleSet:
    rule_set = RuleSet(tenant_id=tenant_id, name=f"{prefix}-{uuid.uuid4().hex[:12]}")
    db.add(rule_set)
    db.flush()
    return rule_set


def sample_ast(**overrides) -> dict:
    """一份结构完整的规范化 AST（字段取 E0.2 黄金集 + E2.1 预留）。"""

    ast: dict = {
        "schema_version": "2.0",
        "statement": "发票价税合计不得超过合同金额",
        "subject": {"doc_type": "增值税发票", "field": "价税合计"},
        "object": {"doc_type": "合同", "field": "合同金额"},
        "obligation": "compare",
        "operator": "le",
        "condition": [],
        "exceptions": [],
        "quantifier": "all",
        "at_least_n": None,
        "aggregate": None,
        "currency": "CNY",
        "unit": None,
        "tolerance": {"type": "relative", "value": 0.01},
        "evidence_requirements": [],
        "intents": ["信息准确性"],
        "execution_hint": "deterministic",
        "group_id": None,
        "group_kind": None,
        "legacy_uncompiled": False,
        "atomic_id": "atomic.invoice_amount_limit",
        "source_refs": [{"block": "b1", "text_sha256": digest("block-b1")}],
        "provenance": {"origin": "test"},
    }
    ast.update(overrides)
    return ast


# ============================================================================
# 建行 helper（只 flush，不 commit；由用例决定事务边界）
# ============================================================================


def make_artifact(db, rule_set: RuleSet, *, content_hash: str | None = None, **kwargs):
    artifact = RuleSourceArtifact(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        source_type=kwargs.pop("source_type", "upload_file"),
        file_name=kwargs.pop("file_name", "规则清单.xlsx"),
        content_hash=content_hash or digest("artifact", uuid.uuid4().hex),
        **kwargs,
    )
    db.add(artifact)
    db.flush()
    return artifact


def make_run(db, rule_set: RuleSet, artifact: RuleSourceArtifact | None = None, **kwargs):
    artifact = artifact or make_artifact(db, rule_set)
    run = RuleCompilationRun(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        source_artifact_id=artifact.id,
        **kwargs,
    )
    db.add(run)
    db.flush()
    return run


def make_candidate(
    db,
    rule_set: RuleSet,
    run: RuleCompilationRun,
    *,
    candidate_no: int = 1,
    ast: dict | None = None,
    fingerprint: str | None = None,
    **kwargs,
):
    canonical_ast = ast if ast is not None else sample_ast()
    candidate = CandidateRuleRevision(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        run_id=run.id,
        candidate_no=candidate_no,
        canonical_ast=canonical_ast,
        fingerprint=fingerprint or hash_canonical_ast(canonical_ast),
        **kwargs,
    )
    db.add(candidate)
    db.flush()
    return candidate


def make_identity(db, rule_set: RuleSet, *, rule_key: str | None = None, **kwargs):
    identity = RuleIdentity(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        rule_key=rule_key or f"rule.{uuid.uuid4().hex[:12]}",
        **kwargs,
    )
    db.add(identity)
    db.flush()
    return identity


def make_revision(
    db,
    rule_set: RuleSet,
    identity: RuleIdentity,
    *,
    revision_no: int = 1,
    ast: dict | None = None,
    content_hash: str | None = None,
    **kwargs,
):
    canonical_ast = ast if ast is not None else sample_ast()
    revision = RuleRevision(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        rule_identity_id=identity.id,
        revision_no=revision_no,
        canonical_ast=canonical_ast,
        content_hash=content_hash or hash_canonical_ast(canonical_ast),
        **kwargs,
    )
    db.add(revision)
    db.flush()
    return revision


def make_group_revision(db, rule_set: RuleSet, *, group_key: str | None = None, **kwargs):
    group = RuleGroupRevision(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        group_key=group_key or f"group.{uuid.uuid4().hex[:10]}",
        **kwargs,
    )
    db.add(group)
    db.flush()
    return group


def make_group_item(
    db,
    rule_set: RuleSet,
    group_revision: RuleGroupRevision,
    rule_revision: RuleRevision,
    *,
    ordinal: int = 1,
):
    item = RuleGroupRevisionItem(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        group_revision_id=group_revision.id,
        rule_revision_id=rule_revision.id,
        ordinal=ordinal,
    )
    db.add(item)
    db.flush()
    return item


#: 目标状态 → 到达它所需的合法 UPDATE 序列（INSERT 只能是 draft，见迁移模块 INSERT 守卫）。
VERSION_STATUS_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "draft": (),
    "publishing": ("publishing",),
    "failed": ("publishing", "failed"),
    "published": ("publishing", "published"),
    "superseded": ("publishing", "published", "superseded"),
}


def make_version(db, rule_set: RuleSet, *, status: str = "draft", items=(), **kwargs):
    """建一个版本并**沿合法状态迁移**推进到 ``status``（绝不直插非 draft 状态）。

    ``items``：``(ordinal, rule_revision, group_revision, enabled)`` 元组的可迭代序列；
    成员必须在版本仍是 draft/publishing 时插入（INSERT 守卫会拒绝给已发布版本补插成员），
    因此这里先插成员、再走发布两步法。
    """

    if status not in VERSION_STATUS_TRANSITIONS:
        raise ValueError(f"未知版本状态: {status!r}")
    version_no = kwargs.pop("version_no", 1)
    content_hash = kwargs.pop("content_hash", digest("version", uuid.uuid4().hex))
    published_at = kwargs.pop("published_at", None)
    superseded_at = kwargs.pop("superseded_at", None)

    version = RuleSetVersion(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        version_no=version_no,
        content_hash=content_hash,
        status="draft",
        **kwargs,
    )
    db.add(version)
    db.flush()

    for entry in items:
        ordinal, rule_revision, group_revision, enabled = entry
        make_version_item(
            db,
            rule_set,
            version,
            ordinal=ordinal,
            rule_revision=rule_revision,
            group_revision=group_revision,
            enabled=enabled,
        )

    for step in VERSION_STATUS_TRANSITIONS[status]:
        version.status = step
        if step == "published":
            version.published_at = published_at if published_at is not None else utcnow()
        elif step == "superseded":
            version.superseded_at = superseded_at if superseded_at is not None else utcnow()
        db.flush()
    return version


def make_version_item(
    db,
    rule_set: RuleSet,
    version: RuleSetVersion,
    *,
    ordinal: int = 1,
    rule_revision: RuleRevision | None = None,
    group_revision: RuleGroupRevision | None = None,
    enabled: bool = True,
    rule_revision_id: uuid.UUID | None = None,
    rule_group_revision_id: uuid.UUID | None = None,
):
    item = RuleSetVersionItem(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        rule_set_version_id=version.id,
        rule_revision_id=rule_revision.id if rule_revision is not None else rule_revision_id,
        rule_group_revision_id=(
            group_revision.id if group_revision is not None else rule_group_revision_id
        ),
        ordinal=ordinal,
        enabled=enabled,
    )
    db.add(item)
    db.flush()
    return item


def make_finding(db, rule_set: RuleSet, run: RuleCompilationRun, **kwargs):
    fingerprint = kwargs.pop("fingerprint", None) or digest("finding", uuid.uuid4().hex)
    finding = RuleFinding(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        run_id=run.id,
        first_seen_run_id=kwargs.pop("first_seen_run_id", run.id),
        type=kwargs.pop("finding_type", "conflict"),
        reason_code=kwargs.pop("reason_code", "boundary_overlap"),
        target_kind=kwargs.pop("target_kind", "candidate"),
        target_ref=kwargs.pop("target_ref", digest("target", uuid.uuid4().hex)[:32]),
        fingerprint=fingerprint,
        **kwargs,
    )
    db.add(finding)
    db.flush()
    return finding


def make_resolution(db, rule_set: RuleSet, finding: RuleFinding, **kwargs):
    resolution = FindingResolution(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        finding_id=finding.id,
        action=kwargs.pop("action", "manual_ast_patch"),
        resolver_type=kwargs.pop("resolver_type", "llm"),
        **kwargs,
    )
    db.add(resolution)
    db.flush()
    return resolution


def make_stage(
    db,
    rule_set: RuleSet,
    run: RuleCompilationRun,
    *,
    stage: str = "parser",
    attempt: int = 1,
    status: str = "ok",
    candidate_id: uuid.UUID | None = None,
    **kwargs,
):
    """E2.3：一条阶段记录（追加型；``candidate_id=None`` 表示批级行）。"""

    row = RuleCompilationStage(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set.id,
        run_id=run.id,
        candidate_id=candidate_id,
        stage=stage,
        attempt=attempt,
        status=status,
        input_digest=kwargs.pop("input_digest", digest("stage-input", uuid.uuid4().hex)),
        **kwargs,
    )
    db.add(row)
    db.flush()
    return row


def make_full_lifecycle_graph(db, rule_set: RuleSet) -> dict[str, uuid.UUID]:
    """把 12 张表全部填一行（含已发布版本），返回 ``表名 -> 行 id``。"""

    artifact = make_artifact(db, rule_set)
    run = make_run(db, rule_set, artifact)
    candidate = make_candidate(db, rule_set, run)
    stage = make_stage(db, rule_set, run)
    finding = make_finding(db, rule_set, run, candidate_id=candidate.id)
    resolution = make_resolution(db, rule_set, finding)
    identity = make_identity(db, rule_set)
    revision = make_revision(db, rule_set, identity, created_from_candidate_id=candidate.id)
    group = make_group_revision(db, rule_set, logic="all")
    group_item = make_group_item(db, rule_set, group, revision)
    version = make_version(
        db,
        rule_set,
        version_no=1,
        status="published",
        items=[(1, revision, None, True)],
    )
    version_item = db.execute(
        select(RuleSetVersionItem).where(
            RuleSetVersionItem.rule_set_version_id == version.id
        )
    ).scalars().one()
    return {
        "rule_source_artifacts": artifact.id,
        "rule_compilation_runs": run.id,
        "rule_compilation_stages": stage.id,
        "candidate_rule_revisions": candidate.id,
        "rule_findings": finding.id,
        "finding_resolutions": resolution.id,
        "rule_identities": identity.id,
        "rule_revisions": revision.id,
        "rule_group_revisions": group.id,
        "rule_group_revision_items": group_item.id,
        "rule_set_versions": version.id,
        "rule_set_version_items": version_item.id,
    }
