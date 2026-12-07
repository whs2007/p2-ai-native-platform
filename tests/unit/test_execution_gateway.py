"""ExecutionGateway 契约测试：策略 → 资源限制 → 容器档。"""

from __future__ import annotations

import os
import sys
import time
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

    monkeypatch.setattr(subprocess, "Popen", _boom)
    gw = ExecutionGateway()
    result = gw.run(_request([sys.executable, "-c", "pass"], tmp_path))
    assert result.returncode == 127
    assert "无法启动命令" in result.stderr
    assert result.policy_decision == "allow"


def test_gateway_timeout_kills_the_whole_process_tree(tmp_path: Path) -> None:
    """超时要把孙子进程一起收掉，不能只杀直接子进程。

    `proc.kill()` 只结束直接子进程；用例里起子进程的命令（pytest 跑用例、npm 跑
    script）会留下孤儿——本机实测见过挂几小时不退的孤儿 pytest，白占 CPU 和锁。
    """
    if os.name == "nt":  # pragma: no cover - Windows 走 taskkill 分支，由形状用例覆盖
        pytest.skip("进程组语义只在 POSIX 上可断言")

    pid_file = tmp_path / "grandchild.pid"
    script = tmp_path / "spawn.py"
    script.write_text(
        "import subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(120)\n",
        encoding="utf-8",
    )
    gw = ExecutionGateway()
    result = gw.run(ExecutionRequest(command=[sys.executable, str(script)], cwd=tmp_path, timeout_s=5.0))
    assert result.returncode == 124
    assert "timeout" in result.stderr
    grandchild = int(pid_file.read_text(encoding="utf-8").strip())
    for _ in range(50):  # 给内核回收的时间，最多 5s
        if not _pid_alive(grandchild):
            break
        time.sleep(0.1)
    assert not _pid_alive(grandchild), f"孙子进程 {grandchild} 还活着：只杀了直接子进程"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover - 别人的进程，算活着
        return True
    return True


def test_kill_tree_uses_taskkill_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows 分支要按进程树杀（形状用例：真行为要在 Windows 上跑才算数）。"""
    from specflow.execution import gateway as gateway_module

    calls: list[list[str]] = []

    class _Proc:
        pid = 4242

        def kill(self) -> None:  # pragma: no cover - taskkill 成功时不该走到
            calls.append(["fallback-kill"])

    monkeypatch.setattr(gateway_module, "_IS_WINDOWS", True)
    monkeypatch.setattr(gateway_module.subprocess, "run", lambda cmd, **kwargs: calls.append(list(cmd)))
    gateway_module.ExecutionGateway._kill_tree(_Proc())  # type: ignore[arg-type]
    assert calls == [["taskkill", "/F", "/T", "/PID", "4242"]]
