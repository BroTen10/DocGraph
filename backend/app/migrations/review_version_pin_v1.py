# -*- coding: utf-8 -*-
"""``review_tasks`` 版本固定列的迁移 v1（Task E3.3 / C1，Q2 / Q3 裁决）。

**加 4 列 + 3 索引 + 2 复合外键 + 一次存量回填，全部幂等，零数据改写（除回填）。**

为什么需要迁移而不是只靠 ``create_all``：``create_all`` 只建缺失的**表**，
不会给**已存在**的 ``review_tasks`` 加列 / 加约束。开发库与线上库的 ``review_tasks``
都已存在，所以列、索引、外键都必须由本迁移补。

四列（Q2 裁决，比原计划多一个 ``legacy_version_mode``）：

1. ``rule_set_version_id``：任务启动时固定的 active published 版本（可空）；
2. ``graph_projection_id``：该版本的投影台账行（**只在服务被问版本自己的成功投影时**写，
   跨版本回退一律留 NULL —— R-critical）；
3. ``pipeline_snapshot``：启动时冻结的运行快照（JSONB，NOT NULL 默认 ``{}``），
   **只存哈希 / id / 计数 / 原因码**，绝不存规则或提示词正文；
4. ``legacy_version_mode``：布尔 + 部分索引。旧任务默认 true；
   E8.3"规则与图谱版本一致率 100%"这条硬门需要可单列聚合的布尔。

存量回填：``legacy_version_mode = true WHERE rule_set_version_id IS NULL``。
**存量行默认即 legacy（不伪造版本）**——没有版本事实的行不能假装固定过版本。

索引名 / DDL 与复合外键名**必须**与 ``models.review_task`` 的
``REVIEW_TASK_PIN_INDEXES`` / ``REVIEW_TASK_PIN_FOREIGN_KEYS`` 一致
（由 ``tests/test_review_version_pinning.py`` 对账钉住，防两侧漂移）。
"""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from ..models.review_task import (
    REVIEW_TASK_PIN_FOREIGN_KEYS,
    REVIEW_TASK_PIN_INDEXES,
    REVIEW_TASK_PIN_INDEX_NAMES,
)

logger = logging.getLogger(__name__)

#: 本迁移新增的列（``(列名, DDL 片段)``）。``pipeline_snapshot`` / ``legacy_version_mode``
#: 是 NOT NULL + server_default ⇒ 旧 raw SQL 写入路径（省略新列）零影响。
REVIEW_VERSION_PIN_COLUMNS: tuple[tuple[str, str], ...] = (
    (
        "rule_set_version_id",
        "ALTER TABLE review_tasks ADD COLUMN IF NOT EXISTS rule_set_version_id UUID",
    ),
    (
        "graph_projection_id",
        "ALTER TABLE review_tasks ADD COLUMN IF NOT EXISTS graph_projection_id UUID",
    ),
    (
        "pipeline_snapshot",
        "ALTER TABLE review_tasks ADD COLUMN IF NOT EXISTS pipeline_snapshot "
        "JSONB NOT NULL DEFAULT '{}'::jsonb",
    ),
    (
        "legacy_version_mode",
        "ALTER TABLE review_tasks ADD COLUMN IF NOT EXISTS legacy_version_mode "
        "BOOLEAN NOT NULL DEFAULT true",
    ),
)

#: 存量回填：没有版本事实的行**显式**标 legacy（幂等；默认值相同，只是把语义写实）。
REVIEW_VERSION_PIN_BACKFILL = (
    "UPDATE review_tasks SET legacy_version_mode = true "
    "WHERE rule_set_version_id IS NULL AND legacy_version_mode IS DISTINCT FROM true"
)

#: 索引名 → DDL（单一来源是模型模块，本迁移只**取用**）。
REVIEW_VERSION_PIN_INDEX_DDL: tuple[tuple[str, str], ...] = REVIEW_TASK_PIN_INDEXES


def install_review_version_pin_columns(conn: Connection) -> None:
    """幂等加 4 列（``ADD COLUMN IF NOT EXISTS``）。"""

    for _name, ddl in REVIEW_VERSION_PIN_COLUMNS:
        conn.execute(text(ddl))


