# -*- coding: utf-8 -*-
"""E8.2 增量 I1：legacy 别名种子回填（**数据回填，零 DDL**）。

把 ``backend/app/data/legacy_alias_seed.json``（``constants.py`` 两张遗留别名表的逐字副本）
写进本体注册表的既有 JSONB 列 ``document_types.aliases`` / ``document_types.field_aliases``：

- **不建表、不加列、不改任何既有列**（本模块全是 ORM 数据写入）；
- 写入只经唯一写入器 ``ontology_resolver.apply_alias_mutation``（``origin="legacy_seed"``），
  每次真实新增补 1 条 ``audit_logs(action="alias.mutation")`` 来源留痕；
- **幂等**：第二次运行 ``added == {}``（行内容逐字不变）；
- 注册表没有该规范名行时**不新建概念行**（建行是租户初始化的职责），只登记 ``skipped``。

调用点：``database.init_db()`` 启动期一次（``_migrate_canonical_types`` 之后）。
"""

from __future__ import annotations

import logging
from typing import Any, Callable

logger = logging.getLogger(__name__)

#: 本回填的数据来源（审计 metadata 与结果里的 origin）。
LEGACY_ALIAS_SEED_ORIGIN = "legacy_seed"


def apply_legacy_alias_seed_backfill(
    *,
    session_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """入口：全租户幂等回填一次（可重复执行；返回 ``backfill_legacy_alias_registry`` 的结果）。"""

    from ..database import SessionLocal
    from ..services.ontology_resolver import backfill_legacy_alias_registry

    factory = session_factory or SessionLocal
    with factory() as db:
        result = backfill_legacy_alias_registry(db)
        db.commit()
    if result["added"]:
        logger.info(
            "legacy 别名种子回填完成：租户 %d 个，真实新增 %d 批，审计 %d 条",
            len(result["tenants"]),
            len(result["added"]),
            len(result["audited"]),
        )
    else:
        logger.debug("legacy 别名种子回填：无新增（幂等）")
    return result
