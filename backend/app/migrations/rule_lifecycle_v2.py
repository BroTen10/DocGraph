# -*- coding: utf-8 -*-
"""规则生命周期 v2 迁移：11 张表的幂等建表 + 不可变性触发器（Task E1.1）。

D1 裁决：**不在 ``_run_migrations()`` 手写 12 张表的 DDL**。表结构的单一来源是
``models/rule_lifecycle.py`` 的 ``__table_args__``；本模块只做两件事：

1. ``Base.metadata.create_all(tables=[...12 张...])``（幂等，只建缺失的表）；
2. 安装 3 个 plpgsql 函数 + **9 个触发器**，作为 ORM 守卫之外的 **DB 层兜底**
   （绕过 ORM 的 raw SQL 也拦得住）。

触发器语义（计划 §4；INSERT 部分见下方"发布两步法"）：

- ``rule_revisions`` / ``rule_group_revisions`` / ``rule_group_revision_items`` /
  ``rule_compilation_stages`` / ``rule_execution_plans``（E3.1）：UPDATE 永不放行；
  DELETE 仅当①维护上下文 ``app.rule_lifecycle_maintenance = 'on'``
  ②父 ``rule_sets`` 行已不存在（级联清理中）。
- ``rule_set_versions``：**INSERT 只允许 ``status='draft'``**（其余状态只能由 UPDATE
  到达）；``draft/publishing`` 可改；``published/superseded`` 只允许
  ``status → superseded``，并用 ``IS NOT DISTINCT FROM`` 逐列比对冻结列；
  DELETE 允许 ``draft/failed``、维护上下文、父规则集已删。
- ``rule_set_version_items``：父版本 ``draft/publishing`` 时可插入/可改/可删；
  **父版本已发布时 INSERT 被拒**（"发布即冻结"不能靠"补插成员"绕过）；父版本行
  已不存在（级联清理）时放行 DELETE。

**发布两步法（不可协商的契约）**：``uq_rule_set_versions_published`` 是部分唯一索引，
PG 无法对部分索引做 DEFERRABLE，因此同一事务里"旧版本置 superseded"与"新版本置
published"必须在**两次 flush** 中完成（E1.2 实现发布时照此书写）::

    old.status = "superseded"; old.superseded_at = now(); session.flush()   # 第一步
    new.status = "published";  new.published_at = now(); session.commit()   # 第二步

单次 flush 写完两行会因 UPDATE 执行顺序不确定而撞唯一索引（见
``test_publish_requires_supersede_then_publish_two_step``）。

逃生口是**事务级**的（``SET LOCAL``），只影响当前事务（D13：E1.4 回滚必须显式开启）。
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine

from ..models.rule_lifecycle import (
    RULE_LIFECYCLE_TABLES as _RULE_LIFECYCLE_TABLES,
    VERSION_MUTABLE_COLUMNS_ON_SUPERSEDE,
    RuleSetVersion,
)

logger = logging.getLogger(__name__)

#: 12 张生命周期表（结构单一来源在 models.rule_lifecycle）。
RULE_LIFECYCLE_TABLES: tuple[str, ...] = _RULE_LIFECYCLE_TABLES

MAINTENANCE_SETTING = "app.rule_lifecycle_maintenance"

#: 3 个触发器函数名。
IMMUTABLE_GUARD_FUNCTION = "rule_lifecycle_immutable_guard"
VERSION_GUARD_FUNCTION = "rule_lifecycle_version_guard"
VERSION_ITEM_GUARD_FUNCTION = "rule_lifecycle_version_item_guard"

#: 9 个触发器：``(表名, 触发器名, 函数名, 事件)``（安装顺序无关）。
TRIGGER_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ("rule_revisions", "trg_rule_revisions_immutable", IMMUTABLE_GUARD_FUNCTION, "UPDATE OR DELETE"),
    (
        "rule_group_revisions",
        "trg_rule_group_revisions_immutable",
        IMMUTABLE_GUARD_FUNCTION,
        "UPDATE OR DELETE",
    ),
    (
        "rule_group_revision_items",
        "trg_rule_group_revision_items_immutable",
        IMMUTABLE_GUARD_FUNCTION,
        "UPDATE OR DELETE",
    ),
    # "发布即冻结"必须连 INSERT 一起管：否则已发布版本仍可被"补插成员"
    ("rule_set_versions", "trg_rule_set_versions_insert_guard", VERSION_GUARD_FUNCTION, "INSERT"),
    ("rule_set_versions", "trg_rule_set_versions_guard", VERSION_GUARD_FUNCTION, "UPDATE OR DELETE"),
    (
        "rule_set_version_items",
        "trg_rule_set_version_items_insert_guard",
        VERSION_ITEM_GUARD_FUNCTION,
        "INSERT",
    ),
    (
        "rule_set_version_items",
        "trg_rule_set_version_items_guard",
        VERSION_ITEM_GUARD_FUNCTION,
        "UPDATE OR DELETE",
    ),
    # E2.3（Q1）：阶段记录复用同一个不可变触发器函数（**不新增函数**，触发器 7 → 8）
    (
        "rule_compilation_stages",
        "trg_rule_compilation_stages_immutable",
        IMMUTABLE_GUARD_FUNCTION,
        "UPDATE OR DELETE",
    ),
    # E3.1（Q2）：执行计划行复用同一个不可变触发器函数（**不新增函数**，触发器 8 → 9）。
    # 表由 ``create_all`` 建（模型 ``models/execution_plan``），本迁移只装触发器；
    # ``apply_rule_lifecycle_v2_migration`` 在 ``init_db`` 里位于 create_all 之后，
    # 因此建表先于装触发器。
    (
        "rule_execution_plans",
        "trg_rule_execution_plans_immutable",
        IMMUTABLE_GUARD_FUNCTION,
        "UPDATE OR DELETE",
    ),
)

#: 发布后冻结的列 = ``rule_set_versions`` 全部列去掉允许变化的 4 列。
#: 其中 11 个语义列是计划 §4 明确点名的冻结集；身份/审计列（id/tenant_id/rule_set_id/
#: created_by/created_at）同样不得变化——"已发布后只允许 status → superseded + 3 列"。
VERSION_FROZEN_COLUMN_CHECKS: tuple[str, ...] = tuple(
    column.name
    for column in RuleSetVersion.__table__.columns
    if column.name not in set(VERSION_MUTABLE_COLUMNS_ON_SUPERSEDE)
)

_MAINTENANCE_ON = f"current_setting('{MAINTENANCE_SETTING}', true) = 'on'"

_IMMUTABLE_GUARD_SQL = f"""
CREATE OR REPLACE FUNCTION {IMMUTABLE_GUARD_FUNCTION}() RETURNS trigger
LANGUAGE plpgsql AS $rule_lifecycle_immutable$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF {_MAINTENANCE_ON} THEN
            RETURN OLD;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM rule_sets WHERE id = OLD.rule_set_id) THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION
            'rule_lifecycle_immutable: %.% 行不允许删除（规则修订只能新增）',
            TG_TABLE_SCHEMA, TG_TABLE_NAME
            USING ERRCODE = '55000';
    END IF;

    RAISE EXCEPTION
        'rule_lifecycle_immutable: %.% 行不允许修改（规则修订只能新增）',
        TG_TABLE_SCHEMA, TG_TABLE_NAME
        USING ERRCODE = '55000';
