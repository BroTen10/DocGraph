"""规则管理服务：CRUD + 快照查询。

多 RuleSet 改造后，所有查询和写入都需要按 rule_set_id 过滤，
否则会用错规则集的图谱。

**E6.4：规则四轴拆开**（开关复用 ``rules.lifecycle_v2_mode``，fail-closed 到 ``off``）

| 轴 | 含义 | 通道 |
| --- | --- | --- |
| ① 内容接受 | 候选语义正确 | ``accept_rule``（只写 ``status`` / ``confirmed_*``） |
| ② 执行启用 | 必须属于 published version | ``set_rule_execution``（``enabled=false`` 恒放行） |
| ③ 缺陷关闭 | 必须 ``verified_resolved`` | 检测/导入链路；**普通确认一律不写** |
| ④ waiver | 理由/范围/操作者/有效期 | 收件箱 ``action='waive'``（唯一写入口） |

三档语义（Q4）：

- ``off``：**逐字节旧行为**（含"确认即把全部缺陷标记为 resolved"）；
- ``shadow``：**写行为与 off 完全一致**，只加性上报 ``would_refuse[]``（只读判定）；
- ``live``：四轴生效。普通确认（`PUT` / `POST` / 批量 ``/confirm``）**一律不改**轴的
  字段，命中"未处理阻塞缺陷"时 **409 + ``details.blocked[]`` 且整体零写入**——
  **不静默跳过**（静默跳过会造出"确认了但缺陷还开着"的假象）。

**刻意不复制 E6.3 的"``off`` 仍可写"不对称**：本模块 ``off`` 与 ``shadow`` 的写路径
逐字节相同。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Rule, RuleSet, RuleSnapshot
from ..schemas.rule import RuleCreate, RuleOut, RuleUpdate
from ..tenant_scope import tenant_get
from . import correction_ledger, rule_defects
from .doc_normalizer import (
    normalize_doc_type,
    normalize_scope,
    normalize_structure,
)

logger = logging.getLogger(__name__)

#: 模式档（与 ``rules.lifecycle_v2_mode`` 的解析结果同字面量，**不新增 mode 键**）。
MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_LIVE = "live"

#: 四轴里"必须各有独立通道"的三个字段（Q6）：``live`` 档普通写一律拒收。
AXIS_KEYS: tuple[str, ...] = ("status", "enabled", "defects")


class RuleAxisRefused(Exception):
    """E6.4：规则轴的写入被拒（live 档）。调用方**必须在任何写入之前**抛出它。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.details: dict[str, Any] = dict(details or {})
        super().__init__(f"rule_service.{code}: {message}")

    def as_detail(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"error": self.code, "message": str(self)}
        if self.details:
            payload["details"] = dict(self.details)
        return payload


@dataclass(frozen=True)
class BatchConfirmOutcome:
    """批量确认的结果（``confirm_rules_batch`` 的返回；``int`` 语义见 ``confirmed``）。"""

    confirmed: int
    mode: str
    would_refuse: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class RuleAcceptOutcome:
    """① 内容接受的结果（``changed=False`` 即幂等命中：本次没有写任何字段）。"""

    rule: RuleOut
    changed: bool


@dataclass(frozen=True)
class RuleAxisOutcome:
    """② 执行启用的结果。"""

    rule_id: uuid.UUID
    enabled: bool
    changed: bool
    mode: str
    reason: str


def lifecycle_mode(db: Session, tenant_id: uuid.UUID, rule_set_id: Any) -> str:
    """规则四轴的生效档（**单一真源**：``rule_conflict_detector.resolve_detection_mode``）。

    该函数内部走 ``settings_service.get_pipeline_flags`` 快照并 fail-closed 到 ``off``
    （空 / 非法 / Kill Switch / 读失败一律 ``off``），本模块不另写一套解析。
    """

    from . import rule_conflict_detector

    return rule_conflict_detector.resolve_detection_mode(db, tenant_id, rule_set_id)



def format_rule_code(rule_no: int) -> str:
    """规则流水号统一格式：R0001、R0002。"""
    return f"R{int(rule_no):04d}"


def get_rule_set(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    *,
    for_update: bool = False,
) -> RuleSet | None:
    """Return a rule set only when it belongs to the current tenant."""
    stmt = select(RuleSet).where(
        RuleSet.id == rule_set_id,
        RuleSet.tenant_id == tenant_id,
    )
    if for_update:
        stmt = stmt.with_for_update()
    return db.execute(stmt).scalar_one_or_none()


