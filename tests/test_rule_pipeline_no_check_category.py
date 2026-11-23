# -*- coding: utf-8 -*-
"""Task E8.2 / ⑤：**新发布版本的执行链不使用 ``check_category``** 的守卫
（零 DB 写入 / 零网络 / 零真实 LLM / 零真实 Neo4j）。

**⑤ 的 DoD（拆解书实现顺序 5）**：``check_category`` dispatch **新发布版本完全不使用**；
旧版本只读兼容。

判据（以及为什么这么写）：

1. **"读取 0 次"而不是"字面量 0 次"**。新链路 = ``canonical_ast``
   （:mod:`app.rule_ir`）→ :mod:`app.services.rule_execution_compiler` →
   :mod:`app.services.rule_graph_projector` → :mod:`app.services.versioned_graph_service`。
   这条链上 ``check_category`` 只出现在**说明文字**里（编译器模块 docstring 点名"删除该分派"），
   以及 :data:`LEGACY_ADVISORY_REASONS` 的 ``check_category_omitted`` 原因码里（它说明的正是
   "类别**不是**事实源"）。把判据写成"字面量出现为 0"会把这两处**证明分派已删**的文字判成违规，
   逼着后来者删掉解释；写成"名称 / 属性 / 取值**读取**为 0"才是真正要守的性质：
   没有任何代码路径**消费**它。docstring 与注释允许提及。
2. **表结构**：``RuleRevision`` / ``RuleSetVersionItem``（版本图的两张来源表）**没有**该列；
   旧 :class:`app.models.rule.Rule`（mutable live rules）有——这正是"旧版本只读兼容"的边界。
3. **不阻断**：``check_category_omitted ∈ LEGACY_ADVISORY_REASONS``（advisory 明细），
   且∉ ``LEGACY_SKIP_REASONS``；兼容边照常产出，旧图谱引擎仍能消费。
4. **投影不把它变回事实源**：``rule_projection.build_projection_row`` 对版本化 AST 一律写
   ``check_category=None``（``PROJECTION_COLUMNS`` 里那条"**有意置空**"的说明）。

**诚实边界（必须登记，否则 DoD 会被误读成"零命中"）**：新链路之外的**旧消费者仍在读**
``check_category`` —— 旧图 ``graph_builder_service.build_graph`` 的四条 category-driven 分派
**原地保留**（E8.1 的四条 ``graph_build_dispatch_*`` 探针键**永不可删**）、V1 旧四类检查
（``review_service``）、旧图 rel_props（``graph_review_service``）、判定分级
（``result_meta.compute_severity``，**点名项**：类别为 ``None`` 的分级后果属 ⑥ 生效面）、
旧 live 表导入/回填等。:data:`LEGACY_READERS_OUT_OF_SCOPE` **逐条登记"哪一行、为什么"**并
**反向断言它们仍在**（谁顺手删掉就红；退役走 E8.4 并同步本表），同时要求"实测读取文件集"
与登记表**双向相等**（新链路上多一个读取者同样红）。本表即 **E8.3 runbook 的输入**。
⇒ ⑤ 的 DoD 只是"**新版本不用**"，**不是**"旧路径零命中"，更**不是**"没有后果"。
"""

from __future__ import annotations

import ast
import hashlib
import sys
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
_APP_DIR = _BACKEND_DIR / "app"
_RULE_IR_TESTS = _TEST_DIR / "rule_ir"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR), str(_RULE_IR_TESTS)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

from db_safety import bind_test_database  # noqa: E402

bind_test_database()  # 必须早于任何 app.* 导入（详见 tests/db_safety.py）

import rule_ir_world as irw  # noqa: E402

from app.models.rule import Rule as LegacyLiveRule  # noqa: E402
from app.models.rule_lifecycle import RuleRevision, RuleSetVersion, RuleSetVersionItem  # noqa: E402
from app.rule_ir import canonicalize_ast  # noqa: E402
from app.services import legacy_branch_probe as probe  # noqa: E402
from app.services import rule_execution_compiler as comp  # noqa: E402
from app.services import rule_graph_projector as projector  # noqa: E402
from app.services import rule_projection  # noqa: E402
from app.services import versioned_graph_service as vgs  # noqa: E402

