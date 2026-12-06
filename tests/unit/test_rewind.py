"""阶段级回退 rewind 的契约测试（docs/07 §5.4 补充动作）。

覆盖：目标解析、只读计划、降级与门重置、方向约束、回退后 `status --check` 一致。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from specflow.artifacts.store import ArtifactStore
from specflow.config import Settings
from specflow.engine.rewind import apply_rewind, plan_rewind, resolve_stage
from specflow.engine.state import StateStore
from specflow.errors import IllegalTransition, UsageError


def _settings(repo: Path) -> Settings:
    return Settings.load(
        project_dir=repo,
        overrides={"LLM_MODE": "mock", "PLATFORM_MODE": "mock", "SPECFLOW_OWNER": "tester"},
    )


def _save(settings: Settings, name: str, stage: str, *, status: str = "draft", body: str) -> None:
    store = ArtifactStore(settings)
    store.save(name, body, meta={"summary": f"{name} 摘要"}, status=status, stage=stage, owner="tester")
    artifact = store.load(name)
    StateStore(settings.state_path).record_artifact(
        artifact.name, artifact.version, artifact.hash, artifact.status, stage, approved_by="tester"
    )


@pytest.fixture()
def pipeline(inited_repo: Path):
    """S1→S4 四个产物都落盘、state 推进到 S4。"""
    settings = _settings(inited_repo)
    _save(settings, "prd.md", "S1", body="# PRD\n\n## 1 背景\n\n导入需求。\n")
    _save(settings, "exploration.md", "S2", body="# 探索\n\n## 1 现状\n\n已有解析器。\n")
    _save(settings, "design.md", "S3", status="approved", body="# 方案\n\n## 1 选型\n\n标准库。\n")
    _save(settings, "tasks.md", "S4", body="# 任务\n\n## 1 列表\n\n- T1 实现导入\n")
    state_store = StateStore(settings.state_path)
    state_store.advance("S4")
    state_store.record_gate("design", "approved", by="tester")
    return settings


def test_resolve_stage_accepts_three_forms(inited_repo: Path) -> None:
    settings = _settings(inited_repo)
    for form in ("S3", "s3", "/tech-design", "tech-design"):
        assert resolve_stage(settings, form).id == "S3"


def test_resolve_stage_rejects_unknown(inited_repo: Path) -> None:
    settings = _settings(inited_repo)
    with pytest.raises(UsageError) as exc:
        resolve_stage(settings, "S99")
    assert "未知阶段" in str(exc.value)


def test_plan_is_read_only(pipeline: Settings) -> None:
    plan = plan_rewind(pipeline, "S3")
    assert [item.name for item in plan.items] == ["design.md", "tasks.md"]
    assert plan.current == "S4"
    assert plan.target == "S3"
    # 计划阶段不得改动任何状态
    assert StateStore(pipeline.state_path).load().stage == "S4"
    assert ArtifactStore(pipeline).load("design.md").status == "approved"


def test_rewind_downgrades_target_and_downstream(pipeline: Settings) -> None:
    result = apply_rewind(pipeline, "S3", by="tester", reason="选型推翻")
    assert result["changed"] is True
    assert sorted(result["downgraded"]) == ["design.md", "tasks.md"]

    state = StateStore(pipeline.state_path).load()
    assert state.stage == "S3"
    assert state.needs_human is False
    assert state.gates["design"].status == "pending"
    for name in ("design.md", "tasks.md"):
        assert state.artifact_status(name) == "draft"
        assert state.approval_by(name) == ""
    # 上游产物不受影响
    assert state.artifact_status("prd.md") == "draft"
    assert ArtifactStore(pipeline).load("exploration.md").status == "draft"
    assert "回退" in result["summary"]


def test_rewind_to_s1_keeps_artifacts_on_disk(pipeline: Settings) -> None:
    apply_rewind(pipeline, "S1", by="tester")
    store = ArtifactStore(pipeline)
    for name in ("prd.md", "exploration.md", "design.md", "tasks.md"):
        artifact = store.load_or_none(name)
        assert artifact is not None, f"{name} 不应被删除"
        assert artifact.status == "draft"


def test_rewind_forward_is_rejected(pipeline: Settings) -> None:
    with pytest.raises(IllegalTransition) as exc:
        plan_rewind(pipeline, "S5")
    assert "不能 rewind 到更靠后的" in str(exc.value)


def test_rewind_same_stage_is_noop(pipeline: Settings) -> None:
    result = apply_rewind(pipeline, "S4", by="tester")
    assert result["changed"] is False
    assert "无需回退" in result["summary"]
    assert StateStore(pipeline.state_path).load().stage == "S4"


def test_status_check_stays_consistent_after_rewind(pipeline: Settings) -> None:
    """降级不改正文，hash 应与 state 记录一致，不产生 tampered。"""
    before = ArtifactStore(pipeline).load("design.md").hash
    apply_rewind(pipeline, "S3", by="tester")
    after = ArtifactStore(pipeline).load("design.md").hash
    assert before == after
    assert StateStore(pipeline.state_path).load().artifact_hash("design.md") == after

    from specflow.engine.status import collect_status

    report = collect_status(pipeline, check=True)
    assert not [item for item in report["problems"] if "tampered" in item]


def test_rewind_appends_stage_event(pipeline: Settings) -> None:
    from specflow.observability import stage_events_path

    apply_rewind(pipeline, "S3", by="tester", reason="回归失败")
    path = stage_events_path(pipeline)
    assert path.exists()
    events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    rewind_events = [event for event in events if event.get("command") == "/rewind"]
    assert rewind_events and rewind_events[-1]["stage"] == "S3"


def test_cli_dry_run_does_not_write(pipeline: Settings) -> None:
    from specflow.cli import main

    assert main(["rewind", "S3", "--dry-run", "--json"], settings=pipeline) == 0
    assert StateStore(pipeline.state_path).load().stage == "S4"
    assert ArtifactStore(pipeline).load("design.md").status == "approved"


def test_cli_rewind_applies(pipeline: Settings) -> None:
    from specflow.cli import main

    assert main(["rewind", "/tech-design", "--reason", "选型推翻"], settings=pipeline) == 0
    state = StateStore(pipeline.state_path).load()
    assert state.stage == "S3"
    assert state.last_command == "rewind S3"
