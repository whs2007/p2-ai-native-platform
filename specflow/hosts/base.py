"""归一化事件与宿主适配协议（ADR-022）。

本模块不 import `specflow.hooks`，避免协议层循环依赖；
阻断载荷以 dict 形式返回，由 hooks/manager 构造 HookOutcome。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from specflow.hosts.normalize import detect_host, normalize_event, normalize_tool

__all__ = ["HostEvent", "deny_payload", "host_event_from_payload"]


@dataclass
class HostEvent:
    """宿主事件的最小公共形状。"""

    host: str
    kind: str  # 规范名：SessionStart / UserPromptSubmit / PreToolUse / PostToolUse
    session_id: str = ""
    cwd: str = ""
    prompt: str = ""
    tool_name: str = ""
    tool_kind: str = "unknown"
    tool_input: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def event(self) -> str:
        return self.kind


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def host_event_from_payload(
    raw: Mapping[str, Any] | None,
    *,
    host: str | None = None,
    env: Mapping[str, str] | None = None,
) -> HostEvent:
    """把任意受支持宿主的 stdin JSON 翻成 HostEvent。

    未知事件名保留原文（`kind=raw`），由 manager 决定是否降级；
    这里绝不因为解析不出就放行。
    """
    payload = dict(raw) if isinstance(raw, Mapping) else {}
    environ: Mapping[str, str] = env if env is not None else os.environ
    resolved_host = host or detect_host(payload, environ)

    event_raw = _text(payload.get("hook_event_name")) or _text(payload.get("hook_event"))
    kind = normalize_event(event_raw) or event_raw

    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        tool_input = {}
    tool_name = _text(payload.get("tool_name"))

    cwd = _text(payload.get("cwd")) or _text(environ.get("SPECFLOW_PROJECT_DIR"))
    if not cwd:
        cwd = str(Path.cwd())

    return HostEvent(
        host=resolved_host,
        kind=kind,
        session_id=_text(payload.get("session_id")) or _text(environ.get("SPECFLOW_SESSION_ID")),
        cwd=cwd,
        prompt=_text(payload.get("prompt")),
        tool_name=tool_name,
        tool_kind=normalize_tool(tool_name),
        tool_input=dict(tool_input),
        raw=payload,
    )


def deny_payload(event: str, reason: str) -> dict[str, Any]:
    """PreToolUse 的 fail-closed 载荷（CC 与 dsh 桥均可解读）。"""
    return {
        "continue": False,
        "decision": "block",
        "reason": reason,
        "hookSpecificOutput": {
            "hookEventName": event,
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        },
        "specflow": {"degraded": True, "fail_closed": True},
    }
