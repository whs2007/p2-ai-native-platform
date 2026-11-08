"""阶段契约一致性 / 降级态门控治理（架构评审遗留项）。

锁定三件事：
1. `FALLBACK_STAGE_DEFS` 与 9 份 `SKILL.md` 逐字段一致（防止旧规则放宽 `:approved`）；
2. `load_stage_defs` 的解析失败有原因留痕，`strict=True` 能 fail-fast；
3. 契约不可用时 hooks 返回 `gate=skip`，绝不拿内置降级表去判门控。
"""
from __future__ import annotations

import pytest

from specflow.hooks import _support
from specflow.hooks.protocol import HookInput


# ---------------------------------------------------------------------- #
# 一致性自检
# ---------------------------------------------------------------------- #
def test_fallback_matches_authoritative_skills(settings) -> None:
    result = _support.verify_stage_defs(settings.skills_dir)
    assert result["ok"] is True
    assert result["checked"] == 9
    assert result["drift"] == []
    assert result["error"] is None


def test_verify_detects_single_field_drift(settings) -> None:
    """故意把 S7 的 requires 改回旧值，自检必须抓到。"""
    tampered = tuple(
        dict(item, requires=("qa-report.md",)) if item["command"] == "/archive" else dict(item)
        for item in _support.FALLBACK_STAGE_DEFS
    )
    result = _support.verify_stage_defs(settings.skills_dir, fallback=tampered)
    assert result["ok"] is False
    hits = [d for d in result["drift"] if d["command"] == "/archive" and d["field"] == "requires"]
    assert hits
    assert hits[0]["authoritative"] == ("qa-report.md:approved",)
    assert hits[0]["fallback"] == ("qa-report.md",)


def test_verify_reports_missing_stage(settings) -> None:
    result = _support.verify_stage_defs(
        settings.skills_dir, fallback=_support.FALLBACK_STAGE_DEFS[:-1]
    )
    assert result["ok"] is False
    assert any(
        d["field"] == "<stage>" and d["authoritative"] == "存在" and d["fallback"] == "缺失"
        for d in result["drift"]
    )


def test_verify_reports_parse_failure(tmp_path) -> None:
    result = _support.verify_stage_defs(tmp_path / "no-skills")
    assert result["ok"] is False
    assert result["checked"] == 0
    assert result["error"]


# ---------------------------------------------------------------------- #
# 加载失败不再静默
# ---------------------------------------------------------------------- #
def test_load_stage_defs_strict_raises_and_records_reason(settings, monkeypatch) -> None:
    import specflow.engine.stages as stages_mod

    def boom(_path):
        raise RuntimeError("SKILL.md front-matter 损坏")

    monkeypatch.setattr(stages_mod, "load_stages", boom)
    with pytest.raises(_support.StageDefsError, match=r"SKILL\.md front-matter 损坏"):
        _support.load_stage_defs(settings, strict=True)

    defs = _support.load_stage_defs(settings)
    assert len(defs) == 9
    assert "SKILL.md front-matter 损坏" in (_support.last_stage_defs_error() or "")
    assert all(entry["obj"] is None for entry in defs.values())


def test_load_stage_defs_clears_error_on_recovery(settings, monkeypatch) -> None:
    import specflow.engine.stages as stages_mod

    original = stages_mod.load_stages
    monkeypatch.setattr(stages_mod, "load_stages", lambda _p: (_ for _ in ()).throw(RuntimeError("boom")))
    _support.load_stage_defs(settings)
    assert _support.last_stage_defs_error()

    monkeypatch.setattr(stages_mod, "load_stages", original)
    defs = _support.load_stage_defs(settings)
    assert _support.last_stage_defs_error() is None
    assert all(entry["obj"] is not None for entry in defs.values())


# ---------------------------------------------------------------------- #
# 降级态不参与门控判定
# ---------------------------------------------------------------------- #
def test_degraded_hooks_skip_gate_instead_of_using_fallback(settings, monkeypatch, inited_repo) -> None:
    import specflow.engine.stages as stages_mod
    from specflow.hooks import user_prompt_submit

    monkeypatch.setattr(
        stages_mod, "load_stages",
        lambda _p: (_ for _ in ()).throw(RuntimeError("阶段契约不可用")),
    )
    outcome = user_prompt_submit.handle(
        HookInput(event="UserPromptSubmit", prompt="/qa-validate", session_id="s-defs"),
        settings,
    )
    meta = outcome.payload["specflow"]
    assert meta["gate"] == "skip"
    assert meta["degraded"] is True
    assert "阶段契约不可用" in meta["degraded_reason"]
    context = outcome.payload["hookSpecificOutput"]["additionalContext"]
    assert "内置降级表不参与门控判定" in context
    assert "specflow run" in context
    assert outcome.exit_code == 0


def test_normal_path_gate_still_uses_authoritative_contract(settings, inited_repo) -> None:
    """正常路径不得被误判为降级，且 S6 必须要求 tdd-report.md:approved。"""
    stage_obj, defn, degraded = _support.resolve_stage(settings, "/qa-validate")
    assert degraded is False
    assert stage_obj is not None
    assert any(
        req.artifact == "tdd-report.md" and req.status == "approved"
        for req in stage_obj.requires
    )
    assert defn["id"] == "S6"
