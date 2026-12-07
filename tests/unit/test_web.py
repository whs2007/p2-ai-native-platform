"""Web 控制台：数据聚合 / 安全校验 / HTTP 冒烟。"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from specflow.config import Settings
from specflow.web import (
    build_cli_argv,
    build_run_argv,
    build_state_payload,
    list_trace_files,
    make_server,
    read_agent_events,
    read_artifact,
    read_trace,
    run_cli_events,
    run_stage_events,
)


def make_settings(tmp_path) -> Settings:
    return Settings.load(tmp_path, {"LLM_MODE": "mock"})


def test_state_payload_for_empty_project(tmp_path):
    settings = make_settings(tmp_path)
    payload = build_state_payload(settings)
    assert payload["initialized"] is False
    assert len(payload["stages"]) == 9
    assert payload["counts"]["artifacts"] == 0
    assert payload["mode"] == "mock"


def test_agent_events_summary(tmp_path):
    settings = make_settings(tmp_path)
    artifacts = Path(settings.artifacts_dir)
    artifacts.mkdir(parents=True, exist_ok=True)
    events = [
        {"round": 1, "role": "planner", "event": "plan_ready", "steps": 3},
        {"round": 1, "role": "verifier", "event": "fail", "passed": 2, "total": 3},
        {"round": 2, "role": "verifier", "event": "pass", "passed": 3, "total": 3},
    ]
    (artifacts / "tdd-report.jsonl").write_text(
        "\n".join(json.dumps(item) for item in events) + "\n", encoding="utf-8"
    )
    (artifacts / "tdd-report.md").write_text("---\nverdict: pass\n---\n", encoding="utf-8")
    payload = read_agent_events(settings)
    assert payload["summary"]["rounds"] == 2
    assert payload["summary"]["count"] == 3
    assert payload["summary"]["roles"] == {"planner": 1, "verifier": 2}
    assert payload["summary"]["verdict"] == "pass"


def test_run_command_allowlist(tmp_path):
    settings = make_settings(tmp_path)
    argv = build_run_argv(settings, "/project-init")
    assert argv[-2:] == ["run", "/project-init"]
    with pytest.raises(ValueError):
        build_run_argv(settings, "/rm -rf /")
    with pytest.raises(ValueError):
        build_run_argv(settings, "")


def test_terminal_cli_allowlist(tmp_path):
    settings = make_settings(tmp_path)
    argv = build_cli_argv(settings, "status --json")
    assert argv[-2:] == ["status", "--json"]
    assert build_cli_argv(settings, "--help")[-1] == "--help"
    with pytest.raises(ValueError):
        build_cli_argv(settings, "rm -rf /")
    events = list(run_cli_events(settings, "rm -rf /"))
    assert events and events[0]["type"] == "error"


def test_artifact_and_trace_path_safety(tmp_path):
    settings = make_settings(tmp_path)
    with pytest.raises(ValueError):
        read_artifact(settings, "../state.json")
    with pytest.raises(ValueError):
        read_trace(settings, "../evil.jsonl")
    with pytest.raises(ValueError):
        read_trace(settings, "notes.txt")


def test_http_server_smoke(tmp_path):
    settings = make_settings(tmp_path)
    server = make_server(settings, port=0)
    token = server.access_token
    headers = {"X-Specflow-Token": token}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def get(path: str, auth: bool = True):
        request = urllib.request.Request(base + path, headers=headers if auth else {})
        return urllib.request.urlopen(request, timeout=5)

    try:
        with get(f"/?token={token}") as response:
            html = response.read().decode("utf-8")
            assert "specflow_token=" in response.headers.get("Set-Cookie", "")
        assert response.status == 200 and "specflow" in html

        with get("/api/state") as response:
            payload = json.loads(response.read().decode("utf-8"))
        assert payload["project"] == str(tmp_path)

        with get("/api/health") as response:
            health = json.loads(response.read().decode("utf-8"))
        assert health["ok"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_web_api_requires_access_token(tmp_path):
    import urllib.error

    server = make_server(make_settings(tmp_path), port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(base + "/api/state", timeout=5)
        assert exc.value.code == 401
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_remote_bind_requires_explicit_opt_in(tmp_path):
    from specflow.errors import UsageError

    with pytest.raises(UsageError, match="allow-remote"):
        make_server(make_settings(tmp_path), host="0.0.0.0", port=0)
    server = make_server(make_settings(tmp_path), port=0, allow_remote=True)
    assert server.access_token
    server.server_close()


# ---------------------------------------------------------------------- #
# 安全加固：CSRF 双提交 / 安全响应头 / 限流 / 审计闭环 / 指标出口
# ---------------------------------------------------------------------- #
CSRF = {"X-Specflow-Request": "web-console"}


class _Server:
    """起一个真 HTTP 服务，返回 (base_url, token)；退出时清理。"""

    def __init__(self, settings: Settings) -> None:
        self.server = make_server(settings, port=0)
        self.token = self.server.access_token
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def auth(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {"X-Specflow-Token": self.token}
        headers.update(extra or {})
        return headers

    def post(self, path: str, extra: dict[str, str] | None = None, body: dict | None = None):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(body or {}).encode("utf-8"),
            headers=self.auth({"Content-Type": "application/json", **(extra or {})}),
            method="POST",
        )
        return urllib.request.urlopen(request, timeout=5)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def test_post_requires_csrf_header(tmp_path):
    import urllib.error

    from specflow import web as web_module

    web_module._rate_buckets.clear()
    srv = _Server(make_settings(tmp_path))
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            srv.post("/api/check")
        assert exc.value.code == 403

        with srv.post("/api/check", CSRF) as response:
            assert response.status == 200
    finally:
        srv.close()


def test_security_headers_present(tmp_path):
    srv = _Server(make_settings(tmp_path))
    try:
        request = urllib.request.Request(srv.base + "/api/health", headers=srv.auth())
        with urllib.request.urlopen(request, timeout=5) as response:
            headers = response.headers
        assert "frame-ancestors 'none'" in headers.get("Content-Security-Policy", "")
        assert headers.get("X-Content-Type-Options") == "nosniff"
        assert headers.get("X-Frame-Options") == "DENY"
        assert headers.get("Referrer-Policy") == "no-referrer"
    finally:
        srv.close()


def test_write_rate_limit_rejects_burst(tmp_path, monkeypatch):
    import urllib.error

    from specflow import web as web_module

    monkeypatch.setattr(web_module, "_RATE_CAPACITY", 2.0)
    monkeypatch.setattr(web_module, "_RATE_REFILL_PER_S", 0.0)
    web_module._rate_buckets.clear()

    srv = _Server(make_settings(tmp_path))
    try:
        srv.post("/api/check", CSRF)
        srv.post("/api/check", CSRF)
        with pytest.raises(urllib.error.HTTPError) as exc:
            srv.post("/api/check", CSRF)
        assert exc.value.code == 429
    finally:
        srv.close()
        web_module._rate_buckets.clear()


def test_metrics_endpoint_requires_token_and_exports_events(tmp_path):
    import urllib.error

    settings = Settings.load(tmp_path, {"LLM_MODE": "mock"})
    from specflow.observability import stage_events_path

    record = {"stage": "S1", "result": "ok", "duration_ms": 1500.0}
    target = stage_events_path(settings, stamp="20261108")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(record) + "\n", encoding="utf-8")

    srv = _Server(settings)
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(srv.base + "/metrics", timeout=5)
        assert exc.value.code == 401

        request = urllib.request.Request(srv.base + "/metrics", headers=srv.auth())
        with urllib.request.urlopen(request, timeout=5) as response:
            body = response.read().decode("utf-8")
            assert response.headers.get("Content-Type", "").startswith("text/plain")
        assert 'specflow_stage_runs_total{stage="S1",result="ok"} 1' in body
        assert 'specflow_stage_duration_seconds_sum{stage="S1"} 1.500000' in body
    finally:
        srv.close()


def test_gate_action_is_written_to_audit_chain(tmp_path):
    """Web 上的审批动作必须进防篡改链（审计 P1：控制台绕过审计）。"""
    import urllib.error

    from specflow.enterprise.audit import AuditLog

    settings = Settings.load(tmp_path, {"LLM_MODE": "mock", "SPECFLOW_ENTERPRISE": "1"})
    srv = _Server(settings)
    try:
        request = urllib.request.Request(
            srv.base + "/api/gate",
            data=json.dumps({"name": "design", "action": "approve"}).encode("utf-8"),
            headers=srv.auth({"Content-Type": "application/json", **CSRF}),
            method="POST",
        )
        try:
            urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError:
            pass  # 没有可批准的产物时会 400，但审计意图仍应落链
    finally:
        srv.close()

    chain = AuditLog.from_settings(settings)
    assert chain.enabled is True
    actions = [event.get("action") for event in chain.iter_events()]
    assert "web.gate" in actions
    assert chain.verify()["ok"] is True


# --------------------------------------------------------------------------- #
# 覆盖率补口（2026-12-07）：安全边界与成功路径此前无测
# --------------------------------------------------------------------------- #
def test_run_argv_preserves_quoted_argument_with_spaces(tmp_path):
    """引号内的空格参数不能被拼平。

    原先用 `" ".join(words)` 重新拼成一个字符串，`/prd-input "docs/a b.md"`
    传给子进程后只剩一个元素，`specflow run` 再 split 一次就断成两段路径。
    """
    settings = make_settings(tmp_path)
    argv = build_run_argv(settings, '/prd-input "docs/prd/visit import.md"')
    assert argv[-2:] == ["/prd-input", "docs/prd/visit import.md"]

    assert build_run_argv(settings, "/project-init")[-1] == "/project-init"
    multi = build_run_argv(settings, "/prd-input docs/a.md --task T1")
    assert multi[-4:] == ["/prd-input", "docs/a.md", "--task", "T1"]


def test_terminal_help_aliases(tmp_path):
    settings = make_settings(tmp_path)
    assert build_cli_argv(settings, "help")[-2:] == ["specflow", "--help"]
    assert build_cli_argv(settings, "?")[-2:] == ["specflow", "--help"]


def test_trace_listing_and_reading(tmp_path):
    settings = make_settings(tmp_path)
    assert list_trace_files(settings) == []  # 目录不存在时是空列表，不是异常

    traces = Path(settings.traces_dir)
    traces.mkdir(parents=True, exist_ok=True)
    (traces / "a.jsonl").write_text('{"seq": 1}\n\n{"seq": 2}\nnot-json\n', encoding="utf-8")
    (traces / "b.jsonl").write_text('{"seq": 3}\n', encoding="utf-8")

    items = list_trace_files(settings)
    assert {item["name"] for item in items} == {"a.jsonl", "b.jsonl"}
    assert all(item["size"] > 0 for item in items)

    payload = read_trace(settings, "a.jsonl")
    assert payload["name"] == "a.jsonl"
    assert payload["events"][0] == {"seq": 1}
    assert payload["events"][-1] == {"raw": "not-json"}  # 坏行留原文而不是炸掉
    assert len(payload["events"]) == 3  # 空行跳过

    assert len(read_trace(settings, "a.jsonl", limit=2)["events"]) == 2

    with pytest.raises(FileNotFoundError):
        read_trace(settings, "missing.jsonl")
    with pytest.raises(ValueError):
        read_trace(settings, "sub/a.jsonl")


def test_artifact_read_success(tmp_path):
    from specflow.artifacts.store import ArtifactStore

    settings = make_settings(tmp_path)
    body = "# 技术方案 — demo\n\n## 1 选型对比\n\n用标准库 csv。\n\n## 2 模块改动\n\n改 importer。\n"
    ArtifactStore(settings).save("design.md", body, stage="S3", owner="tester")

    payload = read_artifact(settings, "design.md")
    assert payload["name"] == "design.md"
    assert payload["meta"]["stage"] == "S3"
    assert "选型对比" in payload["body"]
    assert payload["hash"]

    with pytest.raises(FileNotFoundError):
        read_artifact(settings, "nope.md")


def test_run_stage_events_reports_unknown_command(tmp_path):
    settings = make_settings(tmp_path)
    events = list(run_stage_events(settings, "/rm -rf /"))
    assert events and events[0]["type"] == "error"
    assert "未知阶段命令" in events[0]["message"]


def test_run_stage_events_kills_child_when_consumer_stops_early(tmp_path, monkeypatch):
    """浏览器断开 SSE 时必须收掉子进程，不能留它在后台跑完。

    此前 finally 只 close stdout，阶段命令会继续跑完并占着仓库锁，
    而控制台已经显示「已断开」。
    """
    import specflow.web as web_mod

    settings = make_settings(tmp_path)
    marker = tmp_path / "child_finished.txt"
    script = (
        "import pathlib,time;"
        "print('started',flush=True);"
        "time.sleep(2);"
        f"pathlib.Path({marker.as_posix()!r}).write_text('done')"
    )
    monkeypatch.setattr(web_mod, "build_run_argv", lambda *_args, **_kwargs: [sys.executable, "-c", script])

    events = run_stage_events(settings, "/project-init")
    assert next(events)["type"] == "start"
    log_event = next(events)
    assert log_event["type"] == "log" and "started" in log_event["line"]

    events.close()  # 模拟客户端断开
    time.sleep(3)
    assert not marker.exists(), "断开后子进程仍跑完了，说明没被收掉"


def test_state_payload_survives_broken_stage_table(tmp_path, monkeypatch):
    """阶段表加载失败时降级为空骨架，而不是让控制台整体 500。"""
    import specflow.engine.stages as stages_mod
    from specflow.errors import SpecflowError

    settings = make_settings(tmp_path)

    def boom(*_args, **_kwargs):
        raise SpecflowError("SKILL.md 缺失")

    monkeypatch.setattr(stages_mod, "load_stages", boom)
    payload = build_state_payload(settings)
    assert payload["initialized"] is False
    assert payload["stages"] == []
    assert payload["commands"] == []


def test_run_cli_events_streams_real_command(tmp_path):
    """终端模式真起一次子进程：start → log* → done。

    这是控制台「跑命令并流式回显」的骨架，此前只有白名单拒绝的 error 分支有测。
    """
    settings = make_settings(tmp_path)
    events = list(run_cli_events(settings, "--version"))
    assert events[0]["type"] == "start"
    assert events[0]["cwd"] == str(settings.project_dir)
    assert events[-1]["type"] == "done"
    assert events[-1]["code"] == 0
    assert any(item["type"] == "log" and item["line"].strip() for item in events[1:-1])


def test_run_cli_events_passes_through_exit_code(tmp_path):
    """子进程退出码原样透传：未初始化的 status 会报缺失产物并返回 2。

    控制台靠这个码判断成败，兜成 0 就等于「红了也显示绿」。
    """
    settings = make_settings(tmp_path)
    events = list(run_cli_events(settings, "status"))
    assert events[-1]["type"] == "done"
    assert events[-1]["code"] == 2
    assert any(item["type"] == "log" and "缺失" in item["line"] for item in events[1:-1])


def test_http_read_endpoints_and_path_traversal(tmp_path):
    """只读端点：traces / trace / artifact / agents 的成功路径 + 400/404。

    这些端点决定控制台能不能看产物与日志；路径穿越必须在 HTTP 层就被拒成 400，
    不能靠下游异常冒成 500。
    """
    import urllib.error

    from specflow import web as web_module
    from specflow.artifacts.store import ArtifactStore

    web_module._rate_buckets.clear()
    settings = make_settings(tmp_path)
    ArtifactStore(settings).save(
        "design.md", "# 技术方案\n\n## 1 选型\n\n用标准库。\n", stage="S3", owner="tester"
    )
    traces = Path(settings.traces_dir)
    traces.mkdir(parents=True, exist_ok=True)
    (traces / "run.jsonl").write_text('{"seq": 1}\n', encoding="utf-8")

    srv = _Server(settings)

    def get(path: str):
        request = urllib.request.Request(srv.base + path, headers=srv.auth())
        return urllib.request.urlopen(request, timeout=5)

    try:
        with get("/api/traces") as response:
            data = json.loads(response.read().decode("utf-8"))
        assert [item["name"] for item in data["traces"]] == ["run.jsonl"]

        with get("/api/trace?name=run.jsonl") as response:
            data = json.loads(response.read().decode("utf-8"))
        assert data["events"] == [{"seq": 1}]

        with get("/api/artifact?name=design.md") as response:
            data = json.loads(response.read().decode("utf-8"))
        assert data["name"] == "design.md" and "选型" in data["body"]

        with get("/api/agents") as response:
            assert json.loads(response.read().decode("utf-8"))["summary"]["count"] == 0

        for path in (
            "/api/artifact",  # 缺 name
            "/api/artifact?name=../state.json",  # 穿越
            "/api/trace?name=../evil.jsonl",  # 穿越
        ):
            with pytest.raises(urllib.error.HTTPError) as exc:
                get(path)
            assert exc.value.code == 400, path

        with pytest.raises(urllib.error.HTTPError) as exc:
            get("/api/nope")
        assert exc.value.code == 404
    finally:
        srv.close()


def test_sse_classifies_connection_abort_as_aborted_not_error(tmp_path, monkeypatch):
    """客户端断开（含 Windows 常见的 ConnectionAbortedError）应记 aborted，
    不能落进通用 except 被误记成 error 污染审计；报错事件发不出去也别二次炸。"""
    from specflow.web import Handler

    class _BrokenPipe:
        def __init__(self, exc: Exception | None) -> None:
            self._exc = exc
            self.written: list[str] = []

        def write(self, data: bytes) -> int:
            if self._exc is not None:
                raise self._exc
            self.written.append(data.decode("utf-8"))
            return len(data)

        def flush(self) -> None:
            return None

    def _make(exc: Exception | None):
        fake = Handler.__new__(Handler)
        fake.settings = make_settings(tmp_path)
        fake.wfile = _BrokenPipe(exc)
        captured: list[dict] = []

        def audit(action, *, outcome, resource, detail=None):
            captured.append({"action": action, "outcome": outcome})

        fake._audit_result = audit  # type: ignore[method-assign]
        # 桩掉 HTTP 响应机制：_sse 只需要往 wfile 写事件
        fake.log_message = lambda *a, **k: None  # type: ignore[method-assign]
        fake.send_response = lambda *a, **k: None  # type: ignore[method-assign]
        fake.send_header = lambda *a, **k: None  # type: ignore[method-assign]
        fake.end_headers = lambda: None  # type: ignore[method-assign]
        return fake, captured

    def runner(settings, command_line):
        yield {"type": "log", "line": "hi"}
        if command_line == "boom":
            raise RuntimeError("阶段炸了")

    # 1) Windows 断连形态：ConnectionAbortedError → aborted
    fake, captured = _make(ConnectionAbortedError())
    Handler._sse(fake, "normal", runner, audit_action="web.run", audit_resource="stage:normal")
    assert captured == [{"action": "web.run", "outcome": "aborted"}]

    # 2) 真异常 + 连接还活着：outcome=error，且错误事件已发出
    fake, captured = _make(None)
    Handler._sse(fake, "boom", runner, audit_action="web.run", audit_resource="stage:boom")
    assert captured == [{"action": "web.run", "outcome": "error"}]
    assert any('"type": "error"' in line for line in fake.wfile.written)

    # 3) 真异常 + 连接已断：报错事件发送失败不吞审计、不再抛
    fake, captured = _make(OSError("连接已死"))
    Handler._sse(fake, "boom", runner, audit_action="web.run", audit_resource="stage:boom")
    assert captured == [{"action": "web.run", "outcome": "error"}]
