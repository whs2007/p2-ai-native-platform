#!/usr/bin/env python3
"""注入预算报告：真实启动两个 hook 子进程，量化每次注入的 token（A1-3 证据 5）。

用法：
    python scripts/inject_report.py [--project DIR] [--budget 900] [--json]

未给 --project 时会创建临时仓库并跑 `specflow init`；给了则使用已有仓库。
报告写入 <project>/.spec/reports/inject-report.json。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from specflow.util import estimate_tokens  # noqa: E402

PAYLOADS = {
    "SessionStart": {
        "session_id": "inject-probe",
        "hook_event_name": "SessionStart",
        "source": "startup",
    },
    "UserPromptSubmit": {
        "session_id": "inject-probe",
        "hook_event_name": "UserPromptSubmit",
        "prompt": "帮我看一下当前阶段和门控状态",
    },
}


def run_hook(event: str, payload: dict, project: Path) -> dict:
    full = dict(payload)
    full["cwd"] = str(project)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["SPECFLOW_PROJECT_DIR"] = str(project)
    proc = subprocess.run(
        [sys.executable, "-m", "specflow", "hook", event],
        input=json.dumps(full, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        cwd=str(ROOT),
        env=env,
        timeout=30,
    )
    data = json.loads(proc.stdout.decode("utf-8", errors="replace"))
    output = data.get("hookSpecificOutput") or {}
    context = str(output.get("additionalContext") or "")
    return {
        "event": event,
        "exit_code": proc.returncode,
        "continue": bool(data.get("continue")),
        "context_chars": len(context),
        "context_tokens": estimate_tokens(context),
        "declared_tokens": int((data.get("specflow") or {}).get("context_tokens") or 0),
    }


_TEMP_KEEP: tempfile.TemporaryDirectory[str] | None = None


def main() -> int:
    global _TEMP_KEEP
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default=None, help="已初始化的目标仓库；缺省时用临时仓库")
    parser.add_argument("--budget", type=int, default=900, help="单次注入 token 预算")
    parser.add_argument("--json", action="store_true", help="只输出 JSON")
    args = parser.parse_args()

    temp: tempfile.TemporaryDirectory[str] | None = None
    if args.project:
        project = Path(args.project).expanduser().resolve()
    else:
        temp = tempfile.TemporaryDirectory(prefix="specflow-inject-")
        # 保持引用到进程结束：否则 main 返回后目录被清理，报告跟着消失
        # （实测踩过：报告路径打印出来但文件已不存在）。
        _TEMP_KEEP = temp
        project = Path(temp.name) / "repo"
        project.mkdir(parents=True)
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        subprocess.run(
            [sys.executable, "-m", "specflow", "init", "--target", str(project)],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            timeout=60,
            check=True,
        )

    rows = [run_hook(event, payload, project) for event, payload in PAYLOADS.items()]
    ok = all(row["context_tokens"] <= args.budget and row["continue"] for row in rows)
    report = {
        "ok": ok,
        "budget": args.budget,
        "project": str(project),
        "rows": rows,
    }

    reports_dir = project / ".spec" / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    (reports_dir / "inject-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for row in rows:
            print(
                f"{row['event']:18} | {row['context_tokens']:4} tokens | "
                f"{row['context_chars']:5} chars | exit {row['exit_code']}"
            )
        print(f"\n{'PASS' if ok else 'FAIL'}: 预算 {args.budget} tokens/次")
        print(f"报告：{reports_dir / 'inject-report.json'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
