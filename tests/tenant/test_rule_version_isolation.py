# -*- coding: utf-8 -*-
"""Task E2.7 / C5：规则版本 API 的**跨租户隔离**与权限测试（计划 §F 44–54）。

口径（与 ``ontology_candidates.py`` / ``tests/tenant/*`` 一致）：

- 所有查询带 ``tenant_id`` 过滤，**非本租户 id 一律 404**（不泄露存在性）；
- 写端点要求 ``rules.manage``（``tenant_admin``），只读端点要求 ``rules.view``
  （``tenant_admin`` / ``reviewer``）；``viewer`` 写 ⇒ 403、读 ⇒ 200；
- 发布只在本租户留下 ``rules`` / 版本行（按 ``tenant_id`` 断言行数）。

夹具用 conftest 的 ``two_tenants`` / ``admin_auth`` / ``admin_b`` / ``viewer_auth`` / ``client``
（函数级、每题重建 schema）；run / 阶段行 / 候选 / Finding 用 ``rule_lifecycle_world`` 的**建行
helper** 手工构造（不依赖其 module 级 world 夹具，避免与 conftest 的 ``DROP SCHEMA`` 冲突）。
**零网络、零真实 LLM。**

运行：``backend/.venv/bin/python -m pytest tests/tenant/test_rule_version_isolation.py -q``
"""

from __future__ import annotations

import os
import sys
import uuid
from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parents[1]
_BACKEND_DIR = _TEST_DIR.parent / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

from db_safety import (  # noqa: E402
    EXIT_CODE_UNSAFE_DATABASE,
    bind_test_database,
    require_test_database,
)

bind_test_database()

import pytest  # noqa: E402
from sqlalchemy import select, text  # noqa: E402

from app.database import engine  # noqa: E402
from app.models import (  # noqa: E402
    Rule,
    RuleCompilationRun,
    RuleFinding,
    RuleSetVersion,
    SystemSetting,
)
from app.services.rule_compiler import COMPILER_EXTRACTOR_VERSION  # noqa: E402
from app.services.rule_compiler_stages import PARSER_STAGE  # noqa: E402
from rule_lifecycle_world import (  # noqa: E402
    make_artifact,
    make_candidate,
    make_finding,
    make_run,
    make_stage,
)

PUBLISH_MODE_KEY = "rules.publish_v2_mode"
PARSER_MODE_KEY = "rules.parser_v2_mode"

#: 一份 compiler 模式零 error 的中性 AST（与 ``rule_compiler_world.RULE_SPEC`` 同形；
#: 这里自带一份，避免把 module 级 world 夹具拖进函数级重建 schema 的用例）。
LEGAL_AST: dict = {
    "schema_version": "2.0",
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
        {"need_id": "need.alpha", "object_type": "alpha_record", "field": "alpha_amount"},
        {"need_id": "need.beta", "object_type": "beta_record", "field": "beta_amount"},
    ],
    "execution_hint": "deterministic",
    "legacy_uncompiled": False,
    "atomic_id": "atomic.alpha",
    "source_refs": [{"source": "src.alpha", "block": "b1", "text_sha256": "a" * 64}],
    "provenance": {"origin": "compiler"},
}


@pytest.fixture
def world_a(migrated_db, admin_auth):
    """租户 A：一个规则集 + 一个**可发布**的手工 run（parser 阶段通过覆盖门）。"""

    from app.models import RuleSet

    rule_set = RuleSet(tenant_id=admin_auth.tenant_id, name=f"iso-a-{uuid.uuid4().hex[:8]}")
    migrated_db.add(rule_set)
    migrated_db.flush()
    artifact = make_artifact(
        migrated_db, rule_set, extractor_version=COMPILER_EXTRACTOR_VERSION
    )
    run = make_run(migrated_db, rule_set, artifact, status="resolving")
    candidate = make_candidate(
        migrated_db,
        rule_set,
        run,
        candidate_no=1,
        ast=dict(LEGAL_AST),
        status="accepted",
    )
    make_stage(
        migrated_db,
        rule_set,
        run,
        stage=PARSER_STAGE,
        status="ok",
        payload={"coverage_gate_passed": True, "run_failed": False},
    )
    finding = make_finding(
        migrated_db,
        rule_set,
        run,
        finding_type="uncertainty",
        reason_code="low_confidence_match",
        blocking=False,
        status="open",
    )
    migrated_db.commit()
    return {
        "tenant_id": admin_auth.tenant_id,
        "rule_set_id": rule_set.id,
        "run_id": run.id,
        "candidate_id": candidate.id,
        "finding_id": finding.id,
    }


