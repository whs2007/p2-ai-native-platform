"""Verifier：真跑目标仓库的测试，解析通过/失败并产出 failure_items（docs/07 §5.8）。

**多栈（A2-2/A2-3）**：不再把 `pytest` 写死在命令里，而是先用
`TestRunner.detect()` 按仓库证据选栈，再按栈派发命令与解析器：

| 栈 | 命令 | 解析 |
|---|---|---|
| python | `python -m pytest -q -o addopts= -p no:cacheprovider <files>` | `parse_pytest_output`（用例计数精确） |
| go | `go test -v ./...` | `parse_go_test_output`（按 `--- PASS/FAIL:` 计数） |
| node | `npm test` | `parse_generic_output`（只判退出码，不伪造用例数） |
| unknown | 不执行 | 明确 unsupported，不伪造通过 |

两条硬约束：

1. **不做任何 mock** —— TDD 的“自证”必须来自真实测试进程；
2. **工具链缺失就明说** —— `go` / `npm` 不在 PATH 时返回「工具链缺失」的
   failure_item，而不是把 `FileNotFoundError` 当测试失败，也不是伪造 passed。
"""

from __future__ import annotations

import re
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from specflow.agents.base import AgentContext
from specflow.agents.roles import assert_tool
from specflow.execution import (
    ExecutionGateway,
    ExecutionPolicy,
    ExecutionRequest,
    GatewayDenied,
    TestRunner,
    TestStack,
)
from specflow.quality import CoverageVerdict, coverage_plugin_available, evaluate
from specflow.util import rel_posix

__all__ = [
    "Verifier",
    "parse_generic_output",
    "parse_go_test_output",
    "parse_pytest_output",
]

_COUNT_PATTERNS = {
    "passed": re.compile(r"(\d+)\s+passed\b"),
    "failed": re.compile(r"(\d+)\s+failed\b"),
    "error": re.compile(r"(\d+)\s+errors?\b"),
}
_FAILED_LINE = re.compile(r"^FAILED\s+(\S+)(?:\s+-\s+(.*))?$", re.MULTILINE)
_ERROR_LINE = re.compile(r"^ERROR\s+(\S+)(?:\s+-\s+(.*))?$", re.MULTILINE)
_E_LINE = re.compile(r"^E\s+(.+)$", re.MULTILINE)

_FAIL_ACTION = "按该用例的断言修正实现后重跑 pytest"
_ERROR_ACTION = "先修复导入/收集错误（模块路径、语法、依赖）后重跑 pytest"


def _count(kind: str, output: str) -> int:
    match = _COUNT_PATTERNS[kind].search(output)
    return int(match.group(1)) if match else 0


def parse_pytest_output(output: str, returncode: int | None = None) -> dict[str, Any]:
    """把 `pytest -q` 输出解析为统一结果（可直接用于 tdd-report）。"""
    passed_count = _count("passed", output)
    failed_count = _count("failed", output)
    error_count = _count("error", output)
    failure_items: list[dict[str, str]] = []

    for match in _FAILED_LINE.finditer(output):
        case, detail = match.group(1), match.group(2)
        failure_items.append(
            {
                "case": case,
                "error": (detail or "测试失败").strip()[:500],
                "action": _FAIL_ACTION,
            }
        )
    for match in _ERROR_LINE.finditer(output):
        case, detail = match.group(1), match.group(2)
        failure_items.append(
            {
                "case": case,
                "error": (detail or "收集/导入错误").strip()[:500],
                "action": _ERROR_ACTION,
            }
        )
    if not failure_items and (failed_count or error_count):
        snippets = [line.strip() for line in _E_LINE.findall(output)][:5]
        detail = "；".join(snippets) if snippets else "pytest 报告失败"
        failure_items.append({"case": "<pytest>", "error": detail[:500], "action": _FAIL_ACTION})

    passed = returncode == 0 and not failed_count and not error_count and passed_count > 0
    total = passed_count + failed_count + error_count
    if not passed and total == 0 and returncode not in (0, None):
        failure_items.append(
            {
                "case": "<pytest>",
                "error": f"未收集到可执行用例（pytest 退出码 {returncode}）",
                "action": "检查测试文件是否能被 pytest 收集",
            }
        )
    return {
        "passed": passed,
        "passed_count": passed_count,
        "total": total,
        "failure_items": failure_items,
        "output": output,
    }


