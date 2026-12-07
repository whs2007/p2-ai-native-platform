"""本地**真实执行**平台适配器（`PLATFORM_MODE=local`）。

与 `MockPlatform` 查表、`HttpPlatform` 转发不同，本实现所有证据都来自真实动作：

- docs：真实扫描/复制项目 PRD 文件，认领关系落盘，图片 OCR 走 sidecar 可插拔通道；
- feature：契约与任务绑定真实持久化到 `.spec/platform/features/`，可选真实 git 分支；
- pipeline：真跑 AST 语法门禁 + `pytest` 子进程 + 构建产物 sha256 清单，日志与耗时落盘；
- rpc：真实启动本地 staging HTTP 服务并发出带 Bearer 令牌的请求，服务端真校验交付证据；
- sso：身份来自 HMAC 签名令牌（见 `specflow/auth.py`），不是硬编码配置。

对外仍严格实现 `PlatformAdapter` 的固定返回键；额外键只追加不改名，
因此 `engine/runner.py` 的 S1/S4/S6 无需任何改动即可切换到真实执行。
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

from specflow import auth
from specflow.artifacts.lock import FileLock
from specflow.config import Settings
from specflow.errors import PlatformError, UsageError
from specflow.platforms.ocr import run_ocr
from specflow.util import atomic_write_text, ensure_http_url, now_iso, rel_posix

__all__ = ["LocalPlatform"]

log = logging.getLogger(__name__)

FIXTURE_PIPELINE_FAIL = "pipeline-fail"
FIXTURE_RPC_ERROR = "rpc-error"
_KNOWN_FIXTURES = frozenset({FIXTURE_PIPELINE_FAIL, FIXTURE_RPC_ERROR})
_DEFAULT_FIXTURE_ALIASES = frozenset({"", "default", "none", "ok", "passed"})
_SKIP_DIRS = frozenset(
    {
        ".git",
        ".spec",
        "__pycache__",
        ".pytest_cache",
        ".pytest-tmp",
        ".demo",
        ".venv",
        "venv",
        "build",
        "dist",
        "node_modules",
        ".mypy_cache",
        ".ruff_cache",
    }
)
_IMAGE_REF_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)")


def _normalise_fixture(raw: str | None) -> str | None:
    text = (raw or "").strip().lower()
    if text in _DEFAULT_FIXTURE_ALIASES:
        return None
    if text not in _KNOWN_FIXTURES:
        raise UsageError(f"未知平台 fixture：{raw!r}（可选：{'、'.join(sorted(_KNOWN_FIXTURES))}）")
    return text


def _slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-") or "feature"


def _read_appendix(path: Path) -> dict[str, Any]:
    """读取产物附录（结构化，不做正文正则匹配）。

    顺序：最后一个 ` ```json ` 代码块 → 整文件 JSON。两条都不成立时返回空 dict，
    由调用方判定为「不可解析」。这样既能读标准产物（front-matter + 附录）,
    也能读只有裸 JSON 的极简产物。
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    for block in reversed(re.findall(r"```json\s*\n(.*?)```", text, re.S)):
        try:
            data = json.loads(block)
        except ValueError:
            continue
        if isinstance(data, dict):
            return data
    try:
        data = json.loads(text)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


class LocalPlatform:
    """`PlatformAdapter` 的本地真实执行实现。"""

    def __init__(self, settings: Settings, *, runtime: Any | None = None) -> None:
        self.settings = settings
        from specflow.execution import ExecutionGateway, ExecutionPolicy

        self.execution_gateway = ExecutionGateway(
            ExecutionPolicy(
                mode=settings.execution_mode,
                allow_confirm=settings.execution_allow_confirm,
                container_image=settings.execution_container_image,
                memory_limit=settings.execution_memory_limit,
                cpu_limit=settings.execution_cpu_limit,
            )
        )
        # 主路径由 get_platform() 注入企业运行时，平台层不再在导入期依赖企业层（架构解耦）。
        self._runtime_obj = runtime
        self.fixture = _normalise_fixture(settings.platform_fixture)
        self.root = Path(settings.spec_dir) / "platform"
        self.docs_dir = self.root / "docs"
        self.features_dir = self.root / "features"
        self.runs_dir = self.root / "pipeline-runs"
        for directory in (self.root, self.docs_dir, self.features_dir, self.runs_dir):
            directory.mkdir(parents=True, exist_ok=True)
        runtime = self._runtime_of()
        self._identity = (
            runtime.issue_identity(settings) if runtime is not None else auth.ensure_identity(settings)
        )
        self._ensure_docs()

    def _runtime_of(self) -> Any | None:
        """返回注入的企业运行时；直接实例化时走延迟导入兼容路径。

        这个延迟导入只服务于 `LocalPlatform(settings)` 的单独调用；正常路径
        `get_platform()` 已显式注入，避免了「平台层 → 企业层」的启动期倒置。
        """
        if self._runtime_obj is not None:
            return self._runtime_obj
        try:
            from specflow.enterprise.runtime import maybe_runtime

            self._runtime_obj = maybe_runtime(self.settings)
        except ImportError:  # pragma: no cover - 企业层缺失时退化为纯本地模式
            self._runtime_obj = None
        return self._runtime_obj

    # ------------------------------------------------------------------ #
    # 文档仓库（真实文件系统）
    # ------------------------------------------------------------------ #
    @property
    def _manifest_path(self) -> Path:
        return self.docs_dir / "manifest.json"

    @property
    def _claims_path(self) -> Path:
        return self.docs_dir / "claims.json"

    def _ensure_docs(self) -> None:
        """每次构造都扫描 PRD 目录；新增文档会刷新清单，已有条目保留 doc_id/状态。"""
        if self._manifest_path.is_file():
            previous = self._read_json(self._manifest_path, {})
            old_items = previous.get("items") if isinstance(previous, dict) else []
            if not isinstance(old_items, list):
                old_items = []
        else:
            old_items = []
        candidates = [
            Path(self.settings.project_dir) / "docs" / "prd",
            Path(getattr(self.settings, "fixture_repo", Path("."))) / "docs" / "prd",
        ]
        sources: list[Path] = []
        for base in candidates:
            if base.is_dir():
                sources = sorted(path for path in base.glob("*.md") if path.is_file())
                if sources:
                    break
        by_path = {str(item.get("path")): item for item in old_items if isinstance(item, dict)}
        items: list[dict[str, Any]] = []
        for index, source in enumerate(sources):
            target = self.docs_dir / source.name
            if not target.is_file():
                target.write_bytes(source.read_bytes())
            candidate = by_path.get(source.name)
            prior: dict[str, Any] = candidate if isinstance(candidate, dict) else {}
            doc_id = str(prior.get("doc_id") or f"DOC-{2041 + index}")
            items.append(
                {
                    "doc_id": doc_id,
                    "title": source.stem.replace("-", " "),
                    "status": str(prior.get("status") or "active"),
                    "url": f"local://docs/{target.name}",
                    "path": source.name,
                    "aliases": [doc_id, source.stem],
                }
            )
        if items == old_items and self._manifest_path.is_file():
            return  # 没有新增/删除，不重写避免无意义的时间戳抖动
        self._write_json(
            self._manifest_path,
            {
                "items": items,
                "generated_at": now_iso(),
                "source": "filesystem",
                "root": str(self.docs_dir),
            },
        )

    def _write_json(self, path: Path, payload: Any) -> None:
        atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))

    def _read_json(self, path: Path, default: Any) -> Any:
        if not path.is_file():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default

    def _manifest(self) -> list[dict[str, Any]]:
        data = self._read_json(self._manifest_path, {})
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise UsageError(f"本地文档清单缺失或非法：{self._manifest_path}")
        return items

    def _doc_entry(self, doc_id: str) -> dict[str, Any]:
        wanted = str(doc_id).strip()
        for item in self._manifest():
            aliases = {str(item.get("doc_id") or ""), *[str(x) for x in item.get("aliases") or ()]}
            if wanted in aliases or wanted == Path(str(item.get("path") or "")).stem:
                return item
        raise UsageError(f"本地文档不存在：{doc_id}（可先调 docs_list 查看）")

    def _claims(self) -> dict[str, str]:
        data = self._read_json(self._claims_path, {})
        return data if isinstance(data, dict) else {}

    def _images(self, path: Path, text: str) -> list[dict[str, Any]]:
        """解析真实图片引用：sidecar 优先，缺 sidecar 时调外部 OCR（可插拔，见 ocr.py）。

        外部 OCR 结果会回写 sidecar 缓存（尽力而为，失败不影响返回），
        保证同一文档第二次解析离线可复跑。
        """
        root = self.docs_dir.resolve()
        images: list[dict[str, Any]] = []
        for match in _IMAGE_REF_RE.finditer(text):
            ref = match.group(2).split("#", 1)[0]
            image_path = (path.parent / ref).resolve()
            if not image_path.is_relative_to(root):
                continue
            sidecar = image_path.with_suffix(image_path.suffix + ".ocr.txt")
            provider = "none"
            ocr_text = ""
            if sidecar.is_file():
                ocr_text = sidecar.read_text(encoding="utf-8", errors="replace").strip()
                provider = "sidecar" if ocr_text else "none"
            if not ocr_text and image_path.is_file():
                result = run_ocr(image_path)
                if result.status == "ok":
                    ocr_text = result.text
                    provider = result.provider
                    try:  # 缓存回写：尽力而为
                        sidecar.write_text(result.text + "\n", encoding="utf-8")
                    except OSError:
                        pass
                elif result.status == "failed":
                    provider = f"{result.provider}({result.status})"
            images.append(
                {
                    "name": ref,
                    "alt": match.group(1),
                    "exists": image_path.is_file(),
                    "text": ocr_text,
                    "ocr_available": bool(ocr_text),
                    "provider": provider,
                }
            )
        return images

    # ---- sso ---------------------------------------------------------- #
    def whoami(self) -> dict[str, Any]:
        claims = self._identity["claims"]
        return {
            "user_id": str(claims.get("user_id") or ""),
            "name": str(claims.get("name") or ""),
            "display_name": str(claims.get("display_name") or claims.get("name") or ""),
            "email": str(claims.get("email") or ""),
            "roles": list(claims.get("roles") or []),
            "teams": list(claims.get("teams") or []),
            "source": "local-hmac",
            "token_source": self._identity["source"],
            "expires_at": int(claims.get("exp") or 0),
        }

    # ---- docs-shuttle ------------------------------------------------- #
    def docs_list(self) -> dict[str, Any]:
        return {
            "items": [
                {
                    "doc_id": item.get("doc_id"),
                    "title": item.get("title"),
                    "status": item.get("status"),
                    "url": item.get("url"),
                }
                for item in self._manifest()
            ]
        }

    def docs_get(self, doc_id: str) -> dict[str, Any]:
        entry = self._doc_entry(doc_id)
        path = self.docs_dir / str(entry["path"])
        if not path.is_file():
            raise UsageError(f"本地文档正文缺失：{path}")
        text = path.read_text(encoding="utf-8", errors="replace")
        return {
            "doc_id": entry.get("doc_id"),
            "title": entry.get("title"),
            "text": text,
            "images": self._images(path, text),
            "claimed_by": self._claims().get(str(entry.get("doc_id"))),
        }

    def docs_claim(self, doc_id: str, owner: str) -> dict[str, Any]:
        entry = self._doc_entry(doc_id)
        key = str(entry.get("doc_id"))
        claims = self._claims()
        existing = claims.get(key)
        if existing and existing != owner:
            return {
                "doc_id": key,
                "claimed_by": existing,
                "claimed": False,
                "reason": f"已被 {existing} 认领，不能重复认领",
            }
        claims[key] = str(owner)
        self._write_json(self._claims_path, claims)
        return {"doc_id": key, "claimed_by": owner, "claimed": True}

    def docs_ocr(self, doc_id: str) -> dict[str, Any]:
        entry = self._doc_entry(doc_id)
        path = self.docs_dir / str(entry["path"])
        text = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
        images = self._images(path, text)
        providers = {str(image.get("provider")) for image in images}
        if any(p not in {"none", "sidecar"} and "(" not in p for p in providers):
            overall = next(p for p in sorted(providers) if p not in {"none", "sidecar"} and "(" not in p)
        elif "sidecar" in providers:
            overall = "sidecar-ocr"
        else:
            overall = "none"
        return {
            "doc_id": entry.get("doc_id"),
            "images": images,
            "text": "\n".join(str(image["text"]) for image in images if image.get("text")),
            "count": len(images),
            "ocr_available": any(image.get("ocr_available") for image in images),
            "provider": overall,
        }

    def docs_download(self, doc_id: str) -> dict[str, Any]:
        entry = self._doc_entry(doc_id)
        path = self.docs_dir / str(entry["path"])
        if not path.is_file():
            raise UsageError(f"本地文档原文缺失：{path}")
        content = path.read_bytes()
        return {
            "doc_id": entry.get("doc_id"),
            "filename": path.name,
            "content_type": "text/markdown"
            if path.suffix.lower() in {".md", ".markdown"}
            else "application/octet-stream",
            "content": content,
            "bytes": len(content),
        }

    # ---- feature / branch --------------------------------------------- #
    def _feature_path(self, feature_id: str) -> Path:
        return self.features_dir / f"{feature_id}.json"

    def _next_feature_id(self) -> str:
        numbers = [
            int(match.group(1))
            for path in self.features_dir.glob("FEAT-*.json")
            if (match := re.match(r"FEAT-(\d+)$", path.stem))
        ]
        return f"FEAT-{max(numbers, default=1025) + 1}"

    def feature_create(self, name: str, owner: str) -> dict[str, Any]:
        wanted = str(name).strip()
        for path in self.features_dir.glob("FEAT-*.json"):
            entry = self._read_json(path, {})
            if isinstance(entry, dict) and str(entry.get("name") or "") == wanted:
                return {
                    "feature_id": entry.get("feature_id"),
                    "name": wanted,
                    "branch": entry.get("branch"),
                    "owner": owner or entry.get("owner"),
                    "created": False,
                }
        feature_id = self._next_feature_id()
        branch = f"feature/{_slugify(wanted)}"
        git_info: dict[str, Any] = {"applied": False, "reason": "SPECFLOW_GIT_BRANCH 未开启"}
        if bool(getattr(self.settings, "git_branch_enabled", False)):
            try:
                from specflow.git_ops import ensure_feature_branch

                git_info = {**ensure_feature_branch(self.settings.project_dir, branch), "applied": True}
            except Exception as exc:  # 非 git 仓库 / 权限问题不阻断流水线
                git_info = {"applied": False, "reason": str(exc)[:200]}
        entry = {
            "feature_id": feature_id,
            "name": wanted,
            "title": wanted,
            "branch": branch,
            "base_branch": "main",
            "owner": owner,
            "status": "active",
            "created_at": now_iso(),
            "git": git_info,
            "contract": {
                "feature_id": feature_id,
                "title": wanted,
                "branch": branch,
                "base_branch": "main",
                "owner": owner,
                "required_checks": ["ast-parse", "python -m pytest -q", "staging-rpc"],
                "reviewers": [owner],
                "merge_policy": "squash",
                "source": "local",
            },
            "bindings": [],
        }
        self._write_json(self._feature_path(feature_id), entry)
        return {
            "feature_id": feature_id,
            "name": wanted,
            "branch": branch,
            "owner": owner,
            "created": True,
            "git": git_info,
        }

    def feature_bind(self, feature_id: str, task_id: str, branch: str) -> dict[str, Any]:
        path = self._feature_path(str(feature_id))
        entry = self._read_json(path, None)
        if not isinstance(entry, dict):
            raise UsageError(f"本地 feature 契约不存在：{feature_id}")
        binding = {
            "feature_id": str(feature_id),
            "task_id": str(task_id),
            "branch": branch or entry.get("branch"),
            "bound_at": now_iso(),
        }
        bindings = list(entry.get("bindings") or [])
        bindings.append(binding)
        entry["bindings"] = bindings
        self._write_json(path, entry)
        # bindings.jsonl 是追加日志，跨进程并发会互相覆盖；用 O_EXCL 串行化。
        lock = FileLock(
            self.features_dir / "bindings.lock",
            "bindings.jsonl",
            owner=str(getattr(self.settings, "owner", "specflow")),
            session_id=os.environ.get("SPECFLOW_SESSION_ID", "local-platform"),
        )
        lock.acquire()
        try:
            with (self.features_dir / "bindings.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(binding, ensure_ascii=False) + "\n")
        finally:
            lock.release()
        return {**binding, "bound": True}

    def feature_contract(self, feature_id: str) -> dict[str, Any]:
        entry = self._read_json(self._feature_path(str(feature_id)), None)
        if not isinstance(entry, dict) or not isinstance(entry.get("contract"), dict):
            raise UsageError(f"本地 feature 缺少 contract：{feature_id}")
        return {**entry["contract"], "bindings": list(entry.get("bindings") or [])}

    # ---- pipeline（真跑）---------------------------------------------- #
    def _iter_source_files(self) -> list[Path]:
        root = Path(self.settings.project_dir)
        files: list[Path] = []
        for path in root.rglob("*"):
            if len(files) >= 400:
                break  # 达到上限立即停止遍历，避免大仓库全量 stat
            if not path.is_file():
                continue
            if any(part in _SKIP_DIRS or part.startswith("pytest-cache-files-") for part in path.parts):
                continue
            if path.suffix.lower() in {".py", ".md", ".toml", ".json", ".txt", ".cfg", ".ini"}:
                files.append(path)
        return sorted(files)

    def _static_scan(self) -> list[str]:
        """AST 语法门禁：真解析仓库内每个 .py 文件，不是查表。"""
        errors: list[str] = []
        for path in self._iter_source_files():
            if path.suffix.lower() != ".py":
                continue
            try:
                ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
            except (SyntaxError, ValueError, OSError) as exc:
                errors.append(f"{rel_posix(path, self.settings.project_dir)}: {exc}")
        return errors

    def _run_pytest(self) -> dict[str, Any]:
        from specflow.execution import ExecutionRequest, GatewayDenied

        command = [sys.executable, "-m", "pytest", "-q", "-o", "addopts=", "-p", "no:cacheprovider"]
        request = ExecutionRequest(
            command=command,
            cwd=self.settings.project_dir,
            timeout_s=180,
            description="local platform: pytest",
        )
        try:
            proc = self.execution_gateway.run(request)
        except GatewayDenied as exc:
            return {"status": "failed", "detail": f"执行策略拒绝：{exc}", "output": ""}
        output = proc.output.strip()[-1200:]
        return {
            "status": "passed" if proc.returncode == 0 else "failed",
            "detail": proc.last_line if output else f"退出码 {proc.returncode}",
            "output": output,
        }

    def _build_manifest(self, run_dir: Path) -> dict[str, Any]:
        digest = hashlib.sha256()
        total_bytes = 0
        files: list[str] = []
        unreadable: list[str] = []
        for path in self._iter_source_files():
            rel = rel_posix(path, self.settings.project_dir)
            try:
                data = path.read_bytes()
            except OSError as exc:
                # 静默跳过会让 manifest 声称「这就是全部源码」，而实际少了文件；
                # 审计据此判断产物完整性时会漏。显式记账，让人看得见缺口。
                unreadable.append(f"{rel}: {type(exc).__name__}")
                continue
            rel_bytes = rel.encode("utf-8")
            # 长度前缀 + 分隔符：消除 rel+data 拼接的边界歧义（审计 P1-17）
            digest.update(b"specflow-manifest-v2\0")
            digest.update(len(rel_bytes).to_bytes(8, "big"))
            digest.update(rel_bytes)
            digest.update(len(data).to_bytes(8, "big"))
            digest.update(data)
            total_bytes += len(data)
            files.append(rel)
        manifest = {
            "generated_at": now_iso(),
            "files": files,
            "file_count": len(files),
            "bytes": total_bytes,
            "sha256": digest.hexdigest(),
            "unreadable": unreadable,
        }
        self._write_json(run_dir / "manifest.json", manifest)
        return {key: manifest[key] for key in ("file_count", "bytes", "sha256", "unreadable")}

    def pipeline_trigger(self, branch: str) -> dict[str, Any]:
        run_id = "RUN-" + datetime.now(UTC).strftime("%Y%m%d%H%M%S") + "-" + os.urandom(3).hex()
        run_dir = self.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        runtime = self._runtime_of()
        job_record = None
        if runtime is not None:
            from specflow.enterprise.context import correlation_id

            job_record = runtime.jobs.create(
                run_id,
                timeout_s=float(getattr(self.settings, "job_timeout_s", 0.0) or 0.0),
                correlation_id=correlation_id(),
            )
            runtime.jobs.transition(job_record.job_id, "running", by="runner", audit=runtime.audit)
        try:
            return self._pipeline_steps(run_id, run_dir, branch, runtime, job_record)
        except Exception as exc:
            # 作业一旦创建就必须离开 running。否则流水线中途抛异常时 job.json
            # 永远停在 running，`pipeline_status` 与审计看到的是「永不结束的
            # 作业」，只能靠 check_timeout 在外部被主动调用才收敛（已复现：
            # 轨迹只有 queued → running，没有终态）。
            self._abort_job(runtime, job_record, exc)
            raise

    def _pipeline_steps(
        self,
        run_id: str,
        run_dir: Path,
        branch: str,
        runtime: Any | None,
        job_record: Any,
    ) -> dict[str, Any]:
        """`pipeline_trigger` 的作业主体；异常由调用方收口为 failed。"""
        started = time.monotonic()
        steps: list[dict[str, Any]] = []
        logs: list[str] = []

        errors = self._static_scan()
        steps.append(
            {
                "name": "ast-parse",
                "status": "passed" if not errors else "failed",
                "detail": "全部 .py 语法通过" if not errors else "；".join(errors[:5]),
            }
        )
        logs.append(f"[ast-parse] {steps[-1]['detail']}")

        unit = self._run_pytest()
        steps.append({"name": "pytest", "status": unit["status"], "detail": unit["detail"]})
        logs.append(f"[pytest] {unit['status']}: {unit['detail']}\n{unit['output'][:800]}")

        manifest = self._build_manifest(run_dir)
        detail = (
            f"{manifest['file_count']} 个文件 / {manifest['bytes']} 字节 / sha256={manifest['sha256'][:12]}"
        )
        if manifest["unreadable"]:
            detail += (
                f"（{len(manifest['unreadable'])} 个文件不可读、未计入清单："
                + "；".join(manifest["unreadable"][:3])
                + "）"
            )
        steps.append({"name": "build-manifest", "status": "passed", "detail": detail})
        logs.append(f"[build-manifest] {steps[-1]['detail']}")

        if self.fixture == FIXTURE_PIPELINE_FAIL:
            steps.append(
                {
                    "name": "fixture/pipeline-fail",
                    "status": "failed",
                    "detail": "按 fixture 注入失败作业（用于演示 QA 阻断分支）",
                }
            )
            logs.append("[fixture/pipeline-fail] 强制失败")

        status = "passed" if all(step["status"] == "passed" for step in steps) else "failed"
        duration_s = round(time.monotonic() - started, 3)
        url = f"local://pipeline-runs/{run_id}/job.json"
        job = {
            "run_id": run_id,
            "branch": branch,
            "status": status,
            "duration_s": duration_s,
            "url": url,
            "steps": steps,
            "manifest": manifest,
            "finished_at": now_iso(),
            "executor": "local",
            "command": [sys.executable, "-m", "pytest", "-q"],
        }
        if runtime is not None and job_record is not None:
            final_state = "passed" if status == "passed" else "failed"
            runtime.jobs.transition(
                job_record.job_id,
                final_state,
                by="runner",
                reason=f"{len(steps)} 个步骤 / {duration_s}s",
                audit=runtime.audit,
            )
            job.update(
                {
                    "job_id": job_record.job_id,
                    "state": final_state,
                    "attempt": job_record.attempt,
                    "correlation_id": job_record.correlation_id,
                    "timeout_s": job_record.timeout_s,
                }
            )
        self._write_json(run_dir / "job.json", job)
        atomic_write_text(run_dir / "job.log", "\n\n".join(logs) + "\n")
        result = {"run_id": run_id, "branch": branch, "status": status, "duration_s": duration_s, "url": url}
        if job_record is not None:
            result["job_id"] = job_record.job_id
            result["state"] = job.get("state")
        return result

    @staticmethod
    def _abort_job(runtime: Any, job_record: Any, exc: BaseException) -> None:
        """把未收口的作业迁移到 failed；本身失败也绝不掩盖原始异常。"""
        if runtime is None or job_record is None:
            return
        try:
            runtime.jobs.transition(
                job_record.job_id,
                "failed",
                by="runner",
                reason=f"流水线异常中断：{type(exc).__name__}: {exc}"[:200],
                audit=runtime.audit,
            )
        except Exception:  # 状态已终态或迁移被拒：只记日志，让原始异常照常上抛
            log.debug("作业失败态回写失败（状态可能已是终态）", exc_info=True)

    def pipeline_status(self, run_id: str) -> dict[str, Any]:
        job_path = self.runs_dir / str(run_id) / "job.json"
        job = self._read_json(job_path, None)
        if not isinstance(job, dict):
            raise PlatformError(f"本地 pipeline run 不存在：{run_id}（{job_path}）")
        result = {
            "run_id": run_id,
            "status": job.get("status"),
            "duration_s": job.get("duration_s"),
            "url": job.get("url"),
            "steps": job.get("steps") or [],
            "log_path": str(job_path.with_name("job.log")),
            "executor": "local",
        }
        if job.get("job_id"):
            result.update(
                {
                    "job_id": job["job_id"],
                    "state": job.get("state"),
                    "attempt": job.get("attempt"),
                }
            )
        return result

    # ---- rpc（真发 HTTP 请求）------------------------------------------ #
    def _staging_validate(self, method: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if method != "visit.import.validate":
            return {"error": {"code": "UNKNOWN_METHOD", "message": f"staging 未登记方法：{method}"}}
        problems: list[str] = []
        try:
            cases = int(payload.get("cases") or 0)
        except (TypeError, ValueError):
            cases = 0
        if cases < 1:
            problems.append("cases 必须 >= 1")
        feature_id = str(payload.get("feature_id") or "").strip()
        if feature_id and not self._feature_path(feature_id).is_file():
            problems.append(f"feature 交付契约不存在：{feature_id}")
        tdd_path = Path(self.settings.spec_dir) / "artifacts" / "tdd-report.md"
        if not tdd_path.is_file():
            problems.append("tdd-report.md 不存在")
        else:
            # 读结构化附录的 verdict，不用正则在正文里找字样（审计 P1-12）
            appendix = _read_appendix(tdd_path)
            if not appendix:
                problems.append("tdd-report.md 附录不可解析（缺少 JSON 块）")
            elif appendix.get("verdict") != "pass":
                problems.append("tdd-report.md 附录 verdict 不是 pass")
        if problems:
            return {"error": {"code": "STAGING_VALIDATION_FAILED", "message": "；".join(problems)}}
        return {
            "feature_id": feature_id,
            "cases": cases,
            "verdict": "pass",
            "environment": "local-staging",
            "checked_at": now_iso(),
            "evidence": ["tdd-report.md:verdict=pass", f"feature:{feature_id or 'n/a'}"],
        }

    def _start_staging(self) -> tuple[ThreadingHTTPServer, str]:
        platform = self
        expected_token = self._identity["token"]

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                return

            def _send(self, code: int, payload: Mapping[str, Any]) -> None:
                body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                if not self.path.startswith("/rpc/"):
                    self._send(404, {"ok": False, "error": {"code": "NOT_FOUND", "message": self.path}})
                    return
                if (self.headers.get("Authorization") or "") != f"Bearer {expected_token}":
                    self._send(
                        401, {"ok": False, "error": {"code": "UNAUTHORIZED", "message": "Bearer 令牌无效"}}
                    )
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                except (ValueError, UnicodeDecodeError):
                    payload = {}
                if platform.fixture == FIXTURE_RPC_ERROR:
                    self._send(
                        503,
                        {
                            "ok": False,
                            "error": {
                                "code": "STAGING_UNAVAILABLE",
                                "message": "按 fixture 注入 staging 不可用",
                            },
                        },
                    )
                    return
                method = self.path[len("/rpc/") :]
                result = platform._staging_validate(method, payload if isinstance(payload, Mapping) else {})
                if isinstance(result, dict) and result.get("error"):
                    self._send(422, {"ok": False, "method": method, **result})
                    return
                self._send(200, {"ok": True, "method": method, "result": result})

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, name="specflow-staging", daemon=True)
        thread.start()
        return server, f"http://127.0.0.1:{server.server_address[1]}"

    def rpc_call(self, method: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise PlatformError("rpc payload 必须是 Mapping")
        server: ThreadingHTTPServer | None = None
        try:
            base = str(getattr(self.settings, "staging_url", "") or "").strip()
            if not base:
                server, base = self._start_staging()
            url = ensure_http_url(
                f"{base.rstrip('/')}/rpc/{quote(str(method), safe='')}", source="STAGING_URL"
            )
            request = Request(
                url,
                data=json.dumps(dict(payload), ensure_ascii=False).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {self._identity['token']}",
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                method="POST",
            )
            # url 已由 ensure_http_url 校验协议；bandit 无法静态推断，故标 nosec
            with urlopen(request, timeout=8) as response:  # nosec B310
                body = response.read().decode("utf-8", "replace")
            parsed = json.loads(body)
            return {
                "ok": bool(parsed.get("ok")),
                "method": method,
                "result": parsed.get("result") or {},
                "transport": "http",
                "endpoint": url,
            }
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(detail)
                error = parsed.get("error") or {"code": f"HTTP_{exc.code}", "message": detail[:200]}
            except ValueError:
                error = {"code": f"HTTP_{exc.code}", "message": detail[:200]}
            return {"ok": False, "method": method, "error": error, "transport": "http"}
        except Exception as exc:  # 连接失败/超时统一转成 ok=False，由 QA 门控判定
            return {
                "ok": False,
                "method": method,
                "error": {"code": "RPC_TRANSPORT_ERROR", "message": str(exc)[:300]},
                "transport": "http",
            }
        finally:
            if server is not None:
                server.shutdown()
                server.server_close()
