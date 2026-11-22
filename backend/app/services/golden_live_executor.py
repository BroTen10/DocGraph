# -*- coding: utf-8 -*-
"""黄金集 live 执行器**薄网关**（Task E5.5 / C3）——唯一的生产侧新增文件。

职责只有三件，**零业务逻辑、零第三方 import、零测试资产 import**：

1. **门禁**：环境变量 ``GOLDEN_LIVE_EXECUTOR=1`` 未开 ⇒ :class:`GoldenExecutorDisabled`。
   宿主（``tests/test_golden_live.py``）把它当作 **SKIP 而非 FAIL**，因此
   "默认零联网、零真实模型"由**异常类型**保证：未开门路径连驱动器都不 import。
2. **契约校验**：``kind`` 不是 ``evidence`` / ``review`` ⇒ :class:`GoldenCaseUnsupported`；
   驱动器返回的键必须落在 :data:`RESULT_KEYS` 闭集内，否则 :class:`GoldenContractError`
   （契约破损必须 FAIL，绝不当 SKIP —— 否则比较器会对着一个残结果说"通过"）。
3. **委派**：运行期 ``importlib`` 加载 ``tests/golden/live_driver.py``（生产包**不**静态
   import 测试资产；E0.2 的静态 import 守卫钉住这一点）。

宿主协议（E0.2 起写死，E5.5 落地）::

    run_case(case_id, manifest, root) -> dict

为什么要网关而不是让宿主直接 import 驱动器：宿主是**唯一**必须保持"零 app 依赖"的
文件（否则默认跑测就会把数据库/模型客户端拖进来）。委派放在生产包里的代价是 1 个薄文件，
收益是宿主可以继续只 import 黄金集自身的纯函数模块。
"""

from __future__ import annotations

import importlib
from typing import Any, Mapping

__all__ = [
    "ENV_EXECUTOR_ENABLED",
    "ENV_ENABLED_VALUE",
    "RESULT_KEYS",
    "SUPPORTED_KINDS",
    "GoldenCaseUnsupported",
    "GoldenContractError",
    "GoldenExecutorDisabled",
    "run_case",
]

#: 第三道门（前两道是 ``--live`` 与 ``GOLDEN_LIVE_CAPABILITIES``）。
ENV_EXECUTOR_ENABLED = "GOLDEN_LIVE_EXECUTOR"
#: 只有这一个值算"开门"（``true`` / ``yes`` 一律不算：门禁要可机读、无歧义）。
ENV_ENABLED_VALUE = "1"

#: 本网关承接的 case 类别（其余一律 :class:`GoldenCaseUnsupported`）。
SUPPORTED_KINDS: tuple[str, ...] = ("evidence", "review")

#: 执行器返回值的**闭集**（``notes`` 是审计串，不参与比较）。
RESULT_KEYS: frozenset[str] = frozenset(
    {
        "kind",
        "notes",
        "needs",
        "pages",
        "spans",
        "facts",
        "tables",
        "quality_anomalies",
        "legacy_field_absence",
        "evidence_scenario",
        "documents",
        "verdicts",
        "metrics",
    }
)

#: 运行期委派目标（先按包路径，再按宿主已插入 ``sys.path`` 的顶层名）。
_DELEGATE_CANDIDATES: tuple[str, ...] = ("tests.golden.live_driver", "live_driver")


class GoldenExecutorDisabled(RuntimeError):
    """第三道门未开 / 前置资源不可用（客户端、样本、模式）⇒ 宿主按 **SKIP** 处理。"""


class GoldenCaseUnsupported(RuntimeError):
    """本网关不承接该 case（类别不符 / 世界档位不是 live）⇒ 宿主按 **SKIP** 处理。"""


class GoldenContractError(RuntimeError):
    """执行器契约破损（返回键越界 / 返回非映射）⇒ **FAIL**，绝不当 SKIP。"""


def _enabled(env: Mapping[str, str] | None = None) -> bool:
    import os

    environ = os.environ if env is None else env
    return str(environ.get(ENV_EXECUTOR_ENABLED, "")).strip() == ENV_ENABLED_VALUE


def _case_kind(manifest: Any, case_id: str) -> str:
    if not isinstance(manifest, Mapping):
        raise GoldenContractError("manifest 必须是映射")
    for case in manifest.get("cases") or []:
        if isinstance(case, Mapping) and str(case.get("id")) == str(case_id):
            return str(case.get("kind") or "")
    raise GoldenCaseUnsupported(f"manifest 中没有 case {case_id}")


def _load_driver():
    for name in _DELEGATE_CANDIDATES:
        try:
            return importlib.import_module(name)
        except ModuleNotFoundError as exc:
            if str(getattr(exc, "name", "") or "") not in (name, name.split(".")[0]):
                raise  # 驱动器**内部**缺依赖：如实抛出，不伪装成"驱动器不在"
            continue
    raise GoldenExecutorDisabled(
        "live 驱动器不在可导入路径上（tests/golden/live_driver.py）⇒ SKIP"
    )


def run_case(case_id: str, manifest: Any, root: Any) -> dict:
    """门禁 → 契约校验 → 委派；未开门时**不 import 任何测试资产、不发生任何网络调用**。"""

    if not _enabled():
        raise GoldenExecutorDisabled(
            f"{ENV_EXECUTOR_ENABLED} 未设为 {ENV_ENABLED_VALUE} ⇒ live 执行器关闭（SKIP）"
        )
    kind = _case_kind(manifest, str(case_id))
    if kind not in SUPPORTED_KINDS:
        raise GoldenCaseUnsupported(f"case {case_id} 的 kind={kind!r} 不在 {SUPPORTED_KINDS}")
    driver = _load_driver()
    result = driver.run_case(case_id, manifest, root)
    if not isinstance(result, Mapping):
        raise GoldenContractError(f"驱动器必须返回映射，实际 {type(result).__name__}")
    unknown = sorted(set(map(str, result)) - RESULT_KEYS)
    if unknown:
        raise GoldenContractError(f"驱动器返回了闭集外的键: {unknown}")
    return dict(result)
