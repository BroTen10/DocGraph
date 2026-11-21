# -*- coding: utf-8 -*-
"""黄金集 live 用例宿主（E0.2 / D4）——默认全部 skipped，且不做任何真实模型调用。

双层门禁（缺一即 SKIP，绝不 FAIL）：

1. **显式开关**：``pytest --live``（``tests/conftest.py`` 注册；默认关闭）；
2. **能力门**：case 的 ``live.requires_capabilities`` 必须全部就绪
   （由 ``GOLDEN_LIVE_CAPABILITIES`` 环境变量声明，默认空集）。

E0.2 早于 E2/E4/E5，真实执行器（规则编译器 / 证据 V2 / 判定与 citation 验证门）
尚未落地，因此即使两道门都打开，本文件也只会以
``live_executor_missing`` 的理由 SKIP，而不会去调用任何模型。

运行方式：

    backend/.venv/bin/python -m pytest tests/test_golden_live.py -q     # 全部 skipped
    GOLDEN_LIVE_CAPABILITIES=rule_compiler_v2 pytest --live tests/test_golden_live.py -q

执行器接入协议（E2/E4/E5 落地时实现）::

    app.services.golden_live_executor.run_case(case_id, manifest, root) -> dict

返回值需包含与 manifest ``expect`` 对齐的结构（rule: 原子规则/覆盖/findings；
evidence: pages/spans/facts；review: verdicts/citation），
由本文件用 ``golden_schema`` 的校验器比对——**预期仍然只在 manifest 里**。
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

_TEST_DIR = Path(__file__).resolve().parent
_GOLDEN_DIR = _TEST_DIR / "golden"
if str(_GOLDEN_DIR) not in sys.path:
    sys.path.insert(0, str(_GOLDEN_DIR))

import golden_schema as gs  # noqa: E402
import live_gate  # noqa: E402

#: 默认门禁：全部 live 用例在本文件内被标记（conftest 在未加 --live 时统一 skip）。
pytestmark = pytest.mark.live

#: E2/E4/E5 落地后由该模块承接真实执行（当前不存在 ⇒ SKIP）。
EXECUTOR_MODULE = "app.services.golden_live_executor"


def _load_manifest() -> tuple[dict | None, str | None]:
    """模块级加载：manifest 不可用时**真的 skip**（不是 collect error）。"""

    try:
        return gs.load_manifest(), None
    except Exception as exc:  # noqa: BLE001 - 任何加载失败都应降级为 SKIP
        return None, f"{type(exc).__name__}: {exc}"


_MANIFEST, _MANIFEST_ERROR = _load_manifest()


def _case_ids() -> list[str]:
    if _MANIFEST is None:
        return ["<manifest-unavailable>"]
    return [str(case.get("id")) for case in _MANIFEST.get("cases") or []]


def _load_executor():
    try:
        module = importlib.import_module(EXECUTOR_MODULE)
    except Exception:
        return None
    return module if hasattr(module, "run_case") else None


@pytest.mark.parametrize("case_id", _case_ids())
def test_golden_case(case_id: str, request: pytest.FixtureRequest) -> None:
    if _MANIFEST is None:
        pytest.skip(f"manifest 不可用，live 用例跳过：{_MANIFEST_ERROR}")
    manifest = _MANIFEST
    cases = gs.case_index(manifest)
    if case_id not in cases:
        pytest.skip(f"manifest 中没有 case {case_id}")
    case = cases[case_id]
    requires = tuple(str(item) for item in (case.get("live") or {}).get("requires_capabilities") or [])
    decision = live_gate.decide_live(
        requested=live_gate.requested_from_config(request.config),
        requires_capabilities=requires,
        available_capabilities=live_gate.available_capabilities_from_env(),
    )
    if decision.skipped:
        pytest.skip(f"{case_id}: {decision.skip_message()}")

    executor = _load_executor()
    if executor is None:
        pytest.skip(
            f"{case_id}: live 执行器尚未落地（E2/E4/E5），"
            f"缺少 {EXECUTOR_MODULE}.run_case ⇒ SKIP 而非 FAIL"
        )

    result = executor.run_case(case_id, manifest, gs.golden_root())  # pragma: no cover - E2 之后
    assert isinstance(result, dict), "执行器返回值必须是映射"
    expect = case.get("expect") or {}
    if case.get("kind") == "review":
        expected_states = [item["verdict"] for item in expect.get("verdicts") or []]
        assert [item.get("verdict") for item in result.get("verdicts") or []] == expected_states
        assert result.get("metrics", {}).get("unexpected_pass", 0) == 0
    elif case.get("kind") == "rule":
        assert result.get("source_coverage", {}).get("blocks_covered") == (
            expect.get("source_coverage") or {}
        ).get("blocks_covered")
    else:
        assert result.get("facts"), "证据类 case 必须返回 facts"
