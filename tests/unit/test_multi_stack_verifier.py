"""多栈 Verifier 契约测试（A2 出口条件之一）。

覆盖四件事：
1. `go test -v` 输出能被解析成与 pytest 同形的结果（通过数 / 失败项 / 编译失败）；
2. 工具链缺失时**明确失败**，不伪造 passed（这是最容易糊过去的地方）；
3. 未知栈明确 unsupported；
4. python 栈命令不回归（防止“支持多栈”把原来的 pytest 细节弄丢）。

真跑 Go 的用例在本机没有 go 时 skip —— 不装环境就跳过，不写假通过。
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from specflow.agents.base import AgentContext
from specflow.agents.verifier import (
    Verifier,
    parse_generic_output,
    parse_go_test_output,
    parse_pytest_output,
)
from specflow.execution import TestStack

GO_FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "go-service"
HAS_GO = shutil.which("go") is not None
# 宿主若禁止删除临时目录，go 清理 work dir 会把「测试已通过」改写成一个非 0 退出码；
# -work 保留而不清理，让退出码只反映测试本身。该参数不改变用例语义。
GO_EXTRA = ["-work"]


def _go_cache_dirs(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """把 go 的构建缓存与 work dir 指到本次测试自己的目录。

    go 不会替你创建 GOTMPDIR 本身（只在其下建子目录），所以先 mkdir。
    """
    cache = root / "gocache"
    tmp = root / "gotmp"
    cache.mkdir(parents=True, exist_ok=True)
    tmp.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GOCACHE", str(cache))
    monkeypatch.setenv("GOTMPDIR", str(tmp))


def _ctx(root: Path) -> AgentContext:
    return AgentContext(
        project_dir=root,
        task={"id": "T1", "title": "t"},
        tasks=[],
        design_brief="",
        domain_rules="",
        repo_brief="",
    )


# ---------------------------------------------------------------------- #
# 解析器
# ---------------------------------------------------------------------- #
GO_PASS_OUTPUT = """=== RUN   TestA
--- PASS: TestA (0.00s)
=== RUN   TestB
--- PASS: TestB (0.00s)
PASS
ok  \texample.com/visitsvc\t0.486s
"""

GO_FAIL_OUTPUT = """=== RUN   TestA
--- PASS: TestA (0.00s)
=== RUN   TestB
--- FAIL: TestB (0.00s)
    service_test.go:20: want ST-001, got ""
