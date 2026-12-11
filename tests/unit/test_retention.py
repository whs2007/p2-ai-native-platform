"""数据生命周期（批次 C）测试：保留期盘点 / 软删除 / 回收站 / 溯源改口。

最关键的三条契约：
- `purge` 不带 `--confirm` **零副作用**（演练不能变成误删）；
- 软删要把版本备份一起抬走（留着备份等于没删）；
- 产物被删后 `provenance` 报 `purged` 而不是"验签失败"（合法删除 ≠ 篡改）。
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from conftest import make_settings, run_cli

from specflow.artifacts.store import ArtifactStore
from specflow.engine.state import StateStore
from specflow.errors import UsageError
from specflow.provenance import audit as provenance_audit
from specflow.provenance import mark_purged, purge_marker, verify
from specflow.retention import (
    RetentionPolicy,
    audit,
    empty_trash,
    load_policy,
    purge,
    trash_entries,
)
from specflow.util import dump_json

BODY = "## 目标\n\n把拜访预约从 3 天压到 1 天。\n\n## 验收标准\n\n- 预约成功率 ≥ 80%\n"


def _write_policy(repo: Path, payload: dict) -> Path:
    path = repo / ".spec" / "retention.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    dump_json(path, payload)
    return path


def _make_artifact(repo: Path, name: str = "design.md", *, age_days: int = 0, status: str = "draft"):
    """造一个有真实 front-matter 的产物，并把 `updated_at` 改到 N 天前。"""
    settings = make_settings(repo)
    store = ArtifactStore(settings)
    artifact = store.save(name, BODY, status=status)
    path = store.path_of(name)
    old = (datetime.now().astimezone() - timedelta(days=age_days)).isoformat(timespec="seconds")
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"^updated_at:.*$", f"updated_at: {old}", text, count=1, flags=re.M)
    path.write_text(text, encoding="utf-8")
    return artifact


# ---------------------------------------------------------------------- #
# 策略
# ---------------------------------------------------------------------- #
def test_policy_disabled_by_default(tmp_path: Path) -> None:
    policy = load_policy(make_settings(tmp_path))
    assert policy.enabled is False
    assert policy.days_for("design.md") == 0


def test_policy_reads_default_days_from_file(tmp_path: Path) -> None:
    _write_policy(tmp_path, {"default_days": 90})
    policy = load_policy(make_settings(tmp_path))
    assert policy.enabled is True
    assert policy.days_for("anything.md") == 90


def test_policy_exact_override_beats_glob(tmp_path: Path) -> None:
    _write_policy(
        tmp_path,
        {"default_days": 90, "overrides": [{"match": "*.md", "days": 7}, {"match": "design.md", "days": 365}]},
    )
    policy = load_policy(make_settings(tmp_path))
    assert policy.days_for("design.md") == 365
    assert policy.days_for("tasks.md") == 7


def test_policy_zero_days_means_never_expire(tmp_path: Path) -> None:
    _write_policy(tmp_path, {"default_days": 30, "overrides": [{"match": "archive.md", "days": 0}]})
    policy = load_policy(make_settings(tmp_path))
    assert policy.days_for("archive.md") == 0


def test_policy_invalid_override_is_skipped_with_warning(tmp_path: Path) -> None:
    _write_policy(tmp_path, {"default_days": 10, "overrides": [{"match": "", "days": 5}, {"days": 5}]})
    policy = load_policy(make_settings(tmp_path))
    assert policy.overrides == []
    assert len(policy.warnings) == 2


def test_policy_env_default_days_without_file(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SPECFLOW_RETENTION_DAYS", "45")
    policy = load_policy(make_settings(tmp_path))
    assert policy.default_days == 45
    assert policy.enabled is True


# ---------------------------------------------------------------------- #
# 盘点
# ---------------------------------------------------------------------- #
def test_audit_reports_nothing_when_disabled(inited_repo: Path) -> None:
    _make_artifact(inited_repo, age_days=999)
    report = audit(make_settings(inited_repo))
    assert report["total"] == 1
    assert report["expired"] == 0


def test_audit_marks_expired_by_age(inited_repo: Path) -> None:
    _make_artifact(inited_repo, age_days=40)
    _write_policy(inited_repo, {"default_days": 30})
    report = audit(make_settings(inited_repo))
    assert report["expired"] == 1
    item = report["items"][0]
    assert item["name"] == "design.md"
    assert item["retention_days"] == 30
    assert item["age_days"] >= 39


def test_audit_keeps_fresh_artifact(inited_repo: Path) -> None:
    _make_artifact(inited_repo, age_days=1)
    _write_policy(inited_repo, {"default_days": 30})
    report = audit(make_settings(inited_repo))
    assert report["expired"] == 0


# ---------------------------------------------------------------------- #
# 软删除
# ---------------------------------------------------------------------- #
def test_purge_without_confirm_touches_nothing(inited_repo: Path) -> None:
    _make_artifact(inited_repo, age_days=40)
    _write_policy(inited_repo, {"default_days": 30})
    settings = make_settings(inited_repo)
    artifact_path = Path(settings.artifacts_dir) / "design.md"
    before = artifact_path.read_text(encoding="utf-8")

    result = purge(settings, confirm=False)
    assert result["targets"] and result["targets"][0]["name"] == "design.md"
    assert result["purged"] == []
    assert artifact_path.exists()
    assert artifact_path.read_text(encoding="utf-8") == before
    assert not (Path(settings.spec_dir) / "trash").exists()
    assert purge_marker(settings, "design.md") is None


def test_purge_moves_artifact_backups_and_marker(inited_repo: Path) -> None:
    _make_artifact(inited_repo, age_days=40)
    _make_artifact(inited_repo, age_days=40)  # 第二次写 → 产生 v1 备份
    settings = make_settings(inited_repo)
    store = ArtifactStore(settings)
    # 先登记到 state / index，验证删除会同步清理
    state_store = StateStore(settings.state_path)
    state = state_store.load()
    state.artifacts["design.md"] = {"hash": "abc", "status": "approved", "version": 2}
    state_store.save(state)

    _write_policy(inited_repo, {"default_days": 30})
    backups_before = list(Path(settings.backup_dir).glob("design.v*.md"))
    assert backups_before, "第二次保存应产生版本备份"

    result = purge(settings, confirm=True, reason="保留期到期", actor="tester")
    assert result["purged"] == ["design.md"]

    assert not (Path(settings.artifacts_dir) / "design.md").exists()
    assert not list(Path(settings.backup_dir).glob("design.v*.md")), "备份必须一起抬走，否则等于没删"

    batches = list((Path(settings.spec_dir) / "trash").iterdir())
    assert len(batches) == 1
    moved = batches[0] / "artifacts" / "design.md"
    assert moved.exists()
    manifest = json.loads((batches[0] / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["items"][0]["name"] == "design.md"
    assert manifest["items"][0]["backups"]

    marker = purge_marker(settings, "design.md")
    assert marker is not None and marker["reason"] == "保留期到期"

    state_after = state_store.load()
    assert "design.md" not in (state_after.artifacts or {})


def test_purge_explicit_name_works_even_if_not_expired(inited_repo: Path) -> None:
    _make_artifact(inited_repo, age_days=1)
    settings = make_settings(inited_repo)
    result = purge(settings, names=["design.md"], confirm=True, reason="作者要求删除")
    assert result["purged"] == ["design.md"]
    assert not (Path(settings.artifacts_dir) / "design.md").exists()


def test_purge_unknown_name_raises(inited_repo: Path) -> None:
    settings = make_settings(inited_repo)
    with pytest.raises(UsageError):
        purge(settings, names=["nope.md"], confirm=False)


def test_purge_is_idempotent(inited_repo: Path) -> None:
    _make_artifact(inited_repo, age_days=40)
    _write_policy(inited_repo, {"default_days": 30})
    settings = make_settings(inited_repo)
    first = purge(settings, confirm=True)
    assert first["purged"] == ["design.md"]
    second = purge(settings, confirm=True)
    assert second["purged"] == []
    assert second["targets"] == []


# ---------------------------------------------------------------------- #
# 溯源改口
# ---------------------------------------------------------------------- #
def test_provenance_reports_purged_instead_of_tampered(inited_repo: Path) -> None:
    """删除是合法事件：验签应继续 PASS，并明确标注 purged。"""
    _make_artifact(inited_repo, age_days=40)
    settings = make_settings(inited_repo)
    from specflow.provenance import ProvenanceCall, bind

    bind(
        settings,
        artifact="design.md",
        calls=[ProvenanceCall(model="mock", mode="mock", prompt_fingerprint="abc", usage={})],
        artifact_hash="deadbeef",
        artifact_version=1,
        stage="S3",
    )
    before = verify(settings, "design.md", expected_hash="deadbeef")
    assert before.purged is False

    purge(settings, names=["design.md"], confirm=True, reason="保留期到期")

    after = verify(settings, "design.md")
    assert after.purged is True
    assert after.ok is True, after.reasons
    assert any("已按保留期删除" in warning for warning in after.warnings)

    report = provenance_audit(settings)
    assert report["failed"] == 0
    assert report["purged"] == 1
    assert report["results"][0]["purged"] is True


def test_purge_marker_files_are_not_listed_as_artifacts(inited_repo: Path) -> None:
    settings = make_settings(inited_repo)
    mark_purged(settings, "design.md", reason="test")
    from specflow.provenance import list_artifacts

    assert "design.md.purged" not in list_artifacts(settings)


# ---------------------------------------------------------------------- #
# 回收站
# ---------------------------------------------------------------------- #
def test_trash_lists_batches_with_size(inited_repo: Path) -> None:
    _make_artifact(inited_repo, age_days=40)
    _write_policy(inited_repo, {"default_days": 30})
    purge(make_settings(inited_repo), confirm=True)
    entries = trash_entries(make_settings(inited_repo))
    assert len(entries) == 1
    assert entries[0]["items"] == ["design.md"]
    assert entries[0]["bytes"] > 0


def test_empty_trash_dry_run_keeps_files(inited_repo: Path) -> None:
    _make_artifact(inited_repo, age_days=40)
    _write_policy(inited_repo, {"default_days": 30})
    settings = make_settings(inited_repo)
    purge(settings, confirm=True)
    result = empty_trash(settings, older_than=0, confirm=False)
    assert result["batches"] and result["removed"] == []
    assert len(trash_entries(settings)) == 1


def test_empty_trash_confirm_removes_batch(inited_repo: Path) -> None:
    _make_artifact(inited_repo, age_days=40)
    _write_policy(inited_repo, {"default_days": 30})
    settings = make_settings(inited_repo)
    purge(settings, confirm=True)
    result = empty_trash(settings, older_than=0, confirm=True)
    assert result["removed"]
    assert trash_entries(settings) == []


def test_empty_trash_shred_removes_files(inited_repo: Path) -> None:
    _make_artifact(inited_repo, age_days=40)
    _write_policy(inited_repo, {"default_days": 30})
    settings = make_settings(inited_repo)
    purge(settings, confirm=True)
    batch = next((Path(settings.spec_dir) / "trash").iterdir())
    result = empty_trash(settings, older_than=0, confirm=True, shred=True)
    assert result["shred"] is True
    assert not batch.exists()


# ---------------------------------------------------------------------- #
# CLI 与 doctor
# ---------------------------------------------------------------------- #
def test_cli_retention_audit_json(inited_repo: Path) -> None:
    _make_artifact(inited_repo, age_days=40)
    _write_policy(inited_repo, {"default_days": 30})
    result = run_cli(inited_repo, "retention", "audit", "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["expired"] == 1
    assert payload["policy"]["enabled"] is True


def test_cli_retention_audit_fail_on_expired(inited_repo: Path) -> None:
    _make_artifact(inited_repo, age_days=40)
    _write_policy(inited_repo, {"default_days": 30})
    result = run_cli(inited_repo, "retention", "audit", "--fail-on-expired")
    assert result.returncode == 2


def test_cli_purge_requires_confirm(inited_repo: Path) -> None:
    _make_artifact(inited_repo, age_days=40)
    _write_policy(inited_repo, {"default_days": 30})
    dry = run_cli(inited_repo, "retention", "purge")
    assert dry.returncode == 0
    assert "演练" in dry.stdout
    assert (inited_repo / ".spec" / "artifacts" / "design.md").exists()

    real = run_cli(inited_repo, "retention", "purge", "--confirm", "--reason", "保留期到期")
    assert real.returncode == 0, real.stderr
    assert "已移入回收站" in real.stdout
    assert not (inited_repo / ".spec" / "artifacts" / "design.md").exists()


def test_cli_trash_lists_and_empties(inited_repo: Path) -> None:
    _make_artifact(inited_repo, age_days=40)
    _write_policy(inited_repo, {"default_days": 30})
    run_cli(inited_repo, "retention", "purge", "--confirm")

    listed = run_cli(inited_repo, "retention", "trash")
    assert listed.returncode == 0
    assert "design.md" in listed.stdout

    emptied = run_cli(inited_repo, "retention", "trash", "--empty", "--older-than", "0", "--confirm")
    assert emptied.returncode == 0
    after = run_cli(inited_repo, "retention", "trash")
    assert "回收站为空" in after.stdout


def test_doctor_warns_on_expired_artifacts(inited_repo: Path) -> None:
    from specflow.doctor import run_doctor

    _make_artifact(inited_repo, age_days=40)
    _write_policy(inited_repo, {"default_days": 30})
    report = run_doctor(make_settings(inited_repo))
    item = next(check for check in report["checks"] if check["name"] == "retention")
    assert item["status"] == "WARN"
    assert "过期 1 个" in item["detail"]


def test_policy_to_dict_is_json_serializable() -> None:
    policy = RetentionPolicy(default_days=30, overrides=[("*.md", 7)], source="x")
    assert json.loads(json.dumps(policy.to_dict()))["default_days"] == 30
