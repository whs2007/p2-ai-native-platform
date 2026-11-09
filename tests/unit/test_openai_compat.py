"""`OpenAICompatClient` 内部分支的直接单测（docs/07 §5.7）。

全部经 monkeypatch 替换 `urllib.request.urlopen`，不发任何真实网络请求。
主路径 / 缓存命中 / JSON 纠错重试已在 test_llm.py 覆盖；本文件补齐：
content 解析、usage 规范化、payload 构造、非 2xx 响应体、顶层结构、缓存边界。
"""

from __future__ import annotations

import io
import json
import urllib.request
from typing import Any

import pytest

from specflow.config import Settings
from specflow.errors import LLMError
from specflow.llm.openai_compat import OpenAICompatClient, _HttpFailure


def _settings(tmp_path: Any, **overrides: str) -> Settings:
    base: dict[str, str] = {
        "LLM_MODE": "live",
        "PLATFORM_MODE": "mock",
        "LLM_BASE_URL": "https://api.example.test/v1",
        "LLM_API_KEY": "test-key",
        "LLM_MODEL": "deepseek-chat",
        "LLM_JSON_MODE": "1",
        "LLM_CACHE": "0",
        "LLM_TIMEOUT_S": "5",
    }
    base.update(overrides)
    return Settings.load(project_dir=tmp_path, overrides=base)


class _FakeResponse(io.BytesIO):
    """最小 urlopen 响应替身：支持 `with` / read() / status。"""

    def __init__(self, payload: Any, status: int = 200) -> None:
        if isinstance(payload, (bytes, bytearray)):
            raw = bytes(payload)
        else:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        super().__init__(raw)
        self.status = status
        self.headers = {"Content-Type": "application/json"}


def _chat_payload(content: str, model: str = "deepseek-chat") -> dict[str, Any]:
    return {
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2},
    }


def _install_urlopen(monkeypatch: pytest.MonkeyPatch, script: list[Any]) -> list[dict[str, Any]]:
    """按 script 顺序返回伪响应（异常直接 raise）；最后一个元素用于后续所有重试。"""
    calls: list[dict[str, Any]] = []

    def fake_urlopen(request: Any, timeout: Any = None, *args: Any, **kwargs: Any) -> Any:
        body = json.loads(request.data.decode("utf-8")) if request.data else None
        calls.append(
            {
                "url": request.full_url,
                "body": body,
                "timeout": timeout,
                "headers": {str(key).lower(): value for key, value in request.header_items()},
            }
        )
        item = script.pop(0) if len(script) > 1 else script[0]
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, _FakeResponse) or callable(item):
            return item
        return _FakeResponse(item)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return calls


def _answer_schema() -> dict[str, Any]:
    return {"type": "object", "required": ["answer"], "properties": {"answer": {"type": "integer"}}}


