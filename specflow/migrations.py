"""`.spec/` 数据的 schema 版本契约与可逆迁移链（M1 · 生产就绪计划书批次 A）。

## 为什么需要这个模块

`state.json` 与 `index/artifacts.json` 早就写了 `schema_version` 字段，但读取侧只是
`int(payload.get("schema_version") or 1)`——**从不校验**。这个"有字段没有契约"的状态
在两个方向上都会造成静默损坏：

- 新版本程序写出的状态被旧版本程序打开：未知字段被 `from_dict` 丢弃，下一次 `save()`
  把"丢了字段的结果"写回，**原数据不可恢复**；
- 旧数据被新程序按新语义解读：缺字段的产物记录变成 `None`/空串，而不是被补齐，
  门控与一致性分析据此做出错误判断。

两个方向都不报错，属于"企业用三个月后才发现"的故障。

## 本模块提供

1. `CURRENT_SCHEMA` + 迁移注册表：版本升级有唯一入口，每次升级有可读摘要；
2. `detect()`：只读盘点，回答"这个仓库处在哪个版本、能不能迁"；
3. `apply()`：先备份 → 逐级迁移 → 失败回滚；已最新时**完全 no-op**（不备份、不写文件）。

## 设计取舍

- **高版本 fail-closed，低版本 fail-open**：`schema_version > CURRENT_SCHEMA` 说明数据
  比程序新，继续读写只会静默损坏，必须由人决定"升级程序"还是"回退数据"，
  因此抛 `SchemaVersionError`（退出码 3）。低于当前版本则可读（新字段一律有缺省），
  只在 `doctor` / `migrate --check` 里提示升级——避免一次升级把老仓库全锁死。
- **迁移对象是"文件集合"而非单文件**：一次版本升级常常同时动 `state.json` 与
  `index/artifacts.json`，若给两个文件各记版本号，会制造"state 已升、index 未升"的
  中间不一致态。版本号是仓库级概念，文件只是载体。
- **不引入通用迁移框架**：零运行时依赖是硬约束（`pyproject` 无第三方依赖），
  40 行注册表比 alembic 更符合本项目定位；纯函数 + 独立 IO 层，便于单测与演练。
- **迁移只做可解释的规范化**：`1→2` 只做三件有明确理由的事（hash 统一小写、补阶段、
  补时间戳）。"为迁移而迁移"的假工作量会让回滚失去意义。
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from specflow.errors import SchemaVersionError, UsageError
from specflow.util import dump_json, now_iso

__all__ = [
    "CURRENT_SCHEMA",
    "FILE_INDEX",
    "FILE_STATE",
    "MIGRATIONS",
    "Detection",
    "Migration",
    "apply",
    "detect",
    "plan",
    "repo_version",
]

#: 与 `state.json` / `artifacts.json` 中的版本字段同名
SCHEMA_KEY = "schema_version"

#: 当前程序支持的最高数据版本。提升此值必须同时注册一条迁移。
CURRENT_SCHEMA = 3

#: 逻辑文件名 → `Settings` 上的路径属性（迁移层不直接依赖 Settings，便于纯函数测试）
FILE_STATE = "state"
FILE_INDEX = "index"

_PATH_ATTR: dict[str, str] = {
    FILE_STATE: "state_path",
    FILE_INDEX: "artifacts_index_path",
}


# ---------------------------------------------------------------------- #
# 迁移定义
# ---------------------------------------------------------------------- #
@dataclass(frozen=True)
class Migration:
    """一步版本升级。

    `apply` 接收"逻辑文件名 → 已解析的 dict（不存在则 None）"的可变映射，
    原地修改并把**人类可读的变更条目**作为返回值 —— 返回值同时用于
    `--dry-run` 报告和测试断言，避免"迁移跑了但说不清改了什么"。
    """

    to_version: int
    summary: str
    apply: Callable[[dict[str, dict[str, Any] | None]], list[str]]

    @property
    def from_version(self) -> int:
        return self.to_version - 1


def _migrate_1_to_2(files: dict[str, dict[str, Any] | None]) -> list[str]:
    """v1 → v2：把历史遗留的产物记录规范化。

    三条规则都对应真实的兼容性问题：
    1. `hash` 统一小写 —— 早期记录可能来自大写 hex，逐字比对会误判"产物被改"；
    2. 缺 `stage` 的阶段记录 —— 早期版本不写该字段，一致性分析会把它当成"未知阶段"；
    3. 缺 `updated_at` —— 排序与保留期计算依赖它，缺失时回退到状态文件的更新时间。
    """
    changes: list[str] = []

    state = files.get(FILE_STATE)
    if isinstance(state, dict):
        artifacts = state.get("artifacts")
        if isinstance(artifacts, dict):
            fallback_stage = str(state.get("stage") or "S0A")
            fallback_ts = str(state.get("updated_at") or "") or now_iso()
            for name, raw in artifacts.items():
                if not isinstance(raw, dict):
                    continue
                digest = raw.get("hash")
                if isinstance(digest, str) and digest != digest.lower():
                    raw["hash"] = digest.lower()
                    changes.append(f"{FILE_STATE}:{name}.hash 转小写")
                if not raw.get("stage"):
                    raw["stage"] = fallback_stage
                    changes.append(f"{FILE_STATE}:{name}.stage 补为 {fallback_stage}")
                if not raw.get("updated_at"):
                    raw["updated_at"] = fallback_ts
                    changes.append(f"{FILE_STATE}:{name}.updated_at 补时间戳")
        state[SCHEMA_KEY] = 2
        changes.append(f"{FILE_STATE}:{SCHEMA_KEY}=1→2")

    index = files.get(FILE_INDEX)
    if isinstance(index, dict):
        artifacts = index.get("artifacts")
        if isinstance(artifacts, dict):
            for name, raw in artifacts.items():
                if not isinstance(raw, dict):
                    continue
                digest = raw.get("hash")
                if isinstance(digest, str) and digest != digest.lower():
                    raw["hash"] = digest.lower()
                    changes.append(f"{FILE_INDEX}:{name}.hash 转小写")
        index[SCHEMA_KEY] = 2
        changes.append(f"{FILE_INDEX}:{SCHEMA_KEY}=1→2")

    return changes


def _migrate_2_to_3(files: dict[str, dict[str, Any] | None]) -> list[str]:
    """v2 → v3：引入写入代数 `revision`（批次 E 的 CAS 比较值）。

    为什么这个"只是加一个字段"的改动也要占一个版本号：

    - v2 的 `state.json` 没有 `revision`，读取侧一律当 0。此时若两个进程先后写入，
      第二个进程的 `expected=0` 与盘上的 0 相等，**冲突检测被静默绕过**；
    - 只有把字段显式写进文件并把版本号抬到 3，才能区分"这份数据从未被 CAS 管理过"
      与"这份数据已纳入 CAS、当前 revision 就是 0"。

    换句话说：**不升版本就等于给老仓库留一个"检测不到冲突"的后门**。迁移本身只补
    一个 0，价值在版本号所表达的语义，而不是那行赋值。

    索引文件没有写入代数的概念（它是派生产物，可由 `index` 命令重建），只跟版本号。
    """
    changes: list[str] = []

    state = files.get(FILE_STATE)
    if isinstance(state, dict):
        if "revision" not in state:
            state["revision"] = 0
            changes.append(f"{FILE_STATE}:revision 初始化为 0")
        else:
            changes.append(f"{FILE_STATE}:revision 已存在（{state.get('revision')}），保持不变")
        state[SCHEMA_KEY] = 3
        changes.append(f"{FILE_STATE}:{SCHEMA_KEY}=2→3")

    index = files.get(FILE_INDEX)
    if isinstance(index, dict):
        index[SCHEMA_KEY] = 3
        changes.append(f"{FILE_INDEX}:{SCHEMA_KEY}=2→3")

    return changes


#: 目标版本 → 迁移。键必须是连续整数，`plan()` 会校验链路完整性。
MIGRATIONS: dict[int, Migration] = {
    2: Migration(
        to_version=2,
        summary="产物记录规范化：hash 小写、补 stage、补 updated_at",
        apply=_migrate_1_to_2,
    ),
    3: Migration(
        to_version=3,
        summary="引入写入代数 revision（并发写冲突检测的前提）",
        apply=_migrate_2_to_3,
    ),
}


# ---------------------------------------------------------------------- #
# 只读盘点
# ---------------------------------------------------------------------- #
def _read_payload(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """返回 (payload, 错误原因)。不存在返回 (None, None)。"""
    if not path.is_file():
        return None, None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
        return None, f"{path.name} 无法解析：{exc}"
    if not isinstance(raw, dict):
        return None, f"{path.name} 顶层结构应为对象，实际为 {type(raw).__name__}"
    return raw, None


def _version_of(payload: Mapping[str, Any] | None) -> int:
    if not payload:
        return CURRENT_SCHEMA
    try:
        return int(payload.get(SCHEMA_KEY) or 1)
    except (TypeError, ValueError):
        return 1


@dataclass
class Detection:
    """一次版本盘点的结果（只读，不落盘）。"""

    current: int
    versions: dict[str, int] = field(default_factory=dict)
    exists: dict[str, bool] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    pending: list[dict[str, Any]] = field(default_factory=list)
    blocked: str | None = None
    repo_version: int = 1

    @property
    def up_to_date(self) -> bool:
        return not self.blocked and not self.pending

    def to_dict(self) -> dict[str, Any]:
        return {
            "current": self.current,
            "repo_version": self.repo_version,
            "versions": dict(self.versions),
            "exists": dict(self.exists),
            "errors": dict(self.errors),
            "pending": list(self.pending),
            "blocked": self.blocked,
            "up_to_date": self.up_to_date,
        }


def repo_version(versions: Mapping[str, int], *, current: int = CURRENT_SCHEMA) -> int:
    """仓库整体版本 = 各文件版本的最小值。

    只要有一个文件落后，整个仓库就需要迁移；取最小值保证"落后最多"的那个决定进度。
    """
    if not versions:
        return current
    return min(versions.values())


def plan(from_version: int, *, to_version: int | None = None) -> list[Migration]:
    """从 `from_version` 升到 `to_version`（默认当前版本）的连续迁移链。

    链路缺口直接判错而不是跳过——跳过一步迁移等于用旧数据跑新语义，
    这是本项目最不想要的"静默损坏"。
    """
    target = CURRENT_SCHEMA if to_version is None else int(to_version)
    if target > CURRENT_SCHEMA:
        raise SchemaVersionError(
            f"目标版本 {target} 高于本程序支持的 {CURRENT_SCHEMA}。",
            hint="先升级程序，再对数据执行迁移；不要用低版本程序强行写高版本数据。",
        )
    if target < from_version:
        raise UsageError(
            f"不支持降级迁移：{from_version} → {target}。",
            hint="迁移会规范化数据，降级需要从 .spec/backup/ 恢复备份。",
        )
    steps: list[Migration] = []
    for version in range(from_version + 1, target + 1):
        migration = MIGRATIONS.get(version)
        if migration is None:
            raise SchemaVersionError(
                f"缺少 {version - 1} → {version} 的迁移实现，无法安全升级。",
                hint="在 specflow/migrations.py 的 MIGRATIONS 注册该步，或把数据恢复到该版本。",
            )
        steps.append(migration)
    return steps


def detect(settings: Any) -> Detection:
    """盘点 `.spec/` 各数据文件的版本（只读）。"""
    versions: dict[str, int] = {}
    exists: dict[str, bool] = {}
    errors: dict[str, str] = {}

    for logical, attr in _PATH_ATTR.items():
        path = Path(getattr(settings, attr))
        payload, error = _read_payload(path)
        if error:
            errors[logical] = error
        exists[logical] = path.is_file()
        if payload is not None:
            versions[logical] = _version_of(payload)

    repo = repo_version(versions)

    # 超前判定必须先于聚合：只要有一个文件比程序新就必须停。
    # （用 min() 求聚合会把「state=99、index=1」判成 v1 —— 超前的那个被平均掉了，
    #   这正是本模块要防的"静默损坏"，不能自己先犯一次。）
    ahead = {name: value for name, value in versions.items() if value > CURRENT_SCHEMA}
    if ahead:
        worst = max(ahead.values())
        names = "、".join(sorted(ahead))
        result = Detection(
            current=CURRENT_SCHEMA,
            versions=versions,
            exists=exists,
            errors=errors,
            repo_version=worst,
        )
        result.blocked = (
            f"数据版本 v{worst}（{names}）高于程序支持的 v{CURRENT_SCHEMA}，"
            "已停止读写以避免静默丢字段。"
        )
        return result

    result = Detection(
        current=CURRENT_SCHEMA,
        versions=versions,
        exists=exists,
        errors=errors,
        repo_version=repo,
    )

    try:
        result.pending = [
            {"from": step.from_version, "to": step.to_version, "summary": step.summary}
            for step in plan(repo)
        ]
    except SchemaVersionError as exc:
        result.blocked = exc.message
    except UsageError as exc:  # pragma: no cover - plan 的降级分支已由前面拦住
        result.blocked = exc.message
    return result


# ---------------------------------------------------------------------- #
# 执行
# ---------------------------------------------------------------------- #
def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S")


def _load_files(settings: Any) -> tuple[dict[str, dict[str, Any] | None], dict[str, Path]]:
    files: dict[str, dict[str, Any] | None] = {}
    paths: dict[str, Path] = {}
    for logical, attr in _PATH_ATTR.items():
        path = Path(getattr(settings, attr))
        paths[logical] = path
        if not path.is_file():
            files[logical] = None
            continue
        payload, error = _read_payload(path)
        if error:
            raise SchemaVersionError(
                f"迁移前置检查失败：{error}",
                hint="先修复或隔离该文件（参见 doctor 输出），再执行迁移。",
            )
        files[logical] = payload
    return files, paths


def _backup(paths: Mapping[str, Path], settings: Any) -> Path | None:
    """把待迁移文件复制到 `.spec/backup/migrate-<ts>/`，返回备份目录。"""
    existing = {name: path for name, path in paths.items() if path.is_file()}
    if not existing:
        return None
    target = Path(settings.backup_dir) / f"migrate-{_stamp()}"
    suffix = 0
    while target.exists():
        suffix += 1
        target = Path(settings.backup_dir) / f"migrate-{_stamp()}-{suffix}"
    target.mkdir(parents=True, exist_ok=True)
    for name, path in existing.items():
        shutil.copy2(path, target / f"{name}-{path.name}")
    return target


def apply(
    settings: Any,
    *,
    dry_run: bool = False,
    to_version: int | None = None,
) -> dict[str, Any]:
    """执行迁移。

    顺序固定为「盘点 → 备份 → 逐级变换 → 原子写 → 失败回滚」。
    `dry_run=True` 时变换只在内存里跑一遍，报告 changes 但**不写任何文件**——
    这是"先看会改什么，再决定改不改"的前提。
    """
    detection = detect(settings)
    if detection.blocked:
        raise SchemaVersionError(detection.blocked, hint="升级程序，或从 .spec/backup/ 恢复旧数据。")

    target = CURRENT_SCHEMA if to_version is None else int(to_version)
    steps = plan(detection.repo_version, to_version=target)

    if not steps:
        return {
            "status": "up-to-date",
            "dry_run": dry_run,
            "repo_version": detection.repo_version,
            "current": CURRENT_SCHEMA,
            "backup": None,
            "changes": [],
            "steps": [],
        }

    files, paths = _load_files(settings)

    changes: list[str] = []
    applied: list[dict[str, Any]] = []
    for step in steps:
        step_changes = step.apply(files)
        changes.extend(step_changes)
        applied.append({"from": step.from_version, "to": step.to_version, "summary": step.summary})

    if dry_run:
        return {
            "status": "dry-run",
            "dry_run": True,
            "repo_version": detection.repo_version,
            "target": target,
            "current": CURRENT_SCHEMA,
            "backup": None,
            "changes": changes,
            "steps": applied,
        }

    backup_dir = _backup(paths, settings)
    written: list[str] = []
    try:
        for logical, payload in files.items():
            if payload is None:
                continue
            dump_json(paths[logical], payload)
            written.append(logical)
    except Exception as exc:
        # 回滚：把备份原样拷回，宁可回到迁移前，也不留半迁移状态
        if backup_dir is not None:
            for logical, path in paths.items():
                snapshot = backup_dir / f"{logical}-{path.name}"
                if snapshot.is_file():
                    shutil.copy2(snapshot, path)
        raise SchemaVersionError(
            f"迁移写入失败，已回滚到迁移前状态：{type(exc).__name__}: {exc}",
            hint=f"备份目录：{backup_dir}；修复磁盘/权限问题后重跑 specflow migrate。",
        ) from exc

    return {
        "status": "migrated",
        "dry_run": False,
        "repo_version": detection.repo_version,
        "target": target,
        "current": CURRENT_SCHEMA,
        "backup": str(backup_dir) if backup_dir else None,
        "changes": changes,
        "steps": applied,
        "written": written,
    }
