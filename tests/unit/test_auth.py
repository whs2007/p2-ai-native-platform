"""本地身份令牌：签发、验签、篡改、过期、密钥复用。"""

from __future__ import annotations

import json
import time

import pytest

from specflow import auth
from specflow.errors import PlatformError

SECRET = b"unit-test-secret-0123456789"


def test_issue_and_verify_roundtrip() -> None:
    token = auth.issue_token({"user_id": "lin.xu", "name": "lin.xu", "roles": ["approver"]}, SECRET)
    assert token.count(".") == 2
    claims = auth.verify_token(token, SECRET)
    assert claims["user_id"] == "lin.xu"
    assert claims["roles"] == ["approver"]
    assert claims["iss"] == "specflow-local"


def test_tampered_payload_is_rejected() -> None:
    token = auth.issue_token({"user_id": "lin.xu", "name": "lin.xu", "roles": ["viewer"]}, SECRET)
    head, _body, signature = token.split(".")
    forged = json.dumps(
        {"user_id": "root", "name": "root", "roles": ["admin"], "exp": int(time.time()) + 999}
    )
    import base64

    fake_body = base64.urlsafe_b64encode(forged.encode()).rstrip(b"=").decode()
    with pytest.raises(PlatformError, match="签名"):
        auth.verify_token(f"{head}.{fake_body}.{signature}", SECRET)


def test_wrong_secret_is_rejected() -> None:
    token = auth.issue_token({"name": "lin.xu"}, SECRET)
    with pytest.raises(PlatformError, match="签名"):
        auth.verify_token(token, b"another-secret")


def test_expired_token_is_rejected() -> None:
    token = auth.issue_token({"name": "lin.xu", "iat": 1, "exp": 2}, SECRET)
    with pytest.raises(PlatformError, match="过期"):
        auth.verify_token(token, SECRET)


def test_malformed_token_is_rejected() -> None:
    for bad in ("", "abc", "a.b", "a.b.c"):
        with pytest.raises(PlatformError):
            auth.verify_token(bad, SECRET)


def test_secret_is_stable_across_calls(tmp_path) -> None:
    path = tmp_path / "nested" / "identity.key"
    first = auth.load_or_create_secret(path)
    second = auth.load_or_create_secret(path)
    assert first == second and len(first) == 32
    assert path.is_file()


def test_ensure_identity_persists_and_reuses(tmp_path) -> None:
    from specflow.config import Settings

    settings = Settings.load(
        project_dir=tmp_path,
        overrides={
            "LLM_MODE": "mock",
            "PLATFORM_MODE": "local",
            "SPECFLOW_OWNER": "lin.xu",
        },
    )
    first = auth.ensure_identity(settings)
    second = auth.ensure_identity(settings)
    assert first["token"] == second["token"]
    assert first["claims"]["name"] == "lin.xu"
    assert auth.identity_path(settings).is_file()
