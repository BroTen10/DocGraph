"""规则集检查项作用域表及历史归属回填。"""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)


def apply_rule_set_check_intents_v1_migration(engine: Engine) -> None:
    """幂等建表，并由规则集已有 ``check_categories`` 回填成员关系。"""

    from ..database import Base
    from ..models import rule_set_check_intent  # noqa: F401

    table = Base.metadata.tables["rule_set_check_intents"]
    Base.metadata.create_all(bind=engine, tables=[table])
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO rule_set_check_intents (
                    id, tenant_id, rule_set_id, check_intent_id, status, source
                )
                SELECT gen_random_uuid(), rs.tenant_id, rs.id, ci.id,
                       CASE
                           WHEN ci.status IN ('active', 'pending_review', 'rejected')
                           THEN ci.status ELSE 'pending_review'
                       END,
                       ci.source
                FROM rule_sets AS rs
                CROSS JOIN LATERAL jsonb_array_elements_text(rs.check_categories) AS category(name)
                JOIN check_intents AS ci
                  ON ci.tenant_id = rs.tenant_id AND ci.name = category.name
                ON CONFLICT (tenant_id, rule_set_id, check_intent_id) DO NOTHING
                """
            )
        )
    logger.info("规则集检查项作用域迁移 v1 完成")


__all__ = ["apply_rule_set_check_intents_v1_migration"]
