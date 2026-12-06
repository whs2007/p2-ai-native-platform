"""宿主后端：准备宿主工作区 + 收集宿主写入结果（ADR-022 / 方案 A1-3）。

宿主模式的职责边界：

- **宿主负责**：按 SKILL.md 生成产物、写代码与测试；
- **平台负责**：写宿主配置、校验契约、登记产物、推进状态（由 hooks 完成）。

`execute()` 不做生成，只调用 `collect()` 汇总当前状态；真正的生成发生在宿主会话里。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from specflow.backends.base import BackendResult

__all__ = ["HostBackend"]

_AGENTS = ("planner", "test-writer", "executor", "verifier")
_DSH_HOOKS = {
    "agent/created": [{"command": "specflow hook SessionStart", "timeout": 10}],
    "agent/pre-step": [{"command": "specflow hook UserPromptSubmit", "timeout": 10, "firstStepOnly": True}],
    "tools/pre-execute": [
        {
            "command": "specflow hook PreToolUse",
            "timeout": 5,
            "matcher": "bash|pwsh|terminal_send|write|edit|apply_patch|str_replace_editor",
        }
    ],
}


class HostBackend:
    name = "host"

    def prepare(self, project_dir: Any, *, host: str = "claude-code") -> dict[str, Any]:
        """写宿主配置：Claude Code 子代理 + dsh 项目钩子（含信任预置）。"""
        root = Path(project_dir)
        source = Path(__file__).resolve().parents[1] / "templates" / "agents"
        target = root / ".claude" / "agents"
        installed: list[str] = []
        if source.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            for role in _AGENTS:
                candidate = source / f"{role}.md"
                if candidate.is_file():
                    (target / f"{role}.md").write_text(
                        candidate.read_text(encoding="utf-8"), encoding="utf-8"
                    )
                    installed.append(f".claude/agents/{role}.md")

        result: dict[str, Any] = {"host": host, "agents": installed}
        if host == "dsh":
            from specflow.hosts.dsh import preseed_trust

            hooks = root / ".dsh" / "hooks.json"
            hooks.parent.mkdir(parents=True, exist_ok=True)
            hooks.write_text(
                json.dumps({"hooks": _DSH_HOOKS}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            result["dsh_trust"] = preseed_trust(root)
            result["dsh_hooks"] = ".dsh/hooks.json"
        return result

    def collect(self, project_dir: Any, command: str = "") -> BackendResult:
        """汇总宿主会话产物：读 state 与产物，不修改任何内容。"""
        from specflow.artifacts import schema as artifact_schema
        from specflow.artifacts.store import ArtifactStore
        from specflow.config import Settings
        from specflow.engine.state import StateStore

        settings = Settings.load(project_dir=Path(project_dir))
        state = StateStore(settings.state_path).load()
        store = ArtifactStore(settings)
        loaded = store.list()
        artifacts = sorted(getattr(item, "name", "") for item in loaded)
        problems: list[str] = []
        for artifact in loaded:
            problems.extend(
                f"{getattr(artifact, 'name', '?')}: {item}" for item in artifact_schema.validate(artifact)
            )
        return BackendResult(
            stage_id=state.stage,
            command=command,
            backend=self.name,
            ok=not problems,
            artifacts=artifacts,
            notes=[f"宿主阶段：{state.stage}", f"产物数：{len(artifacts)}"],
            details={"validation_errors": problems, "needs_human": bool(state.needs_human)},
        )

    def execute(self, command: str, *, project_dir: Any) -> BackendResult:
        return self.collect(project_dir, command)
