"""平台契约黑盒检查：对任意 base-url 验证 12 端点，而不是只测内置实现。

这里的 `stub_server` 只是「一个符合契约的实现」；同一套 `run_conformance`
可以指向第三方网关，因此测的是规范本身能否被独立验证。
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from specflow.platforms.conformance import run_conformance
from specflow.platforms.stub_server import make_server

TOKEN = "dev-token"


@contextmanager
def running_stub(token: str = TOKEN):
    server = make_server(port=0, token=token)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_full_contract_passes_against_a_conforming_implementation() -> None:
    with running_stub() as base_url:
        report = run_conformance(base_url, TOKEN)
    assert report.failed == 0
    assert report.skipped == 0
    assert report.passed == 16
    assert report.is_ok() is True
    assert report.mode == "full"
    assert any(item.name == "path_traversal_rejected" and item.status == "PASS" for item in report.checks)


def test_quick_preflight_is_readonly() -> None:
    with running_stub() as base_url:
        report = run_conformance(base_url, TOKEN, quick=True)
    assert report.mode == "preflight"
    assert report.passed == 4 and report.failed == 0
    names = {item.name for item in report.checks}
    assert "pipeline_trigger" not in names
    assert "feature_create" not in names


def test_wrong_token_is_reported_as_failure() -> None:
    with running_stub() as base_url:
        report = run_conformance(base_url, "wrong-token")
    assert report.failed > 0
    assert report.is_ok() is False
    assert any(item.name == "auth_guard_no_token" and item.status == "PASS" for item in report.checks)


def test_live_preflight_fails_fast_on_broken_gateway(tmp_path: Path) -> None:
    """`SPECFLOW_PLATFORM_PREFLIGHT=1` 时，对端不合契约必须在构造阶段拦住。"""
    from specflow.config import Settings
    from specflow.errors import PlatformError
    from specflow.platforms import get_platform

    with running_stub() as base_url:
        settings = Settings.load(
            project_dir=tmp_path,
            overrides={
                "LLM_MODE": "mock",
                "PLATFORM_MODE": "live",
                "PLATFORM_BASE_URL": base_url,
                "PLATFORM_TOKEN": "wrong-token",
                "SPECFLOW_PLATFORM_PREFLIGHT": "1",
            },
        )
        with pytest.raises(PlatformError, match="预检未通过"):
            get_platform(settings)


def test_report_json_is_machine_readable() -> None:
    with running_stub() as base_url:
        payload: dict[str, Any] = run_conformance(base_url, TOKEN, quick=True).as_dict()
    assert set(payload) >= {
        "base_url",
        "mode",
        "contract_version",
        "passed",
        "failed",
        "skipped",
        "ok",
        "checks",
    }
    assert payload["ok"] is True
    assert json.dumps(payload, ensure_ascii=False)


def test_cli_self_test_exits_zero_with_json() -> None:
    script = Path(__file__).resolve().parents[2] / "scripts" / "platform_conformance.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--self-test", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["failed"] == 0 and payload["skipped"] == 0


@pytest.mark.parametrize("flag", ["--self-test"])
def test_cli_quick_mode(flag: str) -> None:
    script = Path(__file__).resolve().parents[2] / "scripts" / "platform_conformance.py"
    proc = subprocess.run(
        [sys.executable, str(script), flag, "--quick"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "preflight" in proc.stdout
