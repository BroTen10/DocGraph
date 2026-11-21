# -*- coding: utf-8 -*-
"""测试用数据库安全闸门（独立脚本入口与 pytest 共用）。

背景（一次真实数据事故）：`tests/**/*_world.py` 的模块级夹具会 ``DROP SCHEMA`` 重建数据库。
在 pytest 下 ``tests/conftest.py`` 会把 ``TEST_DATABASE_URL`` 映射成 ``DATABASE_URL`` 并校验库名以
``_test`` 结尾；但**独立脚本入口**（``python tests/xxx.py``）不走 conftest：
若此时只导出了 ``PG_PASSWORD`` 而没导出 ``DATABASE_URL``，``app.config.Settings`` 会回落到
``backend/.env`` 的 ``PG_DB``（默认 ``doc_review``，即本地开发库），于是 ``DROP SCHEMA`` 直接抹掉开发数据。

本模块提供两层防护：

1. :func:`bind_test_database` —— 在任何 ``app.*`` 导入**之前**调用：把 ``TEST_DATABASE_URL`` 映射为
   ``DATABASE_URL``（缺省时按约定的 ``_test`` 库名与 ``PG_PASSWORD`` 兜底），并提供 pytest 同口径的必需环境变量。
2. :func:`require_test_database` —— 在 ``DROP SCHEMA`` **之前**调用：库名不以 ``_test`` 结尾时**拒绝重建**
   （pytest 下 skip，独立脚本下抛错退出），绝不冒险。

本文件不匹配 ``pytest.ini`` 的 ``python_files``，不会被收集为测试。
"""

from __future__ import annotations

import os
import sys
from urllib.parse import urlparse, urlunparse

__all__ = [
    "EXIT_CODE_UNSAFE_DATABASE",
    "bind_test_database",
    "database_name_of",
    "require_test_database",
]

EXIT_CODE_UNSAFE_DATABASE = 2

#: 独立脚本入口的兜底库名（与 tests/README.md 的约定一致）
DEFAULT_TEST_DATABASE_NAME = "doc_review_test"


def database_name_of(dsn: str | None) -> str:
    """从 SQLAlchemy DSN 中取出库名（未给或不可解析时返回空串）。"""

    if not dsn:
        return ""
    return urlparse(str(dsn)).path.lstrip("/")


def _derive_test_dsn() -> str | None:
    """按约定拼一个 ``*_test`` DSN：优先复用 TEST_DATABASE_URL，其次用 PG_PASSWORD 兜底。"""

    supplied = os.environ.get("TEST_DATABASE_URL", "").strip()
    if supplied:
        return supplied
    password = os.environ.get("PG_PASSWORD", "").strip()
    if not password:
        return None
    host = os.environ.get("PG_HOST", "localhost").strip() or "localhost"
    port = os.environ.get("PG_PORT", "5432").strip() or "5432"
    user = os.environ.get("PG_USER", "postgres").strip() or "postgres"
    netloc = f"{user}:{password}@{host}:{port}"
    return urlunparse(("postgresql+psycopg2", netloc, f"/{DEFAULT_TEST_DATABASE_NAME}", "", "", ""))


def bind_test_database(*, force: bool = False) -> str:
    """在任何 ``app.*`` 导入之前调用：把 ``DATABASE_URL`` 指向测试库。

    返回最终生效的 DSN（可能为空）。``force=True`` 时即使 ``DATABASE_URL`` 已有值也覆盖
    （供独立脚本入口在同进程内可能残留上一轮环境时使用）。
    """

    if not force and os.environ.get("DATABASE_URL"):
        return os.environ["DATABASE_URL"]
    dsn = _derive_test_dsn()
    if dsn:
        os.environ["DATABASE_URL"] = dsn
    # 与 tests/conftest.py 同口径的必需环境变量（独立脚本入口缺这些会直接报配置错误）
    os.environ.setdefault("APP_DEBUG", "true")
    os.environ.setdefault("APP_SECRET_KEY", "test-only-secret-key-" + "x" * 48)
    os.environ.setdefault("SESSION_COOKIE_SECURE", "false")
    os.environ.setdefault("EMAIL_BACKEND", "outbox")
    return os.environ.get("DATABASE_URL", "")


def require_test_database(engine=None) -> str:
    """在 ``DROP SCHEMA`` 之前调用：库名不以 ``_test`` 结尾就拒绝重建。

    - pytest 运行时 → ``pytest.skip``（该模块的用例整体跳过，不冒险）；
    - 独立脚本运行时 → 打印原因并 ``SystemExit(EXIT_CODE_UNSAFE_DATABASE)``。
    """

    if engine is None:  # pragma: no cover - 延迟导入，避免影响 app 导入顺序
        from app.database import engine as engine  # noqa: PLC0415

    name = database_name_of(str(engine.url))
    if name.endswith("_test"):
        return name
    message = (
        f"拒绝在非测试库上重建 schema：当前 DATABASE_URL 指向 {name!r}（不以 _test 结尾）。"
        "独立脚本入口请先导出 TEST_DATABASE_URL（指向 *_test 库）再运行。"
    )
    if "pytest" in sys.modules:
        import pytest  # noqa: PLC0415

        pytest.skip(message)
    print(f"[db-safety] {message}", file=sys.stderr)
    raise SystemExit(EXIT_CODE_UNSAFE_DATABASE)
