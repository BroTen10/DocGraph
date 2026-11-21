# -*- coding: utf-8 -*-
"""live 门禁：纯函数判定"这条用例现在到底该跑还是该 SKIP"。

背景（E0.2 / D4）：

- E0.2 早于 E2/E4/E5。黄金集里的 live 用例依赖重构期才落地的能力
  （规则编译器、证据 V2、citation 验证门……），这些能力在 E0.2 时并不存在；
- 因此 live 用例必须**双层门禁**：
  1. 显式 ``--live``（默认关闭）；
  2. ``live.requires_capabilities`` 声明的能力必须全部就绪；
- 任一条件不满足时，判定为 **SKIP 而不是 FAIL**，否则黄金集在重构期无法存在。

本模块是**纯函数**模块：不读环境、不连数据库、不调模型。调用方把
"是否显式请求 live" 与 "当前已具备哪些能力" 作为参数传进来，
因此可以完全离线单测（见 ``tests/test_golden_manifest.py``）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping, Sequence

#: 未显式请求 live。
REASON_LIVE_NOT_REQUESTED = "live_not_requested"
#: 显式请求了 live，但能力门未就绪。
REASON_CAPABILITIES_MISSING = "capabilities_missing"
#: 执行器尚未落地（E2/E4/E5 之前的正常状态）。
REASON_EXECUTOR_MISSING = "live_executor_missing"
#: 可执行。
REASON_ENABLED = "enabled"

#: 环境变量：逗号分隔的已具备能力清单。默认空 ⇒ 所有 live 用例 SKIP。
ENV_CAPABILITIES = "GOLDEN_LIVE_CAPABILITIES"


@dataclass(frozen=True)
class LiveDecision:
    """一条 live 用例的门禁判定结果。"""

    enabled: bool
    reason: str
    missing_capabilities: tuple[str, ...] = ()

    @property
    def skipped(self) -> bool:
        return not self.enabled

    def skip_message(self) -> str:
        if self.enabled:
            return ""
        if self.reason == REASON_CAPABILITIES_MISSING:
            return "live 能力未就绪（等待 E2/E4/E5）：缺少 " + ", ".join(
                self.missing_capabilities
            )
        if self.reason == REASON_LIVE_NOT_REQUESTED:
            return "live 用例默认跳过：需显式 --live 才执行真实模型调用"
        return f"live 用例跳过：{self.reason}"


def parse_capabilities(raw: object) -> tuple[str, ...]:
    """把 ``"a, b"`` / ``["a","b"]`` / ``None`` 规范成去重且有序的能力元组。"""

    if raw is None:
        return ()
    if isinstance(raw, str):
        items: Iterable[object] = raw.split(",")
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = raw
    else:  # pragma: no cover - 明确拒绝非法输入
        raise TypeError(f"capabilities 必须是字符串或序列: {type(raw)!r}")
    seen: dict[str, None] = {}
    for item in items:
        text = str(item).strip()
        if text:
            seen.setdefault(text, None)
    return tuple(sorted(seen))


def decide_live(
    *,
    requested: bool,
    requires_capabilities: Sequence[str] = (),
    available_capabilities: Sequence[str] = (),
) -> LiveDecision:
    """判定一条 live 用例是否可执行（纯函数，无副作用）。"""

    required = parse_capabilities(list(requires_capabilities))
    if not requested:
        return LiveDecision(enabled=False, reason=REASON_LIVE_NOT_REQUESTED)
    available = set(parse_capabilities(list(available_capabilities)))
    missing = tuple(cap for cap in required if cap not in available)
    if missing:
        return LiveDecision(
            enabled=False, reason=REASON_CAPABILITIES_MISSING, missing_capabilities=missing
        )
    return LiveDecision(enabled=True, reason=REASON_ENABLED)


def available_capabilities_from_env(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """从环境读取已具备能力；未设置时返回空元组（⇒ 全部 SKIP）。"""

    import os

    environ = os.environ if env is None else env
    return parse_capabilities(environ.get(ENV_CAPABILITIES))


def requested_from_config(config: object | None) -> bool:
    """从 pytest config 读取 ``--live``；选项缺失时按 False 处理。"""

    if config is None:
        return False
    getoption = getattr(config, "getoption", None)
    if not callable(getoption):
        return False
    try:
        return bool(getoption("--live", False))
    except (ValueError, KeyError):  # pragma: no cover - 未注册选项
        return False


def case_decisions(
    cases: Iterable[Mapping[str, object]],
    *,
    requested: bool,
    available_capabilities: Sequence[str] = (),
) -> dict[str, LiveDecision]:
    """对 manifest 里的 case 列表逐个判定（只读 ``live`` 声明）。"""

    decisions: dict[str, LiveDecision] = {}
    for case in cases:
        case_id = str(case.get("id"))
        live = case.get("live") or {}
        requires = live.get("requires_capabilities") or () if isinstance(live, Mapping) else ()
        decisions[case_id] = decide_live(
            requested=requested,
            requires_capabilities=tuple(str(item) for item in requires),
            available_capabilities=available_capabilities,
        )
    return decisions
