"""ExecutionGateway：所有命令执行的唯一入口。

三层：`check_command` 策略判定 → 资源限制（超时 / 输出截断 / 环境净化）→ 可选容器。
默认档 `local` 只做前两层（纯 stdlib）；`container` 档加 Docker 只读挂载 + 网络禁用。

治理语义：
- `deny` → 拒绝执行，返回 `GatewayDenied`，并给出规则提供的替代方案
- `confirm` → 在无人值守的执行路径上按 `allow_confirm` 决定
- 异常 → fail-closed（执行路径不允许绕过策略）
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from specflow.errors import HookError
from specflow.hooks.rules import check_command

# 平台分支单独抽成常量，测试才能把另一条分支也跑一遍（os.name 不能随便 patch）。
_IS_WINDOWS = os.name == "nt"

# 杀掉进程树之后等管道收尾的时间。给的是「收集残留输出」的窗口，不是执行窗口。
_KILL_GRACE_S = 5.0

__all__ = [
    "ExecutionGateway",
    "ExecutionPolicy",
    "ExecutionRequest",
    "ExecutionResult",
    "GatewayDenied",
]


class GatewayDenied(HookError):
    """策略拒绝执行。"""


@dataclass(frozen=True)
class ExecutionPolicy:
    """执行策略。默认拒绝危险项、无人值守模式不处理 confirm。"""

    mode: str = "local"  # local | container
    allow_confirm: bool = False
    container_image: str = "python:3.11-slim"
    network_disabled: bool = True
    memory_limit: str = "1g"
    cpu_limit: float = 1.0
    max_output_chars: int = 200_000


@dataclass(frozen=True)
class ExecutionRequest:
    """一次执行请求。"""

    command: Sequence[str]
    cwd: Path
    timeout_s: float = 300.0
    env: Mapping[str, str] = field(default_factory=dict)
    description: str = ""


@dataclass
class ExecutionResult:
    """执行结果。字段与 subprocess.CompletedProcess 对齐，便于现有调用方迁移。"""

    command: list[str]
    returncode: int
    stdout: str
    stderr: str
    policy_decision: str = "allow"
    rule_id: str = ""
    container: bool = False

    @property
    def output(self) -> str:
        return f"{self.stdout}\n{self.stderr}" if self.stderr.strip() else self.stdout

    @property
    def last_line(self) -> str:
        lines = self.output.strip().splitlines()
        return lines[-1] if lines else ""


# 环境变量白名单：容器档只透传这些，避免把宿主密钥带进沙箱。
_SAFE_ENV_KEYS = (
    "PYTHONIOENCODING",
    "PYTHONDONTWRITEBYTECODE",
    "PYTHONPATH",
    "PATH",
    "LANG",
    "LC_ALL",
    "HOME",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
)


class ExecutionGateway:
    """统一执行网关。"""

    def __init__(self, policy: ExecutionPolicy | None = None) -> None:
        self.policy = policy or ExecutionPolicy()
        if self.policy.mode not in ("local", "container"):
            raise ValueError(f"未知执行档位：{self.policy.mode}")

    def check(self, request: ExecutionRequest) -> str:
        """返回策略决策；deny 时抛异常。"""
        text = " ".join(str(part) for part in request.command)
        try:
            hit = check_command(text)
        except Exception as exc:  # fail-closed
            raise GatewayDenied(f"策略检查异常，拒绝执行：{exc}") from exc
        if hit.decision == "deny":
            alternative = f"；替代：{hit.alternative}" if hit.alternative else ""
            raise GatewayDenied(f"{hit.rule_id}：{hit.reason}{alternative}")
        if hit.decision == "ask" and not self.policy.allow_confirm:
            raise GatewayDenied(f"{hit.rule_id}：{hit.reason}（无人值守执行不允许 confirm）")
        return hit.decision

    def run(self, request: ExecutionRequest) -> ExecutionResult:
        """经策略检查后执行命令。"""
        decision = self.check(request)
        command = [str(part) for part in request.command]
        text = " ".join(command)
        rule_id = getattr(check_command(text), "rule_id", "")

        if self.policy.mode == "container":
            return self._run_container(request, command, decision, rule_id)
        return self._run_local(request, command, decision, rule_id)

    # ------------------------------------------------------------------ #
    # local 档
    # ------------------------------------------------------------------ #
    @staticmethod
    def _build_env(request: ExecutionRequest) -> dict[str, str]:
        env = os.environ.copy()
        env.update(request.env)
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
        return env

    @staticmethod
    def _kill_tree(proc: subprocess.Popen[str]) -> None:
        """超时后杀掉**整棵**进程树，而不只是直接子进程。

        `proc.kill()` 只结束直接子进程。被跑的命令自己再起子进程时（pytest 跑用例、
        npm 跑 script、go test 跑二进制），孙子进程会继续活着——本机实测见过一个
        几小时不退的孤儿 pytest。POSIX 走进程组（父进程用 start_new_session 独立成组），
        Windows 走 `taskkill /T`。

        清理本身 fail-open：清理失败不该把「超时」这个已有结论变成异常。
        """
        if _IS_WINDOWS:
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    check=False,
                )
                return
            except OSError:  # taskkill 不在 PATH 时退回只杀直接子进程
                pass
        else:
            # os.killpg / signal.SIGKILL 在 Windows 的类型存根里不存在，而这段只在
            # POSIX 上执行——按名字取，免得 mypy 在 Windows 上按当前平台报 attr-defined。
            killpg = getattr(os, "killpg", None)
            getpgid = getattr(os, "getpgid", None)
            sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
            if killpg is not None and getpgid is not None:
                try:
                    killpg(getpgid(proc.pid), sigkill)
                    return
                except (ProcessLookupError, PermissionError, OSError):
                    pass
        try:
            proc.kill()
        except OSError:
            pass

    def _run_local(
        self,
        request: ExecutionRequest,
        command: list[str],
        decision: str,
        rule_id: str,
    ) -> ExecutionResult:
        try:
            proc = subprocess.Popen(
                command,
                cwd=str(request.cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=self._build_env(request),
                # 让命令独占一个进程组：超时时按组杀，孙子进程无处可躲。
                # Windows 没有进程组语义，start_new_session 只在 POSIX 有意义。
                start_new_session=not _IS_WINDOWS,
            )
        except OSError as exc:
            # 网关的契约是「返回结果」，不是「把异常抛给调用方」。典型场景：Windows 上
            # npm 只有 npm.CMD，shell=False 时 CreateProcess 起不来，报 WinError 2；
            # 直接冒泡会让 S5 崩成 traceback，看起来像代码坏了，其实只是环境起不来。
            return ExecutionResult(
                command=command,
                returncode=127,
                stdout="",
                stderr=f"无法启动命令（网关未启用 shell）：{exc}",
                policy_decision=decision,
                rule_id=rule_id,
            )
        limit = self.policy.max_output_chars
        try:
            stdout, stderr = proc.communicate(timeout=request.timeout_s)
        except subprocess.TimeoutExpired:
            self._kill_tree(proc)
            try:
                stdout, stderr = proc.communicate(timeout=_KILL_GRACE_S)
            except subprocess.TimeoutExpired:
                # 管道被别人的句柄占着（Windows 上杀完也读不到 EOF）：不在这里等，
                # 直接按超时返回。残留句柄比挂死好收尾得多。
                stdout, stderr = "", ""
            return ExecutionResult(
                command=command,
                returncode=124,
                stdout=(stdout or "")[:limit],
                stderr=f"timeout（>{request.timeout_s:.0f}s）",
                policy_decision=decision,
                rule_id=rule_id,
            )
        return ExecutionResult(
            command=command,
            returncode=proc.returncode,
            stdout=(stdout or "")[:limit],
            stderr=(stderr or "")[:limit],
            policy_decision=decision,
            rule_id=rule_id,
        )

    # ------------------------------------------------------------------ #
    # container 档
    # ------------------------------------------------------------------ #
    def _container_command(self, request: ExecutionRequest, command: list[str]) -> list[str]:
        project = request.cwd.resolve()
        docker = shutil.which("docker")
        if not docker:
            raise GatewayDenied("container 档需要 docker，但本机未安装")
        args = [
            docker,
            "run",
            "--rm",
            "--network",
            "none" if self.policy.network_disabled else "bridge",
            "--memory",
            self.policy.memory_limit,
            "--cpus",
            str(self.policy.cpu_limit),
            "-v",
            f"{project}:/work:ro",
            "-w",
            "/work",
        ]
        for key in _SAFE_ENV_KEYS:
            value = os.environ.get(key) or request.env.get(key)
            if value:
                args += ["-e", f"{key}={value}"]
        args += [self.policy.container_image, *command]
        return args

    def _run_container(
        self,
        request: ExecutionRequest,
        command: list[str],
        decision: str,
        rule_id: str,
    ) -> ExecutionResult:
        wrapped = self._container_command(request, command)
        try:
            proc = subprocess.run(
                wrapped,
                cwd=str(request.cwd),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=request.timeout_s,
            )
        except subprocess.TimeoutExpired as exc:
            return ExecutionResult(
                command=wrapped,
                returncode=124,
                stdout=str(exc.stdout or ""),
                stderr=f"container timeout（>{request.timeout_s:.0f}s）",
                policy_decision=decision,
                rule_id=rule_id,
                container=True,
            )
        limit = self.policy.max_output_chars
        return ExecutionResult(
            command=wrapped,
            returncode=proc.returncode,
            stdout=(proc.stdout or "")[:limit],
            stderr=(proc.stderr or "")[:limit],
            policy_decision=decision,
            rule_id=rule_id,
            container=True,
        )
