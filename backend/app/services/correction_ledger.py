# -*- coding: utf-8 -*-
"""人工修正账本：把"人改了什么"变成模型下次能读到的数据。

为什么需要它（见 docs/项目基线-智能优先原则.md）：
- 人工只该处理 **LLM 判不了**的部分，但修正不能"改完就丢"——不然同一类问题会反复找人；
- 修正只作为**数据**回灌给模型（提示词上下文），不在代码里为某次修正加分支；
- 同一类修正按签名累加命中次数：命中越高，回灌时越优先，也越能说明模型上次没学会。

已有相邻机制：`rule_parse_skill_service.learn_from_correction` 把修正写成 Skill 指令
（只覆盖规则文本/检查项/文件类型三个字段，且入口只有前端弹窗）。本服务是更底层的
通用账本：任何阶段、任何字段的人工修正都先记账，回灌时统一按数据预算裁剪。

Task E7.1（C2/C3）在这里落地两件事，**旧表与旧读者逐字不动**：

1. **双写**（`record_correction`）：旧 ``llm_corrections`` 仍按 ``signature`` 合并 ``hit_count``
   （逐字保留），同时**每次调用追加一行** ``correction_events``（不可变事实）。
   事件的插入包在 ``begin_nested()`` SAVEPOINT 里 ⇒ **事件写失败只回滚事件**，
   旧行与调用方的规则/结论更新照常提交（由**机制**保证，不是口头承诺）。
   写前做**纯 Python 校验**（归一 + ``applicability`` 闭集 + 两个指纹）⇒ 非法在**触库前**
   ``ValueError``，不让 PG 事务中毒。
2. **回灌改读事件**（C3，可独立回退）：两个 digest 在有事件行时按**一行一条事件**渲染
   （不再合并、不再丢业务原因），复发次数按 ``semantic_fingerprint`` 计；
   **没有事件行时走原实现的同一份渲染代码**（逐字节相同，旧数据永久可读）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import datetime
from typing import Any, Iterable, Optional

from sqlalchemy import case, exists, func, select
from sqlalchemy.orm import Session

from ..models import (
    CORRECTION_APPLICABILITY_VALUES,
    EVENT_FINGERPRINT_VERSION,
    SEMANTIC_FINGERPRINT_VERSION,
    CorrectionEvent,
    LlmCorrection,
    ReviewResult,
    ReviewTask,
    Rule,
    RuleIdentity,
    RuleRevision,
    RuleSetVersion,
    RuleSetVersionItem,
    event_fingerprint as build_event_fingerprint,
    semantic_fingerprint as build_semantic_fingerprint,
)

logger = logging.getLogger(__name__)

# 单条修正存的前后值上限（长文本截断，账本不做全文仓库）
MAX_VALUE_CHARS = 1500
# 回灌提示词的预算：条数与字符数都要小，避免稀释解析注意力
DEFAULT_DIGEST_LIMIT = 15
DEFAULT_DIGEST_MAX_CHARS = 1200
# 值在清单里的展示长度
DIGEST_VALUE_CHARS = 60
# 回灌白名单：只回放能提升"拆分规则"准确率的语义字段
REPLAY_FIELDS: tuple[str, ...] = (
    "doc_type",
    "check_category",
    "scenario",
    "tolerance",
    "structure",
    "scope",
    "intents",
    "rule_text",
    # 图谱/规则结构里的人工修正（点号 = structure 内的路径）
    "structure.condition",
    "structure.exceptions",
    "structure.assertion.operator",
)

_FIELD_LABELS = {
    "doc_type": "文件类型",
    "check_category": "检查项",
    "scenario": "业务场景",
    "tolerance": "容差",
    "structure": "规则结构",
    "scope": "适用范围",
    "intents": "检查意图",
    "rule_text": "规则文本",
    "structure.condition": "规则条件",
    "structure.exceptions": "规则例外",
    "structure.assertion.operator": "比较算子",
}

# 判定结论的中文名（人工纠正清单用）
_VERDICT_LABELS = {
    "pass": "通过",
    "fail": "不通过",
    "unverifiable": "无法核验",
}


def _text(value: Any) -> str:
    """把任意值稳定地序列化成可比较、可存储的文本。"""
    if value is None:
        return ""
    if isinstance(value, str):
        raw = value
    else:
        try:
            raw = json.dumps(value, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            raw = str(value)
    return raw.strip()[:MAX_VALUE_CHARS]


def _signature(scope: str, rule_set_id: Any, field: str, before: str, after: str) -> str:
    raw = "|".join([scope, str(rule_set_id or ""), field, before, after])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _short(value: str, limit: int = DIGEST_VALUE_CHARS) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


#: 人工改判的适用范围在**旧表 context** 里的固定前缀（``review_service._judge_correction_context``
#: 生成：``适用范围：<值>；…``）。E7.1 起适用范围在事件行里是**结构化列**，
#: 提示词渲染时单列一行，因此这段自由文本前缀不再重复占用字符预算（否则规则摘要被挤掉，
#: 见 E6.5 的登记项）。**只在逐字精确匹配时移除**——不匹配就原样渲染，零信息损失。
APPLICABILITY_PREFIX = "适用范围："


def _normalized_applicability(applicability: Any) -> Optional[str]:
    """归一并校验适用范围（**闭集**，单一真源 ``models.correction_knowledge``）。

    **触库前**调用：非法值直接 ``ValueError``（PG 事务中毒的代价远高于一次参数校验）。
    空串/空白视为"未声明"（``None``），与 ``review_service`` 的口径一致。
    """

    if applicability is None:
        return None
    cleaned = str(applicability).strip()
    if not cleaned:
        return None
    if cleaned not in CORRECTION_APPLICABILITY_VALUES:
        raise ValueError(
            f"非法适用范围: {applicability}"
            f"（应为 {list(CORRECTION_APPLICABILITY_VALUES)}）"
        )
    return cleaned


def _context_without_applicability(context: str, applicability: Optional[str]) -> str:
    """去掉**本仓自产**的适用范围前缀（逐字精确匹配；不匹配则原样返回）。"""

    if not applicability:
        return context
    prefix = f"{APPLICABILITY_PREFIX}{applicability}；"
    if context.startswith(prefix):
        return context[len(prefix) :]
    return context


def _get_tenant_row(db: Session, model: Any, row_id: Any, tenant_id: uuid.UUID) -> Any:
    """按主键取行并核对租户（跨租户一律视为不存在）。"""

    if row_id is None:
        return None
    row = db.get(model, row_id)
    if row is None or getattr(row, "tenant_id", None) != tenant_id:
        return None
    return row


def _resolve_rule_refs(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    rule_set_id: Optional[uuid.UUID],
    target_type: Optional[str],
    target_id: Optional[uuid.UUID],
    rule_set_version_id: Optional[uuid.UUID] = None,
    rule_identity_id: Optional[uuid.UUID] = None,
    rule_revision_id: Optional[uuid.UUID] = None,
) -> dict[str, Optional[uuid.UUID]]:
    """**best-effort** 回填规则引用（Task E7.1 / Q8④）：失败退化为 NULL 并 log。

    刻意"尽力而为"：修正记账是**旁路**，任何解析失败都不该影响主流程，也不该让一次修正
    因为没有版本号而丢失。可解析的路径：``rule`` 直接给；``review_result`` 经
    ``rule_id`` 与审查任务固定的 ``rule_set_version_id``（E3.3）间接给；
    ``rule_identity`` 按 ``(rule_set_id, rule_no)`` **唯一**匹配；``rule_revision``
    按已发布/已固定版本里属于该 identity 的成员**唯一**匹配。多义（匹配到多个）一律 NULL。
    """

    refs: dict[str, Optional[uuid.UUID]] = {
        "rule_set_id": rule_set_id,
        "rule_set_version_id": rule_set_version_id,
        "rule_identity_id": rule_identity_id,
        "rule_revision_id": rule_revision_id,
    }
    try:
        rule = None
        pinned_version_id = rule_set_version_id
        if target_type == "rule":
            rule = _get_tenant_row(db, Rule, target_id, tenant_id)
        elif target_type == "review_result":
            result_row = _get_tenant_row(db, ReviewResult, target_id, tenant_id)
            if result_row is not None:
                rule = _get_tenant_row(db, Rule, result_row.rule_id, tenant_id)
                task_row = _get_tenant_row(db, ReviewTask, result_row.task_id, tenant_id)
                if task_row is not None and pinned_version_id is None:
                    pinned_version_id = task_row.rule_set_version_id
        if rule is not None and refs["rule_set_id"] is None:
            refs["rule_set_id"] = rule.rule_set_id
        resolved_rule_set_id = refs["rule_set_id"]
        if resolved_rule_set_id is None:
            return refs

        if refs["rule_identity_id"] is None and rule is not None:
            identities = (
                db.execute(
                    select(RuleIdentity).where(
                        RuleIdentity.tenant_id == tenant_id,
                        RuleIdentity.rule_set_id == resolved_rule_set_id,
                        RuleIdentity.rule_no == rule.rule_no,
                    )
                )
                .scalars()
                .all()
            )
            if len(identities) == 1:
                refs["rule_identity_id"] = identities[0].id

        if refs["rule_set_version_id"] is None:
            version = _get_tenant_row(
                db, RuleSetVersion, pinned_version_id, tenant_id
            )
            if version is None:
                version = (
                    db.execute(
                        select(RuleSetVersion)
                        .where(
                            RuleSetVersion.tenant_id == tenant_id,
                            RuleSetVersion.rule_set_id == resolved_rule_set_id,
                            RuleSetVersion.status == "published",
                        )
                        .order_by(RuleSetVersion.version_no.desc())
                        .limit(1)
                    )
                    .scalars()
                    .first()
                )
            if version is not None:
                refs["rule_set_version_id"] = version.id

        if refs["rule_revision_id"] is None and refs["rule_identity_id"] is not None:
            revision_ids = (
                db.execute(
                    select(RuleSetVersionItem.rule_revision_id).where(
                        RuleSetVersionItem.tenant_id == tenant_id,
                        RuleSetVersionItem.rule_set_id == resolved_rule_set_id,
                        RuleSetVersionItem.rule_revision_id.isnot(None),
                    )
                )
                .scalars()
                .all()
            )
            matched = [
                revision
                for revision in (
                    _get_tenant_row(db, RuleRevision, revision_id, tenant_id)
                    for revision_id in set(revision_ids)
                )
                if revision is not None
                and revision.rule_identity_id == refs["rule_identity_id"]
            ]
            if len(matched) == 1:
                refs["rule_revision_id"] = matched[0].id
    except Exception:  # pragma: no cover - 记账是旁路，解析失败绝不外溢
        logger.warning("规则引用回填失败（引用退化为 NULL，不影响记账）", exc_info=True)
        return {
            "rule_set_id": rule_set_id,
            "rule_set_version_id": rule_set_version_id,
            "rule_identity_id": rule_identity_id,
            "rule_revision_id": rule_revision_id,
        }
    return refs


def _append_event(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    scope: str,
    field: str,
    before_text: str,
    after_text: str,
    doc_type: Optional[str],
    check_category: Optional[str],
    applicability: Optional[str],
    context: Any,
    note: Optional[str],
    semantic: str,
    event_fp: str,
    subject_ref: dict,
    rule_refs: dict,
    legacy_correction_id: uuid.UUID,
    evidence_refs: Any,
    by_user_id: Optional[uuid.UUID],
    now: datetime,
) -> None:
    """在 **SAVEPOINT** 内追加一行不可变事件（Task E7.1 / Q8③）。

    ``begin_nested()`` 的意义是机械的：事件插入（含约束冲突、触发器拒绝、连接异常）
    失败时**只回滚事件**，外层事务里的旧账本行与规则/结论更新照常提交。
    """

    try:
        with db.begin_nested():
            db.add(
                CorrectionEvent(
                    tenant_id=tenant_id,
                    scope=scope,
                    field=field,
                    before=before_text,
                    after=after_text,
                    doc_type=doc_type,
                    check_category=check_category,
                    applicability=applicability,
                    context=_text(context) if context else None,
                    human_rationale=_text(note) if note else None,
                    semantic_fingerprint=semantic,
                    event_fingerprint=event_fp,
                    fingerprint_version=SEMANTIC_FINGERPRINT_VERSION,
                    event_fingerprint_version=EVENT_FINGERPRINT_VERSION,
                    rule_set_id=rule_refs.get("rule_set_id"),
                    rule_set_version_id=rule_refs.get("rule_set_version_id"),
                    rule_identity_id=rule_refs.get("rule_identity_id"),
                    rule_revision_id=rule_refs.get("rule_revision_id"),
                    legacy_correction_id=legacy_correction_id,
                    subject_ref=dict(subject_ref or {}),
                    evidence_refs=list(evidence_refs or []),
                    created_by=by_user_id,
                    occurred_at=now,
                    created_at=now,
                )
            )
            db.flush()
    except Exception:  # 事件写失败只回滚事件（SAVEPOINT），旧行与主流程不受影响
        logger.warning("修正事件记账失败（不影响旧账本与主流程）", exc_info=True)


def record_correction(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    scope: str,
    field: str,
    before: Any,
    after: Any,
    rule_set_id: Optional[uuid.UUID] = None,
    target_type: Optional[str] = None,
    target_id: Optional[uuid.UUID] = None,
    doc_type: Optional[str] = None,
    context: Any = None,
    note: Optional[str] = None,
    by_user_id: Optional[uuid.UUID] = None,
    applicability: Any = None,
    check_category: Optional[str] = None,
    rule_set_version_id: Optional[uuid.UUID] = None,
    rule_identity_id: Optional[uuid.UUID] = None,
    rule_revision_id: Optional[uuid.UUID] = None,
    evidence_refs: Any = None,
    rule_refs: Optional[dict] = None,
) -> Optional[LlmCorrection]:
    """记录一条人工修正；同类修正累加 hit_count，并**每次追加一行事件**。无实际变化时返回 None。

    只 flush 不 commit：跟随调用方的事务（规则更新失败时不应留下半条账）。

    Task E7.1 / Q8：① 先做纯 Python 校验与指纹（**触库前**，非法 ``applicability`` ⇒
    ``ValueError``）；② 旧表逻辑**逐字保留**；③ 事件行在 ``begin_nested()`` SAVEPOINT 内插入
    （事件失败只回滚事件）；④ **每次调用都追加一行**（旧表命中合并也追加）⇒
    事件行数 = 修正发生次数 = E7.3 的 recurrence 真值。

    ``rule_refs``：批量入口（``record_field_changes``）解析一次后传入，避免每个字段重复解析。
    """

    before_text, after_text = _text(before), _text(after)
    if before_text == after_text:
        return None

    # ① 写前纯 Python 校验（归一 + 闭集 + 两个指纹）——**任何一次触库之前**
    applicability_value = _normalized_applicability(applicability)
    semantic = build_semantic_fingerprint(
        scope=scope,
        field=field,
        doc_type=doc_type,
        check_category=check_category,
        applicability=applicability_value,
        before=before_text,
        after=after_text,
    )
    subject_ref = {
        "target_type": target_type or "",
        "target_id": str(target_id or ""),
    }
    event_fp = build_event_fingerprint(
        semantic_fingerprint_value=semantic,
        subject_ref=subject_ref,
        human_rationale=note,
    )
    if rule_refs is None:
        rule_refs = _resolve_rule_refs(
            db,
            tenant_id,
            rule_set_id=rule_set_id,
            target_type=target_type,
            target_id=target_id,
            rule_set_version_id=rule_set_version_id,
            rule_identity_id=rule_identity_id,
            rule_revision_id=rule_revision_id,
        )

    signature = _signature(scope, rule_set_id, field, before_text, after_text)
    now = datetime.now()
    row = db.execute(
        select(LlmCorrection).where(
            LlmCorrection.tenant_id == tenant_id,
            LlmCorrection.signature == signature,
        )
    ).scalars().first()
    if row is not None:
        row.hit_count += 1
        row.last_seen = now
        if context and not row.context:
            row.context = _text(context)
        if note:
            row.note = _text(note)
        db.flush()
    else:
        row = LlmCorrection(
            tenant_id=tenant_id,
            scope=scope,
            signature=signature,
            rule_set_id=rule_set_id,
            target_type=target_type,
            target_id=target_id,
            doc_type=doc_type,
            field=field,
            before=before_text,
            after=after_text,
            context=_text(context) if context else None,
            note=_text(note) if note else None,
            hit_count=1,
            created_by=by_user_id,
            first_seen=now,
            last_seen=now,
        )
        db.add(row)
        db.flush()

    # ③④ 每次调用都追加一行事件（含上面的"命中合并"分支）
    _append_event(
        db,
        tenant_id=tenant_id,
        scope=scope,
        field=field,
        before_text=before_text,
        after_text=after_text,
        doc_type=doc_type,
        check_category=check_category,
        applicability=applicability_value,
        context=context,
        note=note,
        semantic=semantic,
        event_fp=event_fp,
        subject_ref=subject_ref,
        rule_refs=rule_refs,
        legacy_correction_id=row.id,
        evidence_refs=evidence_refs,
        by_user_id=by_user_id,
        now=now,
    )
    return row


def record_field_changes(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    scope: str,
    changes: dict[str, tuple[Any, Any]],
    exclude: Iterable[str] = ("defects", "provenance"),
    **kwargs: Any,
) -> int:
    """按"字段 → (旧值, 新值)"批量记录，返回真正记下的条数。

    `exclude` 里的字段不记账（缺陷清单、溯源等大块结构化数据与解析质量无关）。

    Task E7.1：规则引用**只解析一次**（同一批字段属于同一条规则），随 ``rule_refs`` 透传。
    """

    skip = set(exclude or ())
    saved = 0
    rule_refs = kwargs.pop("rule_refs", None)
    if rule_refs is None:
        # 显式传入的引用（``rule_set_version_id`` / ``rule_identity_id`` / ``rule_revision_id``）
        # 必须一起交给 ``_resolve_rule_refs``：它**以显式值为先**，只补 None
        # （E7.1 审查登记项：早先版本只传三个键 ⇒ 显式引用被无声忽略）。
        rule_refs = _resolve_rule_refs(
            db,
            tenant_id,
            rule_set_id=kwargs.get("rule_set_id"),
            target_type=kwargs.get("target_type"),
            target_id=kwargs.get("target_id"),
            rule_set_version_id=kwargs.get("rule_set_version_id"),
            rule_identity_id=kwargs.get("rule_identity_id"),
            rule_revision_id=kwargs.get("rule_revision_id"),
        )
    for field, (before, after) in changes.items():
        if field in skip:
            continue
        if record_correction(
            db,
            tenant_id,
            scope=scope,
            field=field,
            before=before,
            after=after,
            rule_refs=rule_refs,
            **kwargs,
        ) is not None:
            saved += 1
    return saved


def _event_recurrence(
    db: Session,
    tenant_id: uuid.UUID,
    *conditions: Any,
) -> dict[str, int]:
    """按 ``semantic_fingerprint`` 统计复发次数（**真正的 recurrence**，不是合并计数）。"""

    rows = db.execute(
        select(
            CorrectionEvent.semantic_fingerprint,
            func.count(CorrectionEvent.id),
        )
        .where(CorrectionEvent.tenant_id == tenant_id, *conditions)
        .group_by(CorrectionEvent.semantic_fingerprint)
    ).all()
    return {fingerprint: int(count) for fingerprint, count in rows}


def _recent_events(
    db: Session,
    tenant_id: uuid.UUID,
    *conditions: Any,
    limit: int,
    rule_set_id: Optional[uuid.UUID] = None,
) -> list[CorrectionEvent]:
    """最近的事件行（与旧实现的 ``limit * 3`` 取候选区间同口径）。

    ``rule_set_id`` 给定时，**该规则集的事件先在取窗内排前**（与旧实现"本规则集的修正优先"
    同口径）：否则某规则集的修正在大量它集事件面前会连候选窗口都进不去。
    """

    order_by: list[Any] = []
    if rule_set_id is not None:
        order_by.append(
            case((CorrectionEvent.rule_set_id == rule_set_id, 0), else_=1)
        )
    order_by.extend([CorrectionEvent.created_at.desc(), CorrectionEvent.id.desc()])
    return list(
        db.execute(
            select(CorrectionEvent)
            .where(CorrectionEvent.tenant_id == tenant_id, *conditions)
            .order_by(*order_by)
            .limit(max(limit * 3, limit))
        )
        .scalars()
        .all()
    )


def _same_rule_set(rule_set_id: Optional[uuid.UUID], row_rule_set_id: Any) -> int:
    """旧实现 ``_rank`` 的第一维：命中所属规则集 = 0（排前），否则 1。"""

    return 0 if (rule_set_id and row_rule_set_id == rule_set_id) else 1


def _order_by_recurrence(
    events: list[CorrectionEvent],
    recurrence: dict[str, int],
    rule_set_id: Optional[uuid.UUID] = None,
) -> list[CorrectionEvent]:
    """**本规则集优先** → 复发次数高的优先 → 最近发生的优先。

    第一维与旧实现 ``_rank`` 的 ``same_set`` 逐字同义（E7.1 审查打回项 1：事件路径曾丢掉它，
    导致正在导入的规则集的修正被其它规则集的事件挤出清单）。
    """

    return sorted(
        events,
        key=lambda event: (
            _same_rule_set(rule_set_id, event.rule_set_id),
            -int(recurrence.get(event.semantic_fingerprint, 0)),
            -(event.created_at.timestamp() if event.created_at else 0.0),
        ),
    )


def _applicability_line(applicability: Optional[str]) -> str:
    """适用范围**独立一行**（E6.5 登记：它不该挤掉规则摘要的字符预算）。"""

    if not applicability:
        return ""
    return f"\n  - {APPLICABILITY_PREFIX}{applicability}"


# ----------------------------------------------------------------------------
# 旧行的单行渲染与排序：**回退路径与并集路径共用同一份代码**（防两处漂移）
# ----------------------------------------------------------------------------


def _legacy_correction_line(row: LlmCorrection) -> str:
    """旧 ``llm_corrections`` 行在"规则解析"清单里的那一行（与 E7.1 之前逐字相同）。"""

    label = _FIELD_LABELS.get(row.field, row.field)
    prefix = f"[{row.doc_type}] " if row.doc_type else ""
    line = (
        f"- {prefix}{label}：把「{_short(row.before)}」改为「{_short(row.after)}」"
        f"（人工修正 {row.hit_count} 次"
    )
    # 带上适用范围（规则原文摘要）：只说"把 A 改成 B"模型无法判断这条口径适用于哪类规则
    context = _short(row.context or "", 50)
    if context:
        line += f"；适用示例：{context}"
    line += "）"
    return line


def _legacy_judge_line(row: LlmCorrection, context_chars: int) -> str:
    """旧 ``llm_corrections`` 行在"统一判定"清单里的那一行（与 E7.1 之前逐字相同）。"""

    before = _VERDICT_LABELS.get(row.before, row.before)
    after = _VERDICT_LABELS.get(row.after, row.after)
    context = _short(row.context, context_chars)
    line = f"- 人工把「{before}」纠正为「{after}」"
    if context:
        line += f"：{context}"
    line += f"（人工纠正 {row.hit_count} 次）"
    return line


def _legacy_correction_rank(
    row: LlmCorrection, rule_set_id: Optional[uuid.UUID]
) -> tuple[int, int, float]:
    """与 ```_legacy_corrections_digest`` 的 ``_rank`` 逐字同义（本规则集 → 命中次数 → 最近）。"""

    last_seen = row.last_seen.timestamp() if row.last_seen else 0.0
    return (
        _same_rule_set(rule_set_id, row.rule_set_id),
        -int(row.hit_count or 0),
        -last_seen,
    )


def _shadowed_by_event() -> Any:
    """``EXISTS``：该旧行**已被某条事件指向**（双写产物 ⇒ 由事件行代表，不再重复渲染）。"""

    return exists().where(CorrectionEvent.legacy_correction_id == LlmCorrection.id)


def _legacy_correction_rows(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: Optional[uuid.UUID],
    *,
    limit: int,
    fields: Iterable[str],
    unshadowed_only: bool = False,
) -> list[LlmCorrection]:
    """旧表候选行（已按 ``_legacy_correction_rank`` 排序）。

    ``unshadowed_only=True``：只取**没有事件指向**的旧行 —— 这是"按**行**切换粒度"的关键：
    某租户一旦产生事件，升级前的旧行**不会整片消失**（E7.1 审查打回项 2）。
    """

    stmt = select(LlmCorrection).where(
        LlmCorrection.tenant_id == tenant_id,
        LlmCorrection.field.in_(tuple(fields)),
    )
    if unshadowed_only:
        stmt = stmt.where(~_shadowed_by_event())
    rows = list(
        db.execute(
            stmt.order_by(LlmCorrection.hit_count.desc(), LlmCorrection.last_seen.desc())
            .limit(max(limit * 3, limit))
        )
        .scalars()
        .all()
    )
    return sorted(rows, key=lambda row: _legacy_correction_rank(row, rule_set_id))


def _legacy_judge_rows(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    limit: int,
    unshadowed_only: bool = False,
) -> list[LlmCorrection]:
    """判定侧旧表候选行（``scope='review_judge'`` / ``field='result'``）。"""

    stmt = select(LlmCorrection).where(
        LlmCorrection.tenant_id == tenant_id,
        LlmCorrection.scope == "review_judge",
        LlmCorrection.field == "result",
    )
    if unshadowed_only:
        stmt = stmt.where(~_shadowed_by_event())
    rows = list(
        db.execute(
            stmt.order_by(LlmCorrection.hit_count.desc(), LlmCorrection.last_seen.desc())
            .limit(max(limit * 3, limit))
        )
        .scalars()
        .all()
    )
    return sorted(rows, key=lambda row: _legacy_correction_rank(row, None))


def corrections_digest(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: Optional[uuid.UUID] = None,
    *,
    limit: int = DEFAULT_DIGEST_LIMIT,
    max_chars: int = DEFAULT_DIGEST_MAX_CHARS,
    fields: Iterable[str] = REPLAY_FIELDS,
) -> str:
    """生成给"规则解析"提示词用的紧凑修正清单（空字符串 = 没有可回灌的修正）。

    Task E7.1 / Q8b：**有事件行时读事件**——一行一条事件（不再按旧签名合并，
    业务原因不再被首写者覆盖），``（人工修正 N 次）`` 换成按 ``semantic_fingerprint``
    统计的**真实复发次数**；适用范围单列一行；**本规则集（``rule_set_id``）的事件优先**
    （与旧实现 ``same_set`` 同口径）。**没有事件行时**走原实现的同一份渲染代码。

    并集（E7.1 审查打回项 2）：事件行之后追加**没有事件指向的旧行**（``NOT EXISTS``）——
    切换粒度是**按行**的，升级前的旧行不会因为"换了个记账方式"就再也不回灌；
    已被事件指向的旧行不重复渲染（避免同一修正出现两次）。
    """

    field_tuple = tuple(fields)
    events = _recent_events(
        db,
        tenant_id,
        CorrectionEvent.field.in_(field_tuple),
        limit=limit,
        rule_set_id=rule_set_id,
    )
    if not events:
        return _legacy_corrections_digest(
            db,
            tenant_id,
            rule_set_id,
            limit=limit,
            max_chars=max_chars,
            fields=fields,
        )

    recurrence = _event_recurrence(
        db, tenant_id, CorrectionEvent.field.in_(field_tuple)
    )
    lines: list[str] = []
    used = 0
    for event in _order_by_recurrence(events, recurrence, rule_set_id)[:limit]:
        label = _FIELD_LABELS.get(event.field, event.field)
        prefix = f"[{event.doc_type}] " if event.doc_type else ""
        context = _short(
            _context_without_applicability(event.context or "", event.applicability), 50
        )
        line = (
            f"- {prefix}{label}：把「{_short(event.before)}」改为「{_short(event.after)}」"
            f"（人工修正 {int(recurrence.get(event.semantic_fingerprint, 1))} 次"
        )
        if context:
            line += f"；适用示例：{context}"
        line += "）"
        extra = _applicability_line(event.applicability)
        if used + len(line) + len(extra) > max_chars:
            break
        lines.append(line + extra)
        used += len(line) + len(extra)

    remaining = limit - len(lines)
    if remaining > 0:
        for row in _legacy_correction_rows(
            db,
            tenant_id,
            rule_set_id,
            limit=limit,
            fields=field_tuple,
            unshadowed_only=True,
        )[:remaining]:
            line = _legacy_correction_line(row)
            if used + len(line) > max_chars:
                break
            lines.append(line)
            used += len(line)
    return "\n".join(lines)


def _legacy_corrections_digest(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: Optional[uuid.UUID] = None,
    *,
    limit: int = DEFAULT_DIGEST_LIMIT,
    max_chars: int = DEFAULT_DIGEST_MAX_CHARS,
    fields: Iterable[str] = REPLAY_FIELDS,
) -> str:
    """**E7.1 之前的原实现**（渲染逐字保留）：无事件行时读旧 ``llm_corrections``。

    排序：本规则集的修正优先 → 命中次数高 → 最近发生；按字符预算截断。
    """

    rows = _legacy_correction_rows(
        db, tenant_id, rule_set_id, limit=limit, fields=fields
    )
    if not rows:
        return ""

    lines: list[str] = []
    used = 0
    for row in rows[:limit]:
        line = _legacy_correction_line(row)
        if used + len(line) > max_chars:
            break
        lines.append(line)
        used += len(line)
    return "\n".join(lines)


def judge_corrections_digest(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    limit: int = 8,
    max_chars: int = 900,
    context_chars: int = 60,
) -> str:
    """生成给"统一判定"提示词用的人工纠正清单（空字符串 = 没有）。

    Task E7.1 / Q8b：**有事件行时读事件**——一行一条事件（同向但业务原因不同的纠正
    **各自成行**，不再被首写者覆盖），``（人工纠正 N 次）`` 按 ``semantic_fingerprint``
    统计复发；适用范围**独立一行**（不再从 ``context_chars`` 预算里抢字符，
    规则摘要因此不再被挤掉）。**没有事件行时**走原实现的同一份渲染代码；
    事件行之后并集追加**没有事件指向的旧行**（按行切换粒度，同 ``corrections_digest``）。
    """

    events = _recent_events(
        db,
        tenant_id,
        CorrectionEvent.scope == "review_judge",
        CorrectionEvent.field == "result",
        limit=limit,
    )
    if not events:
        return _legacy_judge_corrections_digest(
            db, tenant_id, limit=limit, max_chars=max_chars, context_chars=context_chars
        )

    recurrence = _event_recurrence(
        db,
        tenant_id,
        CorrectionEvent.scope == "review_judge",
        CorrectionEvent.field == "result",
    )
    lines: list[str] = []
    used = 0
    for event in _order_by_recurrence(events, recurrence)[:limit]:
        before = _VERDICT_LABELS.get(event.before, event.before)
        after = _VERDICT_LABELS.get(event.after, event.after)
        context = _short(
            _context_without_applicability(event.context or "", event.applicability),
            context_chars,
        )
        line = f"- 人工把「{before}」纠正为「{after}」"
        if context:
            line += f"：{context}"
        rationale = _short(event.human_rationale or "", context_chars)
        if rationale:
            line += f"；人工理由：{rationale}"
        line += f"（人工纠正 {int(recurrence.get(event.semantic_fingerprint, 1))} 次）"
        extra = _applicability_line(event.applicability)
        if used + len(line) + len(extra) > max_chars:
            break
        lines.append(line + extra)
        used += len(line) + len(extra)

    remaining = limit - len(lines)
    if remaining > 0:
        for row in _legacy_judge_rows(
            db, tenant_id, limit=limit, unshadowed_only=True
        )[:remaining]:
            line = _legacy_judge_line(row, context_chars)
            if used + len(line) > max_chars:
                break
            lines.append(line)
            used += len(line)
    return "\n".join(lines)


def _legacy_judge_corrections_digest(
    db: Session,
    tenant_id: uuid.UUID,
    *,
    limit: int = 8,
    max_chars: int = 900,
    context_chars: int = 60,
) -> str:
    """**E7.1 之前的原实现**（渲染逐字保留）：无事件行时读旧 ``llm_corrections``。

    一行一条："人工把「不通过」纠正为「通过」：<规则/问题摘要>（人工纠正 N 次）"。
    模型据此理解本租户的口径，而不是让 Python 为每种情形写一条判定规则。
    """

    rows = _legacy_judge_rows(db, tenant_id, limit=limit)
    if not rows:
        return ""

    lines: list[str] = []
    used = 0
    for row in rows[:limit]:
        line = _legacy_judge_line(row, context_chars)
        if used + len(line) > max_chars:
            break
        lines.append(line)
        used += len(line)
    return "\n".join(lines)
