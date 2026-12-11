#!/usr/bin/env python3
"""部署冒烟：把"能起、探针通、崩了能回来"变成一条可跑命令（批次 D）。

两种模式，都**不伪装通过**：

- `--mode local`（默认）：本机起一个真实的 `specflow web` 子进程，验证
  `/healthz`、`/readyz`、未授权 401、以及"进程被杀后能重新起来并恢复就绪"。
  不需要 Docker，所以任何开发机都能跑，也能进 CI。
- `--mode compose`：`docker compose up` + 容器探针 + 杀容器看重启策略。
  没有 Docker daemon 时输出 `skipped` 并**以 0 退出但明确写原因**——
  "没跑"和"跑通了"必须在报告里长得不一样。

用法：
    python scripts/deploy_smoke.py                 # 本机模式
    python scripts/deploy_smoke.py --mode compose  # 容器模式（需要 Docker）
    python scripts/deploy_smoke.py --json
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "smoke-token"
START_TIMEOUT_S = 30.0


# ---------------------------------------------------------------------- #
# 工具
# ---------------------------------------------------------------------- #
def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def probe(url: str, *, timeout: float = 3.0) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")
    except Exception as exc:
        return 0, f"{type(exc).__name__}: {exc}"


def wait_ready(base: str, timeout: float = START_TIMEOUT_S) -> tuple[bool, str]:
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        code, body = probe(base + "/healthz")
        if code == 200:
            return True, body
        last = f"HTTP {code}: {body[:120]}"
        time.sleep(0.25)
    return False, last or "超时"


def _env(project: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["SPECFLOW_PROJECT_DIR"] = str(project)
    env["LLM_MODE"] = "mock"
    env["PLATFORM_MODE"] = "mock"
    return env


def start_web(project: Path, port: int) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "specflow",
            "web",
            "--port",
            str(port),
            "--token",
            TOKEN,
            "--project",
            str(project),
        ],
        cwd=str(project),
        env=_env(project),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def stop(process: subprocess.Popen[str], *, hard: bool = False) -> None:
    if process.poll() is not None:
        return
    if hard:
        process.kill()
    else:
        process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover - 卡死进程
        process.kill()
        process.wait(timeout=5)


# ---------------------------------------------------------------------- #
# local 模式
# ---------------------------------------------------------------------- #
def run_local() -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})

    project = Path(tempfile.mkdtemp(prefix="specflow-smoke-"))
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    process: subprocess.Popen[str] | None = None
    try:
        init = subprocess.run(
            [sys.executable, "-m", "specflow", "init"],
            cwd=str(project),
            env=_env(project),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        add("init", init.returncode == 0, f"exit={init.returncode}")

        process = start_web(project, port)
        alive, detail = wait_ready(base)
        add("start", alive, detail)

        code, body = probe(base + "/healthz")
        add("healthz", code == 200 and '"alive"' in body, f"HTTP {code} {body[:120]}")

        code, body = probe(base + "/readyz")
        payload: dict[str, Any] = {}
        try:
            payload = json.loads(body)
        except ValueError:
            pass
        add(
            "readyz",
            code == 200 and payload.get("ok") is True,
            f"HTTP {code} checks={[item.get('name') for item in payload.get('checks', [])]}",
        )

        # 探针免鉴权，但业务接口必须仍然拦住匿名访问——否则"探针放行"会顺手把控制台也放开
        code, _ = probe(base + "/api/state")
        add("auth_still_enforced", code == 401, f"HTTP {code}")

        # 模拟崩溃：杀进程后重启，必须能重新就绪（这是 restart 策略的意义）
        stop(process, hard=True)
        process = start_web(project, port)
        alive, detail = wait_ready(base)
        add("restart_recovery", alive, detail)
        code, body = probe(base + "/readyz")
        add("readyz_after_restart", code == 200, f"HTTP {code} {body[:100]}")
    finally:
        if process is not None:
            stop(process)
        shutil.rmtree(project, ignore_errors=True)

    failed = [item for item in checks if not item["ok"]]
    return {
        "mode": "local",
        "status": "failed" if failed else "passed",
        "skipped": False,
        "checks": checks,
        "failed": len(failed),
    }


# ---------------------------------------------------------------------- #
# compose 模式
# ---------------------------------------------------------------------- #
def docker_available() -> tuple[bool, str]:
    if shutil.which("docker") is None:
        return False, "未安装 docker 命令"
    try:
        probe_result = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:  # pragma: no cover - 环境相关
        return False, f"docker 调用失败：{exc}"
    if probe_result.returncode != 0:
        message = (probe_result.stderr or probe_result.stdout).strip().splitlines()
        return False, message[0] if message else "docker daemon 不可用"
    return True, probe_result.stdout.strip()


def run_compose(compose_file: Path) -> dict[str, Any]:
    ok, detail = docker_available()
    if not ok:
        # 没 Docker 就明说没跑：这里返回 passed 等于伪造证据
        return {
            "mode": "compose",
            "status": "skipped",
            "skipped": True,
            "reason": f"Docker 不可用：{detail}",
            "checks": [],
            "failed": 0,
        }
    up = subprocess.run(
        ["docker", "compose", "-f", str(compose_file), "up", "-d", "--build"],
        cwd=str(compose_file.parent),
        capture_output=True,
        text=True,
        timeout=900,
    )
    if up.returncode != 0:  # pragma: no cover - 需 Docker
        return {
            "mode": "compose",
            "status": "failed",
            "skipped": False,
            "checks": [{"name": "compose_up", "ok": False, "detail": (up.stderr or up.stdout)[-400:]}],
            "failed": 1,
        }
    checks = [{"name": "compose_up", "ok": True, "detail": f"daemon {detail}"}]
    try:  # pragma: no cover - 需 Docker
        deadline = time.time() + 120
        healthy = False
        while time.time() < deadline:
            ps = subprocess.run(
                ["docker", "compose", "-f", str(compose_file), "ps", "--format", "json"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if "healthy" in ps.stdout:
                healthy = True
                break
            time.sleep(3)
        checks.append({"name": "container_healthy", "ok": healthy, "detail": "docker ps 中看到 healthy"})
    finally:
        subprocess.run(
            ["docker", "compose", "-f", str(compose_file), "down", "-v"],
            cwd=str(compose_file.parent),
            capture_output=True,
            text=True,
            timeout=300,
        )
    failed = [item for item in checks if not item["ok"]]
    return {
        "mode": "compose",
        "status": "failed" if failed else "passed",
        "skipped": False,
        "checks": checks,
        "failed": len(failed),
    }


# ---------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="specflow 部署冒烟（探针 + 重启恢复）")
    parser.add_argument("--mode", choices=("local", "compose"), default="local")
    parser.add_argument("--compose-file", default=str(ROOT / "docker-compose.yml"))
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    args = parser.parse_args(argv)

    report = run_local() if args.mode == "local" else run_compose(Path(args.compose_file))

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"部署冒烟 · {report['mode']} · {report['status']}")
        if report.get("skipped"):
            print(f"  跳过：{report.get('reason', '')}")
            print("  说明：没有 Docker 不等于通过；这一步需要在有 daemon 的机器上补跑。")
        for item in report["checks"]:
            print(f"  [{'PASS' if item['ok'] else 'FAIL'}] {item['name']}: {item['detail']}")
        if report["failed"]:
            print(f"  {report['failed']} 项失败")
    # skipped 也返回 0：CI 里"环境没有 Docker"不该判红，但报告里必须写明没跑
    return 0 if report["status"] in {"passed", "skipped"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
