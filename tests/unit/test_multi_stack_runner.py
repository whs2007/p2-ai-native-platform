"""多栈 TestRunner 契约测试：识别、命令生成、unsupported 明确拒绝。"""

from __future__ import annotations

from pathlib import Path

import pytest

from specflow.execution import TestRunner


def _touch(root: Path, name: str, content: str = "") -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def test_detect_go(tmp_path: Path) -> None:
    _touch(tmp_path, "go.mod", "module example.com/demo\n\ngo 1.21\n")
    _touch(tmp_path, "main.go", "package main\n")
    stack = TestRunner().detect(tmp_path)
    assert stack.name == "go"
    assert stack.test_command == ["go", "test", "./..."]
    assert stack.evidence == "go.mod"


def test_detect_node(tmp_path: Path) -> None:
    _touch(tmp_path, "package.json", '{"scripts":{"test":"jest"}}')
    _touch(tmp_path, "src/index.ts", "export const x = 1;\n")
    stack = TestRunner().detect(tmp_path)
    assert stack.name == "node"
    assert stack.test_command == ["npm", "test"]
    assert stack.lint_command == ["npm", "run", "lint"]


def test_detect_python(tmp_path: Path) -> None:
    _touch(tmp_path, "pyproject.toml", "[project]\nname='demo'\n")
    _touch(tmp_path, "tests/test_x.py", "def test_x(): pass\n")
    stack = TestRunner().detect(tmp_path)
    assert stack.name == "python"
    assert "pytest" in stack.test_command


def test_go_priority_over_node(tmp_path: Path) -> None:
    _touch(tmp_path, "go.mod", "module example.com/demo\n")
    _touch(tmp_path, "package.json", "{}")
    assert TestRunner().detect(tmp_path).name == "go"


def test_unknown_stack_is_unsupported(tmp_path: Path) -> None:
    outcome = TestRunner().run(tmp_path)
    assert outcome.stack == "unknown"
    assert outcome.passed is False
    assert "unsupported" in outcome.detail


def test_detect_by_suffix_vote(tmp_path: Path) -> None:
    for i in range(3):
        _touch(tmp_path, f"src/a{i}.go", "package main\n")
    stack = TestRunner().detect(tmp_path)
    assert stack.name == "go"
    assert stack.evidence == "source suffix"


def test_run_go_stack_generates_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Go 栈用 fake gateway 验证命令形状，不依赖本机装 go。"""
    from specflow.execution import ExecutionGateway, ExecutionPolicy, ExecutionRequest, ExecutionResult

    _touch(tmp_path, "go.mod", "module example.com/demo\n")

    class FakeGateway(ExecutionGateway):
        def __init__(self) -> None:
            super().__init__(ExecutionPolicy())
            self.seen: list[list[str]] = []

        def run(self, request: ExecutionRequest) -> ExecutionResult:
            self.seen.append(list(request.command))
            return ExecutionResult(
                command=list(request.command),
                returncode=0,
                stdout="ok  example.com/demo  0.01s",
                stderr="",
            )

    fake = FakeGateway()
    outcome = TestRunner(gateway=fake).run(tmp_path, description="go fixture")
    assert outcome.passed is True
    assert outcome.stack == "go"
    assert fake.seen == [["go", "test", "./..."]]


def test_as_dict_shape(tmp_path: Path) -> None:
    from specflow.execution import ExecutionGateway, ExecutionPolicy, ExecutionRequest, ExecutionResult

    _touch(tmp_path, "package.json", "{}")

    class FakeGateway(ExecutionGateway):
        def __init__(self) -> None:
            super().__init__(ExecutionPolicy())

        def run(self, request: ExecutionRequest) -> ExecutionResult:
            return ExecutionResult(command=list(request.command), returncode=0, stdout="ok", stderr="")

    outcome = TestRunner(gateway=FakeGateway()).run(tmp_path)
    data = TestRunner().as_dict(outcome)
    assert set(data) == {"stack", "status", "detail", "output", "returncode", "container"}
    assert data["status"] == "passed"


@pytest.mark.parametrize(
    ("fixture", "expected"),
    (("go-s5", "go"), ("node-s5", "node"), ("python-s5", "python"), ("go-service", "go")),
)
def test_s5_fixtures_detect_expected_stack(fixture: str, expected: str) -> None:
    """S5 夹具的栈识别必须与目录名一致。

    为什么单独钉一条：live 实测和 e2e 都以这些夹具为前提。若某个夹具不小心
    混进了别的栈的清单（例如 python-s5 里落一个 go.mod），S5 会「跑通了但跑的
    是另一套命令」——结果看起来成功，实际测的不是目标栈。
    """
    root = Path(__file__).resolve().parents[2] / "fixtures" / fixture
    assert root.is_dir(), f"夹具不存在：{root}"
    assert TestRunner().detect(root).name == expected
