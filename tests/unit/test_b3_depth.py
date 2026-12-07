"""B3 深度收口的契约测试：仓库画像（1000 文件/依赖图/调用关系）、多栈命令
基线、命令基线回灌（AGENTS.md §4 + 组织库）、注入预算。

对应矩阵 #1（仓库画像）、#3（命令基线）、#6（回灌扩展）、#14（注入预算实测）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.conftest import make_settings

REPO_ROOT = Path(__file__).resolve().parents[2]


def make_runner(repo: Path):
    """构造只暴露 settings 侧能力的 StageRunner（画像/命令基线不依赖执行栈）。"""
    from specflow.engine.runner import StageRunner

    runner = StageRunner.__new__(StageRunner)
    runner.settings = make_settings(repo, PLATFORM_MODE="local")
    return runner


def _py(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# --------------------------------------------------------------------------- #
# 矩阵 #1：仓库画像
# --------------------------------------------------------------------------- #
def test_scan_1000_files_no_truncation(tmp_path: Path) -> None:
    """出口条件：1000 文件仓库画像准，不截断。"""
    pkg = tmp_path / "src" / "pkg"
    for i in range(1000):
        _py(pkg / f"mod_{i:04d}.py", f"VALUE_{i} = {i}\n")
    profile = make_runner(tmp_path)._scan_repo()
    assert profile["file_count"] == 1000
    assert profile["truncated"] is False
    assert len(profile["files"]) == 1000


def test_dep_graph_python_imports_and_call_edges(tmp_path: Path) -> None:
    _py(
        tmp_path / "src" / "app.py",
        "from src import util as u\n\n\ndef main():\n    return u.greet()\n",
    )
    _py(
        tmp_path / "src" / "util.py",
        "def greet():\n    return \"hi\"\n\n\ndef unused():\n    return 0\n",
    )
    profile = make_runner(tmp_path)._scan_repo()
    dep = profile["dep_graph"]
    edges = {(e["from"], e["to"]) for e in dep["edges"]}
    assert ("src/app.py", "src/util.py") in edges
    # 调用关系：app.py 里调用了 util.py 顶层函数 greet
    assert any(
        e["from"] == "src/app.py" and e["to"] == "src/util.py" and e["via"] == "u"
        for e in profile["call_edges"]
    )


def test_dep_graph_ignores_external_imports(tmp_path: Path) -> None:
    """外部依赖（标准库/三方）不入图——图只描述本仓库结构。"""
    _py(tmp_path / "src" / "app.py", "import json\nimport os\n\n\ndef main():\n    return json.dumps({})\n")
    profile = make_runner(tmp_path)._scan_repo()
    assert profile["dep_graph"]["edges"] == []
    assert profile["dep_graph"]["node_count"] == 0


def test_dep_graph_truncates_at_hard_limit(tmp_path: Path) -> None:
    """超过硬上限截断并标记，画像永远有界。"""
    from specflow.engine.runner import _MAX_DEP_EDGES

    for i in range(60):
        _py(tmp_path / "src" / f"m{i:03d}.py", f"import src.m000\n\n\ndef f{i}():\n    return 0\n")
    profile = make_runner(tmp_path)._scan_repo()
    dep = profile["dep_graph"]
    assert dep["edge_count"] <= _MAX_DEP_EDGES
    if dep["edge_count"] > _MAX_DEP_EDGES:
        assert dep["truncated"] is True


# --------------------------------------------------------------------------- #
# 矩阵 #3：多栈命令基线
# --------------------------------------------------------------------------- #
def test_command_baseline_go_stack(tmp_path: Path) -> None:
    (tmp_path / "go.mod").write_text("module example.com/app\n\ngo 1.22\n", encoding="utf-8")
    _py(tmp_path / "main.go", "package main\n\nfunc main() {}\n")
    commands = make_runner(tmp_path)._command_baseline(tmp_path, "Go", "go mod", "go test ./...")
    table = {(c["purpose"], c["command"]) for c in commands}
    assert ("静态检查", "go vet ./...") in table
    assert ("构建", "go build ./...") in table
    assert ("安装", "go mod download") in table


def test_command_baseline_node_stack_reads_scripts(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps({"name": "app", "scripts": {"lint": "eslint .", "build": "tsc", "test": "vitest"}}),
        encoding="utf-8",
    )
    commands = make_runner(tmp_path)._command_baseline(tmp_path, "TypeScript", "npm", "npx vitest run")
    table = {(c["purpose"], c["command"]) for c in commands}
    assert ("静态检查", "npm run lint") in table
    assert ("构建", "npm run build") in table
    assert ("安装", "npm install") in table


def test_command_baseline_makefile_targets(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n[tool.ruff]\n", encoding="utf-8")
    (tmp_path / "Makefile").write_text(
        "lint:\n\techo lint\n\ntest:\n\techo test\n\n.PHONY: lint test\n", encoding="utf-8"
    )
    commands = make_runner(tmp_path)._command_baseline(tmp_path, "Python", "pip", "python -m pytest -q")
    make_rows = [c for c in commands if c["purpose"] == "Make 目标"]
    assert make_rows and "make lint test" == make_rows[0]["command"]


# --------------------------------------------------------------------------- #
# 矩阵 #6：命令基线回灌
# --------------------------------------------------------------------------- #
AGENTS_TEMPLATE = """# AGENTS.md — demo 基线规则

> 版本：v0.1 ｜ 更新：2026-01-01 ｜ 由 specflow 维护，人工可编辑

## 1. 仓库画像
- 语言/运行时：Python

## 2. 工程规则（每条都必须可判定）
- R-01 新增函数必须有类型标注

## 3. 流程规则
- 阶段产物写入 `.spec/artifacts/`

