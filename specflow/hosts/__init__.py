"""宿主适配层（ADR-022）。

把 Claude Code / DeepSeek Harness 的事件与工具名翻成同一套规范形状，
让 hook handler 与规则引擎保持宿主无关。
"""

from __future__ import annotations

from specflow.hosts.base import HostEvent, deny_payload, host_event_from_payload
from specflow.hosts.normalize import detect_host, normalize_event, normalize_tool

__all__ = [
    "HostEvent",
    "deny_payload",
    "detect_host",
    "host_event_from_payload",
    "normalize_event",
    "normalize_tool",
]
