"""平台契约黑盒符合性检查（docs/18、ADR-021）。

与 `tests/unit/test_stub_server.py` 的区别：那份测试**绑死在内置 stub 上**，
这里只用端点规范 `contract.py` 生成请求，对**任意** `--base-url` 发黑盒 HTTP，
因此可以用来验证第三方自有实现、企业网关的替身，或 `PLATFORM_MODE=oss` 的适配器。
检查不复用 `HttpPlatform`，避免「用被测实现去验证被测实现」。

设计口径：

- 未知能力（HTTP 501 / 显式 unsupported）记 `SKIP` 而不是伪造 PASS；
- 严格模式下 `skipped > 0` 也算不通过（`allow_skip=True` 才放行），
  报告永远如实写出哪些能力没被验证；
- 所有请求走 `urllib` 标准库，超时有限，绝不写被测服务之外的任何文件。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from specflow.platforms.contract import CONTRACT_VERSION, ENDPOINTS, api_path
from specflow.util import ensure_http_url

DEFAULT_RPC_METHOD = "visit.import.validate"
DEFAULT_FEATURE_NAME = "specflow-conformance"
DEFAULT_OWNER = "conformance"
_UNSUPPORTED = ("unsupported", "not_implemented", "not implemented")


class ConformanceError(Exception):
    """无法建立连接或 URL 非法：整轮检查无法继续。"""


@dataclass
class CheckResult:
    name: str
    status: str  # PASS | FAIL | SKIP
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"name": self.name, "status": self.status, "detail": self.detail}


@dataclass
class ConformanceReport:
    base_url: str
    mode: str
    contract_version: str = CONTRACT_VERSION
    checks: list[CheckResult] = field(default_factory=list)

    @property
    def passed(self) -> int:
        return sum(item.status == "PASS" for item in self.checks)

    @property
    def failed(self) -> int:
        return sum(item.status == "FAIL" for item in self.checks)

    @property
    def skipped(self) -> int:
        return sum(item.status == "SKIP" for item in self.checks)

    def is_ok(self, *, allow_skip: bool = False) -> bool:
        return self.failed == 0 and (allow_skip or self.skipped == 0)

    def as_dict(self, *, allow_skip: bool = False) -> dict[str, Any]:
        return {
            "base_url": self.base_url,
            "mode": self.mode,
            "contract_version": self.contract_version,
            "passed": self.passed,
            "failed": self.failed,
            "skipped": self.skipped,
            "ok": self.is_ok(allow_skip=allow_skip),
            "allow_skip": allow_skip,
            "checks": [item.as_dict() for item in self.checks],
        }

    def render(self) -> str:
        lines = [f"平台契约符合性：{self.base_url}（{self.mode}，规范 v{self.contract_version}）"]
        for item in self.checks:
            lines.append(f"  [{item.status}] {item.name}: {item.detail}")
        lines.append(f"合计 {self.passed} PASS / {self.failed} FAIL / {self.skipped} SKIP")
        return "\n".join(lines)


def _decode(raw: bytes, content_type: str) -> dict[str, Any] | bytes:
    if "json" in content_type or raw.lstrip().startswith((b"{", b"[")):
        try:
            parsed = json.loads(raw.decode("utf-8", "replace"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return raw
        return parsed if isinstance(parsed, dict) else {"_value": parsed}
    return raw


def _request(
    base_url: str,
    method: str,
    path: str,
    *,
    token: str | None = None,
    payload: dict[str, Any] | None = None,
    timeout_s: float = 5.0,
) -> tuple[int, dict[str, Any] | bytes, str]:
    url = ensure_http_url(f"{base_url}{path}", source="--base-url")
    headers = {"Accept": "application/json", "User-Agent": "specflow-conformance/1.0"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        # URL 协议已由 ensure_http_url 校验；bandit 无法静态推断，故标 nosec
        with urllib.request.urlopen(request, timeout=timeout_s) as response:  # nosec B310
            raw = response.read()
            content_type = response.headers.get("Content-Type") or ""
            return response.status, _decode(raw, content_type), content_type
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        content_type = exc.headers.get("Content-Type") or ""
        return exc.code, _decode(raw, content_type), content_type
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ConformanceError(f"{method} {path} 无法连接：{exc}") from exc


def _is_unsupported(status: int, body: dict[str, Any] | bytes) -> bool:
    if status == 501:
        return True
    if isinstance(body, dict):
        text = str(body.get("error") or body.get("message") or "").lower()
        return any(marker in text for marker in _UNSUPPORTED)
    return False


def _missing_keys(body: dict[str, Any] | bytes, keys: tuple[str, ...]) -> list[str]:
    if not isinstance(body, dict):
        return list(keys)
    return [key for key in keys if key not in body]


def _get(
    report: ConformanceReport,
    name: str,
    token: str | None,
    path: str,
    *,
    expected: int = 200,
    keys: tuple[str, ...] = (),
    timeout_s: float,
) -> dict[str, Any] | None:
    """跑一项 GET/HEAD 风格的检查，返回解析出的 JSON 对象供后续步骤使用。"""
    status, body, _ = _request(report.base_url, "GET", path, token=token, timeout_s=timeout_s)
    if status in (401, 403) and not keys:
        report.checks.append(CheckResult(name, "PASS", f"{status} 正确拒绝未授权请求"))
        return None
    if _is_unsupported(status, body):
        report.checks.append(CheckResult(name, "SKIP", f"HTTP {status}：实现方声明不支持"))
        return None
    if status != expected:
        report.checks.append(CheckResult(name, "FAIL", f"期望 HTTP {expected}，实际 {status}"))
        return None
    missing = _missing_keys(body, keys)
    if missing:
        report.checks.append(CheckResult(name, "FAIL", f"响应缺少必填键：{', '.join(missing)}"))
        return None
    report.checks.append(CheckResult(name, "PASS", f"HTTP 200，必填键 {len(keys)} 项齐全"))
    return body if isinstance(body, dict) else None


def _post(
    report: ConformanceReport,
    name: str,
    token: str | None,
    path: str,
    payload: dict[str, Any],
    *,
    keys: tuple[str, ...],
    timeout_s: float,
) -> dict[str, Any] | None:
    status, body, _ = _request(
        report.base_url, "POST", path, token=token, payload=payload, timeout_s=timeout_s
    )
    if _is_unsupported(status, body):
        report.checks.append(CheckResult(name, "SKIP", f"HTTP {status}：实现方声明不支持"))
        return None
    if status != 200:
        report.checks.append(CheckResult(name, "FAIL", f"期望 HTTP 200，实际 {status}"))
        return None
    missing = _missing_keys(body, keys)
    if missing:
        report.checks.append(CheckResult(name, "FAIL", f"响应缺少必填键：{', '.join(missing)}"))
        return None
    report.checks.append(CheckResult(name, "PASS", f"HTTP 200，必填键 {len(keys)} 项齐全"))
    return body if isinstance(body, dict) else None


def run_conformance(
    base_url: str,
    token: str,
    *,
    quick: bool = False,
    doc_id: str | None = None,
    feature_name: str = DEFAULT_FEATURE_NAME,
    rpc_method: str = DEFAULT_RPC_METHOD,
    timeout_s: float = 5.0,
) -> ConformanceReport:
    """对任意实现跑黑盒检查；`quick=True` 只做启动预检（不产生写动作）。"""
    base = base_url.rstrip("/")
    report = ConformanceReport(base_url=base, mode="preflight" if quick else "full")
    endpoint = ENDPOINTS

    def guarded(name: str, path: str, token_value: str | None, expected: int) -> None:
        status, _body, _ct = _request(base, "GET", path, token=token_value, timeout_s=timeout_s)
        ok = status == expected or (expected in (401, 403) and status in (401, 403))
        report.checks.append(
            CheckResult(
                name,
                "PASS" if ok else "FAIL",
                f"HTTP {status}" + ("" if ok else f"，期望 {expected}"),
            )
        )

    try:
        guarded("auth_guard_no_token", api_path("whoami"), None, 401)
        guarded("auth_guard_bad_token", api_path("whoami"), "invalid-token", 401)
        guarded("unknown_path_404", "/api/v1/__conformance_unknown__", token, 404)
        _get(
            report,
            "whoami",
            token,
            api_path("whoami"),
            keys=endpoint["whoami"].response_keys,
            timeout_s=timeout_s,
        )
        if quick:
            return report

        listing = _get(
            report,
            "docs_list",
            token,
            api_path("docs_list"),
            keys=endpoint["docs_list"].response_keys,
            timeout_s=timeout_s,
        )
        items = listing.get("items") if isinstance(listing, dict) else None
        chosen = doc_id or (
            str(items[0].get("doc_id"))
            if isinstance(items, list) and items and isinstance(items[0], dict) and items[0].get("doc_id")
            else ""
        )
        if not chosen:
            report.checks.append(CheckResult("docs_list_items", "FAIL", "items 为空，无法继续后续检查"))

        if chosen:
            _get(
                report,
                "docs_get",
                token,
                api_path("docs_get", doc_id=chosen),
                keys=endpoint["docs_get"].response_keys,
                timeout_s=timeout_s,
            )
            _post(
                report,
                "docs_claim",
                token,
                api_path("docs_claim", doc_id=chosen),
                {"owner": DEFAULT_OWNER},
                keys=endpoint["docs_claim"].response_keys,
                timeout_s=timeout_s,
            )
            _post(
                report,
                "docs_ocr",
                token,
                api_path("docs_ocr", doc_id=chosen),
                {},
                keys=endpoint["docs_ocr"].response_keys,
                timeout_s=timeout_s,
            )
            status, body, content_type = _request(
                base, "GET", api_path("docs_download", doc_id=chosen), token=token, timeout_s=timeout_s
            )
            if status == 200 and isinstance(body, bytes) and len(body) > 0:
                report.checks.append(
                    CheckResult(
                        "docs_download", "PASS", f"{len(body)} 字节，{content_type or '无 content-type'}"
                    )
                )
            elif _is_unsupported(status, body):
                report.checks.append(CheckResult("docs_download", "SKIP", f"HTTP {status}：不支持"))
            else:
                report.checks.append(
                    CheckResult("docs_download", "FAIL", f"HTTP {status} 或未返回二进制正文")
                )
            escaped = _request(
                base, "GET", api_path("docs_get", doc_id="../../etc/passwd"), token=token, timeout_s=timeout_s
            )
            report.checks.append(
                CheckResult(
                    "path_traversal_rejected",
                    "PASS" if escaped[0] >= 400 else "FAIL",
                    f"路径穿越载荷返回 HTTP {escaped[0]}",
                )
            )

        feature = _post(
            report,
            "feature_create",
            token,
            api_path("feature_create"),
            {"name": feature_name, "owner": DEFAULT_OWNER},
            keys=endpoint["feature_create"].response_keys,
            timeout_s=timeout_s,
        )
        feature_id = (
            str(feature.get("feature_id")) if isinstance(feature, dict) and feature.get("feature_id") else ""
        )
        if not feature_id:
            report.checks.append(CheckResult("feature_create_id", "FAIL", "未返回 feature_id，跳过绑定检查"))
        else:
            _post(
                report,
                "feature_bind",
                token,
                api_path("feature_bind", feature_id=feature_id),
                {"task_id": "T-CONFORMANCE", "branch": "feature/conformance"},
                keys=endpoint["feature_bind"].response_keys,
                timeout_s=timeout_s,
            )
            _get(
                report,
                "feature_contract",
                token,
                api_path("feature_contract", feature_id=feature_id),
                keys=endpoint["feature_contract"].response_keys,
                timeout_s=timeout_s,
            )

        run = _post(
            report,
            "pipeline_trigger",
            token,
            api_path("pipeline_trigger"),
            {"branch": "feature/conformance"},
            keys=endpoint["pipeline_trigger"].response_keys,
            timeout_s=timeout_s,
        )
        run_id = str(run.get("run_id")) if isinstance(run, dict) and run.get("run_id") else ""
        if not run_id:
            report.checks.append(CheckResult("pipeline_trigger_id", "FAIL", "未返回 run_id，跳过状态检查"))
        else:
            _get(
                report,
                "pipeline_status",
                token,
                api_path("pipeline_status", run_id=run_id),
                keys=endpoint["pipeline_status"].response_keys,
                timeout_s=timeout_s,
            )

        _post(
            report,
            "rpc_call",
            token,
            api_path("rpc_call", method=rpc_method),
            {},
            keys=endpoint["rpc_call"].response_keys,
            timeout_s=timeout_s,
        )
    except ConformanceError as exc:
        report.checks.append(CheckResult("transport", "FAIL", str(exc)))
    except Exception as exc:  # pragma: no cover - 第三方实现可能返回任意形状
        report.checks.append(CheckResult("unexpected", "FAIL", f"{type(exc).__name__}: {exc}"))

    return report


def run_adapter_conformance(adapter: Any) -> ConformanceReport:
    """进程内验证任意 `PlatformAdapter` 的 12 个方法返回键。

    与 HTTP 黑盒检查并列：OSS 档位没有 12 端点网关，它是把 12 个方法直接映射到
    GitHub REST，因此用本函数验证「适配器有没有按契约返回」。两者口径不同，
    报告里 `mode=adapter` 明确标注，不混称为黑盒验证。

    实现方对某能力明确声明 unsupported 时记 SKIP（严格模式下仍不算通过），
    其余异常一律 FAIL——绝不把「没做」包装成「通过」。
    """
    report = ConformanceReport(base_url=f"adapter:{type(adapter).__name__}", mode="adapter")

    def invoke(name: str, call: Any, keys: tuple[str, ...]) -> dict[str, Any] | None:
        try:
            result = call()
        except Exception as exc:
            if any(marker in str(exc).lower() for marker in _UNSUPPORTED):
                report.checks.append(CheckResult(name, "SKIP", f"实现方声明不支持：{str(exc)[:120]}"))
            else:
                report.checks.append(CheckResult(name, "FAIL", f"{type(exc).__name__}: {exc}"))
            return None
        if not isinstance(result, dict):
            report.checks.append(CheckResult(name, "FAIL", f"返回值不是 dict：{type(result).__name__}"))
            return None
        missing = [key for key in keys if key not in result]
        if missing:
            report.checks.append(CheckResult(name, "FAIL", f"返回缺少必填键：{', '.join(missing)}"))
            return None
        report.checks.append(CheckResult(name, "PASS", f"必填键 {len(keys)} 项齐全"))
        return result

    invoke("whoami", adapter.whoami, ENDPOINTS["whoami"].response_keys)
    listing = invoke("docs_list", adapter.docs_list, ENDPOINTS["docs_list"].response_keys)
    items = listing.get("items") if isinstance(listing, dict) else None
    doc_id = (
        str(items[0].get("doc_id"))
        if isinstance(items, list) and items and isinstance(items[0], dict) and items[0].get("doc_id")
        else ""
    )
    if not doc_id:
        report.checks.append(CheckResult("docs_list_items", "FAIL", "items 为空，无法继续文档类检查"))
    else:
        invoke("docs_get", lambda: adapter.docs_get(doc_id), ENDPOINTS["docs_get"].response_keys)
        invoke(
            "docs_claim",
            lambda: adapter.docs_claim(doc_id, DEFAULT_OWNER),
            ENDPOINTS["docs_claim"].response_keys,
        )
        invoke("docs_ocr", lambda: adapter.docs_ocr(doc_id), ENDPOINTS["docs_ocr"].response_keys)
        invoke(
            "docs_download", lambda: adapter.docs_download(doc_id), ENDPOINTS["docs_download"].response_keys
        )

    feature = invoke(
        "feature_create",
        lambda: adapter.feature_create(DEFAULT_FEATURE_NAME, DEFAULT_OWNER),
        ENDPOINTS["feature_create"].response_keys,
    )
    feature_id = (
        str(feature.get("feature_id")) if isinstance(feature, dict) and feature.get("feature_id") else ""
    )
    if not feature_id:
        report.checks.append(CheckResult("feature_create_id", "FAIL", "未返回 feature_id，跳过绑定检查"))
    else:
        invoke(
            "feature_bind",
            lambda: adapter.feature_bind(feature_id, "T-CONFORMANCE", "feature/conformance"),
            ENDPOINTS["feature_bind"].response_keys,
        )
        invoke(
            "feature_contract",
            lambda: adapter.feature_contract(feature_id),
            ENDPOINTS["feature_contract"].response_keys,
        )

    run = invoke(
        "pipeline_trigger",
        lambda: adapter.pipeline_trigger("feature/conformance"),
        ENDPOINTS["pipeline_trigger"].response_keys,
    )
    run_id = str(run.get("run_id")) if isinstance(run, dict) and run.get("run_id") else ""
    if not run_id:
        report.checks.append(CheckResult("pipeline_trigger_id", "FAIL", "未返回 run_id，跳过状态检查"))
    else:
        invoke(
            "pipeline_status",
            lambda: adapter.pipeline_status(run_id),
            ENDPOINTS["pipeline_status"].response_keys,
        )
    invoke(
        "rpc_call",
        lambda: adapter.rpc_call(DEFAULT_RPC_METHOD, {}),
        ENDPOINTS["rpc_call"].response_keys,
    )
    return report


def preflight(base_url: str, token: str, *, timeout_s: float = 3.0) -> ConformanceReport:
    """启动预检：只做只读检查，不写任何业务数据。"""
    return run_conformance(base_url, token, quick=True, timeout_s=timeout_s)


__all__ = [
    "CheckResult",
    "ConformanceError",
    "ConformanceReport",
    "preflight",
    "run_adapter_conformance",
    "run_conformance",
]