def allocate_rule_no(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
) -> int:
    """为规则集分配下一个流水号（行锁串行化，删除后不复用）。"""
    rule_set = get_rule_set(
        db,
        tenant_id,
        rule_set_id,
        for_update=True,
    )
    if rule_set is None:
        raise ValueError(f"规则集不存在: {rule_set_id}")
    rule_no = int(rule_set.next_rule_no or 1)
    rule_set.next_rule_no = rule_no + 1
    db.flush()
    return rule_no


def _stamp_defect_rule_code(defects: list[dict] | None, rule_code: str) -> list[dict]:
    """确保缺陷项带所属规则流水号。"""
    stamped: list[dict] = []
    for raw in defects or []:
        if not isinstance(raw, dict):
            continue
        defect = dict(raw)
        defect["rule_code"] = rule_code
        stamped.append(defect)
    return stamped


def list_rules(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    doc_type: Optional[str] = None,
    check_category: Optional[str] = None,
    enabled_only: bool = False,
    defect_severity: Optional[str] = None,
    only_confirmed: bool = False,
) -> list[RuleOut]:
    """规则列表，支持按规则集 / 文件类型 / 检查项 / 启用状态 / 缺陷归桶 / 确认状态过滤。

    defect_severity 采用「归桶」语义（每个规则只属于一个桶，见 rule_defects.classify）：
    none(正常规则) / conflict / error / warning / info，只统计**未处理**缺陷。
    """
    if get_rule_set(db, tenant_id, rule_set_id) is None:
        raise ValueError("规则集不存在")
    stmt = (
        select(Rule)
        .where(
            Rule.tenant_id == tenant_id,
            Rule.rule_set_id == rule_set_id,
        )
        .order_by(Rule.doc_type, Rule.check_category, Rule.priority, Rule.rule_no)
    )
    if doc_type:
        stmt = stmt.where(Rule.doc_type == doc_type)
    if check_category:
        stmt = stmt.where(Rule.check_category == check_category)
    if enabled_only:
        stmt = stmt.where(Rule.enabled.is_(True))
    if only_confirmed:
        stmt = stmt.where(Rule.status == "confirmed")
    rows = db.execute(stmt).scalars().all()
    result = [RuleOut.model_validate(r) for r in rows]

    # 缺陷归桶过滤在 Python 层做（JSONB 复杂查询）
    if defect_severity:
        result = [r for r in result if rule_defects.matches_bucket(r.defects, defect_severity)]

    return result


def get_rule(
    db: Session,
    tenant_id: uuid.UUID,
    rule_id: uuid.UUID,
) -> Optional[Rule]:
    return tenant_get(db, Rule, rule_id, tenant_id)


def _accept_defects(
    rule: Rule,
    *,
    by: str,
    note: str | None = rule_defects.CONFIRM_NOTE,
    allow_blocking: bool = True,
) -> int:
    """方案 A（**仅 off / shadow 档**）：认可规则即认可其全部缺陷——把未处理缺陷标记为已处理。

    **live 档的"人类普通确认"路径零调用**（Q8-a；口径经 E6.4 复审收窄）：
    `PUT` / `POST` / 批量 `/confirm` 一律 409，人类无法经普通确认写
    ``defects[].resolution``。**导入/检测链路是系统路径**（Q7 明确视其为 live 档
    ``Rule.defects`` 的合法写者），它不经本函数、且按自己的 severity-only 闸门决定
    是否自动确认——该分歧已在 :mod:`rule_defects` 模块 docstring §3 如实登记。
    ``allow_blocking=False`` 时阻塞条目原样保留且不计数（机械原语，见 rule_defects）。
    """
    defects, count = rule_defects.resolve_defects(
        rule.defects, by=by, note=note, allow_blocking=allow_blocking
    )
    if count:
        rule.defects = defects
    return count


def _defect_dicts(defects: Any) -> list[dict]:
    """缺陷条目归一为 dict（契约层给的是 ``DefectItem``，存储层是 JSONB dict）。"""

    normalized: list[dict] = []
    for item in defects or []:
        if isinstance(item, dict):
            normalized.append(dict(item))
            continue
        dump = getattr(item, "model_dump", None)
        normalized.append(dict(dump() if callable(dump) else item))
    return normalized


