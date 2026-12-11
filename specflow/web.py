"""`specflow web`：本地 Web 控制台（零第三方依赖，仅标准库）。

功能：
- 展示流水线阶段 / 门控 / 产物 / Trace / 校验问题（只读聚合自 `.spec/`）。
- 执行阶段命令（子进程跑 `specflow run ...`，SSE 实时日志）。
- 人工门控 approve/reject/supersede/revise、初始化、自检。

安全：默认只绑定 127.0.0.1；绑定其它地址必须显式 `--allow-remote`；启动时生成
一次性访问令牌（写进 URL + HttpOnly Cookie），所有 API 请求校验令牌；阶段命令走
白名单校验；产物 / Trace 读取做路径穿越防护。
"""

from __future__ import annotations

import argparse
import contextlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import shlex
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Iterator
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

from specflow import __version__
from specflow.config import Settings
from specflow.errors import SpecflowError, UsageError

_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

#: CSRF 双提交：改变状态的操作必须带这个自定义头。
#: 跨站在没有 CORS 预检许可的情况下无法给 fetch 附加自定义头，因此「带头」本身即证明调用来自
#: 同源脚本，而不是别的站点借浏览器自动携带 Cookie 发起的请求。
_CSRF_HEADER = "X-Specflow-Request"
_CSRF_VALUE = "web-console"

#: 安全响应头。CSP 必须保留 'unsafe-inline'：控制台是单文件页面，脚本与样式都是内联的。
_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'none'; "
        "form-action 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}

#: 写操作限流：每个客户端 IP 的令牌桶（容量 / 每秒补充）。防止误点、脚本刷、以及
#: 「一次操作触发多次审计写入」把磁盘打满。
_RATE_CAPACITY = 10.0
_RATE_REFILL_PER_S = 1.0
_rate_lock = threading.Lock()
_rate_buckets: dict[str, tuple[float, float]] = {}  # ip -> (tokens, last_ts)

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "web_static"
_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


# --------------------------------------------------------------------------- #
# 数据聚合
# --------------------------------------------------------------------------- #
def build_state_payload(settings: Settings, *, check: bool = False) -> dict[str, Any]:
    from specflow.engine.stages import load_stages
    from specflow.engine.status import collect_status

    state_exists = settings.state_path.exists()
    report = collect_status(settings, check=check) if state_exists else _empty_report(settings)
    traces = list_trace_files(settings)
    commands: list[dict[str, Any]] = []
    try:
        for command, stage in load_stages(settings.skills_dir).items():
            commands.append(
                {
                    "command": command,
                    "stage": stage.id,
                    "title": stage.title,
                    "gate": stage.human_gate,
                }
            )
    except SpecflowError:
        commands = []

    counts = {
        "stages": len(report.get("stages") or []),
        "artifacts": len(report.get("artifacts") or []),
        "approved": sum(1 for item in (report.get("artifacts") or []) if item.get("status") == "approved"),
        "problems": len(report.get("problems") or []),
        "traces": len(traces),
    }
    return {
        "specflow_version": __version__,
        "project": str(settings.project_dir),
        "initialized": state_exists,
        "mode": settings.effective_llm_mode,
        "model": settings.llm_model,
        "owner": settings.owner,
        "stage": report.get("stage"),
        "needs_human": report.get("needs_human", False),
        "ok": report.get("ok", False),
        "stages": report.get("stages") or [],
        "gates": report.get("gates") or {},
        "artifacts": report.get("artifacts") or [],
        "problems": report.get("problems") or [],
        "commands": commands,
        "counts": counts,
        "traces": traces,
        "checked": check,
    }


