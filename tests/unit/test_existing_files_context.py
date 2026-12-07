"""既有文件上下文（existing_files）契约测试。

背景（live 实测红过一次）：`/add` 改写既有桩函数时，模型只看得到一句任务描述，
于是 Test Writer 写 `import_plans(List[List[str]])`、Executor 写 `import_plans(str)`，
两条契约对不上，5 条用例三轮全红。修法是把任务 files[] 里已存在的文件内容喂进上下文，
并在两个角色的提示词里要求沿用既有签名。
"""

from __future__ import annotations

from pathlib import Path

from specflow.agents.base import AgentContext, index_existing_files
from specflow.agents.executor import Executor
from specflow.agents.test_writer import TestWriter
from specflow.llm.mock import MockLLM

TASK = {
    "id": "T1",
    "title": "实现 import_plans",
    "files": ["src/visit_plan/importer.py", "tests/test_importer.py"],
}

STUB = '''def import_plans(path: Path) -> list[Plan]:
    """读取 UTF-8 CSV 并返回去重后的拜访计划列表。"""
    raise NotImplementedError
'''


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_existing_files_carries_stub_signature(tmp_path: Path) -> None:
    _write(tmp_path, "src/visit_plan/importer.py", STUB)
    entries = index_existing_files(tmp_path, TASK)
    assert [item["path"] for item in entries] == ["src/visit_plan/importer.py"]
    assert "def import_plans(path: Path) -> list[Plan]" in entries[0]["content"]
    assert entries[0]["truncated"] == "false"


def test_existing_files_skips_missing_and_orders_by_path(tmp_path: Path) -> None:
    _write(tmp_path, "tests/test_importer.py", "def test_x(): pass\n")
    # importer.py 不存在：只给测试文件的既有内容，不编造空条目
    entries = index_existing_files(tmp_path, TASK)
    assert [item["path"] for item in entries] == ["tests/test_importer.py"]


def test_existing_files_truncates_long_files(tmp_path: Path) -> None:
    _write(tmp_path, "src/visit_plan/importer.py", "\n".join(f"line{i} = {i}" for i in range(400)))
    entry = index_existing_files(tmp_path, TASK)[0]
    assert entry["truncated"] == "true"
    assert entry["content"].count("\n") <= 120


def test_existing_files_caps_char_budget(tmp_path: Path) -> None:
    _write(tmp_path, "src/visit_plan/importer.py", "x = '" + "a" * 20_000 + "'\n")
    entry = index_existing_files(tmp_path, TASK)[0]
    assert entry["truncated"] == "true"
    assert len(entry["content"]) <= 6000


def test_context_payload_includes_existing_files(tmp_path: Path) -> None:
    _write(tmp_path, "src/visit_plan/importer.py", STUB)
    ctx = AgentContext(
        project_dir=tmp_path,
        task=TASK,
        tasks=[TASK],
        design_brief="",
        domain_rules="",
        repo_brief="",
        existing_files=index_existing_files(tmp_path, TASK),
    )
    for agent in (TestWriter(MockLLM()), Executor(MockLLM())):
        payload = agent.build_messages(ctx)[1]["content"]
        assert "existing_files" in payload
        assert "import_plans(path: Path) -> list[Plan]" in payload


def test_agent_prompts_require_existing_signature() -> None:
    """提示词必须明确要求沿用既有签名，否则上下文给了也白给。"""
    for agent in (TestWriter(MockLLM()), Executor(MockLLM())):
        system = agent.build_messages(
            AgentContext(
                project_dir=Path("."),
                task=TASK,
                tasks=[TASK],
                design_brief="",
                domain_rules="",
                repo_brief="",
            )
        )[0]["content"]
        assert "existing_files" in system
        assert "签名" in system
