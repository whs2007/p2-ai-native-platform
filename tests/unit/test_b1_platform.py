"""B1 平台真实化：OCR adapter 与 OIDC device flow 的契约测试。

共同验收口径：可用就给真结果；不可用必须 `unsupported`/`failed` + 明确原因，
**任何路径都不伪造文本或身份**。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from specflow.config import Settings
from specflow.oidc import DeviceFlowResult, device_login, to_claims
from specflow.platforms.ocr import resolve_ocr_command, run_ocr


# ---------------------------------------------------------------------- #
# OCR adapter
# ---------------------------------------------------------------------- #
def test_resolve_ocr_command_none_when_no_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPECFLOW_OCR_CMD", raising=False)
    monkeypatch.setattr("specflow.platforms.ocr.shutil.which", lambda _: None)
    assert resolve_ocr_command(tmp_path / "img.png") is None


def test_run_ocr_unsupported_is_explicit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPECFLOW_OCR_CMD", raising=False)
    monkeypatch.setattr("specflow.platforms.ocr.shutil.which", lambda _: None)
    result = run_ocr(tmp_path / "img.png")
    assert result.status == "unsupported"
    assert result.provider == "none"
    assert "不伪造" in result.detail


def test_run_ocr_custom_command_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 注意：OCR 命令同样过 A-07 文本级策略检查，模板里不能出现 ; 等被拦结构
    cmd = json.dumps([sys.executable, "-c", "print('FAKE-OCR')"])
    monkeypatch.setenv("SPECFLOW_OCR_CMD", cmd)
    result = run_ocr(tmp_path / "img.png")
    assert result.status == "ok"
    assert result.text == "FAKE-OCR"


def test_run_ocr_policy_deny_is_failed_not_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """危险命令走 ExecutionGateway 会被策略 deny——OCR 不是治理旁路。"""
    monkeypatch.setenv("SPECFLOW_OCR_CMD", json.dumps(["rm", "-rf", "{image}"]))
    result = run_ocr(tmp_path / "img.png")
    assert result.status == "failed"
    assert "OCR" in result.detail or "拒绝" in result.detail


def test_local_docs_ocr_uses_adapter_and_caches_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sidecar 缺失 + 自定义 OCR 可用 → docs_ocr 出真文本，且结果回写 sidecar 缓存。"""
    from specflow.platforms.local import LocalPlatform

    repo = tmp_path / "repo"
    prd_dir = repo / "docs" / "prd"
    prd_dir.mkdir(parents=True)
    (prd_dir / "prd.md").write_text("看图\n\n![流程](flow.png)\n", encoding="utf-8")
    cmd = json.dumps([sys.executable, "-c", "print('登录页：账号+验证码')"])
    monkeypatch.setenv("SPECFLOW_OCR_CMD", cmd)  # run_ocr 读进程环境
    settings = Settings.load(
        project_dir=repo,
        overrides={
            "LLM_MODE": "mock",
            "PLATFORM_MODE": "local",
            "SPECFLOW_OWNER": "lin.xu",
            "SPECFLOW_ORG_DIR": str(tmp_path / "org"),
        },
    )
    platform = LocalPlatform(settings)
    # 平台文档仓是 spec_dir/platform/docs（.md 由扫描拷入；图片手工放置）
    image = platform.docs_dir / "flow.png"
    image.write_bytes(b"\x89PNG-fake")
    result = platform.docs_ocr("prd")
    assert result["ocr_available"] is True
    assert "登录页" in result["text"]
    assert result["images"][0]["provider"] not in {"none", "sidecar"}
    assert (platform.docs_dir / "flow.png.ocr.txt").is_file()  # 缓存回写
    # 第二次解析走 sidecar，离线可复跑
    monkeypatch.setenv("SPECFLOW_OCR_CMD", json.dumps([sys.executable, "-c", "raise SystemExit(3)"]))
    again = platform.docs_ocr("prd")
    assert again["ocr_available"] is True


def test_local_docs_ocr_without_any_provider_stays_honest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """sidecar 缺失 + 无 OCR 工具链 → provider=none、ocr_available=False，不伪造。"""
    from specflow.platforms.local import LocalPlatform

    monkeypatch.delenv("SPECFLOW_OCR_CMD", raising=False)
    monkeypatch.setattr("specflow.platforms.ocr.shutil.which", lambda _: None)  # 屏蔽本机已装的 tesseract

    repo = tmp_path / "repo"
    prd_dir = repo / "docs" / "prd"
    prd_dir.mkdir(parents=True)
    (prd_dir / "flow.png").write_bytes(b"\x89PNG-fake")
    (prd_dir / "prd.md").write_text("![流程](flow.png)\n", encoding="utf-8")
    settings = Settings.load(
        project_dir=repo,
        overrides={
            "LLM_MODE": "mock",
            "PLATFORM_MODE": "local",
            "SPECFLOW_OWNER": "lin.xu",
            "SPECFLOW_ORG_DIR": str(tmp_path / "org"),
            "SPECFLOW_OCR_CMD": "",
        },
    )
    platform = LocalPlatform(settings)
    result = platform.docs_ocr("prd")
    assert result["ocr_available"] is False
    assert result["provider"] == "none"


