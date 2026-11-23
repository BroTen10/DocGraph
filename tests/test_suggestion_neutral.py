# -*- coding: utf-8 -*-
"""Task E8.2 / ④：``build_suggestion`` 去领域化守卫（零 DB / 零网络 / 零 LLM / 零 Neo4j）。

**④ 的 DoD（拆解书实现顺序 4）**：LLM 失败只给**领域中立**提示，不保留贸易专用建议分支。

一、**行为面**：4 类 ``check_category``（以及任意检查项取值）返回**同一条**中立串；
    19 个判据键（``pay_total`` / ``vat_total`` / … / ``receipt_date``）任给都**不改变输出**；
    10 条旧贸易子分支的**触发组合**逐个回放，输出必须仍等于中立串（旧分支复活即红）。
二、**结构面**：``build_suggestion`` 的 AST 里**读取** ``check_category`` / ``detail`` 0 次、
    无 ``if`` / ``for`` / ``while`` / ``match`` 分支、只有 1 个 ``return``——删掉旧分支后，
    判别式不可能还被消费（这与 ⑤ 的"读取为 0"同一口径：**读取**比"字面量出现"更准确）。
三、**字面面**：被删的贸易专用文案在 ``backend/app/**`` **零命中**（AST 字面量 + ``tokenize``
    注释**双面**扫描，仿 ``tests/test_golden_e55_guards.py``）。
四、**数据面**：``suggestion.system`` 提示词（**数据**，可在 system_settings 按租户覆盖）不再
    写死"贸易单证"这类行业 / 单据类型。

**守卫的诚实边界（必须写清楚，否则守卫可被称为纸老虎）**：本文件只对**建议生成**这一条链
宣告零命中。同一批贸易词在**已登记、本增量不触碰**的旧路径里仍然存在（V1 旧四类检查的 issue
文案 ``review_service.py``、seed 规则数据 ``seed_rules.py``、OCR 提示词与解析 skill 里的历史
领域词）——它们是 ①/③/⑦ 与 E8.4 的迁移对象。:data:`LEGACY_OUT_OF_SCOPE` 逐条登记这些
"共享词"并断言其**仍然存在**（登记表腐烂即失败），**绝不**按内容白名单放行生产代码：
零命中项按**完整片段**判定，共享词也只登记"在哪些文件、为什么"。
"""

from __future__ import annotations

import ast
import hashlib
import io
import sys
import tokenize
from pathlib import Path
from typing import Any, Iterable, Sequence

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
_APP_DIR = _BACKEND_DIR / "app"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

from db_safety import bind_test_database  # noqa: E402

bind_test_database()  # 必须早于任何 app.* 导入（详见 tests/db_safety.py）

from app.constants import (  # noqa: E402
    CHECK_ACCURACY,
    CHECK_COMPLETENESS,
    CHECK_STAMP,
    CHECK_TIME_LOGIC,
)
from app.prompt_templates import PROMPT_TEMPLATES, get_prompt_default  # noqa: E402
from app.services import suggestion_service as ss  # noqa: E402

#: 4 类 ``check_category`` + 2 个"非类别"取值（空串 / 未知类别）都要走同一条中立模板。
CHECK_CATEGORIES: tuple[str, ...] = (
    CHECK_ACCURACY,
    CHECK_COMPLETENESS,
    CHECK_STAMP,
    CHECK_TIME_LOGIC,
    "",
    "unknown_category",
)

#: 旧 ``build_suggestion`` 读过的**全部 19 个判据键**（拆解书 Task E8.2 逐字登记）。
CRITERION_KEYS: tuple[str, ...] = (
    "pay_total",
    "vat_total",
    "receive_total",
    "pay_count",
    "receive_count",
    "actual",
    "expected",
    "receiver",
    "customer",
    "customs_qty",
    "entrust_qty",
    "earliest_recv",
    "earliest_pay",
    "agree_start",
    "agree_end",
    "sign_date",
    "contract_date",
    "customs_date",
    "receipt_date",
)

