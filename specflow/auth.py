"""本地身份令牌：HMAC-SHA256 三段式令牌的签发与校验（stdlib only）。

`PLATFORM_MODE=local` 用它替代硬编码的 `SPECFLOW_OWNER`：门控操作人、文档认领人、
RPC 调用方身份都从**带签名、带过期时间**的令牌里解析，令牌被篡改或过期即拒绝。
这是「SSO 统一认证复用全流程身份」的本地等价实现；接真实企业 SSO 时只需替换
`LocalPlatform.whoami()` 的取令牌方式，验证与下游消费逻辑不变。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from specflow.errors import PlatformError

__all__ = [
    "default_claims",
    "ensure_identity",
    "identity_path",
    "issue_token",
    "load_or_create_secret",
    "verify_token",
]

_HEADER = {"alg": "HS256", "typ": "JWT", "kid": "specflow-local-v1"}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _secret_bytes(secret: bytes | str) -> bytes:
    return secret if isinstance(secret, bytes) else str(secret).encode("utf-8")


def issue_token(
    claims: Mapping[str, Any],
    secret: bytes | str,
    ttl_s: int = 86400,
    *,
    kid: str | None = None,
) -> str:
    """签发令牌；claims 里的 iat/exp/iss 可覆盖，但 exp 必须晚于当前时间。

    `kid` 供企业级密钥轮换使用；v2.0 调用方不传时行为完全不变。
    """
    now = int(time.time())
    payload = dict(claims)
    payload.setdefault("iat", now)
    payload.setdefault("exp", now + max(1, int(ttl_s)))
    payload.setdefault("iss", "specflow-local")
    header = dict(_HEADER)
    if kid:
        header["kid"] = str(kid)
    head = _b64(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    body = _b64(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    signing = f"{head}.{body}".encode("ascii")
    signature = hmac.new(_secret_bytes(secret), signing, hashlib.sha256).digest()
    return f"{head}.{body}.{_b64(signature)}"


def _resolve_secret(secret: Any, kid: str) -> bytes | str:
    """企业级多密钥表：按 header.kid 取密钥；只有一把密钥时兼容旧 kid。"""
    if isinstance(secret, Mapping) and not isinstance(secret, (str, bytes, bytearray)):
        table = dict(secret)
        if kid and kid in table:
            return table[kid]
        if len(table) == 1:
            return next(iter(table.values()))
        raise PlatformError(
            f"令牌 kid={kid or '（缺失）'} 没有对应密钥（已登记：{'、'.join(sorted(map(str, table)))}）"
        )
    return secret


def verify_token(token: str, secret: bytes | str | Mapping[str, bytes]) -> dict[str, Any]:
    """验签 + 校验过期；任何异常统一抛 `PlatformError`，不静默放行。

    `secret` 为单把密钥时与 v2.0 完全一致；传 `{kid: secret}` 时按 header.kid 选密钥，
    使密钥轮换后旧令牌仍可验证。
    """
    text = (token or "").strip()
    parts = text.split(".")
    if len(parts) != 3 or not all(parts):
        raise PlatformError("身份令牌格式非法（应为三段式 header.payload.signature）")
    try:
        header = json.loads(_unb64(parts[0]).decode("utf-8"))
        kid = str(header.get("kid") or "") if isinstance(header, dict) else ""
    except (ValueError, UnicodeDecodeError, binascii.Error):
        kid = ""
    expected = hmac.new(
        _secret_bytes(_resolve_secret(secret, kid)),
        f"{parts[0]}.{parts[1]}".encode("ascii"),
        hashlib.sha256,
    ).digest()
    try:
        provided = _unb64(parts[2])
    except (ValueError, binascii.Error) as exc:
        raise PlatformError("身份令牌签名段不是合法 base64url") from exc
    if not hmac.compare_digest(provided, expected):
        raise PlatformError("身份令牌签名校验失败（令牌被篡改或密钥不匹配）")
    try:
        payload = json.loads(_unb64(parts[1]).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise PlatformError("身份令牌 payload 不是合法 JSON") from exc
    if not isinstance(payload, dict):
        raise PlatformError("身份令牌 payload 必须是对象")
    try:
        expires = int(payload.get("exp", 0))
    except (TypeError, ValueError) as exc:
        raise PlatformError("身份令牌缺少合法 exp") from exc
    if expires < int(time.time()):
        raise PlatformError("身份令牌已过期，请重新签发（specflow auth issue）")
    return payload


def load_or_create_secret(path: Path) -> bytes:
    """密钥落盘复用；首次使用时随机生成 32 字节，保证跨进程身份可验证。"""
    target = Path(path)
    if target.is_file():
        existing = target.read_bytes()
        if existing:
            return existing
    target.parent.mkdir(parents=True, exist_ok=True)
    secret = os.urandom(32)
    target.write_bytes(secret)
    try:  # 签名密钥在 POSIX 上仅本人可读（审计 P1-15）
        os.chmod(target, 0o600)
    except OSError:
        pass
    return secret


def default_claims(settings: Any) -> dict[str, Any]:
    """默认身份：最小权限，仅 developer。

    fail-closed：审批权（`gate-approver`）绝不随默认身份自动授予，
    必须由配置 `SPECFLOW_ENTERPRISE_ROLE` 或外部签发的令牌显式给出。
    """
    owner = str(getattr(settings, "owner", "") or "specflow-user").strip()
    user_id = owner.replace(" ", ".").lower()
    configured = str(getattr(settings, "enterprise_default_role", "") or "").strip()
    roles = ["developer"]
    if configured and configured not in roles:
        roles.append(configured)
    return {
        "user_id": user_id,
        "name": owner,
        "display_name": owner,
        "email": f"{user_id}@local.specflow",
        "roles": roles,
        "teams": ["platform"],
    }


def identity_path(settings: Any) -> Path:
    return Path(settings.spec_dir) / "platform" / "identity.json"


def ensure_identity(settings: Any, ttl_s: int = 86400) -> dict[str, Any]:
    """返回 `{token, secret, claims, source}`。

    优先级：环境变量 `PLATFORM_TOKEN`（外部签发的令牌）> 已落盘令牌 > 现场签发。
    `SPECFLOW_ORG_SECRET` 可显式指定密钥，便于多仓库共享同一身份域。
    """
    secret_file = Path(settings.spec_dir) / "platform" / "identity.key"
    configured = str(getattr(settings, "org_secret", "") or "").strip()
    secret: bytes | str = configured or load_or_create_secret(secret_file)

    env_token = str(getattr(settings, "platform_token", "") or "").strip()
    store = identity_path(settings)
    if env_token:
        claims = verify_token(env_token, secret)
        return {"token": env_token, "secret": secret, "claims": claims, "source": "env-token"}

    if store.is_file():
        try:
            saved = json.loads(store.read_text(encoding="utf-8"))
            token = str(saved.get("token") or "")
            claims = verify_token(token, secret)
            return {"token": token, "secret": secret, "claims": claims, "source": "issued-token"}
        except (OSError, ValueError, PlatformError):
            pass  # 过期/损坏 → 现场重签

    claims = default_claims(settings)
    token = issue_token(claims, secret, ttl_s=ttl_s)
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(
        json.dumps(
            {"token": token, "issued_by": "specflow auth issue", **claims}, ensure_ascii=False, indent=2
        ),
        encoding="utf-8",
    )
    try:
        os.chmod(store, 0o600)
    except OSError:
        pass
    return {"token": token, "secret": secret, "claims": claims, "source": "issued-token"}
