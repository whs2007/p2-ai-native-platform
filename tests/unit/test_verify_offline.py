"""scripts/verify_offline.py 的守卫单元测试。

全流程断网验证（真跑 demo）是分钟级的脚本行为，不在单测里跑；
这里只锁守卫本身的语义：非本机地址拒绝并记账，本机回环放行。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from scripts.verify_offline import _GUARD_TEMPLATE

_PROBE = """\
import json, socket
results = {}
for host in ("example.com", "127.0.0.1"):
    try:
        socket.getaddrinfo(host, 80)
        results[host] = "allowed"
    except ConnectionError as exc:
        results[host] = str(exc)
print(json.dumps(results))
"""


def _run_with_guard(tmp_path: Path) -> dict[str, str]:
    guard_dir = tmp_path / "guard"
    guard_dir.mkdir()
    (guard_dir / "sitecustomize.py").write_text(_GUARD_TEMPLATE, encoding="utf-8")
    report = guard_dir / "attempts.tsv"
    env = {
        "PYTHONPATH": str(guard_dir),
        "SPECFLOW_OFFLINE_GUARD_REPORT": str(report),
        "PYTHONIOENCODING": "utf-8",
    }
    proc = subprocess.run(
        [sys.executable, "-c", _PROBE], env=env, capture_output=True, text=True, encoding="utf-8"
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_guard_denies_external_and_allows_loopback(tmp_path: Path) -> None:
    results = _run_with_guard(tmp_path)
    assert "断网守卫" in results["example.com"]
    assert results["127.0.0.1"] == "allowed"


def test_guard_records_attempts_to_report(tmp_path: Path) -> None:
    _run_with_guard(tmp_path)
    report = tmp_path / "guard" / "attempts.tsv"
    lines = report.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert "getaddrinfo" in lines[0] and "example.com" in lines[0]
