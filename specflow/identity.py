"""操作人身份解析：`--as` 优先；live/local 平台用平台 `whoami()`；mock 用 `SPECFLOW_OWNER`。

对应“基于 SSO 统一认证复用全流程身份”的设计：`PLATFORM_MODE=live`（企业网关）
或 `local`（HMAC 签名令牌）时，门控默认操作人来自已验证身份，不再依赖本地默认值；
显式 `--as` 仍可覆盖（审计/代操作）。
"""

from __future__ import annotations

from specflow.config import Settings
from specflow.errors import PlatformError
from specflow.platforms import get_platform


def resolve_operator(settings: Settings, explicit: str | None = None) -> str:
    candidate = (explicit or "").strip()
    if candidate:
        return candidate
    if settings.platform_mode in {"live", "local"}:
        user = get_platform(settings).whoami()
        name = str(user.get("name") or user.get("user_id") or "").strip()
        if not name:
            raise PlatformError("SSO whoami 未返回 name/user_id，无法记录门控操作人")
        return name
    return settings.owner
