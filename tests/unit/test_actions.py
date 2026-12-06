"""人工门控动作 gate_action / _agents_md_action 的直接单测（docs/07 §5.4）。

产物正文与附录沿用 test_gate.py 的有效样例（design.md 通过 schema 校验）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from specflow.artifacts.store import ArtifactStore
from specflow.config import Settings
from specflow.engine.actions import gate_action
from specflow.engine.state import StateStore
from specflow.errors import GateBlocked, UsageError

DESIGN_APPENDIX = {
    "gate": "design",
    "options": [
        {"name": "标准库 csv", "pros": "零依赖", "cons": "手写去重"},
        {"name": "pandas", "pros": "一行读取", "cons": "重依赖"},
    ],
    "changes": [{"path": "src/visit_plan/importer.py", "change": "新增 import_plans"}],
    "dependencies": [{"name": "csv", "type": "internal", "note": "标准库，够用"}],
    "rollback": {
        "strategy": "feature-flag",
        "steps": ["关闭导入开关", "回退 importer 引用"],
        "verify": "pytest -q 全绿",
    },
    "interfaces": [{"name": "import_plans(path)", "detail": "返回 Plan 列表"}],
    "risks": [
        {"id": "RISK-01", "desc": "空行崩溃", "mitigation": "逐行 strip", "rollback": "回退上一版"},
        {"id": "RISK-02", "desc": "重复编码", "mitigation": "seen 去重", "rollback": "关闭导入开关"},
        {"id": "RISK-03", "desc": "日期格式", "mitigation": "fromisoformat", "rollback": "回退旧解析"},
    ],
}


def make_settings(tmp_path: Path) -> Settings:
    return Settings.load(
        project_dir=tmp_path,
        overrides={"LLM_MODE": "mock", "PLATFORM_MODE": "mock", "SPECFLOW_OWNER": "tester"},
    )


def _design_body(
    sections: tuple[str, ...] = ("选型对比", "模块改动", "依赖面", "回滚面", "接口变更", "风险与回滚"),
) -> str:
    lines: list[str] = ["# 设计方案", ""]
    for index, title in enumerate(sections, 1):
        lines += [f"## {index} {title}", "", f"{title} 内容。", ""]
    lines += [
        "## 附录：结构化数据",
        "",
        "```json",
        json.dumps(DESIGN_APPENDIX, ensure_ascii=False, indent=2),
        "```",
        "",
    ]
    return "\n".join(lines)


def save_design(settings: Settings, *, status: str = "draft", body: str | None = None):
    store = ArtifactStore(settings)
    return store.save(
        "design.md",
        body or _design_body(),
        meta={"gate": "design", "summary": "用事件流替代轮询，回滚靠开关"},
        status=status,
        stage="S3",
        owner="tester",
    )


AGENTS_BASELINE = """# AGENTS.md
版本：v0.1

## 1. 项目概述
演示项目。

## 2. 工程规则
- R-01 全部源码使用 UTF-8 编码

## 3. 工作流
略。

