"""宿主 Hooks 协议集成冒烟（docs/09 G3 的补偿）。

按真实宿主的方式启动**独立子进程** `python -m specflow hook <Event>`，喂 stdin JSON，
断言退出码与 stdout JSON 协议字段。它验证的是「宿主能读懂的协议」，而不是仅验证
Python 函数返回值——这是 hooks 从「CLI 子进程自证」走向「宿主集成」的自动化检查。

用法：
    python scripts/hooks_integration_smoke.py
    python scripts/hooks_integration_smoke.py --project /path/to/repo
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _env(project: Path) -> dict[str, str]:
    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": str(ROOT) + os.pathsep + env.get("PYTHONPATH", ""),
            "SPECFLOW_PROJECT_DIR": str(project),
            "LLM_MODE": "mock",
            "PLATFORM_MODE": "mock",
            "SPECFLOW_OWNER": "smoke.tester",
            "SPECFLOW_STRICT_HOOKS": "0",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    return env


def _prepare(project: Path) -> None:
    project.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [sys.executable, "-m", "specflow", "init", "--target", str(project)],
        cwd=str(ROOT),
        env=_env(project),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    if proc.returncode != 0:
        raise SystemExit(f"初始化演示仓库失败：{proc.stdout}\n{proc.stderr}")


def _invoke(event: str, payload: dict, project: Path) -> tuple[int, dict, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "specflow", "hook", event],
        input=json.dumps(payload, ensure_ascii=False),
        cwd=str(project),
        env=_env(project),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    try:
        parsed = json.loads((proc.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        parsed = {}
    return proc.returncode, parsed, (proc.stderr or "").strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="specflow 宿主 Hooks 协议集成冒烟")
    parser.add_argument("--project", default=None, help="目标仓库（默认在项目 .tmp 下临时创建）")
    args = parser.parse_args(argv)
    project = Path(args.project).resolve() if args.project else ROOT / ".tmp" / f"hooks-smoke-{os.getpid()}"
    _prepare(project)
    common = {"session_id": "hooks-smoke", "cwd": str(project)}
    cases: list[tuple[str, dict, int, str]] = [
        ("SessionStart", {**common, "hook_event_name": "SessionStart"}, 0, "注入基线上下文"),
        (
            "UserPromptSubmit",
            {**common, "hook_event_name": "UserPromptSubmit", "prompt": "/project-init"},
            0,
            "命令解析与门控",
        ),
        (
            "PreToolUse",
            {
                **common,
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": "git reset --hard HEAD~3"},
            },
            0,
            "危险命令硬阻断（permissionDecision=deny）",
        ),
        (
            "PostToolUse",
            {
                **common,
                "hook_event_name": "PostToolUse",
                "tool_name": "Write",
                "tool_input": {"file_path": ".spec/artifacts/prd.md"},
                "tool_response": {"ok": True},
            },
            0,
            "产物追踪与索引",
        ),
    ]
    print(f"宿主 Hooks 协议冒烟 ｜ 仓库：{project}")
    print("=" * 76)
    failures = 0
    for event, payload, expected_exit, label in cases:
        code, parsed, stderr = _invoke(event, payload, project)
        ok = code == expected_exit and isinstance(parsed, dict) and bool(parsed)
        if event == "PreToolUse":
            # 宿主协议（Claude Code 风格）：PreToolUse 用 exit 0 + hookSpecificOutput
            # .permissionDecision="deny"，CLI 自己的硬阻断才是 exit 2。
            hook_output = parsed.get("hookSpecificOutput") or {}
            ok = ok and hook_output.get("permissionDecision") == "deny"
        if event == "SessionStart":
            ok = ok and parsed.get("continue") is not False
        failures += 0 if ok else 1
        print(f"  {'PASS' if ok else 'FAIL'} {event:<18} exit={code}（期望 {expected_exit}）｜ {label}")
        if not ok:
            print(f"       stdout={json.dumps(parsed, ensure_ascii=False)[:300]}")
            print(f"       stderr={stderr[:200]}")
    print("=" * 76)
    print(f"结果：{len(cases) - failures}/{len(cases)} 通过")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