#: 旧代码里 **10 条**字段名子分支的触发组合（accuracy 6 条 + time_logic 4 条）：
#: 任何一条复活，行为面必然与中立串不等。**实测 10 条**（计划书写"9 条"，口径更正见报告）。
LEGACY_TRADE_DETAILS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("amount_vat", {"pay_total": 1.0, "vat_total": 2.0}),
    ("receive_gt_pay", {"receive_total": 3.0, "pay_total": 2.0}),
    ("pay_without_receive", {"pay_count": 2, "receive_count": 0}),
    ("field_mismatch", {"actual": "A", "expected": "B"}),
    ("receiver_customer", {"receiver": "甲", "customer": "乙"}),
    ("customs_qty_gt_entrust", {"customs_qty": 10, "entrust_qty": 5}),
    ("pay_before_receive", {"earliest_recv": "2026-01-02", "earliest_pay": "2026-01-01"}),
    ("sign_out_of_agreement", {"agree_start": "2026-01-01", "agree_end": "2026-12-31", "sign_date": "2025-12-31"}),
    ("customs_before_contract", {"contract_date": "2026-02-01", "customs_date": "2026-01-01"}),
    ("receipt_before_customs", {"customs_date": "2026-02-01", "receipt_date": "2026-01-01"}),
)

#: 被删的贸易专用文案（**完整片段**，不按子串猜）。这些片段在改动前**只**存在于
#: ``suggestion_service.build_suggestion`` 与 ``prompt_templates.SUGGESTION_SYSTEM``，
#: 因此可以对整个 ``backend/app/**`` 宣告零命中。
#:
#: **needle 口径（写死，避免歧义）**：needle = **完整片段**（跨文件唯一 ⇒ 可宣告零命中）；
#: 旧分支里出现的**短共享词**（``违反收≤付原则`` / ``收≤付`` / ``未检测到`` 等，同一批词在
#: V1 与 seed 数据里仍在使用）**单列**在 :data:`LEGACY_OUT_OF_SCOPE`，**不**混进这里，
#: 也**不**给扫描器加任何排除/白名单参数——排除参数会让"零命中"变成可放行的空话。
DELETED_DOMAIN_LITERALS: tuple[str, ...] = (
    "请补充上传双方回签用印的",
    "上补充用印后重新上传",
    "与增值税发票总额",
    "差额异常，请核对付款记录与发票",
    "补传缺失的付款水单或更正发票金额",
    "收款总额大于付款总额",
    "笔付款但无对应收款",
    "请补充收款水单或核查付款依据",
    "请核对并修正收货方信息",
    "请核对报关数据并修正",
    "字段值 [",
    "与期望值 [",
    "请核对原始单据并修正",
    "信息准确性问题：",
    "违反先收后付原则",
    "请核查收付款时间并调整",
    "请核对协议有效期或补充协议",
    "请核查报关时间",
    "请核查物流签收时间",
    "时间逻辑问题：",
    "请核查相关日期",
    "你是贸易单证审查助手",
)

