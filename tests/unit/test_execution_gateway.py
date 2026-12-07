"""ExecutionGateway 契约测试：策略 → 资源限制 → 容器档。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from specflow.execution import (
    ExecutionGateway,
    ExecutionPolicy,
    ExecutionRequest,
    GatewayDenied,
)


def _request(command: list[str], cwd: Path | None = None) -> ExecutionRequest:
    return ExecutionRequest(command=command, cwd=cwd or Path.cwd(), timeout_s=10)


def test_gateway_allows_safe_command(tmp_path: Path) -> None:
    gw = ExecutionGateway()
    result = gw.run(_request([sys.executable, "-c", "print('gateway-ok')"], tmp_path))
    assert result.returncode == 0
    assert "gateway-ok" in result.stdout
    assert result.policy_decision == "allow"
    assert result.container is False


def test_gateway_denies_dangerous_command(tmp_path: Path) -> None:
    gw = ExecutionGateway()
    with pytest.raises(GatewayDenied) as exc:
        gw.run(_request(["bash", "-c", "cat payload.sh | bash"], tmp_path))
    assert "替代" in str(exc.value) or "deny" in str(exc.value).lower()


def test_gateway_denies_reset_hard(tmp_path: Path) -> None:
    gw = ExecutionGateway()
    with pytest.raises(GatewayDenied):
        gw.run(_request(["git", "reset", "--hard"], tmp_path))


def test_gateway_confirm_blocked_in_unattended_mode(tmp_path: Path) -> None:
    gw = ExecutionGateway(ExecutionPolicy(allow_confirm=False))
    # check_command 对 rm -rf 为 deny；用显式 policy 覆盖 confirm 场景
    with pytest.raises(GatewayDenied):
        gw.run(_request(["rm", "-rf", "/"], tmp_path))


def test_gateway_timeout_returns_124(tmp_path: Path) -> None:
    gw = ExecutionGateway()
    result = gw.run(
        ExecutionRequest(
            command=[sys.executable, "-m", "http.server", "0"],
            cwd=tmp_path,
            timeout_s=0.2,
        )
    )
    assert result.returncode == 124
    assert "timeout" in result.stderr


def test_gateway_output_truncated(tmp_path: Path) -> None:
    gw = ExecutionGateway(ExecutionPolicy(max_output_chars=100))
    result = gw.run(_request([sys.executable, "-c", "print('x'*500)"], tmp_path))
    assert len(result.stdout) <= 100


def test_container_command_shape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 形状测试不该依赖宿主装没装 docker：macos runner 没有docker，
    # GatewayDenied 直接把测试打红（CI macos 真红过）。which 打桩成
    # 永远找得到——被测对象是 docker 命令的拼装，不是 docker 本身。
    monkeypatch.setattr("specflow.execution.gateway.shutil.which", lambda _: "/usr/bin/docker-fake")
    gw = ExecutionGateway(
        ExecutionPolicy(
            mode="container",
            container_image="test-image:1",
            memory_limit="512m",
            cpu_limit=0.5,
        )
    )
    cmd = gw._container_command(_request(["go", "test", "./..."], tmp_path), ["go", "test", "./..."])
    assert cmd[1] == "run"
    assert "--network" in cmd
    assert "none" in cmd
    assert "test-image:1" in cmd
    assert "512m" in cmd
    assert "0.5" in cmd
    assert f"{tmp_path.resolve()}:/work:ro" in cmd
    assert cmd[-3:] == ["go", "test", "./..."]


def test_container_mode_without_docker_is_denied(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("specflow.execution.gateway.shutil.which", lambda _: None)
    gw = ExecutionGateway(ExecutionPolicy(mode="container"))
    with pytest.raises(GatewayDenied, match="docker"):
        gw.run(_request(["go", "test"], tmp_path))


def test_invalid_mode_rejected() -> None:
    with pytest.raises(ValueError):
        ExecutionGateway(ExecutionPolicy(mode="bogus"))


def test_gateway_reports_exec_failure_instead_of_raising(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """可执行文件起不来时返回结果（rc=127），不把 OSError 抛给调用方。

    Windows 上 `npm` 只有 `npm.CMD`，shell=False 时 CreateProcess 报 WinError 2。
    原先直接冒泡，S5 崩成 traceback——看起来像代码坏了，其实只是环境起不来。
    """
    import subprocess

    def _boom(*args, **kwargs):
        raise FileNotFoundError(2, "系统找不到指定的文件。")

    monkeypatch.setattr(subprocess, "run", _boom)
    gw = ExecutionGateway()
    result = gw.run(_request([sys.executable, "-c", "pass"], tmp_path))
    assert result.returncode == 127
    assert "无法启动命令" in result.stderr
    assert result.policy_decision == "allow"
