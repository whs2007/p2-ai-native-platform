"""平台契约规范：`PlatformAdapter` 的 12 个方法 ↔ HTTP 端点（docs/18）。

这一份是**单一事实源**：`HttpPlatform` 用它拼路径，符合性运行器用它生成请求，
接入指南与 ADR-021 引用它。以前端点清单只写在 `http.py` 的模块注释里，
改了实现不会自动反映到文档，也无法对任意第三方实现做黑盒验证。

约束：

- 路径模板里的 ``{name}`` 一律用 ``quote(..., safe="")`` 转义，防路径穿越；
- ``response_keys`` 是**必填键**，实现方可以加字段但不得改名；
- ``body_keys`` 是请求体的必填键，只用于文档与符合性检查，不做服务端校验；
- `docs_download` 返回二进制而非 JSON，`binary=True` 标记这条例外。
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote

CONTRACT_VERSION = "1.0"

API_PREFIX = "/api/v1"


@dataclass(frozen=True)
class Endpoint:
    """一个可被黑盒验证的 HTTP 端点。"""

    name: str
    method: str
    path: str
    response_keys: tuple[str, ...] = ()
    body_keys: tuple[str, ...] = ()
    auth_required: bool = True
    binary: bool = False

    def render(self, **params: object) -> str:
        """按模板生成路径；参数缺失直接抛 KeyError，绝不拼接未转义的原始值。"""
        rendered = self.path
        for key, value in params.items():
            rendered = rendered.replace("{" + key + "}", quote(str(value), safe=""))
        if "{" in rendered or "}" in rendered:
            raise ValueError(f"端点 {self.name} 还有未填充的参数：{rendered}")
        return rendered


def _endpoint(
    name: str,
    method: str,
    path: str,
    response_keys: tuple[str, ...],
    body_keys: tuple[str, ...] = (),
    *,
    binary: bool = False,
) -> Endpoint:
    return Endpoint(
        name=name,
        method=method,
        path=f"{API_PREFIX}{path}",
        response_keys=response_keys,
        body_keys=body_keys,
        binary=binary,
    )


#: 与 `PlatformAdapter` 的 12 个方法一一对应；顺序即符合性检查顺序。
ENDPOINTS: dict[str, Endpoint] = {
    "whoami": _endpoint("whoami", "GET", "/sso/whoami", ("user_id", "name", "roles")),
    "docs_list": _endpoint("docs_list", "GET", "/docs", ("items",)),
    "docs_get": _endpoint("docs_get", "GET", "/docs/{doc_id}", ("doc_id", "title", "text")),
    "docs_claim": _endpoint(
        "docs_claim", "POST", "/docs/{doc_id}/claim", ("doc_id", "claimed_by", "claimed"), ("owner",)
    ),
    "docs_ocr": _endpoint("docs_ocr", "POST", "/docs/{doc_id}/ocr", ("doc_id", "images", "text", "count")),
    "docs_download": _endpoint(
        "docs_download", "GET", "/docs/{doc_id}/download", ("content", "content_type", "bytes"), binary=True
    ),
    "feature_create": _endpoint(
        "feature_create",
        "POST",
        "/features",
        ("feature_id", "name", "branch", "owner", "created"),
        ("name", "owner"),
    ),
    "feature_bind": _endpoint(
        "feature_bind",
        "POST",
        "/features/{feature_id}/bind",
        ("feature_id", "task_id", "branch", "bound"),
        ("task_id", "branch"),
    ),
    "feature_contract": _endpoint(
        "feature_contract", "GET", "/features/{feature_id}/contract", ("feature_id", "branch")
    ),
    "pipeline_trigger": _endpoint(
        "pipeline_trigger", "POST", "/pipelines", ("run_id", "branch"), ("branch",)
    ),
    "pipeline_status": _endpoint(
        "pipeline_status", "GET", "/pipelines/{run_id}", ("run_id", "status", "duration_s", "url")
    ),
    "rpc_call": _endpoint("rpc_call", "POST", "/rpc/{method}", ("ok", "method")),
}


def api_path(name: str, **params: object) -> str:
    """按端点名生成路径；`HttpPlatform` 与符合性运行器共用。"""
    try:
        endpoint = ENDPOINTS[name]
    except KeyError as exc:
        raise ValueError(f"未知平台端点：{name}") from exc
    return endpoint.render(**params)


def endpoint_method(name: str) -> str:
    return ENDPOINTS[name].method


def required_response_keys(name: str) -> tuple[str, ...]:
    return ENDPOINTS[name].response_keys


__all__ = [
    "API_PREFIX",
    "CONTRACT_VERSION",
    "ENDPOINTS",
    "Endpoint",
    "api_path",
    "endpoint_method",
    "required_response_keys",
]
