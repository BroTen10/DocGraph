# -*- coding: utf-8 -*-
"""规则生命周期不可变守卫（Task E1.1 的 ORM 层执法）。

与 ``migrations/rule_lifecycle_v2`` 安装的 DB 触发器**双保险**：ORM 事件负责给出
可读错误与事务前拦截，DB 触发器负责兜底（绕过 ORM 的 raw SQL 也拦得住）。

三条规则（docs/DocGraph智能规则与证据架构重构-开发任务拆解.md E1.1、计划 §4）：

1. ``rule_revisions`` / ``rule_group_revisions`` / ``rule_group_revision_items``
   （以及 E2.3 的 ``rule_compilation_stages``）**永不 UPDATE**；
   DELETE 仅限①维护上下文②父 ``rule_sets`` 行已不存在（级联清理）。
2. ``rule_set_versions``：``draft/publishing`` 全列可改；``published/superseded``
   只允许 ``status → superseded``，且仅 ``status/superseded_at/superseded_by_version_id/updated_at``
   变化（其余列冻结）。
3. ``rule_set_version_items``：父版本为 ``draft/publishing`` 时可变；父版本行已不存在
   （级联清理）时放行 DELETE。

外加"不保存隐藏思维链"（D8）：受护表（12 张生命周期表 + E3.1 的
``rule_execution_plans``）的所有 JSONB 列递归校验键黑名单，命中即
:class:`ChainOfThoughtPayloadError`。

**性能与兼容**：两个 ``before_flush`` 监听器只筛受护模型集合，其它对象立即 return，
对既有导入 / 审查链路零影响。维护逃生口是会话级上下文（``rule_lifecycle_maintenance``），
DB 侧对应 ``SET LOCAL app.rule_lifecycle_maintenance = 'on'``（仅当前事务有效）。
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import event, select, text
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from .rule_lifecycle import (
    RULE_LIFECYCLE_MODELS,
    VERSION_MUTABLE_COLUMNS_ON_SUPERSEDE,
    RuleCompilationStage,
    RuleGroupRevision,
    RuleGroupRevisionItem,
    RuleRevision,
    RuleSetVersion,
    RuleSetVersionItem,
)
from .execution_plan import RuleExecutionPlan
from .rule_set import RuleSet

#: 会话级维护逃生口（D13：E1.4 回滚必须显式开启）。
MAINTENANCE_INFO_KEY = "rule_lifecycle_maintenance"

#: DB 侧同名的维护 GUC（事务级，见 migrations/rule_lifecycle_v2）。
_DB_MAINTENANCE_SETTING = "app.rule_lifecycle_maintenance"

logger = logging.getLogger(__name__)

#: **永不**允许 UPDATE 的表对应模型（维护上下文也不放行）。
IMMUTABLE_MODELS: tuple[type, ...] = (
    RuleRevision,
    RuleGroupRevision,
    RuleGroupRevisionItem,
    RuleCompilationStage,  # E2.3：阶段行单次写入即终态（Q1 / R2）
    RuleExecutionPlan,  # E3.1（Q2）：计划行单次 INSERT 即终态（换语义必须发新修订）
)

#: 思维链键黑名单（D8）。匹配前先做**通用归一化**：NFKC + 只保留字母数字 + casefold，
#: 因此 ``chainOfThought`` / ``chain-of-thought`` / ``Chain_Of_Thought`` / 全角 ``ｃｏｔ``
#: / ``scratch pad`` 都能命中，无需手工堆词。只做黑名单，不做 ``proposals[].kind``
#: 白名单——后者会随 E2/E5 演进频繁维护。**不含 ``analysis``**（误伤面太大）。
CHAIN_OF_THOUGHT_KEYS: frozenset[str] = frozenset(
    {
        "reasoning",
        "reasoningcontent",
        "reasoningtrace",
        "thinking",
        "thinkingprocess",
        "chainofthought",
        "scratchpad",
        "internalmonologue",
        "rawresponse",
        "hiddenreasoning",
        "cot",
    }
)

_NON_ALNUM_RE = re.compile(r"[^0-9a-z]+")


def normalize_key(key: str) -> str:
    """键名归一化：NFKC → casefold → 去掉所有非字母数字字符。"""

    folded = unicodedata.normalize("NFKC", key).casefold()
    return _NON_ALNUM_RE.sub("", folded)


def is_chain_of_thought_key(key: str) -> bool:
    return normalize_key(key) in CHAIN_OF_THOUGHT_KEYS

_LIFECYCLE_MODEL_SET = frozenset(RULE_LIFECYCLE_MODELS)

#: 两个 ``before_flush`` 监听器真正要检查的模型集合 = 12 张生命周期模型 ∪ 不可变模型。
#: E3.1 的 ``rule_execution_plans`` 不属那 12 张表（表由 create_all 建），但同样要求
#: "永不 UPDATE / JSONB 无思维链键"，因此按**并集**取，避免第二处手工维护的类清单。
_GUARDED_MODEL_SET = _LIFECYCLE_MODEL_SET | frozenset(IMMUTABLE_MODELS)


class ImmutableLifecycleError(RuntimeError):
    """试图修改不可变生命周期行（或已发布版本）。"""


class ChainOfThoughtPayloadError(ValueError):
    """JSONB 载荷里出现思维链键：模型输出只允许结构化 rationale/evidence。"""


# ============================================================================
# 维护上下文
# ============================================================================


@contextmanager
def rule_lifecycle_maintenance(session: Session) -> Iterator[Session]:
    """开启会话级维护上下文（唯一允许删除不可变行的 ORM 通道）。

    D13：已发布版本的回滚/清理必须显式进入该上下文；退出时恢复原值。
    为让 ORM 与 DB 两侧的逃生口一致，这里**同时**在会话当前事务上执行
    ``SET LOCAL app.rule_lifecycle_maintenance = 'on'``（best-effort：驱动不支持或
    会话不可用时只保留会话级标志）。注意 ``SET LOCAL`` 是事务级的：上下文内一旦
    ``commit()``，DB 侧维护窗口即结束，需要重开。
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
# 元数据：只针对 11 张生命周期表的 JSONB 属性
# ============================================================================


