# -*- coding: utf-8 -*-
"""规范化 JSON、AST 规范化与结构签名（Task E2.1 / C1 的**唯一**实现）。

本模块是 ``services/rule_lifecycle_hash`` 里 ``canonical_json`` 及其私有件的**搬迁目的地**
（E2.1 R1）：语义逐字保留，``rule_lifecycle_hash`` 改为再导出**同一对象**
（``rule_lifecycle_hash.canonical_json is rule_ir.canonicalize.canonical_json``），
以保证既有 AST 的 sha256 **逐字节不变**。

规范化要点（直接决定哈希能否跨 PG jsonb 往返稳定）：

- dict 键排序、无空白、``ensure_ascii=False``、UTF-8；递归丢 ``None`` / ``{}`` / ``[]``
  （**保留空字符串**与 ``0`` / ``false``）；列表顺序原样（``ORDER_INSENSITIVE_AST_FIELDS``
  除外，按元素 canonical 形式排序）；
- **数字统一为十进制规范字符串**：``bool`` 先于数字判断；用 ``format(Decimal, "f")``
  定点输出（**不用** ``normalize()``——它按 context 的 28 位 ``prec`` 舍入，会让
  29 位以上、仅末位不同的数字撞成同一哈希），再去掉小数尾零；``0`` 一律 ``"0"``
  （消除 ``-0``）。理由：PG jsonb 往返会把 ``0.50 → 0.5``、``1e2 → 100``、``5.0 → 5.0``，
  只有先规范化成十进制字符串才能保证"同一语义 ⇒ 同一哈希"；
- 非有限浮点 → ``ValueError``；不支持类型 → 带路径 ``TypeError``。

在规范化 JSON 之上，本模块还提供两件 **AST 级** 的工具：

- :func:`canonicalize_ast`：折叠输入别名（``predicate → operator``）、丢空、排序
  ``evidence_requirements``、整值浮点归一（``400.0 → 400``）。**不改写 semantic 结构、
  不补 ``source_refs``、不猜类型**——补形状属 E2.3 的职责；
- :func:`structural_signature`：结构与组合语义的稳定签名（**不含** statement /
  atomic_id / source_refs / provenance），供 E2.5 结构索引与 batch 重复告警复用。

**依赖约束**：rule_ir 必须是**纯库**（只 import stdlib）。
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Final

from .schema import ORDER_INSENSITIVE_AST_FIELDS

# ============================================================================
# 规范化 JSON（自 services/rule_lifecycle_hash.py 逐字搬迁）
# ============================================================================


class _Drop:
    """内部哨兵：``None`` / ``{}`` / ``[]`` 在容器内被丢弃。"""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover
        return "<drop>"


_DROP = _Drop()


def _decimal_text(value: Decimal) -> str:
    """定点十进制文本，**不依赖 decimal context 精度**。

    ``Decimal.normalize()`` 会按当前 context 的 ``prec``（默认 28 位有效数字）舍入，
    导致 29 位以上、仅末位不同的两个数字得到同一规范化串（不同数字 ⇒ 同哈希）。
    这里用 ``format(value, "f")``（定点、按数字自身位数输出，不按 context 舍入）
    再手工去掉小数部分的尾零；零一律 ``"0"``（消除 ``-0`` / ``0E-7``）。
    """

    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    if text in ("", "-", "-0", "0"):
        return "0"
    return text


def _canonical_number(value: Any, *, path: str) -> str:
    if isinstance(value, bool):  # bool 必须先于 int 判断
        raise TypeError(f"{path}: boolean is not a number")
    if isinstance(value, int):
        decimal_value = Decimal(value)
    elif isinstance(value, Decimal):
        decimal_value = value
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path}: non-finite float cannot be hashed: {value!r}")
        decimal_value = Decimal(str(value))
    else:  # pragma: no cover - 调用点已收敛
        raise TypeError(f"{path}: unsupported number type {type(value).__name__}")

    if not decimal_value.is_finite():
        raise ValueError(f"{path}: non-finite number cannot be hashed: {value!r}")
    return _decimal_text(decimal_value)


def _canonicalize(value: Any, *, path: str) -> Any:
    if value is None:
        return _DROP
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float, Decimal)):
        return _canonical_number(value, path=path)
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key in sorted(value.keys(), key=lambda item: str(item)):
            if not isinstance(key, str):
                raise TypeError(f"{path}: JSON object keys must be strings, got {type(key).__name__}")
            item = _canonicalize(value[key], path=f"{path}.{key}")
            if item is _DROP:
                continue
            result[key] = item
        return result if result else _DROP
    if isinstance(value, (list, tuple)):
        result_list: list[Any] = []
        for index, item in enumerate(value):
            normalized = _canonicalize(item, path=f"{path}[{index}]")
            if normalized is _DROP:
                continue
            result_list.append(normalized)
        return result_list if result_list else _DROP
    raise TypeError(f"{path}: unsupported type for hashing: {type(value).__name__}")


def canonical_json(payload: Any) -> str:
    """确定性 JSON 字符串（键排序、无空白、非 ASCII 原样、数字十进制规范化）。"""

    normalized = _canonicalize(payload, path="$")
    if normalized is _DROP:
        if isinstance(payload, Mapping):
            normalized = {}
        elif isinstance(payload, (list, tuple)):
            normalized = []
        else:
            normalized = None
    return json.dumps(
        normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ============================================================================
# AST 级规范化
# ============================================================================

#: ``structural_signature`` 覆盖的顶层键：结构 + 组合语义，**不含** statement /
#: atomic_id / source_refs / provenance（身份与出处不参与结构判定）。
SIGNATURE_FIELDS: Final[tuple[str, ...]] = (
    "subject",
    "object",
    "obligation",
    "operator",
    "condition",
    "exceptions",
    "quantifier",
    "at_least_n",
    "aggregate",
    "currency",
    "unit",
    "tolerance",
    "group_kind",
)

#: 输入别名 → canonical 顶层键（别名只作 canonicalize 的输入，**永不落库**）。
INPUT_ALIASES: Final[dict[str, str]] = {"predicate": "operator"}


def _prune_value(value: Any) -> Any:
    """递归丢 ``None`` / ``{}`` / ``[]``，整值浮点/小数归一成 int（**不动语义**）。"""

    if value is None:
        return _DROP
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer():
            return int(value)
        return value
    if isinstance(value, Decimal):
        if value.is_finite() and value == value.to_integral_value():
            return int(value)
        return value
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key in sorted(value.keys(), key=lambda item: str(item)):
            item = _prune_value(value[key])
            if item is _DROP:
                continue
            result[str(key)] = item
        return result if result else _DROP
    if isinstance(value, (list, tuple)):
        items: list[Any] = []
        for item in value:
            pruned = _prune_value(item)
            if pruned is _DROP:
                continue
            items.append(pruned)
        return items if items else _DROP
    return value


def canonicalize_ast(ast: Mapping[str, Any]) -> dict[str, Any]:
    """AST 的规范化形态（幂等；保内容哈希；不改写语义）。

    步骤（E2.1 计划 §5）：

    1. 折叠输入别名（:data:`INPUT_ALIASES`，``predicate → operator``；canonical 键胜出）；
    2. 递归丢 ``None`` / ``{}`` / ``[]``（保留空字符串与 ``0`` / ``false``）；
    3. ``evidence_requirements`` 按元素 canonical 形式排序（顺序不敏感字段）；
    4. 整值浮点归一（``400.0 → 400``）。

    **不做**的事：不补 ``source_refs``、不猜 ``value_type``、不把 ``doc_type`` 改写成
    ``object_type``、不把语义义务拆开——这些属于 E2.3 编译期或 E2.6 本体解析。

    不变式：``canonicalize_ast(canonicalize_ast(x)) == canonicalize_ast(x)`` 且
    ``hash_canonical_ast(canonicalize_ast(x)) == hash_canonical_ast(x)``。
    """

    if not isinstance(ast, Mapping):
        raise TypeError(f"canonicalize_ast expects a mapping, got {type(ast).__name__}")

    payload: dict[str, Any] = {str(key): value for key, value in ast.items()}
    for alias, canonical_key in INPUT_ALIASES.items():
        if alias not in payload:
            continue
        alias_value = payload.pop(alias)
        current = payload.get(canonical_key)
        if current is None or (isinstance(current, str) and not current.strip()):
            payload[canonical_key] = alias_value

    pruned = _prune_value(payload)
    result: dict[str, Any] = pruned if isinstance(pruned, dict) else {}

    for key in ORDER_INSENSITIVE_AST_FIELDS:
        value = result.get(key)
        if isinstance(value, list):
            result[key] = sorted(value, key=canonical_json)
    return result


def structural_signature(ast: Mapping[str, Any]) -> str:
    """结构 + 组合语义的稳定签名（供 E2.5 结构索引 / batch 重复告警复用）。

    覆盖 :data:`SIGNATURE_FIELDS`；``statement`` / ``atomic_id`` / ``source_refs`` /
    ``provenance`` 等**身份与出处**不影响签名（同一结构在不同出处下应当可被识别为同构）。
    """

    canonical = canonicalize_ast(ast)
    payload = {key: canonical[key] for key in SIGNATURE_FIELDS if key in canonical}
    return _digest(canonical_json(payload))


__all__ = [
    "canonical_json",
    "canonicalize_ast",
    "structural_signature",
    "SIGNATURE_FIELDS",
    "INPUT_ALIASES",
]
