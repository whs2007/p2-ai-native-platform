#!/usr/bin/env python3
"""真实宿主端到端：准备宿主配置 → 启动 headless 会话 → 落证据（A1-3 证据 1）。

用法：
    python scripts/host_e2e.py --project DIR --host claude-code [--prompt "..."] [--dry-run]

--dry-run 只做准备工作（写 .claude/agents、.dsh/hooks.json、信任预置），不调用宿主。
凭证不足 / 宿主未安装时脚本如实报错，不以模拟数据冒充成功。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from specflow.backends.host import HostBackend  # noqa: E402

DEFAULT_PROMPT = (
    "在这个仓库里按 specflow 流程推进：先运行 specflow status --check，"
    "然后只执行当前阶段允许的命令（每次调用 specflow run 前先看门控输出）。"
    "遇到 gate 阻断就停止并报告原因，不要绕过。"
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--host", choices=("claude-code", "dsh"), default="claude-code")
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    project = Path(args.project).expanduser().resolve()
    if not project.is_dir():
        print(f"目标仓库不存在：{project}", file=sys.stderr)
        return 2

    prepared = HostBackend().prepare(project, host=args.host)
    if args.dry_run:
        print(json.dumps({"ok": True, "dry_run": True, "prepared": prepared}, ensure_ascii=False, indent=2))
        return 0

    executable = "claude" if args.host == "claude-code" else "dsh"
    binary = shutil.which(executable)
    if binary is None:
        report = {"ok": False, "error": f"宿主未安装：{executable}", "prepared": prepared}
        print(
            json.dumps(report, ensure_ascii=False, indent=2) if args.json else report["error"],
            file=sys.stderr,
        )
        return 2

    env = os.environ.copy()
    env["SPECFLOW_HOST"] = args.host
    env["SPECFLOW_PROJECT_DIR"] = str(project)
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    command = [binary, "-p", args.prompt]
    try:
        proc = subprocess.run(
            command,
            cwd=str(project),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=args.timeout,
        )
    except subprocess.TimeoutExpired:
        report = {"ok": False, "error": f"宿主会话超时（>{args.timeout}s）", "prepared": prepared}
        print(json.dumps(report, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1

    text = f"{proc.stdout or ''}\n{proc.stderr or ''}"
    insufficient = "402" in text and "insufficient" in text.lower()
    ok = proc.returncode == 0 and not insufficient
    report = {
        "ok": ok,
        "host": args.host,
        "exit_code": proc.returncode,
        "insufficient_balance": insufficient,
        "stdout_tail": (proc.stdout or "")[-4000:],
        "stderr_tail": (proc.stderr or "")[-2000:],
        "prepared": prepared,
    }
    reports = project / ".spec" / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "host-e2e.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif insufficient:
        print("宿主凭证不可用（HTTP 402）：真实全链路证据被阻塞，报告已落盘。", file=sys.stderr)
    elif not ok:
        print(f"宿主会话失败（exit {proc.returncode}）：{report['stderr_tail'][:500]}", file=sys.stderr)
    else:
        print(f"宿主会话完成，证据：{reports / 'host-e2e.json'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