@pytest.fixture
def world_b(migrated_db, admin_b):
    from app.models import RuleSet

    rule_set = RuleSet(tenant_id=admin_b.tenant_id, name=f"iso-b-{uuid.uuid4().hex[:8]}")
    migrated_db.add(rule_set)
    migrated_db.flush()
    artifact = make_artifact(
        migrated_db, rule_set, extractor_version=COMPILER_EXTRACTOR_VERSION
    )
    run = make_run(migrated_db, rule_set, artifact, status="resolving")
    candidate = make_candidate(
        migrated_db, rule_set, run, candidate_no=1, ast=dict(LEGAL_AST), status="accepted"
    )
    make_stage(
        migrated_db,
        rule_set,
        run,
        stage=PARSER_STAGE,
        status="ok",
        payload={"coverage_gate_passed": True, "run_failed": False},
    )
    migrated_db.commit()
    return {
        "tenant_id": admin_b.tenant_id,
        "rule_set_id": rule_set.id,
        "run_id": run.id,
        "candidate_id": candidate.id,
    }


def set_mode(migrated_db, tenant_id: uuid.UUID, values: dict) -> None:
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    for key, value in values.items():
        migrated_db.execute(
            pg_insert(SystemSetting)
            .values(tenant_id=tenant_id, key=key, value=value)
            .on_conflict_do_update(index_elements=["tenant_id", "key"], set_={"value": value})
        )
    migrated_db.commit()


@pytest.fixture
def publish_on(migrated_db, admin_auth):
    set_mode(migrated_db, admin_auth.tenant_id, {PUBLISH_MODE_KEY: "on"})
    return admin_auth.tenant_id


@pytest.fixture(autouse=True)
def _fake_llm_client(monkeypatch):
    """端点用例不依赖 ``.env`` 的 LLM 凭据：TX1 造模型快照用假客户端（零网络）。"""

    from app.services import rule_compiler as rc
    from rule_compiler_world import FakeLLM

    monkeypatch.setattr(rc, "_resolve_llm", lambda llm=None: llm or FakeLLM([]))
    yield


def authenticate(client, auth) -> dict[str, str]:
    """与 ``conftest.authenticate`` 同口径（**本地实现**：独立脚本入口不 import conftest，
    后者在缺 ``TEST_DATABASE_URL`` 时会 ``pytest.exit``，那是 pytest 专用出口）。"""

    client.cookies.clear()
    client.cookies.set("docgraph_session", auth.session_token)
    return {"X-CSRF-Token": auth.csrf_token}


def counts_for(tenant_id: uuid.UUID, table: str) -> int:
    from app.database import engine

    with engine.connect() as conn:
        return int(
            conn.execute(
                text(f"SELECT count(*) FROM {table} WHERE tenant_id = :t"), {"t": tenant_id}
            ).scalar_one()
        )


# ============================================================================
# 44–49：写路径
# ============================================================================


def test_compilations_are_tenant_scoped(client, migrated_db, admin_auth, admin_b, world_a, monkeypatch):
    from app.routers import rule_versions

    monkeypatch.setattr(rule_versions, "COMPILATION_RUNNER", lambda capture: None)
    set_mode(migrated_db, admin_auth.tenant_id, {PARSER_MODE_KEY: "on"})

    own = client.post(
        f"/api/rule-sets/{world_a['rule_set_id']}/compilations",
        headers=authenticate(client, admin_auth),
        json={},
    )
    assert own.status_code == 202, own.text

    cross = client.post(
        f"/api/rule-sets/{world_a['rule_set_id']}/compilations",
        headers=authenticate(client, admin_b),
        json={},
    )
    assert cross.status_code == 404