# ---------------------------------------------------------------------- #
# OIDC device flow
# ---------------------------------------------------------------------- #
def _fake_post(responses: dict[str, list[dict[str, Any]]]):
    """按 URL 弹出预设响应；空队列视为 IdP 不可达。"""
    calls: list[str] = []

    def post(url: str, body: Any, headers: Any, timeout: float):
        calls.append(url)
        queue = responses.get(url)
        if not queue:
            raise OSError(f"模拟 IdP 不可达：{url}")
        return 200, queue.pop(0)

    post.calls = calls  # type: ignore[attr-defined]
    return post


def _fake_transport(userinfo: dict[str, Any]):
    def transport(url: str, method: str, body: bytes, headers: Any, timeout: float):
        assert method == "GET"
        assert str(headers.get("Authorization", "")).startswith("Bearer ")
        return 200, json.dumps(userinfo).encode("utf-8")

    return transport


def test_to_claims_github_maps_and_defaults_to_developer() -> None:
    claims = to_claims(
        {"id": 42, "login": "lin.xu", "name": "林徐", "email": "lin.xu@example.com"}, provider="github"
    )
    assert claims["user_id"] == "github:42"
    assert claims["roles"] == ["developer"]  # OIDC 不自动带审批权（fail-closed）
    assert claims["email"] == "lin.xu@example.com"


def test_to_claims_missing_sub_rejected() -> None:
    from specflow.errors import UsageError

    with pytest.raises(UsageError):
        to_claims({"name": "无标识"}, provider="github")


def test_device_login_unsupported_without_config() -> None:
    result = device_login(issuer="", client_id="")
    assert result.status == "unsupported"
    assert "SPECFLOW_OIDC_ISSUER" in result.detail


def test_device_login_unsupported_on_bad_issuer() -> None:
    result = device_login(issuer="ftp://nope", client_id="cid")
    assert result.status == "unsupported"
    assert "discovery" in result.detail or "issuer" in result.detail


def test_device_login_ok_with_fake_idp() -> None:
    device_url = "https://idp.example.com/device"
    token_url = "https://idp.example.com/token"
    userinfo_url = "https://idp.example.com/userinfo"
    endpoints = {
        "device_endpoint": device_url,
        "token_endpoint": token_url,
        "userinfo_endpoint": userinfo_url,
    }
    post = _fake_post(
        {
            device_url: [
                {
                    "device_code": "DC1",
                    "user_code": "ABCD-EFGH",
                    "verification_uri": "https://idp.example.com/activate",
                    "interval": 0.01,
                }
            ],
            token_url: [
                {"error": "authorization_pending"},  # 第一轮：等待用户
                {"access_token": "AT1", "token_type": "bearer"},  # 第二轮：授权完成
            ],
        }
    )
    slept: list[float] = []
    result = device_login(
        issuer="https://idp.example.com",
        client_id="cid",
        endpoints=endpoints,
        post_json=post,
        transport=_fake_transport(
            {"sub": "u1", "preferred_username": "lin.xu", "name": "林徐", "email": "lin.xu@example.com"}
        ),
        sleep=slept.append,
    )
    assert isinstance(result, DeviceFlowResult)
    assert result.status == "ok"
    assert result.user_code == "ABCD-EFGH"
    assert result.claims["user_id"].endswith(":u1")
    assert result.claims["roles"] == ["developer"]
    assert slept, "authorization_pending 之间应有轮询间隔"


def test_device_login_expired_token_is_failed() -> None:
    device_url = "https://idp.example.com/device"
    token_url = "https://idp.example.com/token"
    endpoints = {
        "device_endpoint": device_url,
        "token_endpoint": token_url,
        "userinfo_endpoint": "https://idp.example.com/userinfo",
    }
    post = _fake_post(
        {
            device_url: [
                {
                    "device_code": "DC1",
                    "user_code": "X",
                    "verification_uri": "https://idp.example.com/activate",
                }
            ],
            token_url: [{"error": "expired_token"}],
        }
    )
    result = device_login(
        issuer="https://idp.example.com",
        client_id="cid",
        endpoints=endpoints,
        post_json=post,
        transport=_fake_transport({}),
        sleep=lambda _: None,
    )
    assert result.status == "failed"
    assert "过期" in result.detail


