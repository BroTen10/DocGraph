# -*- coding: utf-8 -*-
"""字段绑定沉淀（Field Binding）——让审查运行时自己校准两个词表。

背景（判定架构 P2）：

规则侧词表（"报销金额"、"部门负责人签字"）与单据侧词表（"报销金额（元）"、
"审批签字"）由两次独立的 LLM 调用生成，过去靠人工登记别名（document_types.field_aliases）
来对齐；每遇到一个新场景就要改代码/改配置。

本模块把"大模型在判定时已经做出的正确绑定"沉淀成数据：

1. 每次**验证通过**的判定，其 citations/bindings 里的等价映射记入 field_bindings
   （doc_type, rule_field, doc_key, kind），命中次数累加；
2. 命中次数达到阈值且未冲突 → 自动升级为该文档类型的弱别名（写进 document_types.field_aliases）；
   高风险或冲突的绑定停在 observed，等人工在「文档类型」页确认；
3. role_signature 类绑定（"部门负责人签字" ← "审批签字" 值里的角色）作为**学到的角色映射**
   供审查引擎读取——同一个新场景第二次出现时，系统已经认识它。

这样"打补丁"变成"沉淀数据"：代码不再随场景增长，知识随使用增长。
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import DocumentType, FieldBinding, OntologyCandidate
from .doc_normalizer import normalize_field_name

logger = logging.getLogger(__name__)

# 绑定类型：字段别名 / 签字角色映射
BINDING_KINDS = ("alias", "role_signature")
# 自动升级为别名的默认命中阈值（可由设置覆盖）
DEFAULT_PROMOTE_THRESHOLD = 3

#: ⑤ 冲突绑定裁决的**适用范围**闭集（Q4 裁决）：引擎唯一读取的粒度是**文档类型**。
#: 传 ``rule`` / ``cluster`` 等更细粒度 ⇒ 契约错误 ``binding_scope_unsupported``
#: （**引擎无法兑现就绝不静默写一个被忽略的范围**；更细粒度归 E7.1）。
BINDING_SCOPES: tuple[str, ...] = ("doc_type",)
BINDING_SCOPE_DEFAULT: str = "doc_type"

#: ``promote_bindings`` 静默路径（D6/Q5）的**跳过原因码**：知识没落库必须可观测。
SKIP_CONFLICT: str = "conflict_group"
SKIP_OWNER_MISSING: str = "owner_row_missing"
SKIP_EXISTING_DIFFERS: str = "existing_mapping_differs"


class BindingResolutionError(Exception):
    """⑤ 冲突绑定裁决的契约错误（机读码 + 建议 HTTP 状态；收件箱据此映射）。"""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        status_code: int = 422,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message or code)
        self.code = str(code)
        self.message = str(message or code)
        self.status_code = int(status_code)
        self.details: dict[str, Any] = dict(details or {})


def _norm(value: Any) -> str:
    return normalize_field_name(value)


def record_bindings(
    db: Optional[Session],
    tenant_id: Optional[uuid.UUID],
    doc_type: Any,
    bindings: Iterable[dict],
    *,
    rule_id: Optional[str] = None,
    doc_name: Optional[str] = None,
) -> int:
    """记录/累加绑定。Returns 新增或更新的条数。

    bindings 形如 [{"rule_field": "报销金额", "doc_key": "报销金额（元）", "kind": "alias"}]
    """
    if db is None or tenant_id is None:
        return 0
    doc_type_name = _norm(doc_type)
    if not doc_type_name:
        return 0
    touched = 0
    now = datetime.now()
    for item in bindings:
        if not isinstance(item, dict):
            continue
        rule_field = _norm(item.get("rule_field"))
        doc_key = _norm(item.get("doc_key"))
        kind = str(item.get("kind") or "alias").strip()
        if kind not in BINDING_KINDS:
            kind = "alias"
        if not rule_field or not doc_key or rule_field == doc_key:
            continue  # 同名不是绑定（没有新知识）
        row = db.execute(
            select(FieldBinding).where(
                FieldBinding.tenant_id == tenant_id,
                FieldBinding.doc_type == doc_type_name,
                FieldBinding.rule_field == rule_field,
                FieldBinding.doc_key == doc_key,
                FieldBinding.kind == kind,
            )
        ).scalars().first()
        if row is None:
            row = FieldBinding(
                tenant_id=tenant_id,
                doc_type=doc_type_name,
                rule_field=rule_field,
                doc_key=doc_key,
                kind=kind,
                evidence_count=1,
                status="observed",
                sample_doc=doc_name,
                sample_value=str(item.get("value") or "")[:200] or None,
                rule_ids=[rule_id] if rule_id else [],
            )
            db.add(row)
        else:
            row.evidence_count = int(row.evidence_count or 0) + 1
            row.last_seen = now
            if rule_id and rule_id not in list(row.rule_ids or []):
                row.rule_ids = list(row.rule_ids or []) + [rule_id]
        touched += 1
    if touched:
        db.flush()
    return touched


class ConflictGroups:
    """冲突绑定的**分组视图**（判据的唯一实现处；E6.1 C2 收口，E6.3 并入注册表别名）。

    - 分组键 ``(doc_type, doc_key)``：同一个单据侧键被映射到**多个** ``rule_field``；
    - **E6.3 起注册表别名也是"一条声明"**（D6/Q5）：``document_types.field_aliases`` 里已有的
      不同指向 ⇒ 同样算冲突并进收件箱，而不是让 ``promote_bindings`` 静默 ``continue``；
      注册表现有指向由 :func:`registry_claims` 单独读出（收件箱的 ``registry_alias`` 字段）；
    - ``rows`` 是把分组扁平化后的绑定行（:func:`find_conflicts` 的返回值来源）；
    - ``truncated`` / ``scanned`` 供 E6.1 收件箱**如实上报**"每源 top-K 截断"。
    """

    def __init__(
        self,
        groups: dict[tuple[str, str], tuple[FieldBinding, ...]],
        *,
        truncated: bool = False,
        scanned: int = 0,
    ) -> None:
        self._groups = groups
        self.truncated = bool(truncated)
        self.scanned = int(scanned)

    def __iter__(self):
        return iter(self._groups)

    def __len__(self) -> int:
        return len(self._groups)

    def __getitem__(self, key: tuple[str, str]) -> tuple[FieldBinding, ...]:
        return self._groups[key]

    def __contains__(self, key: object) -> bool:
        return key in self._groups

    def keys(self):
        return self._groups.keys()

    def values(self):
        return self._groups.values()

    def items(self):
        return self._groups.items()

    @property
    def rows(self) -> tuple[FieldBinding, ...]:
        return tuple(row for rows in self._groups.values() for row in rows)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<ConflictGroups groups={len(self._groups)} truncated={self.truncated}>"


def registry_claims(
    db: Session, tenant_id: uuid.UUID, doc_types: Iterable[str]
) -> dict[tuple[str, str], str]:
    """读 ``document_types.field_aliases`` 的现有指向（只读；**一次查表，零 N+1**）。

    返回 ``{(doc_type, doc_key): rule_field}``；``{"field": x, "aggregate": SUM}`` 形态取 ``field``。
    取不到就是没有声明（**不编造**）。
    """

    names = sorted({str(item) for item in doc_types if str(item or "").strip()})
    if not names:
        return {}
    claims: dict[tuple[str, str], str] = {}
    rows = db.execute(
        select(DocumentType).where(
            DocumentType.tenant_id == tenant_id, DocumentType.name.in_(names)
        )
    ).scalars()
    for row in rows:
        for doc_key, value in dict(row.field_aliases or {}).items():
            canonical = (
                value.get("field") if isinstance(value, Mapping) else value
            )
            canonical = normalize_field_name(canonical)
            if canonical:
                claims[(str(row.name), str(doc_key))] = canonical
    return claims


def conflict_groups(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    limit: int | None = None,
    snapshot_at: datetime | None = None,
) -> ConflictGroups:
    """按 ``(doc_type, doc_key)`` 分组找出冲突绑定（**唯一判据实现**）。

    ``limit`` 截断的是**分组数**（收件箱每源 top-K 的口径）；``snapshot_at`` 让翻页
    不受新插入影响（只取 ``last_seen <= snapshot_at`` 的行）。

    E6.3（D6/Q5）：**注册表别名并入判据**——同一 ``doc_key`` 上"绑定行声明的 rule_field"
    与"``field_aliases`` 里已登记的指向"不一致时同样算冲突 ⇒ 该组进 ③ 收件箱由人裁决，
    而不再被 ``promote_bindings`` 静默跳过（旧行为：知识没落库且不可观测）。
    """

    stmt = select(FieldBinding).where(
        FieldBinding.tenant_id == tenant_id,
        FieldBinding.kind == "alias",
        FieldBinding.status != "rejected",
    )
    if snapshot_at is not None:
        stmt = stmt.where(FieldBinding.last_seen <= snapshot_at)
    rows = list(db.execute(stmt).scalars())
    by_key: dict[tuple[str, str], list[FieldBinding]] = {}
    for row in rows:
        by_key.setdefault((str(row.doc_type), str(row.doc_key)), []).append(row)
    claims = registry_claims(db, tenant_id, {key[0] for key in by_key})
    conflicted: dict[tuple[str, str], tuple[FieldBinding, ...]] = {}
    for key, value in by_key.items():
        # "声明" = 绑定行给出的 rule_field ∪ 注册表别名当前指向（并入判据，见 docstring）
        declared = {str(item.rule_field) for item in value}
        claim = claims.get(key)
        if claim:
            declared.add(claim)
        if len(declared) > 1:
            conflicted[key] = tuple(
                sorted(value, key=lambda item: (str(item.rule_field), str(item.id)))
            )
    ordered = {
        key: conflicted[key]
        for key in sorted(conflicted, key=lambda pair: (pair[0], pair[1]))
    }
    truncated = False
    if limit is not None and len(ordered) > int(limit):
        ordered = dict(list(ordered.items())[: int(limit)])
        truncated = True
    return ConflictGroups(ordered, truncated=truncated, scanned=len(rows))


def find_conflicts(db: Session, tenant_id: uuid.UUID) -> list[FieldBinding]:
    """找出冲突绑定：同一个 (doc_type, doc_key) 被映射到多个 rule_field。

    判据**单一定义**在 :func:`conflict_groups`（E6.1 C2 收口；本函数只做扁平化）。
    """

    return list(conflict_groups(db, tenant_id).rows)


#: 可写入别名的模式（**本体写入只在 live 发生**；``None`` = 调用方未声明，按旧行为写）。
WRITE_MODES: tuple[str, ...] = ("live",)


def plan_binding_promotions(
    rows: Iterable[FieldBinding],
    *,
    threshold: int,
    conflicted: Iterable[tuple[str, str]] = (),
) -> tuple[tuple[FieldBinding, str, str], ...]:
    """**纯函数**：按"已达阈值 + 无冲突"从绑定行推导可晋升清单。

    返回 ``((行, doc_key, rule_field), ...)``——这份推导结果是唯一写入器的
    ``authorized`` 集合来源：授权由**服务依据数据判据**给出，不是调用方自报
    （否则闸门形同虚设）。
    """

    conflict_set = {(str(a), str(b)) for a, b in conflicted}
    planned: list[tuple[FieldBinding, str, str]] = []
    for row in rows:
        if (str(row.doc_type), str(row.doc_key)) in conflict_set:
            continue
        if int(row.evidence_count or 0) < int(threshold):
            continue
        if not str(row.rule_field or "").strip() or not str(row.doc_key or "").strip():
            continue
        planned.append((row, str(row.doc_key), str(row.rule_field)))
    return tuple(planned)


def existing_owner_names(
    db: Session, tenant_id: uuid.UUID, names: Iterable[str]
) -> set[str]:
    """这些 ``doc_type`` 里**注册行真实存在**的那些（归属行缺失是 D6 的静默路径之一）。"""

    wanted = sorted({str(item) for item in names if str(item or "").strip()})
    if not wanted:
        return set()
    rows = db.execute(
        select(DocumentType.name).where(
            DocumentType.tenant_id == tenant_id, DocumentType.name.in_(wanted)
        )
    ).scalars()
    return {str(item) for item in rows}


def _skip_entry(row: FieldBinding, reason: str) -> dict[str, Any]:
    return {
        "binding_id": str(row.id),
        "doc_type": str(row.doc_type),
        "doc_key": str(row.doc_key),
        "rule_field": str(row.rule_field),
        "evidence_count": int(row.evidence_count or 0),
        "reason": reason,
    }


def binding_promotion_skips(
    rows: Iterable[FieldBinding],
    *,
    threshold: int,
    conflicted: Iterable[tuple[str, str]] = (),
    owner_names: Iterable[str] | None = None,
    existing_mappings: Mapping[tuple[str, str], str] | None = None,
) -> tuple[dict[str, Any], ...]:
    """**纯函数**：把 ``promote_bindings`` 的**三处静默路径**变成可观测的跳过明细（D6/Q5）。

    只报"本该晋升却没落库"的三类原因（每类一个机读码）：

    - ``conflict_group``：该 ``(doc_type, doc_key)`` 是冲突组（含并入的注册表别名声明）；
    - ``owner_row_missing``：归属文档类型行不存在（``owner_names`` 给了才判）；
    - ``existing_mapping_differs``：``field_aliases`` 已有**别的**指向（交给人工）。
      **如实标注（复审登记）**：注册表别名并入 ``conflict_groups`` 判据之后，生产路径上这种
      行会**先**被 ``conflict_group`` 命中（两者同源、同一次 DB 状态）⇒ 本码在
      ``promote_bindings`` 里**不可达**，只有显式传入更窄 ``conflicted`` 的调用方才命中它。
      保留它是因为"注册表已有别的指向"仍是一条**独立可判**的事实（纯函数契约 + 单测钉住），
      而生产侧该事实由 ③ 收件箱的 ``source_ref.registry_alias`` 如实呈现。

    **达阈值之前**的行不算"被丢弃"（它们是"证据还在累积"，按设计不晋升）⇒ 不在此列。
    ``owner_names=None`` / ``existing_mappings=None`` = 调用方未提供该维事实 ⇒ 不判该维。
    """

    conflict_set = {(str(a), str(b)) for a, b in conflicted}
    owners = None if owner_names is None else {str(item) for item in owner_names}
    existing = (
        {}
        if existing_mappings is None
        else {(str(a), str(b)): str(c) for (a, b), c in existing_mappings.items()}
    )
    skipped: list[dict[str, Any]] = []
    for row in rows:
        key = (str(row.doc_type), str(row.doc_key))
        if key in conflict_set:
            skipped.append(_skip_entry(row, SKIP_CONFLICT))
            continue
        if owners is not None and (not owners or str(row.doc_type) not in owners):
            skipped.append(_skip_entry(row, SKIP_OWNER_MISSING))
            continue
        claimed = existing.get(key)
        if claimed and claimed != str(row.rule_field):
            skipped.append(_skip_entry(row, SKIP_EXISTING_DIFFERS))
    return tuple(skipped)


def promote_bindings(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    threshold: Optional[int] = None,
    mode: Optional[str] = None,
    skipped: Optional[list[dict]] = None,
) -> list[dict]:
    """把达到阈值的绑定升级为该文档类型的别名。Returns 升级明细。

    E2.6 收口（Q8）：
    - 别名写入走**唯一写入器** ``apply_alias_mutation``，``authorized`` 由
      :func:`plan_binding_promotions` 从"阈值 + 无冲突"判据推导（不是调用方自报）；
    - ``mode`` 非 live（``off`` / ``shadow`` / ``canary``）时**一律不写**：影子档必须
      "零知识资产写入"（§1.3）。``mode=None`` = 调用方未声明模式，保持旧行为（写），
      生产调用方应显式传 ``ontology_resolver.ontology_mode_for_tenant(...)``。

    E6.3（D6/Q5）：``skipped`` 是**加性 keyword-only 出参**（默认 ``None`` ⇒ 既有调用方
    零变化）。传入 list 时，把三处"本该晋升却没落库"的明细写进去（见
    :func:`binding_promotion_skips`），供 ``review_judge`` 记进既有键 ``bindings_dropped``。
    """

    if db is None or tenant_id is None:
        return []
    threshold = int(threshold or DEFAULT_PROMOTE_THRESHOLD)
    if mode is not None and str(mode) not in WRITE_MODES:
        logger.info(
            "字段绑定升级跳过（mode=%s 非 live，影子/关闭档不写知识资产）", mode
        )
        return []
    conflicted = {(r.doc_type, r.doc_key) for r in find_conflicts(db, tenant_id)}
    rows = list(
        db.execute(
            select(FieldBinding).where(
                FieldBinding.tenant_id == tenant_id,
                FieldBinding.kind == "alias",
                FieldBinding.status == "observed",
                FieldBinding.evidence_count >= threshold,
            )
        ).scalars()
    )
    # 授权集合 = 服务自己按判据推导出来的可晋升清单（唯一写入器的 authorized）
    plan = plan_binding_promotions(rows, threshold=threshold, conflicted=conflicted)
    authorized = {(doc_key, rule_field) for _row, doc_key, rule_field in plan}
    promoted: list[dict] = []
    touched_types: dict[str, DocumentType] = {}
    if skipped is not None:
        # 可观测性：**先**算出"本该晋升却被跳过"的明细（含归属行缺失/已有不同映射）
        skipped.extend(
            binding_promotion_skips(
                rows,
                threshold=threshold,
                conflicted=conflicted,
                owner_names=existing_owner_names(
                    db, tenant_id, {str(row.doc_type) for row in rows}
                ),
                existing_mappings=registry_claims(
                    db, tenant_id, {str(row.doc_type) for row in rows}
                ),
            )
        )
    for row, doc_key, rule_field in plan:
        dt = touched_types.get(row.doc_type)
        if dt is None:
            dt = db.execute(
                select(DocumentType).where(
                    DocumentType.tenant_id == tenant_id,
                    DocumentType.name == row.doc_type,
                )
            ).scalars().first()
            if dt is None:
                continue
            touched_types[row.doc_type] = dt
        existing = normalize_field_name(dict(dt.field_aliases or {}).get(doc_key))
        if existing and existing != rule_field:
            continue  # 已有不同映射，交给人工
        if existing == rule_field:
            row.status = "confirmed"
            row.promoted_at = datetime.now()
            continue
        from .ontology_resolver import apply_alias_mutation

        apply_alias_mutation(
            db,
            row=dt,
            kind="field",
            additions=((doc_key, rule_field),),
            origin="binding_promotion",
            resolver_type="system",
            authorized=authorized,
        )
        row.status = "confirmed"
        row.promoted_at = datetime.now()
        promoted.append(
            {
                "doc_type": row.doc_type,
                "doc_key": doc_key,
                "rule_field": rule_field,
                "evidence_count": row.evidence_count,
            }
        )
        logger.info(
            "字段绑定自动升级为别名：%s「%s」→「%s」（命中 %d 次）",
            row.doc_type,
            doc_key,
            rule_field,
            row.evidence_count,
        )
    if promoted:
        db.flush()
    return promoted


def _binding_claim_rows(
    db: Session, tenant_id: uuid.UUID, *, doc_type: str, doc_key: str
) -> list[FieldBinding]:
    """该 ``(doc_type, doc_key)`` 上**仍在竞争**的别名绑定行（``rejected`` 已出局）。"""

    return list(
        db.execute(
            select(FieldBinding).where(
                FieldBinding.tenant_id == tenant_id,
                FieldBinding.doc_type == doc_type,
                FieldBinding.doc_key == doc_key,
                FieldBinding.kind == "alias",
                FieldBinding.status != "rejected",
            )
        ).scalars()
    )


def resolve_binding_conflict(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    doc_type: Any,
    doc_key: Any,
    rule_field: Any,
    scope: str | None = None,
    rationale: Mapping[str, Any] | None = None,
    resolver_type: str = "human",
    resolver_id: str | None = None,
    actor_user_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """⑤ 人裁决一条字段绑定冲突（**复用唯一写入器，不做第二套写路径**）。

    铁律（Q2/Q4）：人只提交"选谁 + 适用范围 + 理由"，数据变更全部由本函数生成：

    1. **适用范围**：``scope`` 只接受 ``"doc_type"`` / 缺省（引擎唯一读取的粒度）；
       传 ``"rule"`` / ``"cluster"`` ⇒ ``BindingResolutionError("binding_scope_unsupported", 422)``
       ——**引擎无法兑现就绝不静默写一个被忽略的范围**；
    2. **收据**：``ontology_resolver.open_resolution_receipt``（幂等 + 撞唯一键重查）——
       人工作业落成一行可审计的 Resolution 身份（kind=field 的候选行）；
    3. **写入**：``apply_alias_mutation(origin="resolution")`` 写
       ``document_types.field_aliases[doc_key] = rule_field``（**唯一写入器**，过闸门）；
    4. **例外 = 负绑定**：输家行 ``status='rejected'``（既有列 / 既有读侧语义）——
       ``conflict_groups`` / ``promote_bindings`` / ``learned_role_fields`` 都排除它；
       **只针对本 ``doc_key``，不对文档类型全局静音**：新增第三个 ``rule_field`` 会再次入箱；
    5. **联动收敛**：收据行（可能复用"被编译器观测过"的 field 候选行）上同身份的
       escalated Finding 一并走 :func:`~app.services.ontology_resolver.resolve_linked_finding`
       收为 ``human_resolved`` ⇒ ① 收件箱不再要求人**再判一次**同一件事。

    返回升级明细（含 ``excluded`` 输家与 ``resolution_id``）。
    """

    if db is None or tenant_id is None:  # pragma: no cover - 调用方契约
        raise BindingResolutionError("binding_write_unavailable", "没有可写的会话", status_code=503)
    normalized_scope = str(scope or BINDING_SCOPE_DEFAULT).strip() or BINDING_SCOPE_DEFAULT
    if normalized_scope not in BINDING_SCOPES:
        raise BindingResolutionError(
            "binding_scope_unsupported",
            f"适用范围 {normalized_scope!r} 引擎无法兑现（只支持 {list(BINDING_SCOPES)}）；"
            "更细粒度（按规则/按簇例外）尚未实现，绝不静默写一个被忽略的范围",
            status_code=422,
            details={"scope": normalized_scope, "supported": list(BINDING_SCOPES)},
        )
    type_name = _norm(doc_type)
    key_name = _norm(doc_key)
    chosen = _norm(rule_field)
    if not type_name or not key_name or not chosen:
        raise BindingResolutionError(
            "binding_candidate_unknown",
            "doc_type / doc_key / rule_field 都必须非空",
            status_code=422,
            details={"doc_type": type_name, "doc_key": key_name, "rule_field": chosen},
        )
    owner = db.execute(
        select(DocumentType).where(
            DocumentType.tenant_id == tenant_id, DocumentType.name == type_name
        )
    ).scalars().first()
    if owner is None:
        raise BindingResolutionError(
            "binding_doc_type_unknown",
            f"文档类型 {type_name!r} 不存在：字段别名没有可写的归属行",
            status_code=404,
            details={"doc_type": type_name},
        )
    claims = _binding_claim_rows(db, tenant_id, doc_type=type_name, doc_key=key_name)
    candidates = {str(row.rule_field) for row in claims}
    registered = registry_claims(db, tenant_id, [type_name]).get((type_name, key_name))
    if registered:
        candidates.add(registered)
    if chosen not in candidates:
        raise BindingResolutionError(
            "binding_candidate_unknown",
            f"选中的 rule_field {chosen!r} 不在该冲突组的候选 {sorted(candidates)} 内",
            status_code=422,
            details={"candidates": sorted(candidates)},
        )

    from .ontology_resolver import ObservedRef, apply_alias_mutation, open_resolution_receipt

    receipt = open_resolution_receipt(
        db,
        tenant_id=tenant_id,
        # 身份与本体侧同一套 fold 口径：doc_key 归一后作 observed_name，owner 作归属
        observed=ObservedRef(
            kind="field",
            observed_name=key_name,
            owner_name=type_name,
            source_kind="human_request",
            ref_id="binding_conflict",
        ),
        run_id=None,
    )
    mutation = apply_alias_mutation(
        db,
        row=owner,
        kind="field",
        additions=((key_name, chosen),),
        origin="resolution",
        resolution_id=receipt.id,
        resolver_type=resolver_type,
        authorized=((key_name, chosen),),
    )
    excluded: list[dict[str, Any]] = []
    confirmed: list[str] = []
    for row in claims:
        if str(row.rule_field) == chosen:
            row.status = "confirmed"
            row.promoted_at = datetime.now()
            confirmed.append(str(row.id))
            continue
        row.status = "rejected"
        excluded.append(
            {
                "binding_id": str(row.id),
                "rule_field": str(row.rule_field),
                "evidence_count": int(row.evidence_count or 0),
                "status": "rejected",
            }
        )
    summary = str((rationale or {}).get("summary") or "").strip() or (
        f"binding conflict resolved: {type_name}.{key_name} -> {chosen}"
    )
    receipt.status = "merged"
    receipt.matched_canonical = chosen
    receipt.matched_registry_id = getattr(owner, "id", None)
    receipt.resolution_action = "provide_term"
    receipt.resolver_type = resolver_type
    receipt.resolver_id = resolver_id
    receipt.resolved_at = datetime.now(timezone.utc).replace(tzinfo=None)
    receipt.rationale = {
        **dict(receipt.rationale or {}),
        # R2：本事件登记为 E7.1 的输入（不另起存储）
        "binding_conflict": {
            "doc_type": type_name,
            "doc_key": key_name,
            "rule_field": chosen,
            "scope": normalized_scope,
            "candidates": sorted(candidates),
            "summary": summary[:240],
            "decided_by": resolver_id or resolver_type,
        },
        "exceptions": excluded,
    }
    db.flush()
    # 5. **联动收敛**（复审阻塞项）：收据可能就是"被编译器观测过"的那条 field 候选行，
    #    它带着同身份的 escalated Finding。不收掉它 ⇒ ① 收件箱仍要人**再判一次**，
    #    与"同一类修正第二次不再需要人"直接冲突。复用本体侧既有入口（唯一写路径）。
    from .ontology_resolver import resolve_linked_finding

    resolve_linked_finding(
        db,
        tenant_id=tenant_id,
        ontology_row=receipt,
        action="provide_term",
        rationale={"summary": summary},
        resolver_type=resolver_type,
        resolver_id=resolver_id,
        actor_user_id=actor_user_id,
    )
    db.flush()
    return {
        "status": "merged",
        "canonical": chosen,
        "doc_type": type_name,
        "doc_key": key_name,
        "scope": normalized_scope,
        "resolution_id": str(receipt.id),
        "candidate_id": str(receipt.id),
        "finding_resolution_id": (
            str(receipt.resolution_id) if receipt.resolution_id else None
        ),
        "excluded": excluded,
        "confirmed_binding_ids": confirmed,
        "added": dict(mutation.get("added") or {}),
        "rationale": dict(receipt.rationale or {}),
    }


def undo_binding_conflict(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    receipt_id: uuid.UUID,
    rationale: Mapping[str, Any] | None = None,
    resolver_type: str = "human",
    resolver_id: str | None = None,
) -> dict[str, Any]:
    """撤销一次 ⑤ 裁决（需求 ⑦ 的退出路径）：删回别名 + **赢家与输家都复原**。

    只在**同一租户**、且收据行确实是本模块写出的绑定裁决（``resolution_action ==
    "provide_term"`` 且 ``kind == "field"``）时可撤销；否则 ``binding_nothing_to_undo``。
    删除一律放行（唯一写入器的既有语义）；**绝不删概念 / 绝不删绑定行**。

    复审修正：旧实现只把 ``rationale.exceptions`` 里的输家改回 ``observed``，**赢家仍留
    ``confirmed``**（而它的别名已经被删掉）⇒ 状态与数据不自洽（一个"已确认"的绑定指向
    一个不存在的别名）。现在两边都回到 ``observed``。
    """

    receipt = db.execute(
        select(OntologyCandidate).where(
            OntologyCandidate.tenant_id == tenant_id,
            OntologyCandidate.id == receipt_id,
        )
    ).scalars().first()
    if receipt is None:
        raise BindingResolutionError(
            "binding_receipt_unknown", "绑定裁决收据不存在", status_code=404
        )
    if str(receipt.kind) != "field" or str(receipt.resolution_action or "") != "provide_term":
        raise BindingResolutionError(
            "binding_nothing_to_undo",
            "该收据不是字段绑定冲突裁决，无可撤销",
            status_code=409,
            details={"kind": str(receipt.kind), "action": receipt.resolution_action},
        )
    type_name = str(receipt.owner_name or "")
    key_name = str(receipt.observed_name or "")
    owner = db.execute(
        select(DocumentType).where(
            DocumentType.tenant_id == tenant_id, DocumentType.name == type_name
        )
    ).scalars().first()
    removed: list[str] = []
    if owner is not None and key_name:
        from .ontology_resolver import apply_alias_mutation

        result = apply_alias_mutation(
            db,
            row=owner,
            kind="field",
            removals=(key_name,),
            origin="resolution",
            resolution_id=receipt.id,
            resolver_type=resolver_type,
        )
        removed = list(result.get("removed") or [])
    restored: list[str] = []
    for entry in list(dict(receipt.rationale or {}).get("exceptions") or []):
        binding_id = str((entry or {}).get("binding_id") or "")
        if not binding_id:
            continue
        row = db.execute(
            select(FieldBinding).where(
                FieldBinding.tenant_id == tenant_id, FieldBinding.id == uuid.UUID(binding_id)
            )
        ).scalars().first()
        if row is None:
            continue
        row.status = "observed"
        row.promoted_at = None
        restored.append(binding_id)
    # 赢家也复原：别名已删，若它仍留 ``confirmed`` 就是"已确认却指向不存在别名"的不自洽态
    winner_restored: list[str] = []
    conflict = dict(dict(receipt.rationale or {}).get("binding_conflict") or {})
    chosen = str(conflict.get("rule_field") or receipt.matched_canonical or "")
    if chosen:
        winner = db.execute(
            select(FieldBinding).where(
                FieldBinding.tenant_id == tenant_id,
                FieldBinding.doc_type == type_name,
                FieldBinding.doc_key == key_name,
                FieldBinding.kind == "alias",
                FieldBinding.rule_field == chosen,
            )
        ).scalars().first()
        if winner is not None and str(winner.status) == "confirmed":
            winner.status = "observed"
            winner.promoted_at = None
            winner_restored.append(str(winner.id))
    receipt.status = "provisional_active"
    receipt.alias_written = False
    receipt.promoted_alias = None
    receipt.resolution_action = "undo"
    receipt.resolver_type = resolver_type
    receipt.resolver_id = resolver_id
    receipt.rationale = {
        **dict(receipt.rationale or {}),
        "undo": {
            "summary": str((rationale or {}).get("summary") or "binding conflict undone")[:240],
            "removed": removed,
            "restored_binding_ids": restored,
            "winner_restored_binding_ids": winner_restored,
        },
    }
    db.flush()
    return {
        "status": "provisional_active",
        "removed": removed,
        "restored_binding_ids": restored,
        "winner_restored_binding_ids": winner_restored,
        "doc_type": type_name,
        "doc_key": key_name,
        "candidate_id": str(receipt.id),
    }


def learned_role_fields(db: Session, tenant_id: uuid.UUID, doc_type: Any) -> dict[str, str]:
    """学到的签字角色映射：{角色: 单据字段名}（供审查引擎解析角色签字）。"""
    if db is None or tenant_id is None:
        return {}
    name = _norm(doc_type)
    if not name:
        return {}
    rows = db.execute(
        select(FieldBinding).where(
            FieldBinding.tenant_id == tenant_id,
            FieldBinding.doc_type == name,
            FieldBinding.kind == "role_signature",
            FieldBinding.status != "rejected",
        )
    ).scalars()
    out: dict[str, str] = {}
    for row in rows:
        # rule_field 形如 "部门负责人签字"，doc_key 形如 "审批签字"
        role = row.rule_field
        for suffix in ("签字", "签名", "签署", "签批", "审批", "盖章", "用印"):
            if role.endswith(suffix) and len(role) > len(suffix):
                role = role[: -len(suffix)]
                break
        if role:
            out.setdefault(role, row.doc_key)
    return out


def list_bindings(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    doc_type: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 200,
) -> list[FieldBinding]:
    stmt = select(FieldBinding).where(FieldBinding.tenant_id == tenant_id)
    if doc_type:
        stmt = stmt.where(FieldBinding.doc_type == normalize_field_name(doc_type))
    if status:
        stmt = stmt.where(FieldBinding.status == status)
    stmt = stmt.order_by(FieldBinding.last_seen.desc()).limit(limit)
    return list(db.execute(stmt).scalars())


def binding_metrics(db: Session, tenant_id: uuid.UUID) -> dict:
    rows = list(
        db.execute(
            select(FieldBinding).where(FieldBinding.tenant_id == tenant_id)
        ).scalars()
    )
    return {
        "total": len(rows),
        "confirmed": sum(1 for r in rows if r.status == "confirmed"),
        "observed": sum(1 for r in rows if r.status == "observed"),
        "role_signature": sum(1 for r in rows if r.kind == "role_signature"),
    }
