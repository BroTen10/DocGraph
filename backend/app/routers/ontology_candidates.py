# -*- coding: utf-8 -*-
"""本体候选治理路由（Task E2.6，Q4c/Q8）。

E2.6 把"人工直接维护全局别名表"的旧入口全部拆掉（4 个 DTO 去字段、merge 走 Resolution、
前端改只读），本路由是**新入口**：人只看候选、只提交裁决，数据变更由
:mod:`app.services.ontology_resolver` 生成。

- ``GET  /api/ontology-candidates``：只读列表（按 kind/status/来源过滤）；
- ``GET  /api/ontology-candidates/{id}``：只读详情（含召回候选与分量，看"为什么不是别的"）；
- ``POST /api/ontology-candidates/{id}/resolution``：三个动作
  ``undo`` / ``provide_term`` / ``reject``（闭集，传入其它值 422）。

权限沿用 ``rules.manage``（治理规则生命周期的同一批人）。**不提供**裸别名编辑。
"""

from __future__ import annotations

import logging
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..auth.dependencies import AuthContext, require_permission
from ..database import get_db
from ..models import OntologyCandidate
from ..services import ontology_resolver as onto

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/ontology-candidates", tags=["本体候选"])

#: 只读输出上限（防一次拉全表）。
MAX_PAGE_SIZE = 200


class OntologyCandidateOut(BaseModel):
    """候选行只读视图（含召回依据与裁决收据）。

    E6.3 C3 追加三个**服务端算出**的字段（前端不自算、不自选 top1）：

    - ``allowed_actions``：该状态下合法且可达的人工动作闭集（
      :func:`app.services.ontology_resolver.resolution_actions_for`）——前端按钮**逐字**取它；
    - ``recommended_canonical``：召回清单里的推荐规范名（``None`` = 没有可用候选，不编造）；
    - ``mode`` / ``shadow``：本租户的编译档（``off``/``shadow``/``live``）；``shadow`` ⇒ 只读。
    """

    id: str
    kind: str
    owner_name: str
    observed_name: str
    normalized_name: str
    status: str
    matched_canonical: str | None = None
    confidence: float = 0.0
    confidence_gap: float | None = None
    basis: str = "partial"
    recall_components: dict = {}
    recall_candidates: list = []
    evidence: list = []
    observation_count: int = 1
    distinct_source_count: int = 1
    collision_count: int = 0
    tombstone_hits: int = 0
    alias_written: bool = False
    promoted_alias: str | None = None
    source_kind: str
    source_ref: str | None = None
    confidence_version: str
    last_run_id: str | None = None
    resolution_id: str | None = None
    resolution_action: str | None = None
    resolver_type: str | None = None
    resolver_id: str | None = None
    rationale: dict = {}
    observed_at: str | None = None
    escalated_at: str | None = None
    resolved_at: str | None = None
    #: E6.3 契约
    allowed_actions: list[str] = []
    recommended_canonical: str | None = None
    mode: str = "off"
    shadow: bool = False


class OntologyCandidateListResponse(BaseModel):
    candidates: list[OntologyCandidateOut]
    total: int = 0
    escalated: int = 0
    #: 空列表也必须能渲染模式横幅 ⇒ 信封上也带档位（逐字，前端不猜）
    mode: str = "off"
    shadow: bool = False


class OntologyResolutionRequest(BaseModel):
    """人工裁决请求：**只给结论**，别名/绑定数据由服务生成。"""

    model_config = ConfigDict(extra="forbid")

    action: Literal["undo", "provide_term", "new_provisional", "reject", "request_sample"]
    #: ``provide_term`` 且给出规范名 ⇒ 并入该概念（**只认 active**）；
    #: ``new_provisional`` / ``request_sample`` 忽略本字段。
    canonical: str | None = Field(default=None, max_length=128)
    reason: str = Field(default="", max_length=240)
    resolver_id: str | None = Field(default=None, max_length=128)


