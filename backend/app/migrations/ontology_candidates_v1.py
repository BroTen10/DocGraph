# -*- coding: utf-8 -*-
"""本体候选表迁移 v1（Task E2.6，Q2 裁决）。

**幂等只增**：与 ``rule_lifecycle_v2`` 同一模式——表结构的单一来源是
``models/ontology_candidate.py`` 的 ``__table_args__``，本模块只做一次
``Base.metadata.create_all(tables=[OntologyCandidate.__table__])``：

- **不写 DDL 字符串**（列定义散落两处必然漂移）；
- **不建触发器**：本表是可变状态机行，刻意不进 ``RULE_LIFECYCLE_TABLES``；
- **不动既有三张注册表的任何列**（``document_types`` / ``check_intents`` /
  ``field_bindings`` 零 DDL）。
"""

from __future__ import annotations

import logging

from sqlalchemy.engine import Connection, Engine

logger = logging.getLogger(__name__)

#: 本迁移创建的表（单一来源在模型）。
ONTOLOGY_CANDIDATE_TABLES: tuple[str, ...] = ("ontology_candidates",)


def ensure_ontology_candidate_tables(engine: Engine | Connection) -> None:
    """幂等创建 ``ontology_candidates``（只建缺失的表，不触碰既有数据）。

    ``engine`` 也可以是 :class:`~sqlalchemy.engine.Connection`：结构快照测试需要在单个
    可回滚事务里对比"纯 ``create_all``"与"迁移重建"两条路径。
    """

    from ..database import Base
    from ..models import ontology_candidate  # noqa: F401  确保表已注册到 metadata

    tables = [Base.metadata.tables[name] for name in ONTOLOGY_CANDIDATE_TABLES]
    Base.metadata.create_all(bind=engine, tables=tables)


def apply_ontology_candidates_v1_migration(engine: Engine) -> None:
    """入口：确保 ``ontology_candidates`` 存在（可重复执行）。"""

    ensure_ontology_candidate_tables(engine)
    logger.info("本体候选迁移 v1 完成：%s", ", ".join(ONTOLOGY_CANDIDATE_TABLES))