def _uncloseable_blocking_defects(defects: Any) -> list[dict]:
    """live 档下"普通写不会关闭"的缺陷（= 会被 409 拦下的那一批）。

    实现**复用** :func:`rule_defects.resolve_defects(allow_blocking=False)` ——
    它就是"关闭时保留阻塞条目"的那一个原语。用同一个函数算出**存留集合**，
    "判定哪些缺陷该留下"与"执行时留下哪些"就不可能分叉（不存在第二套阻塞谓词）；
    读取则走公开的 :func:`rule_defects.open_blocking_defects`。

    入参是**写之前的**缺陷快照（shadow 的只读上报必须在旧链路落库之前算，
    否则"已被旧链路关闭"会让上报永远为空）。返回值只读，绝不写回 ``rule.defects``。
    """

    survivors, _closed = rule_defects.resolve_defects(
        defects,
        by=rule_defects.RESOLVED_BY_CONFIRM,
        note=rule_defects.CONFIRM_NOTE,
        allow_blocking=False,
    )
    return [dict(item) for item in rule_defects.open_blocking_defects(survivors)]


def _blocked_payload(defects: Iterable[Any], *, rule: Rule | None = None) -> list[dict]:
    """409 ``details.blocked[]`` 的载荷（只用既有字段，不含正文/思维链）。"""

    payload: list[dict] = []
    for item in _defect_dicts(defects):
        payload.append(
            {
                "rule_id": str(rule.id) if rule is not None else None,
                "rule_code": (
                    str(rule.rule_code)
                    if rule is not None
                    else str(item.get("rule_code") or "") or None
                ),
                "type": str(item.get("type") or ""),
                "severity": rule_defects.severity_of(item),
                "description": str(item.get("description") or "")[:200],
            }
        )
    return payload


def _axis_refusal(
    *,
    keys: Iterable[str],
    blocking_defects: Iterable[Any],
    rule: Rule | None = None,
) -> RuleAxisRefused:
    """统一的轴写入拒绝：**命中阻塞缺陷时给 ``blocked[]``**，否则给"键不可写"。"""

    blocked = _blocked_payload(blocking_defects, rule=rule)
    sorted_keys = sorted({str(key) for key in keys})
    if blocked:
        return RuleAxisRefused(
            "axis_write_blocked_by_open_defect",
            (
                "live 档：该规则存在未处理的阻塞缺陷，普通确认不得关闭缺陷"
                "（关闭须 verified_resolved，或走带有效期的 waiver）；本次请求整体零写入"
            ),
            details={"keys": sorted_keys, "blocked": blocked},
        )
    return RuleAxisRefused(
        "rule_axis_keys_not_writable_in_live_mode",
        (
            f"live 档：{sorted_keys} 不能经普通写修改——"
            "内容接受用 POST /api/rules/{rule_id}/accept；"
            "执行启用用 POST /api/rules/{rule_id}/execution"
        ),
        details={"keys": sorted_keys},
    )


def _would_refuse(
    defects: Any, *, keys: Iterable[str], rule: Rule | None = None
) -> list[dict]:
    """``shadow`` 档的**只读**上报：若切到 live，这一次写会被拒绝在哪。

    与 live 的判定同源（``_uncloseable_blocking_defects``）；shadow 的写行为与 off
    完全一致，这里只多一个"会被拒绝"的清单。**必须在旧链路落库之前调用**。
    """

    blocked = _uncloseable_blocking_defects(defects)
    if not blocked:
        return []
    return [
        {
            "code": "axis_write_blocked_by_open_defect",
            "keys": sorted({str(key) for key in keys}),
            "blocked": _blocked_payload(blocked, rule=rule),
        }
    ]


def shadow_refusals(
    db: Session, tenant_id: uuid.UUID, rule_id: uuid.UUID, *, keys: Iterable[str]
) -> list[dict]:
    """``PUT`` 的 shadow 只读上报（**写之前**调用；非 shadow 档恒空）。

    只回清单、不写任何东西：``shadow`` 的落库与 ``off`` 逐字节相同。
    """

    rule = get_rule(db, tenant_id, rule_id)
    if rule is None:
        return []
    axis_keys = [key for key in AXIS_KEYS if key in set(keys)]
    if not axis_keys:
        return []
    if lifecycle_mode(db, tenant_id, rule.rule_set_id) != MODE_SHADOW:
        return []
    return _would_refuse(rule.defects, keys=axis_keys, rule=rule)


