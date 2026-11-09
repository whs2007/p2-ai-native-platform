"""OSS 档位的适配器级符合性检查：11 项真做、1 项如实标 SKIP。

`run_adapter_conformance` 与 HTTP 黑盒检查是两种口径（mode=adapter），
不能混称。这里锁住的关键行为是：**做不到的一定报 SKIP，绝不伪装成 PASS**。
"""

from __future__ import annotations

from specflow.platforms import OssPlatform
from specflow.platforms.conformance import run_adapter_conformance


def test_adapter_conformance_reports_unsupported_capability(repo, oss_fake, oss_settings_factory) -> None:
    _state, base_url = oss_fake
    report = run_adapter_conformance(OssPlatform(oss_settings_factory(repo, base_url)))
    assert report.mode == "adapter"
    assert report.failed == 0, report.render()
    assert report.skipped == 1
    skipped = [item for item in report.checks if item.status == "SKIP"]
    assert skipped[0].name == "docs_ocr"
    assert "unsupported" in skipped[0].detail.lower()


def test_strict_mode_does_not_count_skip_as_pass(repo, oss_fake, oss_settings_factory) -> None:
    _state, base_url = oss_fake
    report = run_adapter_conformance(OssPlatform(oss_settings_factory(repo, base_url)))
    assert report.is_ok() is False
    assert report.is_ok(allow_skip=True) is True


def test_adapter_conformance_covers_all_twelve_endpoints(repo, oss_fake, oss_settings_factory) -> None:
    _state, base_url = oss_fake
    report = run_adapter_conformance(OssPlatform(oss_settings_factory(repo, base_url)))
    names = {item.name for item in report.checks}
    assert {
        "whoami",
        "docs_list",
        "docs_get",
        "docs_claim",
        "docs_ocr",
        "docs_download",
        "feature_create",
        "feature_bind",
        "feature_contract",
        "pipeline_trigger",
        "pipeline_status",
        "rpc_call",
    } <= names
    assert report.passed == 11, report.render()
    assert report.skipped == 1
