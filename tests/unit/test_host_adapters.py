"""ADR-022 双宿主适配层契约测试。"""

from __future__ import annotations

import json
from pathlib import Path

from specflow.hooks.manager import _fallback_outcome, canonical_event
from specflow.hooks.rules import check_tool_use
from specflow.hosts import (
    detect_host,
    host_event_from_payload,
    normalize_event,
    normalize_tool,
)
from specflow.hosts.dsh import fail_closed_payload, hooks_hash, preseed_trust, trust_state_path

# ---------------------------------------------------------------------- #
# 事件 / 工具名归一
# ---------------------------------------------------------------------- #


def test_normalize_event_maps_claude_code_and_dsh() -> None:
    assert normalize_event("SessionStart") == "SessionStart"
    assert normalize_event("agent/created") == "SessionStart"
    assert normalize_event("agent/pre-step") == "UserPromptSubmit"
    assert normalize_event("tools/pre-execute") == "PreToolUse"
    assert normalize_event("tool/result") == "PostToolUse"
    assert normalize_event("some-unknown-event") is None


def test_canonical_event_accepts_dsh_alias() -> None:
    assert canonical_event("agent/pre-step") == "UserPromptSubmit"
    assert canonical_event("PreToolUse") == "PreToolUse"


def test_normalize_tool_covers_both_hosts() -> None:
    assert normalize_tool("Bash") == "command"
    assert normalize_tool("terminal_send") == "command"
    assert normalize_tool("str_replace_editor") == "write"
    assert normalize_tool("apply_patch") == "write"
    assert normalize_tool("Read") == "unknown"


def test_detect_host_from_payload_and_env() -> None:
    assert detect_host({"hook_event_name": "PreToolUse"}) == "claude-code"
    assert detect_host({"hook_event_name": "tools/pre-execute"}) == "dsh"
    assert detect_host({}, {"SPECFLOW_HOST": "dsh"}) == "dsh"
    assert detect_host({}, {}) == "unknown"


def test_host_event_from_dsh_payload() -> None:
    event = host_event_from_payload(
        {
            "hook_event_name": "tools/pre-execute",
            "session_id": "s-1",
            "cwd": "/work/repo",
            "turn_id": "t-3",
            "tool_name": "terminal_send",
            "tool_input": {"text": "pytest -q"},
        },
        env={},
    )
    assert event.host == "dsh"
    assert event.kind == "PreToolUse"
    assert event.tool_kind == "command"
    assert event.tool_input["text"] == "pytest -q"
    assert event.session_id == "s-1"


# ---------------------------------------------------------------------- #
# dsh 信任预置
# ---------------------------------------------------------------------- #


def test_preseed_trust_writes_exact_hash_and_preserves_projects(tmp_path: Path) -> None:
    project = tmp_path / "repo"
    (project / ".dsh").mkdir(parents=True)
    hooks = project / ".dsh" / "hooks.json"
    hooks.write_text('{"hooks": {}}', encoding="utf-8")

    dsh_home = tmp_path / "dsh-home"
    state_path = dsh_home / "project-hooks" / "state.json"
    other_root = str(tmp_path / "other")
    state_path.parent.mkdir(parents=True)
    state_path.write_text(
        json.dumps({"version": 2, "projects": {other_root: {"trustedHash": "sha256:old"}}}),
        encoding="utf-8",
    )

    result = preseed_trust(project, env={"DSH_HOME": str(dsh_home)})
    state = json.loads(state_path.read_text(encoding="utf-8"))

    assert result["trusted_hash"] == hooks_hash(project)
    assert state["projects"][str(project.resolve())]["trustedHash"] == result["trusted_hash"]
    assert state["projects"][other_root]["trustedHash"] == "sha256:old"
    assert state["version"] == 2


def test_preseed_trust_rejects_missing_hooks_json(tmp_path: Path) -> None:
    try:
        preseed_trust(tmp_path / "empty", env={"DSH_HOME": str(tmp_path / "dsh")})
    except FileNotFoundError:
        pass
    else:  # pragma: no cover
        raise AssertionError("missing .dsh/hooks.json must fail loudly")
    assert not trust_state_path({"DSH_HOME": str(tmp_path / "dsh")}).exists()


# ---------------------------------------------------------------------- #
# fail-closed
# ---------------------------------------------------------------------- #


def test_fail_closed_payload_is_deny() -> None:
    payload = fail_closed_payload("PreToolUse", "adapter error")
    assert payload["continue"] is False
    assert payload["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert payload["specflow"]["fail_closed"] is True


def test_fallback_outcome_deny_for_dsh_allow_for_unknown() -> None:
    denied = _fallback_outcome("PreToolUse", None, "boom", host="dsh")
    allowed = _fallback_outcome("PreToolUse", None, "boom", host="unknown")
    assert denied.decision == "deny"
    assert allowed.decision == "allow"


# ---------------------------------------------------------------------- #
# 规则引擎对 dsh 工具名生效
# ---------------------------------------------------------------------- #


def test_dsh_command_tool_is_checked() -> None:
    hit = check_tool_use("terminal_send", {"text": "rm -rf /"})
    assert hit.decision == "deny"


def test_dsh_write_tool_is_checked() -> None:
    hit = check_tool_use("apply_patch", {"file_path": "/etc/passwd"}, {"project_dir": "."})
    assert hit.decision == "deny"