#: 新发布版本执行链的 **AST 闭包**（"canonical AST → 计划 → 投影 → 版本图"）。
#: ``app/rule_ir`` 是 ``canonical_ast`` 的**生产者**，与三个服务同属这一条链；
#: ``app/models`` 不在闭包里：它们是**表结构声明**（"有没有这一列"由下面的表结构用例单独钉），
#: 而旧 :class:`app.models.rule.Rule` 的 ``__repr__`` 仍会**显示**它——那是旧表的展示分支。
NEW_PIPELINE_CLOSURE: tuple[str, ...] = (
    "backend/app/services/rule_execution_compiler.py",
    "backend/app/services/rule_graph_projector.py",
    "backend/app/services/versioned_graph_service.py",
    "backend/app/rule_ir/__init__.py",
    "backend/app/rule_ir/canonicalize.py",
    "backend/app/rule_ir/operators.py",
    "backend/app/rule_ir/schema.py",
    "backend/app/rule_ir/validators.py",
)

#: 被判为"读取"的形态（**不是**子串匹配，故 ``check_category_omitted`` 不误报）。
_READ_NAME = "check_category"

#: E8.1 登记的四条 category-driven 分派键（**永不可删**：旧图仍要跑）。
LEGACY_DISPATCH_KEYS: tuple[str, ...] = (
    "graph_build_dispatch_completeness_skipped",
    "graph_build_dispatch_stamp_skipped",
    "graph_build_dispatch_completeness",
    "graph_build_dispatch_stamp",
)

