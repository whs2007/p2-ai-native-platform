"""设计门的影响面契约：改动面 / 依赖面 / 回滚面三节 + 结构化字段。

对应 docs/04 产物规范：设计评审必须能回答"改了什么、动了谁的依赖、出事怎么退"。
缺任一面 → `status --check` 报问题、`gate approve design` 阻断。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from specflow.artifacts import schema
from specflow.artifacts.store import ArtifactStore
from specflow.config import Settings
from specflow.engine.actions import gate_action
from specflow.errors import GateBlocked

SECTIONS = ("选型对比", "模块改动", "依赖面", "回滚面", "接口变更", "风险与回滚")

APPENDIX = {
    "gate": "design",
    "options": [
        {"name": "标准库 csv", "pros": "零依赖", "cons": "手写去重"},
        {"name": "pandas", "pros": "一行读取", "cons": "重依赖"},
    ],
    "changes": [{"path": "src/visit_plan/importer.py", "change": "新增 import_plans"}],
    "dependencies": [{"name": "csv", "type": "internal", "note": "标准库够用"}],
    "rollback": {
        "strategy": "feature-flag",
        "steps": ["关闭 VISIT_PLAN_IMPORT 开关"],
        "verify": "pytest -q 全绿",
    },
    "interfaces": [{"name": "import_plans(path)", "detail": "返回 Plan 列表"}],
    "risks": [
        {"id": "RISK-01", "desc": "空行崩溃", "mitigation": "逐行 strip", "rollback": "回退上一版"},
        {"id": "RISK-02", "desc": "重复编码", "mitigation": "seen 去重", "rollback": "关闭开关"},
        {"id": "RISK-03", "desc": "日期格式", "mitigation": "fromisoformat", "rollback": "回退旧解析"},
    ],
}


def _settings(tmp_path: Path) -> Settings:
    return Settings.load(
        project_dir=tmp_path,
        overrides={"LLM_MODE": "mock", "PLATFORM_MODE": "mock", "SPECFLOW_OWNER": "tester"},
    )


def _body(sections: tuple[str, ...], appendix: dict | None = None) -> str:
    lines = ["# 技术方案", ""]
    for index, title in enumerate(sections, 1):
        lines += [f"## {index} {title}", "", f"{title} 内容。", ""]
    lines += [
        "## 附录：结构化数据",
        "",
        "```json",
        json.dumps(APPENDIX if appendix is None else appendix, ensure_ascii=False, indent=2),
        "```",
        "",
    ]
    return "\n".join(lines)


def _save(tmp_path: Path, body: str, *, status: str = "draft"):
    store = ArtifactStore(_settings(tmp_path))
    return store.save(
        "design.md",
        body,
        meta={"gate": "design", "summary": "标准库导入，开关回滚"},
        status=status,
        stage="S3",
        owner="tester",
    )


def test_complete_impact_surface_passes(tmp_path: Path) -> None:
    assert schema.validate(_save(tmp_path, _body(SECTIONS))) == []


@pytest.mark.parametrize("missing", ["依赖面", "回滚面", "模块改动"])
def test_missing_impact_section_is_reported(tmp_path: Path, missing: str) -> None:
    sections = tuple(item for item in SECTIONS if item != missing)
    issues = schema.validate(_save(tmp_path, _body(sections)))
    assert any("缺少必备章节" in item and missing in item for item in issues)


def test_dependency_entry_without_note_is_reported(tmp_path: Path) -> None:
    appendix = json.loads(json.dumps(APPENDIX))
    appendix["dependencies"] = [{"name": "requests", "type": "third-party", "note": ""}]
    issues = schema.validate(_save(tmp_path, _body(SECTIONS, appendix)))
    assert any("依赖面第 1 条缺少取舍理由" in item for item in issues)


def test_rollback_strategy_none_is_rejected(tmp_path: Path) -> None:
    appendix = json.loads(json.dumps(APPENDIX))
    appendix["rollback"]["strategy"] = "none"
    issues = schema.validate(_save(tmp_path, _body(SECTIONS, appendix)))
    assert any("strategy=none" in item for item in issues)


def test_rollback_without_steps_is_rejected(tmp_path: Path) -> None:
    appendix = json.loads(json.dumps(APPENDIX))
    appendix["rollback"]["steps"] = []
    issues = schema.validate(_save(tmp_path, _body(SECTIONS, appendix)))
    assert any("回滚面缺少可执行步骤" in item for item in issues)


def test_empty_dependencies_allowed_but_field_required(tmp_path: Path) -> None:
    appendix = json.loads(json.dumps(APPENDIX))
    appendix["dependencies"] = []
    assert schema.validate(_save(tmp_path, _body(SECTIONS, appendix))) == []

    appendix.pop("dependencies")
    issues = schema.validate(_save(tmp_path, _body(SECTIONS, appendix)))
    assert any("dependencies" in item for item in issues)


def test_gate_approve_blocked_without_rollback_surface(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _save(tmp_path, _body(tuple(item for item in SECTIONS if item != "回滚面")))
    with pytest.raises(GateBlocked) as excinfo:
        gate_action(settings, action="approve", name="design", by="reviewer")
    assert any("回滚面" in item for item in excinfo.value.missing)


def test_mock_design_payload_matches_contract() -> None:
    """mock 数据必须与真实契约一致，否则"离线可跑"会掩盖契约缺失。"""
    from specflow.llm.mock_data import _DESIGN

    assert _DESIGN["dependencies"], "mock 设计应给出依赖面"
    assert _DESIGN["rollback"]["steps"], "mock 设计应给出回滚步骤"
    assert _DESIGN["rollback"]["strategy"] != "none"
    assert _DESIGN["rollback"]["verify"]