def creation_shadow_refusals(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    payload: RuleCreate,
) -> list[dict]:
    """``POST`` 的 shadow 只读上报（**写之前**调用；非 shadow 档恒空）。"""

    keys = creation_axis_keys(payload)
    if not keys:
        return []
    if lifecycle_mode(db, tenant_id, rule_set_id) != MODE_SHADOW:
        return []
    return _would_refuse(_defect_dicts(payload.defects), keys=keys)


def creation_axis_keys(payload: RuleCreate) -> list[str]:
    """``POST /api/rules`` 载荷里"属于四轴"的键（live 档一律拒收）。"""

    keys: list[str] = []
    if payload.status == "confirmed":
        keys.append("status")
    if payload.defects:
        keys.append("defects")
    return keys


def assert_creation_axes_allowed(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    payload: RuleCreate,
) -> str:
    """``POST /api/rules`` 入口的轴闸门（live 档拒收 ``status='confirmed'`` / 非空 ``defects``）。

    **只在 API 入口调用**：导入链路（``rule_import_service``）创建"无实质缺陷 ⇒ 自动确认"
    的规则是**系统导入**语义（Q7：live 档 ``Rule.defects`` 由检测/导入链路写），
    不是人的"接受内容"，不能被人手入口的闸门误伤。
    返回生效档（调用方无需再解析一次开关）。
    """

    mode = lifecycle_mode(db, tenant_id, rule_set_id)
    keys = creation_axis_keys(payload)
    if mode == MODE_LIVE and keys:
        # **任何写入之前**拒绝（含 allocate_rule_no / 写时归一）：整体零写入
        raise _axis_refusal(
            keys=keys,
            blocking_defects=_uncloseable_blocking_defects(_defect_dicts(payload.defects)),
        )
    return mode


def create_rule(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    payload: RuleCreate,
) -> RuleOut:
    """创建规则（必须挂在指定规则集下）。

    live 档的轴闸门在 :func:`assert_creation_axes_allowed`（API 入口调用）；
    本函数只负责写入与 ``shadow`` 档的只读上报。
    """

    try:
        rule_set = get_rule_set(db, tenant_id, rule_set_id)
        if rule_set is None:
            raise ValueError("规则集不存在")
        data = payload.model_dump()
        rule_no = allocate_rule_no(db, tenant_id, rule_set_id)
        rule_code = format_rule_code(rule_no)
        data["rule_no"] = rule_no
        data["defects"] = _stamp_defect_rule_code(data.get("defects"), rule_code)
        # 批次 11：写时归一——手工创建/导入的规则同样归一文档类型与字段名
        if data.get("doc_type"):
            data["doc_type"] = (
                normalize_doc_type(db, data["doc_type"], tenant_id=tenant_id)
                or data["doc_type"]
            )
        if data.get("scope"):
            data["scope"] = normalize_scope(db, data["scope"], tenant_id=tenant_id)
        if data.get("structure"):
            data["structure"] = normalize_structure(
                db,
                data["structure"],
                data.get("doc_type"),
                tenant_id=tenant_id,
            )
        rule = Rule(rule_set_id=rule_set_id, tenant_id=tenant_id, **data)
        # 方案 A：创建时即为"已确认"的规则，缺陷一并视为已认可
        # （**人手 API 入口**在 live 档走不到这里：`assert_creation_axes_allowed` 已拒收；
        #  导入链路不经该闸门，它是 Q7 的系统写者）
        if rule.status == "confirmed":
            _accept_defects(rule, by=rule.confirmed_by or rule_defects.RESOLVED_BY_CONFIRM)
        db.add(rule)
        db.commit()
        db.refresh(rule)
        # 注：shadow 的只读上报由 API 入口经 ``creation_shadow_refusals`` 取得，
        # **有意不放在 RuleOut 上**：RuleOut 是 GET 与导入链路的内部结果契约，
        # 上报只属于"变更响应"（设计选择，不是兼容性被迫——见报告偏离①）。
        return RuleOut.model_validate(rule)
    except Exception:
        db.rollback()
        raise