#: **仍读 ``check_category`` 的旧消费者**（新链路闭包之外）——"新版本不用"这句话的**全边界**。
#:
#: 逐条 ``(文件, 源码原文, 为什么本增量不动 / 归谁)``：源码原文必须**仍**在文件里
#: （**反向断言**：谁顺手删了它，本表就红，退役必须走 E8.4 并同步更新本表）；
#: 文件全集还必须与"实测读取文件集"**相等**（新链路里**多**一个读取者同样红）。
#: 本表同时是 **E8.3 runbook 的输入**：切换前要确认这些消费者都在旧版本只读兼容范围内。
#:
#: **特别点名**：``result_meta.py:compute_severity`` 是**真分派**（``if check_category ==
#: CHECK_COMPLETENESS: return SEVERITY_HIGH``）。类别为 ``None`` 时（新版本投影行）**分级后果
#: 属 ⑥ 生效面** ⇒ **本增量不修，只点名登记**；否则"新版本不用 check_category"会被误读成
#: "没有后果"。
#: **"有意置空"不是消费**：``rule_projection`` 写 ``check_category=None``、``review_version_pin``
#: 原样传播 None——它们把类别**置为无**，正是"新版本不用"的落点，故单列 kind=write_none。
LEGACY_READERS_OUT_OF_SCOPE: tuple[tuple[str, str, str], ...] = (
    # ---- 审查者点名的消费者（含 ⑤ 边界的关键后果） ----
    (
        "backend/app/services/result_meta.py",
        "if check_category == CHECK_COMPLETENESS:",
        "⑥ 生效面（点名）：severity 分级真分派；类别为 None 的分级后果本增量不修",
    ),
    (
        "backend/app/services/review_service.py",
        "rules_by_key.setdefault((rule.doc_type, rule.check_category), []).append(rule)",
        "V1 旧四类检查按 (doc_type, check_category) 取规则（E8.4 退役对象）",
    ),
    (
        "backend/app/services/review_service.py",
        "rules = rules_by_key.get((doc_type, check_category), [])",
        "同上：legacy 档规则查找键（E8.4）",
    ),
    (
        "backend/app/services/review_service.py",
        "result, rule.check_category if rule else None, detail or {}",
        "V1 判定入口把类别透给 severity（E8.4）",
    ),
    (
        "backend/app/services/review_service.py",
        'check_category=r.check_category or "",',
        "结果落库行 / 传给建议生成（建议侧已不消费，见下）",
    ),
    (
        "backend/app/services/graph_review_service.py",
        'result, rel_props.get("check_category"), detail',
        "旧图 rel_props → severity（旧图只读兼容，E8.4）",
    ),
    (
        "backend/app/services/graph_review_service.py",
        '"check_category": rel_props.get("check_category"),',
        "旧图 rel_props 透传（只读兼容）",
    ),
    (
        "backend/app/services/review_judge.py",
        "r.severity, r.deviation = result_meta.compute_severity(r.result, r.check_category, detail)",
        "判定结果经 result_meta 分级（承 ⑥ 的后果；E8.4 交接时一并处理）",
    ),
    (
        "backend/app/services/review_judge.py",
        'check_category=intent.get("check_category"),',
        "审查意图 → 结果行（数据透传）",
    ),
    (
        "backend/app/services/rule_import_service.py",
        'check_category_raw = item.get("check_category")',
        "导入直接写 mutable live rules（E8.4 删除对象）",
    ),
    (
        "backend/app/services/rule_import_service.py",
        "if new_check_category and not existing_rule.check_category:",
        "旧 live 行的类别回填（E8.4）",
    ),
    (
        "backend/app/services/rule_service.py",
        "stmt = stmt.where(Rule.check_category == check_category)",
        "旧 live 规则按类别查询/排序（E8.4）",
    ),
    (
        "backend/app/services/review_version_pin.py",
        "check_category=row.check_category,",
        "kind=write_none/传播：版本快照行原样带过（不重算类别）",
    ),
    (
        "backend/app/services/rule_projection.py",
        "check_category=None,",
        "kind=write_none：版本化投影**有意置空**，不把类别变回事实源",
    ),
    (
        "backend/app/services/suggestion_service.py",
        "检查项：{check_category or '-'}",
        "④ 之后仅作**数据**喂 LLM 用户提示词（非分派）",
    ),
    (
        "backend/app/services/suggestion_service.py",
        "return build_suggestion(check_category, doc_type, issue_desc, detail)",
        "④ 之后仅按签名透传；兜底不读取、不参与输出（结构面用例已钉）",
    ),
    # ---- 其余实测读取者（文件全集必须与本表相等） ----
    (
        "backend/app/models/rule.py",
        "self.check_category or '未分类'",
        "旧 live 表的 __repr__ 展示（非分派）",
    ),
    (
        "backend/app/models/correction_knowledge.py",
        '"check_category": normalize_fingerprint_text(check_category),',
        "修正知识指纹键（数据访问）",
    ),
    (
        "backend/app/routers/rules.py",
        "db, ctx.tenant.id, rule_set_id, doc_type, check_category, enabled_only,",
        "旧 live 规则列表的查询参数透传（E8.4）",
    ),
    (
        "backend/app/services/check_intent_service.py",
        "select(Rule.check_category, func.count(Rule.id))",
        "旧 live 表按类别聚合/改名比对（E8.4）",
    ),
    (
        "backend/app/services/correction_clusterer.py",
        "check_category=row.check_category,",
        "修正聚类桶键（数据）",
    ),
    (
        "backend/app/services/correction_ledger.py",
        "check_category=check_category,",
        "修正账本列/落库（数据）",
    ),
    (
        "backend/app/services/exception_inbox_service.py",
        '"check_category": row.check_category,',
        "例外收件箱行输出（数据）",
    ),
    (
        "backend/app/services/graph_builder_service.py",
        "if rule.check_category == CHECK_COMPLETENESS and not rule.doc_type:",
        "旧图四条 category-driven 分派**原地保留**（E8.1 登记的四条探针键，退役归 E8.4）",
    ),
    (
        "backend/app/services/graph_projection_compare.py",
        '"check_category": _text(getattr(item, "check_category", None)),',
        "投影对比行输出（数据）",
    ),
    (
        "backend/app/services/knowledge_candidate_service.py",
        '"check_category": member.check_category,',
        "知识候选行输出（数据）",
    ),
    (
        "backend/app/services/knowledge_evaluator.py",
        "check_category=event.check_category,",
        "知识评测事件输入（数据）",
    ),
    (
        "backend/app/services/knowledge_read_service.py",
        '"check_category": row.check_category,',
        "知识读侧行输出（数据）",
    ),
    (
        "backend/app/services/review_intent.py",
        '"check_category": rule.check_category,',
        "审查意图绑定类别（数据）",
    ),
    (
        "backend/app/services/rule_conflict_detector.py",
        'check_category=str(rule.check_category or ""),',
        "旧冲突检测按类别的语义（E8.4）",
    ),
    (
        "backend/app/services/rule_parse_engine.py",
        'cc = rule.get("check_category", "")',
        "LLM 解析输出的数据键（非分派）",
    ),
    (
        "backend/app/services/rule_parse_skill_service.py",
        '"check_category": "检查类别",',
        "解析 skill 的字段标签（数据键）",
    ),
    (
        "backend/app/services/rule_shadow_adapter.py",
        '"check_category": _text_of(view.check_category) or None,',
        "shadow 适配的旧形状（E8.4）",
    ),
    (
        "backend/app/services/rule_version_backfill.py",
        'check_category=rule.check_category or "",',
        "历史版本回填的旧形状（E8.4）",
    ),
    (
        "backend/app/services/seed_rules.py",
        '"check_category": check_category,',
        "seed 规则数据（E8.2/③ 迁移对象）",
    ),
)