## 5. 变更记录
"""


# ---------------------------------------------------------------------- #
# 用法错误与缺失产物
# ---------------------------------------------------------------------- #
def test_unknown_action_raises_usage_error(tmp_path: Path) -> None:
    with pytest.raises(UsageError, match="未知门控动作"):
        gate_action(make_settings(tmp_path), action="merge", name="design", by="reviewer")


def test_approve_missing_artifact_raises_gate_blocked(tmp_path: Path) -> None:
    with pytest.raises(GateBlocked) as excinfo:
        gate_action(make_settings(tmp_path), action="approve", name="design", by="reviewer")
    assert "产物不存在：design.md" in excinfo.value.message
    assert "先运行对应阶段命令" in (excinfo.value.howto or "")


def test_agents_md_supersede_unsupported(tmp_path: Path) -> None:
    with pytest.raises(UsageError, match="只支持 approve / reject"):
        gate_action(make_settings(tmp_path), action="supersede", name="agents-md", by="reviewer")


# ---------------------------------------------------------------------- #
# approve：主路径 + 校验失败 + tampered
# ---------------------------------------------------------------------- #
def test_approve_records_status_hash_and_gate(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    artifact = save_design(settings)
    result = gate_action(settings, action="approve", name="design", by="reviewer", note="选型可接受")

    assert "design.md" in result["summary"] and "已批准" in result["summary"]
    assert "选型可接受" in result["summary"]

    approved = ArtifactStore(settings).load("design.md")
    assert approved.status == "approved"
    assert approved.meta["approved_by"] == "reviewer"
    assert approved.hash == artifact.hash  # 批准不改正文

    state = StateStore(settings.state_path).load()
    assert state.gates["design"].status == "approved"
    assert state.gates["design"].by == "reviewer"
    assert state.artifacts["design.md"]["approved_by"] == "reviewer"
    assert state.artifacts["design.md"]["hash"] == artifact.hash


def test_approve_rejects_schema_incomplete_design(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    save_design(settings, body=_design_body(("选型对比", "模块改动", "风险与回滚")))
    with pytest.raises(GateBlocked) as excinfo:
        gate_action(settings, action="approve", name="design", by="reviewer")
    assert "未通过产物校验" in excinfo.value.message
    assert any("接口变更" in item for item in excinfo.value.missing)


def test_approve_rejects_tampered_body(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    artifact = save_design(settings)
    state_store = StateStore(settings.state_path)
    state = state_store.load()
    state.record_artifact("design.md", artifact.version, artifact.hash, artifact.status, "S3")
    state_store.save(state)

    # 正文被人手工改写后 hash 与 state.json 不一致
    ArtifactStore(settings).save(
        "design.md", artifact.body + "\n\n> 手工追加：顺手优化\n", status="draft", stage="S3"
    )
    with pytest.raises(GateBlocked) as excinfo:
        gate_action(settings, action="approve", name="design", by="reviewer")
    assert "tampered" in excinfo.value.message


# ---------------------------------------------------------------------- #
# reject / revise / supersede
# ---------------------------------------------------------------------- #
def test_reject_resets_to_draft_and_records_note(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    save_design(settings, status="approved")
    result = gate_action(settings, action="reject", name="design", by="reviewer", note="缺压测数据")

    assert "已打回 draft" in result["summary"] and "缺压测数据" in result["summary"]
    assert ArtifactStore(settings).load("design.md").status == "draft"
    state = StateStore(settings.state_path).load()
    assert state.gates["design"].status == "rejected"
    assert state.gates["design"].note == "缺压测数据"


def test_revise_creates_new_draft_version(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    artifact = save_design(settings, status="approved")
    result = gate_action(settings, action="revise", name="design", by="reviewer")

    assert "新版本" in result["summary"] and "重新 gate approve" in result["summary"]
    revised = ArtifactStore(settings).load("design.md")
    assert revised.status == "draft"
    assert revised.version == artifact.version + 1
    assert revised.meta["approved_by"] == ""
    state = StateStore(settings.state_path).load()
    assert state.gates["design"].status == "pending"


def test_supersede_marks_artifact_and_gate(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    save_design(settings)
    result = gate_action(settings, action="supersede", name="design", by="reviewer")

    assert "superseded" in result["summary"]
    assert ArtifactStore(settings).load("design.md").status == "superseded"
    state = StateStore(settings.state_path).load()
    assert state.gates["design"].status == "superseded"


# ---------------------------------------------------------------------- #
# agents-md：拒绝 / 回灌 / 缺前置物
# ---------------------------------------------------------------------- #
def test_agents_md_reject_records_gate_without_touching_files(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    result = gate_action(settings, action="reject", name="agents-md", by="reviewer", note="暂不回灌")
    assert "已拒绝" in result["summary"]
    state = StateStore(settings.state_path).load()
    assert state.gates["agents-md"].status == "rejected"


def test_agents_md_approve_without_archive_record_raises(tmp_path: Path) -> None:
    with pytest.raises(GateBlocked, match="archive-record"):
        gate_action(make_settings(tmp_path), action="approve", name="agents-md", by="reviewer")


def test_agents_md_approve_without_agents_md_raises(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    store = ArtifactStore(settings)
    body = _design_body(("执行摘要", "候选规则"))  # 内容不重要，appendix 即可
    appendix = {"rules_proposed": [{"id": "R-02", "text": "新增规则：提交前跑 ruff"}]}
    store.save(
        "archive-record.md",
        body + "\n## 附录：结构化数据\n\n```json\n" + json.dumps(appendix, ensure_ascii=False) + "\n```\n",
        meta={"summary": "archive"},
        stage="S7",
    )
    with pytest.raises(GateBlocked, match=r"AGENTS\.md 不存在"):
        gate_action(settings, action="approve", name="agents-md", by="reviewer")


def test_agents_md_approve_applies_rules_and_backs_up(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    agents_path = settings.project_dir / "AGENTS.md"
    agents_path.write_text(AGENTS_BASELINE, encoding="utf-8")

    appendix = {"rules_proposed": [{"text": "统一使用 ruff 做格式检查", "criteria": "ruff check 通过"}]}
    store = ArtifactStore(settings)
    store.save(
        "archive-record.md",
        "# 归档记录\n\n## 附录：结构化数据\n\n```json\n"
        + json.dumps(appendix, ensure_ascii=False)
        + "\n```\n",
        meta={"summary": "archive"},
        stage="S7",
    )

    result = gate_action(settings, action="approve", name="agents-md", by="reviewer", note="规则可接受")
    assert "回灌完成" in result["summary"]
    assert "R-02" in result["summary"]  # R-01 已占用，自动分配 R-02
    assert "组织库未启用" in result["summary"]

    updated = agents_path.read_text(encoding="utf-8")
    assert "- R-02 统一使用 ruff 做格式检查" in updated
    assert "版本：v0.2" in updated  # v0.1 → v0.2
    assert "## 5. 变更记录" in updated

    backup = settings.backup_dir / "AGENTS.v0.1.md"
    assert backup.is_file()
    assert "R-02" not in backup.read_text(encoding="utf-8")  # 备份是旧版本

    state = StateStore(settings.state_path).load()
    assert state.gates["agents-md"].status == "approved"
    assert state.gates["agents-md"].by == "reviewer"
