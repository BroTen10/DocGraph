# -*- coding: utf-8 -*-
"""跨平台 CJK 字体发现（确定性样本生成的先决条件）。

设计约束（E0.2 / D2 / D4）：

- 生成的扫描件/图片必须使用**真实 CJK 字体**渲染中文，否则样本内容不可读；
- 字体发现必须是**确定性**的：同一台机器上两次生成必须命中同一字体文件；
- 找不到字体时**不得静默降级**（否则会生成乱码样本），必须抛出带
  ``GOLDEN_FONT_MISSING`` 错误码的明确异常；调用方据此把相关 case 标为 SKIP；
- 不联网、不安装任何东西：只查固定候选路径，可用环境变量覆盖。

环境变量覆盖：
- ``GOLDEN_CJK_FONT``：字体文件绝对路径；
- ``GOLDEN_CJK_FONT_INDEX``：TTC 字体集合内的索引（默认 0）。
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

#: 错误码：调用方（生成器 / 测试）据此判定 SKIP 而不是 FAIL。
GOLDEN_FONT_MISSING = "GOLDEN_FONT_MISSING"

ENV_FONT_PATH = "GOLDEN_CJK_FONT"
ENV_FONT_INDEX = "GOLDEN_CJK_FONT_INDEX"

#: 跨平台候选字体（按优先级）。只列常见且自带中文覆盖的字体。
CJK_FONT_CANDIDATES: tuple[tuple[str, int], ...] = (
    # macOS
    ("/System/Library/Fonts/Hiragino Sans GB.ttc", 0),
    ("/System/Library/Fonts/PingFang.ttc", 0),
    ("/System/Library/Fonts/STHeiti Light.ttc", 0),
    ("/System/Library/Fonts/Supplemental/Songti.ttc", 0),
    ("/Library/Fonts/Arial Unicode.ttf", 0),
    # Linux
    ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0),
    ("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc", 0),
    ("/usr/share/fonts/opentype/noto/NotoSerifCJK-Regular.ttc", 0),
    ("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc", 0),
    ("/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf", 0),
    # Windows
    ("C:/Windows/Fonts/msyh.ttc", 0),
    ("C:/Windows/Fonts/simhei.ttf", 0),
    ("C:/Windows/Fonts/simsun.ttc", 0),
)


class GoldenFontMissing(RuntimeError):
    """找不到可用的 CJK 字体。"""

    code = GOLDEN_FONT_MISSING

    def __init__(self, detail: str) -> None:
        super().__init__(f"{GOLDEN_FONT_MISSING}: {detail}")
        self.detail = detail


@dataclass(frozen=True)
class FontAsset:
    """一个已确认存在的 CJK 字体文件。"""

    path: str
    index: int
    sha256: str

    @property
    def name(self) -> str:
        return Path(self.path).name

    def fingerprint(self) -> dict[str, object]:
        return {"file": self.path, "index": self.index, "sha256": self.sha256}


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def candidate_paths(env: Mapping[str, str] | None = None) -> tuple[tuple[str, int], ...]:
    """返回候选字体列表；``GOLDEN_CJK_FONT`` 存在时排在最前。"""

    environ = os.environ if env is None else env
    override = (environ.get(ENV_FONT_PATH) or "").strip()
    candidates: list[tuple[str, int]] = []
    if override:
        index = _parse_index(environ.get(ENV_FONT_INDEX))
        candidates.append((override, index))
    candidates.extend(CJK_FONT_CANDIDATES)
    return tuple(candidates)


def _parse_index(raw: str | None) -> int:
    if raw is None or not str(raw).strip():
        return 0
    try:
        value = int(str(raw).strip())
    except ValueError as exc:  # pragma: no cover - 明确报错优于静默
        raise GoldenFontMissing(f"{ENV_FONT_INDEX} 不是整数: {raw!r}") from exc
    if value < 0:
        raise GoldenFontMissing(f"{ENV_FONT_INDEX} 不能为负数: {value}")
    return value


def find_cjk_font(env: Mapping[str, str] | None = None) -> FontAsset:
    """发现第一个可用的 CJK 字体；找不到抛 :class:`GoldenFontMissing`。"""

    tried: list[str] = []
    for path, index in candidate_paths(env):
        if not os.path.isfile(path):
            tried.append(f"{path}(missing)")
            continue
        try:
            sha = _sha256_file(path)
        except OSError as exc:  # pragma: no cover - 权限等异常
            tried.append(f"{path}(unreadable:{exc})")
            continue
        return FontAsset(path=path, index=index, sha256=sha)
    raise GoldenFontMissing(
        "未找到可用的 CJK 字体；请安装中文字体或用 "
        f"{ENV_FONT_PATH} 指定字体文件。已尝试: " + ", ".join(tried[:6])
    )


def try_find_cjk_font(env: Mapping[str, str] | None = None) -> FontAsset | None:
    """软发现：找不到返回 ``None``（供 SKIP 判定使用，不抛异常）。"""

    try:
        return find_cjk_font(env)
    except GoldenFontMissing:
        return None


def font_available(env: Mapping[str, str] | None = None) -> bool:
    return try_find_cjk_font(env) is not None
