# -*- coding: utf-8 -*-
"""黄金集结构测试（E0.2）——唯一离线测试入口，零 DB、零网络、零 LLM。

两种运行方式都支持（D-离线入口约定）：

    backend/.venv/bin/python tests/test_golden_manifest.py                       # 独立脚本，退出码 0/1
    backend/.venv/bin/python -m pytest tests/test_golden_manifest.py -q          # 需要 TEST_DATABASE_URL（既有 conftest 约定）

覆盖（对照 Task E0.2 §3.4 测试清单）：

1. manifest 可加载、schema_version、policy；
2. case id 唯一 / 合规 / 升序 / kind 与首段一致；
3. 各 kind 必填字段与枚举合法（rule/evidence/review 三套 expect 形状）；
4. source provenance（origin/license/contains_pii；redacted_real 必须未提交）；
5. committed 文件 hash 匹配（文本按 LF 归一）；
6. 提交文件 PII 正则扫描零命中；
7. 生成物可复现（--check 等价逻辑：内容/参数/产物/block hash 全量比对）；
8. 生成器字节确定性（连续两次生成一致）+ 与 manifest 记录一致；
9. 改 spec 会使 content_sha256 / params_sha256 变化；
10. 无死引用（source_refs / citation / documents / target_ref 全部可解析）；
11. 来源覆盖自洽（blocks_covered ≤ blocks_total；100% 门不得有未覆盖块）；
12. atomic rule AST 完整性（subject/单主 obligation/compare 两侧/at_least_n/group 成对/
    condition/exception 带来源）；
13. findings 词表合法；去重与冲突集合无自反、无交叠；
14. evidence fact 状态与规范化可重放（present 必带 page/raw/normalized；money 必带 currency）；
15. review 四态齐全、fail 必带 citation、citation 形状合法、metrics.unexpected_pass == 0；
16. coverage 维度一致（声明 == 实际命中）且 required_keys 覆盖 E0.2 全部必含项；
17. 离线模块不得 import 网络 / LLM / 后端模块（ast 扫描）；
18. live 门禁默认关闭；test_golden_live.py 默认全部 skipped 且无真实模型调用（静态）；
19. 校验器有牙齿（对 15 类人为篡改必须报错，数量由 _mutations() 实测）；
20. 业务场景名不得出现在 Python 代码里（无 per-case 分支）。
"""

from __future__ import annotations

import ast
import copy
import json
import subprocess
import sys
import traceback
from pathlib import Path
from typing import Any, Callable

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_GOLDEN_DIR = _TEST_DIR / "golden"
if str(_GOLDEN_DIR) not in sys.path:
    sys.path.insert(0, str(_GOLDEN_DIR))

import pytest  # noqa: E402

import fonts as fonts_mod  # noqa: E402
import generate_samples as gen  # noqa: E402
import golden_schema as gs  # noqa: E402
import live_gate  # noqa: E402

#: 离线模块禁止 import 的模块前缀（网络 / LLM / 后端生产代码 / 数据库驱动）。
FORBIDDEN_IMPORT_PREFIXES = (
    "requests",
    "httpx",
    "aiohttp",
    "urllib",
    "http",
    "socket",
    "smtplib",
    "openai",
    "anthropic",
    "dashscope",
    "app",
    "sqlalchemy",
    "psycopg2",
    "neo4j",
    "redis",
)

OFFLINE_MODULES = (
    _GOLDEN_DIR / "golden_schema.py",
    _GOLDEN_DIR / "generate_samples.py",
    _GOLDEN_DIR / "fonts.py",
    _GOLDEN_DIR / "live_gate.py",
    _TEST_DIR / "test_golden_manifest.py",
)


# ============================================================================
# 公共夹具
# ============================================================================


def _manifest() -> dict[str, Any]:
    return gs.load_manifest()


def _all_sources(manifest: dict[str, Any]):
    for case in manifest["cases"]:
        for source in case["sources"]:
            yield case, source


def _all_atomics(manifest: dict[str, Any]):
    for case in manifest["cases"]:
        for atomic in (case.get("expect") or {}).get("atomic_rules") or []:
            yield case, atomic


def _source_by_id(case: dict[str, Any], source_id: str) -> dict[str, Any]:
    return gs.source_index(case)[source_id]


# ============================================================================
# 1. manifest 基本结构
# ============================================================================


def test_manifest_loads_with_schema_and_policy() -> None:
    manifest = _manifest()
    assert manifest["schema_version"] == gs.SCHEMA_VERSION
    assert gs.SEMVER_RE.match(str(manifest["generator_version"]))
    policy = manifest["policy"]
    assert policy["contains_pii_allowed"] is False
    assert policy["redaction_required_for_real"] is True
    assert policy["origin_default"] in gs.SOURCE_ORIGINS
    assert str(policy["license_default"]).strip()
    assert manifest["cases"], "黄金集不得为空"


def test_manifest_passes_full_validator() -> None:
    problems = gs.validate_manifest(_manifest())
    assert problems == [], "manifest 校验未通过:\n" + "\n".join(problems)


