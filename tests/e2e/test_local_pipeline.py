"""端到端：`PLATFORM_MODE=local` 全流程（真跑 CI / 真发 staging RPC / 组织库回灌）。

这是与 mock 演示并列的第二条可演示路径：LLM 仍用离线 mock 保证确定性，
但所有平台证据都来自真实执行，而不是查表返回的假数据。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_local_demo_end_to_end(tmp_path: Path) -> None:
    workdir = tmp_path / "demo-repo"
    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": str(ROOT) + os.pathsep + env.get("PYTHONPATH", ""),
            "SPECFLOW_ORG_DIR": str(tmp_path / "org"),
            "LLM_MODE": "mock",
            "SPECFLOW_OWNER": "lin.xu",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    proc = subprocess.run(
        [
            sys.executable,
            "scripts/demo.py",
            "--mode",
            "mock",
            "--platform",
            "local",
            "--reset",
            "--workdir",
            str(workdir),
        ],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=420,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout[-4000:]}\nstderr:\n{proc.stderr[-1500:]}"
    output = proc.stdout
    assert "演示完成" in output
    assert "CI RUN-" in output and "ast-parse=passed" in output
    assert "qa-report.md(approved" in output
    assert "组织库 +" in output

    qa = workdir / ".spec" / "artifacts" / "qa-report.md"
    assert qa.is_file() and "verdict = pass" in qa.read_text(encoding="utf-8")
    runs = list((workdir / ".spec" / "platform" / "pipeline-runs").glob("*/job.json"))
    assert runs and "passed" in runs[0].read_text(encoding="utf-8")
    org_rules = tmp_path / "org" / "rules.jsonl"
    assert org_rules.is_file() and org_rules.read_text(encoding="utf-8").strip()

    # S7 的变更清单必须由 S5 实跑文件锚定：先有 tdd-report 里的 files，
    # 才有 archive-record 首行的「实跑写入」。这条链断了就会退回「模型自由叙述」。
    tdd = (workdir / ".spec" / "artifacts" / "tdd-report.md").read_text(encoding="utf-8")
    assert '"files"' in tdd
    archive = (workdir / ".spec" / "artifacts" / "archive-record.md").read_text(encoding="utf-8")
    section = archive.split("## 4 变更清单", 1)[1]
    assert section.lstrip().startswith("实跑写入：`"), section[:200]
    assert '"actual_files"' in archive