def test_get_compilation_cross_tenant_returns_404(client, admin_auth, admin_b, world_a):
    own = client.get(
        f"/api/rule-compilations/{world_a['run_id']}",
        headers=authenticate(client, admin_auth),
    )
    assert own.status_code == 200
    cross = client.get(
        f"/api/rule-compilations/{world_a['run_id']}",
        headers=authenticate(client, admin_b),
    )
    assert cross.status_code == 404


def test_get_compilation_findings_cross_tenant_returns_404(
    client, admin_auth, admin_b, world_a
):
    own = client.get(
        f"/api/rule-compilations/{world_a['run_id']}/findings",
        headers=authenticate(client, admin_auth),
    )
    assert own.status_code == 200
    cross = client.get(
        f"/api/rule-compilations/{world_a['run_id']}/findings",
        headers=authenticate(client, admin_b),
    )
    assert cross.status_code == 404


def test_resolve_finding_cross_tenant_returns_404(client, migrated_db, admin_auth, admin_b, world_a):
    cross = client.post(
        f"/api/rule-findings/{world_a['finding_id']}/resolve",
        headers=authenticate(client, admin_b),
        json={
            "action": "manual_ast_patch",
            "rationale": {"summary": "跨租户处置必须 404，不得泄露存在性"},
        },
    )
    assert cross.status_code == 404
    row = migrated_db.execute(
        select(RuleFinding).where(RuleFinding.id == world_a["finding_id"])
    ).scalars().one()
    assert row.status == "open"  # A 的 Finding 零变化


def test_revalidate_cross_tenant_returns_404(client, admin_auth, admin_b, world_a):
    cross = client.post(
        f"/api/rule-compilations/{world_a['run_id']}/revalidate",
        headers=authenticate(client, admin_b),
        json={},
    )
    assert cross.status_code == 404
    own = client.post(
        f"/api/rule-compilations/{world_a['run_id']}/revalidate",
        headers=authenticate(client, admin_auth),
        json={},
    )
    assert own.status_code == 200


def test_publish_cross_tenant_returns_404_and_no_row(
    client, migrated_db, admin_auth, admin_b, world_a, publish_on
):
    before = counts_for(admin_auth.tenant_id, "rule_set_versions")
    cross = client.post(
        f"/api/rule-compilations/{world_a['run_id']}/publish",
        headers=authenticate(client, admin_b),
        json={},
    )
    assert cross.status_code == 404
    assert counts_for(admin_auth.tenant_id, "rule_set_versions") == before
    assert counts_for(admin_b.tenant_id, "rule_set_versions") == 0


# ============================================================================
# 50–52：读路径
# ============================================================================


def test_versions_list_cross_tenant_returns_404(
    client, migrated_db, admin_auth, admin_b, world_a, publish_on
):
    published = client.post(
        f"/api/rule-compilations/{world_a['run_id']}/publish",
        headers=authenticate(client, admin_auth),
        json={},
    )
    assert published.status_code == 200, published.text
    own = client.get(
        f"/api/rule-sets/{world_a['rule_set_id']}/versions",
        headers=authenticate(client, admin_auth),
    )
    assert own.status_code == 200 and own.json()["total"] == 1
    cross = client.get(
        f"/api/rule-sets/{world_a['rule_set_id']}/versions",
        headers=authenticate(client, admin_b),
    )
    assert cross.status_code == 404
    assert (
        client.get(
            f"/api/rule-sets/{uuid.uuid4()}/versions", headers=authenticate(client, admin_b)
        ).status_code
        == 404
    )


def test_version_detail_cross_tenant_returns_404(
    client, admin_auth, admin_b, world_a, publish_on
):
    published = client.post(
        f"/api/rule-compilations/{world_a['run_id']}/publish",
        headers=authenticate(client, admin_auth),
        json={},
    )
    version_id = published.json()["version_id"]
    own = client.get(
        f"/api/rule-set-versions/{version_id}",
        headers=authenticate(client, admin_auth),
        params={"include": "items"},
    )
    assert own.status_code == 200 and len(own.json()["items"]) == 1
    cross = client.get(
        f"/api/rule-set-versions/{version_id}", headers=authenticate(client, admin_b)
    )
    assert cross.status_code == 404


