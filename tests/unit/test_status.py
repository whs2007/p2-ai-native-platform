"""`specflow status`：collect_status / render_status 的直接单测（docs/07 §5.10）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from specflow.artifacts.store import ArtifactStore
from specflow.config import Settings
from specflow.engine.state import StateStore
from specflow.engine.status import collect_status, render_status
from specflow.errors import SpecflowError

PRD_APPENDIX = {
    "requirements": [
        {
            "id": "REQ-01",
            "title": "CSV 导入",
            "desc": "提供 import_plans。",
            "acceptance": ["合法 CSV 返回 Plan 列表"],
        }
    ]
}


def make_settings(tmp_path: Path) -> Settings:
    return Settings.load(
        project_dir=tmp_path,
        overrides={"LLM_MODE": "mock", "PLATFORM_MODE": "mock", "SPECFLOW_OWNER": "tester"},
    )


def _prd_body() -> str:
    return (
        "# PRD\n\n## 1 背景\n\n背景内容。\n\n## 2 需求条目\n\n需求内容。\n\n"
        "## 3 验收标准\n\n验收内容。\n\n## 4 范围外\n\n范围外内容。\n\n"
        "## 附录：结构化数据\n\n```json\n"
        + json.dumps(PRD_APPENDIX, ensure_ascii=False, indent=2)
        + "\n```\n"
    )


def save_prd(settings: Settings, *, status: str = "draft") -> object:
    return ArtifactStore(settings).save(
        "prd.md",
        _prd_body(),
        meta={"summary": "拜访计划批量导入"},
        status=status,
        stage="S1",
        owner="tester",
    )


# ---------------------------------------------------------------------- #
# 主路径：全新项目 → 阶段缺失问题 + 行结构
# ---------------------------------------------------------------------- #
def test_collect_status_fresh_project_reports_missing_outputs(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    report = collect_status(settings)

    assert report["ok"] is False
    assert report["stage"] == "S0A"
    assert report["checked"] is False
    assert len(report["stages"]) == 9
    assert "AGENTS.md 缺失（S0A 应产出）" in report["problems"]
    assert "repo-profile.md 缺失（S0A 应产出）" in report["problems"]

    first = report["stages"][0]
    assert first["command"] == "/project-init"
    assert first["current"] is True and first["reached"] is True
    assert any(item["name"] == "AGENTS.md" and not item["exists"] for item in first["produced"])

    later = report["stages"][6]  # /qa-validate
    assert later["current"] is False and later["reached"] is False
    assert later["gate"] is None
    assert report["gates"] == {}


# ---------------------------------------------------------------------- #
# 主路径：登记产物与人门后，行与 gates 汇总反映状态
# ---------------------------------------------------------------------- #
def test_collect_status_reflects_artifacts_and_gates(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    artifact = save_prd(settings)
    state_store = StateStore(settings.state_path)
    state = state_store.load()
    state.advance("S4")
    state.record_artifact("prd.md", artifact.version, artifact.hash, artifact.status, "S1")
    state.record_gate("design", "approved", by="reviewer", note="选型可接受")
    state_store.save(state)

    report = collect_status(settings)
    assert report["gates"]["design"] == {
        "status": "approved",
        "by": "reviewer",
        "note": "选型可接受",
    }
    prd_rows = [item for row in report["stages"] for item in row["produced"] if item["name"] == "prd.md"]
    assert prd_rows and prd_rows[0]["exists"] is True and prd_rows[0]["status"] == "draft"

    plan_task = next(row for row in report["stages"] if row["command"] == "/plan-task")
    assert plan_task["gate"] is not None
    assert plan_task["gate"]["name"] == "design" and plan_task["gate"]["status"] == "approved"

    produced_names = [item["name"] for row in report["stages"] for item in row["produced"]]
    assert produced_names.count("AGENTS.md") == 1


# ---------------------------------------------------------------------- #
# check=True：approved 产物 hash 篡改
# ---------------------------------------------------------------------- #
def test_collect_status_check_flags_tampered_approved_artifact(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    artifact = save_prd(settings, status="approved")
    state_store = StateStore(settings.state_path)
    state = state_store.load()
    state.advance("S2")
    state.record_artifact("prd.md", artifact.version, artifact.hash, "approved", "S1")
    state_store.save(state)

    # 手工改写正文并保持 approved 状态
    ArtifactStore(settings).save(
        "prd.md", artifact.body + "\n\n手工追加一行\n", status="approved", stage="S1"
    )

    plain = collect_status(settings)
    assert not any("tampered" in item for item in plain["problems"])

    checked = collect_status(settings, check=True)
    assert any("prd.md" in item and "tampered" in item for item in checked["problems"])
    assert checked["ok"] is False
    assert checked["checked"] is True


# ---------------------------------------------------------------------- #
# superseded 产物在已到达阶段 → 问题项
# ---------------------------------------------------------------------- #
def test_collect_status_flags_superseded_artifact(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    save_prd(settings, status="superseded")
    state_store = StateStore(settings.state_path)
    state = state_store.load()
    state.advance("S2")
    state_store.save(state)

    report = collect_status(settings)
    assert "prd.md 已 superseded，需重新生成" in report["problems"]
    assert report["ok"] is False


# ---------------------------------------------------------------------- #
# 错误分支：load_stages 抛 SpecflowError
# ---------------------------------------------------------------------- #
def test_collect_status_handles_stage_definition_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_skills_dir: object) -> dict:
        raise SpecflowError("SKILL.md 损坏")

    monkeypatch.setattr("specflow.engine.stages.load_stages", boom)
    report = collect_status(make_settings(tmp_path))
    assert report["ok"] is False
    assert report["stage"] == "?"
    assert report["stages"] == [] and report["artifacts"] == []
    assert report["problems"] and "阶段定义加载失败" in report["problems"][0]


# ---------------------------------------------------------------------- #
# render_status：表格 / 产物明细 / 问题 / needs_human
# ---------------------------------------------------------------------- #
def test_render_status_renders_tables_and_problems(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    report = collect_status(settings)
    report["needs_human"] = True
    text = render_status(report)

    assert "specflow 阶段状态（当前 S0A" in text
    assert "| -> S0A |" in text  # 当前行
    assert "| . S6 |" in text  # 未到达行
    assert "`/project-init`" in text
    assert "AGENTS.md(缺失)" in text
    assert "产物明细：" in text and "（尚无产物）" in text
    assert "校验问题（" in text and "x " in text
    assert "注意：当前标记 needs_human" in text


def test_render_status_checked_all_ok_line(tmp_path: Path) -> None:
    report = {
        "stage": "S1",
        "owner": "tester",
        "stages": [],
        "artifacts": [
            {
                "name": "prd.md",
                "stage": "S1",
                "status": "approved",
                "version": 1,
                "summary": "拜访计划批量导入",
            }
        ],
        "problems": [],
        "checked": True,
        "needs_human": False,
    }
    text = render_status(report)
    assert "校验：全部产物字段与 hash 一致 [OK]" in text
    assert "prd.md" in text and "approved" in text
    assert "校验问题" not in text