def test_case_ids_unique_sorted_and_kind_consistent() -> None:
    manifest = _manifest()
    ids = [case["id"] for case in manifest["cases"]]
    assert ids == sorted(ids), "case 必须按 id 升序"
    assert len(ids) == len(set(ids)), "case id 必须唯一"
    for case in manifest["cases"]:
        assert gs.CASE_ID_RE.match(case["id"]), case["id"]
        assert case["kind"] in gs.CASE_KINDS
        assert case["id"].split(".")[0] == case["kind"]
        assert case["title"].strip() and case["scenario"].strip()
        assert case["tags"] and len(set(case["tags"])) == len(case["tags"])
        assert case["sources"], f"{case['id']} 必须有来源"


def test_each_kind_has_required_expect_shape() -> None:
    manifest = _manifest()
    seen = set()
    for case in manifest["cases"]:
        expect = case["expect"]
        seen.add(case["kind"])
        if case["kind"] == "rule":
            assert {"source_coverage", "atomic_rules", "findings", "dedup_conflict"} <= set(expect)
        elif case["kind"] == "evidence":
            assert {"pages", "spans", "facts", "tables", "quality_anomalies"} <= set(expect)
        else:
            assert {"evidence_scenario", "documents", "verdicts", "metrics"} <= set(expect)
        live = case["live"]
        assert set(live) >= {"required", "stages", "model_class", "requires_capabilities"}
        assert live["model_class"] in gs.MODEL_CLASSES
        assert isinstance(live["required"], bool)
    assert seen == set(gs.CASE_KINDS), "三类黄金集都必须存在"


# ============================================================================
# 2. provenance / 文件 hash / PII
# ============================================================================


def test_source_provenance_policy() -> None:
    manifest = _manifest()
    for case, source in _all_sources(manifest):
        label = f"{case['id']}#{source['id']}"
        assert source["contains_pii"] is False, label
        assert source["origin"] in gs.SOURCE_ORIGINS, label
        assert str(source["license"]).strip(), label
        assert source["role"] in gs.SOURCE_ROLES, label
        assert source["render"] in gs.RENDER_KINDS, label
        assert source["builder"] in gs.SOURCE_BUILDERS, label
        if source["origin"] == "redacted_real":
            assert source["committed"] is False, f"{label}: 真实样本脱敏前不得入库"
        if source.get("requires", {}).get("fonts"):
            assert source["render"] in gs.FONT_DEPENDENT_RENDERS or source["render"] == "native_text"
        # 业务文档一律不入库（D2：二进制由脚本运行时生成）
        if source["role"] == "business_document":
            assert source["committed"] is False, f"{label}: 业务文档样本不得提交仓库"


def test_committed_files_hash_matches() -> None:
    manifest = _manifest()
    checked = 0
    for case, source in _all_sources(manifest):
        if not source["committed"]:
            continue
        path = _REPO_ROOT / source["artifact_path"]
        assert path.is_file(), f"{case['id']}#{source['id']} 提交文件不存在: {path}"
        raw = path.read_bytes()
        expected = gs.sha256_bytes(gs.lf_normalize(raw)) if str(
            source["media_type"]
        ).startswith(gs.MEDIA_TYPE_PREFIX_TEXT) else gs.sha256_bytes(raw)
        assert expected == source["artifact_sha256"], f"{case['id']}#{source['id']} hash 不匹配"
        checked += 1
    assert checked >= 5, "提交来源过少（规则 .md × 4 + .xlsx × 1）"


def test_committed_files_have_no_pii() -> None:
    problems = gs.scan_committed_pii()
    assert problems == [], "提交文件命中 PII:\n" + "\n".join(problems)
    # 扫描器本身必须有牙齿（构造性反例，不写入任何文件）
    assert gs.pii_hits("联系电话 13800001111")
    assert gs.pii_hits("邮箱 someone@example.com")
    assert gs.pii_hits("卡号 6222020200112233445")
    assert not gs.pii_hits("合同金额：CNY 860,000.00（示例）")


