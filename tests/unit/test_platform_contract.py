"""平台契约规范：单一事实源与 `HttpPlatform` 的一致性（docs/18、ADR-021）。"""

from __future__ import annotations

from typing import Any

import pytest

from specflow.platforms.contract import CONTRACT_VERSION, ENDPOINTS, api_path
from specflow.platforms.http import HttpPlatform

ADAPTER_METHODS = {
    "whoami",
    "docs_list",
    "docs_get",
    "docs_claim",
    "docs_ocr",
    "docs_download",
    "feature_create",
    "feature_bind",
    "feature_contract",
    "pipeline_trigger",
    "pipeline_status",
    "rpc_call",
}


def test_contract_covers_every_adapter_method() -> None:
    assert set(ENDPOINTS) == ADAPTER_METHODS
    assert len(ENDPOINTS) == 12
    assert CONTRACT_VERSION == "1.0"
    for name, endpoint in ENDPOINTS.items():
        assert endpoint.path.startswith("/api/v1"), name
        assert endpoint.method in {"GET", "POST"}, name
        assert endpoint.response_keys, f"{name} 没有声明必填响应键"


def test_render_escapes_path_parameters() -> None:
    path = api_path("docs_get", doc_id="../../etc/passwd")
    assert path.startswith("/api/v1/docs/")
    assert ".." not in path.replace("..%2F", "")
    assert "%2F" in path
    assert api_path("rpc_call", method="visit.import.validate").endswith("/visit.import.validate")


def test_render_rejects_unfilled_parameters() -> None:
    with pytest.raises(ValueError, match="未填充"):
        api_path("docs_get")
    with pytest.raises(ValueError, match="未知平台端点"):
        api_path("no_such_endpoint")


def test_http_platform_uses_contract_paths(settings, monkeypatch) -> None:
    """`HttpPlatform` 不再自带路径清单：12 个方法必须全部走 `api_path()`。"""
    platform = HttpPlatform(settings)
    seen: list[tuple[str, str]] = []

    def fake_request(method: str, path: str, payload: Any = None) -> dict[str, Any]:
        seen.append((method, path))
        return {}

    def fake_bytes(method: str, path: str) -> dict[str, Any]:
        seen.append((method, path))
        return {}

    monkeypatch.setattr(platform, "_request", fake_request)
    monkeypatch.setattr(platform, "_request_bytes", fake_bytes)

    platform.whoami()
    platform.docs_list()
    platform.docs_get("doc-1")
    platform.docs_claim("doc-1", "alice")
    platform.docs_ocr("doc-1")
    platform.docs_download("doc-1")
    platform.feature_create("F", "alice")
    platform.feature_bind("F-1", "T1", "feature/f")
    platform.feature_contract("F-1")
    platform.pipeline_trigger("feature/f")
    platform.pipeline_status("RUN-1")
    platform.rpc_call("visit.import.validate", {})

    expected = [
        ("GET", api_path("whoami")),
        ("GET", api_path("docs_list")),
        ("GET", api_path("docs_get", doc_id="doc-1")),
        ("POST", api_path("docs_claim", doc_id="doc-1")),
        ("POST", api_path("docs_ocr", doc_id="doc-1")),
        ("GET", api_path("docs_download", doc_id="doc-1")),
        ("POST", api_path("feature_create")),
        ("POST", api_path("feature_bind", feature_id="F-1")),
        ("GET", api_path("feature_contract", feature_id="F-1")),
        ("POST", api_path("pipeline_trigger")),
        ("GET", api_path("pipeline_status", run_id="RUN-1")),
        ("POST", api_path("rpc_call", method="visit.import.validate")),
    ]
    assert seen == expected