# ---------------------------------------------------------------------- #
# 主路径（直接单测版）
# ---------------------------------------------------------------------- #
def test_complete_main_path_posts_valid_request(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    settings = _settings(tmp_path)
    calls = _install_urlopen(monkeypatch, [_chat_payload('{"answer": 42}')])
    result = OpenAICompatClient(settings).complete(
        [{"role": "user", "content": "ping"}], schema=_answer_schema()
    )

    assert result.data == {"answer": 42}
    assert result.mode == "live" and result.cached is False
    assert result.usage == {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
    call = calls[0]
    assert call["url"] == "https://api.example.test/v1/chat/completions"
    assert call["headers"]["authorization"] == "Bearer test-key"
    assert call["body"]["response_format"] == {"type": "json_object"}
    assert call["body"]["temperature"] == pytest.approx(0.3)


def test_complete_without_api_key_omits_authorization(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    settings = _settings(tmp_path, LLM_API_KEY="")
    calls = _install_urlopen(monkeypatch, [_chat_payload("hi")])
    result = OpenAICompatClient(settings).complete([{"role": "user", "content": "x"}])
    assert result.text == "hi"
    assert "authorization" not in calls[0]["headers"]


def test_complete_temperature_override_beats_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    settings = _settings(tmp_path, LLM_TEMPERATURE="0.3")
    calls = _install_urlopen(monkeypatch, [_chat_payload("ok")])
    OpenAICompatClient(settings).complete([{"role": "user", "content": "x"}], temperature=0.9)
    assert calls[0]["body"]["temperature"] == pytest.approx(0.9)


def test_json_mode_disabled_omits_response_format(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    """LLM_JSON_MODE=0 时即使带 schema 也不发送 response_format。"""
    settings = _settings(tmp_path, LLM_JSON_MODE="0")
    calls = _install_urlopen(monkeypatch, [_chat_payload('{"answer": 1}')])
    result = OpenAICompatClient(settings).complete(
        [{"role": "user", "content": "x"}], schema=_answer_schema()
    )
    assert result.data == {"answer": 1}
    assert "response_format" not in calls[0]["body"]


# ---------------------------------------------------------------------- #
# _extract_content：choices / message / content 各种畸形
# ---------------------------------------------------------------------- #
def test_extract_content_joins_segmented_content() -> None:
    response = {"choices": [{"message": {"content": [{"text": "第一段"}, {"text": "第二段"}, {"bad": 1}]}}]}
    assert OpenAICompatClient._extract_content(response) == "第一段第二段"


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"choices": []},
        {"choices": ["not-a-mapping"]},
        {"choices": [{"message": {}}]},
        {"choices": [{"message": {"content": 123}}]},
        {"choices": [{"message": {"content": [{"bad": 1}]}}]},
    ],
)
def test_extract_content_rejects_malformed_responses(response: dict[str, Any]) -> None:
    with pytest.raises(LLMError):
        OpenAICompatClient._extract_content(response)


def test_normalize_usage_defaults_and_total_fallback() -> None:
    assert OpenAICompatClient._normalize_usage(None) == {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }
    assert OpenAICompatClient._normalize_usage("bad")["total_tokens"] == 0
    assert (
        OpenAICompatClient._normalize_usage({"prompt_tokens": "3", "completion_tokens": 4})["total_tokens"]
        == 7
    )
    explicit = OpenAICompatClient._normalize_usage({"prompt_tokens": 1, "total_tokens": 99})
    assert explicit["total_tokens"] == 99


# ---------------------------------------------------------------------- #
# HTTP 错误信息
# ---------------------------------------------------------------------- #
def test_format_http_error_truncates_and_flattens_body() -> None:
    exc = _HttpFailure(503, "a" * 300 + "\nsecond line")
    message = OpenAICompatClient._format_http_error(exc)
    assert message.startswith("live LLM HTTP 503：")
    assert "second line" not in message  # 前 200 字截断后换行被丢掉
    assert len(message) <= len("live LLM HTTP 503：") + 200


# ---------------------------------------------------------------------- #
# _post_json：非 2xx 状态属性 / 非法 JSON / 顶层非对象
# ---------------------------------------------------------------------- #
def test_http_500_status_attribute_retries_then_llm_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    settings = _settings(tmp_path)
    calls = _install_urlopen(
        monkeypatch,
        [
            _FakeResponse({"error": {"message": "boom-server"}}, status=500),
            _FakeResponse({"error": {"message": "boom-server"}}, status=500),
        ],
    )
    with pytest.raises(LLMError) as excinfo:
        OpenAICompatClient(settings).complete([{"role": "user", "content": "x"}])
    assert "HTTP 500" in str(excinfo.value)
    assert "boom-server" in str(excinfo.value)
    assert len(calls) == 2


def test_post_json_rejects_non_json_body(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    settings = _settings(tmp_path)
    _install_urlopen(monkeypatch, [_FakeResponse(b"not json at all", status=200)])
    with pytest.raises(LLMError, match="不是合法 JSON"):
        OpenAICompatClient(settings).complete([{"role": "user", "content": "x"}])


def test_post_json_rejects_non_object_top_level(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    settings = _settings(tmp_path)
    _install_urlopen(monkeypatch, [_FakeResponse([1, 2, 3], status=200)])
    with pytest.raises(LLMError, match="顶层必须是对象"):
        OpenAICompatClient(settings).complete([{"role": "user", "content": "x"}])


# ---------------------------------------------------------------------- #
# 缓存：损坏 / 缺字段 / schema 不符的缓存条目一律视为未命中
# ---------------------------------------------------------------------- #
def test_read_cache_ignores_invalid_entries(tmp_path: Any) -> None:
    settings = _settings(tmp_path, LLM_CACHE="1")
    client = OpenAICompatClient(settings)
    schema = _answer_schema()
    messages = [{"role": "user", "content": "cache-me"}]
    key = client._cache_key(messages, schema)
    cache_path = client._cache_path(key)
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    cache_path.write_text("{broken json", encoding="utf-8")
    assert client._read_cache(key, schema) is None

    cache_path.write_text(json.dumps({"usage": {}}), encoding="utf-8")  # 缺 text
    assert client._read_cache(key, schema) is None

    # data 不满足 schema → 视为未命中
    cache_path.write_text(
        json.dumps({"text": '{"answer": "bad"}', "data": {"answer": "bad"}}), encoding="utf-8"
    )
    assert client._read_cache(key, schema) is None

    cache_path.write_text(json.dumps({"text": '{"answer": 1}', "data": {"answer": 1}}), encoding="utf-8")
    cached = client._read_cache(key, schema)
    assert cached is not None and cached.cached is True and cached.data == {"answer": 1}
