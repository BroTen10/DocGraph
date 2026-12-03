"""Postgres 数据库连接与 SQLAlchemy 会话管理。"""

import json
import logging
import uuid
from collections.abc import Generator

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from .config import settings

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    """所有 ORM 模型的基类。"""


from .tenant_scope import TenantAwareSession  # noqa: E402

engine = create_engine(
    settings.sqlalchemy_url,
    pool_pre_ping=True,
    pool_size=5,
    max_overflow=10,
    echo=False,
)

SessionLocal = sessionmaker(
    bind=engine,
    class_=TenantAwareSession,
    autoflush=False,
    expire_on_commit=False,
)

# 导入即注册 SQLAlchemy 租户过滤/写入保护事件；必须在任何业务查询前完成。
from . import tenant_scope as _tenant_scope  # noqa: E402,F401
from .tenant_scope import bind_tenant, tenant_get, tenant_select  # noqa: E402,F401

# 导入即注册规则生命周期不可变守卫（Task E1.1）。必须在 Base/engine/SessionLocal
# 定义**之后**导入：守卫模块会 import models，而 models 依赖 database.Base。
from .models import rule_lifecycle_guards as _rule_lifecycle_guards  # noqa: E402,F401
# 导入即注册修正知识族守卫（Task E7.2 / Q8①：事件不可变 + 状态机 + 成员身份 + 思维链）。
from .models import correction_knowledge_guards as _correction_knowledge_guards  # noqa: E402,F401