#: **共享短词**（同一批贸易词在旧路径里仍存在）：逐条登记"在哪些文件 / 为什么留着"。
#: 断言其**仍然存在**（逐条**全部**命中登记的每一个文件）⇒ 一旦 ①/③/⑦/E8.4 把它们迁走，
#: 本登记表必须同步更新（不得无声失效）。
#: 口径：这些词**只登记、不排除**——:func:`scan_domain_literals` **没有**排除参数，
#: 对 ``backend/app/**`` 的零命中宣告因此**零放行能力**。
#: **范围**：只覆盖 ``backend/app/**/*.py``（登记表里的路径全为 ``.py``）；
#: ``backend/app/rule_parse_skills/10_贸易单证.yaml`` 等**数据文件**也含"贸易单证"，
#: 属 ① 的范围，**未登记**——"零命中"不得被读成全仓库零命中。
LEGACY_OUT_OF_SCOPE: tuple[tuple[str, tuple[str, ...], str], ...] = (
    (
        "与委托单客户",
        ("backend/app/services/review_service.py",),
        "V1 旧四类检查的 issue 文案（E8.4 退役对象）",
    ),
    (
        "大于委托单数量",
        ("backend/app/services/review_service.py", "backend/app/services/seed_rules.py"),
        "V1 issue 文案 + seed 规则数据（E8.2/③ 迁移对象）",
    ),
    (
        "早于收款日期",
        ("backend/app/services/seed_rules.py",),
        "seed 规则数据（E8.2/③ 迁移对象）",
    ),
    (
        "不在协议期",
        ("backend/app/services/review_service.py",),
        "V1 issue 文案（E8.4 退役对象）",
    ),
    (
        "早于合同签订日期",
        ("backend/app/services/review_service.py", "backend/app/services/seed_rules.py"),
        "V1 issue 文案 + seed 规则数据",
    ),
    (
        "早于报关日期",
        ("backend/app/services/review_service.py",),
        "V1 issue 文案（E8.4 退役对象）",
    ),
    (
        "后重新审查",
        ("backend/app/services/review_service.py",),
        "V1 issue 文案（本增量不改 V1 路径）",
    ),
    (
        "违反收≤付原则",
        ("backend/app/services/review_service.py",),
        "旧 ACCURACY 分支文案；同一批词仍在 V1 issue 文案里（实测 2 处，E8.4 退役对象）",
    ),
    (
        "收≤付",
        ("backend/app/services/review_service.py", "backend/app/services/seed_rules.py"),
        "短共享词：V1 文案 + seed 规则数据（③ 迁移对象）",
    ),
    (
        "未检测到",
        (
            "backend/app/services/graph_review_service.py",
            "backend/app/services/review_service.py",
            "backend/app/services/seed_rules.py",
        ),
        "旧 STAMP 分支前缀；同一前缀仍在旧图/V1/seed 三处（过短，单列登记，不入 needle 集）",
    ),
    (
        "贸易单证",
        (
            "backend/app/prompt_templates.py",
            "backend/app/default_rule_parse_skill.py",
            "backend/app/main.py",
        ),
        "OCR 提示词 / 规则解析 skill / 应用描述里的历史领域词（①/③ 与 E8.4 范围，非 suggestion）；"
        "另有 backend/app/rule_parse_skills/10_贸易单证.yaml（数据文件，未登记）",
    ),
)

#: ④ 自己独占的落点文件：**连共享词在内**都不得再出现（旧分支删除后必须是零）。
#: 注意 ``prompt_templates.py`` **不在**此列：它是共享文件，同一份数据里还有 OCR 提示词
#: （``OCR_IMAGE_SYSTEM`` 的"贸易单证 OCR 助手"属 ① 的范围，本增量不触碰）；
#: ④ 只对 ``suggestion.system`` 这**一个键的取值**宣告去领域化（见末尾数据面用例）。
SUGGESTION_OWNED_PATHS: tuple[str, ...] = ("backend/app/services/suggestion_service.py",)


# ============================================================================
# 扫描器（**接受路径**，故可用 /tmp 副本证明有牙齿）
# ============================================================================


def string_constants(path: Path) -> list[str]:
    """源码里全部字符串常量（含 f-string 的各常量片段）——AST 面。"""

    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            out.extend(
                value.value
                for value in node.values
                if isinstance(value, ast.Constant) and isinstance(value.value, str)
            )
    return out


def comment_texts(path: Path) -> list[str]:
    """全部注释文本（``tokenize``：AST 看不见注释）——注释面。"""

    text = Path(path).read_text(encoding="utf-8")
    out: list[str] = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.COMMENT:
                out.append(token.string)
    except tokenize.TokenError:  # pragma: no cover - 语法错误另有用例负责
        pass
    return out


def scan_domain_literals(
    roots: Iterable[Path],
    *,
    needles: Sequence[str] = DELETED_DOMAIN_LITERALS,
    include_comments: bool = True,
) -> list[dict[str, str]]:
    """双面扫描：任意 ``needle`` 出现在字符串常量或注释里即记一条命中。"""

    hits: list[dict[str, str]] = []
    for root in roots:
        for path in sorted(Path(root).rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            haystacks: list[tuple[str, str]] = [("literal", item) for item in string_constants(path)]
            if include_comments:
                haystacks.extend(("comment", item) for item in comment_texts(path))
            for kind, text in haystacks:
                for needle in needles:
                    if needle in text:
                        hits.append(
                            {
                                "path": path.as_posix(),
                                "kind": kind,
                                "needle": needle,
                                "text": text.strip()[:80],
                            }
                        )
    return hits


def _docstring_ids(tree: ast.AST) -> set[int]:
    """全部 docstring 常量的 ``id()``（说明性文字允许提及被删概念，不算读取）。"""

    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None) or []
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                ids.add(id(body[0].value))
    return ids