def install_review_version_pin_indexes(conn: Connection) -> None:
    """幂等安装 3 个索引（``CREATE INDEX IF NOT EXISTS``）。"""

    for _name, ddl in REVIEW_VERSION_PIN_INDEX_DDL:
        conn.execute(text(ddl))


def _constraint_exists(conn: Connection, name: str) -> bool:
    return bool(
        conn.execute(
            text("SELECT 1 FROM pg_constraint WHERE conname = :name"),
            {"name": name},
        ).first()
    )


def install_review_version_pin_foreign_keys(conn: Connection) -> None:
    """幂等补 2 个复合外键（``pg_constraint`` 先查后加）。

    为什么必须显式补：``create_all`` 不加约束到已存在的表；而这两个外键正是
    "被任务引用的版本 / 台账行不可删除"的 DB 兜底（E1.4 引用检查 + E8 回收保护集）。
    加约束时**不**扫描全表（PG 的 ``ADD CONSTRAINT`` 默认会校验，但存量行两列皆 NULL，
    NULL 不参与外键校验 ⇒ 校验是 O(0)）。
    """

    for name, column, target in REVIEW_TASK_PIN_FOREIGN_KEYS:
        if _constraint_exists(conn, name):
            continue
        conn.execute(
            text(
                f"ALTER TABLE review_tasks ADD CONSTRAINT {name} "
                f"FOREIGN KEY ({column}, tenant_id) "
                f"REFERENCES {target} (id, tenant_id) "
                "ON DELETE NO ACTION DEFERRABLE INITIALLY DEFERRED"
            )
        )


def install_review_version_pin_backfill(conn: Connection) -> None:
    """幂等回填存量行为 legacy（重复执行零副作用）。"""

    conn.execute(text(REVIEW_VERSION_PIN_BACKFILL))


def review_version_pin_column_installed(conn: Connection, name: str) -> bool:
    """列是否已存在（``information_schema`` 直查；用于安装后自检）。"""

    return bool(
        conn.execute(
            text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'review_tasks' "
                "AND column_name = :name"
            ),
            {"name": name},
        ).first()
    )


def apply_review_version_pin_v1_migration(engine: Engine) -> None:
    """入口：确保 4 列 / 3 索引 / 2 外键存在并完成存量回填（可重复执行）。

    任何一步失败都让启动失败：缺列会让 E3.3 的固定语义退化成"看起来固定过"，
    缺外键会让被引用的版本被删（历史任务不可重放），两者都不能静默。
    """

    with engine.begin() as conn:
        install_review_version_pin_columns(conn)
        install_review_version_pin_indexes(conn)
        install_review_version_pin_foreign_keys(conn)
        install_review_version_pin_backfill(conn)
        missing_columns = [
            name
            for name, _ddl in REVIEW_VERSION_PIN_COLUMNS
            if not review_version_pin_column_installed(conn, name)
        ]
        missing_indexes = [
            name
            for name in REVIEW_TASK_PIN_INDEX_NAMES
            if not conn.execute(
                text(
                    "SELECT 1 FROM pg_indexes "
                    "WHERE schemaname = current_schema() AND indexname = :name"
                ),
                {"name": name},
            ).first()
        ]
        missing_fks = [
            name
            for name, _column, _target in REVIEW_TASK_PIN_FOREIGN_KEYS
            if not _constraint_exists(conn, name)
        ]
        if missing_columns or missing_indexes or missing_fks:
            raise RuntimeError(
                "review_tasks 版本固定迁移 v1 失败："
                f"缺列 {missing_columns}，缺索引 {missing_indexes}，缺外键 {missing_fks}"
            )
    logger.info(
        "review_tasks 版本固定迁移 v1 完成：%d 列 / %d 索引 / %d 外键 + legacy 回填",
        len(REVIEW_VERSION_PIN_COLUMNS),
        len(REVIEW_TASK_PIN_INDEX_NAMES),
        len(REVIEW_TASK_PIN_FOREIGN_KEYS),
    )


__all__ = [
    "REVIEW_VERSION_PIN_BACKFILL",
    "REVIEW_VERSION_PIN_COLUMNS",
    "REVIEW_VERSION_PIN_INDEX_DDL",
    "apply_review_version_pin_v1_migration",
    "install_review_version_pin_backfill",
    "install_review_version_pin_columns",
    "install_review_version_pin_foreign_keys",
    "install_review_version_pin_indexes",
    "review_version_pin_column_installed",
]
