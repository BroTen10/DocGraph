# -*- coding: utf-8 -*-
"""黄金集 live 用例宿主（E0.2 / D4）——默认全部 skipped，且不做任何真实模型调用。

双层门禁（缺一即 SKIP，绝不 FAIL）：

1. **显式开关**：``pytest --live``（``tests/conftest.py`` 注册；默认关闭）；
2. **能力门**：case 的 ``live.requires_capabilities`` 必须全部就绪
   （由 ``GOLDEN_LIVE_CAPABILITIES`` 环境变量声明，默认空集）。

E0.2 早于 E2/E4/E5，真实执行器尚未落地；**E5.5 已补齐**（
``app.services.golden_live_executor`` 薄网关 + ``tests/golden/live_driver.py``），
因此现在是**三道门**（缺一即 SKIP，绝不 FAIL）：

1. 显式开关：``pytest --live``（``tests/conftest.py`` 注册；默认关闭）；
2. 能力门：case 的 ``live.requires_capabilities`` 必须全部就绪
   （由 ``GOLDEN_LIVE_CAPABILITIES`` 环境变量声明，默认空集）；
3. 执行器门：``GOLDEN_LIVE_EXECUTOR=1``；未开时网关抛 ``GoldenExecutorDisabled``，
   本文件按**类名**识别并 SKIP（不静态 import ``app.*``，见 E0.2 的静态守卫）。
   驱动器拿不到模型客户端 / 世界档位不是 ``live`` 时同样只 SKIP（**绝不假绿**）。

运行方式：

    backend/.venv/bin/python -m pytest tests/test_golden_live.py -q     # 全部 skipped
    GOLDEN_LIVE_CAPABILITIES=rule_compiler_v2 pytest --live tests/test_golden_live.py -q

执行器接入协议（E5.5 落地）::

    app.services.golden_live_executor.run_case(case_id, manifest, root) -> dict

返回值需包含与 manifest ``expect`` 对齐的结构（evidence: pages/spans/facts/tables/
quality_anomalies/legacy_field_absence；review: documents/verdicts/metrics），
由 ``golden/live_expect.compare_case_result`` 做**逐字段**比对（``normalized`` 逐字比较，
不做归一化 —— 否则 A4 那类"期望值口径写错"会被掩盖）——**预期仍然只在 manifest 里**。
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
import live_expect  # noqa: E402
import live_gate  # noqa: E402

#: 默认门禁：全部 live 用例在本文件内被标记（conftest 在未加 --live 时统一 skip）。
pytestmark = pytest.mark.live

#: E2/E4/E5 落地后由该模块承接真实执行（当前不存在 ⇒ SKIP）。
EXECUTOR_MODULE = "app.services.golden_live_executor"

#: 执行器用它表示"这次不该跑"（第三道门未开 / 前置资源缺失 / case 类别不承接）
#: ⇒ 宿主必须 **SKIP 而不是 FAIL**。按**类名**识别，避免静态 import ``app.*``
#: （``test_golden_manifest.py::test_live_module_is_marked_gated_and_model_free`` 守卫）。
SKIP_EXCEPTION_NAMES = ("GoldenExecutorDisabled", "GoldenCaseUnsupported")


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

    try:
        result = executor.run_case(case_id, manifest, gs.golden_root())
    except Exception as exc:  # noqa: BLE001 - 只把"执行器声明的不该跑"转成 SKIP
        if type(exc).__name__ in SKIP_EXCEPTION_NAMES and getattr(
            executor, type(exc).__name__, None
        ) is type(exc):
            pytest.skip(f"{case_id}: {type(exc).__name__}: {exc}")
        raise
    assert isinstance(result, dict), "执行器返回值必须是映射"
    outcome = live_expect.compare_case_result(case, result)
    assert outcome["ok"], (
        f"{case_id}: 结果与 manifest 期望不符（{len(outcome['failures'])} 处）\n"
        + "\n".join(
            f"  - {item['path']}: 期望={item['expected']!r} 实际={item['actual']!r} "
            f"({item['reason']})"
            for item in outcome["failures"][:20]
        )
    )