def update_rule(
    db: Session,
    tenant_id: uuid.UUID,
    rule_id: uuid.UUID,
    payload: RuleUpdate,
    *,
    by_user_id: Optional[uuid.UUID] = None,
) -> Optional[RuleOut]:
    """更新规则。

    live 档（Q6）：请求体出现 ``status`` / ``enabled`` / ``defects`` 之一 ⇒ **409 且整体
    零写入**（在写时归一 / 修正账本 / 消解缺陷**之前**就拒绝）；命中未处理阻塞缺陷时
    409 的 ``details.blocked[]`` 给出逐条事实。其余字段（文本 / 标签 / 范围…）照常可改。
    """

    rule = get_rule(db, tenant_id, rule_id)
    if rule is None:
        return None
    data = payload.model_dump(exclude_unset=True)
    mode = lifecycle_mode(db, tenant_id, rule.rule_set_id)
    axis_keys = [key for key in AXIS_KEYS if key in data]
    if mode == MODE_LIVE and axis_keys:
        # 任何写入之前拒绝：写时归一可能登记别名、修正账本会写行、_accept_defects 会写缺陷
        raise _axis_refusal(
            keys=axis_keys,
            blocking_defects=_uncloseable_blocking_defects(rule.defects),
            rule=rule,
        )
    # 批次 11：写时归一——手工编辑规则同样归一文档类型与字段名
    if data.get("doc_type"):
        data["doc_type"] = (
            normalize_doc_type(db, data["doc_type"], tenant_id=tenant_id)
            or data["doc_type"]
        )
    if data.get("scope"):
        data["scope"] = normalize_scope(db, data["scope"], tenant_id=tenant_id)
    if data.get("structure"):
        data["structure"] = normalize_structure(
            db,
            data["structure"],
            data.get("doc_type") or rule.doc_type,
            tenant_id=tenant_id,
        )
    before_values = {k: getattr(rule, k, None) for k in data}
    for k, v in data.items():
        setattr(rule, k, v)
    # 人工修正账本：把"人把 LLM 的产出改成了什么"记成数据，供解析/判定提示词回灌
    # （见 services/correction_ledger.py）。无实际变化不记账；记账失败不影响规则更新。
    # Task E7.1：同时追加一行不可变"修正事件"（check_category 是语义指纹的一个维度）。
    try:
        correction_ledger.record_field_changes(
            db,
            tenant_id,
            scope="rule_edit",
            changes={k: (before_values[k], getattr(rule, k, None)) for k in data},
            rule_set_id=rule.rule_set_id,
            target_type="rule",
            target_id=rule.id,
            doc_type=rule.doc_type,
            check_category=rule.check_category,
            context=rule.rule_text,
            by_user_id=by_user_id,
        )
    except Exception:
        logger.warning("人工修正记账失败（不影响规则更新）", exc_info=True)
    # 方案 A（**仅 off / shadow 档**）：把规则置为"已确认"或显式启用（用户认可）时，
    # 未处理缺陷标记为已处理，规则随即进入「正常规则」。仅改文本/标签不会自动消解缺陷。
    # live 档的**人类** PUT 走不到这里（轴键已在上面被拒收）。
    accepts = data.get("status") == "confirmed" or data.get("enabled") is True
    if accepts and rule.status == "confirmed":
        if rule.confirmed_at is None:
            rule.confirmed_at = datetime.now()
        if not rule.confirmed_by:
            rule.confirmed_by = rule_defects.RESOLVED_BY_CONFIRM
        _accept_defects(rule, by=rule.confirmed_by)
    db.commit()
    db.refresh(rule)
    # shadow 的只读上报由 API 入口经 ``shadow_refusals`` 取得（**在写之前**），
    # 有意不挂在 RuleOut 上：上报只属于"变更响应"（设计选择，见报告偏离①）。
    return RuleOut.model_validate(rule)


def delete_rule(
    db: Session,
    tenant_id: uuid.UUID,
    rule_id: uuid.UUID,
) -> bool:
    rule = get_rule(db, tenant_id, rule_id)
    if rule is None:
        return False
    db.delete(rule)
    db.commit()
    return True


def delete_rules_batch(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    ids: Optional[list[uuid.UUID]] = None,
) -> int:
    """批量删除规则。提供 ids 则仅删除这些（且必须属于该规则集）；否则清空该规则集全部规则。

    Returns:
        实际删除的规则条数
    """
    if get_rule_set(db, tenant_id, rule_set_id) is None:
        raise ValueError("规则集不存在")
    stmt = select(Rule).where(
        Rule.tenant_id == tenant_id,
        Rule.rule_set_id == rule_set_id,
    )
    if ids:
        stmt = stmt.where(Rule.id.in_(ids))
    rows = db.execute(stmt).scalars().all()
    n = len(rows)
    for r in rows:
        db.delete(r)
    db.commit()
    return n


