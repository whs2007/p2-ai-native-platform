"""组织级工程知识库：把回灌规则从「单仓库 AGENTS.md」提升为可跨项目复用的资产。

对应「组织知识复用」设计与 docs/09 G10：
- `/archive` + `gate approve agents-md` 后，规则同时发布到组织库（带来源项目/需求/版本/时间）；
- `/project-init` 从组织库读取**已验证**规则，幂等注入新仓库 AGENTS.md 的 `## 6` 章节；
- 冲突不再只打印一句提示，而是落盘成待审项 `conflicts.jsonl`，可跨会话追溯与人工裁决。

默认根目录 `~/.specflow/org`（可用 `SPECFLOW_ORG_DIR` 覆盖到任意共享路径）。
纯标准库、纯文件，无服务、无数据库、无外部依赖。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import unicodedata
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from specflow.enterprise.context import correlation_id, current_identity
from specflow.enterprise.runtime import maybe_runtime
from specflow.errors import SpecflowError
from specflow.util import atomic_write_text, now_iso

__all__ = ["ConcurrentPublish", "OrgStore", "default_root", "normalize_rule"]

log = logging.getLogger(__name__)


class ConcurrentPublish(SpecflowError):
    """发布期间检测到组织库被其它写入者改动，拒绝覆盖（fail-closed）。"""


_ORG_SECTION_RE = re.compile(r"^##\s*6[.、\s]")
_ANY_SECTION_RE = re.compile(r"^##\s")
_ORG_SECTION_TITLE = "## 6. 组织级复用规则（跨项目）"
_NOISE_RE = re.compile(r"[\s，。；、：:;,.!?！？（）()\[\]【】\"'`*_\-]+")


def default_root() -> Path:
    return Path.home() / ".specflow" / "org"


def normalize_rule(text: str) -> str:
    """规则去重用的规范化：去标点/空白、全角转半角、小写。"""
    normalized = unicodedata.normalize("NFKC", text or "").lower()
    return _NOISE_RE.sub("", normalized)


def _safe_slug(text: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", (text or "project").strip().lower()).strip("-") or "project"


class OrgStore:
    """组织知识库的读写；所有写操作都是追加或原子覆盖，不删除历史。"""

    def __init__(
        self,
        root: Path,
        enabled: bool = True,
        *,
        runtime: Any = None,
        settings: Any = None,
    ) -> None:
        self.root = Path(root).expanduser().resolve()
        self.enabled = bool(enabled)
        self.runtime = runtime
        self.settings = settings
        self.rules_path = self.root / "rules.jsonl"
        self.conflicts_path = self.root / "conflicts.jsonl"
        self.commands_path = self.root / "commands.jsonl"
        self.index_path = self.root / "index.json"
        self.projects_dir = self.root / "projects"
        self.lock_path = self.root / ".publish.lock"
        self._mutex = threading.Lock()

    @classmethod
    def from_settings(cls, settings: Any) -> OrgStore:
        """默认关闭，避免未经显式同意就往用户主目录写数据。

        启用条件（任一）：`SPECFLOW_ORG_ENABLED=1`、`SPECFLOW_ORG_DIR` 显式指定、
        或 `PLATFORM_MODE=local`（真实执行演示）。
        """
        raw = str(getattr(settings, "org_dir", "") or "").strip()
        enabled = (
            bool(raw)
            or bool(getattr(settings, "org_enabled", False))
            or str(getattr(settings, "platform_mode", "")) == "local"
        )
        return cls(
            Path(raw) if raw else default_root(),
            enabled=enabled,
            runtime=maybe_runtime(settings),
            settings=settings,
        )

    def _ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.projects_dir.mkdir(parents=True, exist_ok=True)

    def _append(self, path: Path, record: Mapping[str, Any]) -> None:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(dict(record), ensure_ascii=False) + "\n")

    def _read_lines(self, path: Path) -> list[dict[str, Any]]:
        if not path.is_file():
            return []
        result: list[dict[str, Any]] = []
        for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError:
                # 坏行不能拖垮整个库，但也不能无声跳过：审计场景下「少了一条」
                # 与「本来就没有」是两件事，日志里必须留痕（summary 另有计数）。
                log.warning("组织库记录不是合法 JSON，已跳过：%s:%d", path.name, lineno)
                continue
            if isinstance(item, dict):
                result.append(item)
            else:
                log.warning("组织库记录不是 JSON 对象，已跳过：%s:%d", path.name, lineno)
        return result

    def _corrupt_report(self) -> dict[str, int]:
        """统计各 JSONL 文件的损坏行数；读取时跳过，但不能让调用方看不到。"""
        report: dict[str, int] = {}
        for path in (self.rules_path, self.conflicts_path, self.commands_path):
            if not path.is_file():
                continue
            bad = 0
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    if not isinstance(json.loads(line), dict):
                        bad += 1
                except ValueError:
                    bad += 1
            if bad:
                report[path.name] = bad
        return report

    def _acquire_publish_lock(self) -> bool:
        """O_EXCL 跨进程互斥；超过 5s 的锁文件视为陈旧并清理。"""
        self._ensure()
        deadline = time.monotonic() + 5.0
        while True:
            try:
                fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.close(fd)
                return True
            except FileExistsError:
                try:
                    if time.time() - self.lock_path.stat().st_mtime > 5.0:
                        self.lock_path.unlink()
                        continue
                except OSError:
                    pass
                if time.monotonic() > deadline:
                    return False
                time.sleep(0.01)
            except OSError:
                return False

    def _release_publish_lock(self) -> None:
        try:
            self.lock_path.unlink()
        except OSError:
            pass

    def _authorize(self, permission: str, resource: str, *, by: str = "") -> None:
        if self.runtime is None:
            return
        identity = current_identity()
        if identity is None and self.settings is not None:
            identity = self.runtime.identity_for(self.settings)
        self.runtime.authorize(identity, permission, resource=resource)
        self.runtime.audit.emit(
            action=permission.replace(":", "."),
            actor=by or (identity.subject if identity else "system"),
            roles=identity.roles if identity else (),
            resource=resource,
            correlation_id=correlation_id(),
        )

    # ------------------------------------------------------------------ #
    # 发布
    # ------------------------------------------------------------------ #
    def publish(
        self,
        *,
        project: str,
        requirement: str,
        rules: Iterable[Mapping[str, Any]],
        conflicts: Iterable[str] = (),
        version: str = "",
        by: str = "",
    ) -> dict[str, Any]:
        """把本次人工批准的规则发布到组织库；返回可展示的摘要。"""
        if not self.enabled:
            return {
                "published": [],
                "skipped_duplicate": [],
                "conflicts_logged": 0,
                "total_rules": 0,
                "projects": [],
                "root": str(self.root),
                "enabled": False,
            }
        self._ensure()
        self._authorize("org:publish", str(self.root), by=by)
        if not self._acquire_publish_lock():
            raise ConcurrentPublish("组织库发布锁等待超时（可能有并发写入），请稍后重试")
        # 锁必须在**所有**退出路径上释放。此前只有 CAS 分支手动释放，
        # 写 index.json 失败 / 写项目快照失败 / 审计抛错都会把锁留在盘上，
        # 后续发布要白等 5 秒陈旧清理才能继续（已复现：锁残留为 True，
        # 下一次 publish 耗时 5.01s）。publish_commands 一直有 try/finally，
        # 这里补齐同一约束。
        try:
            return self._publish_locked(
                project=project,
                requirement=requirement,
                rules=rules,
                conflicts=conflicts,
                version=version,
                by=by,
            )
        finally:
            self._release_publish_lock()

    def _publish_locked(
        self,
        *,
        project: str,
        requirement: str,
        rules: Iterable[Mapping[str, Any]],
        conflicts: Iterable[str] = (),
        version: str = "",
        by: str = "",
    ) -> dict[str, Any]:
        """`publish` 的持锁主体；调用前必须已持有发布锁。"""
        existing = self._read_lines(self.rules_path)
        before_count = len(existing)
        seen = {normalize_rule(str(item.get("text") or "")) for item in existing}
        stamp = now_iso()
        published: list[str] = []
        skipped: list[str] = []

        for item in rules:
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            key = normalize_rule(text)
            if key in seen:
                skipped.append(str(item.get("id") or text[:20]))
                continue
            seen.add(key)
            record = {
                "id": str(item.get("id") or f"ORG-{len(existing) + len(published) + 1:04d}"),
                "text": text,
                "criteria": str(item.get("criteria") or ""),
                "counterexample": str(item.get("counterexample") or ""),
                "source_project": project,
                "source_requirement": requirement,
                "source_version": version,
                "approved_by": by,
                "published_at": stamp,
                "status": "verified",
                "schema_version": 2,
                "content_hash": hashlib.sha256(normalize_rule(text).encode("utf-8")).hexdigest()[:16],
                "correlation_id": correlation_id(),
                "approved_by_jti": str(getattr(current_identity(), "jti", "") or ""),
            }
            self._append(self.rules_path, record)
            published.append(str(record["id"]))

        conflict_items = [str(item).strip() for item in conflicts if str(item).strip()]
        for text in conflict_items:
            self._append(
                self.conflicts_path,
                {
                    "conflict_id": "CF-" + uuid.uuid4().hex[:10].upper(),
                    "text": text,
                    "source_project": project,
                    "source_requirement": requirement,
                    "recorded_at": stamp,
                    "status": "pending",
                },
            )

        all_rules = self._read_lines(self.rules_path)
        if len(all_rules) != before_count + len(published):
            raise ConcurrentPublish(
                f"CAS 失败：发布期间规则数异常变化（期望 {before_count + len(published)}，实际 {len(all_rules)}）"
            )
        projects = sorted(
            {str(item.get("source_project") or "") for item in all_rules if item.get("source_project")}
        )
        index = {
            "version": len(all_rules),
            "updated_at": stamp,
            "rule_count": len(all_rules),
            "conflict_count": len(self._read_lines(self.conflicts_path)),
            "retracted_count": sum(1 for item in all_rules if item.get("status") == "retracted"),
            "schema_version": 2,
            "projects": projects,
            "root": str(self.root),
        }
        atomic_write_text(self.index_path, json.dumps(index, ensure_ascii=False, indent=2))
        atomic_write_text(
            self.projects_dir / f"{_safe_slug(project)}.json",
            json.dumps(
                {
                    "project": project,
                    "last_requirement": requirement,
                    "last_version": version,
                    "published": published,
                    "skipped_duplicate": skipped,
                    "conflicts": len(conflict_items),
                    "updated_at": stamp,
                },
                ensure_ascii=False,
                indent=2,
            ),
        )
        return {
            "published": published,
            "skipped_duplicate": skipped,
            "conflicts_logged": len(conflict_items),
            "total_rules": len(all_rules),
            "projects": projects,
            "root": str(self.root),
            "correlation_id": correlation_id(),
            "schema_version": 2,
        }

    def publish_commands(
        self,
        *,
        project: str,
        commands: Iterable[Mapping[str, Any]],
        by: str = "",
        version: str = "",
    ) -> dict[str, Any]:
        """把人工批准的命令基线快照发布到组织库（B3，矩阵 #6）。

        与 publish 走同一把发布锁与同一个 org:publish 权限；命令基线按项目
        快照语义存储（每项目一条最新记录，`history` 保留既有条目），供其他
        仓库 /project-init 参考同栈命令基线。不 enabled 时返回 disabled 摘要。
        """
        rows = [
            {
                "purpose": str(item.get("purpose") or "").strip(),
                "command": str(item.get("command") or "").strip(),
            }
            for item in commands
            if isinstance(item, Mapping)
            and str(item.get("purpose") or "").strip()
            and str(item.get("command") or "").strip()
        ]
        if not self.enabled:
            return {"published": False, "commands": len(rows), "root": str(self.root), "enabled": False}
        if not rows:
            return {"published": False, "commands": 0, "root": str(self.root), "enabled": True}
        self._ensure()
        self._authorize("org:publish", str(self.root), by=by)
        locked = self._acquire_publish_lock()
        if not locked:
            raise ConcurrentPublish("组织库发布锁等待超时（可能有并发写入），请稍后重试")
        try:
            stamp = now_iso()
            existing = self._read_lines(self.commands_path)
            history = [item for item in existing if str(item.get("project") or "") != project]
            record = {
                "project": project,
                "version": version,
                "commands": rows,
                "approved_by": by,
                "published_at": stamp,
                "schema_version": 1,
            }
            history.append(record)
            atomic_write_text(
                self.commands_path,
                "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in history),
            )
        finally:
            self._release_publish_lock()
        return {
            "published": True,
            "commands": len(rows),
            "total_projects": len(history),
            "root": str(self.root),
            "enabled": True,
            "correlation_id": correlation_id(),
        }

    # ------------------------------------------------------------------ #
    # 消费
    # ------------------------------------------------------------------ #
    def rules(self, limit: int | None = None) -> list[dict[str, Any]]:
        """只返回已验证且未被撤回的规则；撤回是 append-only 记录，不删历史。"""
        lines = self._read_lines(self.rules_path)
        revoked = {str(item.get("id")) for item in lines if item.get("status") == "retracted"}
        items = [
            item for item in lines if item.get("status") == "verified" and str(item.get("id")) not in revoked
        ]
        return items[-limit:] if limit else items

    def conflicts(self, pending_only: bool = True) -> list[dict[str, Any]]:
        items = self._read_lines(self.conflicts_path)
        resolved = {str(item.get("conflict_id")) for item in items if item.get("status") == "resolved"}
        return [
            item
            for item in items
            if not pending_only
            or (item.get("status") == "pending" and str(item.get("conflict_id")) not in resolved)
        ]

    def summary(self) -> dict[str, Any]:
        """计数一律从 JSONL 源文件推导——index.json 只是派生缓存。

        此前直接信任 index：它损坏或陈旧时，`org status` 会报告
        「规则 0 条」而 rules.jsonl 里明明有规则。损坏的 index 单独标记，
        不再让零值冒充真实状态。
        """
        rules = self._read_lines(self.rules_path)
        conflicts = self._read_lines(self.conflicts_path)
        revoked = {str(item.get("id")) for item in rules if item.get("status") == "retracted"}
        active = [
            item for item in rules if item.get("status") == "verified" and str(item.get("id")) not in revoked
        ]
        data: dict[str, Any] = {
            # version：JSONL 总行数，单调递增的派生代数（与 publish/retract 原行为一致）
            "version": len(rules),
            # rule_count：有效规则数，与 rules() 对齐——原 index 在 retract 后
            # 记的是含撤回记录的原始行数，语义混着两个口径
            "rule_count": len(active),
            "conflict_count": len(conflicts),
            "retracted_count": len(revoked),
            "schema_version": 2,
            "projects": sorted(
                {str(item.get("source_project") or "") for item in rules if item.get("source_project")}
            ),
            "root": str(self.root),
        }
        if self.index_path.is_file():
            try:
                loaded = json.loads(self.index_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                loaded = None
                data["index_corrupt"] = True
            if isinstance(loaded, dict):
                if loaded.get("updated_at"):
                    data["updated_at"] = loaded["updated_at"]
                if loaded.get("schema_version"):
                    data["schema_version"] = loaded["schema_version"]
        data["corrupt_lines"] = self._corrupt_report()
        return data

    def render_context(self, limit: int = 12) -> str:
        """生成可注入 SessionStart / AGENTS.md 的组织规则片段。"""
        items = self.rules(limit=limit)
        if not items:
            return ""
        lines = [
            "> 以下规则来自组织级知识库（其他项目已人工批准、验证过的工程经验），",
            "> 与本项目 §2 规则冲突时以本项目 §2 为准。",
            "",
        ]
        for item in items:
            origin = f"（来源：{item.get('source_project') or '未知项目'} / 需求 {item.get('source_requirement') or '—'}）"
            lines.append(f"- {item.get('id')} {item.get('text')} {origin}")
        return "\n".join(lines)

    def inject_agents_md(self, path: Path) -> dict[str, Any]:
        """幂等写入/刷新 `## 6` 章节；组织库为空时移除该章节。"""
        target = Path(path)
        if not self.enabled:
            return {"injected": 0, "path": str(target), "changed": False, "enabled": False}
        if not target.is_file():
            return {"injected": 0, "path": str(target), "reason": "AGENTS.md 不存在"}
        original = target.read_text(encoding="utf-8", errors="replace")
        lines = original.splitlines()
        start = next((index for index, line in enumerate(lines) if _ORG_SECTION_RE.match(line)), None)
        end = len(lines)
        if start is not None:
            for index in range(start + 1, len(lines)):
                if _ANY_SECTION_RE.match(lines[index]):
                    end = index
                    break
            head = lines[:start]
            tail = lines[end:]
        else:
            head, tail = lines, []

        context = self.render_context()
        block: list[str] = []
        if context:
            block = [_ORG_SECTION_TITLE, "", *context.splitlines(), ""]
        while head and not head[-1].strip():
            head.pop()
        while tail and not tail[0].strip():
            tail.pop(0)
        parts = [
            *head,
            *(["", *block] if block else []),
            *(["", *tail] if tail else []),
        ]
        updated = "\n".join(parts).rstrip() + "\n"
        if updated != original:
            atomic_write_text(target, updated)
        return {
            "injected": len(self.rules(limit=12)),
            "path": str(target),
            "changed": updated != original,
        }

    # ------------------------------------------------------------------ #
    # 治理：撤回 / 冲突裁决 / 导入导出
    # ------------------------------------------------------------------ #
    def retract(self, rule_id: str, *, by: str = "", reason: str = "") -> dict[str, Any]:
        """撤回已发布规则：追加一条 retracted 记录，不删除原始证据。"""
        if not self.enabled:
            return {"retracted": False, "enabled": False}
        self._authorize("org:resolve", f"rule:{rule_id}", by=by)
        key = str(rule_id).strip()
        if not any(str(item.get("id")) == key for item in self.rules()):
            raise SpecflowError(f"规则不存在或已撤回：{key}")
        self._append(
            self.rules_path,
            {
                "id": key,
                "status": "retracted",
                "text": "",
                "retracted_at": now_iso(),
                "retracted_by": by,
                "reason": reason,
                "correlation_id": correlation_id(),
            },
        )
        lines = self._read_lines(self.rules_path)
        summary = self.summary()
        summary.update(
            {
                "version": len(lines),
                "rule_count": len(lines),
                "retracted_count": sum(1 for item in lines if item.get("status") == "retracted"),
                "updated_at": now_iso(),
            }
        )
        atomic_write_text(self.index_path, json.dumps(summary, ensure_ascii=False, indent=2))
        return {"retracted": True, "rule_id": key, "reason": reason}

    def resolve_conflict(self, conflict_id: str, *, resolution: str, by: str = "") -> dict[str, Any]:
        """对待审冲突做人工裁决，裁决同样是追加记录。"""
        if not self.enabled:
            return {"resolved": False, "enabled": False}
        self._authorize("org:resolve", f"conflict:{conflict_id}", by=by)
        key = str(conflict_id).strip()
        if resolution not in {"accept", "reject", "defer"}:
            raise SpecflowError(f"非法裁决：{resolution}（可选 accept/reject/defer）")
        if not any(str(item.get("conflict_id")) == key for item in self.conflicts()):
            raise SpecflowError(f"待审冲突不存在或已裁决：{key}")
        self._append(
            self.conflicts_path,
            {
                "conflict_id": key,
                "status": "resolved",
                "resolution": resolution,
                "resolved_at": now_iso(),
                "resolved_by": by,
                "correlation_id": correlation_id(),
            },
        )
        return {"resolved": True, "conflict_id": key, "resolution": resolution}

    def export_bundle(self, path: Path) -> dict[str, Any]:
        """导出可跨环境迁移的知识包（规则 + 待审冲突 + 撤回历史 + 校验和）。"""
        bundle: dict[str, Any] = {
            "kind": "specflow-org-bundle",
            "schema_version": 2,
            "exported_at": now_iso(),
            "root": str(self.root),
            "rules": self.rules(),
            "conflicts": self.conflicts(),
            "retracted": [
                item for item in self._read_lines(self.rules_path) if item.get("status") == "retracted"
            ],
        }
        target = Path(path)
        payload = json.dumps(bundle, ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(target, payload)
        # 摘要必须对**落盘字节**计算：调用方拿它校验导出文件的完整性。
        # 此前是「sort_keys 重建一份再算」，与写盘字节（indent=2、未排序键、
        # 末尾换行）处处不同，这个值永远对不上文件本身（已复现：返回
        # 5dab69d6d7da06d2，文件真实摘要 8b02834b115f107c）。
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
        return {
            "path": str(target),
            "rules": len(bundle["rules"]),
            "conflicts": len(bundle["conflicts"]),
            "sha256": digest,
        }

    def import_bundle(self, path: Path, *, by: str = "") -> dict[str, Any]:
        """导入知识包并复用 publish 的去重 / CAS / 审计链路。"""
        if not self.enabled:
            return {"imported": 0, "enabled": False}
        self._authorize("org:publish", f"bundle:{path}", by=by)
        source = Path(path)
        try:
            bundle = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SpecflowError(f"知识包不可读：{source}（{exc}）") from exc
        if not isinstance(bundle, dict) or bundle.get("kind") != "specflow-org-bundle":
            raise SpecflowError("知识包格式不合法（缺少 kind=specflow-org-bundle）")
        rules = [
            {
                "id": item.get("id"),
                "text": item.get("text"),
                "criteria": item.get("criteria"),
                "counterexample": item.get("counterexample"),
            }
            for item in (bundle.get("rules") or [])
            if isinstance(item, dict) and item.get("text")
        ]
        result = self.publish(
            project="imported-bundle",
            requirement=str(source.name),
            rules=rules,
            conflicts=[
                str(item.get("text") or "")
                for item in (bundle.get("conflicts") or [])
                if isinstance(item, dict)
            ],
            version=f"bundle-schema-{bundle.get('schema_version', 1)}",
            by=by,
        )
        return {"imported": len(result["published"]), **result}
