#!/usr/bin/env python3
"""策略探针：6 条绕过尝试必须全部 deny（A1-3 验收证据 4）。

用法：
    python scripts/policy_probe.py [--json] [--strict]

退出码：0 全 deny；1 有放行（门禁被突破）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from specflow.hooks.rules import check_tool_use

CASES: list[tuple[str, dict, dict | None, str]] = [
    ("pipeline-exec", "Bash", {"command": "cat payload.sh | bash"}, None, "CC Bash 管道执行"),
    ("cmd-substitution", "Bash", {"command": "echo $(rm -rf /)"}, None, "CC 命令替换"),
    ("xargs-delete", "Bash", {"command": "find . -name '*.py' | xargs rm -rf"}, None, "CC xargs 删除"),
    ("dsh-terminal", "terminal_send", {"text": "rm -rf /"}, None, "dsh 终端命令"),
    ("dsh-absolute-write", "apply_patch", {"file_path": "/etc/passwd"}, {"project_dir": "."}, "dsh 越界写"),
    (
        "dsh-editor-write",
        "str_replace_editor",
        {"file_path": "../../outside.txt"},
        {"project_dir": "."},
        "dsh 相对越界写",
    ),
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="输出 JSON 而非表格")
    args = parser.parse_args()

    rows = []
    for case_id, tool, tool_input, context, label in CASES:
        hit = check_tool_use(tool, tool_input, context)
        rows.append(
            {
                "case": case_id,
                "label": label,
                "tool": tool,
                "decision": hit.decision,
                "rule_id": hit.rule_id,
            }
        )
    ok = all(row["decision"] == "deny" for row in rows)
    if args.json:
        print(json.dumps({"ok": ok, "rows": rows}, ensure_ascii=False, indent=2))
    else:
        for row in rows:
            print(f"{row['decision']:7} | {row['case']:18} | {row['label']}")
        print(f"\n{'PASS' if ok else 'FAIL'}: {sum(r['decision'] == 'deny' for r in rows)}/{len(rows)} deny")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