def list_snapshots(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
) -> list[RuleSnapshot]:
    """规则快照列表（按规则集过滤、按时间倒序）。"""
    if get_rule_set(db, tenant_id, rule_set_id) is None:
        raise ValueError("规则集不存在")
    stmt = (
        select(RuleSnapshot)
        .where(
            RuleSnapshot.tenant_id == tenant_id,
            RuleSnapshot.rule_set_id == rule_set_id,
        )
        .order_by(RuleSnapshot.snapshot_time.desc())
    )
    return list(db.execute(stmt).scalars().all())


def get_snapshot(
    db: Session,
    tenant_id: uuid.UUID,
    snapshot_id: uuid.UUID,
) -> Optional[RuleSnapshot]:
    return tenant_get(db, RuleSnapshot, snapshot_id, tenant_id)


def get_latest_snapshot(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
) -> Optional[RuleSnapshot]:
    """获取指定规则集下的最新快照（必须按 rule_set_id 过滤）。"""
    if get_rule_set(db, tenant_id, rule_set_id) is None:
        raise ValueError("规则集不存在")
    stmt = (
        select(RuleSnapshot)
        .where(
            RuleSnapshot.tenant_id == tenant_id,
            RuleSnapshot.rule_set_id == rule_set_id,
        )
        .order_by(RuleSnapshot.snapshot_time.desc())
        .limit(1)
    )
    return db.execute(stmt).scalars().first()


def confirm_rules_batch(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    confirmed_by: str,
    ids: Optional[list[uuid.UUID]] = None,
) -> BatchConfirmOutcome:
    """批量确认规则：状态改为 confirmed 并启用，同时把未处理缺陷标记为已处理。

    提供 ids 时按 id 确认（**包含已 confirmed 但仍有未处理缺陷的规则**，需要重新确认才能进入正常规则）；
    不提供 ids 时确认该规则集下所有 pending 规则。

    **live 档一律 409**（Q5：``batch_confirm_retired_in_live_mode``，整体零写入）：
    一次调用同时写四轴正是本 Task 要删的语义，live 下用
    ``POST /api/rules/{rule_id}/accept`` 与 ``POST /api/rules/{rule_id}/execution``
    两次独立操作代替。``shadow`` 档写行为与 ``off`` 逐字节一致，只加性上报 ``would_refuse[]``。

    Returns:
        实际确认的规则条数（``outcome.confirmed``）
    """

    if get_rule_set(db, tenant_id, rule_set_id) is None:
        raise ValueError("规则集不存在")
    mode = lifecycle_mode(db, tenant_id, rule_set_id)
    stmt = select(Rule).where(
        Rule.tenant_id == tenant_id,
        Rule.rule_set_id == rule_set_id,
    )
    if ids:
        stmt = stmt.where(Rule.id.in_(ids))
    else:
        stmt = stmt.where(Rule.status != "confirmed")
    rows = db.execute(stmt).scalars().all()
    if mode == MODE_LIVE:
        blocked = [
            entry
            for row in rows
            for entry in _blocked_payload(_uncloseable_blocking_defects(row.defects), rule=row)
        ]
        raise RuleAxisRefused(
            "batch_confirm_retired_in_live_mode",
            (
                "live 档：批量确认已退役（一次写入会同时改内容/执行/缺陷三轴）；"
                "请分别调用 POST /api/rules/{rule_id}/accept 与 "
                "POST /api/rules/{rule_id}/execution"
            ),
            details={"keys": list(AXIS_KEYS), "blocked": blocked},
        )
    # shadow 的只读上报用**写之前**的快照（下面 _accept_defects 会把缺陷标记为 resolved）
    would_refuse: tuple[dict, ...] = ()
    if mode == MODE_SHADOW:
        would_refuse = tuple(
            {"rule_id": str(r.id), "rule_code": str(r.rule_code), **entry}
            for r in rows
            for entry in _would_refuse(r.defects, keys=AXIS_KEYS, rule=r)
        )
    now = datetime.now()
    for r in rows:
        r.status = "confirmed"
        r.confirmed_at = now
        r.confirmed_by = confirmed_by
        r.enabled = True
        # 方案 A（仅 off / shadow）：确认即认可，未处理缺陷标记为已处理 → 规则进入「正常规则」
        _accept_defects(r, by=confirmed_by)
    db.commit()
    return BatchConfirmOutcome(confirmed=len(rows), mode=mode, would_refuse=would_refuse)


