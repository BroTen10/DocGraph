# -*- coding: utf-8 -*-
"""双图对比报告表的索引迁移 v1（Task E3.4 / C1，Q2 / R3 裁决）。

**只有 3 个幂等索引，零列变更、零触发器、零数据改写。**

为什么不写 DDL 建表：表结构的单一来源是 ``models/graph_projection_comparison.py``
（``graph_projection_comparisons`` 随 ``Base.metadata.create_all`` 建，与 E2.7 的
``rules`` / E3.1 的 ``rule_execution_plans`` / E3.2 的 ``rule_graph_projections``
同裁决）。本迁移只补 3 个**索引**：

1. ``uq_graph_projection_comparisons_version_projector`` —— 唯一索引
   ``(tenant_id, rule_set_version_id, projector_version)``：
   "一个版本 × 一个投影器版本恰好一行结论"的 DB 兜底（重跑走 ``ON CONFLICT DO UPDATE``）；
2. ``ix_graph_projection_comparisons_set_gate`` —— ``(tenant_id, rule_set_id,
   gate_status, created_at)``：门禁"范围内每个规则集是否有 passed 结论"走它；
3. ``ix_graph_projection_comparisons_graph_id`` —— ``(graph_id)``：按版本图反查结论。

**不加不可变触发器**（Q2：派生报告允许 upsert）；因此本表也**不进**
``IMMUTABLE_MODELS`` / ``TRIGGER_SPECS``。

索引名与 DDL **必须**与 ``models.graph_projection_comparison.COMPARISON_INDEXES`` 一致
（由 ``tests/test_graph_projection_compare_models.py`` 对账钉住，防两侧漂移）。
"""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from ..models.graph_projection_comparison import (
    COMPARISON_INDEXES,
    COMPARISON_INDEX_NAMES,
)

logger = logging.getLogger(__name__)

#: 本迁移创建的索引（名 → DDL）——单一来源是模型模块，本迁移只**取用**。
COMPARISON_INDEX_DDL: tuple[tuple[str, str], ...] = COMPARISON_INDEXES


def install_comparison_indexes(conn: Connection) -> None:
    """幂等安装 3 个索引（``conn`` 也可以是 :class:`~sqlalchemy.engine.Connection`）。"""

    for _name, ddl in COMPARISON_INDEX_DDL:
        conn.execute(text(ddl))


def comparison_index_installed(conn: Connection, name: str) -> bool:
    """索引是否已存在（``pg_indexes`` 直查；用于安装后自检）。"""

    return bool(
        conn.execute(
            text(
                "SELECT 1 FROM pg_indexes "
                "WHERE schemaname = current_schema() AND indexname = :name"
            ),
            {"name": name},
        ).first()
    )


def apply_graph_projection_comparison_v1_migration(engine: Engine) -> None:
    """入口：确保对比报告表的 3 个索引存在（可重复执行，失败即让启动失败）。"""

    with engine.begin() as conn:
        install_comparison_indexes(conn)
        missing = [
            name
            for name in COMPARISON_INDEX_NAMES
            if not comparison_index_installed(conn, name)
        ]
        if missing:
            # 索引缺失 = 唯一键失去 DB 兜底（会出现同版本多行结论）+ 门禁查询全表扫；宁可启动失败
            raise RuntimeError(
                f"双图对比报告索引迁移 v1 失败：索引未安装 {missing}"
                f"（应装 {len(COMPARISON_INDEX_NAMES)} 个）"
            )
    logger.info("双图对比报告索引迁移 v1 完成：%d 个幂等索引", len(COMPARISON_INDEX_NAMES))


__all__ = [
    "COMPARISON_INDEX_DDL",
    "apply_graph_projection_comparison_v1_migration",
    "comparison_index_installed",
    "install_comparison_indexes",
]
