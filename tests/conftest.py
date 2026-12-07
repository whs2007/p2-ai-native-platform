"""共享测试夹具：临时演示仓库、配置、CLI 调用、hook 子进程调用。

约定（docs/07 §8）：测试统一在「fixtures/demo-repo 的副本」里跑，
不修改 fixture 本体；LLM 一律 mock，保证确定性与离线。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

PLATFORM_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_REPO = PLATFORM_ROOT / "fixtures" / "demo-repo"


# ---------------------------------------------------------------------- #
# Windows 沙箱兼容：mode=0o700 的目录在本会话里创建后立即不可访问
# （WinError 5：tempfile.mkdtemp / pytest tmp_path / pytest cache 都用 0o700）。
# 这里把 mkdir 的 mode 统一降级为默认值；仅影响测试进程，不影响产品代码。
# ---------------------------------------------------------------------- #
def _install_mkdir_patch() -> None:
    if getattr(os, "_specflow_mkdir_patched", False):
        return
    real_os_mkdir = os.mkdir
    real_path_mkdir = Path.mkdir

    def _safe_os_mkdir(path, mode=0o777, *, dir_fd=None):
        if dir_fd is not None:
            return real_os_mkdir(path, 0o777, dir_fd=dir_fd)
        return real_os_mkdir(path, 0o777)

    def _safe_path_mkdir(self, mode=0o777, parents=False, exist_ok=False):
        return real_path_mkdir(self, 0o777, parents=parents, exist_ok=exist_ok)

    os.mkdir = _safe_os_mkdir  # type: ignore[assignment]
    Path.mkdir = _safe_path_mkdir  # type: ignore[method-assign]
    os._specflow_mkdir_patched = True  # type: ignore[attr-defined]


_install_mkdir_patch()


# ---------------------------------------------------------------------- #
# 宿主临时目录兜底
# 有些环境里 `tempfile.gettempdir()` 整个不可用：候选目录全写不进去，
# `_get_default_tempdir` 在每个候选里建探测文件都被拒。后果不是「某个用例红」，
# 而是新起的 pytest 进程在**捕获层**就抛
# `FileNotFoundError: No usable temporary directory`，连一条用例都跑不到；
# 子进程（hooks 里再起 python）同样中招。
# 这里把 tempfile 的默认目录钉在工作区内（`.pytest-tmp/_tmp`，已被忽略）：
# 绝对路径 + 已存在的目录，探测不再依赖宿主 %TEMP%。仅影响测试进程。
# ---------------------------------------------------------------------- #
_SCRATCH = PLATFORM_ROOT / ".pytest-tmp" / "_tmp"
try:
    _SCRATCH.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(_SCRATCH)
except OSError:  # pragma: no cover - 连工作区都不可写时交回宿主
    _SCRATCH = Path(tempfile.gettempdir())  # type: ignore[assignment]


def pytest_configure(config: pytest.Config) -> None:
    """并行开发时多个 pytest 进程共用 %TEMP% 会互相清理 basetemp（WinError 5）。

    这里给每个进程一个**工作区内**的独立 basetemp：既避免并发冲突，
    又避开 Windows 沙箱对平台临时目录的访问限制。显式传 --basetemp 时不覆盖。
    """
    if getattr(config.option, "basetemp", None):
        return
    # 后缀带单调时间戳：上次跑挂了会留下同名 PID 目录，PID 被复用时 pytest
    # 启动清理旧目录可能撞上 safe-delete 拦截，直接换一个全新目录绕开。
    # basetemp 本身不预建：pytest 发现它已存在会先 rmtree，沙箱里 trash 失败会
    # 让所有 tmp_path 用例在 setup 阶段报错；不存在时它自己创建，跳过清理。
    # 但**父目录必须建**：pytest 用的是 `basetemp.mkdir(mode=0o700)`（无 parents），
    # 全新 checkout 里没有 .pytest-tmp/，495 条 tmp_path 用例会一起 setup 报
    # FileNotFoundError（CI 真红过一次）。
    suffix = f"p{os.getpid()}-{int(time.time() * 1000) % 10_000_000}"
    base = PLATFORM_ROOT / ".pytest-tmp" / suffix
    base.parent.mkdir(parents=True, exist_ok=True)
    config.option.basetemp = str(base)


def make_settings(repo: Path, **overrides: Any):
    """构造指向临时仓库的 mock 配置。"""
    from specflow.config import Settings

    base: dict[str, Any] = {
        "LLM_MODE": "mock",
        "PLATFORM_MODE": "mock",
        "SPECFLOW_OWNER": "tester",
        "LLM_CACHE": "0",
    }
    base.update(overrides)
    return Settings.load(project_dir=repo, overrides=base)


def hook_env(repo: Path, extra: Mapping[str, Any] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PLATFORM_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    # 子进程也要有可用的临时目录：宿主 %TEMP% 不可写时，hook 里新起的解释器
    # 会在 tempfile 探测阶段就崩（与本进程同样的坑，见上方 _SCRATCH）。
    for key in ("TMPDIR", "TEMP", "TMP"):
        env[key] = str(_SCRATCH)
    env.update(
        {
            "SPECFLOW_PROJECT_DIR": str(repo),
            "LLM_MODE": "mock",
            "PLATFORM_MODE": "mock",
            "SPECFLOW_OWNER": "tester",
            "SPECFLOW_STRICT_HOOKS": "0",
        }
    )
    env.update({str(k): str(v) for k, v in (extra or {}).items()})
    return env


def run_hook(
    event: str, payload: Mapping[str, Any], repo: Path, *, extra_env: Mapping[str, Any] | None = None
) -> subprocess.CompletedProcess[str]:
    """以真实子进程执行 `python -m specflow hook <Event>`，喂 stdin JSON。"""
    return subprocess.run(
        [sys.executable, "-m", "specflow", "hook", event],
        input=json.dumps(payload, ensure_ascii=False),
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        cwd=str(repo),
        env=hook_env(repo, extra_env),
        timeout=60,
    )


def run_cli(
    repo: Path, *argv: str, extra_env: Mapping[str, Any] | None = None
) -> subprocess.CompletedProcess[str]:
    """以真实子进程执行 `python -m specflow ...`（验收用）。"""
    return subprocess.run(
        [sys.executable, "-m", "specflow", *argv],
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        cwd=str(repo),
        env=hook_env(repo, extra_env),
        timeout=300,
    )


@pytest.fixture(scope="session")
def platform_root() -> Path:
    return PLATFORM_ROOT


@pytest.fixture(autouse=True)
def _isolate_org_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """测试一律从干净的组织库环境出发。

    org 库的启用条件（org_knowledge.py）包含「SPECFLOW_ORG_DIR 显式指定」
    这一条：CI 的 job 级 env 一旦设置它，所有测试进程都会被悄悄打开组织库，
    『组织库未启用』的断言翻转成『组织库 +1 条』——CI ubuntu 矩阵真红过。
    需要 org 的用例必须自己 setenv，不依赖环境残留；子进程类用例本来就走
    显式 env 传参，不受影响。"""
    for name in ("SPECFLOW_ORG_DIR", "SPECFLOW_ORG_ENABLED"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(scope="session")
def demo_repo_src() -> Path:
    if not FIXTURE_REPO.exists():
        pytest.skip("fixtures/demo-repo 尚未就绪")
    return FIXTURE_REPO


@pytest.fixture()
def repo(tmp_path: Path, demo_repo_src: Path) -> Path:
    """fixture 仓库的可写副本（不含 .spec，需要时先 init）。"""
    dest = tmp_path / "repo"
    shutil.copytree(demo_repo_src, dest)
    return dest


@pytest.fixture()
def settings(repo: Path):
    return make_settings(repo)


@pytest.fixture()
def inited_repo(repo: Path, settings):
    """已执行 `specflow init` 的临时仓库。"""
    from specflow.cli import main

    code = main(["init"], settings=settings)
    assert code == 0, "specflow init 失败"
    return repo


@pytest.fixture()
def cli_call(inited_repo: Path, settings):
    """进程内调用 CLI：cli_call(["status", "--json"]) → (exit_code, stdout)。"""
    from specflow.cli import main

    def _call(argv: list[str], *, settings_override=None) -> tuple[int, str]:
        return main(argv, settings=settings_override or settings), ""

    return _call


@pytest.fixture()
def hook_runner(inited_repo: Path) -> Callable[..., subprocess.CompletedProcess[str]]:
    def _run(event: str, payload: Mapping[str, Any], *, extra_env=None):
        payload = dict(payload)
        payload.setdefault("cwd", str(inited_repo))
        payload.setdefault("session_id", "ses_test")
        payload.setdefault("hook_event_name", event)
        return run_hook(event, payload, inited_repo, extra_env=extra_env)

    return _run


@pytest.fixture()
def hook_raw(inited_repo: Path) -> Callable[..., subprocess.CompletedProcess[str]]:
    """以原始字符串喂 stdin，用于注入协议级异常（坏 JSON / 空输入）。

    `hook_runner` 会把 payload 序列化成合法 JSON，无法触发 HookInput.from_stdin()
    的异常分支；异常降级矩阵需要绕过它。
    """

    def _run(event: str, raw: str, *, extra_env=None):
        return subprocess.run(
            [sys.executable, "-m", "specflow", "hook", event],
            input=raw,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            cwd=str(inited_repo),
            env=hook_env(inited_repo, extra_env),
            timeout=60,
        )

    return _run


@pytest.fixture()
def hook_json(hook_runner) -> Callable[..., tuple[dict[str, Any], int]]:
    """解析 hook stdout JSON，返回 (payload, exit_code)。"""

    def _call(event: str, payload: Mapping[str, Any], *, extra_env=None):
        proc = hook_runner(event, payload, extra_env=extra_env)
        data = json.loads(proc.stdout) if proc.stdout.strip() else {}
        return data, proc.returncode

    return _call


# ---------------------------------------------------------------------- #
# oss 档位：本地假 GitHub / staging 服务（只监听 127.0.0.1 随机端口）
# 真实公网联调是 CI 里的手动可选 job；所有自动化测试绝不发起外部请求。
# ---------------------------------------------------------------------- #
class _FakeGitHubState:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.docs: list[dict[str, Any]] = [
            {
                "number": 2041,
                "title": "拜访导入 PRD",
                "state": "open",
                "html_url": "https://example.invalid/issues/2041",
                "body": "# 拜访导入 PRD\n\n需求条目 REQ-01。",
                "assignees": [],
            }
        ]
        self.features: list[dict[str, Any]] = []
        self.next_number = 5001
        self.staging_secret = ""
        self.created_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")


class _FakeGitHubServer(ThreadingHTTPServer):
    def __init__(self, address, handler, state: _FakeGitHubState) -> None:
        self.state = state
        super().__init__(address, handler)


class _FakeGitHubHandler(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        return

    @property
    def state(self) -> _FakeGitHubState:
        return self.server.state  # type: ignore[attr-defined]

    def _json(self, code: int, payload: Any, *, signature: str = "") -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        if signature:
            self.send_header("X-Specflow-Signature", signature)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _empty(self, code: int) -> None:
        self.send_response(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length else b"{}"
        parsed = json.loads(raw.decode("utf-8", "replace"))
        return parsed if isinstance(parsed, dict) else {}

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PATCH(self) -> None:
        self._dispatch("PATCH")

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)
        body = self._body() if method in {"POST", "PATCH"} else {}
        self.state.requests.append({"method": method, "path": path, "query": query, "body": body})
        if self.headers.get("Authorization") != "Bearer test-token":
            self._json(401, {"message": "Bad credentials"})
            return
        state = self.state
        if path == "/user" and method == "GET":
            self._json(
                200, {"id": 42, "login": "octocat", "name": "The Octocat", "email": "octo@example.invalid"}
            )
            return
        if path == "/repos/owner/repo/issues" and method == "GET":
            label = (query.get("labels") or [""])[0]
            rows = state.docs if label == "spec-doc" else state.features if label == "spec-feature" else []
            self._json(200, rows)
            return
        if path == "/repos/owner/repo/issues" and method == "POST":
            number = state.next_number
            state.next_number += 1
            issue = {
                "number": number,
                "title": body.get("title", ""),
                "state": "open",
                "html_url": f"https://example.invalid/issues/{number}",
                "body": body.get("body", ""),
                "assignees": [],
            }
            state.features.append(issue)
            self._json(201, issue)
            return
        if path.startswith("/repos/owner/repo/issues/") and path.endswith("/comments") and method == "POST":
            self._json(201, {"id": 777, "body": body.get("body", "")})
            return
        if path.startswith("/repos/owner/repo/issues/") and method in {"GET", "PATCH"}:
            number = int(path.rsplit("/", 1)[1])
            issue = next((row for row in state.docs + state.features if row["number"] == number), None)
            if issue is None:
                self._json(404, {"message": "Not Found"})
                return
            if method == "PATCH":
                logins = [str(item) for item in body.get("assignees", [])]
                issue["assignees"] = [{"login": login} for login in logins]
            self._json(200, issue)
            return
        if path.endswith("/actions/workflows/ci.yml/dispatches") and method == "POST":
            # run 是 dispatch 之后才创建的：created_at 必须取当下，不能沿用
            # 夹具初始化时的时间戳。慢机器（macos CI）上从夹具创建到真正
            # dispatch 间隔可以超过 2s，oss.pipeline_trigger 的
            # 「created_at >= dispatch 时刻-2s」过滤会把这条 run 当旧的漏掉，
            # 1 次轮询直接判 FAIL（CI macos 真红过）。
            state.created_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
            self._empty(204)
            return
        if path.endswith("/actions/workflows/ci.yml/runs") and method == "GET":
            self._json(
                200,
                {
                    "workflow_runs": [
                        {
                            "id": 9001,
                            "created_at": state.created_at,
                            "head_branch": "feature/conformance",
                            "html_url": "https://example.invalid/actions/runs/9001",
                        }
                    ]
                },
            )
            return
        if path == "/repos/owner/repo/actions/runs/9001" and method == "GET":
            self._json(
                200,
                {
                    "id": 9001,
                    "conclusion": "success",
                    "run_duration_ms": 4200,
                    "html_url": "https://example.invalid/actions/runs/9001",
                },
            )
            return
        if path.startswith("/api/v1/rpc/") and method == "POST":
            payload = {"ok": True, "result": {"valid": True, "echo": body}}
            signature = ""
            if state.staging_secret:
                canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
                signature = hmac.new(
                    state.staging_secret.encode("utf-8"), canonical, hashlib.sha256
                ).hexdigest()
            self._json(200, payload, signature=signature)
            return
        self._json(404, {"message": path})


@pytest.fixture()
def oss_fake():
    """返回 (state, base_url)；base_url 同时作为 GitHub API 与 staging 根地址。"""
    state = _FakeGitHubState()
    server = _FakeGitHubServer(("127.0.0.1", 0), _FakeGitHubHandler, state)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture()
def oss_settings_factory():
    """返回构造 `PLATFORM_MODE=oss` 配置的工厂，全部指向本地假服务。"""

    def _make(repo: Path, base_url: str, **extra: Any):
        overrides: dict[str, Any] = {
            "PLATFORM_MODE": "oss",
            "SPECFLOW_OSS_GITHUB_API": base_url,
            "SPECFLOW_OSS_GITHUB_TOKEN": "test-token",
            "SPECFLOW_OSS_GITHUB_REPO": "owner/repo",
            "SPECFLOW_OSS_GITHUB_WORKFLOW": "ci.yml",
            "SPECFLOW_OSS_STAGING_URL": f"{base_url}/api/v1/rpc",
            "SPECFLOW_OSS_POLL_INTERVAL_S": "0",
            "SPECFLOW_OSS_POLL_ATTEMPTS": "1",
        }
        overrides.update(extra)
        return make_settings(repo, **overrides)

    return _make