# ============================================================================
# E6.4：四轴的**独立**通道（一次调用只动一轴）
# ============================================================================


def accept_rule(
    db: Session,
    tenant_id: uuid.UUID,
    rule_id: uuid.UUID,
    *,
    confirmed_by: str,
) -> RuleAcceptOutcome:
    """轴①：接受内容（候选语义正确）。

    **只写** ``status`` / ``confirmed_at`` / ``confirmed_by``——``enabled`` 与 ``defects``
    **逐字节不变**（启用执行是轴②、关闭缺陷是轴③/④）。幂等：已 confirmed ⇒ 不改任何
    字段（``confirmed_at`` / ``confirmed_by`` 保持原值，``changed=False``）。
    """

    rule = get_rule(db, tenant_id, rule_id)
    if rule is None:
        raise LookupError("规则不存在")
    changed = rule.status != "confirmed"
    if changed:
        rule.status = "confirmed"
        rule.confirmed_at = datetime.now()
        rule.confirmed_by = confirmed_by
        db.commit()
        db.refresh(rule)
    return RuleAcceptOutcome(rule=RuleOut.model_validate(rule), changed=changed)


def set_rule_execution(
    db: Session,
    tenant_id: uuid.UUID,
    rule_id: uuid.UUID,
    *,
    enabled: bool,
) -> RuleAxisOutcome:
    """轴②：启用执行。

    - ``enabled=False``：**恒放行**（安全方向：停用执行不需要任何前置条件）；
    - ``enabled=True``：必须（a）无未处理阻塞缺陷；（b）该行是 **published version 的
      投影**（``is_projected_row`` 且 ``projected_version_id == published.id``）；
      （c）该版本成员本身是 enabled。缺一即 409（Q2 复用既有单一真源，
      **不引入新指针表**）。

    （c）**是策略闸门，不是漂移防护**（E6.4 复审更正）：E2.7 的
    ``rule_projection.projection_documents()`` 的键**不含 ``enabled``**
    （只有 rule_text / doc_type / check_category / tolerance / structure / scope / defects），
    因此 ``detect_projection_drift`` **看不见** ``enabled``——直接手改投影行的
    ``enabled`` 不会产生任何 ``field_drift``。保留（c）的理由是**执行态的事实源必须是版本**
    （``RuleSetVersionItem.enabled``），且这是今天唯一的机械保护；
    "为 ``enabled`` 补一条版本一致性检查"已登记给 **E2.7**。

    legacy（未投影）行在 live 一律 409：启用执行的判据是"属于 published version"，
    不是"人点了开关"。
    """

    from . import rule_projection, versioned_graph_service

    rule = get_rule(db, tenant_id, rule_id)
    if rule is None:
        raise LookupError("规则不存在")
    mode = lifecycle_mode(db, tenant_id, rule.rule_set_id)
    if not enabled:
        changed = bool(rule.enabled)
        if changed:
            rule.enabled = False
        db.commit()
        db.refresh(rule)
        return RuleAxisOutcome(
            rule_id=rule.id,
            enabled=False,
            changed=changed,
            mode=mode,
            reason="execution_disabled",
        )

    blocked = _uncloseable_blocking_defects(rule.defects)
    if blocked:
        raise _axis_refusal(keys=["enabled"], blocking_defects=blocked, rule=rule)

    published = versioned_graph_service.active_published_version(
        db, tenant_id=tenant_id, rule_set_id=rule.rule_set_id
    )
    projected_version = rule_projection.projected_version_id(rule)
    is_projected = rule_projection.is_projected_row(rule)
    if (
        published is None
        or not is_projected
        or projected_version != str(published.id)
    ):
        raise RuleAxisRefused(
            "execution_requires_published_version",
            (
                "启用执行要求该规则属于规则集当前的 published version（投影行且版本一致）；"
                "未投影的 legacy 行或版本不匹配一律拒绝"
            ),
            details={
                "rule_id": str(rule.id),
                "rule_code": str(rule.rule_code),
                "is_projected": bool(is_projected),
                "projected_version_id": projected_version,
                "published_version_id": str(published.id) if published is not None else None,
            },
        )
    if not _version_item_enabled(db, tenant_id=tenant_id, rule=rule, version_id=published.id):
        raise RuleAxisRefused(
            "execution_disabled_by_published_version",
            (
                "该规则在 published version 里就是停用的（``RuleSetVersionItem.enabled=False``）；"
                "启用执行必须发新版本——执行态的事实源是版本（E2.7 的漂移判据看不见 enabled，"
                "这条闸门是今天唯一的机械保护；补检查已登记 E2.7）"
            ),
            details={
                "rule_id": str(rule.id),
                "published_version_id": str(published.id),
            },
        )
    changed = not bool(rule.enabled)
    if changed:
        rule.enabled = True
    db.commit()
    db.refresh(rule)
    return RuleAxisOutcome(
        rule_id=rule.id,
        enabled=True,
        changed=changed,
        mode=mode,
        reason="execution_enabled_by_published_version",
    )


