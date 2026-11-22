# -*- coding: utf-8 -*-
"""Task E3.4 / C4：``projection_gate`` 数据块与产出工具（``scripts/update_projection_gate.py``）。

**这一层守的是"豁免清单是数据、且与实测一致"**（Q3b / 红线 1：不得人手写判定分支）：

1. 块结构合法（键齐全、**避开 5 个 hash 键名**、``legacy_expressible_false`` 与
   **实测 census** 逐条一致）；
2. **双向对账**：census 有而 manifest 无 ⇒ ``exemption_missing_in_manifest``；
   manifest 有而 census 已可表达 ⇒ ``exemption_stale``（两条都 blocking，且都能被
   ``compose_report`` 命中）；
3. 工具按实测产出：``--check`` 一致 ⇒ 0，篡改 manifest 后 ⇒ 1；
   ``--census-file`` 离线路径可用；
4. 文档同步：``tests/golden/README.md`` 的顶层键清单必须写上 ``projection_gate``。

运行：``backend/.venv/bin/python -m pytest tests/test_golden_projection_gate.py -q``
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_TEST_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TEST_DIR.parent
_BACKEND_DIR = _REPO_ROOT / "backend"
for _candidate in (str(_TEST_DIR), str(_BACKEND_DIR)):
    if _candidate not in sys.path:
        sys.path.insert(0, _candidate)

# 安全闸门：必须早于**任何** app.* 导入（独立脚本入口缺 _test DSN 时退出码 2）。
from db_safety import bind_test_database  # noqa: E402

bind_test_database()

import pytest  # noqa: E402
import yaml  # noqa: E402

from app.services import graph_projection_compare as gpc  # noqa: E402

MANIFEST_PATH = _REPO_ROOT / "tests" / "golden" / "manifest.yaml"
README_PATH = _REPO_ROOT / "tests" / "golden" / "README.md"
SCRIPT_PATH = _REPO_ROOT / "scripts" / "update_projection_gate.py"


@pytest.fixture(scope="module")
def manifest() -> dict:
    return gpc.load_manifest(MANIFEST_PATH)


@pytest.fixture(scope="module")
def block(manifest: dict) -> dict:
    value = gpc.projection_gate_block(manifest)
    assert value is not None, "manifest 缺少合法的 projection_gate 块"
    return value


@pytest.fixture(scope="module")
def measured(manifest: dict) -> dict:
    census = gpc.golden_census(manifest)
    assert census is not None
    return census


# ============================================================================
# ①② 结构合法 + 与实测一致
# ============================================================================


def test_block_is_placed_before_cases_and_has_no_hash_keys() -> None:
    text = MANIFEST_PATH.read_text(encoding="utf-8")
    assert text.index("projection_gate:") < text.index("\ncases:")
    top_keys = set()
    for line in text.split("\n"):
        if line and not line[0].isspace() and line.rstrip().endswith(":"):
            top_keys.add(line.rstrip()[:-1])
    assert "projection_gate" in top_keys
    assert not (gpc.FORBIDDEN_GATE_KEY_NAMES & top_keys)


def test_block_keys_are_complete_and_closed(block: dict) -> None:
    for key in gpc.PROJECTION_GATE_KEYS:
        assert key in block, key
    assert not (gpc.FORBIDDEN_GATE_KEY_NAMES & set(block))
    assert block["owner_task"] == "E3.4"
    assert block["generated_by"] == "scripts/update_projection_gate.py"
    assert block["denominator"]["source"] == gpc.DENOMINATOR_SOURCE
    assert block["denominator"]["key_format"] == gpc.DENOMINATOR_KEY_FORMAT


def test_denominator_total_matches_manifest(manifest: dict, block: dict) -> None:
    denominator = gpc.golden_denominator(manifest)
    assert block["denominator"]["total"] == len(denominator) == 20
    assert block["denominator"]["cases_total"] == len(gpc.golden_rule_cases(manifest)) == 4


def test_exemption_list_equals_measured_census(block: dict, measured: dict) -> None:
    """豁免清单**逐条**等于实测（今天 15 条；理由也一致）。"""

    declared = {
        (item["atomic_id"], item["reason"]) for item in block["legacy_expressible_false"]
    }
    measured_pairs = {
        (item["atomic_id"], item["reason"]) for item in measured["legacy_incompatible"]
    }
    assert declared == measured_pairs
    assert len(declared) == 15
    distribution: dict[str, int] = {}
    for _atomic_id, reason in measured_pairs:
        distribution[reason] = distribution.get(reason, 0) + 1
    assert distribution == {
        "multi_witness_all_not_expressible": 5,
        "field_pair_not_expressible": 4,
        "at_least_quantifier_not_expressible": 3,
        "semantic_plan_not_expressible": 2,
        "any_of_options_not_expressible": 1,
    }


def test_declared_exceptions_are_the_only_ones(block: dict, measured: dict) -> None:
    """双向对账必须为**零漂移**（否则门禁一上来就是 blocked）。"""

    census_incompatible = [
        {**dict(item), "atomic_id": item.get("atomic_id") or gpc.atomic_id_of_rule_key(item.get("rule_key"))}
        for item in measured["legacy_incompatible"]
    ]
    payload, diffs = gpc._reconcile_exemptions(  # noqa: SLF001 - 直接验纯函数
        block=block,
        census_incompatible=census_incompatible,
        denominator_keys={item["rule_key"] for item in gpc.golden_denominator(gpc.load_manifest(MANIFEST_PATH))},
        atomic_by_key={},
    )
    assert diffs == []
    assert payload["missing_in_manifest"] == []
    assert payload["stale"] == []
    assert len(payload["deducted_atomic_ids"]) == 15


def test_semantic_and_non_executable_declarations_match_measurement(
    block: dict, measured: dict
) -> None:
    semantic = {item["atomic_id"] for item in block["semantic_expected"]}
    measured_semantic = {
        item["atomic_id"]
        for item in measured["plans"]
        if "semantic" in str(item.get("planner") or "")
        or "semantic" in str(item.get("status") or "")
    }
    assert semantic == measured_semantic
    assert block["non_executable_expected"] == []
    assert measured["status_counts"].get("non_executable", 0) == 0


def test_manifest_digest_is_stable_and_sensitive(block: dict) -> None:
    first = gpc.manifest_digest(block)
    assert gpc.manifest_digest(dict(block)) == first
    assert first == gpc.manifest_digest(
        yaml.safe_load(yaml.safe_dump(block, allow_unicode=True, sort_keys=False))
    )
    changed = dict(block)
    changed["tolerances"] = {"amount_percent": 5}
    assert gpc.manifest_digest(changed) != first


def test_verdict_comparison_declares_tier_a_and_defers_tier_b(block: dict) -> None:
    config = block["verdict_comparison"]
    assert config["required"] is True
    assert config["min_cases"] == 8  # minimal_test_set.SCENARIOS 的条数
    assert config["tier"] == gpc.VERDICT_TIER_A
    assert config["scenario_source"] == gpc.DEFAULT_SCENARIO_SOURCE
    assert config["tier_b"]["status"] == "deferred_to_E5"
    assert config["tier_b"]["reason_code"] == gpc.REASON_GOLDEN_REVIEW_LIVE_GATED


# ============================================================================
# ③ 工具：--check / --write / --census-file
# ============================================================================


def _run_script(*args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(_TEST_DIR), str(_BACKEND_DIR), env.get("PYTHONPATH", "")]
    )
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        cwd=str(_REPO_ROOT),
        env=env,
        check=False,
    )


def test_script_check_passes_on_current_manifest() -> None:
    result = _run_script("--check")
    assert result.returncode == 0, result.stderr
    assert "一致" in result.stdout


def test_script_check_reports_drift_with_exit_code_one(tmp_path: Path) -> None:
    """篡改一块 ⇒ ``--check`` 退出码 1（并打印实测 vs 现值）。"""

    payload = yaml.safe_load(MANIFEST_PATH.read_text(encoding="utf-8"))
    payload["projection_gate"]["tolerances"] = {"tampered": True}
    tampered = tmp_path / "manifest.yaml"
    tampered.write_text(
        yaml.safe_dump(payload, allow_unicode=True, sort_keys=False, width=120),
        encoding="utf-8",
    )
    result = _run_script("--check", "--manifest", str(tampered))
    assert result.returncode == 1
    assert "漂移" in result.stderr


def test_script_prints_a_block_that_matches_the_manifest() -> None:
    result = _run_script()
    assert result.returncode == 0, result.stderr
    printed = yaml.safe_load(result.stdout)
    assert printed["projection_gate"] == gpc.projection_gate_block(
        gpc.load_manifest(MANIFEST_PATH)
    )


def test_script_accepts_an_offline_census_file(tmp_path: Path, measured: dict) -> None:
    """``--census-file``（离线，CI 可用）：喂实测 census ⇒ 产出的块与 manifest 一致。"""

    census_file = tmp_path / "census.json"
    census_file.write_text(json.dumps(measured, ensure_ascii=False), encoding="utf-8")
    result = _run_script("--census-file", str(census_file))
    assert result.returncode == 0, result.stderr
    printed = yaml.safe_load(result.stdout)["projection_gate"]
    assert printed["legacy_expressible_false"] == gpc.projection_gate_block(
        gpc.load_manifest(MANIFEST_PATH)
    )["legacy_expressible_false"]


def test_script_binds_test_database_before_app_imports() -> None:
    """安全：脚本必须在**任何** ``app.*`` 导入之前 ``bind_test_database()``。"""

    source = SCRIPT_PATH.read_text(encoding="utf-8")
    assert "bind_test_database()" in source
    bind_at = source.index("_BOUND_DSN = bind_test_database()")
    first_app_import = source.index("from app.")
    assert bind_at < first_app_import
    # 未导出 *_test DSN 时不得连库（``--db`` 分支显式再查一次库名）
    assert "不以 _test 结尾" in source


def test_script_write_is_idempotent(tmp_path: Path) -> None:
    """``--write`` 结果与现有 manifest 逐字一致（幂等：不必反复产生 diff）。"""

    copy = tmp_path / "manifest.yaml"
    copy.write_text(MANIFEST_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    result = _run_script("--write", "--manifest", str(copy))
    assert result.returncode == 0, result.stderr
    assert "无变化" in result.stdout
    assert copy.read_text(encoding="utf-8") == MANIFEST_PATH.read_text(encoding="utf-8")


# ============================================================================
# ④ 文档同步
# ============================================================================


def test_readme_documents_the_top_level_key() -> None:
    readme = README_PATH.read_text(encoding="utf-8")
    assert "projection_gate" in readme
    assert "update_projection_gate.py" in readme
    # 顶层键清单必须逐字包含它（E0.2 的 README §4）
    line = next(
        item for item in readme.split("\n") if item.startswith("顶层：")
    )
    for key in ("schema_version", "coverage", "projection_gate", "cases"):
        assert key in line, key
