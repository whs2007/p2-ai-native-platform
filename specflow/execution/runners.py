"""多栈测试运行器：按仓库画像识别栈并生成测试命令。

支持 Python(pytest) / Go(go test) / Node(npm test) / 未知栈（明确 unsupported）。
识别顺序：go.mod → package.json → pyproject.toml/requirements.txt/setup.py → 源码后缀投票。
所有命令都经 ExecutionGateway 执行，不直接起子进程。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from specflow.execution.gateway import (
    ExecutionGateway,
    ExecutionRequest,
    ExecutionResult,
)

__all__ = ["TestRunOutcome", "TestRunner", "TestStack"]


@dataclass(frozen=True)
class TestStack:
    """识别出的测试栈。"""

    __test__ = False  # 类名以 Test 开头，pytest 会误收集（它不是测试类）

    name: str  # python | go | node | unknown
    test_command: list[str]
    install_command: list[str]
    lint_command: list[str]
    evidence: str  # 识别依据（文件名）


@dataclass
class TestRunOutcome:
    """一次测试执行的归一结果。"""

    stack: str
    passed: bool
    returncode: int
    detail: str
    output: str
    container: bool = False


class TestRunner:
    """按仓库画像选择测试命令，经执行网关运行。"""

    __test__ = False  # 避免 pytest 误收集（类名以 Test 开头）

    def __init__(self, gateway: ExecutionGateway | None = None) -> None:
        self.gateway = gateway or ExecutionGateway()

    # ------------------------------------------------------------------ #
    # 栈识别
    # ------------------------------------------------------------------ #
    @staticmethod
    def detect(root: Path) -> TestStack:
        root = Path(root)
        if (root / "go.mod").is_file():
            return TestStack(
                name="go",
                test_command=["go", "test", "./..."],
                install_command=["go", "mod", "download"],
                lint_command=["go", "vet", "./..."],
                evidence="go.mod",
            )
        if (root / "package.json").is_file():
            return TestStack(
                name="node",
                test_command=["npm", "test"],
                install_command=["npm", "install"],
                lint_command=["npm", "run", "lint"],
                evidence="package.json",
            )
        if any(
            (root / name).is_file()
            for name in ("pyproject.toml", "requirements.txt", "setup.py", "setup.cfg")
        ):
            return TestStack(
                name="python",
                test_command=["python", "-m", "pytest", "-q", "-o", "addopts=", "-p", "no:cacheprovider"],
                install_command=["python", "-m", "pip", "install", "-e", "."],
                lint_command=["python", "-m", "compileall", "-q", "src"],
                evidence="python manifest",
            )
        # 后缀投票兜底
        votes: dict[str, int] = {}
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            suffix = path.suffix.lower()
            if suffix == ".go":
                votes["go"] = votes.get("go", 0) + 1
            elif suffix == ".ts":
                votes["node"] = votes.get("node", 0) + 1
            elif suffix == ".py":
                votes["python"] = votes.get("python", 0) + 1
        winner = max(votes, key=lambda name: votes[name]) if votes else "unknown"
        if winner == "go":
            return TestStack(
                "go",
                ["go", "test", "./..."],
                ["go", "mod", "download"],
                ["go", "vet", "./..."],
                "source suffix",
            )
        if winner == "node":
            return TestStack(
                "node", ["npm", "test"], ["npm", "install"], ["npm", "run", "lint"], "source suffix"
            )
        if winner == "python":
            return TestStack(
                "python",
                ["python", "-m", "pytest", "-q"],
                ["python", "-m", "pip", "install", "-e", "."],
                ["python", "-m", "compileall", "-q", "src"],
                "source suffix",
            )
        return TestStack("unknown", [], [], [], "no evidence")

    # ------------------------------------------------------------------ #
    # 执行
    # ------------------------------------------------------------------ #
    def run(
        self,
        root: Path,
        *,
        timeout_s: float = 300.0,
        extra: list[str] | None = None,
        description: str = "test runner",
    ) -> TestRunOutcome:
        root = Path(root)
        stack = self.detect(root)
        if stack.name == "unknown" or not stack.test_command:
            return TestRunOutcome(
                stack="unknown",
                passed=False,
                returncode=2,
                detail="无法识别测试栈，明确 unsupported（不伪造测试通过）",
                output="",
            )
        command = [*stack.test_command, *(extra or [])]
        request = ExecutionRequest(
            command=command,
            cwd=root,
            timeout_s=timeout_s,
            description=description,
        )
        result: ExecutionResult = self.gateway.run(request)
        passed = result.returncode == 0
        return TestRunOutcome(
            stack=stack.name,
            passed=passed,
            returncode=result.returncode,
            detail=result.last_line or f"退出码 {result.returncode}",
            output=result.output[-4000:],
            container=result.container,
        )

    def as_dict(self, outcome: TestRunOutcome) -> dict[str, Any]:
        """归一为平台层/Pipeline 可直接落盘的字典。"""
        return {
            "stack": outcome.stack,
            "status": "passed" if outcome.passed else "failed",
            "detail": outcome.detail,
            "output": outcome.output,
            "returncode": outcome.returncode,
            "container": outcome.container,
        }


def detect_stack(root: Path) -> TestStack:
    """只读的栈识别入口：供 agents 等「只需要知道是什么栈」的场景复用。

    与 `TestRunner.detect` 共用同一份判定，避免两处规则漂移。
    """
    return TestRunner.detect(Path(root))