END
$rule_lifecycle_immutable$;
"""

_VERSION_FROZEN_PREDICATE = "\n           AND ".join(
    f"NEW.{column} IS NOT DISTINCT FROM OLD.{column}"
    for column in VERSION_FROZEN_COLUMN_CHECKS
)

_VERSION_GUARD_SQL = f"""
CREATE OR REPLACE FUNCTION {VERSION_GUARD_FUNCTION}() RETURNS trigger
LANGUAGE plpgsql AS $rule_lifecycle_version$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF {_MAINTENANCE_ON} THEN
            RETURN NEW;
        END IF;
        IF NEW.status = 'draft' THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION
            'rule_lifecycle_immutable: rule_set_versions 只能以 draft 状态创建'
            '（% 只能由 UPDATE 到达；存量回填请显式开启维护上下文）',
            NEW.status
            USING ERRCODE = '55000';
    END IF;

    IF TG_OP = 'DELETE' THEN
        IF {_MAINTENANCE_ON} THEN
            RETURN OLD;
        END IF;
        IF NOT EXISTS (SELECT 1 FROM rule_sets WHERE id = OLD.rule_set_id) THEN
            RETURN OLD;
        END IF;
        IF OLD.status IN ('draft', 'failed') THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION
            'rule_lifecycle_immutable: rule_set_versions 状态 % 不允许删除'
            '（仅 draft/failed；已发布版本回滚须显式开启维护上下文）',
            OLD.status
            USING ERRCODE = '55000';
    END IF;

    IF {_MAINTENANCE_ON} THEN
        RETURN NEW;
    END IF;
    IF OLD.status IN ('draft', 'publishing') THEN
        RETURN NEW;
    END IF;
    IF OLD.status IN ('published', 'superseded')
       AND NEW.status = 'superseded'
       AND {_VERSION_FROZEN_PREDICATE} THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION
        'rule_lifecycle_immutable: rule_set_versions 已发布（%）后只允许'
        ' status → superseded 且冻结列不得变化',
        OLD.status
        USING ERRCODE = '55000';
