"""Request correlation and sensitive-data redaction for logs and audits."""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
# 相关 ID 与请求 ID 同一安全口径：可跨服务透传、可安全写日志与响应头
CORRELATION_ID_PATTERN = REQUEST_ID_PATTERN
# 重构前的流水线版本常量：E0.1 阶段所有任务都记为它；E2/E4 通过 provider 钩子注入新版本
PIPELINE_VERSION_LEGACY = "legacy-v1"
DEFAULT_PIPELINE_VERSION = PIPELINE_VERSION_LEGACY
SENSITIVE_KEY_PATTERN = re.compile(
    r"password|passwd|secret|token|authorization|cookie|phone|"
    r"document_text|ocr_text|content|file_path",
    re.IGNORECASE,
)
SAFE_METADATA_KEYS = frozenset(
    {
        "phone_masked",
        "token_expires_minutes",
        "total_count",
        "changed_count",
    }
)
SECRET_TEXT_PATTERN = re.compile(
    r"(?i)(password|passwd|token|secret|authorization|cookie)"
    r"(\s*[=:]\s*)([^\s,;&]+)"
)
TOKEN_QUERY_PATTERN = re.compile(r"(?i)([?&](?:token|access_token|refresh_token)=)[^&\s]+")
BEARER_PATTERN = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+")

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
request_ip_var: ContextVar[str | None] = ContextVar("request_ip", default=None)
actor_user_id_var: ContextVar[str | None] = ContextVar("actor_user_id", default=None)
tenant_id_var: ContextVar[str | None] = ContextVar("tenant_id", default=None)
# 跨任务链路相关 ID：一次导入 → 图谱 → OCR → 审查 → 人工修正共用同一个值。
# 背景线程不继承 contextvar，跨线程必须显式传值（见 correlation_context）。
correlation_id_var: ContextVar[str | None] = ContextVar("correlation_id", default=None)


def normalize_request_id(value: str | None) -> str | None:
    """Keep a caller-provided request ID only when it is bounded and safe."""
    candidate = (value or "").strip()
    return candidate if REQUEST_ID_PATTERN.fullmatch(candidate) else None


def normalize_correlation_id(value: str | None) -> str | None:
    """Keep a caller-provided correlation ID only when it is bounded and safe."""
    candidate = (value or "").strip()
    return candidate if CORRELATION_ID_PATTERN.fullmatch(candidate) else None


def new_correlation_id() -> str:
    """生成一个新的相关 ID（32 位十六进制，满足 CORRELATION_ID_PATTERN）。"""
    return uuid.uuid4().hex


def current_correlation_id() -> str | None:
    """读取当前上下文的相关 ID（未绑定为 None）。"""
    return correlation_id_var.get()


def bind_correlation(correlation_id: str | None) -> str:
    """绑定相关 ID；未给或非法时生成一个新的，返回实际生效值。"""
    effective = normalize_correlation_id(correlation_id) or new_correlation_id()
    correlation_id_var.set(effective)
    return effective


@contextmanager
def correlation_context(correlation_id: str | None) -> Iterator[str]:
    """在 with 块内绑定相关 ID，退出时恢复原值（后台线程入口用）。"""
    effective = normalize_correlation_id(correlation_id) or new_correlation_id()
    token = correlation_id_var.set(effective)
    try:
        yield effective
    finally:
        correlation_id_var.reset(token)


def bind_request(
    request_id: str,
    ip: str | None,
    correlation_id: str | None = None,
) -> str:
    """绑定一次请求的上下文，返回本次生效的相关 ID。

    correlation 未显式给出时回落到 request_id，保证每个请求都可被串联。
    """
    request_id_var.set(request_id)
    request_ip_var.set(ip)
    effective = normalize_correlation_id(correlation_id) or request_id
    correlation_id_var.set(effective)
    return effective


def bind_principal(user_id: Any, tenant_id: Any) -> None:
    actor_user_id_var.set(str(user_id) if user_id else None)
    tenant_id_var.set(str(tenant_id) if tenant_id else None)


def clear_context() -> None:
    request_id_var.set(None)
    request_ip_var.set(None)
    actor_user_id_var.set(None)
    tenant_id_var.set(None)
    correlation_id_var.set(None)


def redact_text(value: str) -> str:
    """Redact common credential and token representations from log text."""
    redacted = BEARER_PATTERN.sub(r"\1[REDACTED]", value)
    redacted = SECRET_TEXT_PATTERN.sub(r"\1\2[REDACTED]", redacted)
    redacted = TOKEN_QUERY_PATTERN.sub(r"\1[REDACTED]", redacted)
    return redacted


def sanitize_metadata(value: Any) -> Any:
    """Return JSON-compatible metadata without credentials or personal payloads."""
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for raw_key, raw_value in value.items():
            key = str(raw_key)
            if key not in SAFE_METADATA_KEYS and SENSITIVE_KEY_PATTERN.search(key):
                result[key] = "[REDACTED]"
            else:
                result[key] = sanitize_metadata(raw_value)
        return result
    if isinstance(value, (list, tuple, set)):
        return [sanitize_metadata(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)[:1000]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact_text(str(value))[:1000]


class RequestContextFilter(logging.Filter):
    """Attach correlation fields to records and redact credential-like text."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get() or "-"
        record.correlation_id = correlation_id_var.get() or "-"
        record.user_id = actor_user_id_var.get() or "-"
        record.tenant_id = tenant_id_var.get() or "-"
        if isinstance(record.msg, str):
            record.msg = redact_text(record.msg)
        if isinstance(record.args, dict):
            record.args = {
                key: sanitize_metadata(value)
                for key, value in record.args.items()
            }
        elif isinstance(record.args, tuple):
            record.args = tuple(
                sanitize_metadata(value)
                for value in record.args
            )
        return True