def test_device_login_idp_unreachable_is_failed_not_fake() -> None:
    result = device_login(
        issuer="https://idp.example.com",
        client_id="cid",
        endpoints={
            "device_endpoint": "https://idp.example.com/device",
            "token_endpoint": "https://idp.example.com/token",
            "userinfo_endpoint": "https://idp.example.com/userinfo",
        },
        post_json=lambda *_args, **_kw: (_ for _ in ()).throw(OSError("conn refused")),
        transport=_fake_transport({}),
        sleep=lambda _: None,
    )
    assert result.status == "failed"
    assert "conn refused" in result.detail


# ---------------------------------------------------------------------- #
# OIDC 设备流：discovery 归一 + 轮询各分支（此前只有 github 预设可用）
# ---------------------------------------------------------------------- #
def _endpoints_for() -> dict[str, str]:
    return {
        "device_endpoint": "https://idp.example.com/device",
        "token_endpoint": "https://idp.example.com/token",
        "userinfo_endpoint": "https://idp.example.com/userinfo",
    }


def test_endpoints_discovery_normalizes_device_authorization_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """标准 discovery 的 `device_authorization_endpoint` 必须归一成 `device_endpoint`。

    原实现按 discovery 原始键返回，而 `device_login` 取的是 `device_endpoint`：
    KeyError 被兜成「设备码申请失败」，于是**除 GitHub 预设外任何真实 IdP 都登不上**。
    这条用例锁死键名契约。
    """
    from specflow import oidc as oidc_mod

    doc = {
        "device_authorization_endpoint": "https://idp.example.com/device",
        "token_endpoint": "https://idp.example.com/token",
        "userinfo_endpoint": "https://idp.example.com/userinfo",
    }
    monkeypatch.setattr(
        oidc_mod, "_default_transport", lambda *_a, **_k: (200, json.dumps(doc).encode("utf-8"))
    )
    resolved = oidc_mod._endpoints("https://idp.example.com")
    assert resolved["device_endpoint"] == "https://idp.example.com/device"
    assert resolved["token_endpoint"] == "https://idp.example.com/token"
    assert resolved["userinfo_endpoint"] == "https://idp.example.com/userinfo"


def test_device_login_through_discovery_end_to_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """走 discovery（不注入 endpoints）也要能跑完整流程。"""
    from specflow import oidc as oidc_mod

    doc = {
        "device_authorization_endpoint": "https://idp.example.com/device",
        "token_endpoint": "https://idp.example.com/token",
        "userinfo_endpoint": "https://idp.example.com/userinfo",
    }
    monkeypatch.setattr(
        oidc_mod, "_default_transport", lambda *_a, **_k: (200, json.dumps(doc).encode("utf-8"))
    )
    post = _fake_post(
        {
            doc["device_authorization_endpoint"]: [
                {"device_code": "DC", "user_code": "U", "verification_uri": "v", "interval": 0.01}
            ],
            doc["token_endpoint"]: [{"access_token": "AT"}],
        }
    )
    result = device_login(
        issuer="https://idp.example.com",
        client_id="cid",
        post_json=post,
        transport=_fake_transport({"sub": "u1", "preferred_username": "lin.xu"}),
        sleep=lambda _: None,
    )
    assert result.status == "ok"
    assert result.claims["user_id"] == "https://idp.example.com:u1"