FAIL
exit status 1
FAIL\texample.com/visitsvc\t0.4s
"""

GO_BUILD_FAIL_OUTPUT = """# example.com/visitsvc
./service.go:12:2: undefined: strings2
FAIL\texample.com/visitsvc [build failed]
"""


def test_go_output_counts_passes() -> None:
    result = parse_go_test_output(GO_PASS_OUTPUT, 0)
    assert result["passed"] is True
    assert result["passed_count"] == 2
    assert result["total"] == 2
    assert result["failure_items"] == []


def test_go_output_reports_failure_with_detail() -> None:
    result = parse_go_test_output(GO_FAIL_OUTPUT, 1)
    assert result["passed"] is False
    assert result["passed_count"] == 1
    assert result["total"] == 2
    cases = [item["case"] for item in result["failure_items"]]
    assert cases == ["TestB"]
    assert "want ST-001" in result["failure_items"][0]["error"]


def test_go_build_failure_is_not_silent_pass() -> None:
    """编译失败没有 `--- FAIL:` 行，只靠退出码；必须变成 failure_item。"""
    result = parse_go_test_output(GO_BUILD_FAIL_OUTPUT, 1)
    assert result["passed"] is False
    assert result["failure_items"]
    assert "undefined: strings2" in result["failure_items"][0]["error"]


def test_go_output_without_verbose_cannot_count() -> None:
    """不带 -v 时没有用例行：计数只能是 0，且不得因退出码 0 就判 passed。"""
    result = parse_go_test_output("ok  \texample.com/visitsvc\t0.1s\n", 0)
    assert result["passed"] is False
    assert result["passed_count"] == 0


def test_generic_parser_reads_tap_counts() -> None:
    result = parse_generic_output("# tests 5\n# pass 4\n# fail 1\n", 1)
    assert result["passed"] is False
    assert result["passed_count"] == 4
    assert result["total"] == 5


def test_generic_parser_admits_unknown_count() -> None:
    """读不到计数就记 0，不编数字。"""
    result = parse_generic_output("some node output\nall good\n", 0)
    assert result["passed"] is True
    assert result["total"] == 0


# ---------------------------------------------------------------------- #
# Verifier 分支
# ---------------------------------------------------------------------- #
def test_python_command_keeps_pytest_details() -> None:
    """python 栈必须保留 -o addopts= 与 -p no:cacheprovider（否则解析不到通过数）。"""
    command = Verifier().command(["tests/test_x.py"])
    assert "-m" in command and "pytest" in command
    assert "addopts=" in command
    assert "no:cacheprovider" in command


def test_go_command_is_verbose() -> None:
    """没有 -v 就没有 `--- PASS:` 行，用例数一个都数不出来。"""
    stack = TestStack("go", ["go", "test", "./..."], [], [], "go.mod")
    command = Verifier().command([], stack)
    assert command == ["go", "test", "./...", "-v"]


def test_extra_args_appended_for_go_only() -> None:
    stack = TestStack("go", ["go", "test", "./..."], [], [], "go.mod")
    assert Verifier(extra_args=["-work"]).command([], stack) == ["go", "test", "./...", "-v", "-work"]
    python_cmd = Verifier(extra_args=["-work"]).command(["tests/test_x.py"])
    assert "-work" not in python_cmd


def test_unknown_stack_is_unsupported(tmp_path: Path) -> None:
    result = Verifier().run(_ctx(tmp_path), [])
    assert result["passed"] is False
    assert result["stack"] == "unknown"
    assert "无法识别测试栈" in result["failure_items"][0]["error"]


def test_missing_toolchain_does_not_fake_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """go.mod 在、go 不在 PATH：必须明确报“工具链缺失”，且 passed=False。"""
    (tmp_path / "go.mod").write_text("module x\n\ngo 1.21\n", encoding="utf-8")
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    result = Verifier().run(_ctx(tmp_path), [])
    assert result["passed"] is False
    assert result["stack"] == "go"
    assert "工具链缺失" in result["output"]
    assert "go 不在 PATH" in result["failure_items"][0]["error"]


def test_denied_command_is_reported(tmp_path: Path) -> None:
    """策略拒绝要原样透出，不能当成“测试失败但实现没问题”。"""
    (tmp_path / "go.mod").write_text("module x\n\ngo 1.21\n", encoding="utf-8")
    result = Verifier().run(_ctx(tmp_path), [])
    # 命令是 go test，不危险 → 若本机有 go 会真跑（编译失败）；无 go 则报缺失。
    # 两条路径都必须是 passed=False，且给出可执行建议。
    assert result["passed"] is False
    assert result["failure_items"]


# ---------------------------------------------------------------------- #
# 真跑 Go fixture（本机无 go 时 skip）
# ---------------------------------------------------------------------- #
@pytest.mark.skipif(not HAS_GO, reason="本机未安装 go，跳过真实 Go 测试执行")
def test_go_fixture_really_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """fixtures/go-service 经 gateway 真跑 `go test -v ./...`，3 个用例全通过。"""
    # go 默认把构建缓存与 work dir 放在 $LOCALAPPDATA / %TEMP%；这两个位置在
    # 受限环境里都可能不可写（本机实测 Access is denied，而 go test 本身没问题）。
    _go_cache_dirs(monkeypatch, tmp_path)
    result = Verifier(timeout_s=120, extra_args=GO_EXTRA).run(_ctx(GO_FIXTURE), [])
    assert result["stack"] == "go"
    assert result["passed"] is True, result["failure_items"]
    assert result["passed_count"] == 3
    assert result["total"] == 3


@pytest.mark.skipif(not HAS_GO, reason="本机未安装 go，跳过真实 Go 测试执行")
def test_go_fixture_failure_is_parsed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """把断言改错，验证失败被真实捕获并解析出用例名（不是靠 mock）。"""
    _go_cache_dirs(monkeypatch, tmp_path)
    for name in ("go.mod", "service.go", "service_test.go"):
        (tmp_path / name).write_text((GO_FIXTURE / name).read_text(encoding="utf-8"), encoding="utf-8")
    broken = (tmp_path / "service_test.go").read_text(encoding="utf-8")
    (tmp_path / "service_test.go").write_text(
        broken.replace('got != "ST-001"', 'got != "ST-999"'), encoding="utf-8"
    )
    result = Verifier(timeout_s=120, extra_args=GO_EXTRA).run(_ctx(tmp_path), [])
    assert result["passed"] is False
    assert result["stack"] == "go"
    assert any(item["case"] == "TestNormalizeStoreCodeTrimsAndUppercases" for item in result["failure_items"])


def test_pytest_parser_still_unchanged() -> None:
    """回归护栏：python 路径的解析行为不能因为“支持多栈”而变。"""
    result = parse_pytest_output(
        "1 passed, 1 failed in 0.10s\nFAILED tests/test_x.py::test_a - assert 1 == 2\n", 1
    )
    assert result["passed_count"] == 1
    assert result["total"] == 2
    assert result["failure_items"][0]["case"] == "tests/test_x.py::test_a"


def test_windows_cmd_shim_is_reported_as_unavailable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`shutil.which` 解到 .cmd/.bat 时要报「不可直接执行」。

    网关坚持 shell=False（防注入），而 Windows 的 npm/yarn 都是 .cmd。若只判断
    「which 有没有解到」，就会一路走到执行阶段才抛 WinError 2，看起来像代码崩了。
    """

    def _which(name: str) -> str:
        return "C:/Users/demo/node/npm.CMD"

    monkeypatch.setattr("specflow.agents.verifier.shutil.which", _which)
    stack = TestStack("node", ["npm", "test"], [], [], "package.json")
    assert Verifier._toolchain_missing(stack) == "npm"

    monkeypatch.setattr("specflow.agents.verifier.shutil.which", lambda name: "/usr/bin/npm")
    assert Verifier._toolchain_missing(stack) == ""
