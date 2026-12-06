"""ADR-022 执行后端契约测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from specflow.backends import ExecutionBackend, HostBackend, InlineBackend


def test_backends_satisfy_protocol() -> None:
    assert isinstance(HostBackend(), ExecutionBackend)
    assert isinstance(InlineBackend(), ExecutionBackend)


def test_host_prepare_writes_claude_code_agents(tmp_path: Path) -> None:
    result = HostBackend().prepare(tmp_path, host="claude-code")
    assert len(result["agents"]) == 4
    for name in ("planner", "test-writer", "executor", "verifier"):
        target = tmp_path / ".claude" / "agents" / f"{name}.md"
        assert target.is_file()
        assert "硬约束" in target.read_text(encoding="utf-8")


def test_host_prepare_preseeds_dsh_trust(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 信任状态写入 $DSH_HOME；测试必须隔离，不许碰真实用户主目录。
    dsh_home = tmp_path / "dsh-home"
    monkeypatch.setenv("DSH_HOME", str(dsh_home))
    result = HostBackend().prepare(tmp_path, host="dsh")
    hooks = tmp_path / ".dsh" / "hooks.json"
    assert hooks.is_file()
    config = json.loads(hooks.read_text(encoding="utf-8"))
    assert "tools/pre-execute" in config["hooks"]
    assert result["dsh_trust"]["trusted_hash"].startswith("sha256:")
    state = dsh_home / "project-hooks" / "state.json"
    assert state.is_file()


def test_inline_backend_rejects_unknown_command(tmp_path: Path) -> None:
    result = InlineBackend().execute("/no-such-stage", project_dir=tmp_path)
    assert result.ok is False
    assert result.backend == "inline"


def test_backend_result_serializes() -> None:
    from specflow.backends import BackendResult

    payload = BackendResult("S1", "/prd-input", "host", True, ["prd.md"]).to_dict()
    assert payload["artifacts"] == ["prd.md"]
    assert payload["ok"] is True