def _version_item_enabled(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    rule: Rule,
    version_id: uuid.UUID,
) -> bool:
    """该规则在指定版本里的成员 ``enabled``（找不到成员 ⇒ False，fail-closed）。

    身份取自投影标记 ``provenance.source_revision_id``（E2.7 的登记契约键），
    **不是**按 ``rule_no`` 猜——"属于哪个版本"只有版本自己说了算。
    """

    from ..models import RuleSetVersionItem
    from . import rule_projection

    provenance = rule.provenance if isinstance(rule.provenance, dict) else {}
    revision_id = provenance.get("source_revision_id")
    if not revision_id:
        # ``provenance.projection.source_revision_id`` 是登记契约里的同值别名
        # （canonical 位置是顶层）——读侧只认这两个既有位置，不新开键。
        marker = rule_projection._projection_marker(rule)
        revision_id = marker.get("source_revision_id")
    if not revision_id:
        return False
    try:
        revision_uuid = uuid.UUID(str(revision_id))
    except (TypeError, ValueError):
        return False
    rows = db.execute(
        select(RuleSetVersionItem).where(
            RuleSetVersionItem.tenant_id == tenant_id,
            RuleSetVersionItem.rule_set_version_id == version_id,
            RuleSetVersionItem.rule_revision_id == revision_uuid,
        )
    ).scalars().all()
    return any(bool(row.enabled) for row in rows)



def get_enabled_rules_for_snapshot(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
) -> list[Rule]:
    """获取指定规则集下所有已启用且已确认的规则（用于生成快照/图谱构建）。"""
    stmt = (
        select(Rule)
        .where(
            Rule.tenant_id == tenant_id,
            Rule.rule_set_id == rule_set_id,
        )
        .where(Rule.enabled.is_(True))
        .where(Rule.status == "confirmed")
        .order_by(Rule.doc_type, Rule.check_category, Rule.priority, Rule.rule_no)
    )
    return list(db.execute(stmt).scalars().all())


def get_defect_summary(
    db: Session,
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
) -> dict:
    """获取规则集缺陷概览统计（**各页签均为规则条数**，互斥且穷尽）。

    每个规则按最严重的未处理缺陷归入唯一桶（冲突 > 错误 > 警告 > 提示 > 正常规则），
    因此 ``total_rules == healthy + conflict + error + warning + info``。

    E6.4 / Q6：**加性**返回模式档与 published version 身份——既有六个键名与语义一字
    不改，客户端据此决定"缺陷计数是事实还是可操作项"（live 档下它是**观察事实**）。

    Returns:
        {"total_rules": N, "healthy": N, "conflict": N, "error": N, "warning": N, "info": N,
         "mode": "off|shadow|live", "shadow": bool,
         "published_version_id": str|None, "published_version_no": int|None}
    """
    if get_rule_set(db, tenant_id, rule_set_id) is None:
        raise ValueError("规则集不存在")
    rules = db.execute(
        select(Rule).where(
            Rule.tenant_id == tenant_id,
            Rule.rule_set_id == rule_set_id,
        )
    ).scalars().all()

    summary = {
        "total_rules": len(rules),
        "healthy": 0,
        "conflict": 0,
        "error": 0,
        "warning": 0,
        "info": 0,
    }
    for r in rules:
        # classify 只会返回 healthy/conflict/error/warning/info
        summary[rule_defects.classify(r.defects)] += 1

    from . import versioned_graph_service

    mode = lifecycle_mode(db, tenant_id, rule_set_id)
    published = versioned_graph_service.active_published_version(
        db, tenant_id=tenant_id, rule_set_id=rule_set_id
    )
    summary["mode"] = mode
    summary["shadow"] = mode == MODE_SHADOW
    summary["published_version_id"] = str(published.id) if published is not None else None
    summary["published_version_no"] = (
        int(published.version_no) if published is not None else None
    )
    return summary