def _jsonb_attr_keys(model: type) -> tuple[str, ...]:
    keys: list[str] = []
    for prop in sa_inspect(model).attrs:
        columns = getattr(prop, "columns", None)
        if not columns:
            continue
        if any(isinstance(column.type, JSONB) for column in columns):
            keys.append(prop.key)
    return tuple(keys)


#: ``模型 -> JSONB 映射属性名``。**惰性构建**：``sa_inspect(model).attrs`` 会触发
#: mapper 全量配置，若在 import 期执行，一旦有模块从"部分初始化"的 ``app.models``
#: 路径进来（例如先 import 某个 service / 模型子模块），其它模型的 relationship
#: 目标类可能还没注册，直接 ``InvalidRequestError``。因此推迟到真正有生命周期
#: 对象参与 flush 时再构建（那时所有模型必然已导入）。
_JSONB_ATTRS: dict[type, tuple[str, ...]] | None = None


def _jsonb_attr_map() -> dict[type, tuple[str, ...]]:
    global _JSONB_ATTRS
    if _JSONB_ATTRS is None:
        _JSONB_ATTRS = {model: _jsonb_attr_keys(model) for model in _GUARDED_MODEL_SET}
    return _JSONB_ATTRS


def _lifecycle_members(
    session: Session, *, include_new: bool, include_dirty: bool
):
    """会话中待处理的受护表对象（其它对象零成本跳过）。

    产出 ``(obj, is_new)``：新增对象只受"思维链键"约束（INSERT 不在不可变性
    规则表内），不可变性执法只针对 dirty（既行修改）。
    """

    if include_new:
        for obj in session.new:
            if type(obj) in _GUARDED_MODEL_SET:
                yield obj, True
    if include_dirty:
        for obj in session.dirty:
            if type(obj) in _GUARDED_MODEL_SET:
                yield obj, False


def _changed_attr_keys(obj: Any, *, ignore=frozenset()) -> list[str]:
    """对象上发生变更的映射属性名（列与关系都算）。"""

    state = sa_inspect(obj)
    return [
        attr.key
        for attr in state.attrs
        if attr.key not in ignore and attr.history.has_changes()
    ]