#: 实测"仍在读取 ``check_category``"的文件全集（= 上表去重后的文件集）；
#: 与实测集合**双向相等**才通过（多一个未登记读取者 ⇒ 红）。
REGISTERED_READER_FILES: frozenset[str] = frozenset(
    rel for rel, _needle, _why in LEGACY_READERS_OUT_OF_SCOPE
)


# ============================================================================
# 扫描器（**接受路径**，故可用 /tmp 副本证明有牙齿）
# ============================================================================


def check_category_reads_in_source(source: str) -> list[str]:
    """返回源码字符串里对 ``check_category`` 的**读取**痕迹（空 = 只字未读）。

    读取 = 名称取值 / 属性取值 / 把它当字符串键用 / 当关键字参数名传；
    **docstring 里的说明文字不算**（那正是在解释"分派已删"），注释 AST 本来就看不见。
    **接受源码字符串**（而非路径）⇒ 登记表核对与反向探针都能替换输入，守卫才可能有牙。
    """

    tree = ast.parse(source)
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None) or []
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                docstrings.add(id(body[0].value))
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id == _READ_NAME:
            out.append(f"line {node.lineno}: 名称读取 {_READ_NAME}")
        elif (
            isinstance(node, ast.Attribute)
            and isinstance(node.ctx, ast.Load)
            and node.attr == _READ_NAME
        ):
            out.append(f"line {node.lineno}: 属性读取 .{_READ_NAME}")
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value == _READ_NAME
            and id(node) not in docstrings
        ):
            out.append(f"line {node.lineno}: 取值字符串 {{'{_READ_NAME}'}}")
        elif isinstance(node, ast.keyword) and node.arg == _READ_NAME:
            out.append(f"line {node.lineno}: 关键字参数 {_READ_NAME}=")
    return sorted(out, key=lambda item: int(item.split()[1].rstrip(":")))


def _sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _inject_after_future_import(source: str, statement: str) -> str:
    """在 ``__future__`` 导入之后插入一行语句（保住 module docstring 的位置）。"""

    tree = ast.parse(source)
    at = 0
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            at = max(at, node.end_lineno or 0)
    lines = source.splitlines(keepends=True)
    return "".join(lines[:at]) + statement + "\n" + "".join(lines[at:])


def check_category_reads(path: Path) -> list[str]:
    """路径版：读文件后交给 :func:`check_category_reads_in_source`。"""

    return check_category_reads_in_source(Path(path).read_text(encoding="utf-8"))


def _repo_source(rel: str) -> str:
    return (_REPO_ROOT / rel).read_text(encoding="utf-8")


