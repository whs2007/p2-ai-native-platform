"""LocalPlatform：本地真实执行后端的契约与行为（非 mock 数据）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from specflow.config import Settings
from specflow.errors import PlatformError
from specflow.platforms import LocalPlatform, get_platform


def _settings(tmp_path: Path, **overrides):
    base = {
        "LLM_MODE": "mock",
        "PLATFORM_MODE": "local",
        "SPECFLOW_OWNER": "lin.xu",
        "SPECFLOW_ORG_DIR": str(tmp_path / "org"),
    }
    base.update(overrides)
    return Settings.load(project_dir=tmp_path / "repo", overrides=base)


def _platform(tmp_path: Path, **overrides) -> LocalPlatform:
    platform = get_platform(_settings(tmp_path, **overrides))
    assert isinstance(platform, LocalPlatform)
    return platform


class _FakeAudit:
    def emit(self, **_kwargs) -> None:
        return None


class _FakeRuntime:
    """只提供 LocalPlatform 真正用到的两样东西：作业仓与审计。"""

    def __init__(self, root: Path) -> None:
        from specflow import auth
        from specflow.enterprise.jobs import JobStore

        self.jobs = JobStore(root)
        self.audit = _FakeAudit()
        self._auth = auth

    def issue_identity(self, settings):
        return self._auth.ensure_identity(settings)


def _seed_repo(settings: Settings) -> None:
    repo = Path(settings.project_dir)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "test_ok.py").write_text("def test_ok():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    artifacts = Path(settings.artifacts_dir)
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "tdd-report.md").write_text('{"verdict": "pass"}\n', encoding="utf-8")


def test_identity_comes_from_verified_token(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    platform = _platform(tmp_path)
    who = platform.whoami()
    assert who["name"] == "lin.xu"
    assert who["source"] == "local-hmac"
    assert (Path(settings.spec_dir) / "platform" / "identity.json").is_file()


def test_docs_are_real_files(tmp_path: Path) -> None:
    platform = _platform(tmp_path)
    items = platform.docs_list()["items"]
    assert items and items[0]["doc_id"] == "DOC-2041"
    doc = platform.docs_get("DOC-2041")
    assert len(doc["text"]) > 0
    assert platform.docs_claim("DOC-2041", "lin.xu")["claimed"] is True
    assert platform.docs_get("DOC-2041")["claimed_by"] == "lin.xu"
    assert platform.docs_claim("DOC-2041", "other")["claimed"] is False
    assert platform.docs_download("DOC-2041")["bytes"] > 0
    ocr = platform.docs_ocr("DOC-2041")
    assert ocr["count"] == 0  # fixture 无图片引用
    assert ocr["provider"] == "none"  # 无图片/无 OCR 时诚实报 none，不再无条件谎报 sidecar-ocr


def test_feature_contract_persists_across_instances(tmp_path: Path) -> None:
    first = _platform(tmp_path).feature_create("visit-import", "lin.xu")
    assert first["created"] is True
    assert first["feature_id"] == "FEAT-1026"
    second = _platform(tmp_path)
    contract = second.feature_contract(first["feature_id"])
    assert "python -m pytest -q" in contract["required_checks"]
    assert "staging-rpc" in contract["required_checks"]
    again = second.feature_create("visit-import", "lin.xu")
    assert again["created"] is False
    assert second.feature_bind(first["feature_id"], "T1", first["branch"])["bound"] is True
    assert second.feature_contract(first["feature_id"])["bindings"][0]["task_id"] == "T1"


def test_pipeline_runs_real_commands(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _seed_repo(settings)
    platform = get_platform(settings)
    run = platform.pipeline_trigger("feature/visit-import")
    assert run["status"] == "passed"
    assert run["duration_s"] > 0
    assert run["url"].startswith("local://")
    job_path = Path(settings.spec_dir) / "platform" / "pipeline-runs" / run["run_id"] / "job.json"
    job = json.loads(job_path.read_text(encoding="utf-8"))
    assert [step["name"] for step in job["steps"]] == ["ast-parse", "pytest", "build-manifest"]
    assert all(step["status"] == "passed" for step in job["steps"])
    assert job_path.with_name("job.log").is_file()
    assert job_path.with_name("manifest.json").is_file()
    status = platform.pipeline_status(run["run_id"])
    assert status["executor"] == "local" and status["status"] == "passed"


def test_pipeline_fixture_fails_the_job(tmp_path: Path) -> None:
    settings = _settings(tmp_path, SPECFLOW_PLATFORM_FIXTURE="pipeline-fail")
    _seed_repo(settings)
    run = get_platform(settings).pipeline_trigger("feature/visit-import")
    assert run["status"] == "failed"
    status = get_platform(settings).pipeline_status(run["run_id"])
    assert status["steps"][-1]["name"] == "fixture/pipeline-fail"


def test_unknown_pipeline_run_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(PlatformError):
        _platform(tmp_path).pipeline_status("RUN-DOES-NOT-EXIST")


def test_rpc_really_calls_http_and_validates_evidence(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _seed_repo(settings)
    platform = get_platform(settings)
    feature = platform.feature_create("visit-import", "lin.xu")
    result = platform.rpc_call("visit.import.validate", {"feature_id": feature["feature_id"], "cases": 3})
    assert result["ok"] is True
    assert result["transport"] == "http"
    assert result["result"]["environment"] == "local-staging"
    assert result["result"]["cases"] == 3


def test_rpc_rejects_missing_evidence(tmp_path: Path) -> None:
    platform = _platform(tmp_path)
    result = platform.rpc_call("visit.import.validate", {"feature_id": "FEAT-9999", "cases": 0})
    assert result["ok"] is False
    assert result["error"]["code"] == "STAGING_VALIDATION_FAILED"
    assert "cases" in result["error"]["message"]


def test_rpc_error_fixture_returns_failure(tmp_path: Path) -> None:
    platform = _platform(tmp_path, SPECFLOW_PLATFORM_FIXTURE="rpc-error")
    result = platform.rpc_call("visit.import.validate", {"feature_id": "FEAT-1026", "cases": 3})
    assert result["ok"] is False
    assert result["error"]["code"] == "STAGING_UNAVAILABLE"


def test_manifest_records_unreadable_files_instead_of_dropping_them(tmp_path: Path) -> None:
    """清单不能静默少文件——审计靠它判断产物完整性，缺口必须可见。"""
    platform = _platform(tmp_path)
    repo = Path(platform.settings.project_dir)
    real = repo / "a.py"
    real.write_text("x = 1\n", encoding="utf-8")
    ghost = repo / "ghost.py"  # 不落盘：read_bytes 抛 FileNotFoundError（OSError 子类）
    platform._iter_source_files = lambda: [real, ghost]

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    manifest = platform._build_manifest(run_dir)

    assert manifest["file_count"] == 1
    assert len(manifest["unreadable"]) == 1
    assert "ghost.py" in manifest["unreadable"][0]
    saved = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert saved["unreadable"] == manifest["unreadable"]


def test_pipeline_trigger_marks_job_failed_when_a_step_raises(tmp_path: Path, monkeypatch) -> None:
    """流水线中途异常必须把作业收口到 failed，不能永远停在 running。"""
    settings = _settings(tmp_path)
    platform = LocalPlatform(settings, runtime=_FakeRuntime(tmp_path / "jobs"))

    def boom() -> dict:
        raise RuntimeError("模拟 pytest 步骤崩了")

    monkeypatch.setattr(platform, "_run_pytest", boom)
    with pytest.raises(RuntimeError):
        platform.pipeline_trigger("main")

    jobs = sorted((tmp_path / "jobs").glob("JOB-*.json"))
    assert len(jobs) == 1
    record = json.loads(jobs[0].read_text(encoding="utf-8"))
    assert record["state"] == "failed"
    assert [step["to"] for step in record["history"]] == ["queued", "running", "failed"]
    assert "模拟 pytest 步骤崩了" in record["reason"]
