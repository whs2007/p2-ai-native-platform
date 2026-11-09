"""端到端：`SPECFLOW_ENTERPRISE=1` 全流程。

验证生产级属性确实落在真实流水线上：审批被 RBAC 放行并写审计、
平台调用走弹性代理、CI 作业有状态机、审计链可独立校验、组织库可回灌。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_enterprise_demo_end_to_end(tmp_path: Path) -> None:
    workdir = tmp_path / "demo-repo"
    env = os.environ.copy()
    env.update(
        {
            "PYTHONPATH": str(ROOT) + os.pathsep + env.get("PYTHONPATH", ""),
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
            "--enterprise",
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
    assert "企业级工程证据" in output
    assert "审计链：" in output and "事件分布：" in output
    assert "queued→running→passed" in output

    spec = workdir / ".spec"
    chain = spec / "audit" / "chain.jsonl"
    assert chain.is_file()
    events = [json.loads(line) for line in chain.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(events) >= 10
    actions = {event["action"] for event in events}
    assert {
        "rbac.authorize",
        "rbac.identity",
        "gate.approve",
        "job.transition",
        "platform.rpc_call",
    } <= actions
    assert [event["seq"] for event in events] == list(range(1, len(events) + 1))

    from specflow.enterprise.audit import AuditLog

    assert AuditLog(spec / "audit").verify()["ok"] is True

    jobs = list((spec / "enterprise" / "jobs").glob("JOB-*.json"))
    assert jobs
    job = json.loads(jobs[0].read_text(encoding="utf-8"))
    assert job["state"] == "passed"
    assert [item["to"] for item in job["history"]] == ["queued", "running", "passed"]

    tokens = json.loads((spec / "enterprise" / "tokens.json").read_text(encoding="utf-8"))
    assert tokens["active_kid"] and tokens["keys"]
    identity = json.loads((spec / "platform" / "identity.json").read_text(encoding="utf-8"))
    assert identity["jti"].startswith("jti-") and identity["kid"] == tokens["active_kid"]

    idem = json.loads((spec / "enterprise" / "idempotency.json").read_text(encoding="utf-8"))
    assert len(idem) >= 3
    assert (spec / "org" / "rules.jsonl").is_file()