def _app_py_files() -> list[str]:
    return sorted(
        path.relative_to(_REPO_ROOT).as_posix()
        for path in _APP_DIR.rglob("*.py")
        if "__pycache__" not in path.parts
    )


def reader_registry_violations(read_source: Any = _repo_source) -> list[str]:
    """核对"**仍在读**"登记表（**接受取源码的函数** ⇒ 可用副本植入证明有牙齿）。

    三类违规：① 登记的源码原文消失（被顺手删了）；② 登记文件已完全不再读取；
    ③ 实测读取文件集漂移（多出未登记读取者 / 登记的文件已不读）。
    """

    violations: list[str] = []
    declared: set[str] = set()
    for rel, needle, why in LEGACY_READERS_OUT_OF_SCOPE:
        if not why:
            violations.append(f"{rel}: 缺登记理由")
        declared.add(rel)
        source = read_source(rel)
        if needle not in source:
            violations.append(f"{rel}: 登记的读取原文已消失 {needle!r}（退役请同步本登记表）")
        elif not check_category_reads_in_source(source):
            violations.append(f"{rel}: 已完全不再读取 check_category ⇒ 本登记表需更新")
    if declared != REGISTERED_READER_FILES:
        violations.append("REGISTERED_READER_FILES 与 LEGACY_READERS_OUT_OF_SCOPE 不一致")
    discovered = {
        rel for rel in _app_py_files() if check_category_reads_in_source(read_source(rel))
    }
    if discovered != declared:
        violations.append(
            "读取文件集漂移：未登记 "
            f"{sorted(discovered - declared)} / 已消失 {sorted(declared - discovered)}"
        )
    return violations


# ============================================================================
# 1. AST 闭包：check_category 读取 0 次
# ============================================================================


def test_new_pipeline_closure_never_reads_check_category() -> None:
    total_bytes = 0
    for rel in NEW_PIPELINE_CLOSURE:
        path = _REPO_ROOT / rel
        assert path.is_file(), rel
        reads = check_category_reads(path)
        assert reads == [], (rel, reads)
        total_bytes += path.stat().st_size
    assert len(NEW_PIPELINE_CLOSURE) == 8
    assert total_bytes > 100_000, "扫描覆盖面自证：闭包必须真的读到源码"

    # 正面自证（**不绑排版**）：这个 token **确实在文件里出现过**（docstring + advisory 原因码），
    # 而读取是 0 次 —— 判据是"读取为 0"，不是"字面量为 0"。
    compiler_source = (_REPO_ROOT / NEW_PIPELINE_CLOSURE[0]).read_text(encoding="utf-8")
    assert "check_category" in compiler_source
    assert "check_category" in (comp.__doc__ or "")
    assert "check_category_omitted" in compiler_source
    assert "E8.2" in (comp.__doc__ or "")


def test_closure_is_the_real_canonical_ast_to_versioned_graph_chain() -> None:
    """闭包不是纸面清单：三段必须真接得上（AST 生产者 → 编译器 → 投影器 → 版本图服务）。"""

    atomic = irw.golden_atomic_asts()[0]
    canonical = canonicalize_ast(atomic)
    assert isinstance(canonical, Mapping) and canonical.get("statement")

    plan = comp.compile_execution_plan(canonical)
    assert plan.status != "non_executable"
    assert plan.plan_hash

    ref = projector.plan_ref_from_plan("golden-1", plan)
    projection = projector.project_plan_set(
        graph_id="g-e82",
        tenant_id=uuid.uuid4(),
        entries=[ref],
        version_id=uuid.uuid4(),
        schema_version="1",
    )
    assert projection.edges, "投影产物不得为空（否则闭包断言没有覆盖真实链路）"
    # 版本图服务**就是**用的同一个投影器（`from . import rule_graph_projector as projector`）
    assert vgs.projector is projector