def read_agent_events(settings: Settings, *, limit: int = 500) -> dict[str, Any]:
    """读取 TDD 四角色事件（`.spec/artifacts/tdd-report.jsonl`）。"""
    path = Path(settings.artifacts_dir) / "tdd-report.jsonl"
    events: list[dict[str, Any]] = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                events.append(item)
    events = events[-limit:]
    roles: dict[str, int] = {}
    for event in events:
        role = str(event.get("role") or "?")
        roles[role] = roles.get(role, 0) + 1
    rounds = max((int(event.get("round") or 0) for event in events), default=0)
    verdict = None
    report = Path(settings.artifacts_dir) / "tdd-report.md"
    if report.is_file():
        match = re.search(r"^verdict:\s*(\w+)", report.read_text(encoding="utf-8", errors="replace"), re.M)
        verdict = match.group(1) if match else None
    return {
        "ok": True,
        "path": ".spec/artifacts/tdd-report.jsonl",
        "events": events,
        "summary": {
            "count": len(events),
            "rounds": rounds,
            "roles": roles,
            "verdict": verdict,
        },
    }


def _empty_report(settings: Settings) -> dict[str, Any]:
    """未初始化时的只读骨架：不触发 StateStore.load（它会写 state.json）。"""
    from specflow.engine.stages import load_stages

    rows: list[dict[str, Any]] = []
    try:
        for index, (command, stage) in enumerate(load_stages(settings.skills_dir).items()):
            rows.append(
                {
                    "stage": stage.id,
                    "command": command,
                    "title": stage.title,
                    "current": index == 0,
                    "reached": False,
                    "produced": [],
                    "gate": (
                        {"name": stage.human_gate, "status": "pending", "by": None, "note": None}
                        if stage.human_gate
                        else None
                    ),
                }
            )
    except SpecflowError:
        rows = []
    return {
        "ok": True,
        "stage": "S0A",
        "owner": settings.owner,
        "needs_human": False,
        "stages": rows,
        "gates": {},
        "artifacts": [],
        "problems": [],
        "checked": False,
    }


def list_trace_files(settings: Settings) -> list[dict[str, Any]]:
    if not settings.traces_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in settings.traces_dir.glob("*.jsonl"):
        try:
            stat = path.stat()
        except OSError:
            continue
        items.append({"name": path.name, "size": stat.st_size, "mtime": int(stat.st_mtime)})
    items.sort(key=lambda item: item["mtime"], reverse=True)
    return items


def safe_trace_name(name: str) -> str:
    candidate = Path(name).name
    if candidate != name or not candidate.endswith(".jsonl"):
        raise ValueError("非法 trace 文件名")
    return candidate


def read_trace(settings: Settings, name: str, *, limit: int = 500) -> dict[str, Any]:
    filename = safe_trace_name(name)
    path = (settings.traces_dir / filename).resolve()
    if settings.traces_dir.resolve() not in path.parents:
        raise ValueError("非法 trace 路径")
    if not path.is_file():
        raise FileNotFoundError(filename)
    events: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            events.append({"raw": line})
        if len(events) >= limit:
            break
    return {"name": filename, "events": events}


def read_artifact(settings: Settings, name: str) -> dict[str, Any]:
    from specflow.artifacts.store import ArtifactStore

    if "/" in name or "\\" in name or ".." in name:
        raise ValueError("非法产物名")
    store = ArtifactStore(settings)
    try:
        artifact = store.load(name)
    except Exception:
        raise FileNotFoundError(name) from None
    return {
        "name": artifact.name,
        "meta": artifact.meta,
        "body": artifact.body,
        "path": str(artifact.path),
        "hash": artifact.hash,
    }


# --------------------------------------------------------------------------- #
# 阶段命令
# --------------------------------------------------------------------------- #
def build_run_argv(settings: Settings, command_line: str) -> list[str]:
    """校验并构造子进程参数；只允许 9 个阶段命令，不经过 shell。"""
    from specflow.engine.stages import load_stages

    words = shlex.split(command_line.strip())
    if not words:
        raise ValueError("命令为空")
    first = words[0]
    if not first.startswith("/"):
        first = "/" + first
    stages = load_stages(settings.skills_dir)
    if first not in stages:
        raise ValueError(f"未知阶段命令：{first}（可用：{'、'.join(stages)}）")
    words[0] = first
    # 逐个透传 argv 元素，不用 " ".join(words)：那样会把引号内的空格参数
    # 拼平（`/prd-input "docs/a b.md"` 会被下游 split 成两段路径）。
    return [sys.executable, "-m", "specflow", "run", *words]


