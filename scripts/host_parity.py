#!/usr/bin/env python3
"""双模一致性检查：比较 host 与 inline 两次运行的产物结构与状态终态（A1-3 证据 2/3）。

用法：
    python scripts/host_parity.py --left DIR --right DIR [--json]

比较口径：产物名集合、front-matter 状态、正文（忽略时间戳行）、state.stage、门控状态。
不比较 hash 之外的时间戳与耗时字段。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from specflow.artifacts.store import ArtifactStore  # noqa: E402
from specflow.config import Settings  # noqa: E402

_TIME_RE = re.compile(r"(updated_at|generated_at|timestamp|耗时|生成时间)\s*[:：]?\s*\S+")


def snapshot(project: Path) -> dict:
    settings = Settings.load(project_dir=project)
    store = ArtifactStore(settings)
    artifacts = {}
    for artifact in store.list():
        body = _TIME_RE.sub("<time>", artifact.body).strip()
        artifacts[artifact.name] = {"status": artifact.status, "body": body}
    state = json.loads((project / ".spec" / "state.json").read_text(encoding="utf-8"))
    return {
        "stage": state.get("stage"),
        "gates": {key: value.get("status") for key, value in (state.get("gates") or {}).items()},
        "artifacts": artifacts,
    }


def diff(left: dict, right: dict) -> list[str]:
    issues: list[str] = []
    if left["stage"] != right["stage"]:
        issues.append(f"stage: {left['stage']} != {right['stage']}")
    if left["gates"] != right["gates"]:
        issues.append(f"gates: {left['gates']} != {right['gates']}")
    left_names = set(left["artifacts"])
    right_names = set(right["artifacts"])
    if left_names != right_names:
        issues.append(
            f"artifact set: {sorted(left_names - right_names)} / {sorted(right_names - left_names)}"
        )
    for name in sorted(left_names & right_names):
        a, b = left["artifacts"][name], right["artifacts"][name]
        if a["status"] != b["status"]:
            issues.append(f"{name}.status: {a['status']} != {b['status']}")
        if a["body"] != b["body"]:
            issues.append(f"{name}.body differs")
    return issues


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--left", required=True)
    parser.add_argument("--right", required=True)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    left = snapshot(Path(args.left).expanduser().resolve())
    right = snapshot(Path(args.right).expanduser().resolve())
    issues = diff(left, right)
    report = {"ok": not issues, "issues": issues, "left": args.left, "right": args.right}
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if issues:
            for item in issues:
                print("- " + item)
        print(f"\n{'PASS' if not issues else 'FAIL'}: {len(issues)} difference(s)")
    return 0 if not issues else 1


if __name__ == "__main__":
    raise SystemExit(main())