def test_legacy_readers_are_registered_and_still_read() -> None:
    """"新版本不用"的全边界：仍在读的旧消费者逐条登记，且**每一条都仍在读**。"""

    violations = reader_registry_violations()
    assert violations == [], violations
    # 点名项必须在场（⑥ 生效面 + V1 主路径 + 旧图 + 写 None）
    registered = {(rel, needle) for rel, needle, _why in LEGACY_READERS_OUT_OF_SCOPE}
    assert ("backend/app/services/result_meta.py", "if check_category == CHECK_COMPLETENESS:") in registered
    assert ("backend/app/services/rule_projection.py", "check_category=None,") in registered
    assert ("backend/app/services/graph_builder_service.py",
            "if rule.check_category == CHECK_COMPLETENESS and not rule.doc_type:") in registered
    assert len(REGISTERED_READER_FILES) >= 20
    # 闭包内 0 读取、闭包外仍有 N 个读取者 —— 两端都如实
    assert not (REGISTERED_READER_FILES & set(NEW_PIPELINE_CLOSURE))
    assert len(REGISTERED_READER_FILES) >= 20


def test_reader_registry_has_teeth(tmp_path: Path) -> None:
    """登记表有牙齿（两向，都在 /tmp 副本上）：

    ① **删一处**登记的读取 ⇒ 必红（"仍在"的反向断言）；
    ② **新链路里多一个**未登记读取者 ⇒ 必红（防止"新版本不用"被悄悄破坏）。
    """

    baseline = reader_registry_violations()
    assert baseline == [], baseline

    def deleted_one(rel: str) -> str:
        source = _repo_source(rel)
        if rel != "backend/app/services/review_service.py":
            return source
        needle = 'check_category=r.check_category or "",'
        kept = [line for line in source.splitlines(keepends=True) if needle not in line]
        assert len(kept) < len(source.splitlines(keepends=True)), "植入落点不存在，请同步探针"
        return "".join(kept)

    dirty = reader_registry_violations(deleted_one)
    assert any("登记的读取原文已消失" in item for item in dirty), dirty
    assert any("review_service.py" in item for item in dirty), dirty

    def added_one(rel: str) -> str:
        source = _repo_source(rel)
        if rel != "backend/app/services/rule_graph_projector.py":
            return source
        return _inject_after_future_import(source, '_CC = plan.get("check_category")')

    dirty2 = reader_registry_violations(added_one)
    assert any("读取文件集漂移" in item for item in dirty2), dirty2
    assert any("rule_graph_projector.py" in item for item in dirty2), dirty2


def test_guard_has_teeth_when_the_closure_reads_check_category(tmp_path: Path) -> None:
    """守卫有牙齿：``/tmp`` 副本注入两种读取形态 ⇒ 必须变红；生产文件 sha256 前后一致。"""

    compiler = _REPO_ROOT / NEW_PIPELINE_CLOSURE[0]
    before = _sha256(compiler)
    source = compiler.read_text(encoding="utf-8")
    assert check_category_reads(compiler) == []

    by_key = tmp_path / "compiler_reads_by_key.py"
    by_key.write_text(
        _inject_after_future_import(source, '_CC = plan.get("check_category")'), encoding="utf-8"
    )
    hits = check_category_reads(by_key)
    assert any("取值字符串" in item for item in hits), hits

    by_attr = tmp_path / "compiler_reads_by_attr.py"
    by_attr.write_text(
        _inject_after_future_import(source, "_CC = rule.check_category"), encoding="utf-8"
    )
    hits = check_category_reads(by_attr)
    assert any("属性读取" in item for item in hits), hits

    # 反向：不误报——``check_category_omitted`` 与 docstring 提及都不算读取
    assert not any("check_category_omitted" in item for item in check_category_reads(compiler))
    assert _sha256(compiler) == before


# ============================================================================
# 2. 版本图两表无该列（旧 live 表有 ⇒ 边界如实）
# ============================================================================


def test_version_tables_have_no_check_category_column() -> None:
    revision_columns = {column.name for column in RuleRevision.__table__.columns}
    item_columns = {column.name for column in RuleSetVersionItem.__table__.columns}
    assert "check_category" not in revision_columns
    assert "check_category" not in item_columns
    # 正面对照：旧 mutable live 表**有**该列（旧版本只读兼容的载体），证明判据有区分力
    legacy_columns = {column.name for column in LegacyLiveRule.__table__.columns}
    assert "check_category" in legacy_columns


