# -*- coding: utf-8 -*-
"""Task E6.4：拆开规则内容、执行态、缺陷与 waiver（后端 C1–C2）。

**目标**：删除"确认即全部缺陷 resolved"的风险语义。

五条规则与落点：

| # | 规则 | 落点 |
| --- | --- | --- |
| ① | 接受内容 = 候选语义正确 | ``POST /api/rules/{id}/accept``：**只写** ``status`` / ``confirmed_*`` |
| ② | 启用执行 = 必须属于 published version | ``POST /api/rules/{id}/execution``（``enabled=false`` 恒放行） |
| ③ | 缺陷关闭 = 必须 ``verified_resolved`` | live 档普通确认**一律不写** ``defects[].resolution`` |
| ④ | waiver = 理由 / 范围 / 操作者 / **有效期** | 收件箱 ``action='waive'``（唯一写入口） |
| ⑤ | blocking Finding 不得由普通确认关闭 | ⑤-a legacy 侧（本文件的 B1/B2 组）+ ⑤-b Finding 侧（C2） |

**分组**：

- **A 纯核**：两值词表互补、阻塞谓词单一定义、``allow_blocking`` 语义与回归锁、
  模式映射 fail-closed、四轴决策表；
- **B 服务层**：四轴拆开的逐轴取证 + ``off`` / ``shadow`` / ``live`` 三档；
- **C API**：accept / execution / deprecated ``/confirm`` / ``defect-summary``；
- **D Finding 侧**（C2 追加）：``blocking_policy="verified_only"`` 与 waiver 第 5 要素；
- **E 守卫**：冻结计数、零业务词表（含植入探针）、调用点 AST 登记表（含植入探针）。

夹具：``tests/rule_lifecycle_world.py`` 的 module 级 ``world``（一次 DROP SCHEMA +
``init_db()``）。**零真实 Neo4j、零真实 LLM**。

运行：``backend/.venv/bin/python -m pytest tests/test_rule_confirmation_axes.py -q``
"""

from __future__ import annotations

import ast as py_ast
import json
import os
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_TEST_DIR = Path(__file__).resolve().parent
_BACKEND_DIR = _TEST_DIR.parent / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于任何 app.* 导入（独立脚本入口若只导出 PG_PASSWORD 会连到开发库）。
from db_safety import bind_test_database, require_test_database  # noqa: E402

bind_test_database()

import pytest  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from app.database import SessionLocal, engine  # noqa: E402
from app.models import (  # noqa: E402
    AuthSession,
    Rule,
    RuleSet,
    RuleSetVersion,
    RuleSetVersionItem,
    SystemSetting,
    Tenant,
    TenantMembership,
    UserAccount,
)
from app.services import rule_defects, rule_service  # noqa: E402
from rule_lifecycle_world import (  # noqa: E402,F401  (world 夹具由 pytest 发现)
    World,
    digest,
    make_identity,
    make_revision,
    make_run,
    make_version,
    new_rule_set,
    sample_ast,
    session_for,
    world,
)

APP_DIR = _BACKEND_DIR / "app"
SERVICES_DIR = APP_DIR / "services"
ROUTERS_DIR = APP_DIR / "routers"
SCHEMAS_DIR = APP_DIR / "schemas"

#: 本 Task 的生产文件（零业务词表守卫的扫描面）。
#: 本 Task 全部 7 个生产文件（C1 四个 + C2 三个）：零业务词表守卫的扫描面。
E64_PRODUCTION_FILES: tuple[Path, ...] = (
    SERVICES_DIR / "rule_service.py",
    SERVICES_DIR / "rule_defects.py",
    ROUTERS_DIR / "rules.py",
    SCHEMAS_DIR / "rule.py",
    SERVICES_DIR / "rule_lifecycle_service.py",
    SERVICES_DIR / "exception_inbox_service.py",
    ROUTERS_DIR / "rule_versions.py",
)

LIFECYCLE_MODE_KEY = "rules.lifecycle_v2_mode"
#: ``rules.lifecycle_v2_mode`` 的**存储值** → 生效档（``resolve_legacy_dedup_mode`` 的口径）。
MODE_SETTINGS: dict[str, str] = {"off": "off", "shadow": "shadow", "live": "on"}

OPEN_DEFECT: dict[str, Any] = {
    "type": "boundary_overlap",
    "severity": "error",
    "description": "与 R0002 的边界重叠",
    "rule_code": "R0001",
}
INFO_DEFECT: dict[str, Any] = {
    "type": "uncertainty",
    "severity": "info",
    "description": "措辞可更明确",
    "rule_code": "R0001",
}


# ============================================================================
# 世界 / 建行 helper
# ============================================================================


@pytest.fixture(scope="module", autouse=True)
def _bind_world(world: World) -> World:  # noqa: F811 - 夹具名与导入的 world 同名
    """本模块的所有用例都必须跑在刚重建的 schema 上（module 级 DROP SCHEMA 一次）。"""

    return world


def set_settings(tenant_id: uuid.UUID, values: dict[str, Any]) -> None:
    """写租户设置（UPSERT；模块级 world 不重建 schema）。"""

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


def new_tenant(prefix: str = "e64") -> uuid.UUID:
    """独立租户：设置是租户级的，改档位的用例必须用独立租户，避免污染同模块其它用例。"""

    with SessionLocal() as db:
        tenant = Tenant(name=f"{prefix}-{uuid.uuid4().hex[:8]}", status="active")
        db.add(tenant)
        db.commit()
        return tenant.id


@dataclass(frozen=True)
class Realm:
    """一个用例的独立世界：租户 + 规则集 + 生效档。"""

    tenant_id: uuid.UUID
    rule_set_id: uuid.UUID
    mode: str


def realm(mode: str = "off") -> Realm:
    """建一个独立租户 + 规则集，并把 ``rules.lifecycle_v2_mode`` 设到指定档。"""

    tenant_id = new_tenant()
    with session_for(tenant_id) as db:
        rule_set = new_rule_set(db, tenant_id, prefix=f"e64-{mode}")
        rule_set_id = rule_set.id
        db.commit()
    set_settings(tenant_id, {LIFECYCLE_MODE_KEY: MODE_SETTINGS[mode]})
    with session_for(tenant_id) as db:
        assert rule_service.lifecycle_mode(db, tenant_id, rule_set_id) == mode
    return Realm(tenant_id=tenant_id, rule_set_id=rule_set_id, mode=mode)


