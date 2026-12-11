"""整仓快照备份（生产就绪批次 D）。

为什么不是"写个 rsync 脚本放文档里"：README 与 docs/16 都写了"建议用 rsync"，
但建议不会被执行。备份真正需要的三件事是 **可一键跑、可校验、可轮转**——
所以做成命令，能被 cron / CI 直接调度，且每次产出带 sha256 与文件清单。

三条取舍：

1. **只打包 `.spec/`，不打包工作区代码**：代码在 git 里，`.spec/` 才是不可重建的资产
   （产物、备份版本、审计链、溯源记录）。
2. **排除自己的输出目录**：快照落 `.spec/backup/snapshots/`，打包时必须跳过，
   否则第 N 次备份会把前 N-1 个快照也装进去，体积指数级膨胀。
3. **快照是 zip 而不是目录树**：单个文件才好算 sha256、才好拷到对象存储、才不会被
   "rsync 到一半失败"这种事毁掉。代价是无法增量——这里接受，因为 `.spec/` 通常很小。
"""

from __future__ import annotations

import hashlib
import shutil
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from specflow.util import now_iso

__all__ = [
    "SnapshotResult",
    "create_snapshot",
    "list_snapshots",
    "prune_snapshots",
    "restore_hint",
    "snapshot_dir",
]

#: 打包时一律跳过的目录（相对 .spec）：锁、缓存、以及快照自己的输出目录
_SKIP_DIRS = {"locks", "cache", "backup/snapshots"}
_SKIP_SUFFIXES = {".lock", ".tmp"}


@dataclass
class SnapshotResult:
    path: Path | None
    files: int = 0
    bytes: int = 0
    sha256: str = ""
    created_at: str = ""
    skipped: list[str] = field(default_factory=list)
    pruned: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.path is not None,
            "path": str(self.path) if self.path else "",
            "files": self.files,
            "bytes": self.bytes,
            "sha256": self.sha256,
            "created_at": self.created_at,
            "skipped": list(self.skipped),
            "pruned": list(self.pruned),
            "restore": restore_hint(self.path) if self.path else "",
        }


def snapshot_dir(settings: Any, out: Path | None) -> Path:
    if out is not None:
        return Path(out).expanduser()
    return Path(settings.spec_dir) / "backup" / "snapshots"


def _iter_files(root: Path, *, include_traces: bool) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if any(rel == skip or rel.startswith(skip + "/") for skip in _SKIP_DIRS):
            continue
        if not include_traces and (rel == "traces" or rel.startswith("traces/")):
            continue
        if path.suffix in _SKIP_SUFFIXES:
            continue
        files.append(path)
    return files


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def create_snapshot(
    settings: Any,
    *,
    out: Path | None = None,
    keep: int = 5,
    include_traces: bool = False,
    now: datetime | None = None,
) -> SnapshotResult:
    """打包 `.spec/` 为 zip，并按 `keep` 轮转旧快照（0 = 不轮转）。"""
    spec_dir = Path(settings.spec_dir)
    if not spec_dir.is_dir():
        return SnapshotResult(path=None, skipped=["未初始化：.spec 目录不存在"])

    target_dir = snapshot_dir(settings, out)
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now().astimezone()).strftime("%Y%m%dT%H%M%S")
    target = target_dir / f"spec-{stamp}.zip"
    if target.exists():  # pragma: no cover - 同一秒重复调用
        target = target_dir / f"spec-{stamp}-{len(list(target_dir.glob('spec-*.zip')))}.zip"

    files = _iter_files(spec_dir, include_traces=include_traces)
    result = SnapshotResult(path=None, created_at=now_iso())
    skipped: list[str] = []

    # 先写临时文件再原子替换：半截 zip 比没有备份更危险（看起来有备份，恢复时才炸）
    temp = target.with_suffix(".zip.part")
    try:
        with zipfile.ZipFile(temp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in files:
                try:
                    archive.write(path, path.relative_to(spec_dir).as_posix())
                except OSError as exc:  # pragma: no cover - 文件被占用
                    skipped.append(f"{path.name}: {exc}")
        temp.replace(target)
    except OSError as exc:
        temp.unlink(missing_ok=True)
        return SnapshotResult(path=None, skipped=[*skipped, f"打包失败：{exc}"])

    result.path = target
    result.files = len(files) - len(skipped)
    result.bytes = target.stat().st_size
    result.sha256 = _sha256_file(target)
    result.skipped = skipped
    if keep > 0:
        result.pruned = prune_snapshots(target_dir, keep=keep, keep_file=target)
    return result


def list_snapshots(target_dir: Path) -> list[dict[str, Any]]:
    if not target_dir.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for path in sorted(target_dir.glob("spec-*.zip"), reverse=True):
        stat = path.stat()
        rows.append(
            {
                "path": str(path),
                "bytes": stat.st_size,
                "modified": datetime.fromtimestamp(stat.st_mtime).astimezone().isoformat(timespec="seconds"),
            }
        )
    return rows


def prune_snapshots(target_dir: Path, *, keep: int, keep_file: Path | None = None) -> list[str]:
    """只保留最新 `keep` 个快照；返回被删除的文件名。"""
    snapshots = sorted(target_dir.glob("spec-*.zip"), key=lambda path: path.stat().st_mtime, reverse=True)
    removed: list[str] = []
    kept = 0
    for path in snapshots:
        if keep_file is not None and path == keep_file:
            kept += 1
            continue
        if kept < keep:
            kept += 1
            continue
        try:
            path.unlink()
            removed.append(path.name)
        except OSError:  # pragma: no cover - 占用时留给下次
            continue
    return removed


def restore_hint(path: Path | None) -> str:
    if path is None:
        return ""
    return f"解压到项目根即可回滚：python -c \"import zipfile;zipfile.ZipFile(r'{path}').extractall('.')\""


def copy_latest_to(settings: Any, destination: Path) -> Path | None:
    """把最新快照拷到外部目录（异地备份的最小实现）。"""
    snapshots = list_snapshots(Path(settings.spec_dir) / "backup" / "snapshots")
    if not snapshots:
        return None
    source = Path(snapshots[0]["path"])
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / source.name
    shutil.copy2(source, target)
    return target