def suggestion_dispatch_violations(path: Path) -> list[str]:
    """``build_suggestion`` 的**分派痕迹**（空 = 无分派）：读取判别式 / 分支语句 / 多出口。"""

    source = Path(path).read_text(encoding="utf-8")
    tree = ast.parse(source)
    function = next(
        (
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "build_suggestion"
        ),
        None,
    )
    if function is None:
        return ["build_suggestion 不存在"]
    docstrings = _docstring_ids(tree)
    violations: list[str] = []
    watched = {"check_category", "detail"}
    returns = 0
    for node in ast.walk(function):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in watched:
            violations.append(f"line {node.lineno}: 读取判别式 {node.id}")
        elif (
            isinstance(node, ast.Attribute)
            and isinstance(node.ctx, ast.Load)
            and node.attr in watched
        ):
            violations.append(f"line {node.lineno}: 读取判别式属性 {node.attr}")
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value in watched
            and id(node) not in docstrings
        ):
            violations.append(f"line {node.lineno}: 把判别式当键用 {node.value!r}")
        elif isinstance(node, ast.keyword) and node.arg in watched:
            violations.append(f"line {node.lineno}: 传判别式关键字参数 {node.arg}")
        elif isinstance(node, (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.Match)):
            violations.append(f"line {node.lineno}: 出现分支语句 {type(node).__name__}")
        elif isinstance(node, ast.Return):
            returns += 1
    if returns != 1:
        violations.append(f"return 语句 {returns} 个（中立模板必须只有 1 个出口）")
    return violations


def _sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


#: 菜单式注入：把**旧的中立分支**塞回 ``build_suggestion`` 的 ``return`` 之前。
INJECTED_REVIVED_BRANCH = (
    '    if check_category == CHECK_COMPLETENESS:\n'
    '        missing = detail.get("missing_doc_type", doc_type)\n'
    '        return f"缺少{missing}，请补充上传双方回签用印的{missing}后重新审查。"\n'
)


def inject_revived_branch(source: str) -> str:
    """在 ``build_suggestion`` 的末句 ``return`` 前插入一条旧分支（AST 定位，不改其它行）。"""

    tree = ast.parse(source)
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "build_suggestion"
    )
    last = function.body[-1]
    assert isinstance(last, ast.Return), "build_suggestion 的末句必须是 return（注入落点变了，请同步）"
    lines = source.splitlines(keepends=True)
    at = last.lineno - 1
    return "".join(lines[:at]) + INJECTED_REVIVED_BRANCH + "".join(lines[at:])


# ============================================================================
# 一、行为面：唯一中立串
# ============================================================================


def _neutral(doc_type: str = "报关单", issue_desc: str = "问题描述") -> str:
    return ss.SUGGESTION_NEUTRAL_TEMPLATE.format(doc_type=doc_type, issue_desc=issue_desc)


def test_every_check_category_returns_the_same_neutral_string() -> None:
    outputs = {
        category: ss.build_suggestion(category, "报关单", "问题描述", {"pay_total": 1, "vat_total": 2})
        for category in CHECK_CATEGORIES
    }
    assert set(outputs.values()) == {_neutral()}, outputs
    assert _neutral() == "请核查 报关单 的以下问题并修正：问题描述"


def test_all_19_criterion_keys_never_change_the_output() -> None:
    assert len(CRITERION_KEYS) == 19
    baseline = _neutral()
    for key in CRITERION_KEYS:
        for category in CHECK_CATEGORIES:
            got = ss.build_suggestion(category, "报关单", "问题描述", {key: "任意值"})
            assert got == baseline, (category, key, got)
    everything = {key: "任意值" for key in CRITERION_KEYS}
    for category in CHECK_CATEGORIES:
        assert ss.build_suggestion(category, "报关单", "问题描述", everything) == baseline


