"""平台适配层入口（docs/07 §5.9）。

    from specflow.platforms import get_platform
    platform = get_platform(settings)
    platform.whoami()

`PLATFORM_MODE=mock` → 本地 JSON（离线演示）；`PLATFORM_MODE=live` → HTTP REST
（`PLATFORM_BASE_URL` + `PLATFORM_TOKEN`）；`PLATFORM_MODE=local` → 本地真实执行
（真跑 CI / 真发 staging RPC / HMAC 身份令牌 / 真实文档与 feature 契约）。
`SPECFLOW_ENTERPRISE=1` 时外层再包一层弹性代理（重试/熔断/幂等/超时/审计），
调用方（S1/S4/S6 handler）无需感知实现差异。
"""

from __future__ import annotations

from specflow.config import Settings
from specflow.enterprise.runtime import maybe_runtime
from specflow.errors import UsageError
from specflow.platforms.base import PlatformAdapter
from specflow.platforms.http import HttpPlatform
from specflow.platforms.local import LocalPlatform
from specflow.platforms.mock import MockPlatform

__all__ = ["HttpPlatform", "LocalPlatform", "MockPlatform", "PlatformAdapter", "get_platform"]


def get_platform(settings: Settings) -> PlatformAdapter:
    """按 `settings.platform_mode` 返回平台适配器（企业级档位叠加弹性代理）。

    runtime 必须先于 inner 构造：LocalPlatform 初始化身份时会取同一个 runtime，
    提前放入缓存可避免 `get_platform → LocalPlatform → runtime` 的循环构造。
    """
    mode = (settings.platform_mode or "mock").strip().lower()
    runtime = maybe_runtime(settings)
    inner: PlatformAdapter
    if mode == "mock":
        inner = MockPlatform(settings)
    elif mode == "live":
        inner = HttpPlatform(settings)
    elif mode == "local":
        inner = LocalPlatform(settings, runtime=runtime)
    else:
        raise UsageError(f"未实现的平台模式：{mode}（可选 mock/live/local）")
    return runtime.wrap(inner) if runtime is not None else inner