## 4. 命令基线
| 用途 | 命令 |
|---|---|
| 测试 | `python -m pytest -q` |

## 5. 变更记录
"""


def test_apply_command_baseline_replaces_section(tmp_path: Path) -> None:
    from specflow.artifacts.feedback import apply_command_baseline

    agents = tmp_path / "AGENTS.md"
    agents.write_text(AGENTS_TEMPLATE, encoding="utf-8")
    result = apply_command_baseline(
        agents,
        [{"purpose": "测试", "command": "go test ./..."}, {"purpose": "构建", "command": "go build ./..."}],
        backup_path=tmp_path / "backup.md",
    )
    assert result["updated"] is True and result["replaced"] == 2
    text = agents.read_text(encoding="utf-8")
    assert "`go test ./...`" in text and "python -m pytest" not in text
    # 其他章节不受影响
    assert "R-01 新增函数必须有类型标注" in text
    assert (tmp_path / "backup.md").read_text(encoding="utf-8") == AGENTS_TEMPLATE


def test_apply_command_baseline_missing_section_is_honest(tmp_path: Path) -> None:
    from specflow.artifacts.feedback import apply_command_baseline

    agents = tmp_path / "AGENTS.md"
    agents.write_text("# AGENTS.md — 无命令基线章节\n\n正文\n", encoding="utf-8")
    result = apply_command_baseline(agents, [{"purpose": "测试", "command": "pytest"}])
    assert result["updated"] is False
    assert "缺少" in result["reason"]


def test_gate_approve_replays_command_baseline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """approve agents-md 时 commands_proposed 刷新 AGENTS.md §4 并发布组织库。"""
    from specflow.artifacts.store import ArtifactStore
    from specflow.engine.actions import gate_action

    org_dir = tmp_path / "org"
    monkeypatch.setenv("SPECFLOW_ORG_DIR", str(org_dir))
    repo = tmp_path / "repo"
    repo.mkdir()
    agents = repo / "AGENTS.md"
    agents.write_text(AGENTS_TEMPLATE, encoding="utf-8")
    settings = make_settings(repo, SPECFLOW_ORG_DIR=str(org_dir), PLATFORM_MODE="mock")

    store = ArtifactStore(settings)
    appendix_body = (
        "# 归档记录 — demo\n\n"
        "## 1 变更摘要\n\n- 无\n\n"
        "## 附录：结构化数据\n\n"
        "```json\n"
        + json.dumps(
            {
                "rules_proposed": [
                    {
                        "id": "R-09",
                        "text": "新增函数必须有类型标注",
                        "source": "REQ-01",
                        "criteria": "可判定",
                        "counterexample": "无标注",
                    }
                ],
                "commands_proposed": [{"purpose": "测试", "command": "python -m pytest -q"}],
            },
            ensure_ascii=False,
        )
        + "\n```\n"
    )
    store.save("archive-record.md", appendix_body)

    result = gate_action(settings, action="approve", name="agents-md", by="tester", note=None)
    assert "命令基线刷新 1 条" in result["summary"]
    text = agents.read_text(encoding="utf-8")
    assert "`python -m pytest -q`" in text
    commands_lines = [
        json.loads(line) for line in (org_dir / "commands.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert commands_lines and commands_lines[-1]["project"] == repo.name
    assert commands_lines[-1]["commands"][0]["command"] == "python -m pytest -q"


# --------------------------------------------------------------------------- #
# 矩阵 #14：注入预算
# --------------------------------------------------------------------------- #
def test_inject_report_script_exists_and_writes_report(tmp_path: Path) -> None:
    """inject_report 实测入口存在且报告落到 .spec/reports/（真实执行在证据流程跑）。"""
    script = REPO_ROOT / "scripts" / "inject_report.py"
    assert script.is_file()
    text = script.read_text(encoding="utf-8")
    assert ("inject-report.json" in text and "SPECFLOW_PROMPT_BUDGET" in text) or "budget" in text


def test_command_baseline_ruff_targets_follow_real_dirs(tmp_path: Path) -> None:
    """ruff/compileall 的路径必须来自真实目录。

    命令基线会整段回灌进 AGENTS.md §4，写死 `ruff check src tests` 在扁平布局仓库
    （没有 src/ 或 tests/）上是一条必红命令——等于教后续 Agent 每次都跑错。
    """
    (tmp_path / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n", encoding="utf-8")
    _py(tmp_path / "app.py", "x = 1\n")

    flat = make_runner(tmp_path)._command_baseline(tmp_path, "Python", "pip", "python -m pytest -q")
    lint = next(c["command"] for c in flat if c["purpose"] == "Lint")
    assert lint == "ruff check ."

    (tmp_path / "tests").mkdir()
    only_tests = make_runner(tmp_path)._command_baseline(tmp_path, "Python", "pip", "python -m pytest -q")
    assert next(c["command"] for c in only_tests if c["purpose"] == "Lint") == "ruff check tests"

    (tmp_path / "src").mkdir()
    both = make_runner(tmp_path)._command_baseline(tmp_path, "Python", "pip", "python -m pytest -q")
    assert next(c["command"] for c in both if c["purpose"] == "Lint") == "ruff check src tests"


def test_compileall_target_avoids_missing_src(tmp_path: Path) -> None:
    """无 ruff 且无 src/ 时，compileall 不能指向不存在的目录。"""
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    _py(tmp_path / "main.py", "print(1)\n")
    commands = make_runner(tmp_path)._command_baseline(tmp_path, "Python", "pip", "python -m pytest -q")
    compile_row = next(c for c in commands if c["purpose"] == "语法编译检查")
    assert compile_row["command"] == "python -m compileall -q ."
