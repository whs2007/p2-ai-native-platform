"""内联后端：复用现有 StageRunner，保持离线 demo 与 CI 行为不变。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from specflow.backends.base import BackendResult

__all__ = ["InlineBackend"]


class InlineBackend:
    name = "inline"

    def execute(self, command: str, *, project_dir: Any) -> BackendResult:
        from specflow.artifacts.indexer import Indexer
        from specflow.artifacts.store import ArtifactStore
        from specflow.cli import _run_args, _split_words
        from specflow.config import Settings
        from specflow.engine.runner import StageRunner
        from specflow.engine.stages import get_stage, load_stages
        from specflow.engine.state import StateStore
        from specflow.llm import get_llm
        from specflow.platforms import get_platform
        from specflow.util import parse_kv_flags

        settings = Settings.load(project_dir=Path(project_dir))
        words = _split_words([command])
        if not words:
            return BackendResult(command, command, self.name, False, notes=["空命令"])
        stage_command = words[0] if words[0].startswith("/") else "/" + words[0]
        stage = get_stage(stage_command)
        if stage is None:
            return BackendResult(
                "",
                stage_command,
                self.name,
                False,
                notes=[f"未知阶段：{stage_command}", "可用：" + "、".join(load_stages(settings.skills_dir))],
            )
        positionals, flags = parse_kv_flags(words[1:])
        args = _run_args(stage.slug, positionals, flags)
        runner = StageRunner(
            settings,
            ArtifactStore(settings),
            StateStore(settings.state_path),
            Indexer(settings),
            get_llm(settings),
            get_platform(settings),
        )
        result = runner.run(stage, args)
        return BackendResult(
            stage_id=result.stage_id,
            command=stage_command,
            backend=self.name,
            ok=result.exit_code == 0,
            artifacts=list(result.artifacts),
            notes=[result.summary] if result.summary else [],
            details=dict(result.details),
        )