_GO_RESULT = re.compile(r"^--- (PASS|FAIL|SKIP):\s+(\S+)", re.MULTILINE)
_GO_INDENTED = re.compile(r"^(?:\s{2,}|\t)(.+)$", re.MULTILINE)
_GO_PKG_FAIL = re.compile(r"^FAIL\s+(\S+)", re.MULTILINE)
_GO_BUILD_LINE = re.compile(r"^(?:#\s+\S+|\S+\.go:\d+:\d+:.*)$", re.MULTILINE)
_TAP_COUNTS = {
    "passed": re.compile(r"^#\s*pass\s+(\d+)", re.MULTILINE | re.IGNORECASE),
    "failed": re.compile(r"^#\s*fail\s+(\d+)", re.MULTILINE | re.IGNORECASE),
}
#: TAP 的失败行：`not ok 2 - 拒绝非 ISO 格式`。带用例名才能定位到具体断言，
#: 只给一句「测试失败」等于让人重新跑一遍去猜（Go 栈已经能给出用例名）。
#:
#: 行首允许缩进：node 把测试文件当 subtest 时，子用例会被缩进两级（不同 node
#: 版本/是否经 npm 包装行为不一致，CI 上真丢过用例名）。只锚 `not ok N -`，
#: 不锚列位置。
_TAP_NOT_OK = re.compile(r"^[ \t]*not ok\s+\d+\s*-\s*(.+?)\s*$", re.MULTILINE)
#: TAP 里「整个测试文件的汇总结果」形如 `not ok 1 - plan.test.mjs`：那是文件级
#: 结论，不是具体断言名。有用例名时优先用用例名，只剩文件级时才退回它。
_TAP_FILE_LEVEL = re.compile(r"^[^\s]+\.(?:m?[jt]s|mjs|cjs|py|go)$", re.IGNORECASE)


def parse_go_test_output(output: str, returncode: int | None = None) -> dict[str, Any]:
    """把 `go test -v` 输出解析为与 pytest 同形的结果。

    Go 不像 pytest 那样在末尾给汇总行，计数只能从 `--- PASS/FAIL:` 逐条数。
    因此命令里必须带 `-v`，否则一个用例都数不出来（那时只剩退出码可用）。
    编译失败没有 `---` 行，改抓 `pkg/file.go:line:col: msg` 这类构建错误。
    """
    passed_count = 0
    failed_count = 0
    failure_items: list[dict[str, str]] = []
    matches = list(_GO_RESULT.finditer(output))

    for index, match in enumerate(matches):
        verdict, name = match.group(1), match.group(2)
        if verdict == "PASS":
            passed_count += 1
            continue
        if verdict == "SKIP":
            continue
        failed_count += 1
        # 失败详情是紧随其后、被缩进（空格或 tab）的行；到下一个 `---` 或空行为止。
        block_end = matches[index + 1].start() if index + 1 < len(matches) else len(output)
        block = output[match.end() : block_end]
        details = [line.strip() for line in _GO_INDENTED.findall(block)][:3]
        failure_items.append(
            {
                "case": name,
                "error": ("；".join(details) or "go test 报告失败")[:500],
                "action": "按该用例的断言修正实现后重跑 go test",
            }
        )

    if returncode not in (0, None) and not failed_count:
        build_errors = [line.strip() for line in _GO_BUILD_LINE.findall(output)][:3]
        pkg = _GO_PKG_FAIL.search(output)
        detail = "；".join(build_errors) or (
            f"go test 退出码 {returncode}" if not pkg else f"包 {pkg.group(1)} 失败"
        )
        failure_items.append(
            {
                "case": "<go test>",
                "error": detail[:500],
                "action": "先修复编译/依赖错误（go vet、go mod tidy）后重跑",
            }
        )

    total = passed_count + failed_count
    return {
        "passed": bool(returncode == 0 and failed_count == 0 and passed_count > 0),
        "passed_count": passed_count,
        "total": total,
        "failure_items": failure_items,
        "output": output,
    }


