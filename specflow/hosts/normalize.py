"""宿主事件 / 工具名归一（ADR-022）。

只做字段翻译，不含业务判定；核心 hook 逻辑只读这里的规范名。
规范事件名沿用 Claude Code 的四个名字，dsh 事件映射到同一个集合。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

__all__ = [
    "CANONICAL_EVENTS",
    "detect_host",
    "normalize_event",
    "normalize_tool",
]

#: 规范事件名 → 该宿主下的别名（大小写与分隔符不敏感）
_CANONICAL_ALIASES: dict[str, tuple[str, ...]] = {
    "SessionStart": (
        "sessionstart",
        "agent/session-start",
        "agent/created",
        "session/created",
    ),
    "UserPromptSubmit": (
        "userpromptsubmit",
        "agent/pre-step",
        "user/message",
    ),
    "PreToolUse": (
        "pretooluse",
        "tools/pre-execute",
        "tool/call",
    ),
    "PostToolUse": (
        "posttooluse",
        "tools/post-execute",
        "tool/result",
        "session/event",
    ),
}

CANONICAL_EVENTS: tuple[str, ...] = tuple(_CANONICAL_ALIASES)


def _key(value: str) -> str:
    return "".join(ch for ch in value.lower() if ch.isalnum())


_LOOKUP: dict[str, str] = {}
for _canonical, _aliases in _CANONICAL_ALIASES.items():
    _LOOKUP[_key(_canonical)] = _canonical
    for _alias in _aliases:
        _LOOKUP[_key(_alias)] = _canonical


def normalize_event(event: str | None) -> str | None:
    """把宿主事件名翻成规范名；未知返回 None。"""
    if not isinstance(event, str) or not event.strip():
        return None
    return _LOOKUP.get(_key(event.strip()))


def normalize_tool(tool_name: str | None) -> str:
    """工具名 → `command` / `write` / `unknown`。

    覆盖 Claude Code 与 dsh 的工具命名差异：
    - dsh `terminal_send` 属于命令类；
    - dsh `apply_patch` / `str_replace_editor` 属于写类。
    """
    name = (tool_name or "").strip().lower().replace("-", "_")
    if name in {
        "bash",
        "shell",
        "sh",
        "powershell",
        "pwsh",
        "cmd",
        "terminal",
        "terminal_send",
        "run_command",
    }:
        return "command"
    if name in {
        "write",
        "edit",
        "multiedit",
        "multi_edit",
        "notebookedit",
        "notebook_edit",
        "apply_patch",
        "str_replace_editor",
    }:
        return "write"
    return "unknown"


def detect_host(raw: Mapping[str, Any] | None, env: Mapping[str, str] | None = None) -> str:
    """从 stdin 载荷或环境推断宿主：`claude-code` / `dsh` / `unknown`。"""
    environ: Mapping[str, str] = env if env is not None else os.environ
    configured = str(environ.get("SPECFLOW_HOST", "")).strip().lower()
    if configured in {"claude-code", "claudecode", "cc"}:
        return "claude-code"
    if configured in {"dsh", "deepseek-harness", "deepseekharness"}:
        return "dsh"

    payload = raw if isinstance(raw, Mapping) else {}
    event = str(payload.get("hook_event_name") or "")
    if event:
        key = _key(event)
        if key in {_key(item) for item in CANONICAL_EVENTS}:
            return "claude-code"
        if "/" in event or key in {
            _key(item) for _aliases in _CANONICAL_ALIASES.values() for item in _aliases
        }:
            return "dsh"
    if any(key in payload for key in ("turn_id", "agent_id", "sessionId")):
        return "dsh"
    return "unknown"
