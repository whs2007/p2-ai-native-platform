"""M1 数据 schema 迁移单测：版本盘点 / 规范化迁移 / 备份回滚 / 高版本护栏 / CLI。

这组用例的共同目的不是"迁移能跑通"，而是**迁移说真话**：
- 高版本必须拒绝（而不是尽力读）；
- `--dry-run` 必须零副作用；
- 写失败必须回到迁移前（不能留半迁移状态）；
- 重复执行必须 no-op（不能每次刷新版本号制造噪声）。
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from conftest import run_cli

from specflow.artifacts.indexer import Indexer
from specflow.doctor import run_doctor
from specflow.engine.state import StateStore
from specflow.errors import SchemaVersionError, UsageError
from specflow.migrations import (
    CURRENT_SCHEMA,
    MIGRATIONS,
    apply,
    detect,
    plan,
)
from specflow.util import dump_json


def _seed_state(settings, *, schema_version: int = 1, artifacts: dict | None = None) -> None:
    payload = {
        "schema_version": schema_version,
        "stage": "S3",
        "owner": "tester",
        "artifacts": artifacts
        if artifacts is not None
        else {"design.md": {"hash": "ABCDEF", "status": "approved", "version": 2}},
        "gates": {},
        "rounds": {},
        "updated_at": "2026-12-01T00:00:00+08:00",
    }
    dump_json(Path(settings.state_path), payload)


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return run_cli(repo, "migrate", *args)


# ---------------------------------------------------------------------- #
# 盘点
# ---------------------------------------------------------------------- #
def test_fresh_repo_is_up_to_date(inited_repo: Path, settings) -> None:
    """新 init 的仓库即当前版本——不能"刚建好就要迁移"。"""
    detection = detect(settings)
    assert detection.up_to_date
    assert detection.repo_version == CURRENT_SCHEMA
    assert detection.pending == []


def test_detect_reports_pending_step(inited_repo: Path, settings) -> None:
    _seed_state(settings)
    detection = detect(settings)
    assert detection.repo_version == 1
    assert detection.blocked is None
    assert [(step["from"], step["to"]) for step in detection.pending] == [(1, 2), (2, 3)]


def test_detect_ignores_missing_files(inited_repo: Path, settings) -> None:
    """只有一个文件存在时，仍以它为版本依据。"""
    Path(settings.artifacts_index_path).unlink(missing_ok=True)
    _seed_state(settings)
    detection = detect(settings)
    assert detection.versions == {"state": 1}


# ---------------------------------------------------------------------- #
# 迁移正确性
# ---------------------------------------------------------------------- #
def test_apply_normalizes_artifact_records(inited_repo: Path, settings) -> None:
    _seed_state(settings)
    report = apply(settings)

    assert report["status"] == "migrated"
    assert report["repo_version"] == 1
    assert report["target"] == CURRENT_SCHEMA

    state = json.loads(Path(settings.state_path).read_text(encoding="utf-8"))
    assert state["schema_version"] == CURRENT_SCHEMA
    info = state["artifacts"]["design.md"]
    assert info["hash"] == "abcdef", "hash 必须统一小写，否则逐字比对会误判产物被改"
    assert info["stage"] == "S3", "缺 stage 时应回退到状态文件的当前阶段"
    assert info["updated_at"], "缺 updated_at 时应补时间戳"
    assert info["status"] == "approved", "已有字段不得被迁移改动"


def test_apply_is_idempotent(inited_repo: Path, settings) -> None:
    _seed_state(settings)
    apply(settings)
    before = Path(settings.state_path).read_text(encoding="utf-8")

    again = apply(settings)
    assert again["status"] == "up-to-date"
    assert Path(settings.state_path).read_text(encoding="utf-8") == before


def test_dry_run_reports_changes_without_writing(inited_repo: Path, settings) -> None:
    _seed_state(settings)
    before = Path(settings.state_path).read_text(encoding="utf-8")

    report = apply(settings, dry_run=True)

    assert report["status"] == "dry-run"
    assert report["changes"], "预演必须能说清会改什么"
    assert Path(settings.state_path).read_text(encoding="utf-8") == before
    backup_root = Path(settings.backup_dir)
    assert not list(backup_root.glob("migrate-*")), "预演不得产生备份（备份本身也是副作用）"


def test_backup_contains_pre_migration_content(inited_repo: Path, settings) -> None:
    _seed_state(settings)
    report = apply(settings)

    backup = Path(report["backup"])
    assert backup.is_dir()
    snapshot = json.loads((backup / "state-state.json").read_text(encoding="utf-8"))
    assert snapshot["schema_version"] == 1, "备份必须是迁移前的样子，否则回滚无意义"


def test_write_failure_rolls_back(inited_repo: Path, settings, monkeypatch) -> None:
    _seed_state(settings)
    before = Path(settings.state_path).read_text(encoding="utf-8")

    import specflow.migrations as module

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(module, "dump_json", boom)

    with pytest.raises(SchemaVersionError) as excinfo:
        apply(settings)
    assert "回滚" in excinfo.value.message
    assert Path(settings.state_path).read_text(encoding="utf-8") == before


# ---------------------------------------------------------------------- #
# 版本护栏
# ---------------------------------------------------------------------- #
def test_high_version_state_is_rejected_with_exit_code_3(inited_repo: Path, settings) -> None:
    """数据比程序新时必须停：继续读写会静默丢字段，且不可逆。"""
    _seed_state(settings, schema_version=99)

    with pytest.raises(SchemaVersionError) as excinfo:
        StateStore(Path(settings.state_path)).load()
    assert excinfo.value.exit_code == 3, "这是需人工决策，不是门控拒绝（2）"

    detection = detect(settings)
    assert detection.blocked is not None
    assert "99" in detection.blocked


def test_apply_refuses_high_version(inited_repo: Path, settings) -> None:
    _seed_state(settings, schema_version=99)
    with pytest.raises(SchemaVersionError):
        apply(settings)


def test_index_high_version_is_rejected(inited_repo: Path, settings) -> None:
    path = Path(settings.artifacts_index_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    dump_json(path, {"schema_version": 99, "artifacts": {}, "files": {}})

    with pytest.raises(SchemaVersionError):
        Indexer(settings).load()


def test_new_index_file_is_written_at_current_version(inited_repo: Path, settings) -> None:
    """新建索引不能写成 v1——否则下一个人会误以为需要迁移。"""
    path = Path(settings.artifacts_index_path)
    path.unlink(missing_ok=True)

    data = Indexer(settings).load()
    assert data["schema_version"] == CURRENT_SCHEMA


# ---------------------------------------------------------------------- #
# 迁移链完整性
# ---------------------------------------------------------------------- #
def test_plan_rejects_missing_step(monkeypatch) -> None:
    monkeypatch.delitem(MIGRATIONS, 2)
    with pytest.raises(SchemaVersionError):
        plan(1)


def test_plan_rejects_downgrade() -> None:
    with pytest.raises(UsageError):
        plan(CURRENT_SCHEMA, to_version=1)


def test_plan_rejects_future_target() -> None:
    with pytest.raises(SchemaVersionError):
        plan(1, to_version=CURRENT_SCHEMA + 1)


# ---------------------------------------------------------------------- #
# CLI
# ---------------------------------------------------------------------- #
def test_cli_check_exit_codes(inited_repo: Path, settings) -> None:
    _seed_state(settings)

    pending = _run(inited_repo, "--check")
    assert pending.returncode == 2, "--check 有待迁移项必须让 CI 变红"

    migrated = _run(inited_repo)
    assert migrated.returncode == 0

    latest = _run(inited_repo, "--check")
    assert latest.returncode == 0


def test_cli_check_json_is_machine_readable(inited_repo: Path, settings) -> None:
    _seed_state(settings)
    result = _run(inited_repo, "--check", "--json")
    payload = json.loads(result.stdout)
    assert payload["pending"][-1]["to"] == CURRENT_SCHEMA
    assert payload["repo_version"] == 1


def test_cli_dry_run_does_not_write(inited_repo: Path, settings) -> None:
    _seed_state(settings)
    before = Path(settings.state_path).read_text(encoding="utf-8")

    result = _run(inited_repo, "--dry-run")
    assert result.returncode == 0
    assert "预演" in result.stdout
    assert Path(settings.state_path).read_text(encoding="utf-8") == before


def test_cli_check_says_uninitialized_when_no_files(tmp_path: Path) -> None:
    """空仓库不能报 "v2 已是最新"：正确说法是"没有数据文件"。"""
    result = run_cli(tmp_path, "migrate", "--check")
    assert result.returncode == 0
    assert "未初始化" in result.stdout


def test_cli_high_version_exits_3(inited_repo: Path, settings) -> None:
    _seed_state(settings, schema_version=99)
    result = run_cli(inited_repo, "status")
    assert result.returncode == 3


def test_cli_rejects_check_with_to(inited_repo: Path, settings) -> None:
    result = _run(inited_repo, "--check", "--to", "2")
    assert result.returncode == 1


# ---------------------------------------------------------------------- #
# doctor
# ---------------------------------------------------------------------- #
def test_doctor_warns_on_pending_migration(inited_repo: Path, settings) -> None:
    _seed_state(settings)
    report = run_doctor(settings)
    items = {item["name"]: item for item in report["checks"]}
    assert items["schema_version"]["status"] == "WARN"
    assert "1→2" in items["schema_version"]["detail"]


def test_doctor_fails_on_high_version(inited_repo: Path, settings) -> None:
    _seed_state(settings, schema_version=99)
    report = run_doctor(settings)
    items = {item["name"]: item for item in report["checks"]}
    assert items["schema_version"]["status"] == "FAIL"
    assert items["spec_init"]["status"] == "WARN", "版本问题不该被报成『解析失败』"
