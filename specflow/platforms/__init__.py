"""平台适配层入口（docs/07 §5.9）。

    from specflow.platforms import get_platform
    platform = get_platform(settings)
    platform.whoami()

`PLATFORM_MODE=mock` → 本地 JSON（离线演示）；`PLATFORM_MODE=live` → HTTP REST
（`PLATFORM_BASE_URL` + `PLATFORM_TOKEN`，对端需实现 `contract.py` 的 12 端点）；
`PLATFORM_MODE=local` → 本地真实执行（真跑 CI / 真发 staging RPC / HMAC 身份）；
`PLATFORM_MODE=oss` → 真实开源组件（GitHub Actions / Issues / OAuth / 公网 staging）。
`SPECFLOW_ENTERPRISE=1` 时外层再包一层弹性代理（重试/熔断/幂等/超时/审计），
调用方（S1/S4/S6 handler）无需感知实现差异。
`SPECFLOW_PLATFORM_PREFLIGHT=1` 时在构造后做只读预检，对端不合契约直接 fail-fast。
"""

from __future__ import annotations

from specflow.config import Settings
from specflow.enterprise.runtime import maybe_runtime
from specflow.errors import PlatformError, UsageError
from specflow.platforms.base import PlatformAdapter
from specflow.platforms.conformance import preflight
from specflow.platforms.http import HttpPlatform
from specflow.platforms.local import LocalPlatform
from specflow.platforms.mock import MockPlatform
from specflow.platforms.oss import OssPlatform

__all__ = [
    "HttpPlatform",
    "LocalPlatform",
    "MockPlatform",
    "OssPlatform",
    "PlatformAdapter",
    "get_platform",
]


def _run_preflight(inner: PlatformAdapter, settings: Settings) -> None:
    """只读预检：live 跑契约四项，oss 验真实 GitHub 身份；不写业务数据。"""
    mode = settings.platform_mode
    if mode == "live":
        report = preflight(settings.platform_base_url, settings.platform_token)
        if not report.is_ok():
            raise PlatformError(
                f"平台启动预检未通过：{report.failed} 项不符\n{report.render()}",
                hint="用 python scripts/platform_conformance.py --base-url ... 查看逐项结果",
            )
    elif mode == "oss":
        identity = inner.whoami()
        if not identity.get("authenticated"):
            raise PlatformError("OSS 身份预检失败：GitHub OAuth token 未通过 /user 校验")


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
    elif mode == "oss":
        inner = OssPlatform(settings)
    else:
        raise UsageError(f"未实现的平台模式：{mode}（可选 mock/live/local/oss）")
    if settings.platform_preflight and mode in {"live", "oss"}:
        _run_preflight(inner, settings)
    return runtime.wrap(inner) if runtime is not None else inner
