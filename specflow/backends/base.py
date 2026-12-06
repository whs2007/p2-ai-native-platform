"""执行后端协议（ADR-022 / 方案 A1-3）。

两种后端共享同一套状态机、产物契约与门控，只在「谁生成内容」上不同：

- `inline`：平台自己调 LLM（现有 `Runner`），可离线 mock，用于 CI 与无宿主场景；
- `host`：宿主（Claude Code / dsh）的模型写文件，hooks 负责校验、登记与推进。

本模块不 import engine/llm，避免 hook 冷启动拉重依赖。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

__all__ = ["BackendResult", "ExecutionBackend"]


@dataclass
class BackendResult:
    """一次阶段执行的统一结果形状。"""

    stage_id: str
    command: str
    backend: str
    ok: bool
    artifacts: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_id": self.stage_id,
            "command": self.command,
            "backend": self.backend,
            "ok": bool(self.ok),
            "artifacts": list(self.artifacts),
            "notes": list(self.notes),
            "details": dict(self.details),
        }


@runtime_checkable
class ExecutionBackend(Protocol):
    """所有后端必须实现的窄接口。"""

    name: str

    def execute(self, command: str, *, project_dir: Any) -> BackendResult:
        """执行一条阶段命令（如 `/prd-input`）。"""
        ...
