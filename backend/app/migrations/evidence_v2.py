# -*- coding: utf-8 -*-
"""无损证据层 v2 迁移：10 张表的幂等建表 + ``documents`` 加 1 列 + 5 个不可变性触发器
（Task E4.1 / C2，Q2 / Q8 裁决）。

**不在本模块手写建表 DDL**：表结构的单一来源是 :mod:`app.models.evidence` 的
``__table_args__``（与 ``rule_lifecycle_v2`` 同裁决）。本模块只做四件事：

1. ``ALTER TABLE documents ADD COLUMN IF NOT EXISTS evidence_projection JSONB NOT NULL
   DEFAULT '{}'::jsonb`` —— 兼容投影标记列（Q5：E4.1 只落标记列与契约，
   **写入者归 E4.2**；该列不进 ``DocumentBrief`` ⇒ 前端零 DTO 变更）；
2. ``Base.metadata.create_all(tables=[10 张])``（幂等，只建缺失的表；索引/约束随建表落地）；
3. 安装 **2 个 plpgsql 函数 + 6 个触发器**（``evidence_immutable_guard`` ×5 +
   E4.2 的 ``document_page_content_guard`` ×1），作为 ORM 守卫之外的 DB 层兜底；
4. 装后自检：缺列 / 缺表 / 缺触发器一律 ``raise`` ⇒ **启动失败**（不能只留一行日志）。

触发器语义（计划 §2 Q2）：

- **UPDATE 永不放行**（5 张追加型表：``document_revisions`` / ``evidence_spans`` /
  ``table_regions`` / ``table_cells`` / ``fact_candidates``）；
- **DELETE 仅两种情形放行**：①证据维护上下文
  ``app.evidence_maintenance = 'on'``（``SET LOCAL``，事务级）；
  ②**归属 ``documents`` 行已不存在**（PG 级联清理：父行先删、AFTER 触发器后跑，
  因此级联路径下"父已删"判定一定成立 ⇒ **不需要** ``pg_trigger_depth()`` 兜底）。
- 其余 5 张（``document_pages`` / ``ocr_runs`` / ``extraction_plans`` /
  ``extraction_needs`` / ``canonical_facts``）是**可变状态机**，刻意**不装**触发器：
  E4.2 的页级 checkpoint 与 E5 的计划/裁决要就地推进状态。它们需要保护的列
  （页内容列冻结、canonical 取代链冻结列）由 ORM 守卫负责。

**E4.1 不做任何存量回填**（回填归 E4.4：现在回填只会造出伪造坐标与伪造字段级置信度）。
本模块**不得** import ``settings_service``（零新开关；``MODE_KEYS`` 仍 10 个），
也**不得**触碰旧投影列（``extracted_fields`` / ``ocr_text`` / ``ocr_layout`` /
``ocr_confidence``）——由 ``tests/test_evidence_migration.py`` 的源码扫描强制。
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from ..models.evidence import (
    EVIDENCE_APPEND_ONLY_TABLES,
    EVIDENCE_IMMUTABLE_TABLES,
    EVIDENCE_TABLES,
    PAGE_MUTABLE_COLUMNS_ON_INGEST,
)

logger = logging.getLogger(__name__)

#: 证据维护逃生口（**事务级** ``SET LOCAL``；与规则生命周期族的 GUC 不同名）。
MAINTENANCE_SETTING = "app.evidence_maintenance"

#: 5 张追加型表 / 不可变族 / 10 张表：**单一来源是** ``models.evidence``（此处只取用，防漂移）。
#: ``APPEND_ONLY`` 是语义登记，``IMMUTABLE`` 是"装触发器"的清单，E4.1 两者同集合。

#: 不可变性触发器函数名（证据族**自己的**函数；规则生命周期族的 3 个函数不动）。
IMMUTABLE_GUARD_FUNCTION = "evidence_immutable_guard"

#: 5 个触发器：``(表名, 触发器名, 事件)``（安装顺序无关）。
TRIGGER_SPECS: tuple[tuple[str, str, str], ...] = tuple(
    (table, f"trg_{table}_immutable", "UPDATE OR DELETE")
    for table in EVIDENCE_IMMUTABLE_TABLES
)

#: 页**内容列冻结**触发器（Task E4.2 附加裁决）：``document_pages`` 是混合表——
#: 内容列一次落定即冻结，状态列（E4.2 的 checkpoint）可就地推进。ORM 守卫只在 ORM 路径生效，
#: Core / raw SQL 能绕过去（E4.1 审查实测）⇒ 这里补 DB 层兜底。
#: **``TRIGGER_SPECS`` 保持 5 不变**（E4.1 既有断言 ``len == 5`` 不得改），页冻结单独一组。
PAGE_FREEZE_TRIGGER_SPECS: tuple[tuple[str, str, str], ...] = (
    ("document_pages", "trg_document_pages_content_freeze", "UPDATE"),
)

#: 状态列（可变）由 ``PAGE_MUTABLE_COLUMNS_ON_INGEST`` **生成**（单一来源，防两处漂移）。
PAGE_FREEZE_STATUS_COLUMNS: tuple[str, ...] = tuple(PAGE_MUTABLE_COLUMNS_ON_INGEST)

#: 全部证据层触发器（装后自检覆盖 6 个 = 5 个不可变 + 1 个页冻结）。
ALL_TRIGGER_SPECS: tuple[tuple[str, str, str], ...] = (
    TRIGGER_SPECS + PAGE_FREEZE_TRIGGER_SPECS
)

#: ``documents`` 的兼容投影标记列（Q5）。``NOT NULL DEFAULT '{}'::jsonb`` ⇒
#: 旧 raw SQL 写入路径（省略该列）零影响。
EVIDENCE_DOCUMENT_COLUMNS: tuple[tuple[str, str], ...] = (
    (
        "evidence_projection",
        "ALTER TABLE documents ADD COLUMN IF NOT EXISTS evidence_projection "
        "JSONB NOT NULL DEFAULT '{}'::jsonb",
    ),
)

_MAINTENANCE_ON = f"current_setting('{MAINTENANCE_SETTING}', true) = 'on'"

_IMMUTABLE_GUARD_SQL = f"""
CREATE OR REPLACE FUNCTION {IMMUTABLE_GUARD_FUNCTION}() RETURNS trigger
LANGUAGE plpgsql AS $evidence_immutable$
DECLARE
    owning_document uuid;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        -- **唯一例外**（Q4/Q8 的硬要求"删 plan ⇒ 候选 need_id 置 NULL 但行存活"在
        -- DB 层的唯一可行形态）：``fact_candidates.need_id`` 的单列外键
        -- ``ON DELETE SET NULL`` 在父需求被删时发出的"仅清指针"更新。
        -- 条件极窄：只允许该表、只允许 need_id 变成 NULL、其余列逐字节不变
        -- （``to_jsonb(NEW) - 'need_id'`` 与 OLD 全等）⇒ 任何证据内容都改不动。
        IF TG_TABLE_NAME = 'fact_candidates' THEN
            -- 嵌套 IF：plpgsql 只在进入该分支后才求值 ``NEW.need_id``，
            -- 因此其它 4 张没有该列的表不会报 "record has no field"。
            IF NEW.need_id IS NULL
               AND (to_jsonb(NEW) - 'need_id') = (to_jsonb(OLD) - 'need_id') THEN
                RETURN NEW;
            END IF;
        END IF;
        RAISE EXCEPTION
            'evidence_immutable: %.% 行不允许修改（证据只能追加）',
            TG_TABLE_SCHEMA, TG_TABLE_NAME
            USING ERRCODE = '55000';
    END IF;

    IF {_MAINTENANCE_ON} THEN
        RETURN OLD;
    END IF;

    IF TG_TABLE_NAME IN ('document_revisions', 'fact_candidates') THEN
        IF NOT EXISTS (SELECT 1 FROM documents WHERE id = OLD.document_id) THEN
            RETURN OLD;
        END IF;
    ELSIF TG_TABLE_NAME IN ('evidence_spans', 'table_regions') THEN
        SELECT dr.document_id INTO owning_document
        FROM document_revisions AS dr WHERE dr.id = OLD.revision_id;
        IF owning_document IS NULL
           OR NOT EXISTS (SELECT 1 FROM documents WHERE id = owning_document) THEN
            RETURN OLD;
        END IF;
    ELSIF TG_TABLE_NAME = 'table_cells' THEN
        SELECT dr.document_id INTO owning_document
        FROM table_regions AS tr
        JOIN document_revisions AS dr ON dr.id = tr.revision_id
        WHERE tr.id = OLD.region_id;
        IF owning_document IS NULL
           OR NOT EXISTS (SELECT 1 FROM documents WHERE id = owning_document) THEN
            RETURN OLD;
        END IF;
    ELSE
        RETURN OLD;
    END IF;

    RAISE EXCEPTION
        'evidence_immutable: %.% 行不允许删除（证据只能追加；'
        '请与归属文档一起级联清理，或开启证据维护上下文）',
        TG_TABLE_SCHEMA, TG_TABLE_NAME
        USING ERRCODE = '55000';
