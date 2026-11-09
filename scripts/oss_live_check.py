#!/usr/bin/env python3
"""真实 GitHub Actions 联调（仅 CI 手动 job / 本地显式执行时调用）。

做三件只读或可审计的事，绝不写死任何结果：

1. 用真实 PAT 调 `GET /user`，确认身份来自 GitHub OAuth 而不是自签令牌；
2. `workflow_dispatch` 真触发 `oss-smoke.yml`，拿到真实 run_id；
3. 轮询 `GET /actions/runs/{id}` 直到终态，把 run_id / URL / 结论打成 JSON 报告。

凭证全部来自环境变量；没有任何 secret 时脚本直接失败，不会「演示一遍假的」。
本脚本**不调用 staging RPC**：staging 端点由使用者按 docs/18 §4 自行配置。

用法::

    python scripts/oss_live_check.py --branch main --wait-attempts 20 --interval 5 --json

退出码：0 run 成功；2 run 失败 / 未达终态 / 凭证缺失；1 运行错误。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from specflow.config import Settings
from specflow.platforms.oss import OssPlatform


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="真实 GitHub Actions 联调")
    parser.add_argument("--branch", default="main", help="dispatch 的 ref")
    parser.add_argument("--wait-attempts", type=int, default=20, help="轮询次数上限")
    parser.add_argument("--interval", type=float, default=5.0, help="轮询间隔（秒）")
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    args = parser.parse_args(argv)

    report: dict[str, Any] = {
        "mode": "oss-live",
        "ok": False,
        "repo": "",
        "identity": {},
        "run": {},
        "final_status": {},
        "note": "真实 run 证据以 GitHub Actions 控制台为准；本报告只是轮询结果",
    }
    try:
        settings = Settings.load()
        if settings.platform_mode != "oss":
            raise RuntimeError(f"需要 PLATFORM_MODE=oss，当前 {settings.platform_mode}")
        platform = OssPlatform(settings)
        report["repo"] = settings.oss_github_repo
        identity = platform.whoami()
        report["identity"] = {
            "name": identity["name"],
            "source": identity["source"],
            "authenticated": identity["authenticated"],
        }
        run = platform.pipeline_trigger(args.branch)
        report["run"] = {key: run.get(key) for key in ("run_id", "branch", "url", "source")}
        status: dict[str, Any] = {}
        for attempt in range(max(1, args.wait_attempts)):
            status = platform.pipeline_status(str(run["run_id"]))
            if status["status"] != "running":
                break
            if attempt + 1 < args.wait_attempts:
                time.sleep(max(0.0, args.interval))
        report["final_status"] = status
        report["ok"] = bool(status) and status.get("status") == "passed"
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f"[FAIL] {report['error']}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"身份：{report['identity'].get('name')} ({report['identity'].get('source')})")
        print(f"run：{report['run'].get('run_id')} {report['run'].get('url')}")
        print(f"结论：{report['final_status'].get('status')}")
    return 0 if report["ok"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
