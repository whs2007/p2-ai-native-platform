"""请求级上下文：correlation id / 已认证身份 / 审计日志。

用 ContextVar 而不是全局对象，让同一个进程里的 CLI、hook 子进程、Web 请求
各自持有独立身份；异步/线程场景下也不会串号。
"""

from __future__ import annotations

import contextvars
import uuid
from typing import Any

__all__ = [
    "bind_audit",
    "bind_correlation",
    "bind_identity",
    "correlation_id",
    "current_audit",
    "current_identity",
    "new_correlation_id",
]

_correlation: contextvars.ContextVar[str] = contextvars.ContextVar("specflow_correlation", default="")
_identity: contextvars.ContextVar[Any] = contextvars.ContextVar("specflow_identity", default=None)
_audit: contextvars.ContextVar[Any] = contextvars.ContextVar("specflow_audit", default=None)


def new_correlation_id() -> str:
    return "REQ-" + uuid.uuid4().hex[:12].upper()


def bind_correlation(value: str | None = None) -> str:
    cid = (value or "").strip() or new_correlation_id()
    _correlation.set(cid)
    return cid


def correlation_id() -> str:
    return _correlation.get()


def bind_identity(value: Any) -> None:
    _identity.set(value)


def current_identity() -> Any:
    return _identity.get()


def bind_audit(value: Any) -> None:
    _audit.set(value)


def current_audit() -> Any:
    return _audit.get()