# ============================================================================
# 3. `check_category_omitted` 是 advisory（不阻断）+ 兼容边仍可消费
# ============================================================================


def canonical_golden_plans() -> list[tuple[str, Any]]:
    return [
        (str(atomic["atomic_id"]), comp.compile_execution_plan(canonicalize_ast(atomic)))
        for atomic in irw.golden_atomic_asts()
    ]


def test_check_category_omitted_is_advisory_and_never_blocks() -> None:
    assert "check_category_omitted" in comp.LEGACY_ADVISORY_REASONS
    assert "check_category_omitted" not in comp.LEGACY_SKIP_REASONS
    assert comp.LEGACY_ADVISORY_REASONS.isdisjoint(comp.LEGACY_SKIP_REASONS)

    expressible = 0
    for atomic_id, plan in canonical_golden_plans():
        assert plan.status != "non_executable", atomic_id
        if not plan.legacy["legacy_expressible"]:
            continue
        reasons = {item["reason"] for item in plan.legacy["skipped"]}
        assert "check_category_omitted" in reasons, (atomic_id, reasons)
        assert plan.legacy["legacy_edges"], atomic_id
        # 没有任何 blocking Finding 以 advisory 原因码出现
        blocking_reasons = {finding.reason_code for finding in plan.blocking_findings}
        assert "check_category_omitted" not in blocking_reasons, atomic_id
        expressible += 1
    # 实测：20 条黄金集原子里有 5 条可被旧图表达（其余是 semantic/hybrid 或多证人形状）。
    assert expressible >= 4, "黄金集里可被旧图表达的原子规则应有足够样本"


def test_legacy_compat_edges_are_consumable_by_real_dispatch_compare() -> None:
    """⑤ 的"旧版本只读兼容"落到可执行面：兼容边喂**真** ``_dispatch_compare`` 不报不支持。"""

    from app.services.graph_review_service import _dispatch_compare, _parse_field_node, _props_dict

    import json

    checked = 0
    for atomic_id, plan in canonical_golden_plans():
        for edge in plan.legacy["legacy_edges"]:
            if edge["type"] != comp.LEGACY_REL_COMPARE:
                continue
            operator = edge["attributes"]["operator"]
            src_doc, src_field, src_agg = _parse_field_node(edge["source"])
            tgt_doc, tgt_field, _tgt_agg = _parse_field_node(edge["target"])
            tolerance_params = edge["attributes"].get("tolerance_params")
            if tolerance_params is not None:
                tolerance_params = _props_dict(json.dumps(tolerance_params))
            result, _issue, detail = _dispatch_compare(
                operator=operator,
                src_doc_type=src_doc,
                src_field=src_field,
                tgt_doc_type=tgt_doc,
                tgt_field=tgt_field,
                docs=[],
                tolerance=float(edge["attributes"].get("tolerance") or 0),
                tolerance_params=tolerance_params,
                aggregate=edge["attributes"].get("aggregate") or src_agg,
            )
            assert detail.get("reason") != "unsupported_operator", (atomic_id, operator)
            assert result in ("pass", "fail", "unverifiable")
            checked += 1
    assert checked >= 2, "黄金集必须至少产出 2 条可消费的 COMPARE_TO 兼容边"


# ============================================================================
# 4. 版本化投影不把 check_category 变回事实源
# ============================================================================


def projection_row_check_category_expression(path: Path | None = None) -> str:
    """``build_projection_row`` 里构造 ``ProjectionRow`` 时 ``check_category=`` 的**实参源码**。

    **不绑中文说明字**：断言的是"实参写着 ``None``"这一可执行事实（源码级），
    说明文字怎么改都不影响；把实参换成读 AST（如 ``ast.get("check_category")``）即红。
    **接受路径**⇒ 可用 /tmp 副本证明该断言确实能失败。
    """

    target = path or (_REPO_ROOT / "backend/app/services/rule_projection.py")
    source = Path(target).read_text(encoding="utf-8")
    function = next(
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef) and node.name == "build_projection_row"
    )
    for node in ast.walk(function):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "ProjectionRow":
            for keyword in node.keywords:
                if keyword.arg == "check_category":
                    return ast.unparse(keyword.value)
    raise AssertionError("ProjectionRow(...) 未显式给 check_category= 实参")


