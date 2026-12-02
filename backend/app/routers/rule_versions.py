# -*- coding: utf-8 -*-
"""规则版本 API：编译运行、Finding 处置、原子发布、版本读取与 diff。

11 个端点（权限复用既有两档：只读 ``rules.view``、写 ``rules.manage``）：

1. ``POST /api/rule-sets/{id}/compilations``：起一次编译运行（202；幂等命中 ⇒ ``duplicate``）
2. ``GET  /api/rule-compilations/{run_id}``：运行详情（阶段 / 候选计数 / 覆盖 / 开关快照）
3. ``GET  /api/rule-compilations/{run_id}/findings``：Finding 列表（过滤 + 游标）
4. ``POST /api/rule-findings/{finding_id}/resolve``：处置一条 Finding（人给结论，数据留痕）
5. ``POST /api/rule-compilations/{run_id}/revalidate``：重跑确定性校验（新 attempt，不新建 run）
6. ``POST /api/rule-compilations/{run_id}/publish``：原子发布（409 逐条不变量违例）
7. ``GET  /api/rule-sets/{id}/versions``：版本列表
8. ``GET  /api/rule-set-versions/{version_id}``：版本详情（``include=items``）
9. ``GET  /api/rule-set-versions/{a}/diff/{b}``：按规则身份比对两个版本
10. ``GET /api/rule-sets/{id}/findings``：当前规则集最新编译的问题现场
11. ``POST /api/rule-sets/{id}/findings/bulk-resolve``：同原因显式 ID 批量处置

**事务边界**：写端点恰好一次 ``db.commit()``；服务层只 ``flush``（不变量⑦）。跨租户一律
**404**（不泄露存在性，与 ``ontology_candidates.py`` 同口径）。重启产品入口固定执行最终态；
失败版本遗留的 off/shadow/canary 配置只作为历史数据兼容，不参与行为分派。
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..auth.dependencies import AuthContext, require_permission
from ..database import get_db
from ..models import (
    CandidateRuleRevision,
    RuleCompilationRun,
    RuleCompilationStage,
    RuleFinding,
    RuleGroupRevision,
    RuleRevision,
    RuleSet,
    RuleSetVersion,
    RuleSetVersionItem,
)
from ..schemas.rule_lifecycle import RationaleSpec
from ..observability import current_correlation_id
from ..schemas.rule_publish import (
    CompilationCreateRequest,
    CompilationCreateResponse,
    CompilationDetailResponse,
    CompilationStageOut,
    CoverageOut,
    FindingListResponse,
    FindingBulkResolveRequest,
    FindingBulkResolveResponse,
    FindingOut,
    FindingResolveRequest,
    FindingResolveResponse,
    GraphProjectionOut,
    GraphReconcileOut,
    PlanCensusOut,
    ProjectionCompareOut,
    ProjectionComparisonConfirmationRequest,
    ProjectionComparisonConfirmationResponse,
    PublishRequest,
    PublishResponse,
    RevalidateRequest,
    RevalidateResponse,
    RuleSetVersionItemOut,
    RuleSetVersionListResponse,
    RuleSetVersionOut,
    ShadowPublishResponse,
    VersionDiffResponse,
    VersionGraphStatusOut,
)
from ..services import rule_compiler as rc
from ..services import rule_graph_projector as projector_mod
from ..services import rule_lifecycle_service as lcs
from ..services import graph_projection_compare as projection_compare
from ..services import rule_projection as proj
from ..services import rule_publish_service as pub
from ..services import rule_shadow_adapter as shadow_adapter
from ..services import rule_validation_engine as rve
from ..services import settings_service
from ..services import versioned_graph_service
from ..services.rule_compiler import COMPILER_EXTRACTOR_VERSION
from ..services.rule_compiler_stages import PARSER_STAGE

logger = logging.getLogger(__name__)

router = APIRouter(tags=["规则版本"])

#: 编译运行（parser V2）的历史开关 key；产品入口始终将快照收敛为 ``on``。
PARSER_MODE_KEY = "rules.parser_v2_mode"
#: 指标事件词表（复用 E0.1；发布自建会话写，失败只 warning）。
METRIC_STAGE = "import"
METRIC_EVENT = "import_summary"

MAX_FINDINGS_LIMIT = 200
MAX_VERSIONS_LIMIT = 100
MAX_DIFF_LIMIT = 500


# ============================================================================
# 公共工具
# ============================================================================


def _flags(db: Session, ctx: AuthContext, *, rule_set_id: uuid.UUID | None = None):
    """请求入口**一次**读取开关快照（E0.3 AST 守卫禁止直读设置）。"""

    return settings_service.get_pipeline_flags(
        db, ctx.tenant.id, rule_set_id=rule_set_id
    )


def _finalized_flags_snapshot(flags: Any, key: str) -> dict[str, object]:
    """M6：产品主路径只有最终态；保留旧快照字段仅供历史数据兼容。"""

    payload = dict(flags.to_json())
    global_block = dict(payload.get("global") or {})
    global_block["kill_switch"] = False
    payload["global"] = global_block
    modes = dict(payload.get("modes") or {})
    modes[key] = "on"
    payload["modes"] = modes
    entries = dict(payload.get("flags") or {})
    entry = dict(entries.get(key) or {})
    entry.update({"key": key, "mode": "on", "effective": "on", "reason": "final_product_path"})
    entries[key] = entry
    payload["flags"] = entries
    payload["finalized_product_path"] = True
    return payload


def _iso(value: Any) -> str | None:
    return value.isoformat() if value else None


def _load_rule_set(db: Session, tenant_id: uuid.UUID, rule_set_id: uuid.UUID) -> RuleSet:
    row = db.execute(
        select(RuleSet).where(RuleSet.id == rule_set_id, RuleSet.tenant_id == tenant_id)
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="规则集不存在")
    return row


def _load_run(db: Session, tenant_id: uuid.UUID, run_id: uuid.UUID) -> RuleCompilationRun:
    row = db.execute(
        select(RuleCompilationRun).where(
            RuleCompilationRun.id == run_id, RuleCompilationRun.tenant_id == tenant_id
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="编译运行不存在")
    return row


def _load_version(db: Session, tenant_id: uuid.UUID, version_id: uuid.UUID) -> RuleSetVersion:
    row = db.execute(
        select(RuleSetVersion).where(
            RuleSetVersion.id == version_id, RuleSetVersion.tenant_id == tenant_id
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="规则版本不存在")
    return row


def _load_finding(db: Session, tenant_id: uuid.UUID, finding_id: uuid.UUID) -> RuleFinding:
    row = db.execute(
        select(RuleFinding).where(
            RuleFinding.id == finding_id, RuleFinding.tenant_id == tenant_id
        )
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(status_code=404, detail="Finding 不存在")
    return row


def _stage_out(row: RuleCompilationStage) -> CompilationStageOut:
    return CompilationStageOut(
        id=str(row.id),
        stage=row.stage,
        attempt=int(row.attempt),
        status=row.status,
        candidate_id=str(row.candidate_id) if row.candidate_id else None,
        reason_code=row.reason_code,
        input_digest=row.input_digest,
        output_digest=row.output_digest,
        llm_calls=int(row.llm_calls or 0),
        duration_ms=int(row.duration_ms or 0),
        payload=dict(row.payload or {}),
        created_at=_iso(row.created_at),
    )


def _coverage_of(db: Session, *, tenant_id: uuid.UUID, run_id: uuid.UUID) -> CoverageOut:
    payload = pub.latest_stage_payload(
        db, tenant_id=tenant_id, run_id=run_id, stage=PARSER_STAGE
    )
    if payload is None:
        return CoverageOut(available=False)
    return CoverageOut(
        available=True,
        source=payload.get("source"),
        blocks_total=int(payload.get("source_blocks") or 0),
        blocks_covered=int(payload.get("source_blocks_covered") or 0),
        ratio=float(payload.get("source_coverage_ratio") or 0.0),
        gate_passed=bool(payload.get("coverage_gate_passed")),
        gate_reason=payload.get("coverage_gate_reason"),
        run_failed=bool(payload.get("run_failed")),
        clause_map_status=payload.get("clause_map_status"),
    )


def _version_out(
    db: Session, version: RuleSetVersion, *, include_items: bool = False, drift: bool = False
) -> RuleSetVersionOut:
    items: list[RuleSetVersionItemOut] = []
    if include_items:
        rows = list(
            db.execute(
                select(RuleSetVersionItem)
                .where(
                    RuleSetVersionItem.tenant_id == version.tenant_id,
                    RuleSetVersionItem.rule_set_version_id == version.id,
                )
                .order_by(RuleSetVersionItem.ordinal.asc())
            )
            .scalars()
            .all()
        )
        for item in rows:
            summary: dict[str, Any] = {}
            revision_id: str | None = None
            group_id: str | None = None
            if item.rule_revision_id is not None:
                revision = db.execute(
                    select(RuleRevision).where(
                        RuleRevision.tenant_id == version.tenant_id,
                        RuleRevision.id == item.rule_revision_id,
                    )
                ).scalar_one_or_none()
                if revision is not None:
                    revision_id = str(revision.id)
                    ast = revision.canonical_ast if isinstance(revision.canonical_ast, dict) else {}
                    subject = ast.get("subject")
                    summary = {
                        "statement": str(ast.get("statement") or ""),
                        "execution_hint": ast.get("execution_hint"),
                        "subject": subject if isinstance(subject, dict) else {},
                        "obligation": ast.get("obligation"),
                        "operator": ast.get("operator"),
                    }
            else:
                group = db.execute(
                    select(RuleGroupRevision).where(
                        RuleGroupRevision.tenant_id == version.tenant_id,
                        RuleGroupRevision.id == item.rule_group_revision_id,
                    )
                ).scalar_one_or_none()
                if group is not None:
                    group_id = str(group.id)
                    summary = {
                        "group_key": group.group_key,
                        "logic": group.logic,
                        "threshold": group.threshold,
                    }
            items.append(
                RuleSetVersionItemOut(
                    ordinal=int(item.ordinal),
                    kind="rule" if item.rule_revision_id is not None else "group",
                    enabled=bool(item.enabled),
                    revision_id=revision_id,
                    group_id=group_id,
                    ast_summary=summary,
                )
            )
    drift_payload: dict | None = None
    if drift and version.status in ("published", "superseded"):
        report = proj.detect_projection_drift(
            db, tenant_id=version.tenant_id, version_id=version.id
        )
        drift_payload = {
            "ok": report.ok,
            "checked": int(report.checked),
            "kinds": list(report.kinds),
            "entries": [
                {
                    "kind": entry.kind,
                    "rule_no": entry.rule_no,
                    "revision_id": str(entry.revision_id) if entry.revision_id else None,
                    "columns": list(entry.columns),
                    "details": dict(entry.details),
                }
                for entry in report.entries
            ],
        }
    return RuleSetVersionOut(
        id=str(version.id),
        rule_set_id=str(version.rule_set_id),
        version_no=int(version.version_no),
        status=version.status,
        source=version.source,
        label=version.label,
        content_hash=str(version.content_hash),
        schema_version=version.schema_version,
        parent_version_id=str(version.parent_version_id) if version.parent_version_id else None,
        publish_run_id=str(version.publish_run_id) if version.publish_run_id else None,
        published_at=_iso(version.published_at),
        published_by=version.published_by,
        superseded_at=_iso(version.superseded_at),
        superseded_by_version_id=(
            str(version.superseded_by_version_id) if version.superseded_by_version_id else None
        ),
        stats=dict(version.stats or {}),
        created_at=_iso(version.created_at),
        items=items,
        projection_drift=drift_payload,
    )


def _encode_cursor(created_at: datetime | None, row_id: uuid.UUID) -> str:
    raw = json.dumps({"at": created_at.isoformat() if created_at else "", "id": str(row_id)})
    return urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def _decode_cursor(cursor: str) -> tuple[str, str]:
    try:
        payload = json.loads(urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8"))
        return str(payload.get("at") or ""), str(payload.get("id") or "")
    except Exception as exc:  # noqa: BLE001 - 非法游标一律 422，不静默从头开始
        raise HTTPException(status_code=422, detail="cursor 非法") from exc


def _record_publish_metric(
    *, tenant_id: uuid.UUID, counts: dict[str, int], reason_code: str | None, correlation_id: str | None
) -> None:
    """commit **之后**的指标（自建会话；失败只 warning，绝不影响发布结果）。"""

    try:
        from ..services import refactor_metrics

        refactor_metrics.record_event_safely(
            tenant_id=tenant_id,
            stage=METRIC_STAGE,
            event_type=METRIC_EVENT,
            counts=counts,
            reason_code=reason_code,
            correlation_id=correlation_id,
        )
    except Exception:  # pragma: no cover - 指标失败不影响发布
        logger.warning("发布指标写入失败（不影响发布）", exc_info=True)


# ============================================================================
# ① 起一次编译运行（202；幂等命中 duplicate）
# ============================================================================


def run_compilation_capture(capture: rc.CompilerCapture, *, llm: Any = None) -> rc.CompilerOutcome:
    """把一次已开始的编译跑完（生产由后台线程调用；测试可直接调用）。**绝不抛**。"""

    try:
        rc.run_compilation(capture, llm=llm)
    except Exception as exc:  # noqa: BLE001 - 阶段异常一律降级为 failed run
        logger.warning("编译阶段异常（转 failed）: run=%s", capture.run_id, exc_info=True)
        return rc.abort_compilation(capture, error=exc)
    return rc.finalize_compilation(capture)


def _background_runner(capture: rc.CompilerCapture) -> None:
    thread = threading.Thread(
        target=run_compilation_capture,
        args=(capture,),
        name=f"rule-compile-{capture.run_id}",
        daemon=True,
    )
    thread.start()


#: 生产用后台线程跑编译；测试可替换为同步/空实现（**不改变路由契约**）。
COMPILATION_RUNNER = _background_runner


@router.post(
    "/api/rule-sets/{rule_set_id}/compilations",
    response_model=CompilationCreateResponse,
    status_code=202,
)
def create_compilation(
    rule_set_id: uuid.UUID,
    payload: CompilationCreateRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> CompilationCreateResponse:
    """起一次编译运行：**V2 编译链路的生产入口**（`begin_compilation`）。

    产品主路径固定执行 V2 编译；未知/停用 Skill ⇒ 400；规则集没有可用来源材料 ⇒ 409。
    幂等键命中未终结的同配置 run ⇒ ``duplicate=true``（零新增行）。
    """

    rule_set = _load_rule_set(db, ctx.tenant.id, rule_set_id)
    flags = _flags(db, ctx, rule_set_id=rule_set_id)

    skill_ids = [uuid.UUID(str(item)) for item in payload.skill_ids if str(item).strip()] or None
    try:
        plan = rve.load_validation_plan(
            db,
            ctx.tenant.id,
            rule_set_id,
            scenario=payload.scenario,
            skill_ids=skill_ids,
            strict_skill_ids=True,
        )
    except rve.ValidationPlanSkillInvalid as exc:
        db.rollback()
        raise HTTPException(
            status_code=400,
            detail={
                "error": exc.code,
                "missing": [str(item) for item in getattr(exc, "missing", ()) or ()],
                "disabled": [str(item) for item in getattr(exc, "disabled", ()) or ()],
            },
        ) from exc
    except Exception as exc:  # noqa: BLE001 - 422 契约：非法 skill_ids
        db.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    artifact = None
    if payload.source_artifact_id:
        from ..models import RuleSourceArtifact

        artifact = db.execute(
            select(RuleSourceArtifact).where(
                RuleSourceArtifact.tenant_id == ctx.tenant.id,
                RuleSourceArtifact.rule_set_id == rule_set_id,
                RuleSourceArtifact.id == uuid.UUID(str(payload.source_artifact_id)),
            )
        ).scalar_one_or_none()
        if artifact is None:
            raise HTTPException(status_code=404, detail="来源材料不存在")
    else:
        from ..models import RuleSourceArtifact

        artifact = db.execute(
            select(RuleSourceArtifact)
            .where(
                RuleSourceArtifact.tenant_id == ctx.tenant.id,
                RuleSourceArtifact.rule_set_id == rule_set_id,
                RuleSourceArtifact.extractor_version == COMPILER_EXTRACTOR_VERSION,
            )
            .order_by(RuleSourceArtifact.created_at.desc())
            .limit(1)
        ).scalar_one_or_none()
    if artifact is None:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "source_artifact_required",
                "rule_set_id": str(rule_set_id),
                "hint": "先经导入链路产出 RuleSourceArtifact，或显式给出 source_artifact_id",
            },
        )

    skills = rve.resolve_skill_selection(
        db, ctx.tenant.id, rule_set_id, skill_ids, strict=True
    ) if skill_ids else ()
    request = rc.CompileRequest(
        tenant_id=ctx.tenant.id,
        rule_set_id=rule_set_id,
        content_hash=str(artifact.content_hash),
        file_name=artifact.file_name or "",
        source_type=artifact.source_type,
        flags_snapshot=_finalized_flags_snapshot(flags, PARSER_MODE_KEY),
        correlation_id=current_correlation_id(),
        skill_snapshot=tuple(shadow_adapter.skill_identity(skill) for skill in skills),
        validation_specs=rc.validation_specs_from_plan(plan),
        source_metadata=dict(artifact.source_metadata or {}),
        force=bool(payload.force),
    )
    capture = rc.begin_compilation(db, request)
    if capture is None:
        # TX1 内部失败（begin_compilation 刻意绝不抛）：离线、缺 LLM 凭据或写库异常
        # 一律返回 None。产品入口没有 off 分支，因此如实返回 500。
        db.rollback()
        logger.error(
            "编译初始化失败（TX1 返回 None）: rule_set=%s parser_mode=%s",
            rule_set_id,
            flags.effective(PARSER_MODE_KEY),
        )
        raise HTTPException(
            status_code=500,
            detail={
                "error": "compilation_start_failed",
                "rule_set_id": str(rule_set_id),
                "parser_v2_mode": flags.effective(PARSER_MODE_KEY),
                "hint": "检查 LLM 凭据/数据库可用性（begin_compilation 的失败细节见服务日志）",
            },
        )
    if capture.duplicate:
        return CompilationCreateResponse(
            run_id=str(capture.run_id), state="duplicate", duplicate=True
        )
    try:
        COMPILATION_RUNNER(capture)
    except Exception:  # pragma: no cover - 启动失败不影响已建立的 run（前端可轮询）
        logger.warning("启动编译后台执行失败（run 已建立）: %s", capture.run_id, exc_info=True)
    # 如实回报**响应时点**的 run 状态：`begin_compilation` 已完成 TX1（pending → parsing），
    # 后续阶段由后台执行推进；把这里写成 resolving 会是"没发生的事实"。
    observed = db.execute(
        select(RuleCompilationRun.status).where(
            RuleCompilationRun.id == capture.run_id,
            RuleCompilationRun.tenant_id == ctx.tenant.id,
        )
    ).scalar_one_or_none()
    return CompilationCreateResponse(
        run_id=str(capture.run_id), state=str(observed or "parsing"), duplicate=False
    )


# ============================================================================
# ② 运行详情
# ============================================================================


@router.get("/api/rule-compilations/{run_id}", response_model=CompilationDetailResponse)
def get_compilation(
    run_id: uuid.UUID,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> CompilationDetailResponse:
    """运行详情：状态 / 阶段 / 候选计数 / 覆盖 / 开关快照 / Finding 计数。"""

    run = _load_run(db, ctx.tenant.id, run_id)
    stages = rc.load_run_stages(db, tenant_id=ctx.tenant.id, run_id=run_id)
    candidate_counts = {
        status: int(count)
        for status, count in db.execute(
            select(CandidateRuleRevision.status, func.count())
            .where(
                CandidateRuleRevision.tenant_id == ctx.tenant.id,
                CandidateRuleRevision.run_id == run_id,
            )
            .group_by(CandidateRuleRevision.status)
        ).all()
    }
    finding_counts = {
        status: int(count)
        for status, count in db.execute(
            select(RuleFinding.status, func.count())
            .where(RuleFinding.tenant_id == ctx.tenant.id, RuleFinding.run_id == run_id)
            .group_by(RuleFinding.status)
        ).all()
    }
    blocking_open = int(
        db.execute(
            select(func.count()).where(
                RuleFinding.tenant_id == ctx.tenant.id,
                RuleFinding.run_id == run_id,
                RuleFinding.blocking == True,  # noqa: E712 - 与部分索引谓词同形
                RuleFinding.status == "open",
            )
        ).scalar_one()
    )
    return CompilationDetailResponse(
        run={
            "id": str(run.id),
            "rule_set_id": str(run.rule_set_id),
            "source_artifact_id": str(run.source_artifact_id),
            "parent_run_id": str(run.parent_run_id) if run.parent_run_id else None,
            "status": run.status,
            "pipeline_version": run.pipeline_version,
            "stats": dict(run.stats or {}),
            "error": run.error,
            "correlation_id": run.correlation_id,
            "created_at": _iso(run.created_at),
            "finished_at": _iso(run.finished_at),
        },
        stages=[_stage_out(row) for row in stages],
        candidates={
            "total": sum(candidate_counts.values()),
            "by_status": candidate_counts,
            "accepted": candidate_counts.get("accepted", 0),
            "escalated": candidate_counts.get("escalated", 0),
            "rejected": candidate_counts.get("rejected", 0),
        },
        coverage=_coverage_of(db, tenant_id=ctx.tenant.id, run_id=run_id),
        flags_snapshot=dict(run.feature_flags_snapshot or {}),
        findings={
            "total": sum(finding_counts.values()),
            "by_status": finding_counts,
            "blocking_open": blocking_open,
        },
    )


# ============================================================================
# ③ Finding 列表
# ============================================================================


@router.get(
    "/api/rule-compilations/{run_id}/findings", response_model=FindingListResponse
)
def list_compilation_findings(
    run_id: uuid.UUID,
    status: str | None = Query(default=None),
    blocking: bool | None = Query(default=None),
    type: str | None = Query(default=None),  # noqa: A002 - 契约字段名
    limit: int = Query(default=50, ge=1, le=MAX_FINDINGS_LIMIT),
    cursor: str | None = Query(default=None),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> FindingListResponse:
    """本 run 的 Finding（按 ``created_at, id`` 稳定分页；游标非法 ⇒ 422）。"""

    _load_run(db, ctx.tenant.id, run_id)
    stmt = select(RuleFinding).where(
        RuleFinding.tenant_id == ctx.tenant.id, RuleFinding.run_id == run_id
    )
    if status:
        stmt = stmt.where(RuleFinding.status == status)
    if blocking is not None:
        stmt = stmt.where(RuleFinding.blocking == bool(blocking))
    if type:
        stmt = stmt.where(RuleFinding.type == type)
    if cursor:
        at_text, row_id = _decode_cursor(cursor)
        try:
            at = datetime.fromisoformat(at_text)
            cursor_id = uuid.UUID(row_id)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=422, detail="cursor 非法") from exc
        stmt = stmt.where(
            (RuleFinding.created_at > at)
            | ((RuleFinding.created_at == at) & (RuleFinding.id > cursor_id))
        )
    rows = list(
        db.execute(
            stmt.order_by(RuleFinding.created_at.asc(), RuleFinding.id.asc()).limit(limit + 1)
        )
        .scalars()
        .all()
    )
    truncated = len(rows) > limit
    rows = rows[:limit]
    next_cursor = _encode_cursor(rows[-1].created_at, rows[-1].id) if truncated and rows else None
    total = int(
        db.execute(
            select(func.count()).where(
                RuleFinding.tenant_id == ctx.tenant.id, RuleFinding.run_id == run_id
            )
        ).scalar_one()
    )
    return FindingListResponse(
        items=[
            FindingOut(
                id=str(row.id),
                type=row.type,
                severity=row.severity,
                blocking=bool(row.blocking),
                status=row.status,
                reason_code=row.reason_code,
                target_kind=row.target_kind,
                target_ref=row.target_ref,
                candidate_id=str(row.candidate_id) if row.candidate_id else None,
                cluster_key=row.cluster_key,
                impact=dict(row.impact or {}),
                reopen_count=int(row.reopen_count or 0),
                attempt_count=int(row.attempt_count or 0),
                created_at=_iso(row.created_at),
                updated_at=_iso(row.updated_at),
                resolved_at=_iso(row.resolved_at),
            )
            for row in rows
        ],
        next_cursor=next_cursor,
        total=total,
        truncated=truncated,
    )


# ============================================================================
# M5/M6：规则现场的条件筛选 + 批量处置（严格 rule_set_id 边界）
# ============================================================================


def _latest_run_for_rule_set(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID
) -> RuleCompilationRun | None:
    return db.execute(
        select(RuleCompilationRun)
        .where(
            RuleCompilationRun.tenant_id == tenant_id,
            RuleCompilationRun.rule_set_id == rule_set_id,
        )
        .order_by(RuleCompilationRun.created_at.desc(), RuleCompilationRun.id.desc())
        .limit(1)
    ).scalar_one_or_none()


def _finding_facets(
    db: Session, *, tenant_id: uuid.UUID, rule_set_id: uuid.UUID, run_id: uuid.UUID
) -> dict[str, dict[str, int]]:
    facets: dict[str, dict[str, int]] = {"status": {}, "type": {}, "reason_code": {}}
    for field_name, column in (
        ("status", RuleFinding.status),
        ("type", RuleFinding.type),
        ("reason_code", RuleFinding.reason_code),
    ):
        rows = db.execute(
            select(column, func.count())
            .where(
                RuleFinding.tenant_id == tenant_id,
                RuleFinding.rule_set_id == rule_set_id,
                RuleFinding.run_id == run_id,
            )
            .group_by(column)
            .order_by(column.asc())
        ).all()
        facets[field_name] = {str(value): int(count) for value, count in rows}
    return facets


@router.get("/api/rule-sets/{rule_set_id}/findings", response_model=FindingListResponse)
def list_rule_set_findings(
    rule_set_id: uuid.UUID,
    status: str | None = Query(default=None),
    type: str | None = Query(default=None),  # noqa: A002
    reason_code: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=MAX_FINDINGS_LIMIT),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> FindingListResponse:
    """当前规则集最新编译的 Finding；绝不跨规则集聚合或计数。"""

    _load_rule_set(db, ctx.tenant.id, rule_set_id)
    run = _latest_run_for_rule_set(
        db, tenant_id=ctx.tenant.id, rule_set_id=rule_set_id
    )
    if run is None:
        return FindingListResponse(
            rule_set_id=str(rule_set_id),
            facets={"status": {}, "type": {}, "reason_code": {}},
        )
    conditions = [
        RuleFinding.tenant_id == ctx.tenant.id,
        RuleFinding.rule_set_id == rule_set_id,
        RuleFinding.run_id == run.id,
    ]
    if status:
        conditions.append(RuleFinding.status == status)
    if type:
        conditions.append(RuleFinding.type == type)
    if reason_code:
        conditions.append(RuleFinding.reason_code == reason_code)
    stmt = select(RuleFinding).where(*conditions)
    total = int(
        db.execute(select(func.count()).select_from(RuleFinding).where(*conditions)).scalar_one()
    )
    rows = list(
        db.execute(
            stmt.order_by(RuleFinding.created_at.asc(), RuleFinding.id.asc()).limit(limit + 1)
        ).scalars()
    )
    truncated = len(rows) > limit
    rows = rows[:limit]
    return FindingListResponse(
        items=[
            FindingOut(
                id=str(row.id),
                type=row.type,
                severity=row.severity,
                blocking=bool(row.blocking),
                status=row.status,
                reason_code=row.reason_code,
                target_kind=row.target_kind,
                target_ref=row.target_ref,
                candidate_id=str(row.candidate_id) if row.candidate_id else None,
                cluster_key=row.cluster_key,
                impact=dict(row.impact or {}),
                reopen_count=int(row.reopen_count or 0),
                attempt_count=int(row.attempt_count or 0),
                created_at=_iso(row.created_at),
                updated_at=_iso(row.updated_at),
                resolved_at=_iso(row.resolved_at),
            )
            for row in rows
        ],
        total=total,
        truncated=truncated,
        run_id=str(run.id),
        rule_set_id=str(rule_set_id),
        facets=_finding_facets(
            db,
            tenant_id=ctx.tenant.id,
            rule_set_id=rule_set_id,
            run_id=run.id,
        ),
    )


@router.post(
    "/api/rule-sets/{rule_set_id}/findings/bulk-resolve",
    response_model=FindingBulkResolveResponse,
)
def bulk_resolve_rule_set_findings(
    rule_set_id: uuid.UUID,
    payload: FindingBulkResolveRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> FindingBulkResolveResponse:
    """在原规则现场一次处置筛选后的同类 Finding；任一不符则零写入。"""

    _load_rule_set(db, ctx.tenant.id, rule_set_id)
    try:
        finding_ids = [uuid.UUID(item) for item in payload.finding_ids]
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="finding_ids 必须是 UUID") from exc
    run = _latest_run_for_rule_set(
        db, tenant_id=ctx.tenant.id, rule_set_id=rule_set_id
    )
    if run is None:
        raise HTTPException(status_code=409, detail={"error": "compilation_run_missing"})
    rows = list(
        db.execute(
            select(RuleFinding)
            .where(
                RuleFinding.tenant_id == ctx.tenant.id,
                RuleFinding.rule_set_id == rule_set_id,
                RuleFinding.id.in_(finding_ids),
            )
            .with_for_update()
        ).scalars()
    )
    by_id = {row.id: row for row in rows}
    missing = [str(item) for item in finding_ids if item not in by_id]
    stale = [str(row.id) for row in rows if row.run_id != run.id]
    allowed_filters = {"status", "type", "reason_code"}
    invalid_filters = sorted(set(payload.filters) - allowed_filters)
    mixed_reasons = sorted({str(row.reason_code) for row in rows}) if len(rows) > 1 else []
    if len(mixed_reasons) <= 1:
        mixed_reasons = []
    mismatched = [
        str(row.id)
        for row in rows
        if any(str(getattr(row, key)) != value for key, value in payload.filters.items())
    ] if not invalid_filters else []
    if missing or stale or invalid_filters or mixed_reasons or mismatched:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail={
                "error": "bulk_precondition_failed",
                "missing": missing,
                "stale_run": stale,
                "invalid_filters": invalid_filters,
                "mixed_reasons": mixed_reasons,
                "filter_mismatch": mismatched,
            },
        )
    resolver_id = str(getattr(ctx.user, "email_normalized", "") or ctx.user.id)[:128]
    rationale = RationaleSpec(
        summary="规则现场按已展示筛选条件执行批量处置；无需用户补充额外理由",
        decided_by="human",
    )
    resolved_ids: list[str] = []
    try:
        for finding_id in finding_ids:
            result = lcs.resolve_finding(
                db,
                tenant_id=ctx.tenant.id,
                finding_id=finding_id,
                action=payload.action,
                rationale=rationale,
                resolver_type="human",
                resolver_id=resolver_id,
                actor_user_id=ctx.user.id,
                blocking_policy=lcs.BLOCKING_POLICY_ALLOW,
            )
            resolved_ids.append(str(result.finding_id))
        db.commit()
    except (lcs.LifecycleValidationError, lcs.IllegalStateTransition, lcs.ConcurrentStateChange) as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail=_lifecycle_error_detail(exc)) from exc
    return FindingBulkResolveResponse(
        rule_set_id=str(rule_set_id),
        run_id=str(run.id),
        action=payload.action,
        resolved=len(resolved_ids),
        finding_ids=resolved_ids,
    )


# ============================================================================
# ④ 处置 Finding
# ============================================================================


@router.post(
    "/api/rule-findings/{finding_id}/resolve", response_model=FindingResolveResponse
)
def resolve_finding_endpoint(
    finding_id: uuid.UUID,
    payload: FindingResolveRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> FindingResolveResponse:
    """人工处置：结论与理由进数据（Resolution 行），**不接受"裸改状态"**。

    E6.4 / Q8-b（R5 登记的真实契约变更）：``rules.lifecycle_v2_mode=live`` 时，对
    ``blocking=True`` 的 Finding，本端点的 5 个"关闭类"动作**由 200 变为 409**
    ``blocking_finding_requires_waiver_or_verified_resolution``（唯一人类出口是带有效期的
    waiver，见收件箱 ``action='waive'``）。
    """

    finding = _load_finding(db, ctx.tenant.id, finding_id)
    blocking_policy = inbox_blocking_policy(db, ctx.tenant.id, finding.rule_set_id)
    try:
        rationale = RationaleSpec.model_validate(dict(payload.rationale))
    except Exception as exc:  # noqa: BLE001 - 422 契约：理由必须结构化且不空洞
        raise HTTPException(status_code=422, detail=f"rationale 非法: {exc}") from exc
    if not rationale.has_substance:
        raise HTTPException(status_code=422, detail="rationale.summary 过短且无证据引用")
    resolver_id = str(getattr(ctx.user, "email_normalized", "") or getattr(ctx.user, "id", ""))
    try:
        result = lcs.resolve_finding(
            db,
            tenant_id=ctx.tenant.id,
            finding_id=finding.id,
            action=payload.action,
            rationale=rationale,
            resolver_type="human",
            resolver_id=resolver_id[:128],
            actor_user_id=ctx.user.id,
            patch=dict(payload.patch or {}),
            validation=dict(payload.validation or {}),
            reason_code=payload.reason_code,
            blocking_policy=blocking_policy,
        )
    except lcs.LifecycleEntityNotFound as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail="Finding 不存在") from exc
    except lcs.LifecycleValidationError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409, detail=_lifecycle_error_detail(exc)
        ) from exc
    except (lcs.IllegalStateTransition, lcs.ConcurrentStateChange) as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail={"error": exc.code, "message": str(exc)}) from exc
    db.commit()
    return FindingResolveResponse(
        finding_id=str(result.finding_id),
        status=result.status,
        action=result.action,
        resolution_id=str(result.resolution_id),
        reason_code=result.reason_code,
    )


def _lifecycle_error_detail(exc: Exception) -> dict[str, Any]:
    """409 detail：带上服务层的 ``details``（如 ``blocked[]`` / ``waiver`` 归属）。"""

    payload: dict[str, Any] = {
        "error": str(getattr(exc, "code", "") or type(exc).__name__),
        "message": str(exc),
    }
    details = getattr(exc, "details", None)
    if details:
        payload["details"] = dict(details)
    return payload


def inbox_blocking_policy(
    db: Session, tenant_id: uuid.UUID, rule_set_id: uuid.UUID
) -> str:
    """② 用户面入口的 blocking 策略（与收件箱**同一个**函数，不另写一套）。"""

    from ..services import exception_inbox_service as inbox

    return inbox.blocking_policy_for(db, tenant_id=tenant_id, rule_set_id=rule_set_id)


# ============================================================================
# ⑤ revalidate
# ============================================================================


@router.post(
    "/api/rule-compilations/{run_id}/revalidate", response_model=RevalidateResponse
)
def revalidate_compilation(
    run_id: uuid.UUID,
    payload: RevalidateRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> RevalidateResponse:
    """重跑确定性校验（新 ``attempt``；不新建 run、不重跑 LLM）。"""

    run = _load_run(db, ctx.tenant.id, run_id)
    try:
        outcome = pub.revalidate_run(
            db,
            tenant_id=ctx.tenant.id,
            run_id=run.id,
            force=bool(payload.force),
            actor_user_id=ctx.user.id,
        )
    except (lcs.IllegalStateTransition, lcs.ConcurrentStateChange) as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail={"error": exc.code, "message": str(exc)}) from exc
    except lcs.LifecycleValidationError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail={"error": exc.code, "message": str(exc)}) from exc
    db.commit()
    stages = rc.load_run_stages(db, tenant_id=ctx.tenant.id, run_id=run.id)
    fresh = [row for row in stages if int(row.attempt) == int(outcome.attempt)]
    return RevalidateResponse(
        run_id=str(outcome.run_id),
        attempt=outcome.attempt,
        stages=[_stage_out(row) for row in fresh],
        revalidated_at=outcome.revalidated_at.isoformat(),
        status=outcome.status,
        checked_candidates=outcome.candidates,
        errors=outcome.errors,
        warnings=outcome.warnings,
        field_validation_status=outcome.field_validation_status,
        field_validation_carried_from=outcome.field_validation_carried_from,
        not_rerun=list(outcome.not_rerun),
        notes=list(outcome.notes),
    )


# ============================================================================
# ⑥ 发布
# ============================================================================


def _publish_error_detail(error: str, **extra: Any) -> dict[str, Any]:
    return {"error": error, **extra}


def _shadow_projection_after_commit(
    db: Session, *, tenant_id: uuid.UUID, outcome: pub.PublishOutcome
) -> dict[str, Any]:
    """E3.1 / C6 + E3.2 / C2：**提交之后**的版本投影（外部 I/O 只能在这里做）。

    三条硬纪律：

    - 调用点在 ``db.commit()`` **之后**：发布事务持有规则集行锁，事务内做外部 I/O 会拉长
      锁窗口，而且 Neo4j 写入**不可回滚**（PG 回滚会留下孤儿图）；
    - **失败只 warning**：绝不抛、绝不影响已提交的发布结果（响应里如实带 ``status``）；
    - **无论成败都落投影台账**（``rule_graph_projections``）：``failed`` 无法写进 Neo4j，
      只能落库——"构建失败保留上一 active graph"这个语义必须可读，否则读侧会把
      "投影失败"误判成"从未投影"（``projection_missing``）而回退 legacy 而不是上一版 V2 图。

    两道兜底（缺一不可）：服务入口 :func:`versioned_graph_service.project_version_post_commit`
    自己吞异常并落行；本函数的 ``except`` 再兜"**入口前**失败"（取客户端这类异常发生在进入
    服务之前，函数体根本不执行），best-effort 补一行 ``failed`` 台账。

    ``graph.projection_v2_mode`` 是**读侧**开关：写侧不分档（Q9）——off 也照写影子图 + 落台账，
    否则 E3.4 的对比样本永远滞后一版。
    """

    from ..services import versioned_graph_service

    try:
        payload = versioned_graph_service.project_version_post_commit(
            db,
            tenant_id=tenant_id,
            version_id=outcome.version_id,
            # 客户端在**服务内**取：这样"取不到客户端"也落在服务自己的 try 里（口径统一）
            client=None,
        )
        payload["content_hash"] = outcome.content_hash
        return payload
    except Exception as exc:  # noqa: BLE001 - 影子投影绝不能影响发布结果
        reason_code = type(exc).__name__
        logger.warning(
            "影子投影入口失败（只告警，不影响发布）: version=%s", outcome.version_id, exc_info=True
        )
        recorded = versioned_graph_service.record_projection_failure(
            db,
            tenant_id=tenant_id,
            version_id=outcome.version_id,
            reason_code=reason_code,
            error=str(exc)[:2000],
        )
        if recorded is not None:
            recorded["content_hash"] = outcome.content_hash
            return recorded
        return {
            "status": "failed",
            "reason_code": reason_code,
            "error": str(exc)[:2000],
        }


@router.post(
    "/api/rule-compilations/{run_id}/publish",
    response_model=PublishResponse | ShadowPublishResponse,
)
def publish_compilation(
    run_id: uuid.UUID,
    payload: PublishRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> Any:
    """原子发布（一次事务＝一次 commit）；产品入口只有最终发布态。"""

    run = _load_run(db, ctx.tenant.id, run_id)
    correlation_id = current_correlation_id()
    try:
        outcome = pub.publish_run(
            db,
            tenant_id=ctx.tenant.id,
            rule_set_id=run.rule_set_id,
            run_id=run.id,
            mode="on",
            label=payload.label,
            actor=str(getattr(ctx.user, "email_normalized", "") or ctx.user.id),
            actor_user_id=ctx.user.id,
            gate_scope=payload.gate_scope,
            correlation_id=correlation_id,
        )
    except pub.PublishDisabled as exc:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail=_publish_error_detail("publish_v2_mode_off", run_id=str(run.id)),
        ) from exc
    except pub.ShadowArtifactNotPublishable as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail=_publish_error_detail(
                "shadow_artifact_not_publishable", run_id=str(run.id), message=str(exc)
            ),
        ) from exc
    except pub.PublishPreflightFailed as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail={
                "error": "publish_preflight_failed",
                "run_id": str(run.id),
                "rule_set_id": str(run.rule_set_id),
                **exc.report.as_json(),
            },
        ) from exc
    except pub.ProjectionFailed as exc:
        db.rollback()
        logger.exception("兼容投影失败，整个发布已回滚: run=%s", run.id)
        raise HTTPException(
            status_code=500,
            detail=_publish_error_detail("projection_failed", run_id=str(run.id), message=str(exc)),
        ) from exc
    except pub.VersionSnapshotMismatch as exc:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail={
                "error": "version_snapshot_mismatch",
                "run_id": str(run.id),
                **exc.report.as_json(),
            },
        ) from exc
    except lcs.PublishGateBlocked as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail={
                "error": "publish_gate_blocked",
                "run_id": str(run.id),
                "rule_set_id": str(run.rule_set_id),
                "gate": exc.details,
            },
        ) from exc
    except lcs.IllegalStateTransition as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail=_publish_error_detail(exc.code, run_id=str(run.id), message=str(exc)),
        ) from exc
    except lcs.ConcurrentStateChange as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail=_publish_error_detail(exc.code, run_id=str(run.id), message=str(exc)),
        ) from exc
    except lcs.LifecycleEntityNotFound as exc:
        db.rollback()
        raise HTTPException(status_code=404, detail="编译运行不存在") from exc
    except lcs.LifecycleValidationError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail=_publish_error_detail(exc.code, run_id=str(run.id), message=str(exc)),
        ) from exc

    if isinstance(outcome, pub.ShadowPublishOutcome):
        # shadow：**不写版本**（零副作用），只回预检结论；指标在事务之外自建会话写。
        db.rollback()
        _record_publish_metric(
            tenant_id=ctx.tenant.id,
            counts={},
            reason_code="skipped",
            correlation_id=correlation_id,
        )
        payload = outcome.as_payload()
        # shadow 档没有版本 ⇒ 没有可投影的事实（零 Neo4j 调用）
        payload["shadow_projection"] = {
            "status": "skipped",
            "reason_code": "shadow_publish_no_version",
        }
        return payload

    db.commit()
    # E3.1 / C6：影子投影在**提交之后**（外部 I/O 失败只告警，绝不影响上面这次提交）
    shadow_projection = _shadow_projection_after_commit(
        db, tenant_id=ctx.tenant.id, outcome=outcome
    )
    _record_publish_metric(
        tenant_id=ctx.tenant.id,
        counts={
            "rules_created": int(outcome.created_rules),
            "rules_updated": int(outcome.updated_rules),
            "rules_disabled": int(outcome.disabled_rules),
        },
        reason_code=None,
        correlation_id=correlation_id,
    )
    payload = outcome.as_payload()
    payload["shadow_projection"] = shadow_projection
    return payload


# ============================================================================
# ⑦ 版本列表
# ============================================================================


@router.get(
    "/api/rule-sets/{rule_set_id}/versions", response_model=RuleSetVersionListResponse
)
def list_rule_set_versions(
    rule_set_id: uuid.UUID,
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=MAX_VERSIONS_LIMIT),
    cursor: str | None = Query(default=None),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> RuleSetVersionListResponse:
    """版本列表（按 ``version_no`` 倒序；游标 = 上一页最后一个 ``version_no``）。"""

    _load_rule_set(db, ctx.tenant.id, rule_set_id)
    stmt = select(RuleSetVersion).where(
        RuleSetVersion.tenant_id == ctx.tenant.id,
        RuleSetVersion.rule_set_id == rule_set_id,
    )
    if status:
        stmt = stmt.where(RuleSetVersion.status == status)
    if cursor:
        try:
            stmt = stmt.where(RuleSetVersion.version_no < int(cursor))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="cursor 非法") from exc
    rows = list(
        db.execute(stmt.order_by(RuleSetVersion.version_no.desc()).limit(limit + 1))
        .scalars()
        .all()
    )
    truncated = len(rows) > limit
    rows = rows[:limit]
    total = int(
        db.execute(
            select(func.count()).where(
                RuleSetVersion.tenant_id == ctx.tenant.id,
                RuleSetVersion.rule_set_id == rule_set_id,
            )
        ).scalar_one()
    )
    return RuleSetVersionListResponse(
        items=[_version_out(db, row) for row in rows],
        next_cursor=str(rows[-1].version_no) if truncated and rows else None,
        total=total,
    )


# ============================================================================
# ⑧ 版本详情
# ============================================================================


@router.get("/api/rule-set-versions/{version_id}", response_model=RuleSetVersionOut)
def get_rule_set_version(
    version_id: uuid.UUID,
    include: str | None = Query(default=None, description="items / drift（逗号分隔）"),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> RuleSetVersionOut:
    """版本详情；``include=items`` 带成员与 AST 摘要，``include=drift`` 带投影漂移报告。"""

    version = _load_version(db, ctx.tenant.id, version_id)
    tokens = {token.strip() for token in (include or "").split(",") if token.strip()}
    return _version_out(
        db, version, include_items="items" in tokens, drift="drift" in tokens
    )


# ============================================================================
# ⑨ 版本 diff
# ============================================================================


@router.get(
    "/api/rule-set-versions/{base_version_id}/diff/{target_version_id}",
    response_model=VersionDiffResponse,
)
def diff_rule_set_versions(
    base_version_id: uuid.UUID,
    target_version_id: uuid.UUID,
    limit: int = Query(default=MAX_DIFF_LIMIT, ge=1, le=MAX_DIFF_LIMIT),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> VersionDiffResponse:
    """按**规则身份**比对两个版本（成员 > ``limit`` ⇒ ``truncated=true``，不静默截断）。"""

    try:
        outcome = pub.diff_versions(
            db,
            tenant_id=ctx.tenant.id,
            base_version_id=base_version_id,
            target_version_id=target_version_id,
            limit=limit,
        )
    except lcs.LifecycleEntityNotFound as exc:
        raise HTTPException(status_code=404, detail="规则版本不存在") from exc
    return VersionDiffResponse.model_validate(outcome.as_payload())


# ============================================================================
# ⑩ E3.2：版本图状态 / reconcile / plan-census
# ============================================================================


def _projection_out(row: Any) -> GraphProjectionOut | None:
    if row is None:
        return None
    return GraphProjectionOut(
        projection_id=str(row.id),
        graph_id=row.graph_id,
        version_id=str(row.rule_set_version_id),
        projector_version=row.projector_version,
        status=row.status,
        attempt=int(row.attempt),
        node_count=int(row.node_count),
        edge_count=int(row.edge_count),
        plan_count=int(row.plan_count),
        compat_edge_count=int(row.compat_edge_count),
        plan_set_hash=row.plan_set_hash,
        projection_hash=row.projection_hash,
        projection_fingerprint=row.projection_fingerprint,
        reason_code=row.reason_code,
        last_error=row.last_error,
        created_at=_iso(row.created_at),
        updated_at=_iso(row.updated_at),
    )


@router.get(
    "/api/rule-set-versions/{version_id}/graph",
    response_model=VersionGraphStatusOut,
)
def get_version_graph_status(
    version_id: uuid.UUID,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> VersionGraphStatusOut:
    """版本图的读侧事实：台账行 + 解析结果（含 ``fallback`` / ``reason_code``）。

    这是"历史版本仍可查询"的接口面：即使该版本已被 supersede，它的图仍可按
    ``graph_id`` 读（``GET /api/rules/graph/{graph_id}``），这里给出身份与状态。
    """

    version = _load_version(db, ctx.tenant.id, version_id)
    projector_version = projector_mod.PROJECTOR_VERSION
    row = versioned_graph_service.get_projection_row(
        db, tenant_id=ctx.tenant.id, version_id=version.id
    )
    graph_id = (
        row.graph_id
        if row is not None
        else projector_mod.graph_id_for_version(
            version.id,
            content_hash=version.content_hash,
            projector_version=projector_version,
        )
    )
    resolution = versioned_graph_service.resolve_version_graph(
        db, tenant_id=ctx.tenant.id, version_id=version.id
    )
    return VersionGraphStatusOut(
        version_id=str(version.id),
        version_no=int(version.version_no),
        version_status=version.status,
        rule_set_id=str(version.rule_set_id),
        graph_id=str(graph_id),
        graph_read_only=True,
        projector_version=projector_version,
        projection=_projection_out(row),
        resolution=resolution.as_payload(),
    )


@router.post(
    "/api/rule-set-versions/{version_id}/graph/reconcile",
    response_model=GraphReconcileOut,
)
def reconcile_version_graph(
    version_id: uuid.UUID,
    dry_run: bool = Query(
        default=True,
        description="true 只报告（默认）；false 才重放修复（幂等，可重复执行）",
    ),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("graph.manage")),
) -> GraphReconcileOut:
    """版本图 reconcile：**唯一**可写 V2 图的入口（重放，不接受外部属性）。

    - ``dry_run=true``（默认）：只做"应有 vs 现状"的四条合取判据报告，零写入；
    - ``dry_run=false``：期望侧 MERGE 重放 + 精确删除多余节点/边，然后重新对账。
    """

    version = _load_version(db, ctx.tenant.id, version_id)
    report = versioned_graph_service.reconcile_version_graph(
        db,
        tenant_id=ctx.tenant.id,
        version_id=version.id,
        dry_run=bool(dry_run),
    )
    return GraphReconcileOut.model_validate(report)


@router.get(
    "/api/rule-set-versions/{version_id}/plan-census",
    response_model=PlanCensusOut,
)
def get_version_plan_census(
    version_id: uuid.UUID,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> PlanCensusOut:
    """版本的 plan-census + **legacy 不兼容清单**（C6 / R10 的数据契约）。

    E3.4 只做搬运：把 ``legacy_incompatible`` 写进 ``manifest.yaml`` 并在门禁分母里
    **显式扣除**——本端点不裁决门禁，只给可机械查询的事实。
    """

    version = _load_version(db, ctx.tenant.id, version_id)
    payload = versioned_graph_service.plan_census_for_version(
        db, tenant_id=ctx.tenant.id, version_id=version.id
    )
    return PlanCensusOut.model_validate(payload)


# ============================================================================
# ⑪ E3.4：双图 shadow 对比与切换门禁（Q5：新服务 + 3 个端点；**不新增 stage**）
# ============================================================================


def _compare_response(
    *,
    version_id: uuid.UUID,
    row: Any,
    report: Mapping[str, Any] | None,
) -> ProjectionCompareOut:
    payload = dict(report) if isinstance(report, Mapping) else None
    summary = projection_compare.report_summary(payload) if payload else {}
    return ProjectionCompareOut(
        version_id=str(version_id),
        stored=row is not None,
        comparison_id=str(row.id) if row is not None else None,
        gate_status=str(
            (row.gate_status if row is not None else None)
            or summary.get("gate_status")
            or projection_compare.GATE_INSUFFICIENT
        ),
        reason_code=(row.reason_code if row is not None else None) or summary.get("reason_code"),
        reason_codes=list(summary.get("reason_codes") or []),
        boundary=summary.get("boundary"),
        manifest_digest=(row.manifest_digest if row is not None else None)
        or summary.get("manifest_digest"),
        report_hash=(row.report_hash if row is not None else None) or summary.get("report_hash"),
        summary=summary,
        report=payload,
    )


@router.get(
    "/api/rule-set-versions/{version_id}/projection-compare",
    response_model=ProjectionCompareOut,
)
def get_projection_compare(
    version_id: uuid.UUID,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.view")),
) -> ProjectionCompareOut:
    """读取**已落库**的双图对比结论（门禁机械读取的就是这一行）。

    没有落库结论时 ``stored=false`` + ``gate_status=insufficient_data``——**不放行**。
    """

    version = _load_version(db, ctx.tenant.id, version_id)
    row = projection_compare.latest_comparison(
        db, tenant_id=ctx.tenant.id, version_id=version.id
    )
    report = dict(row.report) if row is not None and isinstance(row.report, Mapping) else None
    return _compare_response(version_id=version.id, row=row, report=report)


@router.post(
    "/api/rule-set-versions/{version_id}/projection-compare",
    response_model=ProjectionCompareOut,
)
def run_projection_compare(
    version_id: uuid.UUID,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("graph.manage")),
) -> ProjectionCompareOut:
    """跑一次双图对比并落库（**对比服务零写图**；Neo4j 不可达 ⇒ ``insufficient_data``）。"""

    version = _load_version(db, ctx.tenant.id, version_id)
    report = projection_compare.run_comparison(
        db,
        tenant_id=ctx.tenant.id,
        rule_set_id=version.rule_set_id,
        version_id=version.id,
    )
    row = projection_compare.persist_comparison(
        db,
        tenant_id=ctx.tenant.id,
        rule_set_id=version.rule_set_id,
        version_id=version.id,
        report=report,
        actor=str(ctx.user.id),
    )
    return _compare_response(version_id=version.id, row=row, report=dict(row.report))


@router.post(
    "/api/rule-set-versions/{version_id}/projection-compare/confirmations",
    response_model=ProjectionComparisonConfirmationResponse,
)
def confirm_projection_compare_diff(
    version_id: uuid.UUID,
    payload: ProjectionComparisonConfirmationRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("graph.manage")),
) -> ProjectionComparisonConfirmationResponse:
    """确认一条差异（决策落数据；只解除 ``unexplained`` 合取项，硬闸门不可解除）。"""

    version = _load_version(db, ctx.tenant.id, version_id)
    row = projection_compare.latest_comparison(
        db, tenant_id=ctx.tenant.id, version_id=version.id
    )
    if row is None or not isinstance(row.report, Mapping):
        raise HTTPException(status_code=404, detail="该版本还没有对比结论")
    report = projection_compare.apply_confirmations(
        row.report,
        [
            {
                "diff_id": payload.diff_id,
                "decision": payload.decision,
                "reason_code": payload.reason_code,
                "rationale": payload.rationale,
                "actor": str(ctx.user.id),
                "evidence_refs": payload.evidence_refs,
            }
        ],
    )
    row = projection_compare.persist_comparison(
        db,
        tenant_id=ctx.tenant.id,
        rule_set_id=version.rule_set_id,
        version_id=version.id,
        report=report,
        actor=str(ctx.user.id),
    )
    gate = report.get("gate") if isinstance(report.get("gate"), Mapping) else {}
    return ProjectionComparisonConfirmationResponse(
        version_id=str(version.id),
        comparison_id=str(row.id),
        gate_status=str(gate.get("status") or row.gate_status),
        reason_codes=list(gate.get("reason_codes") or []),
        unexplained_diff_total=int(gate.get("unexplained_diff_total") or 0),
        confirmations_total=len(report.get("confirmations") or []),
        report_hash=report.get("report_hash"),
        report=dict(report),
    )