class OntologyResolutionResponse(BaseModel):
    candidate: OntologyCandidateOut
    action: str
    status: str
    canonical: str | None = None
    removed: list[str] = []
    resolution_id: str | None = None
    #: ``request_sample`` 的累计请求次数（零知识资产写入；``status`` 不变）
    sample_request_count: int | None = None
    mode: str = "off"
    shadow: bool = False


def _to_out(row: OntologyCandidate, *, mode: str = "off") -> OntologyCandidateOut:
    def _iso(value) -> str | None:
        return value.isoformat() if value else None

    return OntologyCandidateOut(
        id=str(row.id),
        kind=row.kind,
        owner_name=row.owner_name or "",
        observed_name=row.observed_name,
        normalized_name=row.normalized_name,
        status=row.status,
        matched_canonical=row.matched_canonical,
        confidence=float(row.confidence or 0.0),
        confidence_gap=row.confidence_gap,
        basis=row.basis,
        recall_components=dict(row.recall_components or {}),
        recall_candidates=list(row.recall_candidates or []),
        evidence=list(row.evidence or []),
        observation_count=int(row.observation_count or 0),
        distinct_source_count=int(row.distinct_source_count or 0),
        collision_count=int(row.collision_count or 0),
        tombstone_hits=int(row.tombstone_hits or 0),
        alias_written=bool(row.alias_written),
        promoted_alias=row.promoted_alias,
        source_kind=row.source_kind,
        source_ref=row.source_ref,
        confidence_version=row.confidence_version,
        last_run_id=str(row.last_run_id) if row.last_run_id else None,
        resolution_id=str(row.resolution_id) if row.resolution_id else None,
        resolution_action=row.resolution_action,
        resolver_type=row.resolver_type,
        resolver_id=row.resolver_id,
        rationale=dict(row.rationale or {}),
        observed_at=_iso(row.observed_at),
        escalated_at=_iso(row.escalated_at),
        resolved_at=_iso(row.resolved_at),
        allowed_actions=list(onto.resolution_actions_for(row.status)),
        recommended_canonical=onto.recommended_canonical_for(row),
        mode=mode,
        shadow=mode == "shadow",
    )


def _ontology_mode(db: Session, tenant_id: uuid.UUID) -> str:
    """本租户的编译档（``rules.parser_v2_mode``；**零新 mode 键**）。"""

    return onto.ontology_mode_for_tenant(db, tenant_id)


def _shadow_gate(mode: str) -> None:
    """D7：``shadow`` 档**零知识资产写入**（§1.3）⇒ 本体裁决 409 ``ontology_write_disabled``。

    ``off`` 档**保持 E2.6 既有语义**（显式人工裁决仍可写）——这种不对称如实登记在
    Q9 / E8，不在本轮改。
    """

    if mode == "shadow":
        raise HTTPException(
            status_code=409,
            detail={
                "error": "ontology_write_disabled",
                "message": "shadow 档只读：本体裁决不写 live 注册表（§1.3 零知识资产写入）",
                "mode": mode,
            },
        )


def _load_candidate(db: Session, tenant_id: uuid.UUID, candidate_id: uuid.UUID) -> OntologyCandidate:
    row = (
        db.execute(
            select(OntologyCandidate).where(
                OntologyCandidate.id == candidate_id,
                OntologyCandidate.tenant_id == tenant_id,
            )
        )
        .scalars()
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="本体候选不存在")
    return row


