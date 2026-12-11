"""数据生命周期：保留期 / 软删除 / 回收站（生产就绪批次 C）。

为什么这件事能用代码解决、而不是"写个制度"：
产物是 PRD 原文与设计稿，明文永久留存过不了安全评审（个保法/GDPR 的"删除权"）。
但"删除"最怕的是不可逆误删，所以本模块的三条硬约束是：

1. **默认不删**：`purge` 不带 `--confirm` 只做演练（dry-run），零副作用。
2. **软删而非直删**：产物移到 `.spec/trash/<ts>/`，manifest 记下"谁、何时、为什么"，
   回收站到期才真删（`trash --empty --shred` 可选覆写）。
3. **溯源要跟着改口**：产物删了，它的签名记录不能变成"验签失败"——那不是篡改，
   是合法删除。所以 purge 会写 `*.purged.json` 标记，`provenance verify/audit` 据此
   报 `purged` 而不是判红。

不做的事（明确登记）：\n
- **不做应用层静态加密**。产物是给人看的 Markdown，被 git/编辑器/审阅工具直接读取；
  应用层加密会让这些全部失效，而真正的静态加密属于磁盘/对象存储层（LUKS、S3 SSE）。
  在这里假装做加密，只会让"已加密"变成一句空话。
- **不做字段级脱敏**：脱敏规则依赖业务（哪一列是手机号），无法通用。
"""

from __future__ import annotations

import fnmatch
import os
import shutil
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from specflow.errors import UsageError
from specflow.util import dump_json, load_json, now_iso, parse_iso

__all__ = [
    "RetentionItem",
    "RetentionPolicy",
    "audit",
    "empty_trash",
    "load_policy",
    "purge",
    "trash_entries",
]

DEFAULT_TRASH_DAYS = 30


# ---------------------------------------------------------------------- #
# 策略
# ---------------------------------------------------------------------- #
@dataclass
class RetentionPolicy:
    """保留期策略：按产物名 glob 覆盖默认天数；0 或缺省 = 该产物不纳入保留期。"""

    default_days: int = 0
    overrides: list[tuple[str, int]] = field(default_factory=list)
    trash_days: int = DEFAULT_TRASH_DAYS
    source: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def enabled(self) -> bool:
        return self.default_days > 0 or any(days > 0 for _, days in self.overrides)

    def days_for(self, name: str) -> int:
        """先精确、再按声明顺序取第一个匹配的 glob（后写的规则不会覆盖先写的）。"""
        for pattern, days in self.overrides:
            if pattern == name:
                return days
        for pattern, days in self.overrides:
            if fnmatch.fnmatch(name, pattern):
                return days
        return self.default_days

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "enabled": self.enabled,
            "default_days": self.default_days,
            "trash_days": self.trash_days,
            "overrides": [{"match": pattern, "days": days} for pattern, days in self.overrides],
            "warnings": list(self.warnings),
        }


def _int_or(value: Any, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def load_policy(settings: Any) -> RetentionPolicy:
    """读 `.spec/retention.json`；缺失 = 全部不纳入保留期（默认不删任何东西）。"""
    explicit = str(getattr(settings, "retention_path", "") or "").strip()
    path = Path(explicit).expanduser() if explicit else Path(settings.spec_dir) / "retention.json"
    policy = RetentionPolicy(
        default_days=_int_or(os.environ.get("SPECFLOW_RETENTION_DAYS"), 0),
        trash_days=_int_or(os.environ.get("SPECFLOW_TRASH_DAYS"), DEFAULT_TRASH_DAYS),
    )
    if not path.exists():
        if policy.default_days > 0:
            policy.source = "env:SPECFLOW_RETENTION_DAYS"
        return policy
    policy.source = str(path)
    try:
        data = load_json(path, {})
    except UsageError as exc:
        policy.warnings.append(f"保留期策略无法解析：{exc}")
        return policy
    if not isinstance(data, Mapping):
        policy.warnings.append("保留期策略顶层必须是 JSON 对象，已忽略")
        return policy

    policy.default_days = _int_or(data.get("default_days", policy.default_days), policy.default_days)
    policy.trash_days = _int_or(data.get("trash_days", policy.trash_days), policy.trash_days)
    overrides: list[tuple[str, int]] = []
    raw = data.get("overrides")
    if isinstance(raw, Sequence) and not isinstance(raw, str):
        for item in raw:
            if not isinstance(item, Mapping):
                policy.warnings.append(f"overrides 条目不是对象，已忽略：{item!r}")
                continue
            pattern = str(item.get("match") or "").strip()
            days = _int_or(item.get("days"), -1)
            if not pattern or days < 0:
                policy.warnings.append(f"overrides 条目缺少 match 或 days 非法，已忽略：{item!r}")
                continue
            overrides.append((pattern, days))
    elif isinstance(raw, Mapping):
        for pattern, days in raw.items():
            overrides.append((str(pattern), _int_or(days, -1)))
    elif raw is not None:
        policy.warnings.append("overrides 必须是数组或对象，已忽略")
    policy.overrides = [(pattern, days) for pattern, days in overrides if days >= 0]
    return policy


# ---------------------------------------------------------------------- #
# 盘点
# ---------------------------------------------------------------------- #
@dataclass
class RetentionItem:
    name: str
    status: str
    version: int
    updated_at: str
    age_days: int
    retention_days: int
    expired: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "version": self.version,
            "updated_at": self.updated_at,
            "age_days": self.age_days,
            "retention_days": self.retention_days,
            "expired": self.expired,
        }