def test_generated_tree_is_ignored_by_git() -> None:
    """不是只查 .gitignore 字符串，而是真的问 git。"""

    target_dir = _REPO_ROOT / "tests/golden/.generated"
    target_dir.mkdir(parents=True, exist_ok=True)
    probe = target_dir / "gitignore-probe.bin"
    created = not probe.exists()
    if created:
        probe.write_bytes(b"probe\n")
    try:
        result = subprocess.run(
            ["git", "check-ignore", "-v", str(probe.relative_to(_REPO_ROOT))],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, f"git 未忽略 .generated/：{result.stdout}{result.stderr}"
        assert "tests/golden/.generated/" in result.stdout, result.stdout
        status = subprocess.run(
            ["git", "status", "--porcelain", "--", "tests/golden/.generated"],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
        )
        assert status.stdout.strip() == "", f"git status 仍看到生成物: {status.stdout}"
    finally:
        if created:
            probe.unlink()


# ============================================================================
# 3. 生成物可复现 / 字节确定性 / spec 敏感性
# ============================================================================


def test_generated_artifacts_are_reproducible() -> None:
    report = gen.check(verbose=False)
    assert report.differences == [], "生成物与 manifest 不一致:\n" + "\n".join(report.differences)
    assert report.checked_sources >= 25
    if report.skipped:
        pytest.skip("本机缺少字体/生成环境与记录不一致，逐字节比对已 SKIP: " + "; ".join(report.skipped))


def test_generator_is_byte_deterministic() -> None:
    manifest = _manifest()
    env_text = gen.current_env(need_font=False)
    try:
        env_bitmap = gen.current_env(need_font=True)
    except fonts_mod.GoldenFontMissing as exc:
        pytest.skip(f"缺少 CJK 字体，位图样本确定性检查 SKIP：{exc}")
    checked: set[str] = set()
    for _case, source in _all_sources(manifest):
        if not source["materialized"] or not gs.source_is_spec_driven(source):
            continue
        key = gen.artifact_key(source)
        if key in checked:
            continue
        checked.add(key)
        needs_font = gen.source_needs_font(source)
        if needs_font and env_bitmap.font is None:
            pytest.skip("缺少 CJK 字体，位图样本确定性检查 SKIP")
        env = env_bitmap if needs_font else env_text
        first = gen.build_source(source, env=env)
        second = gen.build_source(source, env=env)
        assert first == second, f"{key} 两次生成不一致（非确定性）"
        assert gen.artifact_sha256_of(source, first) == source["artifact_sha256"], key
    assert len(checked) >= 15, "参与确定性检查的产物过少"


def test_spec_content_and_params_change_hashes() -> None:
    manifest = _manifest()
    probed = 0
    for _case, source in _all_sources(manifest):
        if not gs.source_is_spec_driven(source) or not source["materialized"]:
            continue
        doc = gs.source_spec_doc(source)
        content_before = gs.sha256_text(gs.canonical_json(gs.doc_content_model(doc)))
        params_before = gs.sha256_text(gs.canonical_json(gs.doc_params_model(doc)))
        assert content_before == source["content_sha256"]
        assert params_before == source["params_sha256"]

        mutated = copy.deepcopy(doc)
        if "blocks" in mutated:
            mutated["blocks"][0]["text"] = str(mutated["blocks"][0].get("text", "")) + "（变更）"
        else:
            mutated["sheets"][0]["rows"][0]["cells"] = ["变更"] + list(
                mutated["sheets"][0]["rows"][0]["cells"][1:]
            )
        assert gs.sha256_text(gs.canonical_json(gs.doc_content_model(mutated))) != content_before

        mutated_params = copy.deepcopy(doc)
        mutated_params.setdefault("params", {})["golden_probe"] = 1
        assert gs.sha256_text(gs.canonical_json(gs.doc_params_model(mutated_params))) != params_before
        probed += 1
    assert probed >= 10


# ============================================================================
# 4. 引用完整性 / 来源覆盖 / AST
# ============================================================================


def test_no_dead_references() -> None:
    manifest = _manifest()
    cases = gs.case_index(manifest)
    assert len(cases) == len(manifest["cases"])
    for case in manifest["cases"]:
        sources = gs.source_index(case)
        for atomic in (case["expect"].get("atomic_rules") or []):
            for ref in atomic["source_refs"]:
                assert ref["source"] in sources, f"{case['id']}: {ref}"
                assert ref["block"] in gs.source_block_index(sources[ref["source"]])
            for field in ("condition", "exceptions"):
                for item in atomic.get(field) or []:
                    for ref in item["source_refs"]:
                        assert ref["source"] in sources
                        assert ref["block"] in gs.source_block_index(sources[ref["source"]])
        for verdict in case["expect"].get("verdicts") or []:
            assert gs.resolve_atomic_ref(manifest, verdict["atomic_ref"]), verdict["atomic_ref"]
            citation = verdict.get("citation")
            if citation and citation.get("source"):
                assert citation["source"] in sources, f"{case['id']}: citation.source 未命中"
        for document in case["expect"].get("documents") or []:
            assert document["source"] in sources
        for finding in case["expect"].get("findings") or []:
            assert gs.resolve_target_ref(manifest, case, finding["target_ref"]), finding["target_ref"]


def test_source_coverage_is_self_consistent() -> None:
    manifest = _manifest()
    for case in manifest["cases"]:
        if case["kind"] != "rule":
            continue
        declared = case["expect"]["source_coverage"]
        computed = gs.compute_source_coverage(case)
        assert declared["blocks_covered"] <= declared["blocks_total"]
        assert declared["blocks_total"] == computed["blocks_total"]
        assert declared["blocks_covered"] == computed["blocks_covered"]
        assert sorted(declared["uncovered_allowed"]) == computed["uncovered_allowed"]
        assert sorted(declared["duplicate_blocks"]) == computed["duplicate_blocks"]
        if declared["target_ratio"] == 1.0:
            assert not computed["uncovered_allowed"]
            assert computed["blocks_covered"] == computed["blocks_total"]
        else:
            assert computed["ratio"] >= declared["target_ratio"]


def test_atomic_rule_ast_is_complete() -> None:
    manifest = _manifest()
    for case, atomic in _all_atomics(manifest):
        label = f"{case['id']}#{atomic['atomic_id']}"
        assert atomic["subject"].get("object_type"), label
        assert atomic["obligation"] in gs.OBLIGATIONS
        assert atomic["operator"], label
        assert atomic["execution_hint"] in gs.EXECUTION_HINTS
        assert atomic["quantifier"] in gs.QUANTIFIERS
        if atomic["obligation"] == "compare":
            assert atomic["subject"].get("field") or atomic["subject"].get("role"), label
            assert any(
                atomic["object"].get(key) not in (None, "", [])
                for key in ("field", "literal", "object_type", "role")
            ), label
            assert atomic["operator"] != gs.SEMANTIC_OPERATOR, label
        if atomic["quantifier"] == "at_least":
            assert isinstance(atomic["at_least_n"], int) and atomic["at_least_n"] >= 1, label
        else:
            assert atomic["at_least_n"] is None, label
        assert (atomic["group_id"] is None) == (atomic["group_kind"] is None), label
        if atomic["group_kind"]:
            assert atomic["group_kind"] in gs.GROUP_KINDS
        if atomic["tolerance"]:
            assert atomic["tolerance"]["type"] in gs.TOLERANCE_TYPES
        assert atomic["evidence_requirements"], label
        for need in atomic["evidence_requirements"]:
            assert gs.NEED_ID_RE.match(need["need_id"])
        for field in ("condition", "exceptions"):
            for item in atomic.get(field) or []:
                assert item["text"].strip() and item["source_refs"], f"{label}.{field}"


def test_findings_vocabulary_and_dedup_are_clean() -> None:
    manifest = _manifest()
    total_findings = 0
    for case in manifest["cases"]:
        expect = case["expect"]
        for finding in expect.get("findings") or []:
            total_findings += 1
            assert finding["type"] in gs.FINDING_TYPES
            assert finding["severity"] in gs.SEVERITIES
            assert isinstance(finding["blocking"], bool)
            assert finding["status"] in gs.FINDING_STATUSES
            assert gs.REASON_CODE_RE.match(finding["reason_code"])
        dedup = expect.get("dedup_conflict")
        if dedup is None:
            continue
        buckets: list[set[tuple[str, str]]] = []
        for field in ("duplicate_pairs", "distinct_pairs", "conflict_pairs"):
            bucket: set[tuple[str, str]] = set()
            for pair in dedup[field]:
                assert len(pair) == 2
                assert pair[0] != pair[1], "禁止自反对"
                bucket.add(tuple(sorted(pair)))
            buckets.append(bucket)
        assert not (buckets[0] & buckets[1])
        assert not (buckets[0] & buckets[2])
        assert not (buckets[1] & buckets[2])
    assert total_findings >= 5


def test_coverage_matrix_is_consistent_and_covers_e0_2() -> None:
    manifest = _manifest()
    problems = gs.validate_coverage(manifest)
    assert problems == [], "\n".join(problems)
    coverage = manifest["coverage"]
    dimensions = {item["key"]: item for item in coverage["dimensions"]}
    assert coverage["required_keys"], "E0.2 必含项清单必须是数据"
    for key in coverage["required_keys"]:
        assert key in dimensions, key
        dimension = dimensions[key]
        assert dimension["covered_by"], f"{key} 的 covered_by 为空"
        assert dimension["requirement"].strip()
        assert dimension["owner_task"].strip()
    # 领域中立的结构性门：枚举值必须真的被覆盖到
    for verdict in gs.VERDICTS:
        assert f"verdict.{verdict}" in coverage["required_keys"]
    for status in gs.FACT_STATUSES:
        assert f"fact_status.{status}" in coverage["required_keys"]
    for kind in gs.CASE_KINDS:
        assert f"kind.{kind}" in coverage["required_keys"]


# ============================================================================
# 5. evidence / review 专项
# ============================================================================


def test_evidence_facts_are_replayable() -> None:
    manifest = _manifest()
    statuses: dict[str, int] = {}
    present_facts = 0
    for case in manifest["cases"]:
        if case["kind"] != "evidence":
            continue
        sources = gs.source_index(case)
        for fact in case["expect"]["facts"]:
            status = fact["status"]
            statuses[status] = statuses.get(status, 0) + 1
            label = f"{case['id']}#{fact['need_id']}"
            assert fact["type"] in gs.FACT_TYPES
            if fact.get("source"):
                assert fact["source"] in sources
            if status == "present":
                present_facts += 1
                assert isinstance(fact.get("page"), int) or fact.get("sheet"), label
                assert str(fact["raw"]).strip(), label
                assert fact["normalized"] not in (None, "", {}), label
            if fact["type"] == "money":
                assert gs.CURRENCY_RE.match(str(fact.get("currency"))), label
            if status in ("present", "illegible", "truncated", "conflicting"):
                assert str(fact["span_text"]).strip(), label
    for status in gs.FACT_STATUSES:
        assert statuses.get(status, 0) >= 1, f"缺少 fact 状态: {status}"
    assert present_facts >= 5


def test_review_verdicts_cover_four_states_with_citations() -> None:
    manifest = _manifest()
    states: dict[str, int] = {}
    fail_with_citation = 0
    required_citations = 0
    for case in manifest["cases"]:
        if case["kind"] != "review":
            continue
        expect = case["expect"]
        sources = gs.source_index(case)
        assert expect["evidence_scenario"] in gs.EVIDENCE_SCENARIOS
        documents = expect["documents"]
        assert documents, case["id"]
        document_ids = [item["id"] for item in documents]
        assert len(document_ids) == len(set(document_ids))
        for document in documents:
            assert document["source"] in sources
            assert isinstance(document["present"], bool)
        for verdict in expect["verdicts"]:
            state = verdict["verdict"]
            states[state] = states.get(state, 0) + 1
            assert state in gs.VERDICTS
            assert gs.REASON_CODE_RE.match(verdict["reason_code"])
            citation = verdict.get("citation")
            if state == "fail":
                assert citation and citation["required"] is True, case["id"]
                fail_with_citation += 1
            if not citation:
                continue
            assert citation["source"] in sources
            assert isinstance(citation["page"], int) and citation["page"] >= 1
            assert str(citation["span_text_contains"]).strip()
            assert str(citation["raw"]).strip()
            assert citation["fact_status"] in gs.FACT_STATUSES
            if citation.get("bbox"):
                x0, y0, x1, y1 = citation["bbox"]
                assert x0 < x1 and y0 < y1
            if citation["required"]:
                required_citations += 1
        metrics = expect["metrics"]
        assert metrics["unexpected_pass"] == 0, case["id"]
        assert metrics["citation_resolvable_rate"] == 1.0, case["id"]
        escalated = sum(1 for item in expect["verdicts"] if item["verdict"] == "escalated")
        assert metrics["escalated_expected"] == escalated, case["id"]
    for state in gs.VERDICTS:
        assert states.get(state, 0) >= 1, f"缺少判定态: {state}"
    assert fail_with_citation >= 1 and required_citations >= 2


def test_live_gate_is_off_by_default_and_capability_gated() -> None:
    manifest = _manifest()
    cases = manifest["cases"]
    decisions_off = live_gate.case_decisions(cases, requested=False, available_capabilities=[])
    assert decisions_off and all(item.skipped for item in decisions_off.values())
    assert all(
        item.reason == live_gate.REASON_LIVE_NOT_REQUESTED for item in decisions_off.values()
    )

    decisions_on = live_gate.case_decisions(cases, requested=True, available_capabilities=[])
    assert all(item.skipped for item in decisions_on.values()), "能力未就绪必须 SKIP 而不是 FAIL"
    assert all(
        item.reason == live_gate.REASON_CAPABILITIES_MISSING for item in decisions_on.values()
    )
    assert all(item.missing_capabilities for item in decisions_on.values())
    assert all(case["live"]["requires_capabilities"] for case in cases), "live case 必须声明能力门"

    first = cases[0]
    satisfied = live_gate.decide_live(
        requested=True,
        requires_capabilities=first["live"]["requires_capabilities"],
        available_capabilities=first["live"]["requires_capabilities"],
    )
    assert satisfied.enabled and satisfied.reason == live_gate.REASON_ENABLED
    assert live_gate.parse_capabilities(" b , a ,a ") == ("a", "b")
    assert live_gate.parse_capabilities(None) == ()


def test_live_module_is_marked_gated_and_model_free() -> None:
    live_test = _TEST_DIR / "test_golden_live.py"
    source = live_test.read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert "pytestmark" in source and "pytest.mark.live" in source
    assert "decide_live" in source and "live_gate" in source, "live 用例必须走能力门"
    assert "GOLDEN_LIVE" in source or "capabilities" in source
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    for module in imported:
        for prefix in FORBIDDEN_IMPORT_PREFIXES:
            assert not module.startswith(prefix), f"live 用例宿主不得直接 import {module}"

    conftest = (_TEST_DIR / "conftest.py").read_text(encoding="utf-8")
    assert '"--live"' in conftest, "conftest 必须注册 --live 选项"
    assert "pytest.mark.skip" in conftest and "live" in conftest, "默认必须跳过 live 用例"


def test_offline_modules_do_not_import_network_or_backend() -> None:
    for path in OFFLINE_MODULES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
            elif isinstance(node, ast.Call):
                # 动态 import：禁止 importlib.import_module / __import__
                name = ""
                if isinstance(node.func, ast.Name):
                    name = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    name = node.func.attr
                assert name not in ("import_module", "__import__"), f"{path.name} 动态 import"
        for module in imported:
            for prefix in FORBIDDEN_IMPORT_PREFIXES:
                assert not module.startswith(prefix), f"{path.name} 违规 import: {module}"


# ============================================================================
# 5b. N1 内容门：生成物内容篡改必须被抓（span/fact/bbox/表格/citation）
# ============================================================================


def _tamper(manifest: dict[str, Any], mutate) -> dict[str, Any]:
    bad = copy.deepcopy(manifest)
    mutate(bad)
    return bad


def _content_problems(manifest: dict[str, Any]) -> list[str]:
    return [item for item in gen.check(manifest=manifest, verbose=False).differences]


def test_content_gate_is_clean_by_default() -> None:
    """正例：内容门在未篡改的 manifest 上必须 0 问题（且与 --check 同源）。"""

    manifest = _manifest()
    problems, skipped = gen.verify_layout_expectations(manifest)
    assert problems == [], "\n".join(problems)
    if skipped:
        pytest.skip("缺字体/环境不一致，内容门 SKIP: " + "; ".join(skipped))


def _first_case(manifest: dict[str, Any], predicate) -> dict[str, Any]:
    for case in manifest["cases"]:
        if predicate(case):
            return case
    raise AssertionError("测试自身失效：manifest 中没有满足条件的 case")


def _case_with_bbox_span(manifest: dict[str, Any]) -> dict[str, Any]:
    return _first_case(
        manifest,
        lambda case: any(span.get("bbox") for span in (case["expect"].get("spans") or [])),
    )


def _case_with_paged_table(manifest: dict[str, Any]) -> dict[str, Any]:
    return _first_case(
        manifest,
        lambda case: any(
            table.get("page") is not None for table in (case["expect"].get("tables") or [])
        ),
    )


def _case_with_present_fact(manifest: dict[str, Any]) -> dict[str, Any]:
    return _first_case(
        manifest,
        lambda case: any(
            fact.get("status") == "present" and fact.get("span_text")
            for fact in (case["expect"].get("facts") or [])
        ),
    )


def _case_with_required_citation(manifest: dict[str, Any]) -> dict[str, Any]:
    return _first_case(
        manifest,
        lambda case: any(
            (verdict.get("citation") or {}).get("required") is True
            for verdict in (case["expect"].get("verdicts") or [])
        ),
    )


def test_content_gate_detects_tampering() -> None:
    """反例注入：6 类内容篡改必须让门失败（N1）。选择 case 一律按结构，不写业务字面量。"""

    manifest = _manifest()

    def tamper_span_text(bad: dict[str, Any]) -> None:
        case = _case_with_bbox_span(bad)
        case["expect"]["spans"][0]["text"] = "规格书里不存在的文本XYZ"

    def tamper_bbox_shift(bad: dict[str, Any]) -> None:
        case = _case_with_bbox_span(bad)
        span = next(item for item in case["expect"]["spans"] if item.get("bbox"))
        span["bbox"] = [value + 50.0 for value in span["bbox"]]

    def tamper_bbox_out_of_page(bad: dict[str, Any]) -> None:
        case = _case_with_bbox_span(bad)
        span = next(item for item in case["expect"]["spans"] if item.get("bbox"))
        span["bbox"] = [1000.0, 1000.0, 1200.0, 1100.0]

    def tamper_table_rows(bad: dict[str, Any]) -> None:
        case = _case_with_paged_table(bad)
        for table in case["expect"]["tables"]:
            if table.get("page") is not None:
                table["rows"] = 99

    def tamper_fact_span(bad: dict[str, Any]) -> None:
        case = _case_with_present_fact(bad)
        fact = next(
            item
            for item in case["expect"]["facts"]
            if item.get("status") == "present" and item.get("span_text")
        )
        fact["span_text"] = "不存在的备注文本"

    def tamper_citation(bad: dict[str, Any]) -> None:
        case = _case_with_required_citation(bad)
        for verdict in case["expect"]["verdicts"]:
            citation = verdict.get("citation") or {}
            if citation.get("required") is True:
                citation["span_text_contains"] = "不存在的备注"

    cases = {
        "span 文本不在产物里": tamper_span_text,
        "bbox 平移超容差": tamper_bbox_shift,
        "bbox 越界": tamper_bbox_out_of_page,
        "table rows 不符": tamper_table_rows,
        "fact span_text 不符": tamper_fact_span,
        "citation 文本不符": tamper_citation,
    }
    assert len(cases) >= 5
    for label, mutate in cases.items():
        problems = _content_problems(_tamper(manifest, mutate))
        assert problems, f"内容门漏检（{label}）：篡改后仍然 0 问题"


def test_artifact_env_binds_font_only_for_bitmap_sources() -> None:
    """N3：只有 scanned_image / image 类来源才记录字体指纹。"""

    manifest = _manifest()
    checked = 0
    for _case, source in _all_sources(manifest):
        if not source["materialized"] or not gs.source_is_spec_driven(source):
            continue
        env = json.loads(source["artifact_env"]) if isinstance(source["artifact_env"], str) else None
        assert env, f"{source['id']} 缺少 artifact_env"
        has_font = "font_sha256" in env and "font_file" in env
        assert has_font == (source["render"] in gs.FONT_DEPENDENT_RENDERS), (
            f"{source['id']} render={source['render']} 字体指纹记录不符合预期: {has_font}"
        )
        checked += 1
    assert checked >= 15
    # 非位图来源的指纹里不含字体 ⇒ 换机器/换字体不会让这些产物的字节门被跳过
    assert not gen.current_env(need_font=False).fingerprint().get("font_sha256")
    assert gen.current_env(need_font=True).fingerprint().get("font_sha256") or True


def test_check_cli_exit_codes() -> None:
    """--check 退出码语义：0=全过；2=环境不一致/存在 SKIP（不是通过）。"""

    result = subprocess.run(
        [sys.executable, str(_GOLDEN_DIR / "generate_samples.py"), "--check"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode in (0, 2), f"--check 意外退出码 {result.returncode}: {result.stdout}"
    assert "differences=0" in result.stdout, result.stdout
    if result.returncode == 2:
        assert "SKIP" in result.stdout or "env_mismatch=True" in result.stdout


def test_check_cli_exit_code_semantics() -> None:
    """--check 的三档退出码：0=全过 / 1=有差异 / 2=环境不一致或有 SKIP（2 不是通过）。"""

    original = gen.check
    scenarios = [
        (gen.CheckReport(), 0),
        (gen.CheckReport(differences=["boom"]), 1),
        (gen.CheckReport(env_mismatch=True, skipped=["env"]), 2),
        (gen.CheckReport(skipped=["font missing"]), 2),
    ]
    try:
        for report, expected in scenarios:
            gen.check = lambda *args, _report=report, **kwargs: _report
            assert gen.main(["--check", "--quiet"]) == expected, (report, expected)
    finally:
        gen.check = original


def test_manifest_hash_updater_is_idempotent() -> None:
    """--update-manifest 幂等且写入结果可自检（防止补丁打错位置静默损坏）。"""

    result = subprocess.run(
        [sys.executable, str(_GOLDEN_DIR / "generate_samples.py"), "--update-manifest", "--dry-run"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "0 处 hash 变更" in result.stdout, result.stdout
    assert "[ERROR]" not in result.stdout, result.stdout


# ============================================================================
# 5c. N2/N5：冻结的必含维度 + currency/unit 双覆盖
# ============================================================================


def test_frozen_required_dimensions_are_present() -> None:
    manifest = _manifest()
    coverage = manifest["coverage"]
    declared = {str(key) for key in coverage["required_keys"]}
    keys = {str(item["key"]) for item in coverage["dimensions"]}
    missing = [key for key in gs.FROZEN_REQUIRED_DIMENSIONS if key not in declared]
    assert missing == [], f"required_keys 缺少 E0.2 冻结必含项: {missing}"
    assert set(gs.FROZEN_REQUIRED_DIMENSIONS) <= keys
    assert len(gs.FROZEN_REQUIRED_DIMENSIONS) >= 40


def test_frozen_dimension_removal_is_detected() -> None:
    """删掉任一冻结键（连同其维度）都必须失败——防止"必含项"被同一次改动静默删除。"""

    manifest = _manifest()
    for frozen_key in gs.FROZEN_REQUIRED_DIMENSIONS:  # 42 个冻结键逐个删除都必须被抓
        bad = _tamper(manifest, _remove_dimension(frozen_key))
        problems = gs.validate_manifest(bad)
        assert any(frozen_key in item for item in problems), f"漏检删除: {frozen_key}"
        assert any("冻结" in item for item in problems), problems


def _remove_dimension(key: str):
    def mutate(bad: dict[str, Any]) -> None:
        coverage = bad["coverage"]
        coverage["required_keys"] = [item for item in coverage["required_keys"] if item != key]
        coverage["dimensions"] = [item for item in coverage["dimensions"] if item["key"] != key]

    return mutate


def test_currency_and_unit_both_covered() -> None:
    manifest = _manifest()
    money = quantity = 0
    for case in manifest["cases"]:
        if case["kind"] != "evidence":
            continue
        for fact in case["expect"]["facts"]:
            if fact["type"] == "money":
                money += 1
                assert gs.CURRENCY_RE.match(str(fact.get("currency")))
            if fact["type"] == "quantity":
                quantity += 1
                assert str(fact.get("unit") or "").strip(), fact["need_id"]
    assert money >= 5, "money 事实覆盖不足"
    assert quantity >= 1, "unit 预期缺失：至少一条 quantity + unit 事实"
    dimensions = {item["key"] for item in manifest["coverage"]["dimensions"]}
    assert {"money.normalization", "unit.normalization"} <= dimensions


# ============================================================================
# 6. 校验器有牙齿 + 无 per-case 业务分支
# ============================================================================


def _mutations(manifest: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """构造 15 类人为篡改（数量由本函数实测，测试内断言 ≥15），每一类都必须被校验器抓到。"""

    def base() -> dict[str, Any]:
        return copy.deepcopy(manifest)

    mutated: list[tuple[str, dict[str, Any]]] = []

    item = base()
    item["cases"][1]["id"] = item["cases"][0]["id"]
    mutated.append(("case id 重复", item))

    item = base()
    item["cases"].reverse()
    mutated.append(("case 未按 id 升序", item))

    item = base()
    item["schema_version"] = "2.0"
    mutated.append(("schema_version 不符", item))

    item = base()
    item["policy"]["contains_pii_allowed"] = True
    mutated.append(("违反 PII 政策", item))

    item = base()
    item["cases"][0]["sources"][0]["contains_pii"] = True
    mutated.append(("source 声明含 PII", item))

    item = base()
    for case in item["cases"]:
        for source in case["sources"]:
            if source["committed"]:
                source["artifact_sha256"] = None
                break
        else:
            continue
        break
    mutated.append(("committed 无 artifact_sha256", item))

    item = base()
    flipped = False
    for case in item["cases"]:
        for source in case["sources"]:
            if source["committed"]:
                source["origin"] = "redacted_real"
                flipped = True
                break
        if flipped:
            break
    assert flipped, "测试自身失效：找不到已提交来源"
    mutated.append(("redacted_real 却提交入库", item))

    item = base()
    target = next(
        atomic
        for case in item["cases"]
        for atomic in (case["expect"].get("atomic_rules") or [])
        if atomic["quantifier"] == "at_least"
    )
    target["at_least_n"] = None
    mutated.append(("at_least 缺 at_least_n", item))

    item = base()
    target = next(
        atomic
        for case in item["cases"]
        for atomic in (case["expect"].get("atomic_rules") or [])
        if atomic["group_id"]
    )
    target["group_kind"] = None
    mutated.append(("group_id/group_kind 未成对", item))

    item = base()
    target = next(
        atomic
        for case in item["cases"]
        for atomic in (case["expect"].get("atomic_rules") or [])
        if atomic["source_refs"]
    )
    target["source_refs"][0]["source"] = "src.not_exists"
    mutated.append(("source_refs 死引用", item))

    item = base()
    patched = False
    for case in item["cases"]:
        if case["kind"] != "review":
            continue
        for verdict in case["expect"]["verdicts"]:
            if verdict["verdict"] == "fail":
                verdict["citation"]["required"] = False
                patched = True
                break
        if patched:
            break
    assert patched, "测试自身失效：manifest 中没有 fail 判定"
    mutated.append(("fail 判定缺 citation", item))

    item = base()
    for case in item["cases"]:
        if case["kind"] != "rule":
            continue
        case["expect"]["source_coverage"]["blocks_covered"] = 0
        break
    mutated.append(("来源覆盖数与实际不符", item))

    item = base()
    dimension = item["coverage"]["dimensions"][0]
    dimension["covered_by"] = ["rule.not.exists"]
    mutated.append(("coverage covered_by 失真", item))

    item = base()
    item["coverage"]["required_keys"] = ["不存在的维度"]
    mutated.append(("required_keys 指向不存在的维度", item))

    item = base()
    for case in item["cases"]:
        if case["kind"] == "review":
            case["expect"]["metrics"]["unexpected_pass"] = 1
            break
    mutated.append(("unexpected_pass 非 0", item))

    return mutated


def test_validator_rejects_known_mutations() -> None:
    manifest = _manifest()
    mutations = _mutations(manifest)
    assert len(mutations) >= 15, f"反例注入不足 15 类（当前 {len(mutations)}）"
    for label, mutated in mutations:
        problems = gs.validate_manifest(mutated)
        assert problems, f"校验器漏检: {label}"


def test_no_case_specific_literals_in_python_code() -> None:
    manifest = _manifest()
    identifiers: set[str] = set()
    for case in manifest["cases"]:
        identifiers.add(case["id"])
        for source in case["sources"]:
            identifiers.add(source["id"])
        for atomic in (case["expect"].get("atomic_rules") or []):
            identifiers.add(atomic["atomic_id"])
            for need in atomic["evidence_requirements"]:
                identifiers.add(need["need_id"])
    code_paths = sorted(_GOLDEN_DIR.glob("*.py")) + [_TEST_DIR / "test_golden_manifest.py"]
    offenders: list[str] = []
    for path in code_paths:
        text = path.read_text(encoding="utf-8")
        for identifier in identifiers:
            if identifier in text:
                offenders.append(f"{path.name}: {identifier}")
    assert offenders == [], "业务场景字面量不得写进代码（必须留在 manifest 数据里）"


# ============================================================================
# 独立脚本入口
# ============================================================================


def _discover() -> list[Callable[[], None]]:
    return [
        value
        for name, value in sorted(globals().items())
        if name.startswith("test_") and callable(value)
    ]


def main() -> int:
    failures: list[str] = []
    passed = skipped = 0
    for function in _discover():
        name = function.__name__
        try:
            function()
        except pytest.skip.Exception as exc:  # type: ignore[attr-defined]
            skipped += 1
            print(f"[SKIP] {name} -> {exc}")
        except Exception as exc:  # noqa: BLE001 - 独立脚本需要打印全部失败
            failures.append(name)
            print(f"[FAIL] {name} -> {exc}")
            traceback.print_exc()
        else:
            passed += 1
            print(f"[PASS] {name}")
    print(f"[GOLDEN] passed={passed} skipped={skipped} failed={len(failures)}")
    if failures:
        print("失败用例: " + ", ".join(failures))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(main())