def test_diff_cross_tenant_returns_404(
    client, migrated_db, admin_auth, admin_b, world_a, world_b, publish_on
):
    a = client.post(
        f"/api/rule-compilations/{world_a['run_id']}/publish",
        headers=authenticate(client, admin_auth),
        json={},
    )
    assert a.status_code == 200, a.text
    set_mode(migrated_db, admin_b.tenant_id, {PUBLISH_MODE_KEY: "on"})
    b = client.post(
        f"/api/rule-compilations/{world_b['run_id']}/publish",
        headers=authenticate(client, admin_b),
        json={},
    )
    assert b.status_code == 200, b.text
    mixed = client.get(
        f"/api/rule-set-versions/{a.json()['version_id']}/diff/{b.json()['version_id']}",
        headers=authenticate(client, admin_auth),
    )
    assert mixed.status_code == 404  # b ∈ 租户 B ⇒ 对 A 不可见
    assert (
        client.get(
            f"/api/rule-set-versions/{b.json()['version_id']}/diff/{a.json()['version_id']}",
            headers=authenticate(client, admin_b),
        ).status_code
        == 404
    )


# ============================================================================
# 53–54：权限与投影不跨租户
# ============================================================================


def test_viewer_cannot_publish_revalidate_or_resolve(
    client, migrated_db, admin_auth, viewer_auth, world_a, publish_on
):
    viewer = authenticate(client, viewer_auth)
    assert (
        client.post(
            f"/api/rule-compilations/{world_a['run_id']}/revalidate", headers=viewer, json={}
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/rule-compilations/{world_a['run_id']}/publish", headers=viewer, json={}
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/rule-findings/{world_a['finding_id']}/resolve",
            headers=viewer,
            json={"action": "manual_ast_patch", "rationale": {"summary": "viewer 不得处置"}},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/rule-sets/{world_a['rule_set_id']}/compilations", headers=viewer, json={}
        ).status_code
        == 403
    )
    # 读端点对 viewer 开放
    assert (
        client.get(
            f"/api/rule-compilations/{world_a['run_id']}", headers=viewer
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/api/rule-sets/{world_a['rule_set_id']}/versions", headers=viewer
        ).status_code
        == 200
    )


def test_publication_does_not_leak_across_tenant_projection(
    client, migrated_db, admin_auth, admin_b, world_a, world_b, publish_on
):
    published = client.post(
        f"/api/rule-compilations/{world_a['run_id']}/publish",
        headers=authenticate(client, admin_auth),
        json={},
    )
    assert published.status_code == 200, published.text
    assert counts_for(admin_auth.tenant_id, "rules") == 1
    assert counts_for(admin_auth.tenant_id, "rule_set_versions") == 1
    assert counts_for(admin_b.tenant_id, "rules") == 0
    assert counts_for(admin_b.tenant_id, "rule_set_versions") == 0
    assert counts_for(admin_b.tenant_id, "rule_revisions") == 0
    rows = migrated_db.execute(
        select(Rule).where(Rule.rule_set_id == world_a["rule_set_id"])
    ).scalars().all()
    assert len(rows) == 1 and rows[0].tenant_id == admin_auth.tenant_id


def _standalone() -> int:
    """独立脚本入口：DSN 不以 ``_test`` 结尾 ⇒ **退出码 2**。"""

    from urllib.parse import urlparse

    dsn = bind_test_database()
    database = urlparse(dsn).path.lstrip("/")
    if not database.endswith("_test"):
        sys.stderr.write(
            f"拒绝在非 _test 库上运行（当前 {database or '<空>'}）："
            "请先导出以 _test 结尾的 TEST_DATABASE_URL\n"
        )
        return EXIT_CODE_UNSAFE_DATABASE
    require_test_database(engine)  # conftest 的 migrated_db 会重建 schema：重建前再校验
    # 与 tests/conftest.py 同口径：``env_file=".env"`` 是相对路径，独立入口须在 backend/ 下跑
    os.chdir(_BACKEND_DIR)
    return int(pytest.main([__file__, "-q", *sys.argv[1:]]))


if __name__ == "__main__":  # pragma: no cover - 独立脚本入口
    raise SystemExit(_standalone())