def parse_generic_output(output: str, returncode: int | None = None) -> dict[str, Any]:
    """通用兜底（node 等无稳定汇总格式的栈）：只判退出码，不伪造用例数。

    能读到 TAP 风格的 `# pass N` / `# fail N` 就用它计数；读不到就如实把
    total 记 0 —— 宁可承认“不知道跑了几个用例”，也不编一个数字进 tdd-report。
    失败项优先取 `not ok` 行的用例名；没有名字才退回退出码 + 输出尾部。
    """
    passed_count = 0
    failed_count = 0
    tap_pass = _TAP_COUNTS["passed"].search(output)
    tap_fail = _TAP_COUNTS["failed"].search(output)
    if tap_pass:
        passed_count = int(tap_pass.group(1))
    if tap_fail:
        failed_count = int(tap_fail.group(1))

    failure_items: list[dict[str, str]] = []
    if returncode not in (0, None):
        # 优先拿 TAP 的 not ok 用例名：失败项要能指到具体断言，而不是一句「退出码 1」。
        # 文件级汇总行（`not ok 1 - plan.test.mjs`）排在用例名之后；同名重复行去重保序。
        raw_cases = [match.group(1) for match in _TAP_NOT_OK.finditer(output)]
        named = [name for name in raw_cases if not _TAP_FILE_LEVEL.match(name)]
        cases = list(dict.fromkeys(named or raw_cases))
        if cases:
            failure_items = [
                {
                    "case": name,
                    "error": f"TAP not ok（进程退出码 {returncode}）",
                    "action": "按用例名回到测试输出定位失败断言后修复",
                }
                for name in cases
            ]
        else:
            tail = [line.strip() for line in output.strip().splitlines() if line.strip()][-8:]
            failure_items.append(
                {
                    "case": "<test>",
                    "error": ("；".join(tail) or f"测试进程退出码 {returncode}")[:500],
                    "action": "查看测试输出定位失败用例后修复",
                }
            )
    return {
        "passed": bool(returncode == 0),
        "passed_count": passed_count,
        "total": passed_count + failed_count,
        "failure_items": failure_items,
        "output": output,
    }


#: failure_item 的 case 标签：沿用 python 栈原来的 `<pytest>`，其他栈按工具命名。
_STACK_LABELS = {"python": "<pytest>", "go": "<go test>", "node": "<npm test>"}

_PARSERS = {
    "python": parse_pytest_output,
    "go": parse_go_test_output,
    "node": parse_generic_output,
}


def _source_roots(files: Sequence[Any]) -> list[str]:
    """从任务 files[] 推出 `--cov` 的根目录（跳过 tests/，去重保序）。"""
    roots: list[str] = []
    for raw in files:
        text = str(raw or "").replace("\\", "/").strip().lstrip("./")
        if not text:
            continue
        head = text.split("/", 1)[0]
        if "/" not in text or head in {"tests", "test"} or head.startswith("test_"):
            # 根目录下的单文件或测试目录：不参与 --cov 范围推断
            continue
        if head not in roots:
            roots.append(head)
    return roots


