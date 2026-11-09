"""平台适配层：`PLATFORM_MODE=oss` 对接真实开源组件（docs/18、ADR-021）。

与 `live` 的区别：`live` 要求对端实现 specflow 的 12 端点契约；本档位**不要求**
任何中间网关，直接把 `PlatformAdapter` 的 12 个方法映射到真实外部系统：

=======================  =====================================================
子域                      真实动作
=======================  =====================================================
身份                      GitHub OAuth token → `GET /user`（不再自签 HMAC）
文档 / Feature            GitHub Issues 真读 / 真认领 / 真建 / 真写绑定评论
CI/CD                     GitHub Actions `workflow_dispatch` 真触发 + 真轮询 run
Staging RPC               公网 HTTPS 端点真发 POST，可选 HMAC 响应验签
OCR                       **不支持**：GitHub Issues 没有等价能力，明确报错
=======================  =====================================================

边界（不可逾越）：

- 这仍是**个人可复现的开源组件接入**，不是原型描述的企业内网
  docs-shuttle / 企业 CI/CD / SSO 网关；没有凭证时一律 fail-fast，不静默降级到 mock。
- 所有凭证只从环境变量读，绝不入库；默认 `PLATFORM_MODE=mock` 不受影响。
- 单元测试用 127.0.0.1 临时 HTTP 服务模拟 GitHub，全程不联网；
  真实联调是 CI 里手动触发的可选 job，需要显式配置 secrets。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from specflow.config import Settings
from specflow.errors import PlatformError
from specflow.util import ensure_http_url

_DOC_LABEL = "spec-doc"
_FEATURE_LABEL = "spec-feature"
_UNSUPPORTED_MARK = "unsupported"


def _slugify(text: str) -> str:
    """生成分支名片段。

    中文等非 ASCII 名称不能简单「删掉非法字符」——那样所有中文需求都会坍缩成
    同一个 `feature/feature`。这里用名称的 sha256 前缀兜底，保证稳定且互不冲突。
    """
    raw = str(text).strip().lower()
    ascii_slug = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
    if ascii_slug:
        return ascii_slug[:48]
    return f"n-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:10]}"


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


class OssPlatform:
    """GitHub Actions + Issues + OAuth 身份 + 公网 staging 的真实适配器。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.api_base = (settings.oss_github_api or "https://api.github.com").rstrip("/")
        self.repo = settings.oss_github_repo.strip().strip("/")
        self.token = settings.oss_github_token
        self.workflow_id = settings.oss_github_workflow.strip()
        self.staging_url = settings.oss_staging_url.rstrip("/")
        self.staging_token = settings.oss_staging_token
        self.staging_secret = settings.oss_staging_secret
        self.timeout_s = max(1.0, float(settings.platform_timeout_s))
        self.poll_attempts = max(1, settings.oss_poll_attempts)
        self.poll_interval_s = max(0.0, float(settings.oss_poll_interval_s))
        missing = [
            name
            for name, value in (
                ("SPECFLOW_OSS_GITHUB_TOKEN", self.token),
                ("SPECFLOW_OSS_GITHUB_REPO", self.repo),
                ("SPECFLOW_OSS_GITHUB_WORKFLOW", self.workflow_id),
            )
            if not value
        ]
        if missing:
            raise PlatformError(
                f"PLATFORM_MODE=oss 缺少配置：{'、'.join(missing)}",
                hint="见 docs/18 §4；凭证只从环境变量注入，不要写进仓库。",
            )

    # ------------------------------------------------------------------ #
    # HTTP：stdlib only，不做内置重试（由 enterprise 弹性代理统一负责）
    # ------------------------------------------------------------------ #
    def _request(
        self,
        method: str,
        url: str,
        payload: Mapping[str, Any] | None = None,
        *,
        token: str | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> tuple[int, dict[str, Any] | list[Any], dict[str, str]]:
        safe_url = ensure_http_url(url, source="OSS 平台地址")
        headers: dict[str, str] = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "specflow-oss/1.0",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if extra_headers:
            headers.update(dict(extra_headers))
        data: bytes | None = None
        if payload is not None:
            data = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(safe_url, data=data, headers=headers, method=method)
        try:
            # URL 协议已由 ensure_http_url 校验；bandit 无法静态推断，故标 nosec
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:  # nosec B310
                raw = response.read()
                status = response.status
                response_headers = {key.lower(): value for key, value in response.headers.items()}
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = exc.code
            response_headers = {key.lower(): value for key, value in exc.headers.items()}
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise PlatformError(f"OSS 平台请求失败：{method} {safe_url}；{exc}") from exc

        if not raw.strip():
            return status, {}, response_headers
        try:
            parsed = json.loads(raw.decode("utf-8", "replace"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PlatformError(f"OSS 平台返回非 JSON：{method} {safe_url}；{raw[:120]!r}") from exc
        if isinstance(parsed, list):
            return status, parsed, response_headers
        if isinstance(parsed, dict):
            return status, parsed, response_headers
        return status, {"raw": parsed}, response_headers

    def _github(
        self,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
        *,
        expected: tuple[int, ...] = (200,),
    ) -> dict[str, Any] | list[Any]:
        url = f"{self.api_base}/repos/{quote(self.repo, safe='/')}{path}"
        status, body, _headers = self._request(method, url, payload, token=self.token)
        if status not in expected:
            detail = _as_dict(body).get("message") or str(body)[:160]
            raise PlatformError(f"GitHub API {status}：{method} {path}；{detail}")
        return body

    # ------------------------------------------------------------------ #
    # sso：真实 GitHub OAuth 身份，不再自签 HMAC
    # ------------------------------------------------------------------ #
    def whoami(self) -> dict[str, Any]:
        url = f"{self.api_base}/user"
        status, body, _headers = self._request("GET", url, token=self.token)
        if status != 200:
            raise PlatformError(f"GitHub 身份校验失败：HTTP {status}（token 无效或权限不足）")
        user = _as_dict(body)
        login = str(user.get("login") or "")
        if not login:
            raise PlatformError("GitHub /user 未返回 login，拒绝以匿名身份继续")
        return {
            "user_id": str(user.get("id") or login),
            "name": login,
            "display_name": str(user.get("name") or login),
            "email": str(user.get("email") or ""),
            "roles": [self.settings.enterprise_default_role or "developer"],
            "teams": [],
            "authenticated": True,
            "source": "github-oauth",
        }

    # ------------------------------------------------------------------ #
    # docs-shuttle → GitHub Issues
    # ------------------------------------------------------------------ #
    def docs_list(self) -> dict[str, Any]:
        body = self._github("GET", f"/issues?labels={_DOC_LABEL}&state=open&per_page=100")
        rows = body if isinstance(body, list) else []
        items = [
            {
                "doc_id": str(row.get("number") or ""),
                "title": str(row.get("title") or ""),
                "status": str(row.get("state") or "open"),
                "url": str(row.get("html_url") or ""),
            }
            for row in rows
            if isinstance(row, dict) and row.get("number")
        ]
        return {"items": items, "source": "github-issues"}

    def docs_get(self, doc_id: str) -> dict[str, Any]:
        issue = _as_dict(self._github("GET", f"/issues/{quote(str(doc_id), safe='')}"))
        assignees = issue.get("assignees") if isinstance(issue.get("assignees"), list) else []
        first = _as_dict(assignees[0]) if assignees else {}
        return {
            "doc_id": str(issue.get("number") or doc_id),
            "title": str(issue.get("title") or ""),
            "text": str(issue.get("body") or ""),
            "images": [],
            "claimed_by": str(first.get("login") or "") or None,
            "source": "github-issues",
        }

    def docs_claim(self, doc_id: str, owner: str) -> dict[str, Any]:
        issue = _as_dict(self._github("GET", f"/issues/{quote(str(doc_id), safe='')}"))
        assignees = issue.get("assignees") if isinstance(issue.get("assignees"), list) else []
        existing = str(_as_dict(assignees[0]).get("login") or "") if assignees else ""
        if existing and existing != owner:
            return {
                "doc_id": str(doc_id),
                "claimed_by": existing,
                "claimed": False,
                "reason": f"已被 {existing} 认领",
            }
        if existing == owner:
            return {"doc_id": str(doc_id), "claimed_by": existing, "claimed": True, "reason": "已认领"}
        self._github(
            "PATCH",
            f"/issues/{quote(str(doc_id), safe='')}",
            {"assignees": [owner]},
            expected=(200, 201),
        )
        return {"doc_id": str(doc_id), "claimed_by": owner, "claimed": True}

    def docs_ocr(self, doc_id: str) -> dict[str, Any]:
        raise PlatformError(
            f"OSS 档不提供 OCR 等价能力（{_UNSUPPORTED_MARK}）：GitHub Issues 没有图片识别接口；"
            "如需该能力请用 PLATFORM_MODE=live 接实现 /api/v1/docs/{id}/ocr 的网关"
        )

    def docs_download(self, doc_id: str) -> dict[str, Any]:
        issue = _as_dict(self._github("GET", f"/issues/{quote(str(doc_id), safe='')}"))
        content = str(issue.get("body") or "").encode("utf-8")
        return {
            "doc_id": str(doc_id),
            "filename": f"issue-{doc_id}.md",
            "content_type": "text/markdown",
            "content": content,
            "bytes": len(content),
        }

    # ------------------------------------------------------------------ #
    # feature / branch → GitHub Issues + 绑定评论
    # ------------------------------------------------------------------ #
    @staticmethod
    def _contract_body(name: str, branch: str, owner: str) -> str:
        contract = {
            "feature_id": "",
            "title": name,
            "branch": branch,
            "base_branch": "main",
            "owner": owner,
            "required_checks": ["python -m pytest -q", "staging-rpc"],
            "reviewers": [owner],
            "merge_policy": "squash",
            "source": "github-issues",
        }
        return f"{name}\n\n<!-- specflow-contract\n{json.dumps(contract, ensure_ascii=False, indent=2)}\n-->"

    def feature_create(self, name: str, owner: str) -> dict[str, Any]:
        branch = f"feature/{_slugify(name)}"
        body = self._github("GET", f"/issues?labels={_FEATURE_LABEL}&state=open&per_page=100")
        for row in body if isinstance(body, list) else []:
            if isinstance(row, dict) and str(row.get("title") or "").strip() == name.strip():
                return {
                    "feature_id": str(row.get("number") or ""),
                    "name": name,
                    "branch": branch,
                    "owner": owner,
                    "created": False,
                }
        created = _as_dict(
            self._github(
                "POST",
                "/issues",
                {"title": name, "labels": [_FEATURE_LABEL], "body": self._contract_body(name, branch, owner)},
                expected=(200, 201),
            )
        )
        return {
            "feature_id": str(created.get("number") or ""),
            "name": name,
            "branch": branch,
            "owner": owner,
            "created": True,
        }

    def feature_bind(self, feature_id: str, task_id: str, branch: str) -> dict[str, Any]:
        marker = json.dumps({"task_id": task_id, "branch": branch}, ensure_ascii=False, sort_keys=True)
        self._github(
            "POST",
            f"/issues/{quote(str(feature_id), safe='')}/comments",
            {"body": f"<!-- specflow-binding {marker} -->"},
            expected=(200, 201),
        )
        return {"feature_id": str(feature_id), "task_id": task_id, "branch": branch, "bound": True}

    def feature_contract(self, feature_id: str) -> dict[str, Any]:
        issue = _as_dict(self._github("GET", f"/issues/{quote(str(feature_id), safe='')}"))
        match = re.search(r"<!-- specflow-contract\s*(\{.*?\})\s*-->", str(issue.get("body") or ""), re.S)
        if not match:
            raise PlatformError(f"issue #{feature_id} 缺少 specflow-contract 附录，无法给出交付契约")
        try:
            contract = json.loads(match.group(1))
        except json.JSONDecodeError as exc:
            raise PlatformError(f"issue #{feature_id} 的契约附录不是合法 JSON：{exc}") from exc
        if not isinstance(contract, dict):
            raise PlatformError(f"issue #{feature_id} 的契约附录不是对象")
        contract["feature_id"] = str(feature_id)
        return contract

    # ------------------------------------------------------------------ #
    # pipeline → GitHub Actions workflow_dispatch + 轮询真实 run
    # ------------------------------------------------------------------ #
    def pipeline_trigger(self, branch: str) -> dict[str, Any]:
        triggered_at = datetime.now(UTC) - timedelta(seconds=2)
        path = f"/actions/workflows/{quote(self.workflow_id, safe='')}/dispatches"
        self._github("POST", path, {"ref": branch}, expected=(204,))
        runs_path = (
            f"/actions/workflows/{quote(self.workflow_id, safe='')}/runs?event=workflow_dispatch&per_page=10"
        )
        for attempt in range(self.poll_attempts):
            body = self._github("GET", runs_path)
            rows = body.get("workflow_runs") if isinstance(body, dict) else None
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, dict):
                    continue
                created = _parse_time(str(row.get("created_at") or ""))
                if created is not None and created >= triggered_at and row.get("id") is not None:
                    return {
                        "run_id": str(row["id"]),
                        "branch": str(row.get("head_branch") or branch),
                        "url": str(row.get("html_url") or ""),
                        "source": "github-actions",
                        "poll_attempt": attempt + 1,
                    }
            if attempt + 1 < self.poll_attempts and self.poll_interval_s > 0:
                time.sleep(self.poll_interval_s)
        raise PlatformError(
            f"workflow_dispatch 已发送，但 {self.poll_attempts} 次轮询内未看到新建 run；"
            "检查 SPECFLOW_OSS_GITHUB_WORKFLOW 是否正确、token 是否有 actions:read"
        )

    def pipeline_status(self, run_id: str) -> dict[str, Any]:
        run = _as_dict(self._github("GET", f"/actions/runs/{quote(str(run_id), safe='')}"))
        conclusion = str(run.get("conclusion") or "")
        status = "passed" if conclusion == "success" else "failed" if conclusion else "running"
        duration = run.get("run_duration_ms")
        try:
            duration_s = int(float(duration) / 1000) if duration is not None else 0
        except (TypeError, ValueError):
            duration_s = 0
        return {
            "run_id": str(run_id),
            "status": status,
            "duration_s": duration_s,
            "url": str(run.get("html_url") or ""),
            "conclusion": conclusion,
            "source": "github-actions",
        }

    # ------------------------------------------------------------------ #
    # rpc → 公网 staging HTTPS 端点 + 可选 HMAC 响应验签
    # ------------------------------------------------------------------ #
    def rpc_call(self, method: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise PlatformError("rpc payload 必须是 Mapping")
        if not self.staging_url:
            raise PlatformError(
                f"未配置 SPECFLOW_OSS_STAGING_URL（{_UNSUPPORTED_MARK}）："
                "本档位只启用了 GitHub 侧真实动作，不伪造 staging 响应"
            )
        url = f"{self.staging_url}/{quote(str(method), safe='')}"
        headers = {"Accept": "application/json"}
        status, body, response_headers = self._request(
            "POST", url, payload, token=self.staging_token or self.token, extra_headers=headers
        )
        if status >= 400:
            return {
                "ok": False,
                "method": str(method),
                "error": f"staging HTTP {status}：{_as_dict(body).get('message') or str(body)[:160]}",
            }
        if self.staging_secret:
            provided = response_headers.get("x-specflow-signature", "")
            expected = hmac.new(
                self.staging_secret.encode("utf-8"),
                json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            if not provided or not hmac.compare_digest(provided, expected):
                return {"ok": False, "method": str(method), "error": "staging 响应签名缺失或不匹配"}
        result = _as_dict(body).get("result") if isinstance(body, dict) else None
        return {"ok": True, "method": str(method), "result": result if result is not None else _as_dict(body)}


def _parse_time(text: str) -> datetime | None:
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


__all__ = ["OssPlatform"]
