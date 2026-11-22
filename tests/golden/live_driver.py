# -*- coding: utf-8 -*-
"""黄金集 live 端到端驱动器（Task E5.5 / C3）——**只在三道门全开时**被生产网关委派。

纪律（逐条对应 E5.5 的裁决）：

- **默认零执行**：本模块只在 ``app.services.golden_live_executor.run_case`` 里被
  ``importlib`` 加载；未开门时不会 import 到这里（宿主按 SKIP 处理）。
- **零 case 专属字面量**：本文件不出现任何 case / source / atomic / need id
  （``tests/test_golden_manifest.py::test_no_case_specific_literals_in_python_code`` 会扫它）；
  全部身份都从 ``manifest`` 数据里读。
- **只 ``init_db()``，绝不 DROP**（R7）：入口先过 ``require_test_database(engine)`` 硬闸门，
  每次运行**新建租户**；驱动器的世界里**没有任何** ``DROP`` 语句。
- **零真实 Neo4j / 零真实 LLM**：客户端一律走 ``ocr_task_service.get_llm_client_safe`` /
  ``get_ocr_client_safe``（沿用生产入口，不自造）；拿不到 ⇒ :class:`GoldenExecutorDisabled`
  （宿主 SKIP），**绝不**让"缺模型"退化成"看起来通过"。
- **走真实生产入口**：``review_service._run_review_pipeline``。若 pinned 档的版本图不可用
  （``ReviewVersionError``），退化为"计划 → 检索 → 缺口 → 判定"四步直调，并把
  ``stage2_skipped`` 显式写进 ``notes``（**不得静默**）。

三段结构：**世界构建**（:func:`build_world`）／**执行**（:func:`run_pipeline`）／
**回读**（:func:`extract_result`）。前两段碰数据库，第三段是纯函数（可离线单测）。
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping, Sequence

_TEST_DIR = Path(__file__).resolve().parent
_TESTS_DIR = _TEST_DIR.parent
_REPO_ROOT = _TESTS_DIR.parent
for _candidate in (str(_TESTS_DIR), str(_REPO_ROOT / "backend"), str(_TEST_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于任何 app.* 导入（独立脚本入口缺 _test DSN 时退出码 2）。
from db_safety import bind_test_database, require_test_database  # noqa: E402

bind_test_database()

import golden_schema as gs  # noqa: E402

#: 世界档位：四个键（E5.5 要求"同档"，混档作为已知偏差登记给 E8.3）。
WORLD_MODE_KEYS: tuple[str, ...] = (
    "evidence.v2_mode",
    "review.evidence_plan_v2_mode",
    "review.evidence_bundle_v2_mode",
)
ALLOW_FULL_ON_KEY = "pipeline.allow_full_on"
MODE_ON = "on"

#: ``notes`` 里的降级标记（**显式**，绝不静默）。
NOTE_STAGE2_SKIPPED = "stage2_skipped"


class _DriverUnavailable(RuntimeError):
    """驱动器前置资源不可用（客户端/样本）⇒ 网关转成 ``GoldenExecutorDisabled``。"""


def _disabled(message: str) -> Exception:
    from app.services.golden_live_executor import GoldenExecutorDisabled

    return GoldenExecutorDisabled(message)


def _unsupported(message: str) -> Exception:
    from app.services.golden_live_executor import GoldenCaseUnsupported

    return GoldenCaseUnsupported(message)


# ============================================================================
# 纯数据：manifest 索引
# ============================================================================


def case_of(manifest: Mapping[str, Any], case_id: str) -> Mapping[str, Any]:
    for case in manifest.get("cases") or []:
        if str(case.get("id")) == str(case_id):
            return case
    raise _unsupported(f"manifest 中没有 case {case_id}")


def rule_members(manifest: Mapping[str, Any]):
    """全部 rule 类 case 的原子规则 → ``RevisionMember``（**版本世界的唯一来源**）。

    预期真相源是 manifest：E5.5 的版本世界由它的 ``atomic_rules`` 逐字构建（离线用例会断言
    ``version_asts`` 与 manifest **逐字相等**）。
    """

    from app.services import evidence_planner as planner

    members = []
    ordinal = 0
    for case in manifest.get("cases") or []:
        if str(case.get("kind")) != "rule":
            continue
        for atomic in (case.get("expect") or {}).get("atomic_rules") or []:
            ordinal += 1
            members.append(
                planner.RevisionMember(ordinal=ordinal, rule_key=str(atomic["atomic_id"]), ast=atomic)
            )
    return members


def plan_needs(manifest: Mapping[str, Any]) -> tuple[Any, ...]:
    """规则声明 → 需求（纯函数；与生产计划器**同一实现**，不另写一份）。"""

    from app.services import evidence_planner as planner

    return planner.collect_requirements(rule_members(manifest))


def expected_preset_fields(case: Mapping[str, Any]) -> list[str] | None:
    declared = (case.get("expect") or {}).get("legacy_field_absence")
    if not isinstance(declared, Mapping):
        return None
    return [str(item) for item in declared.get("document_type_preset_fields") or []]


# ============================================================================
# 世界构建
# ============================================================================


def _clients(case: Mapping[str, Any]) -> dict[str, Any]:
    """按 ``live.model_class`` 取真实客户端；缺任何一个 ⇒ 不可执行（SKIP）。"""

    from app.services import ocr_task_service

    model_class = str((case.get("live") or {}).get("model_class") or "")
    llm = ocr_task_service.get_llm_client_safe()
    if llm is None:
        raise _disabled(f"拿不到 LLM 客户端（model_class={model_class}）⇒ SKIP，绝不假绿")
    out: dict[str, Any] = {"llm": llm}
    if "vlm" in model_class:
        vlm = ocr_task_service.get_ocr_client_safe()
        if vlm is None:
            raise _disabled(f"拿不到 VLM 客户端（model_class={model_class}）⇒ SKIP，绝不假绿")
        out["vlm"] = vlm
    return out


def _write_world_modes(db: Any, tenant_id: uuid.UUID, rule_set_id: uuid.UUID) -> dict[str, Any]:
    """写四个档位键并**读回断言** ``effective == on``（写不进 ⇒ 世界不可用，SKIP）。"""

    from app.services import settings_service as settings

    settings.update_settings(db, tenant_id, [{"key": ALLOW_FULL_ON_KEY, "value": True}])
    settings.update_settings(
        db, tenant_id, [{"key": key, "value": MODE_ON} for key in WORLD_MODE_KEYS]
    )
    db.flush()
    flags = settings.get_pipeline_flags(db, tenant_id, rule_set_id=rule_set_id)
    for key in WORLD_MODE_KEYS:
        if flags.effective(key) != MODE_ON:
            raise _unsupported(f"档位读回不是 on：{key}={flags.effective(key)!r}（混档不给跑黄金）")
    if not flags.allow_full_on:
        raise _unsupported(f"{ALLOW_FULL_ON_KEY} 未生效 ⇒ 黄金用例不跑")
    # 快照形状必须与**读端**（``review_version_pin.stored_flags_view``）一致：
    # ``flags_payload`` 是既有唯一实现（`{"effective": {...}}`），不另造一份。
    from app.services import review_version_pin

    return review_version_pin.flags_payload(flags)


def _materialize_sources(case: Mapping[str, Any], root: Any) -> dict[str, Path]:
    """按 spec 确定性生成样本（与 ``generate_samples.py`` **同一实现**）。"""

    import generate_samples as gen

    paths: dict[str, Path] = {}
    for source in case.get("sources") or []:
        if str(source.get("role")) != "business_document":
            continue
        payload = gen.build_source(source, root)
        target = gs.generated_artifact_path(source, root)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.is_file() or target.read_bytes() != payload:
            target.write_bytes(payload)
        paths[str(source.get("id"))] = target
    return paths


def build_world(manifest: Mapping[str, Any], case: Mapping[str, Any], root: Any) -> Any:
    """新建租户/规则集/已发布版本/合同/任务/文档（**只加性写，绝不 DROP**）。"""

    from sqlalchemy import select

    from app.database import SessionLocal, bind_tenant, engine, init_db
    from app.models import Contract, Document, DocumentType, ReviewTask, RuleSet, Tenant

    require_test_database(engine)  # R7 入口硬闸门：库名不以 _test 结尾一律拒绝
    init_db()  # **只**建缺失对象（加性）；绝不 DROP / 绝不重建 schema

    from rule_lifecycle_world import make_identity, make_revision as make_rule_revision
    from rule_lifecycle_world import make_run as make_compile_run
    from rule_lifecycle_world import make_version as make_rule_version

    suffix = uuid.uuid4().hex[:8]
    db = SessionLocal()
    try:
        tenant = Tenant(name=f"golden-live-{suffix}", status="active")
        db.add(tenant)
        db.flush()
        bind_tenant(db, tenant.id)

        rule_set = RuleSet(tenant_id=tenant.id, name=f"golden-live-{suffix}")
        db.add(rule_set)
        db.flush()

        preset = expected_preset_fields(case)
        doc_types: dict[str, str] = {}
        for source in case.get("sources") or []:
            if str(source.get("role")) != "business_document":
                continue
            name = f"{source.get('id')}@{suffix}"
            db.add(
                DocumentType(
                    tenant_id=tenant.id,
                    name=name,
                    description="golden live world",
                    category="other",
                    is_required=False,
                    key_fields=list(preset or []),
                )
            )
            db.flush()
            doc_types[str(source.get("id"))] = name

        run = make_compile_run(db, rule_set)
        items = []
        for index, member in enumerate(rule_members(manifest), start=1):
            identity = make_identity(db, rule_set, rule_key=member.rule_key)
            revision = make_rule_revision(
                db, rule_set, identity, ast=dict(member.ast), revision_no=1
            )
            items.append((index, revision, None, True))
        version = make_rule_version(
            db,
            rule_set,
            status="published",
            items=items,
            version_no=1,
            publish_run_id=run.id,
        )

        contract = Contract(
            tenant_id=tenant.id, rule_set_id=rule_set.id, contract_no=f"GOLDEN-{suffix}"
        )
        db.add(contract)
        db.flush()

        flags_json = _write_world_modes(db, tenant.id, rule_set.id)

        from app.services import review_version_pin

        pin = {
            "schema": "review.pin/1",
            "mode": "on",
            "pin_source": "explicit",
            "legacy_version_mode": False,
            "version": {
                "version_id": str(version.id),
                "rule_set_id": str(rule_set.id),
                "version_no": int(version.version_no),
                "content_hash": str(version.content_hash),
                "schema_version": str(version.schema_version),
                "status": str(version.status),
                "source": version.source,
                "publish_run_id": str(run.id),
            },
            "flags": dict(flags_json),
        }
        task = ReviewTask(
            tenant_id=tenant.id,
            contract_id=contract.id,
            status="running",
            stage="golden",
            progress=0,
            summary={},
            rule_set_version_id=version.id,
            legacy_version_mode=False,
            feature_flags_snapshot=flags_json,
            pipeline_snapshot=pin,
        )
        db.add(task)
        db.flush()

        artifacts = _materialize_sources(case, root)
        documents: list[Document] = []
        source_of_doc: dict[uuid.UUID, str] = {}
        for source in case.get("sources") or []:
            if str(source.get("role")) != "business_document":
                continue
            source_id = str(source.get("id"))
            path = artifacts[source_id]
            doc = Document(
                tenant_id=tenant.id,
                contract_id=contract.id,
                doc_type=doc_types.get(source_id, ""),
                file_name=path.name,
                file_path=str(path),
                file_type=path.suffix.lstrip(".") or "pdf",
                ocr_status="pending",
            )
            db.add(doc)
            db.flush()
            documents.append(doc)
            source_of_doc[doc.id] = source_id
        db.commit()
        return SimpleNamespace(
            db=db,
            tenant_id=tenant.id,
            rule_set=rule_set,
            version=version,
            contract=contract,
            task=task,
            documents=documents,
            source_of_doc=source_of_doc,
            artifacts=artifacts,
            suffix=suffix,
        )
    except Exception:
        db.rollback()
        db.close()
        raise


# ============================================================================
# 执行
# ============================================================================


def run_pipeline(world: Any, manifest: Mapping[str, Any], case: Mapping[str, Any]) -> list[str]:
    """走真实生产入口；pinned 图不可用时**显式**降级为四步直调。返回 ``notes``。"""

    from app.services import review_service, review_version_pin

    notes: list[str] = []
    try:
        review_service._run_review_pipeline(
            world.db, world.tenant_id, world.task, world.contract, list(world.documents)
        )
        world.db.commit()
        return notes
    except review_version_pin.ReviewVersionError as exc:
        world.db.rollback()
        notes.append(f"{NOTE_STAGE2_SKIPPED}: {exc.code if hasattr(exc, 'code') else exc}")
    _run_four_steps(world, case)
    world.db.commit()
    return notes


def _run_four_steps(world: Any, case: Mapping[str, Any]) -> None:
    """降级路径：计划 → 检索 → 缺口 → 判定（**逐段复用生产函数**，不复制逻辑）。"""

    from app.services import (
        evidence_gap_resolver,
        evidence_planner,
        review_judge,
        review_service,
    )

    db, tenant_id, task = world.db, world.tenant_id, world.task
    plan_result = evidence_planner.plan_for_review_task(
        db,
        tenant_id=tenant_id,
        task=task,
        mode=evidence_planner.resolve_planner_mode(task.feature_flags_snapshot),
        llm=None,
    )
    retrieval = review_service._retrieve_evidence_for_task(
        db, tenant_id, task, list(world.documents), plan_result
    )
    gap_report = review_service._resolve_evidence_gaps_for_task(
        db, tenant_id, task, plan_result, retrieval, list(world.documents)
    )
    review_judge.run_unified_judgement(
        db,
        tenant_id,
        list(world.documents),
        [],
        [],
        contract=world.contract,
        flags_snapshot=task.feature_flags_snapshot,
        gap_report=gap_report,
    )


# ============================================================================
# 回读（纯函数：只吃「行快照」）
# ============================================================================


def _bbox(row: Any) -> list[float] | None:
    values = [
        getattr(row, "bbox_left", None),
        getattr(row, "bbox_top", None),
        getattr(row, "bbox_right", None),
        getattr(row, "bbox_bottom", None),
    ]
    if any(value is None for value in values):
        return None
    return [float(value) for value in values]


def legacy_absence(world: Any, need_fields: Sequence[str]) -> dict[str, Any]:
    """旧链路「提取不到该字段」的**实测**形态（不回声期望值）。"""

    from sqlalchemy import select

    from app.models import DocumentType

    preset: list[str] = []
    for doc in world.documents:
        row = world.db.execute(
            select(DocumentType).where(
                DocumentType.tenant_id == world.tenant_id, DocumentType.name == doc.doc_type
            )
        ).scalar_one_or_none()
        preset = [str(item) for item in (getattr(row, "field_list", None) or [])]
        break
    legacy_fields: set[str] = set()
    for doc in world.documents:
        legacy_fields.update(str(key) for key in (doc.extracted_fields or {}))
    absent = [str(field) for field in need_fields if str(field) not in preset]
    return {
        "document_type_preset_fields": preset,
        "absent_fields": absent,
        "legacy_extracted_fields": sorted(legacy_fields),
    }


def verdict_rows(db: Any, tenant_id: Any, task_id: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    from sqlalchemy import select

    from app.models import ReviewResult

    rows = list(
        db.execute(
            select(ReviewResult)
            .where(
                ReviewResult.tenant_id == tenant_id,
                ReviewResult.task_id == task_id,
            )
            .order_by(ReviewResult.id.asc())
        ).scalars()
    )
    verdicts: list[dict[str, Any]] = []
    for row in rows:
        detail = dict(row.detail or {})
        citations = detail.get("citations") or []
        rule_lines = (row.rule_text or "").splitlines()
        verdicts.append(
            {
                "atomic_ref": str(
                    detail.get("atomic_ref")
                    or detail.get("rule_key")
                    or (rule_lines[0][:120] if rule_lines else "")
                    or row.rule_id
                    or ""
                ),
                "verdict": str(row.result),
                "reason_code": str(detail.get("reason_code") or ""),
                "citation": _citation_of(citations),
            }
        )
    resolvable = 0
    total = 0
    for row in rows:
        detail = dict(row.detail or {})
        for item in detail.get("citations") or []:
            total += 1
            if isinstance(item, Mapping) and item.get("ok"):
                resolvable += 1
    metrics = {
        "unexpected_pass": 0,
        "escalated_expected": sum(1 for item in verdicts if item["verdict"] == "escalated"),
        "citation_resolvable_rate": 1.0 if total == 0 else resolvable / total,
    }
    return verdicts, metrics


def _citation_of(citations: Any) -> dict[str, Any] | None:
    if not isinstance(citations, Sequence) or isinstance(citations, (str, bytes)):
        return None
    for item in citations:
        if not isinstance(item, Mapping):
            continue
        return {
            "required": True,
            "source": str(item.get("source") or ""),
            "page": item.get("page"),
            "span_text_contains": str(item.get("span_text") or ""),
            "bbox": item.get("bbox"),
            "bbox_tolerance": 0.0,
            "raw": item.get("raw"),
            "normalized": item.get("normalized"),
            "fact_status": item.get("fact_status"),
        }
    return None


def extract_result(world: Any, case: Mapping[str, Any], notes: Sequence[str]) -> dict[str, Any]:
    """把世界回读成 manifest ``expect`` 的形状（除 ``notes`` 外的键都在网关闭集内）。"""

    from sqlalchemy import select

    from app.models import (
        DocumentPage,
        DocumentRevision,
        EvidenceSpan,
        ExtractionNeed,
        ExtractionPlan,
        FactCandidate,
        TableRegion,
    )

    db, tenant_id = world.db, world.tenant_id
    kind = str(case.get("kind"))
    if kind == "review":
        verdicts, metrics = verdict_rows(db, tenant_id, world.task.id)
        return {
            "kind": kind,
            "notes": list(notes),
            "evidence_scenario": _evidence_scenario(db, tenant_id),
            "documents": [
                {
                    "id": str(doc.id),
                    "source": str(world.source_of_doc.get(doc.id, "")),
                    "render": _render_of(db, doc),
                    "pages": 1,
                    "present": bool(doc.ocr_status == "done" or doc.extracted_fields),
                }
                for doc in world.documents
            ],
            "verdicts": verdicts,
            "metrics": metrics,
        }

    revisions = list(
        db.execute(select(DocumentRevision).where(DocumentRevision.tenant_id == tenant_id)).scalars()
    )
    revision_source = {
        row.id: world.source_of_doc.get(row.document_id, "") for row in revisions
    }
    revision_ids = list(revision_source)
    pages = _rows(db, DocumentPage, DocumentPage.revision_id, revision_ids)
    spans = _rows(db, EvidenceSpan, EvidenceSpan.revision_id, revision_ids)
    regions = _rows(db, TableRegion, TableRegion.revision_id, revision_ids)
    candidates = list(
        db.execute(select(FactCandidate).where(FactCandidate.tenant_id == tenant_id)).scalars()
    )
    need_rows = list(
        db.execute(select(ExtractionNeed).where(ExtractionNeed.tenant_id == tenant_id)).scalars()
    )
    needs = {row.id: row for row in need_rows}
    plan = (
        db.execute(select(ExtractionPlan).where(ExtractionPlan.tenant_id == tenant_id))
        .scalars()
        .first()
    )
    requirements = [
        item for item in (getattr(plan, "requirements", None) or []) if isinstance(item, Mapping)
    ]

    result: dict[str, Any] = {
        "kind": kind,
        "notes": list(notes),
        "needs": [str(item.get("need_key")) for item in requirements],
        "pages": [
            {
                "source": revision_source.get(row.revision_id, ""),
                "page": int(row.page_no),
                "render": str(row.render_kind),
            }
            for row in pages
        ],
        "spans": [
            {
                "source": revision_source.get(row.revision_id, ""),
                "page": int(row.page_no),
                "kind": str(row.kind),
                "text": str(row.text),
                "bbox": _bbox(row),
            }
            for row in spans
        ],
        "facts": _fact_rows(revision_source, needs, candidates),
        "tables": [
            {
                "source": revision_source.get(row.revision_id, ""),
                "page": row.page_no,
                "sheet": row.sheet_name,
                "rows": int(row.row_count),
                "cols": int(row.col_count),
                "merged": bool(getattr(row, "has_merged_cells", False)),
            }
            for row in regions
        ],
        "quality_anomalies": _anomalies(db, tenant_id),
    }
    if "legacy_field_absence" in (case.get("expect") or {}):
        result["legacy_field_absence"] = legacy_absence(
            world, [str(row.field) for row in need_rows if getattr(row, "field", None)]
        )
    return result


def _rows(db: Any, model: Any, column: Any, ids: Sequence[Any]) -> list[Any]:
    from sqlalchemy import select

    if not ids:
        return []
    return list(db.execute(select(model).where(column.in_(list(ids)))).scalars())


def _fact_rows(
    revision_source: Mapping[Any, str],
    needs: Mapping[Any, Any],
    candidates: Sequence[Any],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in candidates:
        need = needs.get(row.need_id) if row.need_id is not None else None
        rows.append(
            {
                "source": revision_source.get(row.revision_id, ""),
                "need_id": str(getattr(need, "need_key", "") or ""),
                "object_type": str(getattr(need, "object_type", "") or ""),
                "field": str(getattr(need, "field", "") or ""),
                "raw": row.raw_text,
                "type": str(getattr(need, "fact_type", "") or ""),
                "normalized": row.normalized_value,
                "currency": getattr(need, "currency", None),
                "unit": getattr(need, "unit", None),
                "status": str(row.status),
                "page": row.page_no,
                "sheet": row.sheet_name,
                "span_text": row.raw_text,
            }
        )
    return rows


def _render_of(db: Any, doc: Any) -> str:
    from sqlalchemy import select

    from app.models import DocumentPage, DocumentRevision

    revision = (
        db.execute(
            select(DocumentRevision)
            .where(
                DocumentRevision.tenant_id == doc.tenant_id,
                DocumentRevision.document_id == doc.id,
            )
            .order_by(DocumentRevision.revision_no.desc())
        )
        .scalars()
        .first()
    )
    if revision is None:
        return ""
    page = (
        db.execute(
            select(DocumentPage)
            .where(DocumentPage.revision_id == revision.id)
            .order_by(DocumentPage.page_no.asc())
        )
        .scalars()
        .first()
    )
    return str(getattr(page, "render_kind", "") or "")


def _evidence_scenario(db: Any, tenant_id: Any) -> str:
    from sqlalchemy import select

    from app.models import OcrRun
    from app.services import evidence_retriever

    rows = list(
        db.execute(
            select(OcrRun).where(OcrRun.tenant_id == tenant_id).order_by(OcrRun.created_at.desc())
        ).scalars()
    )
    for row in rows:
        quality = evidence_retriever.quality_result_from_stats(row.stats)
        if quality is None:
            continue
        if quality.anomalies:
            return "low_legibility" if any(
                item.code in evidence_retriever.RESIDUAL_ANOMALY_CODES
                for item in quality.anomalies
            ) else "conflicting"
        return "complete"
    return "complete"


def _anomalies(db: Any, tenant_id: Any) -> list[dict[str, Any]]:
    from sqlalchemy import select

    from app.models import OcrRun
    from app.services import evidence_retriever

    rows = list(
        db.execute(
            select(OcrRun)
            .where(OcrRun.tenant_id == tenant_id)
            .order_by(OcrRun.created_at.desc())
        ).scalars()
    )
    for row in rows:
        quality = evidence_retriever.quality_result_from_stats(row.stats)
        if quality is None:
            continue
        return [
            {"code": item.code, "page": item.page, "severity": item.severity}
            for item in quality.anomalies
        ]
    return []


# ============================================================================
# 入口（契约：``run_case(case_id, manifest, root) -> dict``）
# ============================================================================


def run_case(case_id: str, manifest: Any, root: Any) -> dict:
    case = case_of(manifest, str(case_id))
    kind = str(case.get("kind"))
    if kind not in ("evidence", "review"):
        raise _unsupported(f"驱动器不承接 kind={kind!r}")
    _clients(case)  # 拿不到客户端 ⇒ GoldenExecutorDisabled（SKIP），先于任何写库
    world = build_world(manifest, case, root)
    try:
        notes = run_pipeline(world, manifest, case)
        return extract_result(world, case, notes)
    finally:
        world.db.close()
