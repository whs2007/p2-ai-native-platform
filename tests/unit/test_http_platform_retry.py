"""HttpPlatform 重试与错误归一：5xx 重试一次、4xx 不重试、响应体异常要说清。

这些分支决定「平台抖动时会不会把同一个写请求重发」以及「错在哪」，
此前契约测试只覆盖了成功路径与坏 token。用假 urlopen 精确控制状态码与调用次数，
比起真服务更能断言「重试了几次」。
"""

from __future__ import annotations

import io
import urllib.error
from pathlib import Path

import pytest

from specflow.config import Settings
from specflow.errors import PlatformError, UsageError
from specflow.platforms.http import HttpPlatform


def _settings(tmp_path: Path, **over: str) -> Settings:
    base = {
        "LLM_MODE": "mock",
        "PLATFORM_MODE": "live",
        "PLATFORM_BASE_URL": "http://127.0.0.1:9",
        "PLATFORM_TOKEN": "t",
        "PLATFORM_TIMEOUT_S": "2",
    }
    base.update(over)
    return Settings.load(project_dir=tmp_path, overrides=base)


class _FakeResponse:
    def __init__(self, body: bytes, headers: dict[str, str] | None = None) -> None:
        self._body = body
        self.headers = headers or {}
        self.status = 200

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False


def _http_error(code: int, body: bytes = b"boom") -> urllib.error.HTTPError:
    return urllib.error.HTTPError("http://x/y", code, "err", {}, io.BytesIO(body))  # type: ignore[arg-type]


def test_retries_once_on_5xx_then_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise _http_error(503)
        return _FakeResponse(b'{"ok": true}')

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    platform = HttpPlatform(_settings(tmp_path))
    assert platform._request("GET", "/api/x") == {"ok": True}
    assert len(calls) == 2


def test_5xx_twice_is_platform_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        raise _http_error(500, b"db down")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    platform = HttpPlatform(_settings(tmp_path))
    with pytest.raises(PlatformError) as exc:
        platform._request("POST", "/api/write", {"a": 1})
    assert "500" in str(exc.value)
    assert len(calls) == 2  # 只重试一次


def test_4xx_is_not_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """4xx 是客户端问题，重发只会加剧——必须一次就停。"""
    calls: list[str] = []

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        raise _http_error(422, b"bad payload")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    platform = HttpPlatform(_settings(tmp_path))
    with pytest.raises(PlatformError) as exc:
        platform._request("POST", "/api/write", {"a": 1})
    assert "422" in str(exc.value)
    assert "bad payload" in str(exc.value)
    assert len(calls) == 1


def test_network_error_retried_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise urllib.error.URLError("connection refused")
        return _FakeResponse(b"{}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    platform = HttpPlatform(_settings(tmp_path))
    assert platform._request("GET", "/api/x") == {}
    assert len(calls) == 2


def test_network_error_twice_reports_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_urlopen(request, timeout=None):
        raise urllib.error.URLError("dns fail")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    platform = HttpPlatform(_settings(tmp_path))
    with pytest.raises(PlatformError) as exc:
        platform._request("GET", "/api/x")
    assert "已重试 1 次" in str(exc.value)


def test_empty_body_is_empty_dict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("urllib.request.urlopen", lambda request, timeout=None: _FakeResponse(b"  \n"))
    platform = HttpPlatform(_settings(tmp_path))
    assert platform._request("GET", "/api/x") == {}


def test_non_json_body_is_platform_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda request, timeout=None: _FakeResponse(b"<html>502</html>")
    )
    platform = HttpPlatform(_settings(tmp_path))
    with pytest.raises(PlatformError) as exc:
        platform._request("GET", "/api/x")
    assert "非 JSON" in str(exc.value)


def test_json_array_body_is_platform_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("urllib.request.urlopen", lambda request, timeout=None: _FakeResponse(b'[1, 2, 3]'))
    platform = HttpPlatform(_settings(tmp_path))
    with pytest.raises(PlatformError) as exc:
        platform._request("GET", "/api/x")
    assert "不是对象" in str(exc.value)


def test_settings_rejects_live_mode_without_credentials(tmp_path: Path) -> None:
    """配置缺失在 Settings 层就 fail-closed，不会等到发请求才报。"""
    with pytest.raises(UsageError) as exc:
        _settings(tmp_path, PLATFORM_BASE_URL="")
    assert "PLATFORM_BASE_URL" in str(exc.value)

    with pytest.raises(UsageError) as exc:
        _settings(tmp_path, PLATFORM_TOKEN="")
    assert "PLATFORM_TOKEN" in str(exc.value)


def test_request_guards_credentials_even_if_settings_bypassed(tmp_path: Path) -> None:
    """`_request` 自己再守一道：属性被热改（或别人直接构造）也不能裸发。"""
    platform = HttpPlatform(_settings(tmp_path))

    platform.base_url = ""
    with pytest.raises(PlatformError) as exc:
        platform._request("GET", "/api/x")
    assert "PLATFORM_BASE_URL" in str(exc.value)

    platform.base_url = "http://127.0.0.1:9"
    platform.token = ""
    with pytest.raises(PlatformError) as exc:
        platform._request("GET", "/api/x")
    assert "PLATFORM_TOKEN" in str(exc.value)


def test_non_http_scheme_is_rejected_before_request(tmp_path: Path) -> None:
    """base_url 指向 file:// 时必须在发请求前挡掉（B310 那类本地文件读取）。"""
    platform = HttpPlatform(_settings(tmp_path, PLATFORM_BASE_URL="file:///etc/passwd"))
    with pytest.raises(UsageError) as exc:
        platform._request("GET", "/api/x")
    assert "协议不受支持" in str(exc.value)


def test_request_bytes_parses_filename_and_content_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = _FakeResponse(
        b"%PDF-1.7",
        {
            "Content-Type": "application/pdf; charset=binary",
            "Content-Disposition": 'attachment; filename="需求文档.pdf"',
        },
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda request, timeout=None: response)
    platform = HttpPlatform(_settings(tmp_path))
    result = platform._request_bytes("GET", "/api/docs/1/download")
    assert result["content"] == b"%PDF-1.7"
    assert result["content_type"] == "application/pdf"
    assert result["filename"] == "需求文档.pdf"
    assert result["bytes"] == 8


def test_request_bytes_retries_5xx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fake_urlopen(request, timeout=None):
        calls.append(request.full_url)
        if len(calls) == 1:
            raise _http_error(502)
        return _FakeResponse(b"ok")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    platform = HttpPlatform(_settings(tmp_path))
    result = platform._request_bytes("GET", "/api/docs/1/download")
    assert result["bytes"] == 2
    assert result["filename"] == ""
    assert len(calls) == 2
