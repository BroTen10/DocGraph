# -*- coding: utf-8 -*-
"""Task E8.1：历史分支命中观测与退出清单（C1 基座 + 后续提交持续加严）。

**为什么需要这个文件**：E8.4 的删除前置是"旧分支连续两个发布周期**零业务命中**"。
没有观测就没有这句话的判据——本文件把三件事做成**有牙**的机械守卫：

1. **清单与代码双向一致**（T1）：代码里多一个未登记 ``probe.note`` 或清单多一条都红；
2. **插桩形态**（T3）：``probe.note`` 必须是**裸语句**，绝不进条件 / 布尔 / 赋值 / 返回
   （"只加通用计数、不新增业务分支"的机械保证）+ 反向探针证明守卫不是恒真；
3. **"零命中 vs 没插桩 vs 没流量"三分**（T13）：心跳给分母、``coverage_gap`` 给覆盖度、
   ``instrumented`` 给插桩状态；三者任一不成立 ⇒ **不可删**。

锚点守卫（T1）逐键核对：``anchor_text`` 在文件内**唯一**、``note`` 距锚点 ≤6 行、
最近外层函数名匹配、最近外层分支守卫的 ``ast.unparse`` 与清单**逐字相等**。

运行（需 Postgres，``TEST_DATABASE_URL`` 指向 ``*_test`` 库）：
    backend/.venv/bin/python -m pytest tests/test_legacy_branch_metrics.py -q
"""

from __future__ import annotations

import ast
import os
import re
import sys
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
_APP_DIR = _BACKEND_DIR / "app"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须在任何 ``app.*`` 导入之前（详见 tests/db_safety.py）。
from db_safety import bind_test_database, require_test_database  # noqa: E402

bind_test_database()

import pytest  # noqa: E402
from sqlalchemy import select, text  # noqa: E402

from app.database import SessionLocal, bind_tenant, engine, init_db  # noqa: E402
from app.models import (  # noqa: E402
    Contract,
    Document,
    DocumentType,
    RefactorMetricEvent,
    ReviewTask,
    Rule,
    RuleSet,
    RuleSnapshot,
    Tenant,
)
from app.services import legacy_branch_probe as probe  # noqa: E402
from app.services import refactor_metrics as metrics  # noqa: E402
from app.services.settings_service import MODE_KEYS  # noqa: E402

#: 探针模块的模块级集合（**穷尽登记**：新增词表要落进这里，否则 T3b 红）。
#: ``__all__`` 是导出表；``_REVIEW_FLUSH`` 是 flush 站点常量（不是业务词表，但同样登记）。
DECLARED_PROBE_COLLECTIONS = {
    "__all__",
    "HIT_CLASSES",
    "REASON_CODES",
    "LEGACY_BRANCH_INVENTORY",
    "KNOWN_KEYS",
    "_REVIEW_FLUSH",
    "_REVIEW_ROLLBACK_GAP",
}


# ============================================================================
# World（模块级一次建 schema；用例之间用**独立租户**隔离）
# ============================================================================


@dataclass(frozen=True)
class World:
    tenant_a: uuid.UUID
    tenant_b: uuid.UUID
    rule_set_a: uuid.UUID
    contract_a: uuid.UUID
    document_a: uuid.UUID
    rule_set_b: uuid.UUID
    contract_b: uuid.UUID
    document_b: uuid.UUID


@pytest.fixture(scope="module")
def world() -> World:
    require_test_database(engine)  # 库名不以 _test 结尾一律拒绝重建（数据事故防护）
    engine.dispose()
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()
    init_db()

    with SessionLocal() as db:
        tenant_a = Tenant(name="E81 探针租户 A", status="active")
        tenant_b = Tenant(name="E81 探针租户 B", status="active")
        db.add_all([tenant_a, tenant_b])
        db.flush()
        rule_set = RuleSet(tenant_id=tenant_a.id, name=f"e81-{uuid.uuid4().hex[:8]}")
        db.add(rule_set)
        db.flush()
        contract = Contract(
            tenant_id=tenant_a.id, rule_set_id=rule_set.id, contract_no="E81-1"
        )
        db.add(contract)
        db.flush()
        document = Document(
            tenant_id=tenant_a.id,
            contract_id=contract.id,
            file_name="E81单证.pdf",
            file_path="/tmp/e81.pdf",
            file_type="pdf",
            doc_type="其他",
            ocr_status="done",
            extracted_fields={"合同号": "E81-1"},
        )
        db.add(document)

        rule_set_b = RuleSet(tenant_id=tenant_b.id, name=f"e81-b-{uuid.uuid4().hex[:8]}")
        db.add(rule_set_b)
        db.flush()
        contract_b = Contract(
            tenant_id=tenant_b.id, rule_set_id=rule_set_b.id, contract_no="E81-B1"
        )
        db.add(contract_b)
        db.flush()
        document_b = Document(
            tenant_id=tenant_b.id,
            contract_id=contract_b.id,
            file_name="E81B单证.pdf",
            file_path="/tmp/e81b.pdf",
            file_type="pdf",
            doc_type="其他",
            ocr_status="done",
            extracted_fields={"合同号": "E81-B1"},
        )
        db.add(document_b)
        db.commit()
        return World(
            tenant_a=tenant_a.id,
            tenant_b=tenant_b.id,
            rule_set_a=rule_set.id,
            contract_a=contract.id,
            document_a=document.id,
            rule_set_b=rule_set_b.id,
            contract_b=contract_b.id,
            document_b=document_b.id,
        )


@pytest.fixture(autouse=True)
def _metrics_enabled_by_default():
    """每个用例都从"指标写入默认开启 + 无环境变量覆盖"开始（与 E0.1 口径一致）。"""

    saved = os.environ.pop("REFACTOR_METRICS_ENABLED", None)
    metrics.set_metrics_write_enabled(None)
    yield
    metrics.set_metrics_write_enabled(None)
    if saved is not None:
        os.environ["REFACTOR_METRICS_ENABLED"] = saved


@pytest.fixture(autouse=True)
def _clean_probe_window():
    """用例之间不共享采集窗口（否则前一个用例的窗口会污染下一个）。"""

    probe.reset()
    yield
    probe.reset()


def _session(tenant_id: uuid.UUID):
    db = SessionLocal()
    bind_tenant(db, tenant_id)
    return db


def _make_tenant(name: str) -> uuid.UUID:
    """建一个独占租户（用例之间靠租户隔离，不靠时间窗 / 不靠执行顺序）。"""

    with SessionLocal() as seed:
        tenant = Tenant(name=name, status="active")
        seed.add(tenant)
        seed.commit()
        return tenant.id


@contextmanager
def _tenant_scope(name: str):
    """独占租户 + 已绑定该租户的会话（写事件必须与会话租户一致）。"""

    tenant_id = _make_tenant(name)
    db = _session(tenant_id)
    try:
        yield db, tenant_id
    finally:
        db.rollback()
        db.close()


def _events(db, tenant_id: uuid.UUID) -> list[RefactorMetricEvent]:
    return list(
        db.execute(
            select(RefactorMetricEvent).where(
                RefactorMetricEvent.tenant_id == tenant_id,
                RefactorMetricEvent.event_type == probe.EVENT_TYPE_LEGACY_BRANCH,
            )
        )
        .scalars()
        .all()
    )


def _counts_of(event: RefactorMetricEvent) -> dict:
    value = event.counts
    return value if isinstance(value, dict) else {}


# ============================================================================
# AST 工具（T1 / T1b / T3 / T3b 共用）
# ============================================================================


def _parse(source: str, filename: str = "<inline>") -> ast.Module:
    return ast.parse(source, filename=filename)