def test_device_login_discovery_unreachable_is_unsupported(monkeypatch: pytest.MonkeyPatch) -> None:
    from specflow import oidc as oidc_mod

    def boom(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("dns fail")

    monkeypatch.setattr(oidc_mod, "_default_transport", boom)
    result = device_login(issuer="https://idp.example.com", client_id="cid")
    assert result.status == "unsupported"
    assert "discovery" in result.detail


def test_device_login_discovery_missing_field_is_unsupported(monkeypatch: pytest.MonkeyPatch) -> None:
    from specflow import oidc as oidc_mod

    monkeypatch.setattr(
        oidc_mod,
        "_default_transport",
        lambda *_a, **_k: (200, b'{"token_endpoint": "https://idp.example.com/token"}'),
    )
    result = device_login(issuer="https://idp.example.com", client_id="cid")
    assert result.status == "unsupported"
    assert "device_authorization_endpoint" in result.detail


def test_device_login_slow_down_increases_interval() -> None:
    """slow_down 必须把间隔加 5s（RFC 8628 §3.5），否则会被 IdP 一直踢。"""
    endpoints = _endpoints_for()
    post = _fake_post(
        {
            endpoints["device_endpoint"]: [
                {"device_code": "DC", "user_code": "U", "verification_uri": "v", "interval": 1.0}
            ],
            endpoints["token_endpoint"]: [
                {"error": "slow_down"},
                {"error": "slow_down"},
                {"access_token": "AT"},
            ],
        }
    )
    slept: list[float] = []
    result = device_login(
        issuer="https://idp.example.com",
        client_id="cid",
        endpoints=endpoints,
        post_json=post,
        transport=_fake_transport({"sub": "u1"}),
        sleep=slept.append,
    )
    assert result.status == "ok"
    assert slept == [6.0, 10.0]  # 1+5；6+5=11 但单次 sleep 上限 10


def test_device_login_access_denied_surfaces_description() -> None:
    endpoints = _endpoints_for()
    post = _fake_post(
        {
            endpoints["device_endpoint"]: [{"device_code": "DC", "user_code": "U", "verification_uri": "v"}],
            endpoints["token_endpoint"]: [{"error": "access_denied", "error_description": "user refused"}],
        }
    )
    result = device_login(
        issuer="https://idp.example.com",
        client_id="cid",
        endpoints=endpoints,
        post_json=post,
        transport=_fake_transport({"sub": "u1"}),
        sleep=lambda _: None,
    )
    assert result.status == "failed"
    assert "access_denied" in result.detail
    assert "user refused" in result.detail


def test_device_login_missing_access_token_is_failed() -> None:
    endpoints = _endpoints_for()
    post = _fake_post(
        {
            endpoints["device_endpoint"]: [{"device_code": "DC", "user_code": "U", "verification_uri": "v"}],
            endpoints["token_endpoint"]: [{"token_type": "bearer"}],
        }
    )
    result = device_login(
        issuer="https://idp.example.com",
        client_id="cid",
        endpoints=endpoints,
        post_json=post,
        transport=_fake_transport({"sub": "u1"}),
        sleep=lambda _: None,
    )
    assert result.status == "failed"
    assert "access_token" in result.detail


def test_device_login_poll_timeout_stops_instead_of_looping_forever() -> None:
    endpoints = _endpoints_for()
    clock = {"t": 0.0}

    def post(url: str, _body: Any, _headers: Any, _timeout: float):
        if url == endpoints["device_endpoint"]:
            return 200, {"device_code": "DC", "user_code": "U", "verification_uri": "v", "interval": 1.0}
        return 200, {"error": "authorization_pending"}

    def sleep(seconds: float) -> None:
        clock["t"] += seconds

    result = device_login(
        issuer="https://idp.example.com",
        client_id="cid",
        endpoints=endpoints,
        post_json=post,
        transport=_fake_transport({"sub": "u1"}),
        sleep=sleep,
        now=lambda: clock["t"],
        poll_timeout_s=10,
    )
    assert result.status == "failed"
    assert "超时" in result.detail


def test_device_login_missing_device_code_is_failed() -> None:
    endpoints = _endpoints_for()
    post = _fake_post({endpoints["device_endpoint"]: [{"user_code": "U"}]})
    result = device_login(
        issuer="https://idp.example.com",
        client_id="cid",
        endpoints=endpoints,
        post_json=post,
        transport=_fake_transport({"sub": "u1"}),
        sleep=lambda _: None,
    )
    assert result.status == "failed"
    assert "device_code" in result.detail


def test_device_login_userinfo_failure_is_failed() -> None:
    endpoints = _endpoints_for()
    post = _fake_post(
        {
            endpoints["device_endpoint"]: [{"device_code": "DC", "user_code": "U", "verification_uri": "v"}],
            endpoints["token_endpoint"]: [{"access_token": "AT"}],
        }
    )

    def transport(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("ui down")

    result = device_login(
        issuer="https://idp.example.com",
        client_id="cid",
        endpoints=endpoints,
        post_json=post,
        transport=transport,
        sleep=lambda _: None,
    )
    assert result.status == "failed"
    assert "userinfo" in result.detail


def test_device_login_userinfo_without_subject_is_failed() -> None:
    endpoints = _endpoints_for()
    post = _fake_post(
        {
            endpoints["device_endpoint"]: [{"device_code": "DC", "user_code": "U", "verification_uri": "v"}],
            endpoints["token_endpoint"]: [{"access_token": "AT"}],
        }
    )
    result = device_login(
        issuer="https://idp.example.com",
        client_id="cid",
        endpoints=endpoints,
        post_json=post,
        transport=_fake_transport({"name": "无名"}),
        sleep=lambda _: None,
    )
    assert result.status == "failed"
    assert "用户标识" in result.detail


def test_http_post_json_rejects_plain_http() -> None:
    """IdP 端点只允许 https——明文 HTTP 直接拒绝，不发请求。"""
    from specflow.errors import UsageError
    from specflow.oidc import _http_post_json

    with pytest.raises(UsageError):
        _http_post_json("http://idp.example.com/token", {}, {}, 1.0)