def get_db() -> Generator[Session, None, None]:
    """FastAPI 依赖：每请求一个数据库会话。"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """初始化数据库表结构（开发期使用；生产建议用 alembic 迁移）。

    默认行为（settings.db_reset_on_startup=False）：
        仅执行幂等的 create_all，只创建缺失的表，不触碰已有数据。
        重启不再丢失合同/规则/审查结果。

    重置行为（settings.db_reset_on_startup=True）：
        先 DROP SCHEMA public CASCADE 再 CREATE SCHEMA public 重建 Postgres，
        并同步清空 Neo4j 的所有规则图谱，避免 PG 与 Neo4j 失联产生孤儿图谱。
        仅在 schema 破坏性变更或需要干净环境时临时开启。
    """
    # 导入所有模型以触发注册
    from .models import (
        audit_log,      # noqa: F401
        auth_session,   # noqa: F401
        check_intent,   # noqa: F401
        contract,       # noqa: F401
        correction_knowledge,  # noqa: F401  (E7.1：修正事件 3 张表)
        document,       # noqa: F401
        document_type,  # noqa: F401
        identity,       # noqa: F401
        llm_correction,  # noqa: F401
        ocr_task,       # noqa: F401
        ontology_candidate,  # noqa: F401
        refactor_metric_event,  # noqa: F401
        review_result,  # noqa: F401
        review_task,    # noqa: F401
        rule,           # noqa: F401
        rule_import_run,  # noqa: F401
        rule_lifecycle,  # noqa: F401
        rule_parse_skill,  # noqa: F401
        rule_set,       # noqa: F401
        rule_snapshot,  # noqa: F401
        system_setting, # noqa: F401
        graph_projection,  # noqa: F401  (E3.2：第 15 张表，台账)
        evidence,       # noqa: F401  (E4.1：无损证据层 10 张表 + ORM 守卫注册)
    )

    if settings.db_reset_on_startup:
        # 安全闸门：DROP SCHEMA 是不可逆的。历史上发生过"独立脚本只导出 PG_PASSWORD、
        # DATABASE_URL 回落到 backend/.env 的 PG_DB（本地开发库）→ 重建 schema 抹掉开发数据"的事故
        # （见 tests/db_safety.py）。这里做最后一道拦截：库名不以 _test 结尾时**拒绝重置**。
        _reset_database_name = engine.url.database or ""
        if not str(_reset_database_name).endswith("_test"):
            raise RuntimeError(
                "DB_RESET_ON_STARTUP=True 只允许作用于名称以 _test 结尾的数据库；"
                f"当前数据库为 {_reset_database_name!r}。请改用独立测试库，或关闭该开关。"
            )
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE;"))
            conn.execute(text("CREATE SCHEMA public;"))
        logger.warning("DB_RESET_ON_STARTUP=True：已重建 public schema（DROP + CREATE）")
        try:
            from .neo4j_client import get_neo4j_client
            remaining = get_neo4j_client().clear_all_rule_graphs()
            logger.warning("已同步清空 Neo4j 规则图谱（剩余节点=%s）", remaining)
        except Exception:
            logger.exception("清空 Neo4j 规则图谱失败（PG 已重置，图谱可能残留孤儿数据）")

    Base.metadata.create_all(bind=engine)
    logger.info("Postgres 表已就绪（create_all 幂等）")

    # 增量迁移：新增列与表（create_all 不处理已有表的列变更）
    _run_migrations(engine)
    from .migrations.security_v1 import apply_security_v1_migration

    default_tenant = apply_security_v1_migration(engine)
    # 规则生命周期 v2（Task E1.1）：11 张表幂等 create_all + 不可变性触发器
    from .migrations.rule_lifecycle_v2 import apply_rule_lifecycle_v2_migration

    apply_rule_lifecycle_v2_migration(engine)
    # 本体候选（Task E2.6，Q2）：单表幂等 create_all，不动既有注册表任何列
    from .migrations.ontology_candidates_v1 import apply_ontology_candidates_v1_migration

    apply_ontology_candidates_v1_migration(engine)
    # 检查项本体保持租户级；确认/启用状态按规则集隔离，并回填历史 check_categories。
    from .migrations.rule_set_check_intents_v1 import (
        apply_rule_set_check_intents_v1_migration,
    )

    apply_rule_set_check_intents_v1_migration(engine)
    # 发布路径索引（Task E2.7 / C3）：2 个幂等只增索引，rules 表零列变更
    from .migrations.rule_publish_v1 import apply_rule_publish_v1_migration

    apply_rule_publish_v1_migration(engine)
    # 执行计划路径索引（Task E3.1 / C1）：4 个幂等只增索引，表由上面的 create_all 建
    from .migrations.rule_execution_plan_v1 import apply_rule_execution_plan_v1_migration

    apply_rule_execution_plan_v1_migration(engine)
    # 图谱投影台账索引（Task E3.2 / C1）：3 个幂等只增索引，表由上面的 create_all 建
    from .migrations.rule_graph_projection_v1 import (
        apply_rule_graph_projection_v1_migration,
    )

    apply_rule_graph_projection_v1_migration(engine)
    # 审查任务版本固定列（Task E3.3 / C1）：4 列 + 3 索引 + 2 复合外键 + legacy 回填，全幂等
    from .migrations.review_version_pin_v1 import (
        apply_review_version_pin_v1_migration,
    )

    apply_review_version_pin_v1_migration(engine)
    # 双图对比报告索引（Task E3.4 / C1）：3 个幂等只增索引，表由上面的 create_all 建
    from .migrations.graph_projection_comparison_v1 import (
        apply_graph_projection_comparison_v1_migration,
    )

    apply_graph_projection_comparison_v1_migration(engine)
    # 无损证据层 v2（Task E4.1 / C2，Q5 / Q8）：documents 加 1 列（兼容投影标记）
    # + 10 张证据表幂等 create_all + 5 个不可变性触发器；**零存量回填**（归 E4.4）。
    from .migrations.evidence_v2 import apply_evidence_v2_migration

    apply_evidence_v2_migration(engine)
    # 修正知识层 v2（Task E7.1 / C1，Q3c）：3 张表幂等 create_all + 1 个不可变性触发器；
    # **零存量迁移**（旧 llm_corrections 零 DDL，且旧数据不得被搬成 active knowledge，Q7②）。
    from .migrations.correction_knowledge_v2 import (
        apply_correction_knowledge_v2_migration,
    )

    apply_correction_knowledge_v2_migration(engine)
    # 规则流水号回填与存量提示清洗
    _migrate_rule_numbering()
    # 方案 A：存量已确认规则的缺陷标记为"已处理"（确认即认可）
    _migrate_defect_resolution()
    # 种子数据：内置默认 Skill + 文档类型
    _seed_builtin_skill()
    _seed_doc_types(default_tenant)
    _seed_check_intents(default_tenant)
    # 批次 11：规范名/别名单源 + 存量清洗（幂等）
    _migrate_canonical_types(default_tenant)
    # E8.2 增量 I1：legacy 别名种子 → 注册表（幂等数据回填，零 DDL；走唯一写入器 + 来源审计）
    from .migrations.legacy_alias_seed_backfill import apply_legacy_alias_seed_backfill

    apply_legacy_alias_seed_backfill()


def _run_migrations(engine) -> None:
    """执行增量 DDL 迁移。适用于在已有表上加列等操作。"""
    migrations = [
        "ALTER TABLE tenant_registration_requests ADD COLUMN IF NOT EXISTS review_note TEXT;",
        "ALTER TABLE rules ADD COLUMN IF NOT EXISTS defects JSONB NOT NULL DEFAULT '[]'::jsonb;",
        "ALTER TABLE rules ADD COLUMN IF NOT EXISTS structure JSONB;",
        # 批次 10：规则自描述（doc_type/check_category 降级为可选派生标签 + scope/intents/provenance）
        "ALTER TABLE rules ALTER COLUMN doc_type DROP NOT NULL;",
        "ALTER TABLE rules ALTER COLUMN check_category DROP NOT NULL;",
        "ALTER TABLE rules ADD COLUMN IF NOT EXISTS scope JSONB;",
        "ALTER TABLE rules ADD COLUMN IF NOT EXISTS intents JSONB NOT NULL DEFAULT '[]'::jsonb;",
        "ALTER TABLE rules ADD COLUMN IF NOT EXISTS provenance JSONB;",
        # 批次 9：结果闭环（问题状态机 + 严重度 + 偏离度 + 图谱实体关联）
        "ALTER TABLE review_results ADD COLUMN IF NOT EXISTS status VARCHAR(16) NOT NULL DEFAULT 'open';",
        "ALTER TABLE review_results ADD COLUMN IF NOT EXISTS status_history JSONB NOT NULL DEFAULT '[]'::jsonb;",
        "ALTER TABLE review_results ADD COLUMN IF NOT EXISTS severity VARCHAR(16);",
        "ALTER TABLE review_results ADD COLUMN IF NOT EXISTS deviation JSONB;",
        "ALTER TABLE review_results ADD COLUMN IF NOT EXISTS graph_source VARCHAR(255);",
        "ALTER TABLE review_results ADD COLUMN IF NOT EXISTS graph_target VARCHAR(255);",
        # 批次 10 Phase C：双引擎审查——结果来源（graph/llm/legacy）与置信度
        "ALTER TABLE review_results ADD COLUMN IF NOT EXISTS source VARCHAR(16);",
        "ALTER TABLE review_results ADD COLUMN IF NOT EXISTS confidence FLOAT;",
        # 规则集级开关：禁用内置默认 Skill 领域知识（仅保留系统解析契约）
        "ALTER TABLE rule_sets ADD COLUMN IF NOT EXISTS use_default_skill BOOLEAN NOT NULL DEFAULT TRUE;",
        # 场景化解析：场景知识包（scenario=NULL 为通用契约；非 NULL 为该场景专属）
        "ALTER TABLE rule_parse_skills ADD COLUMN IF NOT EXISTS scenario VARCHAR(64);",
        "CREATE INDEX IF NOT EXISTS ix_rule_parse_skills_scenario ON rule_parse_skills (scenario);",
        # 规则集默认业务场景（NULL = 未声明，导入时回落兼容默认场景）
        "ALTER TABLE rule_sets ADD COLUMN IF NOT EXISTS scenario VARCHAR(64);",
        # 存量 pass 结果回填为 closed（无需跟进）
        "UPDATE review_results SET status = 'closed' WHERE result = 'pass' AND status = 'open';",
        # 批次 11：文档类型显式别名（写时归一）
        "ALTER TABLE document_types ADD COLUMN IF NOT EXISTS aliases JSONB NOT NULL DEFAULT '[]'::jsonb;",
        # 判定架构 P2：字段绑定沉淀（规则侧字段名 ↔ 单据侧字段名的历史绑定，供本体自校准）
        """
        CREATE TABLE IF NOT EXISTS field_bindings (
            id UUID PRIMARY KEY,
            tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
            doc_type VARCHAR(64) NOT NULL,
            rule_field VARCHAR(128) NOT NULL,
            doc_key VARCHAR(128) NOT NULL,
            kind VARCHAR(24) NOT NULL DEFAULT 'alias',
            evidence_count INTEGER NOT NULL DEFAULT 1,
            status VARCHAR(16) NOT NULL DEFAULT 'observed',
            sample_doc VARCHAR(512),
            sample_value TEXT,
            rule_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
            promoted_at TIMESTAMP WITHOUT TIME ZONE,
            first_seen TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now(),
            last_seen TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now()
        );
        """,
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_field_bindings_key ON field_bindings (tenant_id, doc_type, rule_field, doc_key, kind);",
        "CREATE INDEX IF NOT EXISTS ix_field_bindings_doc_type ON field_bindings (doc_type);",
        "CREATE INDEX IF NOT EXISTS ix_field_bindings_status ON field_bindings (status);",
        "CREATE INDEX IF NOT EXISTS ix_field_bindings_tenant_id ON field_bindings (tenant_id);",
        # 检查项注册表：规则级场景标签
        "CREATE INDEX IF NOT EXISTS ix_check_intents_status ON check_intents (status);",
        "ALTER TABLE rules ADD COLUMN IF NOT EXISTS scenario VARCHAR(64);",
        "CREATE INDEX IF NOT EXISTS ix_rules_scenario ON rules (scenario);",
        "ALTER TABLE document_types ADD COLUMN IF NOT EXISTS field_aliases JSONB NOT NULL DEFAULT '{}'::jsonb;",
        # 一期 OCR 增强点：类型专属抽取指令 + 备注类补充字段清单
        "ALTER TABLE document_types ADD COLUMN IF NOT EXISTS ocr_extract_instructions TEXT;",
        "ALTER TABLE document_types ADD COLUMN IF NOT EXISTS ocr_extra_fields JSONB NOT NULL DEFAULT '[]'::jsonb;",
        # 一期 OCR 生效快照：记录本次识别实际使用的增强点与提示词口径
        "ALTER TABLE ocr_tasks ADD COLUMN IF NOT EXISTS applied_config JSONB NOT NULL DEFAULT '{}'::jsonb;",
        # OCR 文本行坐标：扫描 PDF/图片在原件上的高亮定位
        "ALTER TABLE documents ADD COLUMN IF NOT EXISTS ocr_layout JSONB NOT NULL DEFAULT '{}'::jsonb;",
        # 规则流水号：规则集内单调递增，对外展示为 R0001/R0002
        "ALTER TABLE rules ADD COLUMN IF NOT EXISTS rule_no INTEGER;",
        "ALTER TABLE rule_sets ADD COLUMN IF NOT EXISTS next_rule_no INTEGER NOT NULL DEFAULT 1;",
        """
        WITH numbered AS (
            SELECT id,
                   ROW_NUMBER() OVER (
                       PARTITION BY rule_set_id
                       ORDER BY created_at, id
                   ) AS rn
            FROM rules
            WHERE rule_no IS NULL OR rule_no <= 0
        )
        UPDATE rules AS r
        SET rule_no = numbered.rn
        FROM numbered
        WHERE r.id = numbered.id;
        """,
        "ALTER TABLE rules ALTER COLUMN rule_no SET NOT NULL;",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_rules_rule_set_rule_no ON rules (rule_set_id, rule_no);",
        """
        UPDATE rule_sets AS rs
        SET next_rule_no = GREATEST(
            COALESCE(rs.next_rule_no, 1),
            COALESCE((
                SELECT MAX(r.rule_no) + 1
                FROM rules AS r
                WHERE r.rule_set_id = rs.id
            ), 1)
        );
        """,
        # ===== Task E0.1：重构指标与相关 ID =====
        # 1) 追加型指标事件表：只存计数 / ID / 原因码（无任何正文列）
        """
        CREATE TABLE IF NOT EXISTS refactor_metric_events (
            id UUID PRIMARY KEY,
            tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE RESTRICT,
            correlation_id VARCHAR(64),
            pipeline_version VARCHAR(32) NOT NULL DEFAULT 'legacy-v1',
            stage VARCHAR(24) NOT NULL,
            event_type VARCHAR(48) NOT NULL,
            reason_code VARCHAR(48),
            counts JSONB NOT NULL DEFAULT '{}'::jsonb,
            refs JSONB NOT NULL DEFAULT '{}'::jsonb,
            dedup_key VARCHAR(160),
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT now(),
            CONSTRAINT uq_refactor_metric_events_id_tenant UNIQUE (id, tenant_id)
        );
        """,
        "CREATE INDEX IF NOT EXISTS ix_refactor_metric_events_tenant_id ON refactor_metric_events (tenant_id);",
        "CREATE INDEX IF NOT EXISTS ix_refactor_metric_events_correlation_id ON refactor_metric_events (correlation_id);",
        "CREATE INDEX IF NOT EXISTS ix_refactor_metric_events_stage ON refactor_metric_events (stage);",
        "CREATE INDEX IF NOT EXISTS ix_refactor_metric_events_event_type ON refactor_metric_events (event_type);",
        "CREATE INDEX IF NOT EXISTS ix_refactor_metric_events_created_at ON refactor_metric_events (created_at);",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_refactor_metric_events_dedup ON refactor_metric_events (tenant_id, dedup_key) WHERE dedup_key IS NOT NULL;",
        # 2) 任务链路三列：相关 ID、流水线版本、启动时的开关快照
        #    （均带 server_default：旧写入路径省略新列也能插入）
        "ALTER TABLE rule_import_runs ADD COLUMN IF NOT EXISTS correlation_id VARCHAR(64);",
        "ALTER TABLE rule_import_runs ADD COLUMN IF NOT EXISTS pipeline_version VARCHAR(32) NOT NULL DEFAULT 'legacy-v1';",
        "ALTER TABLE rule_import_runs ADD COLUMN IF NOT EXISTS feature_flags_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb;",
        "ALTER TABLE ocr_tasks ADD COLUMN IF NOT EXISTS correlation_id VARCHAR(64);",
        "ALTER TABLE ocr_tasks ADD COLUMN IF NOT EXISTS pipeline_version VARCHAR(32) NOT NULL DEFAULT 'legacy-v1';",
        "ALTER TABLE ocr_tasks ADD COLUMN IF NOT EXISTS feature_flags_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb;",
        "ALTER TABLE review_tasks ADD COLUMN IF NOT EXISTS correlation_id VARCHAR(64);",
        "ALTER TABLE review_tasks ADD COLUMN IF NOT EXISTS pipeline_version VARCHAR(32) NOT NULL DEFAULT 'legacy-v1';",
        "ALTER TABLE review_tasks ADD COLUMN IF NOT EXISTS feature_flags_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb;",
        "CREATE INDEX IF NOT EXISTS ix_rule_import_runs_correlation_id ON rule_import_runs (correlation_id);",
        "CREATE INDEX IF NOT EXISTS ix_ocr_tasks_correlation_id ON ocr_tasks (correlation_id);",
        "CREATE INDEX IF NOT EXISTS ix_review_tasks_correlation_id ON review_tasks (correlation_id);",
    ]
    with engine.begin() as conn:
        for sql in migrations:
            conn.execute(text(sql))
    logger.info("增量迁移完成: %d 条", len(migrations))


def _migrate_rule_numbering() -> None:
    """回填规则流水号相关提示，修复历史"规则0/规则1"式歧义。

    - 为存量缺陷补充所属规则流水号；
    - 为冲突缺陷补充关联规则流水号；
    - 将描述中的数组下标改写为可定位的规则流水号。
    """
    import re

    with SessionLocal() as db:
        rules = list(db.execute(text("SELECT id, rule_set_id, rule_no FROM rules")).mappings())
        code_by_id = {
            str(row["id"]): f"R{int(row['rule_no']):04d}"
            for row in rules
        }
        changed = 0

        for row in db.execute(
            text("SELECT id, defects FROM rules WHERE defects IS NOT NULL AND defects != '[]'::jsonb")
        ).mappings():
            rule_id = str(row["id"])
            own_code = code_by_id.get(rule_id)
            defects = list(row["defects"] or [])
            next_defects: list[dict] = []
            dirty = False
            for raw in defects:
                defect = dict(raw) if isinstance(raw, dict) else {}
                if not defect:
                    next_defects.append(raw)
                    continue

                related_ids = [
                    str(x)
                    for x in (defect.get("related_rule_ids") or [])
                    if str(x) in code_by_id
                ]
                related_codes = sorted(
                    {code_by_id[x] for x in related_ids},
                    key=lambda code: int(code[1:]),
                )
                if own_code and defect.get("rule_code") != own_code:
                    defect["rule_code"] = own_code
                    dirty = True
                if related_codes and defect.get("related_rule_codes") != related_codes:
                    defect["related_rule_codes"] = related_codes
                    dirty = True

                description = str(defect.get("description") or "")
                has_ambiguous_ref = bool(
                    re.search(r"规则\s*\d+", description)
                    or re.search(r"相关规则(?:\s*[、,，和及]\s*\d+)+", description)
                    or re.search(r"[（(]\s*索引\s*\d+\s*[)）]", description)
                )
                if has_ambiguous_ref:
                    referenced_codes = sorted(
                        {
                            code_by_id[rule_id],
                            *(code_by_id[x] for x in related_ids),
                        },
                        key=lambda code: int(code[1:]),
                    )
                    # 历史描述里的序号是分组内下标，无法稳定还原到具体规则；
                    # 统一去掉歧义序号，改为显式列出涉及规则流水号。
                    cleaned = re.sub(
                        r"规则\s*\d+(?:\s*[、,，和及]\s*\d+)*"
                        r"(?:\s*[（(]\s*索引\s*\d+\s*[)）])?",
                        "相关规则",
                        description,
                    )
                    cleaned = re.sub(
                        r"相关规则(?:\s*[、,，和及]\s*\d+)+",
                        "相关规则",
                        cleaned,
                    )
                    cleaned = re.sub(
                        r"[（(]\s*索引\s*\d+\s*[)）]",
                        "",
                        cleaned,
                    )
                    if re.search(r"涉及规则\s+R\d{4}", cleaned):
                        defect["description"] = cleaned
                    else:
                        defect["description"] = (
                            f"涉及规则 {'、'.join(referenced_codes)}：{cleaned}"
                        )
                    dirty = True
                next_defects.append(defect)

            if dirty:
                db.execute(
                    text(
                        "UPDATE rules SET defects = CAST(:defects AS jsonb) "
                        "WHERE id = CAST(:id AS uuid)"
                    ),
                    {"defects": json.dumps(next_defects, ensure_ascii=False), "id": rule_id},
                )
                changed += 1

        if changed:
            db.commit()
            logger.info("规则流水号提示迁移完成: 已更新 %d 条规则", changed)


def _migrate_defect_resolution() -> None:
    """方案 A 存量回填：已确认规则的未处理缺陷标记为"已处理"（幂等）。

    旧口径下「正常规则」= defects 为空，而"确认并启用"只改 status/enabled，
    导致用户已认可的规则永远停留在「冲突/错误/警告」页签。
    新口径为「确认规则即认可该规则及其全部缺陷」，此处把存量已确认规则的
    未处理缺陷标记为 resolved，使其归入「正常规则」。
    """
    from .services import rule_defects

    with SessionLocal() as db:
        rows = list(
            db.execute(
                text(
                    "SELECT id, defects FROM rules "
                    "WHERE status = 'confirmed' "
                    "AND defects IS NOT NULL AND defects != '[]'::jsonb"
                )
            ).mappings()
        )
        changed = 0
        for row in rows:
            defects = list(row["defects"] or [])
            resolved, count = rule_defects.resolve_defects(
                defects,
                by=rule_defects.RESOLVED_BY_MIGRATION,
                note=rule_defects.MIGRATION_NOTE,
            )
            if not count:
                continue
            db.execute(
                text(
                    "UPDATE rules SET defects = CAST(:defects AS jsonb) "
                    "WHERE id = CAST(:id AS uuid)"
                ),
                {"defects": json.dumps(resolved, ensure_ascii=False), "id": str(row["id"])},
            )
            changed += 1

        if changed:
            db.commit()
            logger.info("规则缺陷处理状态回填完成: 已处理 %d 条规则的存量缺陷", changed)


def _seed_builtin_skill() -> None:
    """幂等同步仓库内置场景知识包，首次创建或升级已有内置记录。

    每个包对应一条内置 Skill（tenant_id 为 NULL）：
    - 通用契约包 scenario 为 NULL，所有场景都生效；
    - 场景包按 pack.scenario 区分，导入时按解析出的场景键加载。
    """
    from .default_rule_parse_skill import (
        load_builtin_skill_packs,
        legacy_skill_name,
    )
    from .models import RuleParseSkill
    from sqlalchemy import select

    packs = load_builtin_skill_packs()
    if not packs:
        logger.warning("未找到任何内置场景知识包，跳过内置 Skill 同步")
        return

    legacy_name = legacy_skill_name()
    with SessionLocal() as db:
        existing_rows = db.execute(
            select(RuleParseSkill).where(RuleParseSkill.is_builtin.is_(True))
        ).scalars().all()
        by_scenario: dict[str | None, RuleParseSkill] = {}
        for row in existing_rows:
            scenario = getattr(row, "scenario", None)
            if scenario not in by_scenario:
                by_scenario[scenario] = row
        # 存量升级：旧的单一内置记录 scenario 为 NULL 且名称是贸易默认名，
        # 它会被通用契约包接管，同时为 trade 场景新建一条记录。
        if None in by_scenario and by_scenario[None].name == legacy_name:
            logger.info("检测到存量内置 Skill，升级为「通用契约 + 场景包」双层结构")

        for pack in packs:
            row = by_scenario.get(pack.scenario)
            if row is not None:
                changed = False
                if row.content != pack.content:
                    row.content = pack.content
                    row.version = max(int(row.version or 1), 1) + 1
                    changed = True
                if row.name != pack.name:
                    row.name = pack.name
                    changed = True
                if (row.description or "") != pack.description:
                    row.description = pack.description
                    changed = True
                if getattr(row, "scenario", None) != pack.scenario:
                    row.scenario = pack.scenario
                    changed = True
                # priority 决定合并顺序（数值小的先合并 = 被后合并的同名键覆盖）。
                # 全局内置行的 priority 不会被用户修改（编辑内置会派生 is_builtin=False
                # 的租户副本），因此这里可以安全回写，保证 YAML 与运行序一致。
                if int(row.priority or 0) != int(pack.priority):
                    logger.info(
                        "内置知识包 %s 优先级同步: %s → %s",
                        row.name,
                        row.priority,
                        pack.priority,
                    )
                    row.priority = pack.priority
                    changed = True
                if changed:
                    db.commit()
                    logger.info(
                        "已同步内置知识包: %s（场景=%s, v%s）",
                        row.name,
                        pack.scenario,
                        row.version,
                    )
                continue

            skill = RuleParseSkill(
                rule_set_id=None,
                name=pack.name,
                description=pack.description,
                is_builtin=True,
                scenario=pack.scenario,
                enabled=True,
                priority=pack.priority,
                version=1,
                content=pack.content,
            )
            db.add(skill)
            db.commit()
            logger.info("已 seed 内置知识包: %s（场景=%s）", skill.name, pack.scenario)


def _seed_doc_types(tenant_id: uuid.UUID) -> None:
    """种子数据：将 constants.py 中的硬编码文档类型写入 document_types 表。

    仅在表为空时写入，不覆盖已有数据（用户自定义的类型不会被冲掉）。
    """
    from .services.settings_service import seed_tenant_defaults
    with SessionLocal() as db:
        added = seed_tenant_defaults(db, tenant_id)
        db.commit()
        logger.info("已为租户 %s seed %d 个内置文档类型", tenant_id, added)


def _seed_check_intents(tenant_id: uuid.UUID) -> None:
    """种子数据：把 constants.CHECK_CATEGORIES 的内置四类检查项写入注册表。

    幂等：已存在的检查项不覆盖（用户改名/别名不会被冲掉）。
    """
    from .services.check_intent_service import seed_builtin_intents
    with SessionLocal() as db:
        added = seed_builtin_intents(db, tenant_id)
        db.commit()
        if added:
            logger.info("已为租户 %s seed %d 个内置检查项", tenant_id, added)


def _migrate_canonical_types(tenant_id: uuid.UUID) -> None:
    """批次 11：规范名/别名单源 + 存量清洗（幂等，可重复执行）。

    1. 补齐内置规范类型（含此前缺失的"出口报关单"），写入内置 aliases/field_aliases 默认值；
    2. 把"别名即类型"的重复条目（如规则导入自动发现的"报关单"）置为 rejected，
       避免同一业务含义在注册表里双轨繁殖；
    3. 存量文档/规则/规则集归一到规范名；存量 extracted_fields 字段键按别名归一。
    """
    from sqlalchemy import select
    from .models import Document, DocumentType, Rule, RuleSet
    from . import constants as C
    from .services.doc_normalizer import (
        build_doc_type_alias_index,
        normalize_doc_type,
        normalize_extracted_keys,
        normalize_scope,
        normalize_structure,
    )
    # E8.2 I1：别名不在这里直写，一律经唯一写入器（闸门 + 来源审计）。
    from .services.ontology_resolver import apply_legacy_seed_aliases

    with SessionLocal() as db:
        # ---- 1) 补齐内置规范类型 + 别名默认值 ----
        existing = {
            dt.name: dt
            for dt in db.execute(
                select(DocumentType).where(DocumentType.tenant_id == tenant_id)
            ).scalars()
        }
        changed = False
        for name in C.ALL_DOC_TYPES:
            dt = existing.get(name)
            if dt is None:
                if name in C.REQUIRED_DOC_TYPES:
                    category, is_required = "required", True
                elif name in C.OPTIONAL_DOC_TYPES:
                    category, is_required = "optional", False
                elif name in (C.DOC_FX_CLAIM, C.DOC_PAY_APPLICATION):
                    category, is_required = "supporting", False
                elif name == C.DOC_OTHER:
                    category, is_required = "other", False
                else:
                    category, is_required = "extra", False
                dt = DocumentType(
                    tenant_id=tenant_id,
                    name=name,
                    category=category,
                    is_required=is_required,
                    key_fields=C.FIELD_TEMPLATES.get(name, []),
                    stamp_required=C.STAMP_REQUIREMENTS.get(name),
                    source="seed",
                    status="active",
                )
                db.add(dt)
                existing[name] = dt
                changed = True
            # E8.2 I1：别名**不在这里直写**——一律经唯一写入器（闸门 + 来源审计），
            # 与回填共用同一条路径（``origin="legacy_seed"``，真实新增 1 条 alias.mutation）。
            if C.DOC_TYPE_ALIASES.get(name):
                result = apply_legacy_seed_aliases(
                    db,
                    row=dt,
                    kind="doc_type",
                    additions=tuple(
                        (str(alias), name) for alias in C.DOC_TYPE_ALIASES.get(name, ())
                    ),
                )
                changed = changed or bool(result["added"])
            if C.FIELD_ALIASES.get(name):
                result = apply_legacy_seed_aliases(
                    db,
                    row=dt,
                    kind="field",
                    additions=dict(C.FIELD_ALIASES.get(name, {})),
                )
                changed = changed or bool(result["added"])
        if changed:
            db.commit()

        # ---- 2) 别名条目置为 rejected（如 rule_import 的"报关单"）----
        alias_index = build_doc_type_alias_index(db, tenant_id)
        for alias, canonical in alias_index.items():
            row = existing.get(alias)
            if row is not None and row.name != canonical and row.status == "active":
                row.status = "rejected"
                row.is_required = False
                db.commit()
                logger.info("文档类型「%s」已并入「%s」的别名（置为 rejected）", alias, canonical)

        # ---- 3) 存量数据归一：文档 ----
        for d in list(
            db.execute(
                select(Document).where(Document.tenant_id == tenant_id)
            ).scalars()
        ):
            dirty = False
            nt = normalize_doc_type(db, d.doc_type, tenant_id=tenant_id)
            if nt and nt != d.doc_type:
                d.doc_type = nt
                dirty = True
            if d.extracted_fields:
                nf = normalize_extracted_keys(
                    db,
                    d.doc_type,
                    d.extracted_fields,
                    tenant_id=tenant_id,
                )
                if nf != d.extracted_fields:
                    d.extracted_fields = nf
                    dirty = True
            if dirty:
                db.commit()

        # ---- 3) 存量数据归一：规则 ----
        for r in list(
            db.execute(
                select(Rule).where(Rule.tenant_id == tenant_id)
            ).scalars()
        ):
            dirty = False
            if r.doc_type:
                nt = normalize_doc_type(db, r.doc_type, tenant_id=tenant_id)
                if nt and nt != r.doc_type:
                    r.doc_type = nt
                    dirty = True
            if r.structure:
                ns = normalize_structure(
                    db,
                    r.structure,
                    r.doc_type,
                    tenant_id=tenant_id,
                )
                if ns != r.structure:
                    r.structure = ns
                    dirty = True
            if r.scope:
                ns = normalize_scope(db, r.scope, tenant_id=tenant_id)
                if ns != r.scope:
                    r.scope = ns
                    dirty = True
            if dirty:
                db.commit()

        # ---- 3) 存量数据归一：规则集 doc_types ----
        for rs in list(
            db.execute(
                select(RuleSet).where(RuleSet.tenant_id == tenant_id)
            ).scalars()
        ):
            nd = sorted(
                {
                    normalize_doc_type(db, x, tenant_id=tenant_id) or str(x)
                    for x in (rs.doc_types or [])
                    if x
                }
            )
            if nd != rs.doc_types:
                rs.doc_types = nd
                db.commit()