class Verifier:
    """按仓库栈跑真实测试；超时/失败/拒执行都转成 failure_items，不抛异常。"""

    def __init__(
        self,
        timeout_s: float = 180.0,
        gateway: ExecutionGateway | None = None,
        runner: TestRunner | None = None,
        extra_args: Sequence[str] = (),
        coverage_min: float = 0.0,
    ) -> None:
        self.timeout_s = float(timeout_s)
        self.gateway = gateway or ExecutionGateway(ExecutionPolicy(max_output_chars=200_000))
        # 栈识别与命令生成交给 TestRunner（单一真源），verifier 只负责执行 + 解析。
        self.runner = runner or TestRunner(self.gateway)
        # 追加到非 Python 栈命令尾部（默认空）。给受限环境留的口子：
        # 例如宿主禁止删除临时目录时，`go test -work` 会保留 work dir 而不清理，
        # 避免「测试已通过、清理失败改写退出码」被误读成测试失败。
        self.extra_args = list(extra_args)
        #: 覆盖率门槛（0 = 关闭）。开启后 python 栈会带 --cov，未达标视为失败。
        self.coverage_min = float(coverage_min)

    def detect(self, project_dir: Path) -> TestStack:
        return self.runner.detect(project_dir)

    @staticmethod
    def _toolchain_missing(stack: TestStack) -> str:
        """返回缺失的可执行文件名；python 栈用当前解释器，永远“在场”。"""
        if stack.name == "python" or not stack.test_command:
            return ""
        executable = stack.test_command[0]
        found = shutil.which(executable)
        if not found:
            return executable
        # Windows 上 npm/yarn/pnpm 以 `.cmd` 提供，而网关坚持 shell=False（防注入），
        # CreateProcess 起不来 .cmd/.bat。这里就如实报「不可直接执行」，别等到执行
        # 阶段才抛 WinError 2——那看起来像代码崩了，实际是环境跑不了。
        if Path(found).suffix.lower() in {".cmd", ".bat"}:
            return executable
        return ""

    def command(
        self,
        test_files: Sequence[Path | str],
        stack: TestStack | None = None,
    ) -> list[str]:
        """按栈给出真实命令。

        python 栈保留两条历史细节（都不改变用例语义）：
        `-o addopts=`：目标仓库可能在 pyproject 里配了 addopts（例如 demo-repo 的
        `-q`），叠加命令行 `-q` 会变成 -qq 并吞掉 “x passed, y failed” 汇总行，
        导致无法解析通过数；`-p no:cacheprovider`：目标仓库可能在受限/只读环境，
        关闭 .pytest_cache 创建。

        go 栈必须带 `-v`：不带 -v 时没有任何 `--- PASS:` 行，用例数无法解析。
        """
        stack = stack or TestStack("python", [], [], [], "default")
        if stack.name == "go":
            # 非 Python 栈按整包跑：TDD 产物是包级改动，只跑单个文件会漏掉
            # 同包其它用例的破坏（Go 也没有“单文件”概念）。
            # `-v` 必须有：没有 `--- PASS:` 行就一个用例都数不出来。
            return [*stack.test_command, "-v", *self.extra_args]
        if stack.name == "node":
            return [*stack.test_command, *self.extra_args]
        return [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
            *[str(item) for item in test_files],
        ]

    def _coverage_args(self, ctx: AgentContext, stack: TestStack) -> tuple[list[str], str]:
        """覆盖率门槛的追加参数；不可用时返回原因（不静默、不伪造）。"""
        if self.coverage_min <= 0:
            return [], ""
        if stack.name != "python":
            return [], f"覆盖率门槛仅支持 python 栈（当前 {stack.name}），本轮未判定"
        if not coverage_plugin_available():
            return [], "未安装 pytest-cov，覆盖率门槛不可用（不伪造通过率）"
        roots = _source_roots(ctx.task.get("files") or [])
        if not roots:
            return [], "任务未声明实现文件，无法确定 --cov 范围"
        return [f"--cov={root}" for root in roots] + ["--cov-report=term"], ""

    def run(self, ctx: AgentContext, test_files: Sequence[Path]) -> dict[str, Any]:
        assert_tool("verifier", "run_pytest")
        project_dir = Path(ctx.project_dir)
        stack = self.detect(project_dir)

        if stack.name == "unknown":
            return {
                "passed": False,
                "passed_count": 0,
                "total": 0,
                "failure_items": [
                    {
                        "case": "<detect>",
                        "error": "无法识别测试栈（无 go.mod / package.json / pyproject 等证据）",
                        "action": "补齐语言栈清单文件，或显式在 pyproject 声明测试命令",
                    }
                ],
                "output": "",
                "stack": stack.name,
            }

        missing = self._toolchain_missing(stack)
        if missing:
            # 关键：不能把「工具链没装」混成「测试失败」——那是两件事，
            # 前者要装环境，后者要改代码。更不允许伪造 passed。
            return {
                "passed": False,
                "passed_count": 0,
                "total": 0,
                "failure_items": [
                    {
                        "case": f"<toolchain:{missing}>",
                        "error": (
                            f"目标仓库是 {stack.name} 栈（依据 {stack.evidence}），但 {missing} "
                            "不在 PATH 或不可直接执行（Windows 的 .cmd/.bat 需要 shell，网关按设计不开）"
                        ),
                        "action": f"安装 {missing} 工具链后重跑；本轮未执行任何测试，不判定为通过",
                    }
                ],
                "output": f"工具链缺失：{missing}",
                "stack": stack.name,
            }

        rels = [rel_posix(Path(path), project_dir) for path in test_files]
        if stack.name == "python" and not rels:
            return {
                "passed": False,
                "passed_count": 0,
                "total": 0,
                "failure_items": [
                    {
                        "case": "<pytest>",
                        "error": "没有测试文件可执行",
                        "action": "先由 TestWriter 落盘测试文件",
                    }
                ],
                "output": "",
                "stack": stack.name,
            }

        command = self.command(rels, stack)
        coverage_args, coverage_note = self._coverage_args(ctx, stack)
        if coverage_args:
            command = [*command, *coverage_args]
        request = ExecutionRequest(
            command=command,
            cwd=project_dir,
            timeout_s=self.timeout_s,
            env={"PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"},
            description=f"verifier: {stack.name} tests",
        )
        try:
            proc = self.gateway.run(request)
        except GatewayDenied as exc:
            return {
                "passed": False,
                "passed_count": 0,
                "total": 0,
                "failure_items": [
                    {
                        "case": _STACK_LABELS.get(stack.name, "<test>"),
                        "error": f"执行策略拒绝：{exc}",
                        "action": "修正命令或申请显式授权后重跑",
                    }
                ],
                "output": f"策略拒绝：{exc}",
                "stack": stack.name,
            }
        if proc.returncode == 124:
            return {
                "passed": False,
                "passed_count": 0,
                "total": 0,
                "failure_items": [
                    {
                        "case": _STACK_LABELS.get(stack.name, "<test>"),
                        "error": f"timeout（>{self.timeout_s:.0f}s）",
                        "action": "排查死循环或缩小测试范围后重跑",
                    }
                ],
                "output": f"{stack.name} 测试超时：{self.timeout_s}s",
                "stack": stack.name,
            }
        output = proc.output
        parser = _PARSERS.get(stack.name, parse_generic_output)
        result = parser(output, proc.returncode)
        if not result["passed"] and not result["failure_items"]:
            result["failure_items"].append(
                {
                    "case": _STACK_LABELS.get(stack.name, "<test>"),
                    "error": f"{stack.name} 测试退出码 {proc.returncode}",
                    "action": "查看测试输出后修复",
                }
            )
        result["output"] = output[-4000:]
        result["stack"] = stack.name
        if self.coverage_min > 0:
            verdict = (
                evaluate(output, self.coverage_min)
                if coverage_args
                else CoverageVerdict(status="unsupported", minimum=self.coverage_min, detail=coverage_note)
            )
            result["coverage"] = verdict.to_dict()
            if verdict.status == "failed":
                result["passed"] = False
                result["failure_items"] = [
                    *list(result.get("failure_items") or []),
                    {
                        "case": "<coverage>",
                        "error": verdict.detail,
                        "action": "补齐覆盖失败分支的用例，或经评审显式下调 SPECFLOW_COVERAGE_MIN",
                    },
                ]
        return result