def run_stage_events(settings: Settings, command_line: str) -> Iterator[dict[str, Any]]:
    """执行阶段命令并逐行产出日志事件（供 SSE）。"""
    try:
        argv = build_run_argv(settings, command_line)
    except ValueError as exc:
        yield {"type": "error", "message": str(exc)}
        return
    env = dict(os.environ)
    platform_root = str(settings.platform_root)
    env["PYTHONPATH"] = platform_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONIOENCODING"] = "utf-8"
    yield {"type": "start", "argv": command_line, "cwd": str(settings.project_dir)}
    proc = subprocess.Popen(
        argv,
        cwd=str(settings.project_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
    )
    if proc.stdout is None:  # pragma: no cover - PIPE 已强制，仅防御
        raise SpecflowError("子进程 stdout 不可用，无法流式输出日志")
    completed = False
    try:
        for line in proc.stdout:
            yield {"type": "log", "line": line.rstrip("\n")}
        completed = True
    finally:
        proc.stdout.close()
        if not completed:
            # 消费方提前停止（浏览器断开 SSE / 生成器被关闭）时不能留孤儿进程：
            # 阶段命令会继续在后台跑完，占着仓库锁与产物目录，而控制台已经
            # 显示「已断开」。只在**没读完**时收掉，正常路径不动 returncode。
            proc.kill()
            proc.wait()
    code = proc.wait()
    yield {"type": "done", "code": code}


# --------------------------------------------------------------------------- #
# 终端模式（通用 CLI 子命令）
# --------------------------------------------------------------------------- #
_ALLOWED_CLI = {
    "status",
    "doctor",
    "init",
    "run",
    "stage",
    "gate",
    "restore",
    "unlock",
    "--version",
    "-h",
    "--help",
    "help",
    "?",
}


def build_cli_argv(settings: Settings, command_line: str) -> list[str]:
    """校验并构造通用 CLI 参数：仅允许 specflow 子命令，不经过 shell。"""
    words = shlex.split(command_line.strip())
    if not words:
        raise ValueError("命令为空")
    if words[0] not in _ALLOWED_CLI:
        raise ValueError(
            "终端模式只支持 specflow 子命令：status / doctor / init / run / gate / restore / unlock"
        )
    if words[0] in {"help", "?"}:
        words[0] = "--help"
    return [sys.executable, "-m", "specflow", *words]


def run_cli_events(settings: Settings, command_line: str) -> Iterator[dict[str, Any]]:
    """执行通用 CLI 命令并逐行产出日志事件（供终端视图）。"""
    try:
        argv = build_cli_argv(settings, command_line)
    except ValueError as exc:
        yield {"type": "error", "message": str(exc)}
        return
    env = dict(os.environ)
    platform_root = str(settings.platform_root)
    env["PYTHONPATH"] = platform_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PYTHONIOENCODING"] = "utf-8"
    yield {"type": "start", "argv": command_line, "cwd": str(settings.project_dir)}
    proc = subprocess.Popen(
        argv,
        cwd=str(settings.project_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
    )
    if proc.stdout is None:  # pragma: no cover - PIPE 已强制，仅防御
        raise SpecflowError("子进程 stdout 不可用，无法流式输出日志")
    try:
        for line in proc.stdout:
            yield {"type": "log", "line": line.rstrip("\n")}
    finally:
        proc.stdout.close()
    yield {"type": "done", "code": proc.wait()}


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    settings: Settings
    access_token: str = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug("%s - %s", self.address_string(), fmt % args)

    # ---- 访问令牌（审计 P1-16）----
    def _cookie_token(self) -> str:
        try:
            jar = SimpleCookie()
            jar.load(self.headers.get("Cookie") or "")
            morsel = jar.get("specflow_token")
            return str(morsel.value) if morsel else ""
        except Exception:
            return ""

    def _authorized(self) -> bool:
        expected = str(getattr(self, "access_token", "") or "")
        if not expected:
            return True  # 仅 make_server(token="") 显式禁用，供本地测试使用
        supplied = str(self.headers.get("X-Specflow-Token") or "")
        if not supplied:
            supplied = parse_qs(urlparse(self.path).query).get("token", [""])[0]
        if not supplied:
            supplied = self._cookie_token()
        return hmac.compare_digest(str(supplied), expected)

    # ---- CSRF：自定义头双提交 ----
    def _csrf_ok(self) -> bool:
        return str(self.headers.get(_CSRF_HEADER) or "") == _CSRF_VALUE

    # ---- 限流：按 IP 的令牌桶 ----
    def _rate_ok(self, cost: float = 1.0) -> bool:
        ip = self.client_address[0] if self.client_address else "unknown"
        now = time.monotonic()
        with _rate_lock:
            tokens, last = _rate_buckets.get(ip, (_RATE_CAPACITY, now))
            tokens = min(_RATE_CAPACITY, tokens + (now - last) * _RATE_REFILL_PER_S)
            if tokens < cost:
                _rate_buckets[ip] = (tokens, now)
                return False
            _rate_buckets[ip] = (tokens - cost, now)
            # 顺手清理长期不活跃的桶，避免 IP 爆炸增长
            if len(_rate_buckets) > 512:
                for key, (_, stamp) in list(_rate_buckets.items()):
                    if now - stamp > 600:
                        _rate_buckets.pop(key, None)
            return True

    # ---- 审计闭环：Web 上的状态变更也要进防篡改链 ----
    def _audit(
        self,
        action: str,
        *,
        outcome: str,
        resource: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        """写一条审计事件；企业档未启用时静默跳过。"""
        from specflow.enterprise.audit import AuditLog

        chain = AuditLog.from_settings(self.settings)
        if not chain.enabled:
            return
        chain.emit(
            action=action,
            outcome=outcome,
            actor=str(getattr(self.settings, "owner", "") or "web-console"),
            roles=(getattr(self.settings, "enterprise_default_role", "") or "web-console",),
            resource=resource,
            detail=detail or {},
        )

    def _audit_guard(self, action: str, *, resource: str, detail: dict[str, Any] | None = None) -> bool:
        """写操作前置审计。

        拿不到审计写锁就**拒绝执行**（ADR-013）：审计缺失的操作等于没被审计的操作。
        返回 False 表示已响应错误，调用方应立即返回。
        """
        from specflow.enterprise.audit import AuditContention

        try:
            self._audit(action, outcome="intent", resource=resource, detail=detail)
        except AuditContention as exc:
            log.warning("web audit contention: %s", exc.message)
            self._error("审计链写入竞争，操作已拒绝（请稍后重试）", status=503)
            return False
        return True

    def _audit_result(
        self,
        action: str,
        *,
        outcome: str,
        resource: str,
        detail: dict[str, Any] | None = None,
    ) -> None:
        """写操作结果审计。失败只记日志——操作已经发生，不能因为记账失败改变用户看到的结果。"""
        from specflow.enterprise.audit import AuditContention

        try:
            self._audit(action, outcome=outcome, resource=resource, detail=detail)
        except AuditContention as exc:
            log.error("web audit result dropped (%s %s): %s", action, outcome, exc.message)

    # ---- 基础响应 ----
    def _probe(self, path: str) -> None:
        """编排器探针（免鉴权）。

        刻意把 liveness 与 readiness 分开：
        - `/healthz`（存活）只答"进程还活着"，**不查任何依赖**——磁盘暂时不可用时
          重启进程毫无帮助，反而把一次可恢复故障放大成重启风暴。
        - `/readyz`（就绪）才检查"现在能不能接活"：.spec 可读、状态可载入、静态资源在位。
          不就绪返回 503，让流量绕开，而不是杀掉进程。
        """
        if path == "/healthz":
            self._json({"ok": True, "status": "alive", "version": __version__})
            return
        checks: list[dict[str, Any]] = []
        settings = self.settings
        spec_dir = Path(settings.spec_dir)
        checks.append(
            {
                "name": "spec_dir",
                "ok": spec_dir.is_dir(),
                "detail": str(spec_dir),
            }
        )
        ready = checks[-1]["ok"]
        if ready:
            try:
                from specflow.engine.state import StateStore

                StateStore(settings.state_path).load()
                checks.append({"name": "state", "ok": True, "detail": "可载入"})
            except Exception as exc:  # 版本不兼容 / 损坏都算"没准备好"，但不该被杀掉重启
                checks.append({"name": "state", "ok": False, "detail": f"{type(exc).__name__}: {exc}"})
                ready = False
        static_index = Path(STATIC_DIR) / "index.html"
        checks.append({"name": "static", "ok": static_index.is_file(), "detail": str(static_index)})
        ready = ready and checks[-1]["ok"]
        code = 200 if ready else 503
        self._json({"ok": ready, "status": "ready" if ready else "not_ready", "checks": checks}, status=code)

    def _json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in _SECURITY_HEADERS.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _error(self, message: str, status: int = 400) -> None:
        self._json({"ok": False, "error": message}, status=status)

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        if length > 1_000_000:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}

    # ---- 路由 ----
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        # 探针必须在鉴权之前：编排器的健康检查不会带业务令牌，
        # 放到 _authorized 之后等于"永远不健康"，容器会被反复重启。
        if path in ("/healthz", "/readyz"):
            return self._probe(path)
        if not self._authorized():
            return self._error("未授权：需要 Web 访问令牌", status=401)
        try:
            if path == "/":
                raw = parse_qs(parsed.query).get("token", [""])[0]
                expected = str(getattr(self, "access_token", "") or "")
                cookie = str(raw) if raw and hmac.compare_digest(str(raw), expected) else None
                return self._static("index.html", set_cookie=cookie)
            if path.startswith("/static/"):
                return self._static(path[len("/static/") :])
            if path == "/api/health":
                return self._json({"ok": True, "version": __version__})
            if path == "/metrics":
                # 已受 _authorized 保护：指标会暴露阶段名与运行节奏，不适合匿名可读。
                from specflow.observability import render_event_metrics

                window = parse_qs(parsed.query).get("days", ["7"])[0]
                try:
                    days = max(1, int(window))
                except ValueError:
                    days = 7
                body = render_event_metrics(self.settings, window_days=days).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                for key, value in _SECURITY_HEADERS.items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(body)
                return None
            if path == "/api/state":
                check = parse_qs(parsed.query).get("check", ["0"])[0] in {"1", "true", "yes"}
                return self._json(build_state_payload(self.settings, check=check))
            if path == "/api/agents":
                return self._json(read_agent_events(self.settings))
            if path == "/api/doctor":
                from specflow.doctor import run_doctor

                return self._json(run_doctor(self.settings))
            if path == "/api/artifact":
                name = parse_qs(parsed.query).get("name", [""])[0]
                if not name:
                    return self._error("缺少 name")
                return self._json({"ok": True, **read_artifact(self.settings, name)})
            if path == "/api/traces":
                return self._json({"traces": list_trace_files(self.settings)})
            if path == "/api/trace":
                name = parse_qs(parsed.query).get("name", [""])[0]
                return self._json({"ok": True, **read_trace(self.settings, name)})
            if path == "/api/run/stream":
                command_line = parse_qs(parsed.query).get("cmd", [""])[0]
                if not self._csrf_ok():
                    return self._error("缺少 CSRF 头，拒绝执行", status=403)
                if not self._rate_ok():
                    return self._error("操作过于频繁，请稍后重试", status=429)
                if not self._audit_guard("web.run", resource=f"stage:{command_line}"):
                    return None
                return self._sse(
                    command_line,
                    run_stage_events,
                    audit_action="web.run",
                    audit_resource=f"stage:{command_line}",
                )
            if path == "/api/cli/stream":
                command_line = parse_qs(parsed.query).get("cmd", [""])[0]
                if not self._csrf_ok():
                    return self._error("缺少 CSRF 头，拒绝执行", status=403)
                if not self._rate_ok():
                    return self._error("操作过于频繁，请稍后重试", status=429)
                if not self._audit_guard("web.cli", resource=f"cli:{command_line}"):
                    return None
                return self._sse(
                    command_line,
                    run_cli_events,
                    audit_action="web.cli",
                    audit_resource=f"cli:{command_line}",
                )
            return self._error("Not Found", status=404)
        except (ValueError, FileNotFoundError) as exc:
            return self._error(str(exc), status=400)
        except Exception as exc:
            log.exception("GET %s failed", path)
            return self._error(f"{type(exc).__name__}: {exc}", status=500)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if not self._authorized():
            return self._error("未授权：需要 Web 访问令牌", status=401)
        if not self._csrf_ok():
            return self._error("缺少 CSRF 头，拒绝执行", status=403)
        if not self._rate_ok():
            return self._error("操作过于频繁，请稍后重试", status=429)
        try:
            body = self._body()
            if path == "/api/gate":
                return self._gate(body)
            if path == "/api/init":
                return self._init()
            if path == "/api/check":
                return self._json(build_state_payload(self.settings, check=True))
            return self._error("Not Found", status=404)
        except (ValueError, json.JSONDecodeError) as exc:
            return self._error(str(exc), status=400)
        except Exception as exc:
            log.exception("POST %s failed", path)
            return self._error(f"{type(exc).__name__}: {exc}", status=500)

    # ---- 静态文件 ----
    def _static(self, relative: str, *, set_cookie: str | None = None) -> None:
        target = (STATIC_DIR / relative).resolve()
        if STATIC_DIR not in target.parents and target != STATIC_DIR:
            return self._error("非法路径", status=400)
        if not target.is_file():
            return self._error("Not Found", status=404)
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", _CONTENT_TYPES.get(target.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        for key, value in _SECURITY_HEADERS.items():
            self.send_header(key, value)
        if set_cookie:
            self.send_header(
                "Set-Cookie",
                f"specflow_token={set_cookie}; Path=/; HttpOnly; SameSite=Strict",
            )
        self.end_headers()
        self.wfile.write(data)

    # ---- 动作 ----
    def _gate(self, body: dict[str, Any]) -> None:
        from specflow.engine.actions import gate_action

        name = str(body.get("name") or "").strip()
        action = str(body.get("action") or "approve").strip()
        note = str(body.get("note") or "").strip() or None
        if not name:
            return self._error("缺少门控名")
        if action not in {"approve", "reject", "supersede", "revise"}:
            return self._error("非法门控动作")
        if not self._audit_guard("web.gate", resource=f"gate:{name}", detail={"action": action}):
            return None
        try:
            result = gate_action(self.settings, action=action, name=name, by=self.settings.owner, note=note)
        except SpecflowError as exc:
            self._audit_result(
                "web.gate",
                outcome="error",
                resource=f"gate:{name}",
                detail={"action": action, "error": exc.message},
            )
            return self._error(exc.render(), status=400)
        self._audit_result(
            "web.gate",
            outcome="ok",
            resource=f"gate:{name}",
            detail={"action": action, "note": note},
        )
        return self._json({"ok": True, "summary": result["summary"], "action": action, "name": name})

    def _init(self) -> None:
        from specflow.cli import cmd_init

        if not self._audit_guard("web.init", resource=f"project:{self.settings.project_dir}"):
            return None
        args = argparse.Namespace(target=str(self.settings.project_dir), force=False)
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cmd_init(args, self.settings)
        self._audit_result(
            "web.init",
            outcome="ok" if code == 0 else "error",
            resource=f"project:{self.settings.project_dir}",
            detail={"exit_code": code},
        )
        return self._json({"ok": code == 0, "output": buffer.getvalue()})

    # ---- SSE ----
    def _sse(
        self,
        command_line: str,
        runner: Any,
        *,
        audit_action: str = "",
        audit_resource: str = "",
    ) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        for key, value in _SECURITY_HEADERS.items():
            self.send_header(key, value)
        self.end_headers()
        self.close_connection = True

        def send(payload: dict[str, Any]) -> None:
            self.wfile.write(f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode())
            self.wfile.flush()

        outcome = "ok"
        error_text = ""
        try:
            for event in runner(self.settings, command_line):
                send(event)
        except ConnectionError:
            # BrokenPipe / Reset / Aborted 都是客户端断开：Windows 上常抛
            # ConnectionAbortedError，此前只接了前两种，断连会被误记成
            # outcome="error" 污染审计，且 except 里再 send 会二次炸。
            outcome = "aborted"
            return
        except Exception as exc:
            outcome = "error"
            error_text = f"{type(exc).__name__}: {exc}"
            log.exception("run failed")
            try:  # 连接可能已断：报错事件发不出去就放弃，别再炸一轮
                send({"type": "error", "message": error_text})
            except OSError:
                pass
        finally:
            if audit_action:
                self._audit_result(
                    audit_action,
                    outcome=outcome,
                    resource=audit_resource,
                    detail={"command": command_line, "error": error_text}
                    if error_text
                    else {"command": command_line},
                )


# --------------------------------------------------------------------------- #
# 启动
# --------------------------------------------------------------------------- #
def make_server(
    settings: Settings,
    host: str = "127.0.0.1",
    port: int = 8030,
    *,
    token: str | None = None,
    allow_remote: bool = False,
) -> ThreadingHTTPServer:
    """创建控制台服务；默认生成一次性令牌并强制校验，默认拒绝非本机绑定。"""
    if host not in _LOCAL_HOSTS and not allow_remote:
        raise UsageError(
            f"拒绝绑定 {host}：控制台默认仅本机可访问。"
            "确需远程访问请显式加 --allow-remote，并确保网络可信、令牌不泄露。"
        )
    access_token = secrets.token_urlsafe(24) if token is None else str(token)
    handler = type(
        "SpecflowWebHandler",
        (Handler,),
        {"settings": settings, "access_token": access_token},
    )
    server = ThreadingHTTPServer((host, port), handler)
    server.access_token = access_token  # type: ignore[attr-defined]
    return server


def serve(
    settings: Settings,
    *,
    host: str = "127.0.0.1",
    port: int = 8030,
    open_browser: bool = False,
    allow_remote: bool = False,
    token: str | None = None,
) -> None:
    server = make_server(settings, host, port, allow_remote=allow_remote, token=token)
    token = str(getattr(server, "access_token", "") or "")
    url = f"http://{host}:{server.server_address[1]}/"
    login_url = f"{url}?token={quote(token)}" if token else url
    print(f"[specflow] web 控制台: {login_url}")
    print(
        "[specflow] 访问令牌已包含在 URL 中；首次打开会写入 HttpOnly Cookie，也可改用请求头 X-Specflow-Token"
    )
    print(f"[specflow] 目标仓库: {settings.project_dir}（模式 {settings.effective_llm_mode}）")
    if host not in _LOCAL_HOSTS:
        print("[specflow] 警告：已绑定非本机地址，请确认所在网络可信")
    if not settings.state_path.exists():
        print("[specflow] 尚未初始化：可点击页面上的“初始化”，或先运行 specflow init")
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(login_url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[specflow] 已停止")
    finally:
        server.server_close()