def _parents(tree: ast.AST) -> dict[int, ast.AST]:
    out: dict[int, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            out[id(child)] = node
    return out


def _is_probe_note_call(node: ast.AST) -> bool:
    """``probe.note("<literal>")``（本任务约定的唯一插桩形态）。"""

    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if not (isinstance(func, ast.Attribute) and func.attr == "note"):
        return False
    if not (isinstance(func.value, ast.Name) and func.value.id == "probe"):
        return False
    return bool(
        node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    )


def _note_calls(source: str) -> list[tuple[str, int]]:
    """源码里全部 ``probe.note("<key>")``：（键, 行号）。"""

    tree = _parse(source)
    return [
        (str(node.args[0].value), node.lineno)
        for node in ast.walk(tree)
        if _is_probe_note_call(node)
    ]


def _app_python_sources() -> list[tuple[str, str]]:
    """``backend/app`` 下全部生产 Python 源码（相对仓库根路径, 源码）。"""

    out: list[tuple[str, str]] = []
    for path in sorted(_APP_DIR.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        out.append((path.relative_to(_REPO_ROOT).as_posix(), path.read_text(encoding="utf-8")))
    return out


def _code_note_keys(sources: Iterable[tuple[str, str]]) -> set[str]:
    """全仓代码里的 ``probe.note`` 键集合（T1 的"代码 → 清单"方向）。"""

    keys: set[str] = set()
    for _name, source in sources:
        keys.update(key for key, _line in _note_calls(source))
    return keys


def _declared_instrumented_keys() -> set[str]:
    return {entry.key for entry in probe.LEGACY_BRANCH_INVENTORY if entry.instrumented}


def _bare_note_violations(source: str, filename: str = "<inline>") -> list[str]:
    """``probe.note`` **必须是裸语句**：父节点是 ``Expr``，且该 ``Expr`` 在语句表里。

    ``if probe.note(...)`` / ``x = probe.note(...)`` / ``return probe.note(...)`` /
    ``foo(probe.note(...))`` / 推导式里出现 ⇒ 一律违规（这正是"新增业务分支"的形态）。
    """

    tree = _parse(source, filename)
    parents = _parents(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        if not _is_probe_note_call(node):
            continue
        parent = parents.get(id(node))
        if not isinstance(parent, ast.Expr):
            violations.append(f"{filename}:{node.lineno}: probe.note 不是裸语句（父={type(parent).__name__}）")
            continue
        grandparent = parents.get(id(parent))
        if not isinstance(
            grandparent,
            (
                ast.Module,
                ast.FunctionDef,
                ast.AsyncFunctionDef,
                ast.If,
                ast.For,
                ast.AsyncFor,
                ast.While,
                ast.With,
                ast.AsyncWith,
                ast.Try,
                ast.ExceptHandler,
            ),
        ):
            violations.append(
                f"{filename}:{node.lineno}: probe.note 不在语句表里（祖父={type(grandparent).__name__}）"
            )
    return violations


# ============================================================================
# T1 / T1b：清单 ↔ 代码**双向**一致 + 锚点守卫
# ============================================================================


def _branch_arm(branch: ast.AST, node: ast.AST, parents: dict[int, ast.AST]) -> str:
    """``node`` 落在 ``branch`` 的哪一支（body / orelse）。"""

    child = node
    while parents.get(id(child)) is not branch:
        parent = parents.get(id(child))
        if parent is None:
            return "?"
        child = parent
    if isinstance(branch, ast.If):
        if any(item is child for item in branch.orelse):
            return "orelse"
        return "body"
    return "body"


def _anchor_violations() -> list[str]:
    """逐键核对锚点契约（T1 的"清单 → 代码"方向）。"""

    violations: list[str] = []
    seen_keys: set[str] = set()
    for entry in probe.LEGACY_BRANCH_INVENTORY:
        if entry.key in seen_keys:
            violations.append(f"{entry.key}: 清单里重复登记")
        seen_keys.add(entry.key)
        path = _REPO_ROOT / entry.file
        if not path.is_file():
            violations.append(f"{entry.key}: 文件不存在 {entry.file}")
            continue
        source = path.read_text(encoding="utf-8")
        lines = source.splitlines()
        anchors = [i for i, line in enumerate(lines, 1) if entry.anchor_text in line]
        if len(anchors) != 1:
            violations.append(f"{entry.key}: 锚点原文在 {entry.file} 命中 {len(anchors)} 次（必须唯一）")
            continue
        if not entry.instrumented:
            # 未插桩（如 seed_rules：全仓零生产消费者）只验"锚点仍存在且唯一"。
            continue
        anchor_line = anchors[0]

        tree = _parse(source, entry.file)
        parents = _parents(tree)
        notes = [
            node
            for node in ast.walk(tree)
            if _is_probe_note_call(node) and node.args[0].value == entry.key
        ]
        if len(notes) != 1:
            violations.append(f"{entry.key}: note 调用 {len(notes)} 处（必须恰好 1 处）")
            continue
        note = notes[0]
        if abs(note.lineno - anchor_line) > 6:
            violations.append(
                f"{entry.key}: note 距锚点 {abs(note.lineno - anchor_line)} 行（>6）"
            )

        chain: list[ast.AST] = []
        cursor: Optional[ast.AST] = parents.get(id(note))
        while cursor is not None:
            chain.append(cursor)
            cursor = parents.get(id(cursor))
        function = next(
            (item for item in chain if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))),
            None,
        )
        if function is None or function.name != entry.symbol:
            violations.append(
                f"{entry.key}: 最近外层函数 {getattr(function, 'name', None)!r} != {entry.symbol!r}"
            )
        branch = next(
            (item for item in chain if isinstance(item, (ast.If, ast.ExceptHandler))), None
        )
        first_compound = next(
            (
                item
                for item in chain
                if isinstance(
                    item,
                    (
                        ast.If,
                        ast.ExceptHandler,
                        ast.For,
                        ast.AsyncFor,
                        ast.While,
                        ast.With,
                        ast.AsyncWith,
                        ast.Try,
                        ast.FunctionDef,
                        ast.AsyncFunctionDef,
                    ),
                )
            ),
            None,
        )
        unconditional = isinstance(first_compound, (ast.FunctionDef, ast.AsyncFunctionDef))
        if entry.anchor_test == "":
            if not unconditional:
                violations.append(
                    f"{entry.key}: 清单声明无条件（anchor_test 为空），但 note 落在分支里"
                )
        else:
            if unconditional or branch is None:
                violations.append(f"{entry.key}: note 不在任何分支体 / try 体内")
                continue
            if isinstance(branch, ast.If):
                actual = ast.unparse(branch.test)
            else:
                actual = ast.unparse(branch.type) if branch.type is not None else ""
            if actual != entry.anchor_test:
                violations.append(
                    f"{entry.key}: 外层分支守卫 {actual!r} != 清单 anchor_test {entry.anchor_test!r}"
                )
            arm = _branch_arm(branch, note, parents)
            if arm != entry.anchor_arm:
                violations.append(
                    f"{entry.key}: note 落在 {arm!r} 支，清单登记 {entry.anchor_arm!r}"
                )
    return violations


def test_t1_inventory_and_code_are_bidirectionally_consistent() -> None:
    """清单 ↔ 代码双向一致：多一个 note 或清单多一条都红 + 锚点契约逐键核对。"""

    assert _anchor_violations() == [], _anchor_violations()
    code_keys = _code_note_keys(_app_python_sources())
    declared = _declared_instrumented_keys()
    assert code_keys == declared, (sorted(code_keys - declared), sorted(declared - code_keys))
    # 未插桩条目**不得**有 note（"没插桩"必须是真的没插桩）
    for entry in probe.LEGACY_BRANCH_INVENTORY:
        if not entry.instrumented:
            assert entry.key not in code_keys, entry.key
            assert entry.coverage_complete is False, entry.key
            # 终态不变量：唯一允许"没插桩"的情形是**如实登记的无生产者**
            # （即"如实登记未做"必须是显式的，不能是"忘了插桩"）
            assert entry.producer == "none", entry.key
            assert entry.coverage_gap, entry.key


def test_t1b_planted_unregistered_note_turns_the_guard_red() -> None:
    """植入未登记 ``probe.note`` ⇒ 双向守卫必红（守卫不是恒真）。"""

    planted = (
        "from . import legacy_branch_probe as probe\n"
        "def _planted() -> None:\n"
        '    probe.note("planted_unregistered_key")\n'
    )
    sources = _app_python_sources()
    assert _code_note_keys(sources) == _declared_instrumented_keys()
    poisoned = sources + [("backend/app/services/planted_probe.py", planted)]
    assert _code_note_keys(poisoned) - _declared_instrumented_keys() == {
        "planted_unregistered_key"
    }
    # 清单方向的反证：往清单里塞一个**没有 note 的已插桩条目** ⇒ T1 的双向比较必红
    ghost = probe.LegacyBranchEntry(
        key="ghost_key_without_note",
        hit_class="legacy_fallback",
        reason_code=probe.REASON_CODE_LEGACY_REVIEW_FALLBACK,
        file="backend/app/services/review_service.py",
        symbol="_run_review_pipeline",
        anchor_text='checks_source = "legacy_checks_with_live_rules"',
        anchor_test="pinned",
        anchor_arm="orelse",
        instrumented=True,
        producer="production",
        flush_owners=("backend/app/services/review_service.py::_emit_review_summary",),
    )
    code_keys = _code_note_keys(sources)
    poisoned_declared = {
        entry.key
        for entry in (*probe.LEGACY_BRANCH_INVENTORY, ghost)
        if entry.instrumented
    }
    # 这正是 T1 的承重断言（``code_keys == declared``）：塞进幽灵条目后**必须不相等**
    assert code_keys != poisoned_declared
    assert poisoned_declared - code_keys == {ghost.key}
    # 反向：把真清单里的一个键的 note 抹掉（等价于"改了 False 却留 note"的镜像）⇒ 同样必红
    missing = sorted(_declared_instrumented_keys())[0]
    assert _code_note_keys(sources) != _declared_instrumented_keys() - {missing}


# ============================================================================
# T2：闭集与冻结常量（零新 stage / 零新 refs 键 / 零新 mode 键）
# ============================================================================


def test_t2_vocabulary_is_closed_and_frozen_constants_are_untouched() -> None:
    entries = probe.LEGACY_BRANCH_INVENTORY
    assert len(probe.HIT_CLASSES) == 5
    assert len(probe.REASON_CODES) == 6 == len(set(probe.REASON_CODES))
    assert {entry.hit_class for entry in entries} == set(probe.HIT_CLASSES)
    for entry in entries:
        assert entry.hit_class in probe.HIT_CLASSES, entry.key
        assert entry.reason_code in probe.REASON_CODES, entry.key
        assert entry.reason_code in metrics.REASON_CODES, entry.key
        assert entry.owner_task, entry.key
        assert entry.flush_owners or entry.coverage_gap, entry.key
    assert probe.EVENT_TYPE_LEGACY_BRANCH in metrics.EVENT_TYPES
    # 调用点 / flush 站点**双向登记**：登记了却不存在 ⇒ 红（登记不得腐烂）
    for entry in entries:
        for site in entry.flush_owners + entry.known_call_sites:
            path_text, _, symbol = site.partition("::")
            site_path = _REPO_ROOT / path_text
            assert site_path.is_file(), (entry.key, site)
            if symbol in ("", "<module>"):
                continue
            site_tree = _parse(site_path.read_text(encoding="utf-8"), str(site_path))
            names = {
                node.name
                for node in ast.walk(site_tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            assert symbol in names, (entry.key, site)
    # 冻结常量（本任务**不新增** stage / refs 键 / mode 键）
    assert len(metrics.STAGES) == 6
    assert len(metrics.REF_KEYS) == 17
    assert metrics.MAX_REF_KEYS == 20
    assert metrics.MAX_COUNT_KEYS == 64
    assert len(MODE_KEYS) == 10


# ============================================================================
# T3 / T3b：插桩形态 + 探针模块纪律
# ============================================================================


def test_t3_probe_calls_are_bare_statements_with_reverse_probe() -> None:
    """``probe.note`` 只能是裸语句；反向探针证明非裸形态必红。"""

    for name, source in _app_python_sources():
        assert _bare_note_violations(source, name) == [], _bare_note_violations(source, name)

    planted = [
        'if probe.note("k"):\n    pass\n',
        'x = probe.note("k")\n',
        'def f():\n    return probe.note("k")\n',
        'consume(probe.note("k"))\n',
        'items = [probe.note("k") for _ in range(1)]\n',
        'def f():\n    if (probe.note("k") and True) or False:\n        pass\n',
    ]
    for source in planted:
        assert _bare_note_violations(source), source
    # 合法形态（既有分支体 / 既有 try 体里的裸语句）不得误报
    assert _bare_note_violations('def f():\n    if x:\n        probe.note("k")\n') == []
    assert _bare_note_violations('def f():\n    try:\n        probe.note("k")\n    except E:\n        pass\n') == []


CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x3000, 0x303F),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
    (0xFF00, 0xFFEF),
)

_MODE_LITERAL_RE = re.compile(
    r"\bMODE_[A-Z_]+\b|['\"](off|shadow|live|canary|on)['\"]|mode_is_(?:v2|shadow)\s*\("
)


def _has_cjk(value: str) -> bool:
    return any(any(low <= ord(char) <= high for low, high in CJK_RANGES) for char in value)


def _docstrings(tree: ast.AST) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            doc = ast.get_docstring(node, clean=False)
            if doc:
                out.add(doc)
    return out


def _diagnostic_literals(tree: ast.AST) -> set[int]:
    """``logger.*(...)`` 与 ``raise ...`` 里的字符串是诊断信息，不是"判定词表"。

    与 ``tests/test_golden_e55_guards.py::_diagnostic_literals`` 同语义（仓库既有口径）。
    """

    skip: set[int] = set()
    for inner in ast.walk(tree):
        if (
            isinstance(inner, ast.Call)
            and isinstance(inner.func, ast.Attribute)
            and isinstance(inner.func.value, ast.Name)
            and inner.func.value.id == "logger"
        ):
            for argument in inner.args:
                if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                    skip.add(id(argument))
        if isinstance(inner, ast.Raise):
            for argument in ast.walk(inner):
                if isinstance(argument, ast.Constant) and isinstance(argument.value, str):
                    skip.add(id(argument))
    return skip


def _cjk_literals(source_path: Path) -> list[str]:
    """非 docstring / 非诊断信息的含 CJK 字符串常量（仓库既有语义）。"""

    tree = _parse(source_path.read_text(encoding="utf-8"), str(source_path))
    docstrings = _docstrings(tree)
    skipped = _diagnostic_literals(tree)
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value in docstrings or id(node) in skipped:
                continue
            if _has_cjk(node.value):
                out.append(node.value)
    return out


def _module_level_collection_names(tree: ast.Module) -> set[str]:
    """模块级"表"赋值名（Tuple/List/Set/Dict 字面量 / frozenset() 调用 / 推导式）。"""

    names: set[str] = set()
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        value = node.value
        if isinstance(value, (ast.Tuple, ast.List, ast.Set, ast.Dict)):
            is_collection = True
        elif isinstance(value, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            is_collection = True
        elif isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
            is_collection = value.func.id in {"frozenset", "tuple", "list", "dict", "set"}
        else:
            is_collection = False
        if not is_collection:
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if isinstance(target, ast.Name):
                names.add(target.id)
    return names


def test_t3b_probe_module_is_domain_neutral() -> None:
    """探针模块零业务词表：非锚点字面量全 ASCII；模块级表**穷尽登记**；零 mode 形态。"""

    path = _APP_DIR / "services" / "legacy_branch_probe.py"
    source = path.read_text(encoding="utf-8")
    tree = _parse(source, str(path))

    # ① 含 CJK 的字面量只允许出现在 docstring / 逐字锚点里（锚点是被观测文件的原文）
    allowed_cjk = _docstrings(tree) | {
        entry.anchor_text for entry in probe.LEGACY_BRANCH_INVENTORY
    } | {entry.anchor_test for entry in probe.LEGACY_BRANCH_INVENTORY}
    assert set(_cjk_literals(path)) <= allowed_cjk

    # ② 形态词（键 / 类 / 原因码 / 路径 / 缺口码 / 调用点）必须全 ASCII
    ascii_fields = set(probe.HIT_CLASSES) | set(probe.REASON_CODES)
    for entry in probe.LEGACY_BRANCH_INVENTORY:
        ascii_fields |= {
            entry.key,
            entry.hit_class,
            entry.reason_code,
            entry.file,
            entry.symbol,
            entry.producer,
            entry.owner_task,
        }
        ascii_fields |= set(entry.flush_owners)
        ascii_fields |= set(entry.known_call_sites)
        ascii_fields |= set(entry.coverage_gap)
    assert [value for value in ascii_fields if _has_cjk(value)] == []

    # ③ 模块级"表"穷尽登记（新增词表必须显式落进 DECLARED_PROBE_COLLECTIONS）
    assert _module_level_collection_names(tree) == DECLARED_PROBE_COLLECTIONS
    planted = "KEYWORDS = ['报关单', '装箱单']\n"
    planted_tree = _parse(planted)
    assert _module_level_collection_names(planted_tree) == {"KEYWORDS"}
    assert "KEYWORDS" not in DECLARED_PROBE_COLLECTIONS

    # ④ 零 mode 形态（本任务不加 mode 键、不加采样开关）
    comparisons = [
        ast.unparse(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Compare) and _MODE_LITERAL_RE.search(ast.unparse(node))
    ]
    assert comparisons == []
    assert [key for key in MODE_KEYS if key in source] == []


# ============================================================================
# T0：**每个 instrumented 键都有真实命中测试**（先登记，运行期再对账）
# ============================================================================

#: 运行期覆盖账：真实入口用例把"本次真的按响的键"记进来（文件末尾的 T0 对账）。
_FIRED: set[str] = set()


def _record_fired(keys: Iterable[str]) -> None:
    _FIRED.update(keys)


#: 静态登记表：``instrumented 键 → (用例名, 该用例源码里的证据 token)``。
#: 键集合必须与清单的 instrumented 键**逐一相等**；证据 token 必须真的出现在该用例源码里
#: （登记不得腐烂：用例改名 / 删断言 / 少一个键都红）。
REAL_ENTRY_TESTS: dict[str, tuple[str, str]] = {
    "graph_review_legacy_snapshot": (
        "test_t4_graph_side_keys_fire_on_the_real_entry_with_tenant_isolation",
        "graph_review_legacy_snapshot",
    ),
    "graph_review_resolution_fallback": (
        "test_t4_graph_side_keys_fire_on_the_real_entry_with_tenant_isolation",
        "graph_review_resolution_fallback",
    ),
    "review_graph_empty_fallback": (
        "test_t4_graph_side_keys_fire_on_the_real_entry_with_tenant_isolation",
        "review_graph_empty_fallback",
    ),
    "review_graph_value_error_fallback": (
        "test_t5_every_review_key_fires_on_the_real_entry",
        "review_graph_value_error_fallback",
    ),
    "review_graph_exception_fallback": (
        "test_t5_every_review_key_fires_on_the_real_entry",
        "review_graph_exception_fallback",
    ),
    "review_legacy_checks_with_live_rules": (
        "test_t5_every_review_key_fires_on_the_real_entry",
        "REVIEW_LEGACY_KEYS",
    ),
    "review_legacy_check_completeness": (
        "test_t5_every_review_key_fires_on_the_real_entry",
        "REVIEW_LEGACY_KEYS",
    ),
    "review_legacy_check_stamp": (
        "test_t5_every_review_key_fires_on_the_real_entry",
        "REVIEW_LEGACY_KEYS",
    ),
    "review_legacy_check_accuracy": (
        "test_t5_every_review_key_fires_on_the_real_entry",
        "REVIEW_LEGACY_KEYS",
    ),
    "review_legacy_check_time_logic": (
        "test_t5_every_review_key_fires_on_the_real_entry",
        "REVIEW_LEGACY_KEYS",
    ),
    "classifier_keyword_rule_registry": (
        "test_t6_keyword_classifier_hits_are_counted_by_the_upload_owner",
        "classifier_keyword_rule_registry",
    ),
    "classifier_keyword_rule_required": (
        "test_t6_keyword_classifier_hits_are_counted_by_the_upload_owner",
        "classifier_keyword_rule_required",
    ),
    "classifier_bank_voucher_pay": (
        "test_t6_keyword_classifier_hits_are_counted_by_the_upload_owner",
        "classifier_bank_voucher_pay",
    ),
    "classifier_bank_voucher_receive": (
        "test_t6_keyword_classifier_hits_are_counted_by_the_upload_owner",
        "classifier_bank_voucher_receive",
    ),
    "classifier_bank_voucher_default": (
        "test_t6_keyword_classifier_hits_are_counted_by_the_upload_owner",
        "classifier_bank_voucher_default",
    ),
    "classifier_contract_default": (
        "test_t6_keyword_classifier_hits_are_counted_by_the_upload_owner",
        "classifier_contract_default",
    ),
    "classifier_invoice_default": (
        "test_t6_keyword_classifier_hits_are_counted_by_the_upload_owner",
        "classifier_invoice_default",
    ),
    "normalizer_doc_type_alias_table": (
        "test_t7_constant_alias_reads_are_counted_and_values_are_unchanged",
        "normalizer_doc_type_alias_table",
    ),
    "normalizer_alias_sources_table": (
        "test_t7_constant_alias_reads_are_counted_and_values_are_unchanged",
        "normalizer_alias_sources_table",
    ),
    "normalizer_field_alias_table": (
        "test_t7_constant_alias_reads_are_counted_and_values_are_unchanged",
        "normalizer_field_alias_table",
    ),
    "graph_build_dispatch_completeness_skipped": (
        "test_t8_dispatch_counts_only_category_driven_branches",
        "graph_build_dispatch_completeness_skipped",
    ),
    "graph_build_dispatch_stamp_skipped": (
        "test_t8_dispatch_counts_only_category_driven_branches",
        "graph_build_dispatch_stamp_skipped",
    ),
    "graph_build_dispatch_completeness": (
        "test_t8_dispatch_counts_only_category_driven_branches",
        "graph_build_dispatch_completeness",
    ),
    "graph_build_dispatch_stamp": (
        "test_t8_dispatch_counts_only_category_driven_branches",
        "graph_build_dispatch_stamp",
    ),
}


# ============================================================================
# T4 / T5：真实入口上的命中（每个 instrumented 键至少一次"按响"）
# ============================================================================


def _make_snapshot(tenant_id: uuid.UUID, rule_set_id: uuid.UUID, graph_id: str) -> uuid.UUID:
    """建一条 legacy 快照（``snapshot_id`` 路径的入参）。"""

    with SessionLocal() as db:
        snapshot = RuleSnapshot(
            tenant_id=tenant_id,
            rule_set_id=rule_set_id,
            snapshot_time=datetime.now(),
            rule_count=0,
            rules_json=[],
            graph_id=graph_id,
            node_count=0,
            edge_count=0,
            operator="e81-test",
        )
        db.add(snapshot)
        db.commit()
        return snapshot.id


def _make_review_task(tenant_id: uuid.UUID, contract_id: uuid.UUID) -> uuid.UUID:
    with SessionLocal() as db:
        task = ReviewTask(tenant_id=tenant_id, contract_id=contract_id, status="pending")
        db.add(task)
        db.commit()
        return task.id


def _quiet_evidence_stages(monkeypatch) -> None:
    """把 E5 计划 / 检索 / 缺口三段与统一判定打桩。

    本任务是**观测**任务：只验证 legacy 分支命中被记下来，不重跑 E5 链
    （那三段各有自己的用例）。打桩只影响本用例的进程，不改变生产行为。
    """

    from app.services import review_judge, review_service

    monkeypatch.setattr(review_service, "_plan_evidence_for_task", lambda *a, **k: None)
    monkeypatch.setattr(review_service, "_retrieve_evidence_for_task", lambda *a, **k: None)
    monkeypatch.setattr(review_service, "_resolve_evidence_gaps_for_task", lambda *a, **k: None)
    monkeypatch.setattr(review_service, "build_suggestion_llm", lambda **k: "E8.1 打桩建议")

    def _judge_stub(*_args: Any, **_kwargs: Any):
        raise RuntimeError("E8.1 用例打桩：统一判定不在本用例的观测面内")

    monkeypatch.setattr(review_judge, "run_unified_judgement", _judge_stub)


def _run_review_owner(
    tenant_id: uuid.UUID,
    contract_id: uuid.UUID,
    snapshot_id: Optional[uuid.UUID] = None,
) -> uuid.UUID:
    """走**真实 owner**：``_run_review_thread``（begin / flush 都在生产代码里）。"""

    from app.services import review_service

    task_id = _make_review_task(tenant_id, contract_id)
    review_service._run_review_thread(
        SessionLocal, tenant_id, task_id, contract_id, snapshot_id
    )
    return task_id


def _task_hits(db, tenant_id: uuid.UUID, task_id: uuid.UUID) -> dict:
    """该任务落下的事件计数（键 → 次数），含心跳。"""

    counts: dict[str, int] = {}
    for event in _events(db, tenant_id):
        if (event.refs or {}).get("review_task_id") != str(task_id):
            continue
        for key, value in _counts_of(event).items():
            counts[key] = counts.get(key, 0) + int(value)
    return counts


REVIEW_LEGACY_KEYS = {
    "review_legacy_checks_with_live_rules",
    "review_legacy_check_completeness",
    "review_legacy_check_stamp",
    "review_legacy_check_accuracy",
    "review_legacy_check_time_logic",
}


def _fallback_resolution(graph_id: str = "graph_test_e81_fallback"):
    """读侧回退：``fallback=True`` ⇒ 命中 ``graph_review_resolution_fallback``。"""

    from types import SimpleNamespace

    return SimpleNamespace(
        usable=True,
        graph_id=graph_id,
        reason_code=None,
        fallback=True,
        version_id=None,
        status="legacy",
    )


def test_t4_graph_side_keys_fire_on_the_real_entry_with_tenant_isolation(
    world: World, monkeypatch
) -> None:
    """① 图谱侧两处 fallback：真实入口（经 ``_run_review_thread`` 的生产窗口）+ 租户隔离。"""

    from neo4j_fakes import FakeNeo4jClient

    from app.services import graph_review_service, versioned_graph_service

    _quiet_evidence_stages(monkeypatch)
    monkeypatch.setattr(graph_review_service, "get_neo4j_client", lambda: FakeNeo4jClient())

    # 变体 A：legacy 快照图（``snapshot_id`` 路径）
    snapshot_id = _make_snapshot(world.tenant_a, world.rule_set_a, "graph_test_e81_snapshot")
    task_a = _run_review_owner(world.tenant_a, world.contract_a, snapshot_id)

    # 变体 B：读侧回退（``resolve_active_graph`` 报 fallback）
    monkeypatch.setattr(
        versioned_graph_service, "resolve_active_graph", lambda *a, **k: _fallback_resolution()
    )
    task_b = _run_review_owner(world.tenant_a, world.contract_a, None)

    # 变体 C：另一租户（同样的回退路径，但命中必须只记在 tenant_b 名下）
    task_c = _run_review_owner(world.tenant_b, world.contract_b, None)

    db = _session(world.tenant_a)
    try:
        hits_a = _task_hits(db, world.tenant_a, task_a)
        _record_fired(set(hits_a) - {"branch_probe_runs"})
        assert hits_a["branch_probe_runs"] == 1
        assert set(hits_a) - {"branch_probe_runs"} == {
            "graph_review_legacy_snapshot",
            "review_graph_empty_fallback",
        } | REVIEW_LEGACY_KEYS

        hits_b = _task_hits(db, world.tenant_a, task_b)
        _record_fired(set(hits_b) - {"branch_probe_runs"})
        assert hits_b["branch_probe_runs"] == 1
        assert set(hits_b) - {"branch_probe_runs"} == {
            "graph_review_resolution_fallback",
            "review_graph_empty_fallback",
        } | REVIEW_LEGACY_KEYS

        # 任务终态必须 completed（else 说明 owner 走了失败路径，命中是假的）
        for task_id in (task_a, task_b):
            task = db.execute(
                select(ReviewTask).where(ReviewTask.id == task_id)
            ).scalar_one()
            assert task.status == "completed", task.error
    finally:
        db.rollback()
        db.close()

    db_b = _session(world.tenant_b)
    try:
        hits_c = _task_hits(db_b, world.tenant_b, task_c)
        assert hits_c["branch_probe_runs"] == 1
        assert set(hits_c) - {"branch_probe_runs"} == {
            "graph_review_resolution_fallback",
            "review_graph_empty_fallback",
        } | REVIEW_LEGACY_KEYS
        report_b = probe.zero_hit_report(db_b, world.tenant_b)
        assert report_b["probe_runs"] == 1
        assert {item["key"] for item in report_b["keys"] if item["hits"]} == (
            {"graph_review_resolution_fallback", "review_graph_empty_fallback"}
            | REVIEW_LEGACY_KEYS
        )
        # 反向：tenant_b 的事件里只有 tenant_b 的任务（不串租户）
        refs_b = {
            (event.refs or {}).get("review_task_id") for event in _events(db_b, world.tenant_b)
        }
        assert refs_b == {str(task_c)}
    finally:
        db_b.rollback()
        db_b.close()
    db_a = _session(world.tenant_a)
    try:
        report_a = probe.zero_hit_report(db_a, world.tenant_a)
        assert report_a["probe_runs"] == 2
        refs_a = {
            (event.refs or {}).get("review_task_id") for event in _events(db_a, world.tenant_a)
        }
        assert refs_a == {str(task_a), str(task_b)}
    finally:
        db_a.rollback()
        db_a.close()


def test_t5_every_review_key_fires_on_the_real_entry(world: World, monkeypatch) -> None:
    """① 审查侧 8 个键逐个"按响"：三处 fallback + legacy 档四类检查。"""

    from app.services import graph_review_service

    _quiet_evidence_stages(monkeypatch)

    def _raise_value_error(*_args: Any, **_kwargs: Any):
        raise ValueError("E8.1 用例：无可用图谱快照")

    def _raise_runtime_error(*_args: Any, **_kwargs: Any):
        raise RuntimeError("E8.1 用例：图谱查询异常")

    variants = {
        "empty": (lambda *_a, **_k: []),
        "value_error": _raise_value_error,
        "exception": _raise_runtime_error,
    }
    expected_fallback_key = {
        "empty": "review_graph_empty_fallback",
        "value_error": "review_graph_value_error_fallback",
        "exception": "review_graph_exception_fallback",
    }
    db = _session(world.tenant_a)
    try:
        all_fired: set[str] = set()
        for name, outcome in variants.items():
            monkeypatch.setattr(
                graph_review_service, "run_graph_review_with_contract", outcome
            )
            task_id = _run_review_owner(world.tenant_a, world.contract_a, None)
            hits = _task_hits(db, world.tenant_a, task_id)
            assert hits["branch_probe_runs"] == 1, name
            fired = set(hits) - {"branch_probe_runs"}
            assert fired == REVIEW_LEGACY_KEYS | {expected_fallback_key[name]}, name
            _record_fired(fired)
            all_fired |= fired
            task = db.execute(
                select(ReviewTask).where(ReviewTask.id == task_id)
            ).scalar_one()
            assert task.status == "completed", (name, task.error)
        # 8 个审查侧键**逐个**被真实入口按响（清单登记了却没人调用 ⇒ 这里红）
        assert all_fired == REVIEW_LEGACY_KEYS | set(expected_fallback_key.values())
        assert all_fired <= probe.KNOWN_KEYS
    finally:
        db.rollback()
        db.close()


# ============================================================================
# T6 / T7 / T9：数据侧（② 关键词分类 / ③ constants alias / ④ seed rule）
# ============================================================================


def _upload_files(names: list[str]):
    import io

    from fastapi import UploadFile

    return [
        UploadFile(file=io.BytesIO(b"e81"), filename=name, size=3) for name in names
    ]


def _run_upload(db, tenant_id, rule_set_id, names, monkeypatch, tmp_path):
    import asyncio

    from app.services import contract_service

    monkeypatch.setattr(
        contract_service,
        "settings",
        type("_UploadSettings", (), {"ensure_upload_root": staticmethod(lambda: tmp_path)})(),
    )
    return asyncio.run(
        contract_service.upload_contract_folder(
            db, tenant_id, rule_set_id, _upload_files(names)
        )
    )


def test_t6_keyword_classifier_hits_are_counted_by_the_upload_owner(
    monkeypatch, tmp_path: Path
) -> None:
    """② 七个关键词表命中键：真实上传入口 + 真实 flush（stage=``import``）。"""

    from app import constants as C
    from app.services import file_classifier
    from app.services.contract_service import _load_doc_type_registry

    with _tenant_scope("E81 T6 上传") as (db, tenant_id):
        rule_set = RuleSet(tenant_id=tenant_id, name=f"e81-up-{uuid.uuid4().hex[:6]}")
        db.add(rule_set)
        db.commit()

        # 无注册表 ⇒ 关键词命中走"常量必备集合"分支
        response = _run_upload(
            db,
            tenant_id,
            rule_set.id,
            [
                "装箱单.pdf",
                "CNPAY12345678_水单.pdf",
                "SH99887766_银行回单.pdf",
                "某公司水单.pdf",
                "补充合同.pdf",
                "电子发票.pdf",
            ],
            monkeypatch,
            tmp_path,
        )
        assert [item["doc_type"] for item in response.classified] == [
            C.DOC_PACKING_LIST,
            C.DOC_PAY_VOUCHER,
            C.DOC_RECEIVE_VOUCHER,
            C.DOC_RECEIVE_VOUCHER,
            C.DOC_SALES_CONTRACT,
            C.DOC_SALES_INVOICE,
        ]
        rows = _events(db, tenant_id)
        # 心跳 + ``keyword_classify_hit`` 分组 + ``constant_alias_hit`` 分组 = 3 条
        # （上界是"1 心跳 + ≤6 原因码分组"= 7 次 db.add / 次运行）
        assert len(rows) == 3
        assert {row.stage for row in rows} == {"import"}
        counts = {}
        for row in rows:
            counts.update(_counts_of(row))
        assert counts["branch_probe_runs"] == 1
        _record_fired({key for key in counts if key != "branch_probe_runs"})
        assert {
            key for key in counts if key != "branch_probe_runs"
        } == {
            "classifier_keyword_rule_required",
            "classifier_bank_voucher_pay",
            "classifier_bank_voucher_receive",
            "classifier_bank_voucher_default",
            "classifier_contract_default",
            "classifier_invoice_default",
            "normalizer_doc_type_alias_table",
        }

        # 注册表命中（唯一生产调用方 = 上传路径）⇒ registry 分支被按响
        db.add(
            DocumentType(
                tenant_id=tenant_id,
                name="装箱单",
                status="active",
                is_required=False,
                source="manual",
            )
        )
        db.commit()
        assert "装箱单" in _load_doc_type_registry(db, tenant_id)
        counts_after = len(_events(db, tenant_id))
        response = _run_upload(
            db, tenant_id, rule_set.id, ["装箱单.pdf"], monkeypatch, tmp_path
        )
        assert response.classified[0]["doc_type"] == "装箱单"
        new_rows = _events(db, tenant_id)[counts_after:]
        new_counts = {}
        for row in new_rows:
            new_counts.update(_counts_of(row))
        assert "classifier_keyword_rule_registry" in new_counts
        assert "classifier_keyword_rule_required" not in new_counts
        _record_fired({"classifier_keyword_rule_registry"})

        # 无窗口的空跑不计数（fail-closed）：直接调分类器不进任何指标
        probe.reset()
        assert file_classifier.classify_file("装箱单.pdf") == (C.DOC_PACKING_LIST, False)
        assert probe.active_counts() == {}


def test_t7_constant_alias_reads_are_counted_and_values_are_unchanged(world: World) -> None:
    """③ 常量表读取**收窄为兜底**：无注册表按响且计数；注册表完备则零命中（仍插桩）。

    两段都必须过：

    - **兜底段**：注册表没有该规范名 ⇒ 查遗留常量表，三键**必须被计数**（分支没被删，
      也不是"没插桩"）；
    - **完备段**：租户注册表已按别名种子回填 ⇒ 三键**零命中**，但心跳 ``probe_runs > 0``
      （"零命中"与"没流量"被区分开），且取值与常量表**逐字相同**。
    """

    from app import constants as C
    from app.services import doc_normalizer
    from app.services.ontology_resolver import backfill_legacy_alias_registry
    from app.services.settings_service import seed_tenant_defaults

    keys = {
        "normalizer_doc_type_alias_table",
        "normalizer_field_alias_table",
        "normalizer_alias_sources_table",
    }

    # ---- 兜底段：注册表无该规范名 ⇒ 常量表被查，且三键按响 ----
    with _tenant_scope("E81 T7 常量兜底") as (db, tenant_id):
        baseline = doc_normalizer.normalize_doc_type(db, "报关单", tenant_id=tenant_id)
        assert baseline == C.DOC_CUSTOMS_DECLARATION

        probe.begin(tenant_id, scope_id="t7-fallback")
        assert doc_normalizer.normalize_doc_type(db, "报关单", tenant_id=tenant_id) == baseline
        counts = probe.active_counts()
        assert counts.get("normalizer_doc_type_alias_table", 0) >= 1
        assert doc_normalizer.resolve_field_aliases(
            db, C.DOC_CUSTOMS_DECLARATION, tenant_id=tenant_id
        ) == dict(C.FIELD_ALIASES[C.DOC_CUSTOMS_DECLARATION])
        assert probe.active_counts().get("normalizer_field_alias_table", 0) >= 1
        sources = doc_normalizer.doc_type_alias_sources(db, tenant_id)
        assert sources["报关单"] == C.ALIAS_TABLE_PROVENANCE
        assert probe.active_counts().get("normalizer_alias_sources_table", 0) >= 1
        assert probe.flush(db, stage="import", scope_id="t7-fallback") == 2
        db.commit()

        counts_written = {}
        for row in _events(db, tenant_id):
            counts_written.update(_counts_of(row))
        assert keys <= set(counts_written)
        _record_fired(keys)

        # 无窗口 ⇒ 命中立即丢弃（非 owner 路径不泄漏）
        probe.reset()
        assert doc_normalizer.normalize_doc_type(db, "报关单", tenant_id=tenant_id) == baseline
        assert probe.active_counts() == {}

    # ---- 完备段：注册表已回填 ⇒ 三键零命中，但**有流量** ----
    with _tenant_scope("E81 T7 注册表完备") as (db, tenant_id):
        seed_tenant_defaults(db, tenant_id)
        db.commit()
        assert backfill_legacy_alias_registry(db, tenant_id=tenant_id)["added"] == {}
        db.commit()

        index = doc_normalizer.build_doc_type_alias_index(db, tenant_id)
        assert index["报关单"] == C.DOC_CUSTOMS_DECLARATION

        probe.begin(tenant_id, scope_id="t7-complete")
        assert doc_normalizer.normalize_doc_type(db, "报关单", tenant_id=tenant_id) == (
            C.DOC_CUSTOMS_DECLARATION
        )
        assert doc_normalizer.resolve_field_aliases(
            db, C.DOC_CUSTOMS_DECLARATION, tenant_id=tenant_id
        ) == dict(C.FIELD_ALIASES[C.DOC_CUSTOMS_DECLARATION])
        complete_sources = doc_normalizer.doc_type_alias_sources(db, tenant_id)
        assert complete_sources["报关单"] == "registry"
        # 只有心跳、没有任何命中事件
        assert probe.flush(db, stage="import", scope_id="t7-complete") == 1
        db.commit()

        complete_counts = {}
        for row in _events(db, tenant_id):
            complete_counts.update(_counts_of(row))
        for key in sorted(keys):
            assert complete_counts.get(key, 0) == 0, (key, complete_counts)
        # 有流量：心跳给分母（"零命中"绝不能被读成"没流量"）
        assert complete_counts.get(probe.HEARTBEAT_COUNT_KEY, 0) == 1


def test_t9_seed_rules_has_zero_production_importers() -> None:
    """④ seed rule：``backend/app`` 零导入者、全仓唯一导入者是验收脚本（AST 证据）。

    **这本身就是 E8.4 需要的证据**：删除该表不会影响任何生产路径。
    """

    def _import_hits(paths: Iterable[Path]) -> list[tuple[str, str]]:
        hits: list[tuple[str, str]] = []
        for path in paths:
            if path.name == "seed_rules.py" or "__pycache__" in path.parts:
                continue
            tree = _parse(path.read_text(encoding="utf-8"), str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    hits.extend(
                        (path.as_posix(), alias.name)
                        for alias in node.names
                        if "seed_rules" in alias.name
                    )
                elif isinstance(node, ast.ImportFrom):
                    if node.module and "seed_rules" in node.module:
                        hits.append((path.as_posix(), node.module))
                    hits.extend(
                        (path.as_posix(), alias.name)
                        for alias in node.names
                        if "seed_rules" in alias.name
                    )
        return hits

    app_hits = _import_hits(sorted(_APP_DIR.rglob("*.py")))
    assert app_hits == [], app_hits
    repo_hits = _import_hits(
        sorted(_REPO_ROOT.glob("*.py")) + sorted((_REPO_ROOT / "tests").rglob("*.py"))
    )
    assert [Path(path).relative_to(_REPO_ROOT).as_posix() for path, _name in repo_hits] == [
        "acceptance_run.py"
    ], repo_hits

    entry = _entry("seed_rule_table_unconsumed")
    assert entry.instrumented is False
    assert entry.producer == "none"
    assert entry.coverage_gap
    assert entry.coverage_complete is False
    assert entry.known_call_sites == ("acceptance_run.py::<module>",)
    assert "seed_rule_table_unconsumed" not in _code_note_keys(_app_python_sources())
    # 登记点不得腐烂：唯一导入者确实存在且确实导入
    script = (_REPO_ROOT / "acceptance_run.py").read_text(encoding="utf-8")
    assert "from app.services.seed_rules import ALL_SEED_RULES" in script


# ============================================================================
# T8：check_category 分派**只计 category-driven 分支**
# ============================================================================


def _rule(
    tenant_id: uuid.UUID,
    rule_set_id: uuid.UUID,
    rule_no: int,
    *,
    doc_type: Optional[str],
    check_category: Optional[str],
    structure: Optional[dict] = None,
) -> Rule:
    return Rule(
        tenant_id=tenant_id,
        rule_set_id=rule_set_id,
        rule_no=rule_no,
        doc_type=doc_type,
        check_category=check_category,
        rule_text=f"E8.1 用例规则 {rule_no}",
        tolerance={},
        enabled=True,
        status="confirmed",
        structure=structure,
    )


def test_t8_dispatch_counts_only_category_driven_branches(monkeypatch) -> None:
    """⑤ 四条 category-driven 分派被计数；普通结构化规则**不进**这一类。"""

    from neo4j_fakes import FakeNeo4jClient

    from app import constants as C
    from app.services import graph_builder_service

    with _tenant_scope("E81 T8 构图分派") as (db, tenant_id):
        rule_set = RuleSet(tenant_id=tenant_id, name=f"e81-graph-{uuid.uuid4().hex[:6]}")
        db.add(rule_set)
        db.commit()

        structured = {
            "assertion": {
                "source": {"field": "总价"},
                "operator": "==",
                "target": {"field": "金额"},
            }
        }
        db.add_all(
            [
                # ① 齐套性（有类型）⇒ 分派本体
                _rule(tenant_id, rule_set.id, 1, doc_type="代理协议", check_category=C.CHECK_COMPLETENESS),
                # ② 印章（有类型）⇒ 分派本体
                _rule(tenant_id, rule_set.id, 2, doc_type="代理协议", check_category=C.CHECK_STAMP),
                # ③ 齐套性（缺类型）⇒ 跳过分支（同样是 category-driven）
                _rule(tenant_id, rule_set.id, 3, doc_type=None, check_category=C.CHECK_COMPLETENESS),
                # ④ 印章（缺类型）⇒ 跳过分支
                _rule(tenant_id, rule_set.id, 4, doc_type=None, check_category=C.CHECK_STAMP),
                # ⑤ 普通结构化规则（无 check_category）⇒ **不得**进这一类
                _rule(
                    tenant_id,
                    rule_set.id,
                    5,
                    doc_type="代理协议",
                    check_category=None,
                    structure=structured,
                ),
            ]
        )
        db.commit()

        # 不自己开窗：begin / flush **都由生产代码**（``build_graph``）负责
        response = graph_builder_service.build_graph(
            db, tenant_id, rule_set.id, neo4j=FakeNeo4jClient()
        )
        assert response.rule_count == 5
        assert probe.current_scope() is None  # 运行终点已清窗
        rows = _events(db, tenant_id)
        counts = {
            key: value
            for row in rows
            for key, value in _counts_of(row).items()
            if key != "branch_probe_runs"
        }
        _record_fired(set(counts))
        assert counts == {
            "graph_build_dispatch_completeness": 1,
            "graph_build_dispatch_stamp": 1,
            "graph_build_dispatch_completeness_skipped": 1,
            "graph_build_dispatch_stamp_skipped": 1,
        }
        # 普通结构化规则确实被转换了（否则"不进这一类"可能是因为它根本没跑）
        assert not any(key.endswith("structured") for key in counts)
        assert {row.stage for row in rows} == {"graph"}
        merged = {}
        for row in rows:
            merged.update(_counts_of(row))
        assert merged["branch_probe_runs"] == 1
        assert set(merged) - {"branch_probe_runs"} == set(counts)
        # 全部是 check_category 原因码（没有别的类混进来）
        assert {row.reason_code for row in rows if row.reason_code} == {
            probe.REASON_CODE_CHECK_CATEGORY_DISPATCH
        }
        # 失败路径不回 flush（如实登记的危险方向）：无规则 ⇒ 抛错且零事件
        empty_set = RuleSet(tenant_id=tenant_id, name=f"e81-empty-{uuid.uuid4().hex[:6]}")
        db.add(empty_set)
        db.commit()
        before = len(_events(db, tenant_id))
        with pytest.raises(ValueError):
            graph_builder_service.build_graph(
                db, tenant_id, empty_set.id, neo4j=FakeNeo4jClient()
            )
        probe.reset()
        assert len(_events(db, tenant_id)) == before


# ============================================================================
# T10 / T11 / T12：flush 安全（绝不抛 / Kill switch / 同 scope 幂等 / 未知键）
# ============================================================================


def test_t10_flush_never_raises_and_kill_switch_writes_nothing() -> None:
    with _tenant_scope("E81 T10 kill switch") as (db, tenant_id):
        # 无窗口 ⇒ 0 条（不伪造心跳）
        assert probe.flush(db, stage="review", scope_id="s") == 0

        probe.begin(tenant_id, scope_id="kill", refs={"review_task_id": uuid.uuid4()})
        probe.note("graph_review_legacy_snapshot")
        metrics.set_metrics_write_enabled(False)
        assert probe.flush(db, stage="review", scope_id="kill") == 0
        db.commit()
        assert _events(db, tenant_id) == []
        metrics.set_metrics_write_enabled(None)
        probe.reset()

        # 未知 stage ⇒ 0 条且不抛（stage 闭集外绝不写）
        probe.begin(tenant_id, scope_id="bad-stage")
        probe.note("graph_review_legacy_snapshot")
        assert probe.flush(db, stage="not-a-stage", scope_id="bad-stage") == 0
        probe.reset()

        # 坏 session（record_event 抛错）⇒ 不抛、窗口已清、返回 0
        class _BrokenSession:
            def add(self, *_args: Any, **_kwargs: Any) -> None:
                raise RuntimeError("boom")

        probe.begin(tenant_id, scope_id="broken")
        probe.note("graph_review_legacy_snapshot")
        assert probe.flush(_BrokenSession(), stage="review", scope_id="broken") == 0  # type: ignore[arg-type]
        assert probe.active_counts() == {}
        assert probe.current_scope() is None


def test_t11_same_scope_flush_is_idempotent() -> None:
    """同 scope 幂等：第一次 flush 写事件并清窗口；重复 flush 不再写（零重复计数）。"""

    with _tenant_scope("E81 T11 scope 幂等") as (db, tenant_id):
        probe.begin(tenant_id, scope_id="run-1", refs={"review_task_id": uuid.uuid4()})
        probe.note("graph_review_legacy_snapshot")
        probe.note("graph_review_legacy_snapshot")
        # 不同 scope 的 flush **不消费**别人的窗口（且不动窗口）
        assert probe.flush(db, stage="review", scope_id="run-2") == 0
        assert probe.active_counts() == {"graph_review_legacy_snapshot": 2}
        assert probe.flush(db, stage="review", scope_id="run-1") == 2
        db.commit()
        assert probe.flush(db, stage="review", scope_id="run-1") == 0

        events = _events(db, tenant_id)
        assert len(events) == 2
        heartbeat = [event for event in events if event.reason_code is None]
        assert len(heartbeat) == 1
        assert _counts_of(heartbeat[0]) == {probe.HEARTBEAT_COUNT_KEY: 1}
        hits = [event for event in events if event.reason_code is not None]
        assert len(hits) == 1
        assert _counts_of(hits[0]) == {"graph_review_legacy_snapshot": 2}


def test_t12_unknown_keys_are_not_counted_and_never_raise() -> None:
    with _tenant_scope("E81 T12 未知键") as (db, tenant_id):
        probe.begin(tenant_id, scope_id="unknown")
        probe.note("definitely_not_registered")
        probe.note("")
        probe.note(123)  # type: ignore[arg-type]
        probe.note(None)  # type: ignore[arg-type]
        assert probe.active_counts() == {}
        assert probe.flush(db, stage="review", scope_id="unknown") == 1  # 只有心跳
        db.commit()
        rows = _events(db, tenant_id)
        assert len(rows) == 1 and rows[0].reason_code is None
        assert _counts_of(rows[0]) == {probe.HEARTBEAT_COUNT_KEY: 1}


# ============================================================================
# T13：zero_hit_report 的"零命中 / 没插桩 / 没流量"三分（5 场景）
# ============================================================================


def _entry(key: str) -> probe.LegacyBranchEntry:
    for entry in probe.LEGACY_BRANCH_INVENTORY:
        if entry.key == key:
            return entry
    raise AssertionError(f"清单里没有 {key}")


def _clone(entry: probe.LegacyBranchEntry, **overrides: Any) -> probe.LegacyBranchEntry:
    """在**真键**上改写元数据（``entries=`` 覆盖就是为这类机械取证准备的）。

    复用真键的原因：``note()`` 只认 ``KNOWN_KEYS``（不伪造命中），所以"有命中"场景
    必须走真实插桩键 + 真实 reason_code 才成立。
    """

    import dataclasses

    return dataclasses.replace(entry, **overrides)


def test_t13_zero_hit_report_distinguishes_the_three_cases(world: World) -> None:
    ok = _clone(_entry("graph_review_legacy_snapshot"), instrumented=True, coverage_gap=())
    gap = _clone(
        _entry("normalizer_field_alias_table"),
        instrumented=True,
        coverage_gap=("synthetic_uncovered_call_site",),
    )
    dead = _clone(
        _entry("seed_rule_table_unconsumed"),
        instrumented=False,
        producer="none",
        coverage_gap=("synthetic_no_producer",),
    )
    entries = (ok, gap, dead)

    # 场景①：完全没有事件 ⇒ 心跳缺失 ⇒ instrumented+覆盖完整的键也**不可删**
    with _tenant_scope("E81 场景①无事件") as (db, tenant_id):
        report = probe.zero_hit_report(db, tenant_id, entries=entries)
        assert report["probe_runs"] == 0 and report["heartbeat_seen"] is False
        assert report["deletable_keys"] == []
        by_key = {item["key"]: item for item in report["keys"]}
        assert by_key["graph_review_legacy_snapshot"]["blocked_reason"] == "no_traffic"
        assert by_key["normalizer_field_alias_table"]["blocked_reason"] == "coverage_incomplete"
        assert by_key["seed_rule_table_unconsumed"]["blocked_reason"] == "not_instrumented"
        assert report["blocked_counts"] == {
            "not_instrumented": 1,
            "coverage_incomplete": 1,
            "no_traffic": 1,
            "hit": 0,
        }

    # 场景②：只有心跳（有流量、零命中）⇒ 覆盖完整且已插桩的键**可删**
    with _tenant_scope("E81 场景②仅心跳") as (db, tenant_id):
        probe.begin(tenant_id, scope_id="hb")
        assert probe.flush(db, stage="review", scope_id="hb") == 1
        db.commit()
        report = probe.zero_hit_report(db, tenant_id, entries=entries)
        assert report["probe_runs"] == 1 and report["heartbeat_seen"] is True
        assert report["deletable_keys"] == ["graph_review_legacy_snapshot"]
        by_key = {item["key"]: item for item in report["keys"]}
        assert by_key["graph_review_legacy_snapshot"]["hits"] == 0
        assert by_key["graph_review_legacy_snapshot"]["events"] == 0
        assert by_key["normalizer_field_alias_table"]["blocked_reason"] == "coverage_incomplete"
        assert by_key["seed_rule_table_unconsumed"]["blocked_reason"] == "not_instrumented"

        # 场景④（复用同一租户）：覆盖不全（有流量、零命中，但有未覆盖调用点）⇒ 仍不可删
        gap_report = probe.zero_hit_report(db, tenant_id, entries=(gap,))
        assert gap_report["coverage_complete"] is False
        assert gap_report["coverage_gap_keys"] == ["normalizer_field_alias_table"]
        assert gap_report["keys"][0]["blocked_reason"] == "coverage_incomplete"
        assert gap_report["deletable_keys"] == []

        # 场景⑤：没插桩（有流量、零命中也不例外）⇒ 不可删
        dead_report = probe.zero_hit_report(db, tenant_id, entries=(dead,))
        assert dead_report["uninstrumented_keys"] == ["seed_rule_table_unconsumed"]
        assert dead_report["keys"][0]["coverage_complete"] is False
        assert dead_report["keys"][0]["blocked_reason"] == "not_instrumented"
        assert dead_report["deletable_keys"] == []

    # 场景③：有命中 ⇒ 该键不可删（其它键不受牵连）
    with _tenant_scope("E81 场景③有命中") as (db, tenant_id):
        probe.begin(tenant_id, scope_id="hit")
        probe.note("graph_review_legacy_snapshot")
        assert probe.flush(db, stage="review", scope_id="hit") == 2
        db.commit()
        report = probe.zero_hit_report(db, tenant_id, entries=entries)
        assert report["probe_runs"] == 1
        assert report["hit_keys"] == ["graph_review_legacy_snapshot"]
        by_key = {item["key"]: item for item in report["keys"]}
        assert by_key["graph_review_legacy_snapshot"]["hits"] == 1
        assert by_key["graph_review_legacy_snapshot"]["events"] == 1
        assert by_key["graph_review_legacy_snapshot"]["deletable"] is False
        assert by_key["graph_review_legacy_snapshot"]["blocked_reason"] == "hit"
        assert report["deletable_keys"] == []

    # 真实清单：三分语义必须落到真键上（不是只有合成键成立）
    with _tenant_scope("E81 场景⑥真实清单") as (db, tenant_id):
        probe.begin(tenant_id, scope_id="real")
        assert probe.flush(db, stage="review", scope_id="real") == 1
        db.commit()
        real = probe.zero_hit_report(db, tenant_id)
        assert real["probe_runs"] == 1
        real_by_key = {item["key"]: item for item in real["keys"]}
        seed = real_by_key["seed_rule_table_unconsumed"]
        assert seed["instrumented"] is False
        assert seed["coverage_complete"] is False
        assert seed["blocked_reason"] == "not_instrumented"
        # 整表覆盖语义 = "至少有一个已插桩键 ∧ 所有已插桩键都覆盖完整"（空集合不得判真）
        instrumented = [
            entry for entry in probe.LEGACY_BRANCH_INVENTORY if entry.instrumented
        ]
        assert real["coverage_complete"] is (
            bool(instrumented) and all(entry.coverage_complete for entry in instrumented)
        )
        # 覆盖缺口必须**显式**出现在报告里（不论该键是否已插桩）
        assert set(real["coverage_gap_keys"]) == {
            entry.key for entry in probe.LEGACY_BRANCH_INVENTORY if entry.coverage_gap
        }
        assert real["coverage_gap_keys"]
        # 给 E8.4 运维的机读摘要（``-s`` 时可见；默认被 pytest 捕获）
        import json

        print(
            json.dumps(
                {
                    key: real[key]
                    for key in (
                        "probe_runs",
                        "heartbeat_seen",
                        "coverage_complete",
                        "instrumented_keys",
                        "uninstrumented_keys",
                        "coverage_gap_keys",
                        "hit_keys",
                        "deletable_keys",
                        "blocked_counts",
                    )
                }
                | {
                    "sample_blocked_reason": {
                        key: real_by_key[key]["blocked_reason"]
                        for key in (
                            "graph_review_legacy_snapshot",
                            "review_legacy_check_time_logic",
                            "classifier_contract_default",
                            "seed_rule_table_unconsumed",
                        )
                    }
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        # 另一租户查不到 ⇒ 租户隔离（分母不会串租户）
        assert probe.zero_hit_report(db, world.tenant_b)["probe_runs"] == 0


# ============================================================================
# T14：纯函数特征化（输入输出**逐字节不变**）
# ============================================================================


def test_t14_pure_functions_are_characterized_byte_for_byte() -> None:
    """分类器 / 三个规范化函数 / ``_find_rule`` 的输入输出冻结。

    这些函数是"触即迁"的对象；本任务**只加观测**，返回值必须逐字节不变。
    """

    from app import constants as C
    from app.services.doc_normalizer import (
        normalize_doc_type,
        normalize_extracted_keys,
        resolve_field_aliases,
    )
    from app.services.file_classifier import classify_file
    from app.services.review_service import _find_rule

    cases = [
        ("出口代理协议.pdf", None, (C.DOC_AGENCY_AGREEMENT, True)),
        ("委托出口确认单-2026.pdf", None, (C.DOC_ENTRUST_CONFIRM, True)),
        ("装箱单.pdf", None, (C.DOC_PACKING_LIST, False)),
        ("CNPAY12345678_水单.pdf", None, (C.DOC_PAY_VOUCHER, True)),
        ("SH99887766_银行回单.pdf", None, (C.DOC_RECEIVE_VOUCHER, True)),
        ("某公司水单.pdf", None, (C.DOC_RECEIVE_VOUCHER, True)),
        ("补充合同.pdf", None, (C.DOC_SALES_CONTRACT, False)),
        ("电子发票.pdf", None, (C.DOC_SALES_INVOICE, False)),
        ("照片.jpg", None, (C.DOC_OTHER, False)),
        ("报关单.pdf", None, (C.DOC_CUSTOMS_DECLARATION, True)),
        (C.DOC_CUSTOMS_DECLARATION + ".pdf", {C.DOC_CUSTOMS_DECLARATION: False},
         (C.DOC_CUSTOMS_DECLARATION, False)),
    ]
    for filename, registry, expected in cases:
        assert classify_file(filename, registry=registry) == expected, filename

    assert normalize_doc_type(None, "报关单") == C.DOC_CUSTOMS_DECLARATION
    assert normalize_doc_type(None, "未识别类型甲") == "未识别类型甲"
    assert normalize_doc_type(None, "") == ""
    assert resolve_field_aliases(None, C.DOC_CUSTOMS_DECLARATION) == dict(
        C.FIELD_ALIASES[C.DOC_CUSTOMS_DECLARATION]
    )
    assert resolve_field_aliases(None, "不存在的类型") == {}
    assert normalize_extracted_keys(
        None,
        C.DOC_CUSTOMS_DECLARATION,
        {"金额": 12, "币种": "USD", "备注-自定义": "保留原文"},
    ) == {"总价": 12, "币别": "USD", "备注-自定义": "保留原文"}
    assert normalize_extracted_keys(None, C.DOC_PACKING_LIST, {"总数量": 3}) == {
        "数量": 3,
    }
    assert normalize_extracted_keys(None, "不存在的类型", {"甲": 1}) == {"甲": 1}

    rule_a = object()
    rule_b = object()
    rules_by_key = {(C.DOC_CUSTOMS_DECLARATION, C.CHECK_COMPLETENESS): [rule_a, rule_b]}
    assert _find_rule(rules_by_key, C.DOC_CUSTOMS_DECLARATION, C.CHECK_COMPLETENESS) is rule_a
    assert _find_rule(rules_by_key, C.DOC_CUSTOMS_DECLARATION, C.CHECK_STAMP) is None


# ============================================================================
# T0（文件末尾：运行期覆盖账）：每个 instrumented 键都被真实入口按响过
# ============================================================================


def _ledger_violations(fired: Iterable[str], instrumented: Iterable[str]) -> list[str]:
    """运行期覆盖账的判据：**少按响**与**多出来**都要报（可被反向探针直接调用）。"""

    fired_set, expected = set(fired), set(instrumented)
    return [f"未按响: {key}" for key in sorted(expected - fired_set)] + [
        f"未登记: {key}" for key in sorted(fired_set - expected)
    ]


def test_t0b_ledger_check_has_teeth() -> None:
    """反向探针：只按响一部分键时，覆盖账**必须**报红（否则 T0 是空转）。"""

    instrumented = sorted(
        entry.key for entry in probe.LEGACY_BRANCH_INVENTORY if entry.instrumented
    )
    assert _ledger_violations(instrumented, instrumented) == []
    assert _ledger_violations(instrumented[:-1], instrumented) == [
        f"未按响: {instrumented[-1]}"
    ]
    assert _ledger_violations(instrumented + ["ghost"], instrumented) == ["未登记: ghost"]


def test_t0_every_instrumented_key_has_a_real_entry_test(request) -> None:
    """杜绝"判据写出来却没接线"：静态登记 +（生产者用例全收集时）运行期覆盖账对账。

    运行期账只在**全部生产者用例都被收集**时校验：``-k`` / ``--lf`` 等子集运行不假红
    （子集必然只按响一部分键）。反过来，全集下"少按响一个键"**必须**报红——就地模拟，
    见下方反向断言与 :func:`test_t0b_ledger_check_has_teeth`。
    """

    instrumented = {
        entry.key for entry in probe.LEGACY_BRANCH_INVENTORY if entry.instrumented
    }
    assert set(REAL_ENTRY_TESTS) == instrumented, (
        sorted(instrumented - set(REAL_ENTRY_TESTS)),
        sorted(set(REAL_ENTRY_TESTS) - instrumented),
    )
    source = Path(__file__).read_text(encoding="utf-8")
    for key, (test_name, token) in REAL_ENTRY_TESTS.items():
        func = globals().get(test_name)
        assert callable(func), (key, test_name)
        body = _function_source(source, test_name)
        assert token in body, (key, test_name, token)

    producer_tests = {test_name for test_name, _token in REAL_ENTRY_TESTS.values()}
    collected = {item.name for item in request.session.items}
    if not producer_tests <= collected:
        pytest.skip(
            "运行期覆盖账只在生产者用例全部被收集时校验（子集 / --lf 不假红）："
            f"缺 {sorted(producer_tests - collected)}"
        )
    assert _ledger_violations(_FIRED, instrumented) == []
    # 全集下的反向证明：把**本次真的按响过的一个键**去掉 ⇒ 覆盖账必红
    sample = sorted(_FIRED)[0]
    assert _ledger_violations(_FIRED - {sample}, instrumented) == [f"未按响: {sample}"]


def _function_source(source: str, name: str) -> str:
    tree = _parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(source, node) or ""
    return ""
