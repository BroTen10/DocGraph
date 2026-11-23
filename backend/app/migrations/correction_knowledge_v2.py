# -*- coding: utf-8 -*-
"""修正知识层 v2 迁移：3 张表的幂等建表 + 1 个不可变性触发器（Task E7.1 / C1，Q3c）。

**幂等只增**，与 ``evidence_v2`` / ``rule_lifecycle_v2`` 同一模式：表结构的单一来源是
:mod:`app.models.correction_knowledge` 的 ``__table_args__``，本模块只做三件事：

1. ``Base.metadata.create_all(tables=[3 张])``（幂等，只建缺失的表；索引/约束随建表落地）；
2. 安装 1 个 plpgsql 函数 + **2 个**触发器：
   - 行级 ``trg_correction_events_immutable``（``UPDATE OR DELETE``）：``correction_events``
     是追加型事实，行内容改不动；删除只在
     ``app.correction_knowledge_maintenance = 'on'``（``SET LOCAL``，事务级）时放行；
   - 语句级 ``trg_correction_events_truncate_guard``（``TRUNCATE``）：**PG 的行级触发器对
     TRUNCATE 不触发**，没有它 ``TRUNCATE … CASCADE`` 可绕过不可变性（实测）；
3. 装后自检：缺表 / 缺触发器一律 ``raise RuntimeError`` ⇒ **启动失败**（不能只留一行日志）。

**两张知识表（``correction_knowledge`` / ``correction_knowledge_events``）刻意不装触发器**：
它们是**可变状态机行**（E7.2 聚类推进状态、E7.3 写评测与晋升），与 ``ontology_candidates`` 同裁决。

**本模块对本仓已有表零语句**：不动 ``llm_corrections``（旧账本零 DDL、零语义改动，Q7①）、
不动任何生命周期表 / 证据表（新表对它们**没有任何外键**，Q3b）。
本模块也**不得** import ``settings_service``（本任务零新开关；``MODE_KEYS`` 仍 10 个），
且**不得包含任何数据操作语句**（Q7② 第 1 条机械保证：旧数据在结构上不可能被搬进新表）。
"""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from ..models.correction_knowledge import (
    CORRECTION_EVENT_TABLE,
    CORRECTION_KNOWLEDGE_TABLES,
    CORRECTION_MAINTENANCE_SETTING as MAINTENANCE_SETTING,
    SUBJECT_REF_INDEX_NAME,
)

logger = logging.getLogger(__name__)

#: 不可变性触发器函数名（修正知识族**自己的**函数；证据族与规则生命周期族的函数不动）。
IMMUTABLE_GUARD_FUNCTION = "correction_event_immutable_guard"

#: 1 个**行级**触发器：``(表名, 触发器名, 函数名, 事件)``（本族**自己的** TRIGGER_SPECS，
#: 绝不改 ``evidence_v2.TRIGGER_SPECS`` / ``rule_lifecycle_v2.TRIGGER_SPECS``）。
TRIGGER_SPECS: tuple[tuple[str, str, str, str], ...] = (
    (
        "correction_events",
        "trg_correction_events_immutable",
        IMMUTABLE_GUARD_FUNCTION,
        "UPDATE OR DELETE",
    ),
)

#: 1 个**语句级** ``TRUNCATE`` 守卫（审查打回项 3）：PG 的行级触发器**对 TRUNCATE 不触发**，
#: 因此 ``TRUNCATE correction_events CASCADE`` 能绕过不可变性（实测：裸 TRUNCATE 会被成员表
#: 外键以 ``0A000`` 挡住，CASCADE 却放行且无需维护上下文）。判据与行级**同一个 GUC**。
TRUNCATE_TRIGGER_SPECS: tuple[tuple[str, str, str, str], ...] = (
    (
        "correction_events",
        "trg_correction_events_truncate_guard",
        IMMUTABLE_GUARD_FUNCTION,
        "TRUNCATE",
    ),
)

#: 全部触发器（装后自检覆盖 2 个 = 1 行级 + 1 语句级）。
ALL_TRIGGER_SPECS: tuple[tuple[str, str, str, str], ...] = (
    TRIGGER_SPECS + TRUNCATE_TRIGGER_SPECS
)

_MAINTENANCE_ON = f"current_setting('{MAINTENANCE_SETTING}', true) = 'on'"