END
$rule_lifecycle_version$;
"""

_VERSION_ITEM_GUARD_SQL = f"""
CREATE OR REPLACE FUNCTION {VERSION_ITEM_GUARD_FUNCTION}() RETURNS trigger
LANGUAGE plpgsql AS $rule_lifecycle_version_item$
DECLARE
    parent_status text;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF {_MAINTENANCE_ON} THEN
            RETURN NEW;
        END IF;
        SELECT status INTO parent_status
        FROM rule_set_versions WHERE id = NEW.rule_set_version_id;
        IF NOT FOUND THEN
            RETURN NEW;  -- 父行不存在：交给延迟外键报错
        END IF;
        IF parent_status IN ('draft', 'publishing') THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION
            'rule_lifecycle_immutable: rule_set_version_items 所属版本已发布（%），'
            '不允许追加成员',
            parent_status
            USING ERRCODE = '55000';
    END IF;

    IF TG_OP = 'DELETE' THEN
        IF {_MAINTENANCE_ON} THEN
            RETURN OLD;
        END IF;
        SELECT status INTO parent_status
        FROM rule_set_versions WHERE id = OLD.rule_set_version_id;
        IF NOT FOUND THEN
            RETURN OLD;
        END IF;
        IF parent_status IN ('draft', 'publishing') THEN
            RETURN OLD;
        END IF;
        RAISE EXCEPTION
            'rule_lifecycle_immutable: rule_set_version_items 所属版本已发布（%），'
            '成员不允许删除',
            parent_status
            USING ERRCODE = '55000';
    END IF;

    IF {_MAINTENANCE_ON} THEN
        RETURN NEW;
    END IF;
    SELECT status INTO parent_status
    FROM rule_set_versions WHERE id = NEW.rule_set_version_id;
    IF NOT FOUND THEN
        RETURN NEW;
    END IF;
    IF parent_status IN ('draft', 'publishing') THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION
        'rule_lifecycle_immutable: rule_set_version_items 所属版本已发布（%），'
        '成员不允许修改',
        parent_status
        USING ERRCODE = '55000';