def test_legacy_trade_branch_triggers_all_collapse_to_the_neutral_string() -> None:
    """10 条旧字段名子分支的触发组合逐个回放：任一条复活，这里必红。"""

    baseline = _neutral()
    checked = 0
    for name, detail in LEGACY_TRADE_DETAILS:
        for category in (CHECK_ACCURACY, CHECK_TIME_LOGIC, CHECK_COMPLETENESS, CHECK_STAMP):
            got = ss.build_suggestion(category, "报关单", "问题描述", detail)
            assert got == baseline, (name, category, got)
            checked += 1
    assert checked >= 40


def test_missing_runtime_data_uses_neutral_placeholders() -> None:
    got = ss.build_suggestion(CHECK_ACCURACY, "", "", {})
    assert got == f"请核查 {ss.SUGGESTION_NEUTRAL_DOC_TYPE} 的以下问题并修正：{ss.SUGGESTION_NEUTRAL_ISSUE}"
    for needle in DELETED_DOMAIN_LITERALS:
        assert needle not in got


# ============================================================================
# 二、结构面：判别式读取 0 次 / 单出口
# ============================================================================


def test_build_suggestion_reads_neither_check_category_nor_detail(tmp_path: Path) -> None:
    path = _APP_DIR / "services" / "suggestion_service.py"
    violations = suggestion_dispatch_violations(path)
    assert violations == [], violations
    # 反向自证（只在 /tmp 副本上落盘，生产目录零写入）：注入一条旧分支 ⇒ 结构面必红。
    dirty = inject_revived_branch(path.read_text(encoding="utf-8"))
    assert "请补充上传双方回签用印的" in dirty
    probe = tmp_path / "revived_suggestion_probe.py"
    probe.write_text(dirty, encoding="utf-8")
    dirty_violations = suggestion_dispatch_violations(probe)
    assert any("读取判别式 check_category" in item for item in dirty_violations), dirty_violations
    assert any("读取判别式 detail" in item for item in dirty_violations), dirty_violations
    assert any("分支语句 If" in item for item in dirty_violations), dirty_violations
    assert any("return 语句 2 个" in item for item in dirty_violations), dirty_violations


def test_dispatch_guard_has_teeth_on_a_tmp_copy(tmp_path: Path) -> None:
    """守卫有牙齿：``/tmp`` 副本注入旧分支 ⇒ 字面面与结构面**同时**变红；全员文件不变。"""

    path = _APP_DIR / "services" / "suggestion_service.py"
    before = _sha256(path)
    dirty_dir = tmp_path / "dirty"
    clean_dir = tmp_path / "clean"
    dirty_dir.mkdir()
    clean_dir.mkdir()
    (dirty_dir / "suggestion_service.py").write_text(
        inject_revived_branch(path.read_text(encoding="utf-8")), encoding="utf-8"
    )
    (clean_dir / "suggestion_service.py").write_text(path.read_text(encoding="utf-8"), encoding="utf-8")

    dirty_hits = scan_domain_literals([dirty_dir])
    assert dirty_hits, "旧分支复活必须被字面面扫出来"
    assert any(hit["needle"] == "请补充上传双方回签用印的" for hit in dirty_hits), dirty_hits
    assert suggestion_dispatch_violations(dirty_dir / "suggestion_service.py"), "结构面必须同时报红"

    # 反向：干净副本必须零命中（证明守卫不是"永远报红"的假守卫）
    assert scan_domain_literals([clean_dir]) == []
    assert suggestion_dispatch_violations(clean_dir / "suggestion_service.py") == []
    assert _sha256(path) == before


# ============================================================================
# 三、字面面：被删文案在 backend/app/** 零命中（AST + 注释双面）
# ============================================================================