def realm_actor(tenant_id: uuid.UUID) -> uuid.UUID:
    """真实操作者（``audit_logs.actor_user_id`` 有外键：随机 UUID 会炸审计）。"""

    from app.auth.security import hash_password

    with session_for(tenant_id) as db:
        user = UserAccount(
            name="四轴操作者",
            email_normalized=f"e64-actor-{uuid.uuid4().hex[:8]}@example.com",
            phone_e164=f"+86137{uuid.uuid4().int % 100_000_000:08d}",
            password_hash=hash_password("DocGraph2026"),
            email_verified_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        db.add(user)
        db.commit()
        return user.id


def next_rule_no(db, rule_set_id: uuid.UUID) -> int:
    current = db.execute(
        select(func.max(Rule.rule_no)).where(Rule.rule_set_id == rule_set_id)
    ).scalar_one_or_none()
    return int(current or 0) + 1


def make_rule(
    db,
    rule_set_id: uuid.UUID,
    *,
    status: str = "pending",
    enabled: bool = False,
    defects: list[dict] | None = None,
    provenance: dict | None = None,
    rule_text: str = "价税合计不得超过合同金额",
) -> Rule:
    rule_set = db.get(RuleSet, rule_set_id)
    assert rule_set is not None
    rule = Rule(
        tenant_id=rule_set.tenant_id,
        rule_set_id=rule_set_id,
        rule_no=next_rule_no(db, rule_set_id),
        rule_text=rule_text,
        status=status,
        enabled=enabled,
        defects=list(defects or []),
        provenance=provenance,
    )
    db.add(rule)
    db.flush()
    return rule


def published_projection(
    db,
    rule_set_id: uuid.UUID,
    *,
    item_enabled: bool = True,
    rule_no: int | None = None,
) -> tuple[RuleSetVersion, int]:
    """**自建** published 版本夹具（不调真实图、不跑真实发布）。

    产出：一个 ``published`` 版本 + 一条 ``RuleRevision`` + 一个成员；
    ``rule_no`` 是投影行应该使用的流水号（调用方把它写到 ``Rule`` 与
    ``provenance.source_revision_id`` 上）。
    """

    rule_set = db.get(RuleSet, rule_set_id)
    assert rule_set is not None
    rule_no = rule_no or next_rule_no(db, rule_set_id)
    version_no = int(
        db.execute(
            select(func.count()).where(RuleSetVersion.rule_set_id == rule_set_id)
        ).scalar_one()
    ) + 1
    identity = make_identity(db, rule_set, rule_no=rule_no)
    revision = make_revision(db, rule_set, identity, ast=sample_ast())
    version = make_version(
        db,
        rule_set,
        status="published",
        items=[(1, revision, None, item_enabled)],
        version_no=version_no,
    )
    return version, rule_no


def projected_provenance(version: RuleSetVersion, revision_id: uuid.UUID) -> dict:
    """投影标记（``rule_projection`` 的登记契约键）。"""

    return {
        "source_type": "rule_set_version",
        "source_version_id": str(version.id),
        "source_version_no": int(version.version_no),
        "source_revision_id": str(revision_id),
        "content_hash": str(version.content_hash),
        "projection": {
            "source_version_id": str(version.id),
            "source_revision_id": str(revision_id),
            "content_hash": str(version.content_hash),
        },
    }


def item_revision_id(db, version_id: uuid.UUID) -> uuid.UUID:
    return db.execute(
        select(RuleSetVersionItem.rule_revision_id).where(
            RuleSetVersionItem.rule_set_version_id == version_id
        )
    ).scalars().first()


def snapshot_columns(db, rule_id: uuid.UUID) -> dict[str, Any]:
    """规则行的逐列快照（零写入取证的比较口径）。"""

    row = db.execute(select(Rule).where(Rule.id == rule_id)).scalars().one()
    return {
        "status": row.status,
        "enabled": bool(row.enabled),
        "defects": json.dumps(row.defects, ensure_ascii=False, sort_keys=True),
        "confirmed_at": row.confirmed_at.isoformat() if row.confirmed_at else None,
        "confirmed_by": row.confirmed_by,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "rule_text": row.rule_text,
    }


# ============================================================================
# A 组：纯核（不碰数据库）
# ============================================================================


def test_a1_resolution_vocabulary_is_two_valued_and_complementary() -> None:
    """``resolved`` / ``open`` 两值互补：没有第三种状态，也没有"既非又非"。"""

    resolved = {"resolution": "resolved"}
    opened = {"resolution": None}
    assert rule_defects.RESOLVED == "resolved"
    assert rule_defects.OPEN == "open"
    for defect in (resolved, opened, {}, {"resolution": "  RESOLVED  "}):
        assert rule_defects.is_resolved(defect) != rule_defects.is_open(defect)


#: 全仓"阻塞判定"位置登记表（E6.4 复审：谓词**尚未收敛**，逐个登记 + 标状态）。
#: ``(相对 app/ 的路径, 函数) -> 状态``；未登记的新判定位置 ⇒ 红。
BLOCKING_JUDGMENT_REGISTRY: dict[tuple[str, str], str] = {
    # 定义与收敛后的读侧
    ("services/rule_defects.py", "<module>"): "definitions",
    ("services/rule_defects.py", "is_blocking_defect"): "converged",
    ("services/rule_defects.py", "is_conflict_defect"): "helper",
    # **未收敛**：只看 severity，不含冲突类判据（live 档仍会关闭冲突类 info 缺陷）
    ("services/rule_import_service.py", "_merge_into_existing"): "unconverged_severity_only",
    ("services/rule_import_service.py", "import_rules_from_text"): "unconverged_severity_only",
    # 影子适配器：含冲突类，但是**第二份实现**（另有覆盖表）
    ("services/rule_shadow_adapter.py", "_legacy_defect_blocking"): "duplicate_implementation",
}

_BLOCKING_NAMES = ("BLOCKING_SEVERITIES", "CONFLICT_TYPES")


def scan_blocking_judgments(root: Path) -> dict[tuple[str, str], set[str]]:
    """扫出每个"阻塞判定"位置引用了哪些谓词常量（``Name`` 与 ``Attribute`` 都算）。"""

    found: dict[tuple[str, str], set[str]] = {}
    for path in sorted(root.rglob("*.py")):
        rel = str(path.relative_to(root)).replace(os.sep, "/")
        stack: list[str] = []

        class _Visitor(py_ast.NodeVisitor):
            def visit_FunctionDef(self, node: py_ast.FunctionDef) -> None:
                stack.append(node.name)
                self.generic_visit(node)
                stack.pop()

            visit_AsyncFunctionDef = visit_FunctionDef

            def visit_ClassDef(self, node: py_ast.ClassDef) -> None:
                stack.append(node.name)
                self.generic_visit(node)
                stack.pop()

            def _hit(self, name: str) -> None:
                found.setdefault((rel, ".".join(stack) or "<module>"), set()).add(name)

            def visit_Name(self, node: py_ast.Name) -> None:
                if node.id in _BLOCKING_NAMES:
                    self._hit(node.id)
                self.generic_visit(node)

            def visit_Attribute(self, node: py_ast.Attribute) -> None:
                if node.attr in _BLOCKING_NAMES:
                    self._hit(node.attr)
                self.generic_visit(node)

        _Visitor().visit(py_ast.parse(path.read_text(encoding="utf-8")))
    return found


def test_a2_blocking_predicate_convergence_is_partial_and_registered(tmp_path: Path) -> None:
    """阻塞谓词**在本模块内**收敛、**全仓尚未收敛**：逐个登记 + 机械列出未收敛位置。

    旧版本只扫 ``rule_defects.py`` 单文件（覆盖面小于其名），这里扩到 ``app/**``：
    新增一个"只看 severity"的判定位置 ⇒ 未登记 ⇒ 红（见植入探针）。
    """

    # 1) 本模块内：``is_blocking_defect`` 是唯一实现，读侧全部走它
    tree = py_ast.parse((SERVICES_DIR / "rule_defects.py").read_text(encoding="utf-8"))
    functions = {
        node.name: node for node in tree.body if isinstance(node, py_ast.FunctionDef)
    }
    assert "is_blocking_defect" in functions

    def _uses(name: str) -> set[str]:
        names: set[str] = set()
        for node in py_ast.walk(functions[name]):
            if isinstance(node, py_ast.Name):
                names.add(node.id)
            elif isinstance(node, py_ast.Attribute):
                names.add(node.attr)
        return names

    for reader in ("has_open_blocking_defect", "open_blocking_defects"):
        assert "is_blocking_defect" in _uses(reader), reader
        assert "BLOCKING_SEVERITIES" not in _uses(reader), reader
        assert "is_conflict_defect" not in _uses(reader), reader
    assert "is_blocking_defect" in _uses("resolve_defects")
    assert "BLOCKING_SEVERITIES" not in _uses("resolve_defects")

    # 2) 谓词本身：冲突类 OR severity ∈ ('error','warning')
    assert rule_defects.is_blocking_defect(OPEN_DEFECT)
    assert rule_defects.is_blocking_defect({"type": "redundant", "severity": "info"})
    assert rule_defects.is_blocking_defect({"type": "x", "severity": "warning"})
    assert not rule_defects.is_blocking_defect(INFO_DEFECT)

    # 3) 全仓：登记表**双向**对齐（新位置 ⇒ 红；登记腐烂 ⇒ 也红）
    scanned = scan_blocking_judgments(APP_DIR)
    assert set(scanned) == set(BLOCKING_JUDGMENT_REGISTRY), {
        "unregistered": sorted(set(scanned) - set(BLOCKING_JUDGMENT_REGISTRY)),
        "stale": sorted(set(BLOCKING_JUDGMENT_REGISTRY) - set(scanned)),
    }
    # 4) **未收敛**位置机械可查：只引 severity、没有冲突类判据
    #    （``is_blocking_defect`` 自身把两个常量**写在同一行**，不算"只看 severity"）
    unconverged = {
        key
        for key, names in scanned.items()
        if "BLOCKING_SEVERITIES" in names
        and "CONFLICT_TYPES" not in names
        and BLOCKING_JUDGMENT_REGISTRY.get(key) != "converged"
    }
    assert unconverged == {
        ("services/rule_import_service.py", "_merge_into_existing"),
        ("services/rule_import_service.py", "import_rules_from_text"),
    }, sorted(unconverged)
    assert {
        key
        for key, status in BLOCKING_JUDGMENT_REGISTRY.items()
        if status == "unconverged_severity_only"
    } == unconverged
    # 分歧的**形状**：冲突类 + info 级被本谓词判阻塞、被导入链路判"非实质缺陷"
    divergent = {"type": "boundary_overlap", "severity": "info"}
    assert rule_defects.is_blocking_defect(divergent) is True
    assert divergent["severity"] not in rule_defects.BLOCKING_SEVERITIES

    # 5) 植入探针（承重）：往**真实源码副本**里加一个 severity-only 判定位置 ⇒ 扫描器必报
    #    （副本放在同一相对路径下 ⇒ 除植入点外不应多出任何键，证明差异只来自植入）
    probe_root = tmp_path / "app"
    (probe_root / "services").mkdir(parents=True)
    source = (SERVICES_DIR / "rule_defects.py").read_text(encoding="utf-8")
    (probe_root / "services" / "rule_defects.py").write_text(
        source + "\n\ndef planted_gate(defects):\n"
        "    return any(d.get('severity') in BLOCKING_SEVERITIES for d in defects)\n",
        encoding="utf-8",
    )
    planted_scan = scan_blocking_judgments(probe_root)
    assert set(planted_scan) - set(BLOCKING_JUDGMENT_REGISTRY) == {
        ("services/rule_defects.py", "planted_gate")
    }
    assert planted_scan[("services/rule_defects.py", "planted_gate")] == {
        "BLOCKING_SEVERITIES"
    }
    # 真源码里没有这个位置（否则上一条是恒真）
    assert ("services/rule_defects.py", "planted_gate") not in scanned


#: 冲突类 + **info** 级缺陷：本 Task 的谓词判它**阻塞**，导入链路的 severity-only 闸门
#: 判它**非实质缺陷**（谓词尚未收敛的分歧形状；``ConflictItem.severity`` 是自由字符串，
#: LLM 可以原样产出该形状）。
CONFLICT_INFO_DEFECT: dict[str, Any] = {
    "type": "boundary_overlap",
    "severity": "info",
    "description": "与 R0002 边界重叠（LLM 给了 info 级）",
    "rule_index": 0,
}

_IMPORT_STUB_RULE: dict[str, Any] = {
    "rule_text": "运单的收货方应与委托出口确认单的客户一致。",
    "doc_type": "运单",
    "check_category": "信息准确性",
    "scope": {"doc_types": ["运单"]},
    "intents": ["信息准确性"],
    "structure": {
        "assertion": {
            "source": {"doc_type": "运单", "field": "收货方"},
            "target": {"doc_type": "委托出口确认单", "field": "客户"},
            "operator": "等于",
        }
    },
    "confidence": 0.9,
}


class _ImportStubLLM:
    """固定解析结果的 LLM 桩（**零网络、零真实模型**）。"""

    base_url = "https://api.example.com/v1"
    model = "stub-model"

    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.calls: list[dict] = []

    def chat_json(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        return json.loads(json.dumps(self.payload))


def _prepare_import_tenant(tenant_id: uuid.UUID) -> None:
    """预登记检查项 / 文件类型，让导入结果确定（与 E1.3 用例同口径）。"""

    from app.models import DocumentType
    from app.services.check_intent_service import resolve_or_register

    with session_for(tenant_id) as db:
        resolve_or_register(db, tenant_id, "信息准确性", auto_confirm=True)
        existing = db.execute(
            select(DocumentType).where(
                DocumentType.tenant_id == tenant_id, DocumentType.name == "运单"
            )
        ).scalars().first()
        if existing is None:
            db.add(
                DocumentType(
                    tenant_id=tenant_id,
                    name="运单",
                    source="rule_import",
                    status="active",
                    key_fields=[],
                )
            )
        db.commit()


def test_a7_import_chain_divergence_is_pinned(monkeypatch) -> None:
    """**如实钉住谓词分歧**：冲突类 + info 级缺陷在 live 档会被**导入链路**写成 resolved。

    这不是"通过测试"，是**把缺陷暴露出来**：本 Task 收敛了人手确认路径（live 档
    `PUT`/`POST`/`/confirm` 一律 409），但 ``rule_import_service`` 的 severity-only 闸门
    （``has_real_defect`` / ``_merge_into_existing``）仍会把"本谓词判为阻塞"的
    冲突类 info 缺陷当成提示类一并关闭。收敛归后续任务（见报告 N1）。
    """

    from app.services import rule_import_service

    area = realm("live")
    _prepare_import_tenant(area.tenant_id)
    payload = {
        "rules": [dict(_IMPORT_STUB_RULE)],
        "defects": [dict(CONFLICT_INFO_DEFECT)],
        "ontology": {},
    }
    monkeypatch.setattr(
        "app.services.rule_import_service.get_llm_client",
        lambda: _ImportStubLLM(payload),
    )
    monkeypatch.setattr(
        "app.services.rule_conflict_detector.run_conflict_detection",
        lambda *args, **kwargs: {
            "total_conflicts": 0,
            "affected_rules": 0,
            "total_groups": 0,
            "failed_groups": 0,
        },
    )
    with session_for(area.tenant_id) as db:
        rule_import_service.import_rules_with_skills(
            db, area.tenant_id, area.rule_set_id, "运单规则一条"
        )
        db.commit()
    with session_for(area.tenant_id) as db:
        rules = (
            db.execute(select(Rule).where(Rule.rule_set_id == area.rule_set_id))
            .scalars()
            .all()
        )
        assert len(rules) == 1, "桩只回一条规则"
        imported = rules[0]
        imported_id, defects = imported.id, [dict(item) for item in imported.defects]
        status, enabled = imported.status, bool(imported.enabled)
        # 对照：同一个缺陷形状若经**人类**接受，live 档不会被关闭
        control = make_rule(
            db, area.rule_set_id, status="pending", defects=[dict(CONFLICT_INFO_DEFECT)]
        )
        db.commit()
        rule_service.accept_rule(db, area.tenant_id, control.id, confirmed_by="u-a7")
        control_defects = [dict(item) for item in db.get(Rule, control.id).defects]

    assert defects and defects[0]["type"] == "boundary_overlap"
    assert defects[0]["severity"] == "info"
    # 分歧的两侧同时成立 —— 这就是被登记的真实缺陷
    assert rule_defects.is_blocking_defect(defects[0]) is True
    assert defects[0]["severity"] not in rule_defects.BLOCKING_SEVERITIES
    assert status == "confirmed" and enabled is True, "导入链路的闸门只认 severity"
    assert defects[0]["resolution"] == "resolved", "⇒ 导入链路把它写成了已处理"
    assert defects[0]["resolved_by"] == rule_defects.RESOLVED_BY_IMPORT
    assert defects[0]["resolution_note"] == rule_defects.AUTO_CONFIRM_NOTE
    # 对照：人类接受路径（轴①）在 live 档**不写** resolution
    assert "resolution" not in control_defects[0]
    assert ("services/rule_import_service.py", "import_rules_from_text") in (
        BLOCKING_JUDGMENT_REGISTRY
    )
    assert imported_id != control.id


def test_a3_allow_blocking_false_keeps_blocking_and_does_not_count() -> None:
    """``allow_blocking=False``：阻塞条目**原样保留且不计数**，非阻塞条目照关。"""

    defects = [dict(OPEN_DEFECT), dict(INFO_DEFECT)]
    kept, count = rule_defects.resolve_defects(
        defects, allow_blocking=False, by="user", note="确认规则时视为已认可该缺陷"
    )
    assert count == 1, "只允许关闭 1 条非阻塞缺陷"
    blocking, info = kept
    # 原样保留：逐键相等（不新增/不删除任何字段）
    assert blocking == OPEN_DEFECT
    assert "resolution" not in blocking
    assert "resolved_at" not in blocking
    assert "resolved_by" not in blocking
    assert "resolution_note" not in blocking
    assert info["resolution"] == "resolved"
    assert info["resolved_by"] == "user"
    # 输入不被就地修改
    assert "resolution" not in defects[0] and "resolution" not in defects[1]
    # 全阻塞 ⇒ 零计数、逐字节等于输入
    untouched, zero = rule_defects.resolve_defects(
        [dict(OPEN_DEFECT)], allow_blocking=False
    )
    assert zero == 0
    assert untouched == [OPEN_DEFECT]


def test_a4_allow_blocking_true_is_byte_identical_legacy_regression_lock() -> None:
    """``allow_blocking`` 默认 ``True`` ⇒ 旧调用方逐字节不变（回归锁）。"""

    defects = [dict(OPEN_DEFECT), dict(INFO_DEFECT), {"type": "x", "severity": "info"}]
    default_list, default_count = rule_defects.resolve_defects(defects, at=None)
    explicit_list, explicit_count = rule_defects.resolve_defects(
        defects, allow_blocking=True, at=None
    )
    assert default_count == 3 and explicit_count == 3
    assert default_list == explicit_list
    for item in default_list:
        assert item["resolution"] == "resolved"
        assert item["resolved_by"] == rule_defects.RESOLVED_BY_CONFIRM
        assert item["resolution_note"] == rule_defects.CONFIRM_NOTE
    # 已处理的条目幂等（不重写时间戳/来源）
    stamped = [dict(default_list[0])]
    again, again_count = rule_defects.resolve_defects(stamped)
    assert again_count == 0 and again == stamped


def test_a5_mode_resolution_is_fail_closed(monkeypatch) -> None:
    """模式映射 fail-closed：空 / 非法 / Kill Switch / 读失败 ⇒ ``off``。"""

    from app.services import rule_dedup_v2

    key = LIFECYCLE_MODE_KEY
    assert rule_dedup_v2.resolve_legacy_dedup_mode(None) == "off"
    assert rule_dedup_v2.resolve_legacy_dedup_mode({}) == "off"
    assert rule_dedup_v2.resolve_legacy_dedup_mode({"flags": {key: ""}}) == "off"
    assert rule_dedup_v2.resolve_legacy_dedup_mode({"flags": {key: "nonsense"}}) == "off"
    assert rule_dedup_v2.resolve_legacy_dedup_mode({"flags": {key: "live"}}) == "off"
    assert rule_dedup_v2.resolve_legacy_dedup_mode({"flags": {key: "shadow"}}) == "shadow"
    for value in ("on", "canary"):
        assert rule_dedup_v2.resolve_legacy_dedup_mode({"flags": {key: value}}) == "live"
    assert (
        rule_dedup_v2.resolve_legacy_dedup_mode({"kill_switch": True, "flags": {key: "on"}})
        == "off"
    )

    # 读失败（服务层异常）⇒ off，绝不冒进
    from app.services import settings_service

    def _boom(*args, **kwargs):
        raise RuntimeError("settings read failed")

    monkeypatch.setattr(settings_service, "get_pipeline_flags", _boom)
    assert rule_service.lifecycle_mode(None, uuid.uuid4(), uuid.uuid4()) == "off"


def test_a6_axis_vocabulary_and_refusal_codes_are_closed() -> None:
    """四轴键与拒绝码是闭集（客户端可穷举；新码必须显式登记）。"""

    assert rule_service.AXIS_KEYS == ("status", "enabled", "defects")
    assert (rule_service.MODE_OFF, rule_service.MODE_SHADOW, rule_service.MODE_LIVE) == (
        "off",
        "shadow",
        "live",
    )
    source = (SERVICES_DIR / "rule_service.py").read_text(encoding="utf-8")
    for code in (
        "axis_write_blocked_by_open_defect",
        "rule_axis_keys_not_writable_in_live_mode",
        "batch_confirm_retired_in_live_mode",
        "execution_requires_published_version",
        "execution_disabled_by_published_version",
    ):
        assert f'"{code}"' in source, code
    # 零新 mode 键：本模块不自己解析开关，只经 resolve_detection_mode
    assert "get_setting(" not in source
    assert "resolve_detection_mode" in source


# ============================================================================
# B 组：服务层 —— 四轴逐轴 + 三档
# ============================================================================


def test_b1_accept_touches_only_status_and_confirmed_fields() -> None:
    """轴①：只改 ``status`` / ``confirmed_*``；``enabled`` / ``defects`` **逐字节不变**。"""

    area = realm("live")
    with session_for(area.tenant_id) as db:
        rule = make_rule(
            db, area.rule_set_id, status="pending", enabled=False, defects=[dict(OPEN_DEFECT)]
        )
        db.commit()
        rule_id = rule.id
        before = snapshot_columns(db, rule_id)
        out = rule_service.accept_rule(
            db, area.tenant_id, rule_id, confirmed_by="u-1"
        )
        db.commit()
        after = snapshot_columns(db, rule_id)
    assert out.rule.status == "confirmed"
    assert before["status"] == "pending" and after["status"] == "confirmed"
    assert after["confirmed_by"] == "u-1"
    assert after["confirmed_at"] is not None
    for key in ("enabled", "defects", "rule_text"):
        assert before[key] == after[key], key
    # 缺陷仍是"未处理"（轴③ 不会被轴① 顺带完成）
    payload = json.loads(after["defects"])
    assert payload and all("resolution" not in item for item in payload)


def test_b2_accept_is_idempotent() -> None:
    """轴①：已 confirmed ⇒ 不改任何字段（``confirmed_at`` / ``confirmed_by`` 保持原值）。"""

    area = realm("live")
    with session_for(area.tenant_id) as db:
        rule = make_rule(db, area.rule_set_id, status="pending", enabled=False)
        db.commit()
        first = rule_service.accept_rule(db, area.tenant_id, rule.id, confirmed_by="u-1")
        once = snapshot_columns(db, rule.id)
        second = rule_service.accept_rule(db, area.tenant_id, rule.id, confirmed_by="u-2")
        twice = snapshot_columns(db, rule.id)
    assert first.changed is True and second.changed is False
    assert first.rule.status == second.rule.status == "confirmed"
    assert once["confirmed_at"] == twice["confirmed_at"]
    assert twice["confirmed_by"] == "u-1", "幂等：后来的操作者不得覆盖首次接受者"
    assert once["updated_at"] == twice["updated_at"]


def test_b3_execution_enable_requires_published_version() -> None:
    """轴②：未投影的 legacy 行 409；投影且版本匹配 + 成员 enabled ⇒ 放行。"""

    area = realm("live")
    with session_for(area.tenant_id) as db:
        legacy = make_rule(db, area.rule_set_id, status="confirmed", enabled=False)
        db.commit()
        legacy_id = legacy.id
        with pytest.raises(rule_service.RuleAxisRefused) as excinfo:
            rule_service.set_rule_execution(db, area.tenant_id, legacy_id, enabled=True)
        assert excinfo.value.code == "execution_requires_published_version"
        assert excinfo.value.details["is_projected"] is False
        db.rollback()
        assert snapshot_columns(db, legacy_id)["enabled"] is False

        # 自建 published 版本 + 投影行（不调真实图）
        version, rule_no = published_projection(db, area.rule_set_id)
        revision_id = item_revision_id(db, version.id)
        projected = make_rule(
            db,
            area.rule_set_id,
            status="confirmed",
            enabled=False,
            provenance=projected_provenance(version, revision_id),
        )
        assert projected.rule_no == rule_no
        db.commit()
        projected_id = projected.id

        outcome = rule_service.set_rule_execution(db, area.tenant_id, projected_id, enabled=True)
        db.commit()
        assert outcome.enabled is True and outcome.changed is True
        assert snapshot_columns(db, projected_id)["enabled"] is True
        # 幂等
        again = rule_service.set_rule_execution(db, area.tenant_id, projected_id, enabled=True)
        db.commit()
        assert again.changed is False


def test_b4_execution_blocked_by_open_defect_then_info_allows() -> None:
    """⑤-a：``enabled=true`` 命中阻塞缺陷 ⇒ 409 + ``details.blocked[]``；降为 info ⇒ 放行。"""

    area = realm("live")
    with session_for(area.tenant_id) as db:
        version, _ = published_projection(db, area.rule_set_id)
        revision_id = item_revision_id(db, version.id)
        rule = make_rule(
            db,
            area.rule_set_id,
            status="confirmed",
            enabled=False,
            defects=[dict(OPEN_DEFECT), dict(INFO_DEFECT)],
            provenance=projected_provenance(version, revision_id),
        )
        db.commit()
        rule_id = rule.id
        before = snapshot_columns(db, rule_id)

        with pytest.raises(rule_service.RuleAxisRefused) as excinfo:
            rule_service.set_rule_execution(db, area.tenant_id, rule_id, enabled=True)
        assert excinfo.value.code == "axis_write_blocked_by_open_defect"
        blocked = excinfo.value.details["blocked"]
        assert [item["type"] for item in blocked] == ["boundary_overlap"]
        assert blocked[0]["severity"] == "error"
        # 整体零写入
        db.rollback()
        assert snapshot_columns(db, rule_id) == before

        # 判据只看 severity/type（**不靠人工白名单**）：降为 info 即放行
        rule_row = db.get(Rule, rule_id)
        rule_row.defects = [dict(INFO_DEFECT)]
        db.commit()
        outcome = rule_service.set_rule_execution(db, area.tenant_id, rule_id, enabled=True)
        db.commit()
        assert outcome.enabled is True


def test_b5_execution_disabled_by_published_version_item() -> None:
    """轴②：published 版本里该成员就是停用的 ⇒ 409（发新版本，不能手改投影行）。"""

    area = realm("live")
    with session_for(area.tenant_id) as db:
        version, _ = published_projection(db, area.rule_set_id, item_enabled=False)
        revision_id = item_revision_id(db, version.id)
        rule = make_rule(
            db,
            area.rule_set_id,
            status="confirmed",
            enabled=False,
            provenance=projected_provenance(version, revision_id),
        )
        db.commit()
        with pytest.raises(rule_service.RuleAxisRefused) as excinfo:
            rule_service.set_rule_execution(db, area.tenant_id, rule.id, enabled=True)
        assert excinfo.value.code == "execution_disabled_by_published_version"


def test_b6_execution_disable_is_always_allowed() -> None:
    """轴②：``enabled=false`` 恒放行（安全方向），无 published 版本也放行。"""

    area = realm("live")
    with session_for(area.tenant_id) as db:
        rule = make_rule(
            db, area.rule_set_id, status="pending", enabled=True, defects=[dict(OPEN_DEFECT)]
        )
        db.commit()
        outcome = rule_service.set_rule_execution(db, area.tenant_id, rule.id, enabled=False)
        db.commit()
        assert outcome.enabled is False and outcome.changed is True
        assert snapshot_columns(db, rule.id)["enabled"] is False


def test_b7_off_mode_is_byte_identical_legacy_behaviour() -> None:
    """**兼容锁**：``off`` 档逐字节旧行为（含 ``_accept_defects`` 与消解来源/说明）。"""

    area = realm("off")
    with session_for(area.tenant_id) as db:
        rule = make_rule(
            db,
            area.rule_set_id,
            status="pending",
            enabled=False,
            defects=[dict(OPEN_DEFECT), dict(INFO_DEFECT)],
        )
        db.commit()
        rule_id = rule.id
        out = rule_service.update_rule(
            db,
            area.tenant_id,
            rule_id,
            _rule_update(status="confirmed"),
            by_user_id=None,
        )
        db.commit()
        assert out is not None
        row = db.execute(select(Rule).where(Rule.id == rule_id)).scalars().one()
        assert row.status == "confirmed"
        assert row.confirmed_by == rule_defects.RESOLVED_BY_CONFIRM
        # 旧行为：PUT 只带 status ⇒ 不动 enabled（enabled 只在 payload 显式给出时才写）
        assert row.enabled is False
        for item in row.defects:
            assert item["resolution"] == "resolved"
            assert item["resolved_by"] == "user"
            assert item["resolution_note"] == rule_defects.CONFIRM_NOTE
            assert item["type"] in {OPEN_DEFECT["type"], INFO_DEFECT["type"]}
        assert (
            rule_service.shadow_refusals(
                db, area.tenant_id, rule_id, keys={"status"}
            )
            == []
        ), "off 档不上报 would_refuse"

        # 旧行为：PUT enabled=true（规则已 confirmed）⇒ 启用 + 消解缺陷
        out2 = rule_service.update_rule(
            db, area.tenant_id, rule_id, _rule_update(enabled=True)
        )
        db.commit()
        assert out2 is not None and out2.enabled is True
        assert (
            rule_service.shadow_refusals(
                db, area.tenant_id, rule_id, keys={"enabled"}
            )
            == []
        )
        # 旧行为：批量确认 = status + enabled + 缺陷全关（三轴一次写完）
        with session_for(area.tenant_id) as db2:
            second = make_rule(
                db2,
                area.rule_set_id,
                status="pending",
                enabled=False,
                defects=[dict(OPEN_DEFECT)],
            )
            db2.commit()
            second_id = second.id
            count = rule_service.confirm_rules_batch(
                db2, area.tenant_id, area.rule_set_id, "u-off", [second_id]
            )
            assert count.confirmed == 1 and count.mode == "off"
            assert count.would_refuse == ()
            row2 = db2.execute(select(Rule).where(Rule.id == second_id)).scalars().one()
            assert row2.status == "confirmed" and row2.enabled is True
            assert row2.defects[0]["resolution"] == "resolved"
            assert row2.defects[0]["resolved_by"] == "u-off"


def test_b8_live_put_rejects_axis_keys_with_zero_writes() -> None:
    """``live`` 档 PUT 三键一律 409 且**整体零写入**（四个字段全不变）。"""

    area = realm("live")
    for payload_kwargs in (
        {"status": "confirmed"},
        {"enabled": True},
        {"defects": [dict(INFO_DEFECT)]},
    ):
        with session_for(area.tenant_id) as db:
            rule = make_rule(
                db,
                area.rule_set_id,
                status="pending",
                enabled=False,
                defects=[dict(INFO_DEFECT)],
            )
            db.commit()
            rule_id = rule.id
            before = snapshot_columns(db, rule_id)
            key = next(iter(payload_kwargs))
            with pytest.raises(rule_service.RuleAxisRefused) as excinfo:
                rule_service.update_rule(
                    db, area.tenant_id, rule_id, _rule_update(**payload_kwargs)
                )
            assert excinfo.value.code == "rule_axis_keys_not_writable_in_live_mode"
            assert excinfo.value.details["keys"] == [key]
            db.rollback()
            assert snapshot_columns(db, rule_id) == before, key


def test_b9_live_put_content_edit_still_works() -> None:
    """``live`` 档只拒轴键：文本 / 优先级等照常可改（不误伤内容编辑）。"""

    area = realm("live")
    with session_for(area.tenant_id) as db:
        rule = make_rule(db, area.rule_set_id, status="pending", defects=[dict(INFO_DEFECT)])
        db.commit()
        before = snapshot_columns(db, rule.id)
        out = rule_service.update_rule(
            db, area.tenant_id, rule.id, _rule_update(rule_text="改过的文本", priority=7)
        )
        db.commit()
        assert out is not None and out.rule_text == "改过的文本"
        after = snapshot_columns(db, rule.id)
        assert after["status"] == before["status"] == "pending"
        assert after["enabled"] == before["enabled"]
        assert after["defects"] == before["defects"], "改文本不得顺带关闭缺陷"


def test_b10_live_put_axis_keys_with_blocking_defect_reports_blocked() -> None:
    """⑤-a：命中阻塞缺陷时 PUT 的 409 带 ``details.blocked[]``（**不静默跳过**）。"""

    area = realm("live")
    with session_for(area.tenant_id) as db:
        rule = make_rule(
            db, area.rule_set_id, status="pending", defects=[dict(OPEN_DEFECT)]
        )
        db.commit()
        before = snapshot_columns(db, rule.id)
        with pytest.raises(rule_service.RuleAxisRefused) as excinfo:
            rule_service.update_rule(
                db,
                area.tenant_id,
                rule.id,
                _rule_update(rule_text="同时改文本与启用", enabled=True),
            )
        assert excinfo.value.code == "axis_write_blocked_by_open_defect"
        assert excinfo.value.details["keys"] == ["enabled"]
        assert len(excinfo.value.details["blocked"]) == 1
        db.rollback()
        assert snapshot_columns(db, rule.id) == before


def test_b11_live_batch_confirm_is_retired_with_zero_writes() -> None:
    """live 档批量确认 409 ``batch_confirm_retired_in_live_mode``，事务后四个字段全不变。"""

    area = realm("live")
    with session_for(area.tenant_id) as db:
        rules = [
            make_rule(
                db,
                area.rule_set_id,
                status="pending",
                enabled=False,
                defects=[dict(INFO_DEFECT)],
            )
            for _ in range(2)
        ]
        db.commit()
        before = {rule.id: snapshot_columns(db, rule.id) for rule in rules}
        with pytest.raises(rule_service.RuleAxisRefused) as excinfo:
            rule_service.confirm_rules_batch(
                db, area.tenant_id, area.rule_set_id, "u-1", None
            )
        assert excinfo.value.code == "batch_confirm_retired_in_live_mode"
        db.rollback()
        for rule_id, snapshot in before.items():
            assert snapshot_columns(db, rule_id) == snapshot


def test_b12_shadow_writes_identically_to_off_but_reports_would_refuse() -> None:
    """``shadow``：落库仍是旧行为（与 off 逐字节相同），只多上报 ``would_refuse[]``。"""

    area = realm("shadow")
    with session_for(area.tenant_id) as db:
        rule = make_rule(
            db,
            area.rule_set_id,
            status="pending",
            enabled=False,
            defects=[dict(OPEN_DEFECT), dict(INFO_DEFECT)],
        )
        db.commit()
        outcome = rule_service.confirm_rules_batch(
            db, area.tenant_id, area.rule_set_id, "u-shadow", [rule.id]
        )
        assert outcome.confirmed == 1 and outcome.mode == "shadow"
        row = db.execute(select(Rule).where(Rule.id == rule.id)).scalars().one()
        # 写行为与 off 完全相同：缺陷全部被标记 resolved，规则被启用
        assert row.status == "confirmed" and row.enabled is True
        assert all(item["resolution"] == "resolved" for item in row.defects)
        assert [item["resolved_by"] for item in row.defects] == ["u-shadow", "u-shadow"]
        # 只读上报：切到 live 会被拒在哪
        assert len(outcome.would_refuse) == 1
        entry = outcome.would_refuse[0]
        assert entry["rule_id"] == str(rule.id)
        assert entry["code"] == "axis_write_blocked_by_open_defect"
        assert [item["type"] for item in entry["blocked"]] == ["boundary_overlap"]


def test_b13_shadow_update_rule_reports_would_refuse_and_writes_like_off(api_client) -> None:
    """``shadow`` 的 PUT：加性 ``would_refuse``（只在变更响应上）+ 落库与 off 相同。"""

    area, admin, _viewer, rule_id = api_realm("shadow", with_rule=False)
    with session_for(area.tenant_id) as db:
        rule = make_rule(
            db, area.rule_set_id, status="pending", defects=[dict(OPEN_DEFECT)]
        )
        db.commit()
        rule_id = rule.id
        # 服务层：只读上报必须在写入之前取（写完之后旧链路已把缺陷标记为 resolved）
        refusals = rule_service.shadow_refusals(
            db, area.tenant_id, rule_id, keys={"status"}
        )
        assert len(refusals) == 1
        assert refusals[0]["code"] == "axis_write_blocked_by_open_defect"
        assert refusals[0]["blocked"][0]["severity"] == "error"
        assert refusals[0]["keys"] == ["status"]

    response = api_client.put(
        f"/api/rules/{rule_id}",
        headers=auth_headers(api_client, admin),
        json={"status": "confirmed"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["would_refuse"]) == 1
    assert body["would_refuse"][0]["code"] == "axis_write_blocked_by_open_defect"
    with session_for(area.tenant_id) as db:
        row = db.execute(select(Rule).where(Rule.id == rule_id)).scalars().one()
        assert row.defects[0]["resolution"] == "resolved", "shadow 的落库仍是旧行为"
        assert row.status == "confirmed" and row.enabled is False
    # 非轴键的 PUT 不产生上报（live 也不会拒它）
    other = api_client.put(
        f"/api/rules/{rule_id}",
        headers=auth_headers(api_client, admin),
        json={"rule_text": "只改文本"},
    )
    assert other.status_code == 200 and other.json()["would_refuse"] == []


def test_b14_projected_row_hand_edit_409_and_field_drift_does_not_grow() -> None:
    """Q2 / E2.7：投影行手改 409，且 ``field_drift`` **不增**（投影不可反向成为事实源）。"""

    area = realm("live")
    with session_for(area.tenant_id) as db:
        version, _ = published_projection(db, area.rule_set_id)
        revision_id = item_revision_id(db, version.id)
        rule = make_rule(
            db,
            area.rule_set_id,
            status="confirmed",
            enabled=True,
            provenance=projected_provenance(version, revision_id),
        )
        db.commit()
        rule_id = rule.id
        version_id = version.id
        before_drift = _drift_kinds(db, area.tenant_id, version_id)
        before = snapshot_columns(db, rule_id)
        with pytest.raises(rule_service.RuleAxisRefused):
            rule_service.update_rule(
                db, area.tenant_id, rule_id, _rule_update(enabled=False)
            )
        db.rollback()
        assert snapshot_columns(db, rule_id) == before
        assert _drift_kinds(db, area.tenant_id, version_id) == before_drift


def test_b15_live_api_create_rejects_confirmed_status_and_defects() -> None:
    """``live`` 档 API 创建闸门：拒收 ``status=='confirmed'`` 与非空 ``defects``（零写入）。

    闸门在 **API 入口**（``assert_creation_axes_allowed``）而非 ``create_rule``：导入链路创建
    "无实质缺陷 ⇒ 自动确认"的规则是系统导入语义，不能被人的接受闸门误伤（见 B15b）。
    """

    from app.schemas.rule import RuleCreate

    area = realm("live")
    with session_for(area.tenant_id) as db:
        count_before = db.execute(
            select(func.count()).where(Rule.rule_set_id == area.rule_set_id)
        ).scalar_one()
        with pytest.raises(rule_service.RuleAxisRefused) as excinfo:
            rule_service.assert_creation_axes_allowed(
                db,
                area.tenant_id,
                area.rule_set_id,
                RuleCreate(rule_text="新规则", status="confirmed"),
            )
        assert excinfo.value.code == "rule_axis_keys_not_writable_in_live_mode"
        assert excinfo.value.details["keys"] == ["status"]
        with pytest.raises(rule_service.RuleAxisRefused) as excinfo2:
            rule_service.assert_creation_axes_allowed(
                db,
                area.tenant_id,
                area.rule_set_id,
                RuleCreate(rule_text="新规则", defects=[dict(OPEN_DEFECT)]),
            )
        assert excinfo2.value.code == "axis_write_blocked_by_open_defect"
        assert excinfo2.value.details["keys"] == ["defects"]
        count_after = db.execute(
            select(func.count()).where(Rule.rule_set_id == area.rule_set_id)
        ).scalar_one()
        assert count_after == count_before, "拒绝必须整体零写入（不占流水号）"
        assert (
            db.execute(
                select(RuleSet.next_rule_no).where(RuleSet.id == area.rule_set_id)
            ).scalar_one()
            == 1
        )


def test_b15b_live_does_not_break_the_import_chain_creation_path() -> None:
    """导入链路的 ``create_rule`` 不被人的接受闸门误伤（Q7：导入链路是 live 的合法写者）。"""

    from app.schemas.rule import RuleCreate

    area = realm("live")
    with session_for(area.tenant_id) as db:
        out = rule_service.create_rule(
            db,
            area.tenant_id,
            area.rule_set_id,
            # 导入链路的形态：无实质缺陷 ⇒ 自动确认 + 关闭提示类缺陷
            RuleCreate(rule_text="导入链路规则", status="confirmed", defects=[dict(INFO_DEFECT)]),
        )
        assert out.status == "confirmed"
        assert out.defects[0].resolution == "resolved"
        assert out.defects[0].resolved_by == rule_defects.RESOLVED_BY_CONFIRM
        assert "would_refuse" not in out.model_dump(), (
            "设计选择：上报只属于变更响应；RuleOut 是 GET/导入链路的资源契约"
            "（不是兼容性被迫——见报告偏离①的更正）"
        )


def test_b16_defect_summary_gains_additive_keys_only() -> None:
    """``defect-summary`` 加性键：旧六键名与语义不变，新增 mode / shadow / published 身份。"""

    area = realm("live")
    with session_for(area.tenant_id) as db:
        make_rule(db, area.rule_set_id, status="pending", defects=[dict(OPEN_DEFECT)])
        version, _ = published_projection(db, area.rule_set_id)
        db.commit()
        summary = rule_service.get_defect_summary(db, area.tenant_id, area.rule_set_id)
        version_id = version.id
    legacy = {"total_rules", "healthy", "conflict", "error", "warning", "info"}
    assert legacy <= set(summary)
    assert summary["total_rules"] == (
        summary["healthy"]
        + summary["conflict"]
        + summary["error"]
        + summary["warning"]
        + summary["info"]
    )
    assert summary["mode"] == "live"
    assert summary["shadow"] is False
    assert summary["published_version_id"] == str(version_id)
    assert summary["published_version_no"] == 1
    assert set(summary) - legacy == {
        "mode",
        "shadow",
        "published_version_id",
        "published_version_no",
    }


# ============================================================================
# C 组：API 契约
# ============================================================================


@dataclass(frozen=True)
class ApiAuth:
    session_token: str
    csrf_token: str
    user_id: uuid.UUID
    tenant_id: uuid.UUID
    email: str


def make_api_auth(tenant_id: uuid.UUID, role: str, email: str) -> ApiAuth:
    from app.auth.security import hash_password, new_token
    from app.auth.session_tokens import session_token_hash

    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with session_for(tenant_id) as db:
        user = UserAccount(
            name=f"{role} 四轴测试",
            email_normalized=email,
            phone_e164=f"+86138{uuid.uuid4().int % 100_000_000:08d}",
            password_hash=hash_password("DocGraph2026"),
            email_verified_at=now,
        )
        db.add(user)
        db.flush()
        db.add(TenantMembership(tenant_id=tenant_id, user_id=user.id, role=role, status="active"))
        db.flush()
        raw_session, _ = new_token()
        raw_csrf, csrf_hash = new_token()
        db.add(
            AuthSession(
                user_id=user.id,
                tenant_id=tenant_id,
                token_hash=session_token_hash(raw_session),
                csrf_hash=csrf_hash,
                expires_at=now + timedelta(hours=12),
                idle_expires_at=now + timedelta(hours=2),
            )
        )
        db.commit()
        return ApiAuth(
            session_token=raw_session,
            csrf_token=raw_csrf,
            user_id=user.id,
            tenant_id=tenant_id,
            email=email,
        )


@pytest.fixture(scope="module")
def api_client(world: World):  # noqa: F811
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:
        yield client


def auth_headers(client, auth: ApiAuth) -> dict[str, str]:
    client.cookies.clear()
    client.cookies.set("docgraph_session", auth.session_token)
    return {"X-CSRF-Token": auth.csrf_token}


def api_realm(mode: str, *, with_rule: bool = True, defects: list[dict] | None = None):
    """API 用例的独立世界：(域, 管理员, 只读成员, 规则)。"""

    area = realm(mode)
    admin = make_api_auth(area.tenant_id, "tenant_admin", f"e64-admin-{uuid.uuid4().hex[:6]}@x.com")
    viewer = make_api_auth(area.tenant_id, "viewer", f"e64-view-{uuid.uuid4().hex[:6]}@x.com")
    rule_id = None
    if with_rule:
        with session_for(area.tenant_id) as db:
            rule = make_rule(
                db,
                area.rule_set_id,
                status="pending",
                enabled=False,
                defects=[dict(item) for item in (defects or [])],
            )
            db.commit()
            rule_id = rule.id
    return area, admin, viewer, rule_id


def test_c1_accept_endpoint_contract(api_client) -> None:
    """轴① 端点：403（无权限）/ 404 / 幂等 ``changed=false``。"""

    area, admin, viewer, rule_id = api_realm("live")
    assert rule_id is not None
    url = f"/api/rules/{rule_id}/accept"

    denied = api_client.post(url, headers=auth_headers(api_client, viewer))
    assert denied.status_code == 403, denied.text

    missing = api_client.post(
        f"/api/rules/{uuid.uuid4()}/accept", headers=auth_headers(api_client, admin)
    )
    assert missing.status_code == 404, missing.text

    first = api_client.post(url, headers=auth_headers(api_client, admin))
    assert first.status_code == 200, first.text
    payload = first.json()
    assert payload["status"] == "confirmed"
    assert payload["changed"] is True
    assert payload["axes"] == {
        "content": "accepted",
        "execution": "unchanged",
        "defects": "unchanged",
    }
    with session_for(area.tenant_id) as db:
        row = db.get(Rule, rule_id)
        assert row.enabled is False and all(
            "resolution" not in item for item in row.defects
        )

    second = api_client.post(url, headers=auth_headers(api_client, admin))
    assert second.status_code == 200
    assert second.json()["confirmed_at"] == payload["confirmed_at"]
    assert second.json()["changed"] is False, "幂等：第二次不得报告 changed=true"
    assert second.json()["confirmed_by"] == payload["confirmed_by"]


def test_c2_execution_endpoint_three_codes(api_client) -> None:
    """轴② 端点三个 409 码逐字 + ``enabled=false`` 恒放行。"""

    area, admin, _viewer, _rule_id = api_realm("live", with_rule=False)
    headers = auth_headers(api_client, admin)
    with session_for(area.tenant_id) as db:
        legacy = make_rule(db, area.rule_set_id, status="confirmed", enabled=False)
        version, _ = published_projection(db, area.rule_set_id)
        revision_id = item_revision_id(db, version.id)
        blocked_rule = make_rule(
            db,
            area.rule_set_id,
            status="confirmed",
            enabled=False,
            defects=[dict(OPEN_DEFECT)],
            provenance=projected_provenance(version, revision_id),
        )
        ok_rule = make_rule(
            db,
            area.rule_set_id,
            status="confirmed",
            enabled=False,
            provenance=projected_provenance(version, revision_id),
        )
        db.commit()
        legacy_id, blocked_id, ok_id = legacy.id, blocked_rule.id, ok_rule.id

    # ① 未投影行
    response = api_client.post(
        f"/api/rules/{legacy_id}/execution", headers=headers, json={"enabled": True}
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["error"] == "execution_requires_published_version"

    # ② 投影但命中阻塞缺陷（blocked[] 逐条在场）
    response = api_client.post(
        f"/api/rules/{blocked_id}/execution", headers=headers, json={"enabled": True}
    )
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "axis_write_blocked_by_open_defect"
    assert [item["type"] for item in detail["details"]["blocked"]] == ["boundary_overlap"]

    # 放行：投影 + 版本匹配 + 成员 enabled
    response = api_client.post(
        f"/api/rules/{ok_id}/execution", headers=headers, json={"enabled": True}
    )
    assert response.status_code == 200, response.text
    assert response.json()["enabled"] is True

    # enabled=false 恒放行（哪怕命中阻塞缺陷）
    response = api_client.post(
        f"/api/rules/{blocked_id}/execution", headers=headers, json={"enabled": False}
    )
    assert response.status_code == 200, response.text
    assert response.json()["enabled"] is False

    # ③ published 版本成员自身停用（**独立规则集**：每个规则集只允许一个 published 版本）
    area2, admin2, _viewer2, _rid2 = api_realm("live", with_rule=False)
    with session_for(area2.tenant_id) as db:
        disabled_version, _ = published_projection(db, area2.rule_set_id, item_enabled=False)
        disabled_revision = item_revision_id(db, disabled_version.id)
        disabled_rule = make_rule(
            db,
            area2.rule_set_id,
            status="confirmed",
            enabled=False,
            provenance=projected_provenance(disabled_version, disabled_revision),
        )
        db.commit()
        disabled_id = disabled_rule.id
    response = api_client.post(
        f"/api/rules/{disabled_id}/execution",
        headers=auth_headers(api_client, admin2),
        json={"enabled": True},
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["error"] == "execution_disabled_by_published_version"


def test_c3_confirm_is_deprecated_mechanically(api_client) -> None:
    """deprecated **可机械断言**：OpenAPI ``deprecated is True`` + 响应四头。"""

    from app.main import app

    openapi = app.openapi()
    assert openapi["paths"]["/api/rules/confirm"]["post"]["deprecated"] is True

    area, admin, _viewer, rule_id = api_realm("off", with_rule=False)
    with session_for(area.tenant_id) as db:
        rule = make_rule(db, area.rule_set_id, status="pending", enabled=False)
        db.commit()
        rule_id = rule.id
    response = api_client.post(
        f"/api/rules/confirm?rule_set_id={area.rule_set_id}",
        headers=auth_headers(api_client, admin),
        json={"ids": [str(rule_id)]},
    )
    assert response.status_code == 200, response.text
    for header in ("Deprecation", "Sunset", "Link", "Warning"):
        assert header in response.headers, header
    assert response.headers["Deprecation"] == "true"
    assert "successor-version" in response.headers["Link"]
    body = response.json()
    assert body["deprecated"] is True
    assert body["successors"] == [
        "POST /api/rules/{rule_id}/accept",
        "POST /api/rules/{rule_id}/execution",
    ]
    assert body["mode"] == "off" and body["would_refuse"] == []


def test_c4_confirm_live_is_409_with_deprecation_headers(api_client) -> None:
    """live 档该端点直接 409（不再假装一次做完四轴），四个头仍在场。"""

    area, admin, _viewer, rule_id = api_realm("live", with_rule=False)
    with session_for(area.tenant_id) as db:
        rule = make_rule(db, area.rule_set_id, status="pending", defects=[dict(OPEN_DEFECT)])
        db.commit()
        rule_id = rule.id
        before = snapshot_columns(db, rule_id)
    response = api_client.post(
        f"/api/rules/confirm?rule_set_id={area.rule_set_id}",
        headers=auth_headers(api_client, admin),
        json={"ids": [str(rule_id)]},
    )
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["error"] == "batch_confirm_retired_in_live_mode"
    assert detail["details"]["blocked"][0]["type"] == "boundary_overlap"
    assert response.headers["Deprecation"] == "true"
    with session_for(area.tenant_id) as db:
        assert snapshot_columns(db, rule_id) == before


def test_c5_defect_summary_api_is_additive(api_client) -> None:
    """API 面 ``defect-summary``：旧六键在场且自洽，新键加性。"""

    area, admin, _viewer, rule_id = api_realm("shadow", with_rule=False)
    with session_for(area.tenant_id) as db:
        make_rule(db, area.rule_set_id, status="pending", defects=[dict(OPEN_DEFECT)])
        db.commit()
    response = api_client.get(
        f"/api/rules/defect-summary?rule_set_id={area.rule_set_id}",
        headers=auth_headers(api_client, admin),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    legacy = {"total_rules", "healthy", "conflict", "error", "warning", "info"}
    assert legacy <= set(body)
    assert body["total_rules"] == sum(body[key] for key in legacy - {"total_rules"})
    assert body["mode"] == "shadow" and body["shadow"] is True
    assert body["published_version_id"] is None
    assert body["published_version_no"] is None


def test_c6_live_axis_endpoints_never_touch_defects(api_client) -> None:
    """live 档穷举端点：``defects`` 逐字节零变化（含 accept / execution 放行路径）。"""

    area, admin, _viewer, _rule_id = api_realm("live", with_rule=False)
    headers = auth_headers(api_client, admin)
    with session_for(area.tenant_id) as db:
        version, _ = published_projection(db, area.rule_set_id)
        revision_id = item_revision_id(db, version.id)
        rules = {
            "pending": make_rule(
                db,
                area.rule_set_id,
                status="pending",
                enabled=False,
                defects=[dict(INFO_DEFECT)],
            ),
            "projected": make_rule(
                db,
                area.rule_set_id,
                status="confirmed",
                enabled=False,
                defects=[dict(INFO_DEFECT)],
                provenance=projected_provenance(version, revision_id),
            ),
        }
        db.commit()
        ids = {key: row.id for key, row in rules.items()}
        before = {key: snapshot_columns(db, rule_id) for key, rule_id in ids.items()}

    calls = [
        ("post", f"/api/rules/{ids['pending']}/accept", None),
        ("put", f"/api/rules/{ids['pending']}", {"rule_text": "改文本"}),
        ("put", f"/api/rules/{ids['pending']}", {"status": "confirmed"}),
        ("put", f"/api/rules/{ids['projected']}", {"enabled": True}),
        ("post", f"/api/rules/confirm?rule_set_id={area.rule_set_id}", {"ids": [str(ids['pending'])]}),
        ("post", f"/api/rules/{ids['projected']}/execution", {"enabled": False}),
    ]
    for method, url, body in calls:
        response = getattr(api_client, method)(url, headers=headers, json=body)
        assert response.status_code in (200, 409), (url, response.status_code, response.text)
    with session_for(area.tenant_id) as db:
        for key, rule_id in ids.items():
            after = snapshot_columns(db, rule_id)
            assert after["defects"] == before[key]["defects"], key


# ============================================================================
# D 组：Finding 侧（⑤-b + waiver 第 5 要素）
# ============================================================================

RATIONALE: dict[str, Any] = {"summary": "人工复核后确认该冲突属于误报（理由足够长）"}


def _make_finding(db, rule_set, *, blocking: bool, run=None, status: str | None = None):
    from rule_lifecycle_world import make_finding

    run = run or make_run(db, rule_set)
    extra = {"status": status} if status is not None else {}
    return make_finding(
        db,
        rule_set,
        run,
        blocking=blocking,
        finding_type="conflict",
        reason_code="boundary_overlap",
        severity="error" if blocking else "info",
        **extra,
    )


def _resolution_count(db, tenant_id: uuid.UUID, finding_id: uuid.UUID) -> int:
    from app.models import FindingResolution

    return int(
        db.execute(
            select(func.count()).where(
                FindingResolution.tenant_id == tenant_id,
                FindingResolution.finding_id == finding_id,
            )
        ).scalar_one()
    )


def test_d1_blocking_policy_closed_set() -> None:
    """``blocking_policy`` 是闭集；``verified_only`` 的豁免集**为空**（R6 的机械登记）。"""

    from app.services import rule_lifecycle_service as lcs

    assert lcs.BLOCKING_POLICIES == ("allow", "verified_only")
    assert lcs.BLOCKING_POLICY_ALLOW == "allow"
    assert lcs.BLOCKING_POLICY_VERIFIED_ONLY == "verified_only"
    assert lcs.BLOCKING_POLICY_EXEMPT_ACTIONS == (), (
        "空集是有意的：resolve_finding 的 5 个动作都是关闭类；唯一出口是 waiver"
    )
    with session_for() as db:
        with pytest.raises(lcs.LifecycleValidationError) as excinfo:
            lcs.resolve_finding(
                db,
                tenant_id=uuid.uuid4(),
                finding_id=uuid.uuid4(),
                action="reject",
                rationale=RATIONALE,
                resolver_type="human",
                resolver_id="a@b.com",
                actor_user_id=uuid.uuid4(),
                blocking_policy="nonsense",
            )
        assert excinfo.value.code == "blocking_policy_invalid"


def test_d2_verified_only_refuses_blocking_with_zero_resolution_rows() -> None:
    """⑤-b：``verified_only`` 拒 blocking（**零 ``FindingResolution`` 行**）／放行 non-blocking。"""

    from app.services import rule_lifecycle_service as lcs

    area = realm("live")
    actor = realm_actor(area.tenant_id)
    with session_for(area.tenant_id) as db:
        rule_set = db.get(RuleSet, area.rule_set_id)
        blocking = _make_finding(db, rule_set, blocking=True)
        safe = _make_finding(db, rule_set, blocking=False)
        db.commit()
        blocking_id, safe_id = blocking.id, safe.id

        with pytest.raises(lcs.LifecycleValidationError) as excinfo:
            lcs.resolve_finding(
                db,
                tenant_id=area.tenant_id,
                finding_id=blocking_id,
                action="reject",
                rationale=RATIONALE,
                resolver_type="human",
                resolver_id="u@example.com",
                actor_user_id=actor,
                reason_code="human_rejected",
                blocking_policy="verified_only",
            )
        assert excinfo.value.code == "blocking_finding_requires_waiver_or_verified_resolution"
        assert excinfo.value.details["blocking"] is True
        assert excinfo.value.details["exempt_actions"] == []
        assert _resolution_count(db, area.tenant_id, blocking_id) == 0, "零处置行"
        db.rollback()

        # non-blocking 照常放行
        result = lcs.resolve_finding(
            db,
            tenant_id=area.tenant_id,
            finding_id=safe_id,
            action="reject",
            rationale=RATIONALE,
            resolver_type="human",
            resolver_id="u@example.com",
            actor_user_id=actor,
            reason_code="human_rejected",
            blocking_policy="verified_only",
        )
        assert result.status == "rejected"
        assert _resolution_count(db, area.tenant_id, safe_id) == 1


def test_d3_default_policy_is_byte_identical_allow() -> None:
    """默认 ``blocking_policy="allow"``：blocking Finding 仍可被关闭（**逐字节旧行为**）。"""

    from app.services import rule_lifecycle_service as lcs

    area = realm("live")
    actor = realm_actor(area.tenant_id)
    with session_for(area.tenant_id) as db:
        rule_set = db.get(RuleSet, area.rule_set_id)
        finding = _make_finding(db, rule_set, blocking=True)
        db.commit()
        result = lcs.resolve_finding(
            db,
            tenant_id=area.tenant_id,
            finding_id=finding.id,
            action="accept_auto_fix",
            rationale=RATIONALE,
            resolver_type="human",
            resolver_id="u@example.com",
            actor_user_id=actor,
            # 不传 blocking_policy ⇒ 默认 allow
        )
        assert result.status == "human_resolved"
        assert _resolution_count(db, area.tenant_id, finding.id) == 1
        assert finding.status == "human_resolved"


def test_d4_waiver_fifth_element_live_requires_expiry() -> None:
    """第 5 要素：live 档无 ``expires_at`` ⇒ 409；``off`` 同载荷 ⇒ 200（兼容锁）。"""

    from app.services import rule_lifecycle_service as lcs

    for mode, expect_ok in (("live", False), ("off", True)):
        area = realm(mode)
        actor = realm_actor(area.tenant_id)
        with session_for(area.tenant_id) as db:
            rule_set = db.get(RuleSet, area.rule_set_id)
            finding = _make_finding(db, rule_set, blocking=True)
            db.commit()
            finding_id = finding.id
            applicability = {
                "scope": "finding",
                "rule_set_id": str(area.rule_set_id),
                "target_kind": finding.target_kind,
                "target_refs": [finding.target_ref],
            }
            kwargs = dict(
                tenant_id=area.tenant_id,
                finding_id=finding_id,
                rationale=RATIONALE,
                applicability=applicability,
                resolver_type="human",
                resolver_id="u@example.com",
                actor_user_id=actor,
                mode=mode,
            )
            if expect_ok:
                result = lcs.waive_finding(db, **kwargs)
                assert result.status == "waived"
                assert _resolution_count(db, area.tenant_id, finding_id) == 1
                continue
            with pytest.raises(lcs.LifecycleValidationError) as excinfo:
                lcs.waive_finding(db, **kwargs)
            assert excinfo.value.code == "waiver_requires_expiry"
            assert excinfo.value.details["scope"] == "finding"
            assert _resolution_count(db, area.tenant_id, finding_id) == 0, "零豁免行"
            db.rollback()
            # 补上有效期即放行（所有 scope 一律要求，不只是 rule_set 宽豁免）
            result = lcs.waive_finding(
                db, **{**kwargs, "applicability": {**applicability, "expires_at": _future_iso()}}
            )
            assert result.status == "waived"


def test_d5_expired_waiver_blocks_publish_gate() -> None:
    """第 5 要素**机械生效**：过期 waiver 让发布门报 ``waiver_expired`` 且 ``passed=False``。"""

    from app.services import rule_lifecycle_service as lcs

    area = realm("live")
    actor = realm_actor(area.tenant_id)
    with session_for(area.tenant_id) as db:
        rule_set = db.get(RuleSet, area.rule_set_id)
        run = make_run(db, rule_set)
        finding = _make_finding(db, rule_set, blocking=True, run=run)
        db.commit()
        run_id, finding_id = run.id, finding.id
        # 已过期（过去的时刻）：live 的第 5 要素允许给出 expires_at，只是它已经失效
        lcs.waive_finding(
            db,
            tenant_id=area.tenant_id,
            finding_id=finding_id,
            rationale=RATIONALE,
            applicability={
                "scope": "finding",
                "rule_set_id": str(area.rule_set_id),
                "target_kind": finding.target_kind,
                "target_refs": [finding.target_ref],
                "expires_at": _past_iso(),
            },
            resolver_type="human",
            resolver_id="u@example.com",
            actor_user_id=actor,
            mode="live",
        )
        db.commit()
        gate = lcs.evaluate_publish_gate(
            db,
            tenant_id=area.tenant_id,
            run_id=run_id,
            rule_set_id=area.rule_set_id,
            scope="run_only",
        )
    assert gate.passed is False
    assert "waiver_expired" in gate.violations
    assert finding_id in gate.waiver_missing_resolution_ids


def test_d6_inbox_allowed_actions_narrow_only_in_live() -> None:
    """收件箱：live 档 blocking 项 ``allowed_actions == ("waive",)``；off 档仍 6 动作。"""

    from app.services import exception_inbox_service as inbox

    for mode, expected in (("live", ("waive",)), ("off", inbox.FINDING_ACTIONS)):
        area = realm(mode)
        with session_for(area.tenant_id) as db:
            rule_set = db.get(RuleSet, area.rule_set_id)
            blocking = _make_finding(db, rule_set, blocking=True)
            safe = _make_finding(db, rule_set, blocking=False)
            db.commit()
            policy = inbox.blocking_policy_for(
                db, tenant_id=area.tenant_id, rule_set_id=area.rule_set_id
            )
            blocking_item = inbox._finding_item(blocking, blocking_policy=policy)
            safe_item = inbox._finding_item(safe, blocking_policy=policy)
        assert blocking_item.allowed_actions == expected, mode
        assert safe_item.allowed_actions == inbox.FINDING_ACTIONS, mode
    assert inbox.BLOCKING_FINDING_ACTIONS == ("waive",)
    # 默认策略（不传）恒为旧行为
    with session_for(area.tenant_id) as db:
        assert inbox._finding_item(safe).allowed_actions == inbox.FINDING_ACTIONS


def test_d8_inbox_projection_wires_blocking_policy_from_lifecycle_mode() -> None:
    """⑤-b **接线**取证：真的走 ``project_work_items``（不是只测 ``_finding_item`` 助手）。

    断言 live 档阻断项收敛为 ``("waive",)``、off 档仍是 6 动作，且非阻断项两档都 6 动作。
    """

    from app.services import exception_inbox_service as inbox

    seen: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
    for mode in ("live", "off"):
        area = realm(mode)
        with session_for(area.tenant_id) as db:
            rule_set = db.get(RuleSet, area.rule_set_id)
            blocking = _make_finding(db, rule_set, blocking=True)  # open + blocking ⇒ 入箱
            safe = _make_finding(db, rule_set, blocking=False, status="escalated")
            db.commit()
            blocking_id, safe_id = str(blocking.id), str(safe.id)
            snapshot = inbox.project_work_items(db, tenant_id=area.tenant_id, mode="on")
        by_finding = {
            str(item.source_ref.get("finding_id")): item
            for item in snapshot.items
            if item.source == "rule_finding"
        }
        assert blocking_id in by_finding and safe_id in by_finding, sorted(by_finding)
        seen[mode] = (
            by_finding[blocking_id].allowed_actions,
            by_finding[safe_id].allowed_actions,
        )

    assert seen["live"] == (("waive",), inbox.FINDING_ACTIONS)
    assert seen["off"] == (inbox.FINDING_ACTIONS, inbox.FINDING_ACTIONS)
    # 投影出来的动作面确实**随档位**变化（不是恒真）
    assert seen["live"][0] != seen["off"][0]


def test_d7_rule_findings_endpoint_409_in_live_only(api_client) -> None:
    """R5 登记的真实契约变更：``POST /api/rule-findings/{id}/resolve`` live 档对 blocking 409。"""

    from app.services import rule_lifecycle_service as lcs

    results: dict[str, Any] = {}
    for mode in ("live", "off"):
        area, admin, _viewer, _rid = api_realm(mode, with_rule=False)
        with session_for(area.tenant_id) as db:
            rule_set = db.get(RuleSet, area.rule_set_id)
            finding = _make_finding(db, rule_set, blocking=True)
            db.commit()
            finding_id = finding.id
        response = api_client.post(
            f"/api/rule-findings/{finding_id}/resolve",
            headers=auth_headers(api_client, admin),
            json={
                "action": "reject",
                "rationale": RATIONALE,
                "reason_code": "human_rejected",
            },
        )
        results[mode] = (response.status_code, response.json())
        with session_for(area.tenant_id) as db:
            assert _resolution_count(db, area.tenant_id, finding_id) == (
                1 if mode == "off" else 0
            )
    assert results["live"][0] == 409
    assert (
        results["live"][1]["detail"]["error"]
        == "blocking_finding_requires_waiver_or_verified_resolution"
    )
    assert results["live"][1]["detail"]["details"]["exempt_actions"] == []
    assert results["off"][0] == 200, "off 档契约不变（默认 allow）"
    assert lcs.BLOCKING_POLICY_EXEMPT_ACTIONS == ()


def _future_iso() -> str:
    return (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()


def _past_iso() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()


def test_c7_live_put_and_post_axis_gates_at_the_api(api_client) -> None:
    """API 面逐字：``PUT`` 拒收三键（409 两个码）／``POST`` 拒收两码；``off`` 档照旧。"""

    area, admin, _viewer, rule_id = api_realm("live", with_rule=False)
    headers = auth_headers(api_client, admin)
    codes: dict[str, Any] = {}

    with session_for(area.tenant_id) as db:
        plain = make_rule(db, area.rule_set_id, status="pending", defects=[dict(INFO_DEFECT)])
        blocked = make_rule(db, area.rule_set_id, status="pending", defects=[dict(OPEN_DEFECT)])
        db.commit()
        plain_id, blocked_id = plain.id, blocked.id

    for key, body in (
        ("status", {"status": "confirmed"}),
        ("enabled", {"enabled": True}),
        ("defects", {"defects": [dict(INFO_DEFECT)]}),
    ):
        response = api_client.put(
            f"/api/rules/{plain_id}", headers=headers, json=body
        )
        assert response.status_code == 409, (key, response.text)
        detail = response.json()["detail"]
        assert detail["error"] == "rule_axis_keys_not_writable_in_live_mode"
        assert detail["details"]["keys"] == [key]

    # 命中阻塞缺陷 ⇒ 换码 + blocked[]
    response = api_client.put(
        f"/api/rules/{blocked_id}", headers=headers, json={"enabled": True}
    )
    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "axis_write_blocked_by_open_defect"
    assert len(response.json()["detail"]["details"]["blocked"]) == 1

    # POST 两码
    created = api_client.post(
        f"/api/rules?rule_set_id={area.rule_set_id}",
        headers=headers,
        json={"rule_text": "新规则", "status": "confirmed"},
    )
    assert created.status_code == 409, created.text
    codes["post_status"] = created.json()["detail"]["error"]
    created2 = api_client.post(
        f"/api/rules?rule_set_id={area.rule_set_id}",
        headers=headers,
        json={"rule_text": "新规则", "defects": [dict(OPEN_DEFECT)]},
    )
    assert created2.status_code == 409, created2.text
    codes["post_defects"] = created2.json()["detail"]["error"]
    assert codes == {
        "post_status": "rule_axis_keys_not_writable_in_live_mode",
        "post_defects": "axis_write_blocked_by_open_defect",
    }

    # off 档照旧：同一载荷 201
    off_area, off_admin, _v, _r = api_realm("off", with_rule=False)
    ok = api_client.post(
        f"/api/rules?rule_set_id={off_area.rule_set_id}",
        headers=auth_headers(api_client, off_admin),
        json={"rule_text": "旧链路规则", "status": "confirmed"},
    )
    assert ok.status_code == 201, ok.text
    assert ok.json()["status"] == "confirmed"


# ============================================================================
# 植入探针反证（证明上面的断言不是恒真）
# ============================================================================

def test_probe_allow_blocking_false_has_teeth(tmp_path: Path) -> None:
    """探针：把 ``allow_blocking=False`` 分支摘掉 ⇒ A3 的断言必红。"""

    source = (SERVICES_DIR / "rule_defects.py").read_text(encoding="utf-8")
    mutated = source.replace(
        "if not allow_blocking and is_blocking_defect(defect):",
        "if False:  # 探针：分支被摘掉",
    )
    assert mutated != source
    namespace: dict[str, Any] = {"__name__": "rule_defects_probe"}
    probe_path = tmp_path / "rule_defects_probe.py"
    probe_path.write_text(mutated, encoding="utf-8")
    exec(compile(mutated, str(probe_path), "exec"), namespace)  # noqa: S102 - 只读探针
    probe_resolve = namespace["resolve_defects"]
    resolved, count = probe_resolve([dict(OPEN_DEFECT)], allow_blocking=False)
    assert count == 1, "探针下阻塞缺陷被关闭（= 真实实现的 count==0 才有牙）"
    assert resolved[0]["resolution"] == "resolved"


def test_probe_accept_defects_would_close_defects() -> None:
    """探针：live 闸门若被摘掉（直接走旧 ``_accept_defects``）⇒ defects 必变。"""

    area = realm("live")
    with session_for(area.tenant_id) as db:
        rule = make_rule(
            db, area.rule_set_id, status="pending", defects=[dict(OPEN_DEFECT)]
        )
        db.commit()
        before = json.dumps(rule.defects, ensure_ascii=False, sort_keys=True)
        rule_service._accept_defects(rule, by="probe")  # 旧链路（live 档绝不调用）
        after = json.dumps(rule.defects, ensure_ascii=False, sort_keys=True)
        db.rollback()
    assert after != before, "旧链路确实会改写 defects ⇒ 上面的零写入断言不是恒真"


def test_probe_axis_refusal_blocked_branch_is_load_bearing() -> None:
    """探针（**架构真实源码变体**）：把 ``_axis_refusal`` 的 ``if blocked:`` 摘掉 ⇒
    409 的 ``details.blocked[]`` 分支消失、码退化 —— 上面对该分支的断言不是恒真。
    """

    real = rule_service._axis_refusal(
        keys=["enabled"], blocking_defects=[dict(OPEN_DEFECT)]
    )
    assert real.code == "axis_write_blocked_by_open_defect"
    assert real.details["blocked"], "真实实现必须给出逐条 blocked[]"

    source = (SERVICES_DIR / "rule_service.py").read_text(encoding="utf-8")
    marker = '    if blocked:\n        return RuleAxisRefused(\n            "axis_write_blocked_by_open_defect",'
    assert marker in source, "探针锚点漂了：请同步更新探针"
    mutated = source.replace(marker, '    if False:  # 探针：blocked[] 分支被摘掉\n        return RuleAxisRefused(\n            "axis_write_blocked_by_open_defect",', 1)
    import types

    probe_name = f"app.services.rule_service_probe_{uuid.uuid4().hex[:8]}"
    module = types.ModuleType(probe_name)
    module.__package__ = "app.services"
    sys.modules[probe_name] = module  # @dataclass 需要模块在 sys.modules 里
    try:
        exec(  # noqa: S102 - 只读探针（真实源码变体）
            compile(mutated, "<rule_service_probe>", "exec"), module.__dict__
        )
        probe = module._axis_refusal(
            keys=["enabled"], blocking_defects=[dict(OPEN_DEFECT)]
        )
    finally:
        sys.modules.pop(probe_name, None)
    assert probe.code == "rule_axis_keys_not_writable_in_live_mode", (
        "摘掉分支后必须退化到'键不可写'码 —— 否则本探针恒真"
    )
    assert "blocked" not in probe.details


# ============================================================================
# E 组：跨仓 / 源码守卫
# ============================================================================


def test_e1_frozen_counts_unchanged() -> None:
    """冻结计数不得改：零新 mode 键 / 零新表 / 零新触发器 / 零新提示词键。"""

    from app.models.evidence import EVIDENCE_TABLES
    from app.models.rule_lifecycle import RULE_LIFECYCLE_TABLES
    from app.migrations import evidence_v2 as evidence_migration
    from app.services.rule_compiler_stages import COMPILER_PROMPT_KEYS
    from app.services.settings_service import MODE_KEYS

    assert len(MODE_KEYS) == 10
    assert LIFECYCLE_MODE_KEY in MODE_KEYS
    assert len(EVIDENCE_TABLES) == 10
    assert len(RULE_LIFECYCLE_TABLES) == 12
    assert len(evidence_migration.TRIGGER_SPECS) == 5
    assert len(evidence_migration.ALL_TRIGGER_SPECS) == 6
    assert len(COMPILER_PROMPT_KEYS) == 12


def test_e2_axis_columns_are_preexisting() -> None:
    """零 schema 迁移：轴落到**既有列**上（``rules`` 表不加列、不加 CHECK）。"""

    columns = {column.name for column in Rule.__table__.columns}
    assert {"status", "enabled", "defects", "confirmed_at", "confirmed_by", "provenance"} <= columns
    # 缺陷处理状态仍然是 JSONB 里的键，不是新列
    assert "resolution" not in columns
    assert "waiver_expires_at" not in columns
    assert not any(name.startswith("e64") for name in columns)


#: 模块级字符串集合（"人手维护的别名表/关键词表"的形态）→ 逐文件登记。
REGISTERED_STRING_COLLECTIONS: dict[str, set[str]] = {
    "services/rule_service.py": {"AXIS_KEYS"},
    "services/rule_defects.py": {
        "CONFLICT_TYPES",
        "BLOCKING_SEVERITIES",
        "BUCKETS",
        "SEVERITIES",
    },
    "routers/rules.py": set(),
    "schemas/rule.py": set(),
    # ----- C2 三文件（E6.4 复审补齐：新增中文常量/闭集也要在守卫内）-----
    "services/rule_lifecycle_service.py": {
        "__all__",
        "_AUDIT_TARGET_TYPES",
        "_AUDIT_TARGET_TYPE_BY_KIND",
        "_RUN_AUDIT_ACTIONS",
        "_RUN_CANCEL_REASONS",
        "_TRANSITION_TABLES",
        "AUDIT_METADATA_KEYS",
        "CANDIDATE_TERMINAL_STATUSES",
        "CANDIDATE_TRANSITIONS",
        "ENTITY_VOCABULARIES",
        "FINDING_REOPEN_REASONS",
        "FINDING_TRANSITIONS",
        "GATE_SCOPES",
        "INTERNAL_TRANSITIONS",
        "REJECT_REASON_CODES",
        "RESOLUTION_ACTION_TARGETS",
        "RUN_STATS_KEYS",
        "RUN_TERMINAL_STATUSES",
        "RUN_TRANSITIONS",
        "TERMINAL_STATUSES",
        "VERSION_STATS_KEYS",
        "VERSION_TERMINAL_STATUSES",
        "VERSION_TRANSITIONS",
    },
    "services/exception_inbox_service.py": {
        "__all__",
        "ATOMIC_BULK_SOURCES",
        "BLOCKING_FINDING_ACTIONS",
        "BULK_MODES",
        "DETERMINISTIC_REVALIDATE_SOURCES",
        "EVIDENCE_ACTIONS",
        "EVIDENCE_CONFLICT_STATUSES",
        "FIELD_BINDING_ACTIONS",
        "FIELD_BINDING_ACTIONS_WITH_UNDO",
        "FINDING_ACTIONS",
        "IMPACT_KEYS",
        "NINE_FIELDS",
        "ONTOLOGY_ACTIONS",
        "REVALIDATE_MODES",
        "REVIEW_ACTION_STATUS",
        "REVIEW_ACTIONS",
        "REVIEW_SOURCES",
        "REVIEW_VERDICTS",
        "RISK_LEVELS",
        "RISK_RANK",
        "WORK_ITEM_SOURCES",
        # E7.4 登记同步：挂起表常量删除（⑧ 有真生产者）⇒ 换成 ⑧ 的动作闭集。
        # 双向登记表仍然要求"未登记的新集合报红"（判据没有放宽）。
        "KNOWLEDGE_PROMOTION_ACTIONS",
    },
    "routers/rule_versions.py": set(),
}
#: 允许存在的**模块级中文串**（`(file, name) -> 字面量`）：既有的"消解说明"文案，
#: 会被逐字写进 ``defects[].resolution_note``，因此不得改写、也不得新增同类常量。
REGISTERED_MODULE_LEVEL_CJK: dict[tuple[str, str], str] = {
    ("services/rule_defects.py", "CONFIRM_NOTE"): "确认规则时视为已认可该缺陷",
    ("services/rule_defects.py", "AUTO_CONFIRM_NOTE"): "导入时无实质缺陷，自动确认并接受该提示",
    ("services/rule_defects.py", "CONFLICT_CLEARED_NOTE"): "冲突检测确认该冲突已消除",
    ("services/rule_defects.py", "MIGRATION_NOTE"): "历史数据：规则此前已确认启用，视为用户已认可",
}

_CJK = __import__("re").compile(r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")


def _literal_strings(node: py_ast.AST) -> list[str]:
    return [
        item.value
        for item in py_ast.walk(node)
        if isinstance(item, py_ast.Constant) and isinstance(item.value, str)
    ]


def module_string_collections(tree: py_ast.Module) -> dict[str, list[str]]:
    """模块级（顶层）字符串集合：``NAME = ("a", "b")`` / ``NAME = frozenset({"a"})``。"""

    _WRAPPERS = {"frozenset", "tuple", "list", "set"}
    found: dict[str, list[str]] = {}
    for node in tree.body:
        if not isinstance(node, (py_ast.Assign, py_ast.AnnAssign)):
            continue
        value = node.value
        if value is None:
            continue
        if (
            isinstance(value, py_ast.Call)
            and isinstance(value.func, py_ast.Name)
            and value.func.id in _WRAPPERS
            and len(value.args) == 1
        ):
            value = value.args[0]
        if not isinstance(value, (py_ast.Tuple, py_ast.List, py_ast.Set, py_ast.Dict)):
            continue
        if isinstance(value, py_ast.Dict):
            strings = [
                item.value
                for item in value.keys
                if isinstance(item, py_ast.Constant) and isinstance(item.value, str)
            ]
        else:
            strings = _literal_strings(value)
        if not strings:
            continue
        targets = node.targets if isinstance(node, py_ast.Assign) else [node.target]
        for target in targets:
            if isinstance(target, py_ast.Name):
                found[target.id] = strings
    return found


def module_level_string_constants(tree: py_ast.Module) -> dict[str, str]:
    found: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, (py_ast.Assign, py_ast.AnnAssign)):
            value = node.value
            if isinstance(value, py_ast.Constant) and isinstance(value.value, str):
                targets = node.targets if isinstance(node, py_ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, py_ast.Name):
                        found[target.id] = value.value
    return found


def vocabulary_violations(path: Path, rel: str) -> dict[str, list[str]]:
    """守卫本体（**被真实文件与植入探针共用**，所以探针不再是自证）。

    返回 ``{"collections": [...], "cjk": [...], "unknown_file": [...]}``：
    未登记的模块级字符串集合 / 未登记或值变了的模块级中文常量 / 不在登记表里的文件。
    """

    tree = py_ast.parse(Path(path).read_text(encoding="utf-8"))
    registered = REGISTERED_STRING_COLLECTIONS.get(rel)
    declared = set(module_string_collections(tree))
    violations = {
        "collections": sorted(declared - (registered or set()))
        if registered is not None
        else sorted(declared),
        "cjk": sorted(
            name
            for name, value in module_level_string_constants(tree).items()
            if _CJK.search(value) and REGISTERED_MODULE_LEVEL_CJK.get((rel, name)) != value
        ),
        "unknown_file": [] if registered is not None else [rel],
    }
    if registered is not None and declared != registered:
        # 既报"新增"也报"消失"：登记表不得腐烂
        violations["collections"] = [
            f"-{name}" if name in registered else f"+{name}"
            for name in sorted(declared ^ registered)
        ]
    return violations


def test_e3_zero_business_vocabulary_in_touched_files(tmp_path: Path) -> None:
    """零业务词表：**7 个生产文件**（C1 四个 + C2 三个）的模块级字符串集合逐个登记、
    模块级中文常量按名/值冻结；植入探针走**同一个** ``vocabulary_violations``。
    """

    assert len(E64_PRODUCTION_FILES) == 7
    for path in E64_PRODUCTION_FILES:
        rel = str(Path(path).relative_to(APP_DIR)).replace(os.sep, "/")
        assert rel in REGISTERED_STRING_COLLECTIONS, f"新文件未登记: {rel}"
        violations = vocabulary_violations(Path(path), rel)
        assert violations == {"collections": [], "cjk": [], "unknown_file": []}, (rel, violations)

    # 探针①：中文关键词表（模块级集合）——必须被判违规
    probe = tmp_path / "probe_keywords.py"
    probe.write_text("KEYWORDS = ['价税合计', '部门负责人签字']\n", encoding="utf-8")
    hit = vocabulary_violations(probe, "routers/rules.py")
    assert hit["collections"] == ["+KEYWORDS"], hit

    # 探针②：英文别名表 + 关键词表（审查者证明过原守卫会漏检的形态）
    probe2 = tmp_path / "probe_alias.py"
    probe2.write_text(
        "ALIAS_MAP = {'价税合计': 'price_total', '税额': 'tax_amount'}\n"
        "FIELD_KEYWORDS = ('price_total', 'tax_amount')\n",
        encoding="utf-8",
    )
    assert vocabulary_violations(probe2, "schemas/rule.py")["collections"] == [
        "+ALIAS_MAP",
        "+FIELD_KEYWORDS",
    ]

    # 探针③：模块级中文常量（值被改写 ⇒ 也红；这正是"口径回潮"的形态）
    probe3 = tmp_path / "probe_note.py"
    probe3.write_text('CONFIRM_NOTE = "确认即已认可全部缺陷"\n', encoding="utf-8")
    assert vocabulary_violations(
        probe3, "services/rule_defects.py"
    )["cjk"] == ["CONFIRM_NOTE"]
    # 探针③b：未登记文件整个被拦
    assert vocabulary_violations(probe3, "services/unknown.py")["unknown_file"] == [
        "services/unknown.py"
    ]

    # 探针④（承重）：登记表里的既有常量**值**不许被悄悄改写
    probe4 = tmp_path / "probe_note_ok.py"
    probe4.write_text(
        'CONFIRM_NOTE = "确认规则时视为已认可该缺陷"\n', encoding="utf-8"
    )
    assert vocabulary_violations(probe4, "services/rule_defects.py")["cjk"] == []


#: **调用点登记表**：``(相对 app/ 的路径, 被调函数) -> 每个调用点的策略``（排序后比较）。
#: 未登记即红；登记了却没有调用点也红（登记表不得腐烂）。
CALL_SITE_REGISTRY: dict[tuple[str, str], list[str]] = {
    # ⑤-a：live 档一次都不调用 ``_accept_defects``；这里的唯一调用点在 off/shadow 路径
    ("services/rule_service.py", "resolve_defects"): [
        "allow_blocking=False",
        "allow_blocking=arg",
    ],
    # 检测 / 导入链路（Q7：live 档 Rule.defects 由它们写）
    ("database.py", "resolve_defects"): ["allow_blocking=default"],
    ("services/rule_import_service.py", "resolve_defects"): [
        "allow_blocking=default",
        "allow_blocking=default",
    ],
    ("services/rule_conflict_detector.py", "resolve_defects"): ["allow_blocking=default"],
    # ⑤-b：两个**用户面**入口必须在 live 档传 ``blocking_policy``；内部链路用默认 allow
    # 单条处置与 M5 原现场批量处置都显式传入 blocking policy。
    ("routers/rule_versions.py", "resolve_finding"): [
        "blocking_policy=arg",
        "blocking_policy=arg",
    ],
    ("services/exception_inbox_service.py", "resolve_finding"): ["blocking_policy=arg"],
    ("services/ontology_resolver.py", "resolve_finding"): ["blocking_policy=default"],
    # ④：waiver 的唯一写入口在收件箱（live 档必传 mode 以强制第 5 要素）
    ("services/exception_inbox_service.py", "waive_finding"): ["mode=arg"],
}

TARGET_FUNCS: tuple[str, ...] = ("resolve_finding", "waive_finding", "resolve_defects")


def _call_policy(node: py_ast.Call, name: str) -> str:
    keywords = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}
    if name == "resolve_defects":
        argument = keywords.get("allow_blocking")
        if argument is None:
            return "allow_blocking=default"
        if isinstance(argument, py_ast.Constant) and argument.value is False:
            return "allow_blocking=False"
        if isinstance(argument, py_ast.Constant) and argument.value is True:
            return "allow_blocking=True"
        return "allow_blocking=arg"
    if name == "waive_finding":
        return "mode=arg" if "mode" in keywords else "mode=default"
    return "blocking_policy=arg" if "blocking_policy" in keywords else "blocking_policy=default"


def scan_call_sites(root: Path) -> dict[tuple[str, str], list[str]]:
    found: dict[tuple[str, str], list[str]] = {}
    for path in sorted(root.rglob("*.py")):
        rel = str(path.relative_to(root)).replace(os.sep, "/")
        tree = py_ast.parse(path.read_text(encoding="utf-8"))
        for node in py_ast.walk(tree):
            if not isinstance(node, py_ast.Call):
                continue
            if isinstance(node.func, py_ast.Attribute):
                name = node.func.attr
            elif isinstance(node.func, py_ast.Name):
                name = node.func.id
            else:  # pragma: no cover - 闭集
                continue
            if name not in TARGET_FUNCS:
                continue
            found.setdefault((rel, name), []).append(_call_policy(node, name))
    return {key: sorted(value) for key, value in found.items()}


def test_e4_call_site_registry_is_exhaustive() -> None:
    """**AST 登记表守卫**：``app/**`` 内每个调用点必须登记（文件 + 策略），未登记即红。"""

    scanned = scan_call_sites(APP_DIR)
    assert set(scanned) == set(CALL_SITE_REGISTRY), {
        "unregistered": sorted(set(scanned) - set(CALL_SITE_REGISTRY)),
        "stale": sorted(set(CALL_SITE_REGISTRY) - set(scanned)),
    }
    for key, policies in CALL_SITE_REGISTRY.items():
        assert scanned[key] == sorted(policies), (key, scanned[key])
    # 守卫有牙：登记表确实覆盖三个函数，且至少一个点带显式策略
    assert {name for _path, name in scanned} == set(TARGET_FUNCS)
    assert "allow_blocking=False" in scanned[("services/rule_service.py", "resolve_defects")]


def test_e5_call_site_registry_detects_planted_call(tmp_path: Path) -> None:
    """植入探针：新加一个未登记调用点 ⇒ 扫描器必须报出来。"""

    planted = tmp_path / "app"
    (planted / "services").mkdir(parents=True)
    (planted / "services" / "sneaky.py").write_text(
        "from . import rule_lifecycle_service as lcs\n"
        "\n"
        "def leak(db, tenant_id, finding_id, rationale):\n"
        "    return lcs.resolve_finding(\n"
        "        db, tenant_id=tenant_id, finding_id=finding_id, action='reject',\n"
        "        rationale=rationale, resolver_type='human', resolver_id='x',\n"
        "    )\n",
        encoding="utf-8",
    )
    scanned = scan_call_sites(planted)
    assert set(scanned) == {("services/sneaky.py", "resolve_finding")}
    assert set(scanned) - set(CALL_SITE_REGISTRY) == {
        ("services/sneaky.py", "resolve_finding")
    }
    assert scanned[("services/sneaky.py", "resolve_finding")] == ["blocking_policy=default"]


# ============================================================================
# 独立脚本入口（tests/README.md 约定）
# ============================================================================


def _standalone() -> int:
    """独立脚本入口：DSN 不以 ``_test`` 结尾 ⇒ **退出码 2**（绝不冒险重建 schema）。"""

    from urllib.parse import urlparse

    dsn = bind_test_database()
    database = urlparse(dsn).path.lstrip("/")
    if not database.endswith("_test"):
        sys.stderr.write(
            f"拒绝在非 _test 库上运行（当前 {database or '<空>'}）："
            "请先导出以 _test 结尾的 TEST_DATABASE_URL\n"
        )
        return 2
    require_test_database(engine)  # module 级 world 夹具会 DROP SCHEMA：重建前再校验一次
    # 与 tests/conftest.py 同口径：Settings 的 env_file=".env" 是**相对路径**，
    # 独立入口必须在 backend/ 下运行，否则与 pytest 行为不一致（少读 .env）。
    os.chdir(_BACKEND_DIR)
    return int(pytest.main([__file__, "-q", *sys.argv[1:]]))


if __name__ == "__main__":  # pragma: no cover - 独立脚本入口
    raise SystemExit(_standalone())


# ---------------------------------------------------------------------------
# 内部小工具
# ---------------------------------------------------------------------------


def _rule_update(**kwargs: Any):
    from app.schemas.rule import RuleUpdate

    return RuleUpdate(**kwargs)


def _drift_kinds(db, tenant_id: uuid.UUID, version_id: uuid.UUID) -> list[str]:
    from app.services import rule_projection

    report = rule_projection.detect_projection_drift(
        db, tenant_id=tenant_id, version_id=version_id
    )
    return sorted(entry.kind for entry in report.entries)
