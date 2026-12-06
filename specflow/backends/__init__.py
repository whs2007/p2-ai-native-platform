"""执行后端（ADR-022）：`inline` 自跑 LLM，`host` 由宿主模型生成内容。"""

from __future__ import annotations

from specflow.backends.base import BackendResult, ExecutionBackend
from specflow.backends.host import HostBackend
from specflow.backends.inline import InlineBackend

__all__ = ["BackendResult", "ExecutionBackend", "HostBackend", "InlineBackend"]