def test_deleted_domain_literals_have_zero_hits_in_backend_app() -> None:
    assert len(DELETED_DOMAIN_LITERALS) >= 20
    hits = scan_domain_literals([_APP_DIR])
    assert hits == [], hits
    # 扫描覆盖面自证：确实读到了文件（不是空目录导致的假绿）
    scanned = [p for p in _APP_DIR.rglob("*.py") if "__pycache__" not in p.parts]
    assert len(scanned) > 50
    # suggestion 自己的落点文件：**连共享词**都不得再出现
    for rel in SUGGESTION_OWNED_PATHS:
        text = (_REPO_ROOT / rel).read_text(encoding="utf-8")
        for needle, _paths, _why in LEGACY_OUT_OF_SCOPE:
            assert needle not in text, (rel, needle)


def test_legacy_out_of_scope_registry_is_still_accurate() -> None:
    """登记表不得腐烂：共享词必须**仍**存在于登记的**每一个**旧路径里（迁走即红，必须同步更新）。"""

    checked = 0
    for needle, paths, why in LEGACY_OUT_OF_SCOPE:
        assert why and paths
        missing = [
            rel for rel in paths if needle not in (_REPO_ROOT / rel).read_text(encoding="utf-8")
        ]
        assert missing == [], f"{needle!r} 已不在 {missing}：本登记表需同步更新（迁走不是错，不更新才是）"
        assert all(rel.endswith(".py") for rel in paths), paths
        checked += 1
    assert checked == len(LEGACY_OUT_OF_SCOPE) >= 10


# ============================================================================
# 四、数据面：suggestion.system 提示词去领域化
# ============================================================================


#: 数据面（提示词取值）禁用词：**不存在**于中立模板与提示词的行业/单据词。
DOMAIN_WORDS: tuple[str, ...] = ("贸易", "单证", "报关", "发票", "水单", "委托单", "用印")


def prompt_value_violations(text: str) -> list[str]:
    """运行时提示词取值的领域词违规（空 = 通过）——**接受文本**，故可用植入值反证。"""

    out = [f"needle {needle}" for needle in DELETED_DOMAIN_LITERALS if needle in text]
    out.extend(f"word {word}" for word in DOMAIN_WORDS if word in text)
    return out


def test_suggestion_system_prompt_is_domain_neutral_data() -> None:
    """键存在（可被 system_settings 覆盖）+ **运行时取值**无领域词。

    注意**不写** ``assert text == PROMPT_TEMPLATES["suggestion.system"]``：``get_prompt_default``
    就是 ``PROMPT_TEMPLATES.get(key, "")``，那种写法**恒真**，是纸老虎断言。
    """

    assert "suggestion.system" in PROMPT_TEMPLATES, "提示词键必须存在于数据层（可覆盖）"
    text = get_prompt_default("suggestion.system")
    assert text.strip(), "运行时取值不得为空"
    assert prompt_value_violations(text) == [], prompt_value_violations(text)
    # 中立串本身也不得含领域词
    for word in DOMAIN_WORDS:
        assert word not in ss.SUGGESTION_NEUTRAL_TEMPLATE
        assert word not in ss.SUGGESTION_NEUTRAL_DOC_TYPE
        assert word not in ss.SUGGESTION_NEUTRAL_ISSUE


def test_data_face_assertion_can_actually_fail(tmp_path: Path) -> None:
    """反证（两路，都在 /tmp 副本上）：

    1. 把旧首句写回提示词取值 ⇒ :func:`prompt_value_violations` 必非空；
    2. 把带领域句的 ``prompt_templates.py`` 副本放进扫描根 ⇒ 字面面必命中。
    """

    planted = "你是贸易单证审查助手。根据一条审查发现的问题与证据，给出可操作的修正建议。"
    assert prompt_value_violations(planted), "植入旧首句后数据面断言必须能失败"
    assert get_prompt_default("suggestion.system") != planted

    dirty = (_APP_DIR / "prompt_templates.py").read_text(encoding="utf-8").replace(
        "你是审核助手。", planted.split("。")[0] + "。", 1
    )
    (tmp_path / "prompt_templates_dirty.py").write_text(dirty, encoding="utf-8")
    hits = scan_domain_literals([tmp_path])
    assert any(hit["needle"] == "你是贸易单证审查助手" for hit in hits), hits
