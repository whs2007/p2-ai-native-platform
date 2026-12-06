"""Claude Code 宿主适配（ADR-022）。

Claude Code 的 shell-hook 协议是本项目的原生协议，adapter 只保留薄封装：
`specflow hook <Event>` 的 argv 决定事件，stdin JSON 提供上下文字段。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from specflow.hosts.base import HostEvent, host_event_from_payload

__all__ = ["HOST", "event_name", "parse"]

HOST = "claude-code"


def parse(raw: Mapping[str, Any] | None) -> HostEvent:
    return host_event_from_payload(raw, host=HOST)


def event_name(event: HostEvent, *, fallback: str) -> str:
    """argv 事件优先；stdin 只用于校验，避免宿主字段串改阶段。"""
    return fallback or event.kind
