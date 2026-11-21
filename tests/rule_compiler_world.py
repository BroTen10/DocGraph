# -*- coding: utf-8 -*-
"""Task E2.3 编排测试的共享底座（零网络、零真实 LLM）。

本文件名不符合 ``pytest.ini`` 的 ``python_files``，**不会被 pytest 收集**
（与 ``tests/rule_lifecycle_world.py`` / ``tests/rule_ir/rule_ir_world.py`` 同一模式）；
两个测试文件直接 ``import rule_compiler_world`` 复用同一套夹具：

- ``tests/test_rule_compiler_orchestration.py``（纯函数 + 编排）
- ``tests/test_rule_compiler_failures.py``（失败路径）

语料全部是**领域中立占位词**（alpha/beta/gamma…），不含任何黄金集业务标识符；
黄金集语料只从 ``rule_ir_world.golden_atomic_asts()`` 取（不另抄一份）。
"""

from __future__ import annotations

import re
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import pytest

_TEST_DIR = Path(__file__).resolve().parent
_BACKEND_DIR = _TEST_DIR.parent / "backend"
_GOLDEN_DIR = _TEST_DIR / "golden"
_RULE_IR_DIR = _TEST_DIR / "rule_ir"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR), str(_GOLDEN_DIR), str(_RULE_IR_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

from db_safety import bind_test_database, require_test_database  # noqa: E402

bind_test_database()  # 必须早于任何 app.* 导入（详见 db_safety 说明）

from sqlalchemy import select, text  # noqa: E402

from app.database import SessionLocal, bind_tenant, engine, init_db  # noqa: E402
from app.models import (  # noqa: E402
    CandidateRuleRevision,
    RuleCompilationRun,
    RuleCompilationStage,
    RuleGroupRevision,
    RuleSet,
    SystemSetting,
)
from app.schemas.rule_clause import (  # noqa: E402
    Clause,
    ClauseBlockRef,
    ClauseMap,
    ClauseMapFinding,
    ClauseMapResult,
    ClauseSegment,
    SourceBlock,
    SourceCoverage,
)
from app.services import rule_compiler as rc  # noqa: E402

#: 与测试用中性文本一致的块 sha（只要求 64 位小写十六进制）。
SHA_A = "a" * 64
SHA_B = "b" * 64

#: critic 六维度（真源在 rule_compiler_stages，这里只做测试侧常量方便书写）。
DIMENSIONS: tuple[str, ...] = (
    "fidelity",
    "atomicity",
    "subject",
    "condition",
    "exception",
    "source",
)

#: 一条**完全合法**的中性候选（0 error / 0 warning）。
RULE_SPEC: dict[str, Any] = {
    "statement": "alpha must not exceed beta",
    "subject": {"object_type": "alpha_record", "field": "alpha_amount", "value_type": "number"},
    "object": {"object_type": "beta_record", "field": "beta_amount", "value_type": "number"},
    "obligation": "compare",
    "operator": "le",
    "condition": [],
    "exceptions": [],
    "quantifier": "one",
    "unit": "kg",
    "evidence_requirements": [
        {"need_id": "need.alpha", "object_type": "alpha_record", "field": "alpha_amount"},
        {"need_id": "need.beta", "object_type": "beta_record", "field": "beta_amount"},
    ],
    "execution_hint": "deterministic",
}

#: 一条**多处校验失败**的候选（缺 object / operator / evidence / execution_hint）。
BROKEN_SPEC: dict[str, Any] = {
    "statement": "broken alpha rule",
    "subject": {"object_type": "alpha_record"},
    "obligation": "compare",
}

#: 表名 → 模型（"E2.3 只写这 5 张表"的取证用）。
E23_TABLES: tuple[str, ...] = (
    "rule_source_artifacts",
    "rule_compilation_runs",
    "rule_compilation_stages",
    "candidate_rule_revisions",
    "rule_findings",
)
PUBLISH_TABLES: tuple[str, ...] = (
    "rule_set_versions",
    "rule_set_version_items",
    "rule_revisions",
    "rule_identities",
    "rule_group_revisions",
    "rule_group_revision_items",
)


# ============================================================================
# 假 LLM 与响应构造
# ============================================================================


class FakeLLM:
    """按脚本依次返回 dict（或抛异常），并记录每次调用的消息与参数。

    **脚本用尽后的兜底**（E2.5 起）：若用户提示词是「候选对裁决」形状
    （含 ``"pair_id":"..."``）且显式给了 ``dedup_default``，才逐对作答；否则返回 ``{}``
    （"漏项 ⇒ undecided + incomplete"，这是唯一安全的默认——**绝不能用 distinct 冒充**，
    那既违反 Q4，也会掩盖"页面根本没送出去"这类缺陷）。
    需要"全部 distinct"的用例请**显式**传 ``dedup_default="distinct"`` 或直接脚本化响应。
    """

    model = "fake-compiler-model"
    base_url = "https://llm.invalid/v1"

    def __init__(
        self,
        responses: Sequence[Any],
        *,
        api_key: str = "sk-should-never-be-snapshotted",
        dedup_default: str | None = None,
    ) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.api_key = api_key
        self.dedup_default = dedup_default

    def _dedup_fallback(self, messages: list[dict]) -> dict[str, Any] | None:
        if self.dedup_default is None or not messages:
            return None
        user = str(messages[-1].get("content") or "")
        pair_ids = list(dict.fromkeys(re.findall(r'"pair_id":"([^"]+)"', user)))
        if not pair_ids:
            return None
        return {
            "verdicts": [
                {
                    "pair_id": pair_id,
                    "verdict": self.dedup_default,
                    "confidence": 0.5,
                    "rationale": "测试替身默认裁决",
                }
                for pair_id in pair_ids
            ]
        }

    def chat_json(self, messages: list[dict], **kwargs: Any) -> Any:
        self.calls.append({"messages": [dict(item) for item in messages], "kwargs": dict(kwargs)})
        if not self.responses:
            fallback = self._dedup_fallback(messages)
            if fallback is not None:
                return fallback
            return {}
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def user_prompts(llm: FakeLLM) -> list[str]:
    return [call["messages"][1]["content"] for call in llm.calls]


def system_prompts(llm: FakeLLM) -> list[str]:
    return [call["messages"][0]["content"] for call in llm.calls]


def parser_response(*specs: Mapping[str, Any], omitted: Sequence[str] = ()) -> dict[str, Any]:
    return {"candidates": [dict(spec) for spec in specs], "omitted_clause_ids": list(omitted)}


def splitter_response(*specs: Mapping[str, Any], omitted: Sequence[int] = ()) -> dict[str, Any]:
    return {"candidates": [dict(spec) for spec in specs], "omitted_candidate_nos": list(omitted)}


def critic_verdict(
    candidate_no: int,
    verdict: str = "pass",
    *,
    dimensions: Mapping[str, str] | None = None,
    rationale: str | None = "结构核对完成",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "candidate_no": candidate_no,
        "verdict": verdict,
        "dimensions": dict(dimensions)
        if dimensions is not None
        else {dimension: verdict for dimension in DIMENSIONS},
    }
    if rationale is not None:
        payload["rationale"] = rationale
    return payload


def critic_response(*verdicts: Mapping[str, Any]) -> dict[str, Any]:
    return {"verdicts": [dict(item) for item in verdicts]}


def dedup_response(*pair_ids: str, verdict: str = "distinct", confidence: float = 0.9) -> dict[str, Any]:
    """显式脚本化"逐对裁决"响应（需要干净编译的用例必须显式给出，别依赖替身默认值）。"""

    return {
        "verdicts": [
            {
                "pair_id": pair_id,
                "verdict": verdict,
                "confidence": confidence,
                "rationale": "测试显式脚本化",
            }
            for pair_id in pair_ids
        ]
    }


def candidate_pairs(count: int) -> list[str]:
    """``c1..cN`` 的全部无序对（pair_id 口径与语义索引一致）。"""

    return [
        f"c{left}|c{right}"
        for left in range(1, count + 1)
        for right in range(left + 1, count + 1)
    ]


def repair_response(*items: Mapping[str, Any]) -> dict[str, Any]:
    return {"repairs": [dict(item) for item in items]}


def repair_item(
    candidate_no: int, rule: Mapping[str, Any], *, changed_paths: Sequence[str] = (), rationale: str = "修正"
) -> dict[str, Any]:
    return {
        "candidate_no": candidate_no,
        "rule": dict(rule),
        "changed_paths": list(changed_paths),
        "rationale": rationale,
    }


#: 三段式"首次通过"脚本：parser → splitter → critic（一条候选全 pass）。
def passing_script(
    spec: Mapping[str, Any] | None = None, *, texts: Sequence[str] = ("alpha rule",), candidates: int = 1
) -> list[Any]:
    body = dict(spec or RULE_SPEC)
    parser = parser_response(*[dict(body, clause_id=f"c{i}") for i in range(1, candidates + 1)])
    splitter = splitter_response(
        *[dict(body, source_no=i) for i in range(1, candidates + 1)]
    )
    critic = critic_response(*[critic_verdict(i) for i in range(1, candidates + 1)])
    return [parser, splitter, critic]


# ============================================================================
# ClauseMapResult 构造（E2.2 契约）
# ============================================================================


def clause_map_for(
    texts: Sequence[str],
    *,
    gate_passed: bool = True,
    status: str = "ok",
    findings: Sequence[Mapping[str, Any]] = (),
    file_name: str = "alpha.md",
    file_type: str = "md",
    condition_texts: Sequence[str] = (),
    exception_texts: Sequence[str] = (),
    covered: bool = True,
) -> ClauseMapResult:
    """把若干条款文本变成一份合法 ``ClauseMapResult``（块 / 条款 / 覆盖率自洽）。"""

    blocks = [
        SourceBlock(
            id=f"b{index}",
            order=index,
            kind="paragraph",
            locator=f"md:L{index}-L{index}",
            text=value,
            text_sha256=SHA_A,
            category="rule_candidate",
            destination="rule_candidate",
        )
        for index, value in enumerate(texts, start=1)
    ]
    clauses = []
    for index, value in enumerate(texts, start=1):
        ref = ClauseBlockRef(source="src.alpha", block=f"b{index}", text_sha256=SHA_A)
        conditions = [
            ClauseSegment(
                text=item,
                source_refs=[ClauseBlockRef(source="src.alpha", block=f"b{max(1, index)}", text_sha256=SHA_A)],
            )
            for item in condition_texts
        ]
        exceptions = [
            ClauseSegment(
                text=item,
                source_refs=[ClauseBlockRef(source="src.alpha", block=f"b{max(1, index)}", text_sha256=SHA_A)],
            )
            for item in exception_texts
        ]
        clauses.append(
            Clause(
                clause_id=f"c{index}",
                text=value,
                block_ids=[f"b{index}"],
                source_refs=[ref],
                span="exact",
                contiguous=True,
                condition=conditions,
                exceptions=exceptions,
            )
        )
    keys = [f"src.alpha#b{index}" for index in range(1, len(blocks) + 1)]
    coverage = SourceCoverage(
        source="src.alpha",
        blocks_total=len(blocks),
        blocks_covered=len(blocks) if covered else 0,
        ratio=1.0 if covered else 0.0,
        covered_keys=keys if covered else [],
        gate_passed=gate_passed,
        gate_reason=None if gate_passed else "ratio_below_target",
    )
    return ClauseMapResult(
        mode="live",
        status=status,
        clause_map=ClauseMap(
            source="src.alpha",
            file_name=file_name,
            file_type=file_type,
            blocks=blocks,
            clauses=clauses,
            coverage=coverage,
        ),
        findings=[ClauseMapFinding.model_validate(dict(item)) for item in findings],
    )


# ============================================================================
# 世界（module 级夹具：一次 DROP SCHEMA + init_db）
# ============================================================================


@dataclass(frozen=True)
class World:
    tenant_a: uuid.UUID
    tenant_b: uuid.UUID


@pytest.fixture(scope="module")
def world() -> World:
    from app.models import Tenant

    require_test_database(engine)  # 库名不以 _test 结尾一律拒绝重建（数据事故防护）
    engine.dispose()
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()
    init_db()
    with SessionLocal() as db:
        tenant_a = Tenant(name="编译器租户 A", status="active")
        tenant_b = Tenant(name="编译器租户 B", status="active")
        db.add_all([tenant_a, tenant_b])
        db.commit()
        return World(tenant_a=tenant_a.id, tenant_b=tenant_b.id)


def session_for(tenant_id: uuid.UUID | None = None):
    db = SessionLocal()
    if tenant_id is not None:
        bind_tenant(db, tenant_id)
    return db


def new_rule_set(db, tenant_id: uuid.UUID, *, prefix: str = "compiler") -> RuleSet:
    rule_set = RuleSet(tenant_id=tenant_id, name=f"{prefix}-{uuid.uuid4().hex[:10]}")
    db.add(rule_set)
    db.flush()
    return rule_set


def new_tenant(prefix: str = "compiler-tenant") -> uuid.UUID:
    """独立租户（设置是租户级的：改 KNOB 的用例必须用独立租户，避免污染同模块其它用例）。"""

    from app.models import Tenant

    with SessionLocal() as db:
        tenant = Tenant(name=f"{prefix}-{uuid.uuid4().hex[:8]}", status="active")
        db.add(tenant)
        db.commit()
        return tenant.id


def set_settings(tenant_id: uuid.UUID, values: Mapping[str, Any]) -> None:
    """写租户设置（UPSERT：同一 key 重复设置不炸，便于用例复用租户）。"""

    from sqlalchemy.dialects.postgresql import insert as pg_insert

    with session_for(tenant_id) as db:
        for key, value in values.items():
            db.execute(
                pg_insert(SystemSetting)
                .values(tenant_id=tenant_id, key=key, value=value)
                .on_conflict_do_update(
                    index_elements=["tenant_id", "key"], set_={"value": value}
                )
            )
        db.commit()


# ============================================================================
# 运行夹具
# ============================================================================


@dataclass
class Compiled:
    """一次编译的可断言句柄（读侧全部经独立会话，避免脏读）。"""

    outcome: rc.CompilerOutcome
    tenant_id: uuid.UUID
    rule_set_id: uuid.UUID
    llm: FakeLLM

    # ----- 读侧 -----

    def run(self) -> RuleCompilationRun | None:
        if self.outcome.run_id is None:
            return None
        with session_for(self.tenant_id) as db:
            return (
                db.execute(
                    select(RuleCompilationRun).where(
                        RuleCompilationRun.id == self.outcome.run_id,
                        RuleCompilationRun.tenant_id == self.tenant_id,
                    )
                )
                .scalars()
                .one_or_none()
            )

    def stages(self) -> tuple[RuleCompilationStage, ...]:
        if self.outcome.run_id is None:
            return ()
        with session_for(self.tenant_id) as db:
            return rc.load_run_stages(db, tenant_id=self.tenant_id, run_id=self.outcome.run_id)

    def candidates(self) -> list[CandidateRuleRevision]:
        if self.outcome.run_id is None:
            return []
        with session_for(self.tenant_id) as db:
            return list(
                db.execute(
                    select(CandidateRuleRevision)
                    .where(
                        CandidateRuleRevision.tenant_id == self.tenant_id,
                        CandidateRuleRevision.run_id == self.outcome.run_id,
                    )
                    .order_by(CandidateRuleRevision.candidate_no)
                )
                .scalars()
                .all()
            )

    def candidate(self, candidate_no: int) -> CandidateRuleRevision | None:
        return next(
            (row for row in self.candidates() if int(row.candidate_no) == int(candidate_no)), None
        )

    def findings(self) -> list[Any]:
        from app.models import RuleFinding

        if self.outcome.run_id is None:
            return []
        with session_for(self.tenant_id) as db:
            return list(
                db.execute(
                    select(RuleFinding)
                    .where(
                        RuleFinding.tenant_id == self.tenant_id,
                        RuleFinding.run_id == self.outcome.run_id,
                    )
                    .order_by(RuleFinding.created_at, RuleFinding.reason_code)
                )
                .scalars()
                .all()
            )

    def stage_rows(self, stage: str, *, attempt: int | None = None) -> list[RuleCompilationStage]:
        return [
            row
            for row in self.stages()
            if row.stage == stage and (attempt is None or int(row.attempt) == int(attempt))
        ]

    def stage_payload(self, stage: str, *, attempt: int | None = None, candidate_id=None):
        rows = [
            row
            for row in self.stage_rows(stage, attempt=attempt)
            if candidate_id is None or row.candidate_id == candidate_id
        ]
        return rows[0].payload if rows else None


def compile_for(
    world: World,
    *,
    responses: Sequence[Any],
    texts: Sequence[str] = ("alpha rule",),
    mode: str = "on",
    settings: Mapping[str, Any] | None = None,
    content_hash: str | None = None,
    force: bool = False,
    clause_map: ClauseMapResult | None = None,
    no_clause_map: bool = False,
    rule_set_id: uuid.UUID | None = None,
    run_failed: bool = False,
    tenant_id: uuid.UUID | None = None,
    prompts: Any = None,
    llm: FakeLLM | None = None,
    correlation_id: str | None = "corr-e23",
    skill_snapshot: Sequence[Mapping[str, Any]] = (),
    validation_specs: Sequence[Mapping[str, Any]] = (),
    source_metadata: Mapping[str, Any] | None = None,
) -> Compiled:
    """建规则集（+ 可选设置）→ 跑一次完整编译，返回可断言句柄。"""

    tenant = tenant_id or world.tenant_a
    if rule_set_id is None:
        with session_for(tenant) as db:
            rule_set = new_rule_set(db, tenant)
            db.commit()
            target_rule_set_id = rule_set.id
    else:
        target_rule_set_id = rule_set_id
    if settings:
        set_settings(tenant, settings)
    client = llm or FakeLLM(responses)
    request = rc.CompileRequest(
        tenant_id=tenant,
        rule_set_id=target_rule_set_id,
        content_hash=content_hash or f"hash-{uuid.uuid4().hex}",
        file_name="alpha.md",
        source_type="upload_file",
        clause_map_result=(
            None
            if no_clause_map
            else (clause_map if clause_map is not None else clause_map_for(texts))
        ),
        flags_snapshot={"flags": {rc.COMPILER_MODE_KEY: mode}},
        correlation_id=correlation_id,
        skill_snapshot=skill_snapshot,
        validation_specs=tuple(validation_specs),
        source_metadata=dict(source_metadata or {}),
        run_failed=run_failed,
        force=force,
    )
    outcome = rc.compile_document(None, request, llm=client, prompts=prompts)
    return Compiled(
        outcome=outcome, tenant_id=tenant, rule_set_id=target_rule_set_id, llm=client
    )


def table_counts(tenant_id: uuid.UUID) -> dict[str, int]:
    """本租户在 12 张生命周期表上的行数（off 零副作用 / 不自动发布的取证用）。"""

    from app.models.rule_lifecycle import RULE_LIFECYCLE_TABLES

    counts: dict[str, int] = {}
    with engine.connect() as conn:
        for table in RULE_LIFECYCLE_TABLES:
            counts[table] = int(
                conn.execute(
                    text(f"SELECT count(*) FROM {table} WHERE tenant_id = :tenant_id"),
                    {"tenant_id": tenant_id},
                ).scalar_one()
            )
    return counts


def require_db() -> None:
    """独立脚本入口用：数据库不可达时跳过编排用例（纯函数部分仍可零 DB 运行）。

    **安全闸门**（与 ``tests/conftest.py`` 同口径）：只允许连到以 ``_test`` 结尾的库。
    独立脚本入口会 ``DROP SCHEMA`` 重建，连错库就是数据事故——宁可跳过。
    """

    from urllib.parse import urlparse

    from app.database import engine as _engine

    database = urlparse(str(_engine.url)).path.lstrip("/")
    if not database.endswith("_test"):
        pytest.skip(
            f"当前 DATABASE_URL 指向 {database!r}（不以 _test 结尾）："
            "独立脚本入口拒绝在非测试库上重建 schema，跳过编排用例"
        )
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 - 独立脚本需要把"无 DB"变成 SKIP
        pytest.skip(f"数据库不可达，跳过编排用例：{type(exc).__name__}")


__all__ = [
    "BROKEN_SPEC",
    "RuleGroupRevision",
    "engine",
    "new_tenant",
    "Compiled",
    "DIMENSIONS",
    "E23_TABLES",
    "FakeLLM",
    "PUBLISH_TABLES",
    "RULE_SPEC",
    "SHA_A",
    "SHA_B",
    "World",
    "clause_map_for",
    "compile_for",
    "new_rule_set",
    "parser_response",
    "passing_script",
    "repair_item",
    "repair_response",
    "require_db",
    "session_for",
    "set_settings",
    "splitter_response",
    "system_prompts",
    "table_counts",
    "user_prompts",
    "world",
]
