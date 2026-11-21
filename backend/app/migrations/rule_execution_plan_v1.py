# -*- coding: utf-8 -*-
"""执行计划路径索引迁移 v1（Task E3.1 / C1，Q2 裁决）。

**只有 4 个幂等索引，零列变更、零触发器、零数据改写。**

为什么不写 DDL 建表：表结构的单一来源是 ``models/execution_plan.py``
（``rule_execution_plans`` 随 ``Base.metadata.create_all`` 建，与 E2.7 的 ``rules``
同裁决）。本迁移只补 4 个**索引**（``CREATE [UNIQUE] INDEX IF NOT EXISTS`` ⇒ 可重复执行）：

1. ``uq_rule_execution_plans_revision_version`` —— 唯一索引
   ``(tenant_id, rule_revision_id, plan_schema_version, compiler_version)``：
   "同一修订 × 同一编译器只允许一条计划行"的 DB 兜底。选 **唯一索引**而非表约束，
   是为了让"纯 create_all"与"迁移重建"两条路径落到同一结构（迁移只能加索引，
   加不了约束），结构快照测试才对得上。
2. ``ix_rule_execution_plans_set_status`` —— ``(tenant_id, rule_set_id, status)``：
   发布/运维按规则集列计划与状态分布（E3.4 的"无计划 / semantic 数"查询走它）。
3. ``ix_rule_execution_plans_plan_hash`` —— ``(plan_hash)``：按内容哈希反查计划
   （run 侧 census 与 publish 侧对账、同结构复用同一计划）。
4. ``ix_rule_execution_plans_tenant_rule_key`` —— ``(tenant_id, rule_key)``：
   按规则身份聚合历史计划（同一 rule_key 的多个修订各有计划行）。

索引名与 DDL **必须**与 ``models.execution_plan.EXECUTION_PLAN_INDEXES`` 一致
（由 ``tests/test_rule_execution_plan_models.py`` 对账钉住，防两侧漂移）。
"""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from ..models.execution_plan import EXECUTION_PLAN_INDEXES, EXECUTION_PLAN_INDEX_NAMES

logger = logging.getLogger(__name__)

#: 本迁移创建的索引（名 → DDL）——单一来源是模型模块，本迁移只**取用**。
EXECUTION_PLAN_INDEX_DDL: tuple[tuple[str, str], ...] = EXECUTION_PLAN_INDEXES


def install_execution_plan_indexes(conn: Connection) -> None:
    """幂等安装 4 个索引（``conn`` 也可以是 :class:`~sqlalchemy.engine.Connection`）。"""

    for _name, ddl in EXECUTION_PLAN_INDEX_DDL:
        conn.execute(text(ddl))


def execution_plan_index_installed(conn: Connection, name: str) -> bool:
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


def apply_rule_execution_plan_v1_migration(engine: Engine) -> None:
    """入口：确保执行计划表的 4 个索引存在（可重复执行，失败即让启动失败）。"""

    with engine.begin() as conn:
        install_execution_plan_indexes(conn)
        missing = [
            name for name in EXECUTION_PLAN_INDEX_NAMES if not execution_plan_index_installed(conn, name)
        ]
        if missing:
            # 索引缺失 = 计划查询退化成全表扫 + 重复计划行失去 DB 兜底；宁可启动失败
            raise RuntimeError(
                f"执行计划索引迁移 v1 失败：索引未安装 {missing}"
                f"（应装 {len(EXECUTION_PLAN_INDEX_NAMES)} 个）"
            )
    logger.info("执行计划索引迁移 v1 完成：%d 个幂等索引", len(EXECUTION_PLAN_INDEX_NAMES))


__all__ = [
    "EXECUTION_PLAN_INDEX_DDL",
    "apply_rule_execution_plan_v1_migration",
    "execution_plan_index_installed",
    "install_execution_plan_indexes",
]