def _fetch_scalar(session: Session, column, predicate_column, value):
    """绕过 ORM 租户过滤读单列（守卫必须看到真实行，否则会误判"父行已删"）。"""

    return session.execute(
        select(column).where(predicate_column == value).limit(1),
        execution_options={"autoflush": False},
    ).scalar()


def _rule_set_gone(session: Session, rule_set_id) -> bool:
    """父 ``rule_sets`` 行是否已不存在（级联清理中）。"""

    if rule_set_id is None:
        return False
    for obj in session.deleted:
        if isinstance(obj, RuleSet) and getattr(obj, "id", None) == rule_set_id:
            return True
    rule_sets = RuleSet.__table__
    return (
        _fetch_scalar(session, rule_sets.c.id, rule_sets.c.id, rule_set_id) is None
    )


def _current_version_status(session: Session, version: RuleSetVersion) -> str | None:
    """**改动前**的状态（守卫判据是"允许 UPDATE 的当前状态"）。

    取旧值而不是新值：``draft → published`` 是发布事务的正常一步，若按新值判断就会
    把发布本身拦掉（DB 触发器同样按 ``OLD.status`` 判断，两层必须一致）。
    本工作单元内新建的对象用其声明状态；否则回读数据库（autoflush 关闭）。
    """

    if version in session.new:
        return version.status
    history = sa_inspect(version).attrs.status.history
    if history.has_changes() and history.deleted:
        return history.deleted[0]
    versions = RuleSetVersion.__table__
    return _fetch_scalar(session, versions.c.status, versions.c.id, version.id)


def _parent_version_status(session: Session, rule_set_version_id) -> str | None:
    """成员行所属版本的当前状态；``None`` = 行已不存在（级联清理）或尚未落库。"""

    if rule_set_version_id is None:
        return None
    for obj in list(session.new) + list(session.deleted):
        if isinstance(obj, RuleSetVersion) and getattr(obj, "id", None) == rule_set_version_id:
            # 同一工作单元内新建/删除的父版本：新建按声明的状态，删除按"已消失"放行
            return obj.status if obj in session.new else None
    versions = RuleSetVersion.__table__
    return _fetch_scalar(session, versions.c.status, versions.c.id, rule_set_version_id)


# ============================================================================
# 不可变性执法
# ============================================================================


def _reject(message: str) -> None:
    raise ImmutableLifecycleError(f"rule_lifecycle_immutable: {message}")


def _check_update(session: Session, obj: Any, changes: list[str]) -> None:
    maintenance = _in_maintenance(session)

    if isinstance(obj, IMMUTABLE_MODELS):
        # 规则修订只能新增：维护上下文也不放行 UPDATE
        _reject(
            f"{type(obj).__tablename__} 不允许修改（修订只能新增），"
            f"尝试修改列: {sorted(changes)}"
        )

    if isinstance(obj, RuleSetVersion):
        if maintenance:
            return
        status = _current_version_status(session, obj)
        if status in ("draft", "publishing"):
            return
        if status in ("published", "superseded"):
            allowed = set(VERSION_MUTABLE_COLUMNS_ON_SUPERSEDE)
            illegal = sorted(set(changes) - allowed)
            if illegal:
                _reject(
                    f"rule_set_versions 已发布（{status}）后冻结，"
                    f"不允许修改列: {illegal}"
                )
            if obj.status != "superseded":
                _reject(
                    f"rule_set_versions 已发布（{status}）后只允许 status → superseded，"
                    f"当前 {obj.status!r}"
                )
            return
        _reject(
            f"rule_set_versions 当前状态 {status!r} 不允许修改（仅 draft/publishing 可改）"
        )

    if isinstance(obj, RuleSetVersionItem):
        if maintenance:
            return
        status = _parent_version_status(session, obj.rule_set_version_id)
        if status is None or status in ("draft", "publishing"):
            return
        _reject(
            f"rule_set_version_items 所属版本已发布（{status}），成员不允许修改"
        )