END
$rule_lifecycle_version_item$;
"""

TRIGGER_FUNCTION_SQL: tuple[tuple[str, str], ...] = (
    (IMMUTABLE_GUARD_FUNCTION, _IMMUTABLE_GUARD_SQL),
    (VERSION_GUARD_FUNCTION, _VERSION_GUARD_SQL),
    (VERSION_ITEM_GUARD_FUNCTION, _VERSION_ITEM_GUARD_SQL),
)


# ============================================================================
# 建表
# ============================================================================


def ensure_rule_lifecycle_tables(engine: Engine | Connection) -> None:
    """幂等创建 12 张生命周期表（只建缺失的表，不触碰既有数据）。

    ``engine`` 也可以是 :class:`~sqlalchemy.engine.Connection`：结构快照测试需要在
    单个可回滚事务里对比"纯 create_all"与"迁移重建"两条路径。
    """

    from ..database import Base
    from ..models import rule_lifecycle  # noqa: F401  确保 12 张表已注册到 metadata

    tables = [Base.metadata.tables[name] for name in RULE_LIFECYCLE_TABLES]
    Base.metadata.create_all(bind=engine, tables=tables)


# ============================================================================
# 触发器
# ============================================================================


def rule_lifecycle_trigger_installed(
    conn: Connection, table: str, name: str, schema: str | None = None
) -> bool:
    """指定 **schema 内**的表上是否已安装指定触发器（排除内部触发器）。

    ``schema`` 省略时用 ``current_schema()``：只按 ``relname`` 匹配会在多 schema
    同名表时误判。
    """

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


def install_rule_lifecycle_triggers(conn: Connection) -> None:
    """幂等安装 3 个函数 + 9 个触发器（``CREATE OR REPLACE`` + ``DROP TRIGGER IF EXISTS``）。"""

    for _, sql in TRIGGER_FUNCTION_SQL:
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


# ============================================================================
# 维护上下文（事务级逃生口）
# ============================================================================


@contextmanager
def rule_lifecycle_maintenance(conn: Connection) -> Iterator[Connection]:
    """在**当前事务**内开启维护上下文（``SET LOCAL``，事务结束即失效）。

    退出时的复位是 best-effort：若事务已因违规操作被触发器中止，``SET LOCAL``
    会随事务回滚一起失效，无需（也无法）再复位。
    """

    conn.execute(text(f"SET LOCAL {MAINTENANCE_SETTING} = 'on'"))
    try:
        yield conn
    finally:
        try:
            conn.execute(text(f"SET LOCAL {MAINTENANCE_SETTING} = 'off'"))
        except Exception:  # pragma: no cover - 事务已中止，设置随回滚失效
            logger.debug("维护上下文复位失败（事务已中止，SET LOCAL 随回滚失效）")


# ============================================================================
# 入口
# ============================================================================


def apply_rule_lifecycle_v2_migration(engine: Engine) -> None:
    """入口：确保 12 张表存在 + 安装不可变性触发器（可重复执行）。

    触发器覆盖的表 = 12 张生命周期表 ∪ ``TRIGGER_SPECS`` 里登记的其它不可变表
    （E3.1 的 ``rule_execution_plans`` 由 ``create_all`` 建，装触发器时已存在）。
    """

    ensure_rule_lifecycle_tables(engine)
    with engine.begin() as conn:
        install_rule_lifecycle_triggers(conn)
        missing = [
            trigger
            for table, trigger, _, _ in TRIGGER_SPECS
            if not rule_lifecycle_trigger_installed(conn, table, trigger)
        ]
        if missing:
            # 触发器缺失 = 不可变性执法残缺，必须让启动失败而不是只留一行日志
            raise RuntimeError(
                f"规则生命周期迁移 v2 失败：触发器未安装 {missing}（应装 "
                f"{len(TRIGGER_SPECS)} 个）"
            )
    logger.info(
        "规则生命周期迁移 v2 完成：%d 张表 + %d 个触发器",
        len(RULE_LIFECYCLE_TABLES),
        len(TRIGGER_SPECS),
    )