_IMMUTABLE_GUARD_SQL = f"""
CREATE OR REPLACE FUNCTION {IMMUTABLE_GUARD_FUNCTION}() RETURNS trigger
LANGUAGE plpgsql AS $correction_event_immutable$
BEGIN
    -- 语句级 TRUNCATE：行触发器覆盖不到，必须单独拦（否则 CASCADE 能清掉全部事件）。
    IF TG_OP = 'TRUNCATE' THEN
        IF {_MAINTENANCE_ON} THEN
            RETURN NULL;  -- 语句级触发器的返回值被忽略
        END IF;
        RAISE EXCEPTION
            'correction_event_immutable: %.% 不允许清空（修正事件只能追加；'
            '维护请显式开启修正知识维护上下文）',
            TG_TABLE_SCHEMA, TG_TABLE_NAME
            USING ERRCODE = '55000';
    END IF;

    IF TG_OP = 'DELETE' THEN
        IF {_MAINTENANCE_ON} THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION
            'correction_event_immutable: %.% 行不允许删除（修正事件只能追加；'
            '维护请显式开启修正知识维护上下文）',
            TG_TABLE_SCHEMA, TG_TABLE_NAME
            USING ERRCODE = '55000';
    END IF;

    -- 行内容**永不**放行：修正事件是"当时发生了什么"的事实，改它等于伪造历史。
    RAISE EXCEPTION
        'correction_event_immutable: %.% 行不允许修改（修正事件只能追加）',
        TG_TABLE_SCHEMA, TG_TABLE_NAME
        USING ERRCODE = '55000';
END
$correction_event_immutable$;
"""

TRIGGER_FUNCTION_SQL: tuple[tuple[str, str], ...] = (
    (IMMUTABLE_GUARD_FUNCTION, _IMMUTABLE_GUARD_SQL),
)


# ============================================================================
# E7.4：``subject_ref`` 表达式索引（**对既有库补建**，新库由 ``__table_args__`` 建）
# ============================================================================

#: 索引定义按**单一真源** ``SUBJECT_REF_INDEX_NAME`` 与 ``models`` 逐个字对齐：
#: ``(tenant_id, (subject_ref ->> 'target_id'))``。``->>`` 而不是 ``->``：读面按
#: **文本等值**过滤 ``target_id``（``->`` 得到 ``jsonb``，等值比较用不上 btree）。
SUBJECT_REF_INDEX_SQL: str = (
    f"CREATE INDEX IF NOT EXISTS {SUBJECT_REF_INDEX_NAME} "
    f"ON {CORRECTION_EVENT_TABLE} (tenant_id, (subject_ref ->> 'target_id'))"
)


def ensure_subject_ref_index(conn: Connection) -> None:
    """幂等补建 ``subject_ref`` 表达式索引（``IF NOT EXISTS`` ⇒ 可重复执行、含 down 安全）。

    回滚 = ``DROP INDEX IF EXISTS``（纯读投影的**唯一**结构依赖；索引缺失只降速，
    不会让任何写入失败）。
    """

    conn.execute(text(SUBJECT_REF_INDEX_SQL))


def subject_ref_index_exists(conn: Connection, schema: str | None = None) -> bool:
    """索引是否已存在（装后自检 + 测试共用；**按 schema 收敛**，不靠 search_path 猜）。"""

    resolved_schema = schema or conn.execute(text("SELECT current_schema()")).scalar_one()
    return bool(
        conn.execute(
            text(
                """
                SELECT 1
                FROM pg_indexes
                WHERE schemaname = :schema_name
                  AND tablename = :table_name
                  AND indexname = :index_name
                """
            ),
            {
                "schema_name": resolved_schema,
                "table_name": CORRECTION_EVENT_TABLE,
                "index_name": SUBJECT_REF_INDEX_NAME,
            },
        ).scalar()
    )


# ============================================================================
# 建表
# ============================================================================


def ensure_correction_knowledge_tables(engine: Engine | Connection) -> None:
    """幂等创建 3 张表（只建缺失的表，不触碰既有数据）。"""

    from ..database import Base
    from ..models import correction_knowledge  # noqa: F401  确保表已注册到 metadata

    tables = [Base.metadata.tables[name] for name in CORRECTION_KNOWLEDGE_TABLES]
    Base.metadata.create_all(bind=engine, tables=tables)


# ============================================================================
# 触发器
# ============================================================================


