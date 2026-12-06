"""DeepSeek Harness 宿主适配（ADR-022）。

职责有三：

1. 把 dsh 的事件 / 工具名翻成规范事件；
2. 预置 `.dsh/hooks.json` 的信任指纹，让自动化无需手工点面板；
3. 在异常路径提供 fail-closed 载荷（dsh 桥默认是 fail-open）。

项目钩子来自第三方插件 `dsh-project-hooks`，状态文件在
`$DSH_HOME/project-hooks/state.json`（默认 `~/.dsh/project-hooks/state.json`）。
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from specflow.hosts.base import HostEvent, deny_payload, host_event_from_payload
from specflow.util import atomic_write_text

__all__ = [
    "HOST",
    "fail_closed_payload",
    "hooks_hash",
    "parse",
    "preseed_trust",
]

HOST = "dsh"
_HOOKS_REL = Path(".dsh") / "hooks.json"


def parse(raw: Mapping[str, Any] | None) -> HostEvent:
    return host_event_from_payload(raw, host=HOST)


def fail_closed_payload(event: str, reason: str) -> dict[str, Any]:
    return deny_payload(event, reason)


def dsh_home(env: Mapping[str, str] | None = None) -> Path:
    environ: Mapping[str, str] = env if env is not None else os.environ
    raw = str(environ.get("DSH_HOME", "")).strip()
    return Path(raw).expanduser() if raw else Path.home() / ".dsh"


def trust_state_path(env: Mapping[str, str] | None = None) -> Path:
    return dsh_home(env) / "project-hooks" / "state.json"


def hooks_hash(project_root: Path | str) -> str | None:
    """sha256(<project>/.dsh/hooks.json)，格式 `sha256:<hex>`。"""
    target = Path(project_root).expanduser() / _HOOKS_REL
    try:
        digest = hashlib.sha256(target.read_bytes()).hexdigest()
    except OSError:
        return None
    return f"sha256:{digest}"


def preseed_trust(
    project_root: Path | str,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """写入 trustedHash，使 dsh 项目钩子在 headless 下立即生效。

    保留 state.json 里已有的其它项目条目；文件不存在时按插件的 v2 结构创建。
    """
    root = str(Path(project_root).expanduser().resolve())
    digest = hooks_hash(root)
    if digest is None:
        raise FileNotFoundError(f"未找到 {root}{os.sep}{_HOOKS_REL.as_posix()}")

    path = trust_state_path(env)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            state = {}
    except (OSError, json.JSONDecodeError):
        state = {}

    projects = state.get("projects")
    if not isinstance(projects, dict):
        projects = {}
    entry = projects.get(root)
    if not isinstance(entry, dict):
        entry = {}
    entry["enabled"] = True
    entry["trustedHash"] = digest
    entry.setdefault("hooks", {})
    projects[root] = entry
    state["version"] = 2
    state["projects"] = projects
    state.setdefault("seen", {})
    state.setdefault("defaults", {})

    atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    return {"project": root, "trusted_hash": digest, "state_path": str(path)}
