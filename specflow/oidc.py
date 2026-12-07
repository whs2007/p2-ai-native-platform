"""OIDC Device Authorization Grant（RFC 8628）——B1 / 矩阵 #39。

目标：在公开 IdP（GitHub device flow 或任意标准 OIDC issuer）拿到**可验的真实身份**，
再映射成本地 HMAC 令牌，让 RBAC / 审计链路无缝衔接。

fail-closed 边界（与 ADR-025 一致）：
- 未配置 issuer / client_id → `unsupported`，不弹交互；
- IdP 不可达 / 轮询超时 / `expired_token` → `failed`，附原因；
- 登录成功也**只发默认角色 `[developer]`**——OIDC 不自动带审批权，
  `gate-approver` 必须走本地显式 `auth issue --role`，与 A2-3 的默认收缩一致。

网络传输（`transport`）与睡眠（`sleep`）均为可注入参数：单测零网络。
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from specflow.errors import UsageError

__all__ = ["GITHUB_DEVICE", "DeviceFlowResult", "device_login", "to_claims"]

DEFAULT_SCOPE = "openid profile email"
POLL_TIMEOUT_S = 120.0

#: GitHub 设备流端点（无需 client_secret，公开可用）
GITHUB_DEVICE = {
    "device_endpoint": "https://github.com/login/device/code",
    "token_endpoint": "https://github.com/login/oauth/access_token",
    "userinfo_endpoint": "https://api.github.com/user",
}


@dataclass
class DeviceFlowResult:
    """一次设备流登录的终态。`status` 三态：ok / unsupported / failed。"""

    status: str
    provider: str = ""
    verification_uri: str = ""
    user_code: str = ""
    claims: dict[str, Any] = field(default_factory=dict)
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "provider": self.provider,
            "verification_uri": self.verification_uri,
            "user_code": self.user_code,
            "claims": self.claims,
            "detail": self.detail,
        }


Transport = Callable[[str, str, bytes, Mapping[str, str], float], tuple[int, bytes]]
PostJson = Callable[[str, Mapping[str, str], Mapping[str, str], float], tuple[int, dict[str, Any]]]


def _http_post_json(
    url: str,
    body: Mapping[str, str],
    headers: Mapping[str, str],
    timeout: float,
) -> tuple[int, dict[str, Any]]:
    if not url.startswith("https://"):  # IdP 端点只允许 https（discovery/github 预设已保证，双保险）
        raise UsageError(f"OIDC 端点必须是 https：{url}")
    data = urllib.parse.urlencode(body).encode("utf-8")
    merged = {"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded", **headers}
    request = urllib.request.Request(url, data=data, headers=merged, method="POST")
    # https-only 已在上方强制校验；nosec 只为压掉 B310 对 urlopen 的通用告警
    with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310
        payload = json.loads(response.read().decode("utf-8", errors="replace"))
    return response.status, (payload if isinstance(payload, dict) else {})


def _default_transport(
    url: str, method: str, body: bytes, headers: Mapping[str, str], timeout: float
) -> tuple[int, bytes]:
    if not url.startswith("https://"):  # IdP 端点只允许 https（discovery/github 预设已保证，双保险）
        raise UsageError(f"OIDC 端点必须是 https：{url}")
    request = urllib.request.Request(
        url, data=body if method == "POST" else None, headers=headers, method=method
    )
    # https-only 已在上方强制校验；nosec 只为压掉 B310 对 urlopen 的通用告警
    with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310
        return response.status, response.read()


def _endpoints(issuer: str) -> dict[str, str]:
    """解析端点。`github` 是内置预设；标准 issuer 走 discovery；不支持的形式报配置错误。

    返回值与 `GITHUB_DEVICE` 用同一套键（`device_endpoint` / `token_endpoint` /
    `userinfo_endpoint`）。discovery 文档里该字段叫 `device_authorization_endpoint`，
    必须在归一化时就改名——否则 `device_login` 取不到，任何标准 IdP 都会以
    「设备码申请失败」告终（只剩 GitHub 预设能用）。
    """
    if issuer.strip().lower() == "github":
        return dict(GITHUB_DEVICE)
    if not issuer.lower().startswith("https://"):
        raise UsageError(f"OIDC issuer 非法：{issuer!r}（支持预设 'github' 或 https:// 开头的标准 issuer）")
    discovery = issuer.rstrip("/") + "/.well-known/openid-configuration"
    try:
        _, raw = _default_transport(discovery, "GET", b"", {"Accept": "application/json"}, 10.0)
        doc = json.loads(raw.decode("utf-8", errors="replace"))
    except Exception as exc:
        raise UsageError(
            f"OIDC discovery 不可达（{discovery}）：{exc}——请检查网络或改用 --github 预设"
        ) from exc
    required = ("device_authorization_endpoint", "token_endpoint", "userinfo_endpoint")
    missing = [key for key in required if not doc.get(key)]
    if missing:
        raise UsageError(f"OIDC discovery 缺少端点字段：{', '.join(missing)}（该 IdP 可能不支持设备流）")
    return {
        "device_endpoint": str(doc["device_authorization_endpoint"]),
        "token_endpoint": str(doc["token_endpoint"]),
        "userinfo_endpoint": str(doc["userinfo_endpoint"]),
    }


def device_login(
    *,
    issuer: str,
    client_id: str,
    scope: str = DEFAULT_SCOPE,
    poll_timeout_s: float = POLL_TIMEOUT_S,
    endpoints: dict[str, str] | None = None,
    transport: Transport | None = None,
    post_json: PostJson | None = None,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.monotonic,
) -> DeviceFlowResult:
    """跑完一次设备授权流；任何不可用路径都显式说明，不伪造身份。

    `endpoints` 允许调用方直接注入端点表（单测零网络；生产端走 discovery）。
    """
    issuer = str(issuer or "").strip()
    client_id = str(client_id or "").strip()
    if not issuer or not client_id:
        return DeviceFlowResult(
            status="unsupported",
            detail="未配置 SPECFLOW_OIDC_ISSUER / SPECFLOW_OIDC_CLIENT_ID（或命令行 --issuer / --client-id），设备流不可用",
        )
    try:
        resolved = _endpoints(issuer) if endpoints is None else endpoints
    except UsageError as exc:
        return DeviceFlowResult(status="unsupported", detail=str(exc))

    provider = "github" if issuer.strip().lower() == "github" else issuer
    transport_fn = transport or _default_transport
    post_fn = post_json or _http_post_json
    headers = {"Accept": "application/json", "User-Agent": "specflow-oidc"}

    # 1) 申请设备码
    try:
        _, device_doc = post_fn(
            resolved["device_endpoint"],
            {"client_id": client_id, **({"scope": scope} if scope else {})},
            headers,
            10.0,
        )
    except Exception as exc:
        return DeviceFlowResult(status="failed", provider=provider, detail=f"设备码申请失败：{exc}")
    device_code = str(device_doc.get("device_code") or "")
    interval = float(device_doc.get("interval") or 5.0)
    if not device_code:
        return DeviceFlowResult(
            status="failed", provider=provider, detail=f"IdP 未返回 device_code：{device_doc}"
        )

    # 2) 轮询令牌（RFC 8628 §3.4）
    deadline = now() + max(5.0, poll_timeout_s)
    token = ""
    while now() < deadline:
        try:
            _, token_doc = post_fn(
                resolved["token_endpoint"],
                {
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "device_code": device_code,
                    "client_id": client_id,
                },
                headers,
                10.0,
            )
        except Exception as exc:
            return DeviceFlowResult(status="failed", provider=provider, detail=f"令牌轮询网络错误：{exc}")
        error = str(token_doc.get("error") or "")
        if error == "authorization_pending":
            sleep(min(interval, 10.0))
            continue
        if error == "slow_down":
            interval += 5.0
            sleep(min(interval, 10.0))
            continue
        if error == "expired_token":
            return DeviceFlowResult(status="failed", provider=provider, detail="设备码已过期，请重新登录")
        if error:
            return DeviceFlowResult(
                status="failed",
                provider=provider,
                detail=f"IdP 拒绝：{error}（{token_doc.get('error_description', '')}）",
            )
        token = str(token_doc.get("access_token") or "")
        if not token:
            return DeviceFlowResult(
                status="failed", provider=provider, detail=f"IdP 未返回 access_token：{token_doc}"
            )
        break
    if not token:
        return DeviceFlowResult(
            status="failed", provider=provider, detail=f"轮询超时（{poll_timeout_s}s）未获授权"
        )

    # 3) 拉取身份
    try:
        _, raw_user = transport_fn(
            resolved["userinfo_endpoint"],
            "GET",
            b"",
            {**headers, "Authorization": f"Bearer {token}"},
            10.0,
        )
        userinfo = json.loads(raw_user.decode("utf-8", errors="replace"))
    except Exception as exc:
        return DeviceFlowResult(status="failed", provider=provider, detail=f"userinfo 获取失败：{exc}")
    if not isinstance(userinfo, dict) or (not userinfo.get("sub") and not userinfo.get("id")):
        return DeviceFlowResult(
            status="failed", provider=provider, detail=f"userinfo 无法解析出用户标识：{userinfo}"
        )

    return DeviceFlowResult(
        status="ok",
        provider=provider,
        verification_uri=str(device_doc.get("verification_uri") or ""),
        user_code=str(device_doc.get("user_code") or ""),
        claims=to_claims(userinfo, provider=provider),
    )


def to_claims(userinfo: Mapping[str, Any], *, provider: str) -> dict[str, Any]:
    """IdP 身份 → 本地 claims。**角色只给默认 `[developer]`**：审批权必须本地显式授予。

    标准 OIDC 用 `sub/name/email`；GitHub 用 `id/login/name/email`。
    """
    sub = str(userinfo.get("sub") or userinfo.get("id") or "").strip()
    login = str(userinfo.get("preferred_username") or userinfo.get("login") or "").strip()
    name = str(userinfo.get("name") or login or sub).strip()
    email = str(userinfo.get("email") or "").strip()
    if not sub:
        raise UsageError("userinfo 缺少 sub/id，无法建立身份")
    return {
        "user_id": f"{provider}:{sub}",
        "name": name or login,
        "display_name": name or login,
        "email": email or (f"{login or sub}@oidc.specflow"),
        "roles": ["developer"],
        "teams": [],
        "idp": provider,
    }