def correction_knowledge_trigger_installed(
    conn: Connection, table: str, name: str, schema: str | None = None
) -> bool:
    """指定 **schema 内**的表上是否已安装指定触发器（排除内部触发器）。"""

    resolved_schema = schema or conn.execute(text("SELECT current_schema()")).scalar_one()
    return bool(
        conn.execute(
            text(
                """
                SELECT 1
                FROM pg_trigger AS t
                JOIN pg_class AS c ON c.oid = t.tgrelid
                JOIN pg_namespace AS n ON n.oid = c.relnamespace
                WHERE t.tgname = :trigger_name
                  AND c.relname = :table_name
                  AND n.nspname = :schema_name
                  AND NOT t.tgisinternal
                """
            ),
            {
                "trigger_name": name,
                "table_name": table,
                "schema_name": resolved_schema,
            },
        ).scalar()
    )


def install_correction_knowledge_triggers(conn: Connection) -> None:
    """幂等安装 1 个函数 + 2 个触发器（1 行级 + 1 语句级 TRUNCATE 守卫）。"""

    for _name, sql in TRIGGER_FUNCTION_SQL:
        conn.execute(text(sql))
    for table, trigger, function, events in TRIGGER_SPECS:
        conn.execute(text(f"DROP TRIGGER IF EXISTS {trigger} ON {table}"))
        conn.execute(
            text(
                f"CREATE TRIGGER {trigger} "
                f"BEFORE {events} ON {table} "
                f"FOR EACH ROW EXECUTE FUNCTION {function}()"
            )
        )
    for table, trigger, function, events in TRUNCATE_TRIGGER_SPECS:
        conn.execute(text(f"DROP TRIGGER IF EXISTS {trigger} ON {table}"))
        conn.execute(
            text(
                f"CREATE TRIGGER {trigger} "
                f"BEFORE {events} ON {table} "
                f"FOR EACH STATEMENT EXECUTE FUNCTION {function}()"
            )
        )


# ============================================================================
# 入口
# ============================================================================


def apply_correction_knowledge_v2_migration(engine: Engine) -> None:
    """入口：3 张表 + 1 个触发器（可重复执行，失败即启动失败）。"""

    ensure_correction_knowledge_tables(engine)
    with engine.begin() as conn:
        # E7.4：新库索引随 create_all 落地；既有库靠这一句补建（幂等，含 down 安全）。
        ensure_subject_ref_index(conn)
        install_correction_knowledge_triggers(conn)
        missing_tables = [
            name
            for name in CORRECTION_KNOWLEDGE_TABLES
            if not conn.execute(text("SELECT to_regclass(:name)"), {"name": name}).scalar()
        ]
        missing_triggers = [
            trigger
            for table, trigger, _function, _events in ALL_TRIGGER_SPECS
            if not correction_knowledge_trigger_installed(conn, table, trigger)
        ]
        if missing_tables or missing_triggers or not subject_ref_index_exists(conn):
            # 缺表 = 修正事件无处落地（记账静默丢失）；缺触发器 = 不可变性执法残缺；
            # 缺索引 = ④ 的按实例读面退化成全表扫描。三者都不能静默：宁可启动失败。
            raise RuntimeError(
                "修正知识层迁移 v2 失败："
                f"缺表 {missing_tables}，缺触发器 {missing_triggers}，"
                f"缺索引 {SUBJECT_REF_INDEX_NAME}"
                f"（应装 {len(ALL_TRIGGER_SPECS)} 个触发器 + 1 个索引）"
            )
    logger.info(
        "修正知识层迁移 v2 完成：%d 张表 + %d 个触发器",
        len(CORRECTION_KNOWLEDGE_TABLES),
        len(ALL_TRIGGER_SPECS),
    )


__all__ = [
    "ALL_TRIGGER_SPECS",
    "IMMUTABLE_GUARD_FUNCTION",
    "MAINTENANCE_SETTING",
    "SUBJECT_REF_INDEX_SQL",
    "TRIGGER_FUNCTION_SQL",
    "TRIGGER_SPECS",
    "TRUNCATE_TRIGGER_SPECS",
    "apply_correction_knowledge_v2_migration",
    "correction_knowledge_trigger_installed",
    "ensure_correction_knowledge_tables",
    "ensure_subject_ref_index",
    "install_correction_knowledge_triggers",
    "subject_ref_index_exists",
]