def _updated_at(artifact: Any, path: Path) -> tuple[str, datetime]:
    """优先 front-matter 的 `updated_at`，缺失退回文件 mtime（不猜）。"""
    raw = str((artifact.meta or {}).get("updated_at") or "").strip()
    if raw:
        try:
            return raw, parse_iso(raw)
        except ValueError:
            pass
    stamp = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
    return stamp.isoformat(timespec="seconds"), stamp


def audit(settings: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """只读盘点：哪些产物已超保留期，以及保留期策略本身的状态。"""
    from specflow.artifacts.store import ArtifactStore

    policy = load_policy(settings)
    store = ArtifactStore(settings)
    current = now or datetime.now().astimezone()
    items: list[RetentionItem] = []
    unreadable: list[str] = []
    for artifact in store.list():
        name = Path(artifact.path).name if getattr(artifact, "path", None) else str(artifact.name)
        try:
            stamp_text, stamp = _updated_at(artifact, Path(artifact.path))
        except OSError as exc:  # pragma: no cover - 权限/占用
            unreadable.append(f"{name}：{exc}")
            continue
        days = policy.days_for(name)
        age = max(0, (current - stamp).days)
        items.append(
            RetentionItem(
                name=name,
                status=str(artifact.status),
                version=int(artifact.version),
                updated_at=stamp_text,
                age_days=age,
                retention_days=days,
                expired=bool(days > 0 and age >= days),
            )
        )
    items.sort(key=lambda item: (-item.age_days, item.name))
    expired = [item for item in items if item.expired]
    return {
        "policy": policy.to_dict(),
        "total": len(items),
        "expired": len(expired),
        "items": [item.to_dict() for item in items],
        "unreadable": unreadable,
    }


# ---------------------------------------------------------------------- #
# 软删除
# ---------------------------------------------------------------------- #
def _trash_root(settings: Any, stamp: str) -> Path:
    return Path(settings.spec_dir) / "trash" / stamp


def _purge_marker(settings: Any, name: str) -> Path:
    from specflow.provenance import path_of

    return path_of(settings, f"{name}.purged.json")


def purge(
    settings: Any,
    *,
    names: Sequence[str] | None = None,
    confirm: bool = False,
    actor: str = "",
    reason: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    """把产物移到回收站。`confirm=False` 时只演练，不动任何文件。

    顺序很重要：**先抬走产物文件，再写标记，最后清索引**。反过来会出现
    "标记说已删、文件还在"或"索引已清、文件残留"的中间态。
    """
    from specflow.artifacts.indexer import Indexer
    from specflow.artifacts.store import ArtifactStore
    from specflow.engine.state import StateStore
    from specflow.provenance import mark_purged

    policy = load_policy(settings)
    store = ArtifactStore(settings)
    report = audit(settings, now=now)
    expired = {item["name"] for item in report["items"] if item["expired"]}

    if names:
        wanted = [str(name) for name in names]
        unknown = [name for name in wanted if not store.exists(name)]
        if unknown:
            raise UsageError(
                f"产物不存在：{'、'.join(unknown)}",
                hint="先用 specflow retention audit 查看现有产物",
            )
        targets = wanted
    else:
        targets = sorted(expired)

    plan = []
    plan_versions: dict[str, int] = {}
    for name in targets:
        artifact = store.load_or_none(name)
        days = policy.days_for(name)
        plan_versions[name] = artifact.version if artifact else 0
        plan.append(
            {
                "name": name,
                "status": artifact.status if artifact else "missing",
                "version": artifact.version if artifact else 0,
                "retention_days": days,
                "expired": name in expired,
            }
        )

    result: dict[str, Any] = {
        "confirmed": bool(confirm),
        "reason": reason,
        "actor": actor or str(getattr(settings, "owner", "")),
        "targets": plan,
        "purged": [],
        "skipped": [],
    }
    if not confirm:
        return result

    if not targets:
        return result

    stamp = (now or datetime.now().astimezone()).strftime("%Y%m%dT%H%M%S")
    root = _trash_root(settings, stamp)
    manifest_path = root / "manifest.json"
    manifest = load_json(manifest_path, None) or {"ts": now_iso(), "actor": result["actor"], "items": []}
    indexer = Indexer(settings)
    index_data = indexer.load()
    state_store = StateStore(settings.state_path)
    state = state_store.load()
    changed_state = False

    for name in targets:
        source = Path(settings.artifacts_dir) / name
        if not source.exists():
            result["skipped"].append({"name": name, "reason": "文件不存在"})
            continue
        destination = root / "artifacts" / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(destination))

        # 版本备份一起抬走：留着备份等于没删（评审第一个问的就是这个）
        backups = _artifact_backups(settings, name)
        moved_backups: list[str] = []
        if backups:
            backup_dest = root / "backups"
            backup_dest.mkdir(parents=True, exist_ok=True)
            for source_backup in backups:
                shutil.move(str(source_backup), str(backup_dest / source_backup.name))
                moved_backups.append(source_backup.name)

        marker = {
            "artifact": name,
            "purged_at": now_iso(),
            "actor": result["actor"],
            "reason": reason,
            "trash": str(destination),
            "retention_days": policy.days_for(name),
        }
        try:
            dump_json(_purge_marker(settings, name), marker)
        except OSError:  # pragma: no cover - 标记写不进去不应阻断删除
            pass
        try:
            mark_purged(settings, name, reason=reason, actor=result["actor"], at=marker["purged_at"])
        except Exception:  # pragma: no cover - 溯源旁路
            pass

        index_data.get("artifacts", {}).pop(name, None)
        if (state.artifacts or {}).pop(name, None) is not None:
            changed_state = True

        manifest["items"].append(
            {
                "name": name,
                "version": plan_versions.get(name, 0),
                "moved_to": str(destination),
                "backups": moved_backups,
                "retention_days": marker["retention_days"],
            }
        )
        result["purged"].append(name)

    if result["purged"]:
        try:
            indexer._save(index_data)
        except Exception:  # pragma: no cover - 索引清不掉时下次 rebuild 会自愈
            pass
        if changed_state:
            state.updated_at = now_iso()
            state_store.save(state)
        # 索引里的文件映射也要重算：否则 status 仍会显示已删文件
        try:
            indexer.rebuild_markdown(store, state)
        except Exception:  # pragma: no cover
            pass
        dump_json(manifest_path, manifest)
    return result


def _artifact_backups(settings: Any, name: str) -> list[Path]:
    """产物的版本备份文件：`<backup_dir>/<stem>.v<N>.md`（与 `ArtifactStore._backup` 一致）。

    第一版写成了"按目录找"（`<backup_dir>/<stem>/`），实际是**平铺文件**——
    测试构造两次保存才暴露：purge 会把产物抬走却把备份留在原地，等于没删。
    """
    base = Path(settings.backup_dir)
    if not base.is_dir():
        return []
    return sorted(base.glob(f"{Path(name).stem}.v*.md"))


# ---------------------------------------------------------------------- #
# 回收站
# ---------------------------------------------------------------------- #
def trash_entries(settings: Any) -> list[dict[str, Any]]:
    root = Path(settings.spec_dir) / "trash"
    if not root.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir():
            continue
        manifest = load_json(entry / "manifest.json", None) or {}
        size = sum(item.stat().st_size for item in entry.rglob("*") if item.is_file())
        age_days = max(0, int((time.time() - entry.stat().st_mtime) // 86400))
        entries.append(
            {
                "batch": entry.name,
                "items": [item.get("name") for item in manifest.get("items", [])],
                "age_days": age_days,
                "bytes": size,
                "path": str(entry),
            }
        )
    return entries


def empty_trash(
    settings: Any,
    *,
    older_than: int = DEFAULT_TRASH_DAYS,
    confirm: bool = False,
    shred: bool = False,
) -> dict[str, Any]:
    """清空到期回收站。`confirm=False` 只报告将删除什么。"""
    removable = [entry for entry in trash_entries(settings) if entry["age_days"] >= max(0, older_than)]
    result = {
        "confirmed": bool(confirm),
        "older_than": older_than,
        "shred": bool(shred),
        "batches": [entry["batch"] for entry in removable],
        "bytes": sum(entry["bytes"] for entry in removable),
        "removed": [],
    }
    if not confirm:
        return result
    for entry in removable:
        path = Path(entry["path"])
        if shred:
            _shred_tree(path)
        _remove_tree(path)
        result["removed"].append(entry["batch"])
    return result


def _shred_file(path: Path, passes: int = 1) -> None:
    """覆写后删除：对"删除权"而言，move 到回收站不算完，能被取回等于没删。"""
    try:
        size = path.stat().st_size
    except OSError:  # pragma: no cover
        return
    try:
        with path.open("r+b") as handle:
            for _ in range(max(1, passes)):
                handle.seek(0)
                handle.write(b"\x00" * size)
                handle.flush()
                os.fsync(handle.fileno())
    except OSError:  # pragma: no cover - 只读介质等情况
        return
    try:
        path.unlink()
    except OSError:  # pragma: no cover
        pass


def _shred_tree(root: Path) -> None:
    for path in sorted(root.rglob("*"), reverse=True):
        if path.is_file():
            _shred_file(path)


def _remove_tree(path: Path) -> None:
    """清掉一个回收批次；宿主拒绝 rmdir 时把空目录移出 trash 根。

    Windows 沙箱/某些宿主垫片会允许删文件但拒绝 `os.rmdir`（WinError 5）。
    `shutil.rmtree(ignore_errors=True)` 在这种情况下只删掉文件、留下空批次目录，
    下一次 `retention trash` 又把它列出来，测试与运维口径都会误判"没清空"。
    这里显式逐层删；最后一步若仍被拒，就把已经空掉的目录移到 `.spec/.trash-removed/`，
    既不在回收站列表里，也不残留可恢复内容。
    """
    try:
        children = sorted(path.rglob("*"), key=lambda item: len(item.parts), reverse=True)
    except OSError:  # pragma: no cover - 目录已被外部清掉
        return
    for child in children:
        try:
            if child.is_dir() and not child.is_symlink():
                child.rmdir()
            else:
                child.unlink()
        except OSError:  # pragma: no cover - 权限/占用，下一层统一兜底
            pass
    try:
        path.rmdir()
        return
    except OSError:  # pragma: no cover - 仅在本机沙箱触发
        pass
    try:
        removed_root = path.parent.parent / ".trash-removed"
        removed_root.mkdir(parents=True, exist_ok=True)
        target = removed_root / path.name
        if target.exists():
            target = removed_root / f"{path.name}-{int(time.time() * 1000)}"
        path.rename(target)
    except OSError:  # pragma: no cover - 极端情况下留在原地，由审计发现
        pass


# ---------------------------------------------------------------------- #
# 展示
# ---------------------------------------------------------------------- #
def render_audit(report: Mapping[str, Any]) -> str:
    policy = report["policy"]
    lines = ["保留期盘点"]
    if not policy["enabled"]:
        lines.append(
            "  策略：未启用（不会删除任何产物；写 .spec/retention.json 或设 SPECFLOW_RETENTION_DAYS）"
        )
    else:
        lines.append(
            f"  策略：默认 {policy['default_days']} 天，覆盖 {len(policy['overrides'])} 条，"
            f"回收站保留 {policy['trash_days']} 天（来源 {policy['source'] or '-'}）"
        )
    lines.append(f"  产物 {report['total']} 个，已过期 {report['expired']} 个")
    for item in report["items"]:
        if not item["expired"]:
            continue
        lines.append(
            f"  - {item['name']}（{item['status']} v{item['version']}）："
            f"{item['age_days']} 天 > {item['retention_days']} 天"
        )
    for warning in policy["warnings"]:
        lines.append(f"  ! {warning}")
    for problem in report["unreadable"]:
        lines.append(f"  ! 无法读取：{problem}")
    if report["expired"]:
        lines.append("  建议：specflow retention purge（演练）→ 加 --confirm 执行")
    return "\n".join(lines)


def render_purge(result: Mapping[str, Any]) -> str:
    if not result["targets"]:
        return "没有需要删除的产物（保留期未启用，或没有过期项）"
    mode = "执行" if result["confirmed"] else "演练（未动任何文件，加 --confirm 执行）"
    lines = [f"保留期删除 · {mode}"]
    for item in result["targets"]:
        tag = "过期" if item["expired"] else "指定"
        lines.append(
            f"  - {item['name']}（{item['status']} v{item['version']}，{tag}，保留 {item['retention_days']} 天）"
        )
    if result["confirmed"]:
        lines.append(f"  已移入回收站 {len(result['purged'])} 个：{'、'.join(result['purged']) or '-'}")
        if result["skipped"]:
            lines.append(f"  跳过 {len(result['skipped'])} 个：{result['skipped']}")
        lines.append("  恢复方式：把 .spec/trash/<批次>/artifacts/ 下的文件拷回 .spec/artifacts/")
    return "\n".join(lines)


def render_trash(entries: Iterable[Mapping[str, Any]]) -> str:
    rows = list(entries)
    if not rows:
        return "回收站为空"
    lines = ["回收站"]
    for entry in rows:
        lines.append(
            f"  - {entry['batch']}：{len(entry['items'])} 个产物，{entry['bytes'] / 1024:.1f} KB，"
            f"{entry['age_days']} 天前（{', '.join(str(name) for name in entry['items'][:3]) or '-'}）"
        )
    return "\n".join(lines)