@router.get("", response_model=OntologyCandidateListResponse)
def list_ontology_candidates(
    kind: str | None = Query(default=None, description="doc_type / check_intent / field"),
    status: str | None = Query(default=None, description="候选状态（8 值词表）"),
    escalated_only: bool = Query(default=False, description="只看需要人工裁决的候选"),
    limit: int = Query(default=50, ge=1, le=MAX_PAGE_SIZE),
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> OntologyCandidateListResponse:
    """列出本体候选（默认按最近观察倒序）。"""

    mode = _ontology_mode(db, ctx.tenant.id)
    stmt = select(OntologyCandidate).where(OntologyCandidate.tenant_id == ctx.tenant.id)
    if kind:
        stmt = stmt.where(OntologyCandidate.kind == kind)
    if status:
        stmt = stmt.where(OntologyCandidate.status == status)
    if escalated_only:
        stmt = stmt.where(OntologyCandidate.status == "escalated_collision")
    rows = list(
        db.execute(
            stmt.order_by(OntologyCandidate.updated_at.desc(), OntologyCandidate.observed_name)
            .limit(int(limit))
        ).scalars()
    )
    escalated = int(
        len(
            [
                row
                for row in db.execute(
                    select(OntologyCandidate).where(
                        OntologyCandidate.tenant_id == ctx.tenant.id,
                        OntologyCandidate.status == "escalated_collision",
                    )
                ).scalars()
            ]
        )
    )
    return OntologyCandidateListResponse(
        candidates=[_to_out(row, mode=mode) for row in rows],
        total=len(rows),
        escalated=escalated,
        mode=mode,
        shadow=mode == "shadow",
    )


@router.get("/{candidate_id}", response_model=OntologyCandidateOut)
def get_ontology_candidate(
    candidate_id: uuid.UUID,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> OntologyCandidateOut:
    """候选详情（含召回候选清单与五维分量）。"""

    mode = _ontology_mode(db, ctx.tenant.id)
    return _to_out(_load_candidate(db, ctx.tenant.id, candidate_id), mode=mode)


@router.post("/{candidate_id}/resolution", response_model=OntologyResolutionResponse)
def resolve_ontology_candidate(
    candidate_id: uuid.UUID,
    payload: OntologyResolutionRequest,
    db: Session = Depends(get_db),
    ctx: AuthContext = Depends(require_permission("rules.manage")),
) -> OntologyResolutionResponse:
    """人工裁决一个本体候选：五个动作
    ``undo`` / ``provide_term`` / ``new_provisional`` / ``reject`` / ``request_sample``。

    动作写成 Resolution（有对应 Finding 时走 E1.2 ``resolve_finding``，否则以候选行为收据），
    别名与字段清单由唯一写入器生成；**请求体不接受裸别名清单**。
    ``shadow`` 档 ⇒ **409 ``ontology_write_disabled`` 且零注册表写入**（D7）。
    """

    mode = _ontology_mode(db, ctx.tenant.id)
    _shadow_gate(mode)
    row = _load_candidate(db, ctx.tenant.id, candidate_id)
    resolver_id = payload.resolver_id or (
        str(getattr(ctx.user, "email", "") or getattr(ctx.user, "id", "") or "")
        or "human"
    )
    try:
        result = onto.apply_resolution(
            db,
            tenant_id=ctx.tenant.id,
            ontology_row=row,
            action=payload.action,
            canonical=payload.canonical,
            reason=payload.reason,
            resolver_type="human",
            resolver_id=resolver_id,
            actor_user_id=getattr(ctx.user, "id", None),
        )
    except Exception as exc:  # noqa: BLE001 - 契约类错误 409/422，其余 502
        db.rollback()
        code = str(getattr(exc, "code", "") or "")
        if code in {
            "ontology_resolution_action_unknown",
            "ontology_nothing_to_undo",
            "ontology_target_unknown",
            "ontology_target_rejected",
            "alias_write_denied",
        }:
            logger.info("本体裁决被拒: %s (%s)", exc, code)
            raise HTTPException(status_code=409, detail=f"{code}: {exc}")
        logger.warning("本体裁决失败: %s", exc, exc_info=True)
        raise HTTPException(status_code=502, detail="本体裁决写入失败")
    db.commit()
    db.refresh(row)
    return OntologyResolutionResponse(
        candidate=_to_out(row, mode=mode),
        action=str(result.get("action") or payload.action),
        status=str(result.get("status") or row.status),
        canonical=result.get("canonical") or row.matched_canonical,
        removed=[str(item) for item in (result.get("removed") or [])],
        resolution_id=str(result["resolution_id"]) if result.get("resolution_id") else None,
        sample_request_count=(
            int(result["sample_request_count"])
            if result.get("sample_request_count") is not None
            else None
        ),
        mode=mode,
        shadow=mode == "shadow",
    )
