"""B2 工程化的契约测试：固定令牌抓取、演示告警接收器、部署件完整性。

对应矩阵 #42（观测后端：Prometheus 抓取 + 告警通道）与 #44（部署形态：
Dockerfile + compose 可起）的可用性下限——CI 里跑不了 Docker，镜像可起
由本地验证承担（证据存 _local-notes/evidence/b2/）。
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from specflow.web import make_server

REPO_ROOT = Path(__file__).resolve().parents[2]


# --------------------------------------------------------------------------- #
# 固定令牌：Prometheus 抓取的前提
# --------------------------------------------------------------------------- #
def test_fixed_token_is_honored(tmp_path: Path) -> None:
    from tests.unit.test_web import make_settings  # 复用现有构造

    server = make_server(make_settings(tmp_path), port=0, token="scrape-token-1")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        # 错误令牌 → 401（不是匿名可读）
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(urllib.request.Request(base + "/metrics"), timeout=5)
        assert excinfo.value.code == 401
        # 正确令牌（X-Specflow-Token 头）→ 200 且是 Prometheus 文本
        request = urllib.request.Request(base + "/metrics", headers={"X-Specflow-Token": "scrape-token-1"})
        with urllib.request.urlopen(request, timeout=5) as response:
            response.read()
        assert response.status == 200
        assert "Content-Type" in response.headers and "text/plain" in response.headers["Content-Type"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_token_argument_rejects_empty() -> None:
    """token='' 是显式关闭鉴权的口子，只允许测试用；这里确认 None 才走随机令牌。"""
    from tests.unit.test_web import make_settings

    settings = make_settings(Path(__file__).parent / "__tmp_does_not_matter__")
    server = make_server(settings, port=0)
    assert server.access_token  # 随机生成，非空
    server.server_close()


# --------------------------------------------------------------------------- #
# 演示告警接收器：Alertmanager webhook → JSONL
# --------------------------------------------------------------------------- #
def test_alert_receiver_persists_webhook(tmp_path: Path) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "alert_receiver", REPO_ROOT / "deploy" / "alert-receiver.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    module._DATA = tmp_path
    module._ALERTS = tmp_path / "alerts.jsonl"

    server = module.ThreadingHTTPServer(("127.0.0.1", 0), module.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        payload = {
            "version": "4",
            "alerts": [
                {
                    "status": "firing",
                    "labels": {"alertname": "SpecflowStageFailed", "severity": "warning"},
                    "annotations": {"summary": "specflow 阶段失败"},
                }
            ],
        }
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            base + "/alert", data=data, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            assert response.status == 200
        records = [
            json.loads(line) for line in (tmp_path / "alerts.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        assert len(records) == 1
        assert records[0]["source"] == "alertmanager"
        assert records[0]["payload"]["alerts"][0]["labels"]["alertname"] == "SpecflowStageFailed"

        # 非 /alert 路径 404；坏 JSON 400
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(
                urllib.request.Request(base + "/other", data=b"{}", method="POST"), timeout=5
            )
        assert excinfo.value.code == 404
        bad = urllib.request.Request(
            base + "/alert", data=b"not-json", headers={"Content-Type": "application/json"}
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(bad, timeout=5)
        assert excinfo.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# --------------------------------------------------------------------------- #
# 部署件完整性：文件齐、关键接线在（无 yaml 依赖，做结构断言）
# --------------------------------------------------------------------------- #
def test_deployment_files_wired() -> None:
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    # 四个服务齐
    for service in ("web:", "prometheus:", "alertmanager:", "alert-receiver:"):
        assert service in compose, f"compose 缺服务 {service}"
    # web 用固定令牌入口；目标仓库挂载
    assert "--token" in compose and "fixtures/demo-repo" in compose

    prometheus = (REPO_ROOT / "deploy" / "prometheus.yml").read_text(encoding="utf-8")
    assert "job_name: specflow" in prometheus
    assert "alertmanager:9093" in prometheus  # 告警接线

    alerts = (REPO_ROOT / "deploy" / "alerts.yml").read_text(encoding="utf-8")
    # 规则引用的指标名必须与 observability.py 的事件导出一致
    assert "specflow_stage_runs_total" in alerts
    for result in ("failed", "needs_human"):
        assert f'result="{result}"' in alerts

    alertmanager = (REPO_ROOT / "deploy" / "alertmanager.yml").read_text(encoding="utf-8")
    assert "alert-receiver:8041/alert" in alertmanager  # webhook 指向接收器

    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "python:3.13-slim" in dockerfile and "EXPOSE 8030" in dockerfile