def test_version_projection_never_derives_check_category() -> None:
    ast_body = canonicalize_ast(irw.golden_atomic_asts()[0])
    version = RuleSetVersion(
        id=uuid.uuid4(), rule_set_id=uuid.uuid4(), version_no=1, content_hash="0" * 64
    )
    row = rule_projection.build_projection_row(
        ast_body,
        rule_no=1,
        rule_key="golden-1",
        revision_id=uuid.uuid4(),
        version=version,
    )
    assert row.check_category is None
    declared = dict(rule_projection.PROJECTION_COLUMNS)
    assert "check_category" in declared
    # 源码级（非排版/非说明字）：实参必须是字面 None ⇒ 不能从 AST 反推类别
    assert projection_row_check_category_expression() == "None"


def test_projection_assertion_can_actually_fail(tmp_path: Path) -> None:
    """反证：把 ``check_category=None`` 改成从 AST 取值 ⇒ 源码级断言必红（/tmp 副本）。"""

    source = (_REPO_ROOT / "backend/app/services/rule_projection.py").read_text(encoding="utf-8")
    dirty = source.replace(
        "        check_category=None,\n",
        '        check_category=ast_body.get("check_category"),\n',
        1,
    )
    assert dirty != source, "植入落点不存在，请同步探针"
    probe = tmp_path / "rule_projection_dirty.py"
    probe.write_text(dirty, encoding="utf-8")
    assert projection_row_check_category_expression(probe) != "None"


# ============================================================================
# 5. 诚实边界：旧图的四条分派 + E8.1 锚点**原地保留**
# ============================================================================


def _parents_of(tree: ast.AST) -> dict[int, ast.AST]:
    parents: dict[int, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[id(child)] = node
    return parents


def _guard_test_of_note(tree: ast.AST, key: str) -> tuple[int, str]:
    """找 ``probe.note("<key>")`` 的调用点与外层 ``if`` 守卫（AST 口径，同 E8.1 T1）。"""

    parents = _parents_of(tree)
    notes = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "note"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == key
    ]
    assert len(notes) == 1, (key, f"note 调用 {len(notes)} 处（必须恰好 1 处）")
    cursor: ast.AST | None = parents.get(id(notes[0]))
    while cursor is not None:
        if isinstance(cursor, ast.If):
            return notes[0].lineno, ast.unparse(cursor.test)
        cursor = parents.get(id(cursor))
    raise AssertionError(f"{key}: note 不在任何 if 分支体里（旧分派被删了？退役归 E8.4）")


def test_legacy_graph_builder_dispatch_and_e81_anchors_are_intact() -> None:
    source_path = _REPO_ROOT / "backend/app/services/graph_builder_service.py"
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    inventory = {entry.key: entry for entry in probe.LEGACY_BRANCH_INVENTORY}
    for key in LEGACY_DISPATCH_KEYS:
        entry = inventory[key]
        assert entry.hit_class == "check_category_dispatch", key
        assert ( _REPO_ROOT / entry.file) == source_path, key
        assert source.count(entry.anchor_text) == 1, (key, "anchor_text 必须仍唯一命中")
        _lineno, guard = _guard_test_of_note(tree, key)
        assert guard == entry.anchor_test, (key, guard, entry.anchor_test)
    assert len(LEGACY_DISPATCH_KEYS) == 4
    # 旧图分派**仍在读** check_category —— 与"新版本读取 0 次"互不矛盾，是 ⑤ 的边界本身。
    reads = check_category_reads(source_path)
    assert reads, "旧图分派必须仍然存在（它读 check_category 是旧版本只读兼容的一部分）"
