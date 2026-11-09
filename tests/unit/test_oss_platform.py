"""OSS 平台适配器：真实动作映射到本地假 GitHub（全程 127.0.0.1，不联网）。

这些用例证明的是「代码确实会发哪些请求、返回什么形状」，不是「我们接了真 GitHub」。
真实联调是 CI 里手动触发的可选 job，需要显式 secrets，见 docs/18 §4。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from specflow.config import Settings
from specflow.errors import PlatformError, UsageError
from specflow.platforms import OssPlatform, get_platform


def test_oss_mode_fails_fast_without_credentials(tmp_path: Path) -> None:
    with pytest.raises(UsageError, match="SPECFLOW_OSS_GITHUB_TOKEN"):
        Settings.load(
            project_dir=tmp_path,
            overrides={
                "PLATFORM_MODE": "oss",
                "SPECFLOW_OSS_GITHUB_TOKEN": "",
                "SPECFLOW_OSS_GITHUB_REPO": "",
                "SPECFLOW_OSS_GITHUB_WORKFLOW": "",
                "SPECFLOW_OSS_STAGING_URL": "",
            },
        )


def test_oss_adapter_rechecks_credentials_at_construction(repo, oss_fake, oss_settings_factory) -> None:
    _state, base_url = oss_fake
    settings = oss_settings_factory(repo, base_url)
    partial = settings.with_overrides(oss_github_workflow="")
    with pytest.raises(PlatformError, match="缺少配置"):
        OssPlatform(partial)


def test_whoami_is_real_oauth_identity_not_self_signed(repo, oss_fake, oss_settings_factory) -> None:
    state, base_url = oss_fake
    identity = OssPlatform(oss_settings_factory(repo, base_url)).whoami()
    assert identity["source"] == "github-oauth"
    assert identity["name"] == "octocat"
    assert identity["authenticated"] is True
    assert any(item["path"] == "/user" for item in state.requests)


def test_docs_lifecycle_and_no_stealing(repo, oss_fake, oss_settings_factory) -> None:
    _state, base_url = oss_fake
    platform = OssPlatform(oss_settings_factory(repo, base_url))
    listing = platform.docs_list()
    assert listing["items"][0]["doc_id"] == "2041"
    doc = platform.docs_get("2041")
    assert "REQ-01" in doc["text"]
    assert platform.docs_claim("2041", "octocat")["claimed"] is True
    stolen = platform.docs_claim("2041", "someone-else")
    assert stolen["claimed"] is False
    assert stolen["claimed_by"] == "octocat"
    download = platform.docs_download("2041")
    assert download["bytes"] > 0 and isinstance(download["content"], bytes)


def test_ocr_is_explicitly_unsupported_not_faked(repo, oss_fake, oss_settings_factory) -> None:
    _state, base_url = oss_fake
    platform = OssPlatform(oss_settings_factory(repo, base_url))
    with pytest.raises(PlatformError, match="unsupported"):
        platform.docs_ocr("2041")


def test_feature_create_is_idempotent_and_writes_binding(repo, oss_fake, oss_settings_factory) -> None:
    state, base_url = oss_fake
    platform = OssPlatform(oss_settings_factory(repo, base_url))
    created = platform.feature_create("拜访导入", "octocat")
    assert created["created"] is True and created["feature_id"] == "5001"
    assert platform.feature_create("拜访导入", "octocat")["created"] is False
    binding = platform.feature_bind("5001", "T1", "feature/visit-import")
    assert binding["bound"] is True
    contract = platform.feature_contract("5001")
    assert contract["feature_id"] == "5001"
    assert contract["branch"] == created["branch"]
    assert any("comments" in item["path"] for item in state.requests)


def test_chinese_feature_names_do_not_collapse_to_one_branch(repo, oss_fake, oss_settings_factory) -> None:
    """中文名不能全被 slug 吃掉，否则不同需求会共用同一个分支。"""
    _state, base_url = oss_fake
    platform = OssPlatform(oss_settings_factory(repo, base_url))
    first = platform.feature_create("拜访导入", "octocat")["branch"]
    second = platform.feature_create("客户回访", "octocat")["branch"]
    assert first != second
    assert first.startswith("feature/n-") and second.startswith("feature/n-")


def test_pipeline_really_dispatches_and_polls_run(repo, oss_fake, oss_settings_factory) -> None:
    state, base_url = oss_fake
    platform = OssPlatform(oss_settings_factory(repo, base_url))
    run = platform.pipeline_trigger("feature/conformance")
    assert run["run_id"] == "9001" and run["source"] == "github-actions"
    dispatched = [
        item
        for item in state.requests
        if item["path"].endswith("/dispatches") and item["body"].get("ref") == "feature/conformance"
    ]
    assert len(dispatched) == 1
    status = platform.pipeline_status("9001")
    assert status["status"] == "passed" and status["duration_s"] == 4


def test_staging_rpc_and_response_signature(repo, oss_fake, oss_settings_factory) -> None:
    state, base_url = oss_fake
    plain = OssPlatform(oss_settings_factory(repo, base_url))
    assert plain.rpc_call("visit.import.validate", {"task": "T1"})["ok"] is True

    settings = oss_settings_factory(repo, base_url, SPECFLOW_OSS_STAGING_SECRET="shared-secret")
    signed = OssPlatform(settings)
    state.staging_secret = "shared-secret"
    assert signed.rpc_call("visit.import.validate", {})["ok"] is True
    state.staging_secret = ""
    rejected = signed.rpc_call("visit.import.validate", {})
    assert rejected["ok"] is False and "签名" in rejected["error"]


def test_missing_staging_is_reported_as_unsupported(repo, oss_fake, oss_settings_factory) -> None:
    _state, base_url = oss_fake
    settings = oss_settings_factory(repo, base_url).with_overrides(oss_staging_url="")
    with pytest.raises(PlatformError, match="unsupported"):
        OssPlatform(settings).rpc_call("visit.import.validate", {})


def test_github_errors_are_surfaced_not_swallowed(repo, oss_fake, oss_settings_factory) -> None:
    _state, base_url = oss_fake
    platform = OssPlatform(oss_settings_factory(repo, base_url))
    with pytest.raises(PlatformError, match="GitHub API 404"):
        platform.docs_get("999999")


def test_readonly_preflight_rejects_bad_token(repo, oss_fake, oss_settings_factory) -> None:
    _state, base_url = oss_fake
    settings = oss_settings_factory(
        repo,
        base_url,
        SPECFLOW_PLATFORM_PREFLIGHT="1",
        SPECFLOW_OSS_GITHUB_TOKEN="wrong-token",
    )
    with pytest.raises(PlatformError, match="身份校验失败"):
        get_platform(settings)


def test_default_mock_path_is_untouched(repo, oss_fake, oss_settings_factory) -> None:
    """加档位不能动默认离线路径：mock 仍是 MockPlatform。"""
    _state, base_url = oss_fake
    settings = oss_settings_factory(repo, base_url).with_overrides(platform_mode="mock")
    from specflow.platforms.mock import MockPlatform

    assert isinstance(get_platform(settings), MockPlatform)