END
$evidence_immutable$;
"""

PAGE_FREEZE_GUARD_FUNCTION = "document_page_content_guard"

_PAGE_FREEZE_GUARD_SQL = f"""
CREATE OR REPLACE FUNCTION {PAGE_FREEZE_GUARD_FUNCTION}() RETURNS trigger
LANGUAGE plpgsql AS $page_freeze$
BEGIN
    -- 状态列之外的任何列变化都拒绝：页的"当时长什么样"是不可变事实，
    -- 改内容必须新 DocumentRevision（与 ORM 守卫同判据，同一列清单由 Python 生成）。
    IF (to_jsonb(NEW) - ARRAY[{", ".join(repr(name) for name in PAGE_FREEZE_STATUS_COLUMNS)}]::text[])
       = (to_jsonb(OLD) - ARRAY[{", ".join(repr(name) for name in PAGE_FREEZE_STATUS_COLUMNS)}]::text[])
    THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION
        'evidence_immutable: document_pages 内容列冻结（只允许状态列 % 变化）',
        ARRAY[{", ".join(repr(name) for name in PAGE_FREEZE_STATUS_COLUMNS)}]::text[]
        USING ERRCODE = '55000';
END
$page_freeze$;
"""

TRIGGER_FUNCTION_SQL: tuple[tuple[str, str], ...] = (
    (IMMUTABLE_GUARD_FUNCTION, _IMMUTABLE_GUARD_SQL),
    (PAGE_FREEZE_GUARD_FUNCTION, _PAGE_FREEZE_GUARD_SQL),
)


# ============================================================================
# 加列 / 建表 / 触发器
# ============================================================================


def install_evidence_document_columns(conn: Connection) -> None:
    """幂等给 ``documents`` 加 1 列（``ADD COLUMN IF NOT EXISTS``）。"""

    for _name, ddl in EVIDENCE_DOCUMENT_COLUMNS:
        conn.execute(text(ddl))


def ensure_evidence_tables(engine: Engine | Connection) -> None:
    """幂等创建 10 张证据表（只建缺失的表，不触碰既有数据）。

    ``engine`` 也可以是 :class:`~sqlalchemy.engine.Connection`：结构快照测试需要在
    单个可回滚事务里对比"纯 create_all"与"迁移重建"两条路径。
    """

    from ..database import Base
    from ..models import evidence  # noqa: F401  确保 10 张表已注册到 metadata

    tables = [Base.metadata.tables[name] for name in EVIDENCE_TABLES]
    Base.metadata.create_all(bind=engine, tables=tables)


def evidence_trigger_installed(
    conn: Connection, table: str, name: str, schema: str | None = None
) -> bool:
    """指定 **schema 内**的表上是否已安装指定触发器（排除内部触发器）。"""

    resolved_schema = schema or conn.execute(
        text("SELECT current_schema()")
    ).scalar_one()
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


def evidence_column_installed(conn: Connection, name: str) -> bool:
    """``documents`` 上该列是否已存在（``information_schema`` 直查；用于装后自检）。"""

    return bool(
        conn.execute(
            text(
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'documents' "
                "AND column_name = :name"
            ),
            {"name": name},
        ).first()
    )


def install_evidence_triggers(conn: Connection) -> None:
    """幂等安装 2 个函数 + 6 个触发器（5 不可变 + 1 页冻结；``CREATE OR REPLACE`` + ``DROP``）。"""

    for _name, sql in TRIGGER_FUNCTION_SQL:
        conn.execute(text(sql))
    for table, trigger, events in ALL_TRIGGER_SPECS:
        function = (
            PAGE_FREEZE_GUARD_FUNCTION
            if trigger in {name for _t, name, _e in PAGE_FREEZE_TRIGGER_SPECS}
            else IMMUTABLE_GUARD_FUNCTION
        )
        conn.execute(text(f"DROP TRIGGER IF EXISTS {trigger} ON {table}"))
        conn.execute(
            text(
                f"CREATE TRIGGER {trigger} "
                f"BEFORE {events} ON {table} "
                f"FOR EACH ROW EXECUTE FUNCTION {function}()"
            )
        )


@contextmanager
def evidence_maintenance(conn: Connection) -> Iterator[Connection]:
    """在**当前事务**内开启证据维护上下文（``SET LOCAL``，事务结束即失效）。"""

    conn.execute(text(f"SET LOCAL {MAINTENANCE_SETTING} = 'on'"))
    try:
        yield conn
    finally:
        try:
            conn.execute(text(f"SET LOCAL {MAINTENANCE_SETTING} = 'off'"))
        except Exception:  # pragma: no cover - 事务已中止，设置随回滚失效
            logger.debug("证据维护上下文复位失败（事务已中止，SET LOCAL 随回滚失效）")


# ============================================================================
# 入口
# ============================================================================


def apply_evidence_v2_migration(engine: Engine) -> None:
    """入口：``documents`` 加列 + 10 张表 + 5 个触发器（可重复执行，失败即启动失败）。"""

    with engine.begin() as conn:
        install_evidence_document_columns(conn)
    ensure_evidence_tables(engine)
    with engine.begin() as conn:
        install_evidence_triggers(conn)
        missing_columns = [
            name
            for name, _ddl in EVIDENCE_DOCUMENT_COLUMNS
            if not evidence_column_installed(conn, name)
        ]
        missing_tables = [
            name
            for name in EVIDENCE_TABLES
            if not conn.execute(
                text("SELECT to_regclass(:name)"), {"name": name}
            ).scalar()
        ]
        missing_triggers = [
            trigger
            for table, trigger, _events in ALL_TRIGGER_SPECS
            if not evidence_trigger_installed(conn, table, trigger)
        ]
        if missing_columns or missing_tables or missing_triggers:
            # 缺列 = 兼容投影失去标记位；缺触发器 = 不可变性执法残缺。
            # 两者都不能静默：宁可启动失败。
            raise RuntimeError(
                "证据层迁移 v2 失败："
                f"缺列 {missing_columns}，缺表 {missing_tables}，"
                f"缺触发器 {missing_triggers}（应装 {len(ALL_TRIGGER_SPECS)} 个）"
            )
    logger.info(
        "证据层迁移 v2 完成：%d 列 + %d 张表 + %d 个触发器",
        len(EVIDENCE_DOCUMENT_COLUMNS),
        len(EVIDENCE_TABLES),
        len(ALL_TRIGGER_SPECS),
    )


__all__ = [
    "ALL_TRIGGER_SPECS",
    "EVIDENCE_APPEND_ONLY_TABLES",
    "EVIDENCE_DOCUMENT_COLUMNS",
    "EVIDENCE_IMMUTABLE_TABLES",
    "IMMUTABLE_GUARD_FUNCTION",
    "MAINTENANCE_SETTING",
    "PAGE_FREEZE_GUARD_FUNCTION",
    "PAGE_FREEZE_STATUS_COLUMNS",
    "PAGE_FREEZE_TRIGGER_SPECS",
    "TRIGGER_FUNCTION_SQL",
    "TRIGGER_SPECS",
    "apply_evidence_v2_migration",
    "ensure_evidence_tables",
    "evidence_column_installed",
    "evidence_maintenance",
    "evidence_trigger_installed",
    "install_evidence_document_columns",
    "install_evidence_triggers",
]
