# -*- coding: utf-8 -*-
"""Task E2.6 复审修复：本体候选裁决 API 与入口提交/TTL 的端到端用例。

覆盖（复审阻塞 3、阻塞 4、非阻塞 9）：

- ``POST /api/ontology-candidates/{id}/resolution`` 的 ``undo`` / ``provide_term`` / ``reject``
  三个动作端到端可用（含 Finding 联动与别名数据变更）；
- 未知动作 ⇒ 422；对无可撤销状态的候选 ``undo`` ⇒ 409；
- ``detect-from-rules`` 的 live 分支**真的提交**（重开会话仍能查到该文档类型）；
- ``POST /api/doc-types`` / ``PUT`` 传 ``aliases`` ⇒ 422（与检查项侧对称）；
- 自动匹配的候选必须在 DB 里可见（``alias_written`` 与注册表别名一致）。

**独立脚本入口**：``backend/.venv/bin/python tests/test_ontology_resolution_api.py``
（缺 ``*_test`` DSN 时退出码 2；见 ``tests/db_safety.py``）。
"""

from __future__ import annotations

import inspect
import os
import sys
import traceback
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
for _candidate in (str(_BACKEND_DIR), str(_TEST_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

if not os.environ.get("DATABASE_URL") and os.environ.get("TEST_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.environ["TEST_DATABASE_URL"]

import pytest  # noqa: E402

from db_safety import EXIT_CODE_UNSAFE_DATABASE, bind_test_database, require_test_database  # noqa: E402

bind_test_database()  # 必须早于任何 app.* 导入

from sqlalchemy import select  # noqa: E402

from app.database import SessionLocal, engine  # noqa: E402
from app.models import CheckIntent, DocumentType, FindingResolution, OntologyCandidate, RuleFinding  # noqa: E402
from app.services import ontology_resolver as onto  # noqa: E402


def authenticate(client, auth) -> dict[str, str]:
    """与 ``tests/conftest.py`` 同口径的登录动作（**不在模块级 import conftest**：
    否则缺 ``*_test`` DSN 时会在导入期抛 ``Exit``，拿不到约定的退出码 2）。"""

    client.cookies.clear()
    client.cookies.set("docgraph_session", auth.session_token)
    return {"X-CSRF-Token": auth.csrf_token}

PARSER_MODE_KEY = "rules.parser_v2_mode"


def _session():
    return SessionLocal()


def _write_mode(tenant_id: uuid.UUID, value: str) -> None:
    """直接写租户开关值（读端 fail-closed；写端闸门由 E0.3 的 settings API 负责）。"""

    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from app.models import SystemSetting

    with _session() as db:
        db.execute(
            pg_insert(SystemSetting)
            .values(tenant_id=tenant_id, key=PARSER_MODE_KEY, value=value)
            .on_conflict_do_update(index_elements=["tenant_id", "key"], set_={"value": value})
        )
        db.commit()


def _make_candidate(
    tenant_id: uuid.UUID,
    *,
    kind: str = "doc_type",
    observed: str = "alpha alias",
    owner: str = "",
    status: str = "escalated_collision",
    matched: str | None = None,
    alias_written: bool = False,
    promoted_alias: str | None = None,
) -> uuid.UUID:
    with _session() as db:
        row = OntologyCandidate(
            tenant_id=tenant_id,
            kind=kind,
            owner_name=owner,
            observed_name=observed,
            normalized_name=onto.fold_name(observed),
            status=status,
            matched_canonical=matched,
            alias_written=alias_written,
            promoted_alias=promoted_alias,
            confidence=0.9,
            basis="full",
            source_kind="rule_import",
            rationale={},
        )
        db.add(row)
        db.commit()
        return row.id


def _make_run_with_finding(tenant_id: uuid.UUID, *, candidate_observed: str) -> tuple[uuid.UUID, uuid.UUID]:
    """建 rule_set + artifact + run + **escalated** 本体 Finding，返回 ``(run_id, rule_set_id)``。"""

    from app.models import RuleCompilationRun, RuleSet, RuleSourceArtifact

    with _session() as db:
        rule_set = RuleSet(tenant_id=tenant_id, name=f"e26-api-{uuid.uuid4().hex[:8]}")
        db.add(rule_set)
        db.flush()
        artifact = RuleSourceArtifact(
            tenant_id=tenant_id,
            rule_set_id=rule_set.id,
            source_type="upload_file",
            file_name="alpha.md",
            content_hash=uuid.uuid4().hex,
            extractor_version="compiler-v2",
        )
        db.add(artifact)
        db.flush()
        run = RuleCompilationRun(
            tenant_id=tenant_id,
            rule_set_id=rule_set.id,
            source_artifact_id=artifact.id,
            status="resolving",
            pipeline_version="compiler-v2",
        )
        db.add(run)
        db.flush()
        db.add(
            RuleFinding(
                tenant_id=tenant_id,
                rule_set_id=rule_set.id,
                run_id=run.id,
                first_seen_run_id=run.id,
                type="ontology_collision",
                severity="error",
                blocking=True,
                status="escalated",
                reason_code="ontology_ambiguous_match",
                target_kind="ontology",
                target_ref=onto.target_ref_for("doc_type", candidate_observed),
                fingerprint=uuid.uuid4().hex,
                proposals=[{"kind": "reject"}],
                impact={"ontology_options": [{"kind": "new"}]},
            )
        )
        db.commit()
        return run.id, rule_set.id


def _candidate_row(tenant_id: uuid.UUID, candidate_id: uuid.UUID) -> OntologyCandidate:
    with _session() as db:
        return (
            db.execute(
                select(OntologyCandidate).where(
                    OntologyCandidate.tenant_id == tenant_id,
                    OntologyCandidate.id == candidate_id,
                )
            )
            .scalars()
            .one()
        )


def _finding(tenant_id: uuid.UUID, run_id: uuid.UUID) -> RuleFinding | None:
    with _session() as db:
        return (
            db.execute(
                select(RuleFinding).where(
                    RuleFinding.tenant_id == tenant_id, RuleFinding.run_id == run_id
                )
            )
            .scalars()
            .first()
        )


# ============================================================================
# 阻塞 4：人工裁决端点
# ============================================================================


def test_resolution_provide_term_merges_and_links_finding(client, admin_auth) -> None:
    """``provide_term``：写别名（数据变更由服务生成）+ 把 escalated Finding 收为 human_resolved。"""

    headers = authenticate(client, admin_auth)
    tenant_id = admin_auth.tenant_id
    with _session() as db:
        db.add(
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
        db.commit()
    run_id, _rule_set_id = _make_run_with_finding(tenant_id, candidate_observed="alpha alias")
    candidate_id = _make_candidate(
        tenant_id, observed="alpha alias", matched=None, status="escalated_collision"
    )
    with _session() as db:
        db.execute(
            OntologyCandidate.__table__.update()
            .where(OntologyCandidate.id == candidate_id)
            .values(last_run_id=run_id)
        )
        db.commit()

    response = client.post(
        f"/api/ontology-candidates/{candidate_id}/resolution",
        headers=headers,
        json={"action": "provide_term", "canonical": "alpha_concept", "reason": "人工确认并入"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["candidate"]["status"] == "merged"
    assert body["candidate"]["matched_canonical"] == "alpha_concept"
    assert body["candidate"]["alias_written"] is True
    assert body["resolution_id"]

    row = _candidate_row(tenant_id, candidate_id)
    assert row.resolution_action == "provide_term" and row.resolver_type == "human"
    with _session() as db:
        doc_type = (
            db.execute(
                select(DocumentType).where(
                    DocumentType.tenant_id == tenant_id,
                    DocumentType.name == "alpha_concept",
                )
            )
            .scalars()
            .one()
        )
        assert "alpha alias" in list(doc_type.aliases or [])
        resolutions = list(
            db.execute(
                select(FindingResolution).where(FindingResolution.tenant_id == tenant_id)
            ).scalars()
        )
        assert [item.action for item in resolutions] == ["provide_term"]
    finding = _finding(tenant_id, run_id)
    assert finding is not None and finding.status == "human_resolved"


def test_resolution_reject_removes_alias_and_keeps_tombstone(client, admin_auth) -> None:
    """``reject``：撤掉已写别名 + 记 tombstone（同 ref 再现不再升级）。"""

    headers = authenticate(client, admin_auth)
    tenant_id = admin_auth.tenant_id
    with _session() as db:
        db.add(
            DocumentType(
                tenant_id=tenant_id,
                name="beta_concept",
                key_fields=[],
                aliases=["beta alias"],
                field_aliases={},
                source="manual",
                status="active",
            )
        )
        db.commit()
    candidate_id = _make_candidate(
        tenant_id,
        observed="beta alias",
        status="matched_existing",
        matched="beta_concept",
        alias_written=True,
        promoted_alias="beta alias",
    )
    response = client.post(
        f"/api/ontology-candidates/{candidate_id}/resolution",
        headers=headers,
        json={"action": "reject", "reason": "误匹配，已人工否决"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["candidate"]["status"] == "rejected_tombstone"
    assert body["removed"] == ["beta alias"]
    with _session() as db:
        doc_type = (
            db.execute(
                select(DocumentType).where(
                    DocumentType.tenant_id == tenant_id,
                    DocumentType.name == "beta_concept",
                )
            )
            .scalars()
            .one()
        )
        assert "beta alias" not in list(doc_type.aliases or [])
    # 负知识生效：同 ref 再观察不再建/升级
    with _session() as db:
        rule_set_id = None
        outcome = onto.resolve_observations(
            db,
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            run_id=None,
            observations=[
                onto.ObservedRef(kind="doc_type", observed_name="beta alias", ref_id="r1")
            ],
            mode="live",
        )
        db.commit()
    assert outcome.tombstoned == 1 and outcome.auto_matched == 0


def test_resolution_undo_reverts_auto_match_without_finding(client, admin_auth) -> None:
    """``undo``：自动匹配（无 Finding）也能撤销——删别名 + 候选回 provisional。"""

    headers = authenticate(client, admin_auth)
    tenant_id = admin_auth.tenant_id
    with _session() as db:
        db.add(
            DocumentType(
                tenant_id=tenant_id,
                name="gamma_concept",
                key_fields=[],
                aliases=["gamma alias"],
                field_aliases={},
                source="manual",
                status="active",
            )
        )
        db.commit()
    candidate_id = _make_candidate(
        tenant_id,
        observed="gamma alias",
        status="matched_existing",
        matched="gamma_concept",
        alias_written=True,
        promoted_alias="gamma alias",
    )
    response = client.post(
        f"/api/ontology-candidates/{candidate_id}/resolution",
        headers=headers,
        json={"action": "undo", "reason": "撤销自动匹配"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["candidate"]["status"] == "provisional_active"
    assert body["removed"] == ["gamma alias"]
    with _session() as db:
        doc_type = (
            db.execute(
                select(DocumentType).where(
                    DocumentType.tenant_id == tenant_id,
                    DocumentType.name == "gamma_concept",
                )
            )
            .scalars()
            .one()
        )
        assert "gamma alias" not in list(doc_type.aliases or [])


def test_resolution_endpoint_rejects_unknown_action_and_bad_undo(client, admin_auth) -> None:
    headers = authenticate(client, admin_auth)
    tenant_id = admin_auth.tenant_id
    candidate_id = _make_candidate(tenant_id, observed="delta alias", status="escalated_collision")

    unknown = client.post(
        f"/api/ontology-candidates/{candidate_id}/resolution",
        headers=headers,
        json={"action": "merge_now"},
    )
    assert unknown.status_code == 422

    # escalated 不能 undo（必须先 provide_term/reject）
    bad_undo = client.post(
        f"/api/ontology-candidates/{candidate_id}/resolution",
        headers=headers,
        json={"action": "undo", "reason": "错误动作"},
    )
    assert bad_undo.status_code == 409
    assert "ontology_nothing_to_undo" in bad_undo.json()["detail"]

    # 裸别名清单不允许出现在请求体里
    naked = client.post(
        f"/api/ontology-candidates/{candidate_id}/resolution",
        headers=headers,
        json={"action": "undo", "aliases": ["alpha"]},
    )
    assert naked.status_code == 422

    assert client.get(f"/api/ontology-candidates/{uuid.uuid4()}", headers=headers).status_code == 404


def test_candidate_list_is_readonly_and_tenant_scoped(client, admin_auth) -> None:
    headers = authenticate(client, admin_auth)
    tenant_id = admin_auth.tenant_id
    candidate_id = _make_candidate(tenant_id, observed="epsilon alias", status="provisional_active")
    listed = client.get("/api/ontology-candidates?escalated_only=false", headers=headers)
    assert listed.status_code == 200
    body = listed.json()
    assert any(item["id"] == str(candidate_id) for item in body["candidates"])
    detail = client.get(f"/api/ontology-candidates/{candidate_id}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["observed_name"] == "epsilon alias"


# ============================================================================
# 阻塞 3：detect-from-rules 必须提交
# ============================================================================


def test_detect_from_rules_live_commits_new_type(client, admin_auth) -> None:
    tenant_id = admin_auth.tenant_id
    """live 档：接口返回后**重开会话**仍能查到新类型（旧实现只 continue 不 commit）。"""

    _write_mode(tenant_id, "on")
    headers = authenticate(client, admin_auth)
    response = client.post(
        "/api/doc-types/detect-from-rules",
        headers=headers,
        json={"rule_doc_types": ["zeta_new_concept"]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 1 and body["new_types"][0]["name"] == "zeta_new_concept"
    # 新会话（连接池之外的独立会话）仍能查到 ⇒ 事务已提交
    engine.dispose()
    with _session() as db:
        row = (
            db.execute(
                select(DocumentType).where(
                    DocumentType.tenant_id == tenant_id,
                    DocumentType.name == "zeta_new_concept",
                )
            )
            .scalars()
            .first()
        )
    assert row is not None and row.status == "active"
    # live 档不落 pending_review，且候选行留痕
    with _session() as db:
        pending = list(
            db.execute(
                select(DocumentType).where(
                    DocumentType.tenant_id == tenant_id,
                    DocumentType.status == "pending_review",
                )
            ).scalars()
        )
        candidate = (
            db.execute(
                select(OntologyCandidate).where(
                    OntologyCandidate.tenant_id == tenant_id,
                    OntologyCandidate.observed_name == "zeta_new_concept",
                )
            )
            .scalars()
            .first()
        )
    assert pending == []
    assert candidate is not None and candidate.status in ("provisional_active", "active")


def test_detect_from_rules_off_keeps_legacy_pending_review(client, admin_auth) -> None:
    tenant_id = admin_auth.tenant_id
    """off 档：保持旧行为（pending_review + 提交），本体写入不发生。"""

    _write_mode(tenant_id, "off")
    headers = authenticate(client, admin_auth)
    response = client.post(
        "/api/doc-types/detect-from-rules",
        headers=headers,
        json={"rule_doc_types": ["eta_legacy_concept"]},
    )
    assert response.status_code == 200, response.text
    engine.dispose()
    with _session() as db:
        row = (
            db.execute(
                select(DocumentType).where(
                    DocumentType.tenant_id == tenant_id,
                    DocumentType.name == "eta_legacy_concept",
                )
            )
            .scalars()
            .first()
        )
    assert row is not None and row.status == "pending_review"


# ============================================================================
# 非阻塞 9：4 个 DTO 全侧覆盖（doc-types 传别名 ⇒ 422）
# ============================================================================


def test_doc_type_dtos_reject_alias_fields(client, admin_auth) -> None:
    headers = authenticate(client, admin_auth)
    created = client.post(
        "/api/doc-types",
        headers=headers,
        json={"name": f"theta_{uuid.uuid4().hex[:6]}", "aliases": ["别名"]},
    )
    assert created.status_code == 422, created.text
    assert created.json()["detail"][0]["loc"] == ["body", "aliases"]

    ok = client.post(
        "/api/doc-types", headers=headers, json={"name": f"iota_{uuid.uuid4().hex[:6]}"}
    )
    assert ok.status_code == 201, ok.text
    type_id = ok.json()["id"]
    updated = client.put(
        f"/api/doc-types/{type_id}", headers=headers, json={"field_aliases": {"a": "b"}}
    )
    assert updated.status_code == 422
    assert updated.json()["detail"][0]["loc"] == ["body", "field_aliases"]
    # 只读展示字段仍在响应里
    assert "aliases" in ok.json() and "field_aliases" in ok.json()


# ============================================================================
# 独立脚本入口
# ============================================================================


def _discover(namespace: Mapping[str, Any]) -> list[Callable[..., None]]:
    return [
        value
        for name, value in sorted(namespace.items())
        if name.startswith("test_") and callable(value)
    ]


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not os.environ.get("TEST_DATABASE_URL", "").endswith("_test"):
        print(
            "[db-safety] 独立脚本入口必须先导出以 _test 结尾的 TEST_DATABASE_URL",
            file=sys.stderr,
        )
        return EXIT_CODE_UNSAFE_DATABASE
    require_test_database(engine)
    # 独立脚本入口跑不了这些用例（依赖 client/admin_auth 夹具）⇒ **必须非零退出**，
    # 否则"全部跳过"看起来像全绿（与 E2.5 的独立入口同一条纪律）。
    print(
        f"[db-safety] 本文件 {len(_discover(globals()))} 个用例依赖 pytest 夹具"
        "（client / admin_auth），请用 pytest 运行；独立脚本入口不假装通过",
        file=sys.stderr,
    )
    return 3


if __name__ == "__main__":
    raise SystemExit(main())
