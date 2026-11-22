# -*- coding: utf-8 -*-
"""版本化图谱投影台账的索引迁移 v1（Task E3.2 / C1，Q2 裁决）。

**只有 3 个幂等索引，零列变更、零触发器、零数据改写。**

为什么不写 DDL 建表：表结构的单一来源是 ``models/graph_projection.py``
（``rule_graph_projections`` 随 ``Base.metadata.create_all`` 建，与 E2.7 的 ``rules`` /
E3.1 的 ``rule_execution_plans`` 同裁决）。本迁移只补 3 个**索引**：

1. ``uq_rule_graph_projections_version_projector`` —— 唯一索引
   ``(tenant_id, rule_set_version_id, projector_version)``：
   "一个版本 × 一个投影器版本恰好一行"的 DB 兜底（重试走 ``ON CONFLICT DO UPDATE``）。
   选**唯一索引**而非表约束，是为了让"纯 create_all"与"迁移重建"两条路径落到同一结构。
2. ``ix_rule_graph_projections_set_status`` —— ``(tenant_id, rule_set_id, status,
   created_at)``：active 投影失败时回退"同规则集最近一次 projected"（Q2 裁决）
   与运维列状态分布都走它。
3. ``ix_rule_graph_projections_graph_id`` —— ``(graph_id)``：读端点按 graph_id
   反查租户归属（V2 图今天对所有读端点 404 的修复点）。

索引名与 DDL **必须**与 ``models.graph_projection.PROJECTION_INDEXES`` 一致
（由 ``tests/test_versioned_graph_projection.py`` 对账钉住，防两侧漂移）。
"""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from ..models.graph_projection import PROJECTION_INDEXES, PROJECTION_INDEX_NAMES

logger = logging.getLogger(__name__)

#: 本迁移创建的索引（名 → DDL）——单一来源是模型模块，本迁移只**取用**。
PROJECTION_INDEX_DDL: tuple[tuple[str, str], ...] = PROJECTION_INDEXES


def install_projection_indexes(conn: Connection) -> None:
    """幂等安装 3 个索引（``conn`` 也可以是 :class:`~sqlalchemy.engine.Connection`）。"""

    for _name, ddl in PROJECTION_INDEX_DDL:
        conn.execute(text(ddl))


def projection_index_installed(conn: Connection, name: str) -> bool:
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


def apply_rule_graph_projection_v1_migration(engine: Engine) -> None:
    """入口：确保投影台账的 3 个索引存在（可重复执行，失败即让启动失败）。"""

    with engine.begin() as conn:
        install_projection_indexes(conn)
        missing = [
            name
            for name in PROJECTION_INDEX_NAMES
            if not projection_index_installed(conn, name)
        ]
        if missing:
            # 索引缺失 = 唯一键失去 DB 兜底（会出现同版本多行投影事实）+ 读端全表扫；宁可启动失败
            raise RuntimeError(
                f"图谱投影台账索引迁移 v1 失败：索引未安装 {missing}"
                f"（应装 {len(PROJECTION_INDEX_NAMES)} 个）"
            )
    logger.info("图谱投影台账索引迁移 v1 完成：%d 个幂等索引", len(PROJECTION_INDEX_NAMES))


__all__ = [
    "PROJECTION_INDEX_DDL",
    "apply_rule_graph_projection_v1_migration",
    "install_projection_indexes",
    "projection_index_installed",
]