def _check_delete(session: Session, obj: Any) -> None:
    maintenance = _in_maintenance(session)

    if isinstance(obj, IMMUTABLE_MODELS):
        if maintenance or _rule_set_gone(session, obj.rule_set_id):
            return
        _reject(f"{type(obj).__tablename__} 不允许删除（修订只能新增）")

    if isinstance(obj, RuleSetVersion):
        if maintenance or _rule_set_gone(session, obj.rule_set_id):
            return
        status = _current_version_status(session, obj)
        if status in ("draft", "failed"):
            return
        _reject(
            f"rule_set_versions 状态 {status!r} 不允许删除"
            f"（仅 draft/failed；已发布版本回滚需显式维护上下文）"
        )

    if isinstance(obj, RuleSetVersionItem):
        if maintenance:
            return
        status = _parent_version_status(session, obj.rule_set_version_id)
        if status is None or status in ("draft", "publishing"):
            return
        _reject(
            f"rule_set_version_items 所属版本已发布（{status}），成员不允许删除"
        )


def immutability_watcher(session: Session, flush_context, instances) -> None:
    """``before_flush`` 监听器：只筛受护模型集合（生命周期 ∪ 不可变）。"""

    for obj, _is_new in _lifecycle_members(
        session, include_new=False, include_dirty=True
    ):
        changes = _changed_attr_keys(obj, ignore=frozenset({"updated_at"}))
        if changes:
            _check_update(session, obj, changes)

    for obj in session.deleted:
        if type(obj) in _GUARDED_MODEL_SET:
            _check_delete(session, obj)


# ============================================================================
# 思维链键黑名单
# ============================================================================


def find_chain_of_thought_key(payload: Any, *, path: str = "$") -> str | None:
    """递归查找思维链键，返回首个命中的 JSON 路径；无命中返回 ``None``。"""

    if isinstance(payload, dict):
        for key, value in payload.items():
            if isinstance(key, str) and is_chain_of_thought_key(key):
                return f"{path}.{key}"
            hit = find_chain_of_thought_key(value, path=f"{path}.{key}")
            if hit is not None:
                return hit
        return None
    if isinstance(payload, (list, tuple)):
        for index, value in enumerate(payload):
            hit = find_chain_of_thought_key(value, path=f"{path}[{index}]")
            if hit is not None:
                return hit
    return None


def jsonb_policy_watcher(session: Session, flush_context, instances) -> None:
    """``before_flush`` 监听器：受护表的 JSONB 列递归拒绝思维链键。"""

    payloads = [
        (obj, is_new)
        for obj, is_new in _lifecycle_members(
            session, include_new=True, include_dirty=True
        )
        if _jsonb_attr_map().get(type(obj))
    ]
    if not payloads:
        return
    attr_map = _jsonb_attr_map()
    for obj, is_new in payloads:
        model = type(obj)
        attr_keys = attr_map[model]
        state = sa_inspect(obj)
        for attr_key in attr_keys:
            if not is_new and not state.attrs[attr_key].history.has_changes():
                continue
            hit = find_chain_of_thought_key(getattr(obj, attr_key))
            if hit is not None:
                raise ChainOfThoughtPayloadError(
                    f"rule_lifecycle_chain_of_thought: "
                    f"{model.__tablename__}.{attr_key} 命中思维链键 {hit}"
                    f"（只允许结构化 rationale/evidence，禁止隐藏思维链）"
                )


# 计划书 §4 导出的处理器名（测试用 event.remove(IMMUTABILITY_HANDLER) 验证 DB 触发器独立生效）
IMMUTABILITY_HANDLER = immutability_watcher
JSONB_POLICY_HANDLER = jsonb_policy_watcher


# ============================================================================
# 注册（import 即注册）
# ============================================================================


def register_rule_lifecycle_guards() -> None:
    """幂等注册两个 ``before_flush`` 监听器。"""

    for handler in (IMMUTABILITY_HANDLER, JSONB_POLICY_HANDLER):
        if not event.contains(Session, "before_flush", handler):
            event.listen(Session, "before_flush", handler)


def is_registered() -> bool:
    return all(
        event.contains(Session, "before_flush", handler)
        for handler in (IMMUTABILITY_HANDLER, JSONB_POLICY_HANDLER)
    )


register_rule_lifecycle_guards()
