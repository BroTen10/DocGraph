# -*- coding: utf-8 -*-
"""发布路径索引迁移 v1（Task E2.7 / C3，Q11 登记）。

**只有 2 个幂等索引，零列变更、零触发器、零数据改写。**

为什么不写 DDL 建表：表结构的单一来源是 ``models/``（``rule_lifecycle`` / ``rule``），
``rule_lifecycle_v2`` 已用 ``create_all`` 建过这 11 张表 + ``rules`` 表早就存在。
本迁移只补两个**新查询路径**缺的索引（``CREATE INDEX IF NOT EXISTS`` ⇒ 可重复执行）。

两个索引与理由（**只增不改不删**）：

1. ``ix_rules_projection_source_version`` —— ``rules((provenance -> 'projection' ->>
   'source_version_id')) WHERE provenance -> 'projection' IS NOT NULL``。
   兼容投影（``services/rule_projection.py``）要按"来源版本"定位投影行：
   ① ``project_version`` 停用上一版投出来、本版没有的行；② ``detect_projection_drift``
   逐行比对。没有它只能全表扫 JSONB —— 而 ``rules`` 是审查主链路的热表。
   **部分索引**保证只覆盖投影行（旧导入链路写的行不进索引，体积可控）。
   ``rules`` 表**零列变更**：复用既有 ``provenance`` JSONB 列（E2.7 硬要求）。

2. ``ix_candidate_rule_revisions_run_accepted`` —— ``candidate_rule_revisions(run_id,
   candidate_no) WHERE status = 'accepted'``。发布服务取"叶子成员"时的查询是
   "本 run 的 accepted 候选、按 candidate_no 稳定排序"；既有索引只有单列 ``run_id`` /
   ``status``，两列相乘的选择性用不上。部分谓词与查询谓词可归一（PG 会把
   ``status = 'accepted'`` 归一成同一形式），EXPLAIN 才可能命中。
"""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

logger = logging.getLogger(__name__)

#: 本迁移创建的索引（名 → DDL）。
PUBLISH_INDEXES: tuple[tuple[str, str], ...] = (
    (
        "ix_rules_projection_source_version",
        "CREATE INDEX IF NOT EXISTS ix_rules_projection_source_version "
        "ON rules ((provenance -> 'projection' ->> 'source_version_id')) "
        "WHERE provenance -> 'projection' IS NOT NULL",
    ),
    (
        "ix_candidate_rule_revisions_run_accepted",
        "CREATE INDEX IF NOT EXISTS ix_candidate_rule_revisions_run_accepted "
        "ON candidate_rule_revisions (run_id, candidate_no) "
        "WHERE status = 'accepted'",
    ),
)


def install_publish_indexes(conn: Connection) -> None:
    """幂等安装 2 个索引（``engine`` 也可以是 :class:`~sqlalchemy.engine.Connection`）。"""

    for _name, ddl in PUBLISH_INDEXES:
        conn.execute(text(ddl))


def publish_index_installed(conn: Connection, name: str) -> bool:
    """索引是否已存在（``pg_indexes`` 直查；用于安装后自检）。"""

    return bool(
        conn.execute(
            text("SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() AND indexname = :name"),
            {"name": name},
        ).first()
    )


def apply_rule_publish_v1_migration(engine: Engine) -> None:
    """入口：确保发布路径的 2 个索引存在（可重复执行，失败即让启动失败）。"""

    with engine.begin() as conn:
        install_publish_indexes(conn)
        missing = [
            name for name, _ in PUBLISH_INDEXES if not publish_index_installed(conn, name)
        ]
        if missing:
            # 索引缺失 = 投影/发布查询会退化成全表扫；宁可启动失败也不要静默降级
            raise RuntimeError(
                f"发布索引迁移 v1 失败：索引未安装 {missing}（应装 {len(PUBLISH_INDEXES)} 个）"
            )
    logger.info("发布索引迁移 v1 完成：%d 个幂等索引", len(PUBLISH_INDEXES))
