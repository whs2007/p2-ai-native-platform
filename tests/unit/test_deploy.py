"""部署就绪（批次 D）测试：探针语义 / 快照备份 / 部署件形态。

三条最容易被糊弄过去的契约：
- `/healthz` 不查依赖（否则磁盘抖动会把进程重启成风暴），`/readyz` 才查；
- 探针免鉴权，但业务接口必须仍然 401（放开探针不能顺手放开控制台）；
- 没有 Docker 时 `deploy_smoke --mode compose` 必须报 `skipped` 并说明原因，
  **不能显示 passed**——"没跑"和"跑通了"在报告里必须长得不一样。
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from conftest import make_settings, run_cli

from scripts import deploy_smoke
from specflow.backup import create_snapshot, list_snapshots, prune_snapshots, snapshot_dir
from specflow.web import make_server

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


# ---------------------------------------------------------------------- #
# 探针
# ---------------------------------------------------------------------- #
class _Server:
    """起一个真实 HTTP 服务，返回 base URL；退出时关干净（避免端口泄漏到后续用例）。"""

    def __init__(self, settings) -> None:
        self.server = make_server(settings, port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def get(self, path: str, *, headers: dict[str, str] | None = None):
        request = urllib.request.Request(self.base + path, headers=headers or {})
        return urllib.request.urlopen(request, timeout=5)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def test_healthz_is_unauthenticated_and_does_not_check_dependencies(tmp_path: Path) -> None:
    """未 init 的仓库也要能答 healthz：进程活着就是活着。"""
    server = _Server(make_settings(tmp_path))
    try:
        with server.get("/healthz") as response:
            payload = json.loads(response.read().decode("utf-8"))
        assert response.status == 200
        assert payload["status"] == "alive"
    finally:
        server.close()


def test_readyz_reports_not_ready_without_spec(inited_repo: Path, tmp_path: Path) -> None:
    settings = make_settings(tmp_path / "empty")  # 目录不存在 → 未初始化
    server = _Server(settings)
    try:
        try:
            server.get("/readyz")
        except urllib.error.HTTPError as exc:
            assert exc.code == 503
            payload = json.loads(exc.read().decode("utf-8"))
            checks = {item["name"]: item["ok"] for item in payload["checks"]}
            assert checks["spec_dir"] is False
            assert payload["status"] == "not_ready"
            return
        raise AssertionError("未初始化仓库的 /readyz 应该返回 503")
    finally:
        server.close()


def test_readyz_ok_on_initialized_repo(inited_repo: Path) -> None:
    server = _Server(make_settings(inited_repo))
    try:
        with server.get("/readyz") as response:
            payload = json.loads(response.read().decode("utf-8"))
        assert response.status == 200
        assert payload["ok"] is True
        names = [item["name"] for item in payload["checks"]]
        assert names == ["spec_dir", "state", "static"]
    finally:
        server.close()


def test_business_api_still_requires_token(inited_repo: Path) -> None:
    """探针放开不等于控制台放开——这条是上面那条的"反面守卫"。"""
    server = _Server(make_settings(inited_repo))
    try:
        try:
            server.get("/api/state")
        except urllib.error.HTTPError as exc:
            assert exc.code == 401
            return
        raise AssertionError("/api/state 不应该匿名可读")
    finally:
        server.close()


# ---------------------------------------------------------------------- #
# 快照备份
# ---------------------------------------------------------------------- #
def test_snapshot_creates_zip_with_manifest_and_hash(inited_repo: Path) -> None:
    import hashlib

    settings = make_settings(inited_repo)
    result = create_snapshot(settings, keep=0)
    assert result.path is not None and result.path.exists()
    assert result.files >= 2
    names = zipfile.ZipFile(result.path).namelist()
    assert "state.json" in names
    assert any(name.startswith("index/") for name in names)

    digest = hashlib.sha256(result.path.read_bytes()).hexdigest()
    assert result.sha256 == digest


def test_snapshot_excludes_its_own_output(inited_repo: Path) -> None:
    """第二次备份不能把第一份快照装进去，否则体积会指数膨胀。"""
    settings = make_settings(inited_repo)
    first = create_snapshot(settings, keep=0)
    second = create_snapshot(settings, keep=0)
    assert first.path and second.path
    names = zipfile.ZipFile(second.path).namelist()
    assert not any(name.endswith(".zip") for name in names)


def test_snapshot_skips_traces_by_default(inited_repo: Path) -> None:
    settings = make_settings(inited_repo)
    traces = Path(settings.traces_dir)
    traces.mkdir(parents=True, exist_ok=True)
    (traces / "stage-S1.jsonl").write_text('{"stage":"S1"}\n', encoding="utf-8")

    default = create_snapshot(settings, keep=0)
    assert not any("traces/" in name for name in zipfile.ZipFile(default.path).namelist())

    with_traces = create_snapshot(settings, keep=0, include_traces=True)
    assert any("traces/stage-S1.jsonl" in name for name in zipfile.ZipFile(with_traces.path).namelist())


def test_snapshot_rotation_keeps_newest(inited_repo: Path) -> None:
    settings = make_settings(inited_repo)
    for _ in range(4):
        create_snapshot(settings, keep=0)
    snapshots = list_snapshots(snapshot_dir(settings, None))
    assert len(snapshots) == 4

    target_dir = snapshot_dir(settings, None)
    removed = prune_snapshots(target_dir, keep=2)
    assert len(removed) == 2
    assert len(list_snapshots(target_dir)) == 2


def test_snapshot_refuses_when_not_initialized(tmp_path: Path) -> None:
    result = create_snapshot(make_settings(tmp_path), keep=0)
    assert result.path is None
    assert any("未初始化" in item for item in result.skipped)


def test_snapshot_keep_option_prunes_inline(inited_repo: Path) -> None:
    settings = make_settings(inited_repo)
    create_snapshot(settings, keep=0)
    create_snapshot(settings, keep=0)
    third = create_snapshot(settings, keep=2)
    assert third.pruned, "keep=2 时第三份应触发轮转"
    assert len(list_snapshots(snapshot_dir(settings, None))) == 2


def test_cli_backup_json_and_list(inited_repo: Path) -> None:
    created = run_cli(inited_repo, "backup", "--json")
    assert created.returncode == 0, created.stderr
    payload = json.loads(created.stdout)
    assert payload["ok"] is True
    assert Path(payload["path"]).exists()
    assert payload["files"] >= 2

    listed = run_cli(inited_repo, "backup", "--list", "--json")
    assert json.loads(listed.stdout)[0]["path"].endswith(".zip")


def test_cli_backup_out_dir(inited_repo: Path, tmp_path: Path) -> None:
    out = tmp_path / "external"
    result = run_cli(inited_repo, "backup", "--out", str(out), "--json")
    assert result.returncode == 0, result.stderr
    assert Path(json.loads(result.stdout)["path"]).parent == out


# ---------------------------------------------------------------------- #
# 部署件形态（无 Docker 也能量到的部分）
# ---------------------------------------------------------------------- #
def test_compose_has_healthcheck_limits_and_log_rotation() -> None:
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "healthcheck:" in compose
    assert "/healthz" in compose
    assert "restart: unless-stopped" in compose
    assert "deploy:" in compose and "memory: 1g" in compose
    assert "max-size" in compose
    assert "stop_grace_period" in compose


def test_deploy_smoke_compose_reports_skipped_without_docker(monkeypatch) -> None:
    monkeypatch.setattr(deploy_smoke.shutil, "which", lambda _name: None)
    report = deploy_smoke.run_compose(REPO_ROOT / "docker-compose.yml")
    assert report["status"] == "skipped"
    assert report["skipped"] is True
    assert "Docker 不可用" in report["reason"]
    assert report["failed"] == 0


def test_deploy_smoke_local_checks_include_restart() -> None:
    """本机模式必须包含"杀进程→重启→再就绪"，否则 restart 策略没被验证。"""
    report = deploy_smoke.run_local()
    names = [item["name"] for item in report["checks"]]
    assert report["status"] == "passed", report
    assert names == [
        "init",
        "start",
        "healthz",
        "readyz",
        "auth_still_enforced",
        "restart_recovery",
        "readyz_after_restart",
    ]
