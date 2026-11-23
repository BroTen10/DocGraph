# -*- coding: utf-8 -*-
"""修正知识族的 ORM 守卫（Task E7.2 / C1，E7.1 登记的两个必办件之一）。

与 ``migrations/correction_knowledge_v2`` 安装的 DB 触发器**双保险**：ORM 事件负责给出
可读错误并在**事务前**拦截，DB 触发器负责兜底（绕过 ORM 的 raw SQL 也拦得住）。

三条规则（E7.1 设计 + Lead Q8① 裁决）：

1. **事件永不 UPDATE**（``correction_events`` 是不可变事实；**维护上下文也不放行**）；
   DELETE **仅维护上下文**放行（E7.1 裁决：删租户/归档要用显式通道）。
2. **知识行状态流转合法**（:func:`app.models.correction_knowledge.can_transition_knowledge`）：
   旧值优先取 ``history.deleted``，否则回读数据库（同一工作单元内新建的行按声明状态）。
   本任务只产生 ``candidate``；``validated/active/…`` 归 E7.3。
3. **成员身份冻结**：``correction_knowledge_events`` 的 ``tenant_id/knowledge_id/event_id``
   INSERT 之后不可改，**只允许改 ``match_evidence``**（判同证据随复核更新）。
   两张知识表与成员行的 **DELETE 不拦**（E7.1 裁决它们可变，拦了就是静默变更契约）。

外加"不保存隐藏思维链"（D8）：本族 **6 个 JSONB 列**
（``correction_events.subject_ref/evidence_refs``、``correction_knowledge.exceptions/
evaluation/evidence_refs``、``correction_knowledge_events.match_evidence``）递归校验键黑名单，
命中即 :class:`~app.models.rule_lifecycle_guards.ChainOfThoughtPayloadError`。

**唯一的思维链判据是 import 来的**（``rule_lifecycle_guards.find_chain_of_thought_key``）：
这里**不复制第二份**词表或归一化实现（两处漂移 = 一处宽一处严，必然被绕过）。

**性能与兼容**：两个 ``before_flush`` 监听器只筛本族三个模型，其它对象立即 return，
对既有导入 / 审查 / 记账链路零影响。维护逃生口是会话级上下文
（``correction_knowledge_maintenance``），DB 侧对应
``SET LOCAL app.correction_knowledge_maintenance = 'on'``（仅当前事务有效）。
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import event, select, text
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from .correction_knowledge import (
    CORRECTION_EVENT_TABLE,
    CORRECTION_KNOWLEDGE_EVENT_TABLE,
    CORRECTION_KNOWLEDGE_TABLE,
    CORRECTION_MAINTENANCE_SETTING,
    CorrectionEvent,
    CorrectionKnowledge,
    CorrectionKnowledgeEvent,
    can_transition_knowledge,
)
from .rule_lifecycle_guards import (
    ChainOfThoughtPayloadError,
    find_chain_of_thought_key,
)

#: 会话级维护逃生口（与 DB 侧同名 GUC 对应）。
MAINTENANCE_INFO_KEY = "correction_knowledge_maintenance"

#: DB 侧同名的维护 GUC（事务级，见 migrations/correction_knowledge_v2）。
_DB_MAINTENANCE_SETTING = CORRECTION_MAINTENANCE_SETTING

logger = logging.getLogger(__name__)

#: **永不**允许 UPDATE 的模型（维护上下文也不放行）。
IMMUTABLE_MODELS: tuple[type, ...] = (CorrectionEvent,)

#: 本族受护模型集合（其余对象在监听器里第一行就 return）。
_GUARDED_MODEL_SET = frozenset(
    {CorrectionEvent, CorrectionKnowledge, CorrectionKnowledgeEvent}
)

#: 成员行 INSERT 之后**允许变更**的列（其余身份列一律冻结）。
MEMBERSHIP_MUTABLE_COLUMNS: tuple[str, ...] = ("match_evidence",)

#: 本族 JSONB 列（思维链黑名单的扫描面；**恰好 6 列**）。
JSONB_COLUMNS: dict[type, tuple[str, ...]] = {
    CorrectionEvent: ("subject_ref", "evidence_refs"),
    CorrectionKnowledge: ("exceptions", "evaluation", "evidence_refs"),
    CorrectionKnowledgeEvent: ("match_evidence",),
}


class ImmutableCorrectionEventError(RuntimeError):
    """试图修改（或非维护上下文删除）不可变的修正事件行。"""


# ============================================================================
# 维护上下文
# ============================================================================


@contextmanager
def correction_knowledge_maintenance(session: Session) -> Iterator[Session]:
    """开启会话级维护上下文（唯一允许删除不可变事件行的 ORM 通道）。

    同时（best-effort）在当前事务上 ``SET LOCAL app.correction_knowledge_maintenance = 'on'``，
    让 ORM 与 DB 两层逃生口一致；``commit()`` 之后 DB 侧窗口即结束（``SET LOCAL`` 是事务级的）。
    """

    previous = session.info.get(MAINTENANCE_INFO_KEY)
    session.info[MAINTENANCE_INFO_KEY] = True
    try:
        session.execute(text(f"SET LOCAL {_DB_MAINTENANCE_SETTING} = 'on'"))
    except Exception:  # pragma: no cover - 非 PG / 会话不可用时退化为纯 ORM 标志
        logger.debug("无法设置 %s（退化为纯 ORM 维护标志）", _DB_MAINTENANCE_SETTING)
    try:
        yield session
    finally:
        try:
            session.execute(text(f"SET LOCAL {_DB_MAINTENANCE_SETTING} = 'off'"))
        except Exception:  # pragma: no cover - 事务已中止时 SET LOCAL 已随回滚失效
            pass
        if previous is None:
            session.info.pop(MAINTENANCE_INFO_KEY, None)
        else:
            session.info[MAINTENANCE_INFO_KEY] = previous


def _in_maintenance(session: Session) -> bool:
    return bool(session.info.get(MAINTENANCE_INFO_KEY))


# ============================================================================
# 变更检测
# ============================================================================


def _changed_attr_keys(obj: Any, *, ignore=frozenset()) -> list[str]:
    """对象上发生变更的映射属性名（列与关系都算）。"""

    state = sa_inspect(obj)
    return [
        attr.key
        for attr in state.attrs
        if attr.key not in ignore and attr.history.has_changes()
    ]


def _fetch_status(session: Session, knowledge_id: Any) -> str | None:
    """绕过 ORM 租户过滤读状态单列（守卫必须看到真实行）。"""

    table = CorrectionKnowledge.__table__
    return session.execute(
        select(table.c.status).where(table.c.id == knowledge_id).limit(1),
        execution_options={"autoflush": False},
    ).scalar()


def _current_status(session: Session, row: CorrectionKnowledge) -> str | None:
    """**改动前**的状态（同一工作单元内新建的行用其声明状态；否则回读数据库）。"""

    if row in session.new:
        return row.status
    history = sa_inspect(row).attrs.status.history
    if history.has_changes() and history.deleted:
        return history.deleted[0]
    if row.id is None:  # pragma: no cover - 未落库且非新建（不可达的防御分支）
        return None
    return _fetch_status(session, row.id)


def _reject(message: str) -> None:
    raise ImmutableCorrectionEventError(f"correction_knowledge_immutable: {message}")


# ============================================================================
# 执法
# ============================================================================


def _check_update(session: Session, obj: Any, changes: list[str]) -> None:
    if isinstance(obj, IMMUTABLE_MODELS):
        # 修正事件只能追加：**维护上下文也不放行 UPDATE**
        _reject(
            f"{CORRECTION_EVENT_TABLE} 不允许修改（修正只能追加），"
            f"尝试修改列: {sorted(changes)}"
        )

    if isinstance(obj, CorrectionKnowledge) and "status" in changes:
        current = _current_status(session, obj)
        target = str(obj.status or "")
        if not can_transition_knowledge(current, target):
            _reject(
                f"{CORRECTION_KNOWLEDGE_TABLE} 状态流转非法："
                f"{current!r} → {target!r}"
            )

    if isinstance(obj, CorrectionKnowledgeEvent):
        illegal = sorted(set(changes) - set(MEMBERSHIP_MUTABLE_COLUMNS))
        if illegal:
            _reject(
                f"{CORRECTION_KNOWLEDGE_EVENT_TABLE} 成员身份冻结，"
                f"只允许修改 {list(MEMBERSHIP_MUTABLE_COLUMNS)}，"
                f"尝试修改列: {illegal}"
            )


def _check_delete(session: Session, obj: Any) -> None:
    if isinstance(obj, IMMUTABLE_MODELS) and not _in_maintenance(session):
        _reject(f"{CORRECTION_EVENT_TABLE} 不允许删除（修正只能追加；需显式维护上下文）")
    # 知识行与成员行**刻意不拦**（E7.1 裁决它们可变：退役是状态流转，删行是清理）


def immutability_watcher(session: Session, flush_context, instances) -> None:
    """``before_flush`` 监听器：只筛本族模型（其它对象零成本跳过）。"""

    for obj in session.dirty:
        if type(obj) not in _GUARDED_MODEL_SET:
            continue
        changes = _changed_attr_keys(obj, ignore=frozenset({"updated_at"}))
        if changes:
            _check_update(session, obj, changes)

    for obj in session.deleted:
        if type(obj) in _GUARDED_MODEL_SET:
            _check_delete(session, obj)


def jsonb_policy_watcher(session: Session, flush_context, instances) -> None:
    """``before_flush`` 监听器：本族 6 个 JSONB 列递归拒绝思维链键。"""

    for obj, is_new in (
        [(item, True) for item in session.new]
        + [(item, False) for item in session.dirty]
    ):
        attr_keys = JSONB_COLUMNS.get(type(obj))
        if not attr_keys:
            continue
        state = sa_inspect(obj)
        for attr_key in attr_keys:
            if not is_new and not state.attrs[attr_key].history.has_changes():
                continue
            hit = find_chain_of_thought_key(getattr(obj, attr_key))
            if hit is not None:
                raise ChainOfThoughtPayloadError(
                    f"correction_knowledge_chain_of_thought: "
                    f"{type(obj).__tablename__}.{attr_key} 命中思维链键 {hit}"
                    f"（只允许结构化 rationale/evidence，禁止隐藏思维链）"
                )


#: 导出处理器名（测试用 ``event.remove(...)`` 验证 DB 触发器独立生效）。
IMMUTABILITY_HANDLER = immutability_watcher
JSONB_POLICY_HANDLER = jsonb_policy_watcher


# ============================================================================
# 注册（import 即注册）
# ============================================================================


def register_correction_knowledge_guards() -> None:
    """幂等注册两个 ``before_flush`` 监听器。"""

    for handler in (IMMUTABILITY_HANDLER, JSONB_POLICY_HANDLER):
        if not event.contains(Session, "before_flush", handler):
            event.listen(Session, "before_flush", handler)


def is_registered() -> bool:
    return all(
        event.contains(Session, "before_flush", handler)
        for handler in (IMMUTABILITY_HANDLER, JSONB_POLICY_HANDLER)
    )


register_correction_knowledge_guards()


__all__ = [
    "IMMUTABILITY_HANDLER",
    "IMMUTABLE_MODELS",
    "JSONB_COLUMNS",
    "JSONB_POLICY_HANDLER",
    "MAINTENANCE_INFO_KEY",
    "MEMBERSHIP_MUTABLE_COLUMNS",
    "ImmutableCorrectionEventError",
    "correction_knowledge_maintenance",
    "immutability_watcher",
    "is_registered",
    "jsonb_policy_watcher",
    "register_correction_knowledge_guards",
]
