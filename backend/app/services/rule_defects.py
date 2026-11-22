"""规则缺陷语义：未处理/已处理判定、规则健康度归桶、缺陷消解。

缺陷处理状态的单一事实来源：

1. 每条缺陷可带 ``resolution`` 字段：
   - ``"resolved"``：用户（或系统自动确认）已认可/已处理；
   - 缺失或 ``"open"``：未处理。
   已处理缺陷仍保留在 ``defects`` 列表中，用于审计与展示，不做物理删除。

2. 规则按"最严重的未处理缺陷"归入唯一页签（互斥且穷尽）：
   冲突 > 错误 > 警告 > 提示 > 正常规则。
   因此 ``全部 = 正常 + 冲突 + 错误 + 警告 + 提示``，各页签计数都是**规则条数**。

3. **本模块内**阻塞谓词只有一个定义：:func:`is_blocking_defect`（冲突类 OR
   ``severity ∈ ("error", "warning")``）。归桶、健康度、``allow_blocking`` 的
   "留下哪些"在本模块内全部走它。

   **但全仓尚未收敛（如实登记，E6.4 复审发现）**——以下位置各自判"实质缺陷"，
   **都不含冲突类判据**，因此与本谓词**会分歧**：

   - ``rule_import_service._merge_into_existing``：``severity ∈ BLOCKING_SEVERITIES``；
   - ``rule_import_service.import_rules_from_text`` 的 ``has_real_defect``：同上；
   - ``rule_shadow_adapter._legacy_defect_blocking``：**第二份实现**
     （含冲突类，另有 ``LEGACY_DEFECT_BLOCKING_OVERRIDES`` 覆盖表）。

   分歧后果（有 ``test_a7_import_chain_divergence_is_pinned`` 钉住）：
   ``{"type": "boundary_overlap", "severity": "info"}`` 被本谓词判为**阻塞**，
   但被导入链路的 severity-only 闸门判为**非实质缺陷** ⇒ live 档自动确认时
   仍会把它写成 ``resolution="resolved"``（``ConflictItem.severity`` 是自由字符串，
   **LLM 可以产出该形状**）。收敛谓词归后续任务。

4. 消解（:func:`resolve_defects`）是**唯一**写入 ``resolution`` 的地方，两种口径：

   - 默认 ``allow_blocking=True``：把未处理缺陷全部标记为已处理（历史"方案 A：
     确认即视为认可全部缺陷"的逐字节旧行为，旧调用方不受影响）；
   - ``allow_blocking=False``（E6.4 / Q8-a）：**阻塞缺陷原样保留且不计数**，
     只关闭非阻塞条目。"**人类的普通确认**不得关闭 blocking 缺陷"就是靠这一条
     机械成立的（导入/检测链路是**系统**路径，Q7 明确视其为 live 的合法写者）。

   冲突检测重新发现缺陷时会重新打开（reopen），避免已处理的旧缺陷掩盖新问题。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable

# 冲突类缺陷（规则间矛盾/边界重叠/冗余），优先级最高
CONFLICT_TYPES = frozenset({"logical_contradiction", "boundary_overlap", "redundant"})
# 实质缺陷：影响规则能否参与图谱构建与文档审查
BLOCKING_SEVERITIES = ("error", "warning")
# 归桶顺序（互斥）
BUCKETS = ("conflict", "error", "warning", "info", "healthy")
SEVERITIES = ("error", "warning", "info")

RESOLVED = "resolved"
OPEN = "open"

# 消解来源：resolved_by 记录"谁认可了这条缺陷"
RESOLVED_BY_CONFIRM = "user"  # 交互式确认（默认操作人）
RESOLVED_BY_IMPORT = "system:import"  # 导入时无实质缺陷，系统自动确认
RESOLVED_BY_CONFLICT_CLEARED = "system:conflict-cleared"  # 冲突检测确认冲突已消除
RESOLVED_BY_MIGRATION = "system:migration"  # 存量回填

CONFIRM_NOTE = "确认规则时视为已认可该缺陷"
AUTO_CONFIRM_NOTE = "导入时无实质缺陷，自动确认并接受该提示"
CONFLICT_CLEARED_NOTE = "冲突检测确认该冲突已消除"
MIGRATION_NOTE = "历史数据：规则此前已确认启用，视为用户已认可"


def _get(defect: Any, key: str, default: Any = None) -> Any:
    """兼容 dict（数据库 JSONB）与 Pydantic/ORM 对象（schema 输出）。"""
    if isinstance(defect, dict):
        return defect.get(key, default)
    return getattr(defect, key, default)


def is_resolved(defect: Any) -> bool:
    """缺陷是否已被认可/处理。"""
    return str(_get(defect, "resolution") or "").strip().lower() == RESOLVED


def is_open(defect: Any) -> bool:
    """缺陷是否仍未处理。"""
    return not is_resolved(defect)


def is_conflict_defect(defect: Any) -> bool:
    """是否为冲突类缺陷。"""
    return str(_get(defect, "type") or "") in CONFLICT_TYPES


def severity_of(defect: Any) -> str:
    """缺陷严重度（缺省按 info 处理）。"""
    severity = str(_get(defect, "severity") or "info").strip().lower()
    return severity if severity in SEVERITIES else "info"


def open_defects(defects: Iterable[Any] | None) -> list[Any]:
    """未处理缺陷列表。"""
    return [d for d in (defects or []) if is_open(d)]


def resolved_defects(defects: Iterable[Any] | None) -> list[Any]:
    """已处理缺陷列表。"""
    return [d for d in (defects or []) if is_resolved(d)]


def classify(defects: Iterable[Any] | None) -> str:
    """把规则归入唯一页签：conflict / error / warning / info / healthy。"""
    pending = open_defects(defects)
    if any(is_conflict_defect(d) for d in pending):
        return "conflict"
    for severity in SEVERITIES:
        if any(severity_of(d) == severity for d in pending):
            return severity
    return "healthy"


def matches_bucket(defects: Iterable[Any] | None, bucket: str) -> bool:
    """规则是否属于指定页签（``none`` 与 ``healthy`` 等价）。"""
    key = "healthy" if bucket == "none" else bucket
    return classify(defects) == key


def is_healthy(defects: Iterable[Any] | None) -> bool:
    """正常规则：无任何未处理缺陷。"""
    return classify(defects) == "healthy"


def is_blocking_defect(defect: Any) -> bool:
    """**规则缺陷语义侧的**阻塞谓词：冲突类缺陷，或 severity ∈ ('error', 'warning')。

    模块 docstring §3 已如实登记：全仓**尚未收敛**（导入链路两处 + 影子适配器一份
    第二实现都只按 severity 判），本函数的读侧（``has_open_blocking_defect`` /
    ``open_blocking_defects`` / ``resolve_defects(allow_blocking=False)``）**共用**
    这一个定义。
    """
    return is_conflict_defect(defect) or severity_of(defect) in BLOCKING_SEVERITIES


def has_open_blocking_defect(defects: Iterable[Any] | None) -> bool:
    """是否存在未处理的实质缺陷（冲突 / error / warning）。"""
    return any(is_blocking_defect(d) for d in open_defects(defects))


def open_blocking_defects(defects: Iterable[Any] | None) -> list[Any]:
    """未处理的阻塞缺陷列表（逐条事实，供 409 ``details.blocked[]`` 使用）。"""
    return [d for d in (defects or []) if is_open(d) and is_blocking_defect(d)]


def open_severity_counts(defects: Iterable[Any] | None) -> dict[str, int]:
    """未处理缺陷按严重度计数（用于缺陷弹层等逐条展示场景）。"""
    counts = {severity: 0 for severity in SEVERITIES}
    for defect in open_defects(defects):
        counts[severity_of(defect)] += 1
    return counts


def _stamp(at: datetime | None) -> str:
    return (at or datetime.now()).isoformat(timespec="seconds")


def resolve_defects(
    defects: Iterable[Any] | None,
    *,
    by: str = RESOLVED_BY_CONFIRM,
    note: str | None = CONFIRM_NOTE,
    at: datetime | None = None,
    allow_blocking: bool = True,
) -> tuple[list[dict], int]:
    """把未处理缺陷标记为已处理。

    Args:
        allow_blocking: ``True``（默认）＝历史行为，逐字节不变；
            ``False``（E6.4 / Q8-a）＝**阻塞缺陷原样保留且不计数**，只关闭非阻塞条目。

    Returns:
        (缺陷列表, 本次消解条数)。已处理的条目保持原样（幂等）；
        ``allow_blocking=False`` 时被保留的阻塞条目**不新增/不删除任何字段**
        （宽松比较下与输入逐字节相等）。
    """
    stamp = _stamp(at)
    result: list[dict] = []
    resolved_count = 0
    for raw in defects or []:
        if not isinstance(raw, dict):
            result.append(raw)
            continue
        defect = dict(raw)
        if is_open(defect):
            if not allow_blocking and is_blocking_defect(defect):
                # 原样保留：不写 resolution / resolved_at / resolved_by / resolution_note
                result.append(defect)
                continue
            defect["resolution"] = RESOLVED
            defect["resolved_at"] = stamp
            defect["resolved_by"] = by
            if note:
                defect["resolution_note"] = note
            resolved_count += 1
        result.append(defect)
    return result, resolved_count


def reopen_defects(
    defects: Iterable[Any] | None,
    *,
    types: Iterable[str] | None = None,
) -> tuple[list[dict], int]:
    """重新打开已处理的缺陷（同一问题再次出现时使用）。

    Args:
        types: 仅重开这些缺陷类型；None 表示全部类型。
    """
    wanted = set(types) if types else None
    result: list[dict] = []
    reopened = 0
    for raw in defects or []:
        if not isinstance(raw, dict):
            result.append(raw)
            continue
        defect = dict(raw)
        if is_resolved(defect) and (wanted is None or str(defect.get("type") or "") in wanted):
            for key in ("resolution", "resolved_at", "resolved_by", "resolution_note"):
                defect.pop(key, None)
            reopened += 1
        result.append(defect)
    return result, reopened
